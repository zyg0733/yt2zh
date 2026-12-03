"""审查 R2 修复回归测试（B1-B7 / P1-P8 / 顺带 MINOR）。

全 mock/monkeypatch：不联网、不跑真 pip/真下载；ffmpeg 相关的用例在
ffmpeg 不可用时自动 skip 或注入替身。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from yt2zh import engine as engine_mod  # noqa: E402
from yt2zh import wavutil  # noqa: E402
from yt2zh.backends.base import Backends  # noqa: E402
from yt2zh.backends.mock import (  # noqa: E402
    MockASRBackend,
    MockTranslateBackend,
    MockTTSBackend,
    mock_backends,
)
from yt2zh.cli import _prepend_subprocess_paths  # noqa: E402
from yt2zh.errors import JobCanceledError, StageError  # noqa: E402
from yt2zh.job import JobRunner  # noqa: E402
from yt2zh.server import JobManager  # noqa: E402
from yt2zh.schemas import (  # noqa: E402
    AlignArtifact,
    JobOptions,
    Segment,
    TranscriptArtifact,
    TranslationArtifact,
    Word,
)
from yt2zh.server import create_app  # noqa: E402
from yt2zh.stages import download as download_mod  # noqa: E402
from yt2zh.stages import mux, synthesize  # noqa: E402
from yt2zh.stages.align import align_segment  # noqa: E402

from conftest import make_test_wav  # noqa: E402

SR = wavutil.DEFAULT_SR


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from yt2zh import media_inspection

    def media_ready(source, output, root, is_canceled=None):
        # These cases exercise model presets with a sentinel source, rather
        # than the independent local-media validation contract.
        return {"effective_output": output, "disk": {"status": "sufficient"}}

    monkeypatch.setattr(media_inspection, "inspect_local_media", media_ready)
    app = create_app(jobs_root=tmp_path / "jobs", token="test-token")
    c = TestClient(app)
    c.headers["X-YT2ZH-Token"] = "test-token"
    c.app_state = app.state  # type: ignore[attr-defined]
    try:
        yield c
    finally:
        c.close()


def _parse_sse(body: str) -> list[dict]:
    return [
        json.loads(line[len("data: "):])
        for line in body.splitlines()
        if line.startswith("data: ")
    ]


class FakePopen:
    """download 子进程替身（P7 改 Popen + 轮询后的测试缝）。"""

    instances: list["FakePopen"] = []

    def __init__(self, cmd, stdout="", stderr="", returncode=0, **_kw):
        self.cmd = cmd
        self._stdout = stdout
        self._stderr = stderr
        self._returncode = returncode
        self.returncode: int | None = None
        self.calls: list[str] = []
        FakePopen.instances.append(self)

    def communicate(self, timeout=None):
        self.calls.append("communicate")
        self.returncode = self._returncode
        return (self._stdout, self._stderr)

    def terminate(self):
        self.calls.append("terminate")

    def wait(self, timeout=None):
        self.calls.append("wait")
        return self.returncode

    def kill(self):
        self.calls.append("kill")


# ---------------------------------------------------------------------------
# B1：cli PATH 前置
# ---------------------------------------------------------------------------


def test_prepend_subprocess_paths_existing_dirs(monkeypatch, tmp_path):
    from yt2zh import cli

    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    managed_bin = tmp_path / "home" / ".yt2zh" / "bin"
    managed_bin.mkdir(parents=True)
    monkeypatch.setattr(cli.sys, "prefix", str(tmp_path / "venv"))
    monkeypatch.setattr(cli.Path, "home", lambda: tmp_path / "home")

    env = {"PATH": "/usr/bin:/bin"}
    merged = _prepend_subprocess_paths(env)
    # sys.prefix/bin 与 ~/.yt2zh/bin 前置到最前（按声明顺序）
    assert merged[:2] == [str(venv_bin), str(managed_bin)]
    # homebrew 目录存在则也应前置（顺序在 ~/.yt2zh/bin 之后）
    for d in ("/opt/homebrew/bin", "/usr/local/bin"):
        if os.path.isdir(d):
            assert d in merged
    # 原有 PATH 保留在尾部
    assert merged[-2:] == ["/usr/bin", "/bin"]
    assert env["PATH"] == os.pathsep.join(merged)


def test_prepend_subprocess_paths_dedupe_and_skip_missing(monkeypatch, tmp_path):
    from yt2zh import cli

    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    monkeypatch.setattr(cli.sys, "prefix", str(tmp_path / "venv"))
    # home 下无 .yt2zh/bin → 跳过
    monkeypatch.setattr(cli.Path, "home", lambda: tmp_path / "nohome")

    env = {"PATH": f"{venv_bin}:/usr/bin"}
    merged = _prepend_subprocess_paths(env)
    assert merged.count(str(venv_bin)) == 1  # 去重
    assert all("nohome" not in p for p in merged)  # 不存在的不加
    # 幂等：再次调用不再重复前置
    merged2 = _prepend_subprocess_paths(env)
    assert merged2 == merged


# ---------------------------------------------------------------------------
# B2：托管更新重设计（MANAGED_BIN_DIR / standalone 下载 / pip 分支）
# ---------------------------------------------------------------------------


def test_managed_true_when_under_managed_bin_dir(tmp_path, monkeypatch):
    mdir = tmp_path / "managed"
    mdir.mkdir()
    fake = mdir / "yt-dlp"
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setattr(engine_mod, "MANAGED_BIN_DIR", mdir)
    monkeypatch.setattr(engine_mod.shutil, "which", lambda name: None)
    monkeypatch.setattr(engine_mod, "_run_version_probe", lambda cmd: "2026.09.15")
    monkeypatch.setattr(engine_mod.sys, "prefix", "/venv")

    info = engine_mod.ytdlp_info()
    assert info["path"] == str(fake)  # PATH 未命中时兜底 MANAGED_BIN_DIR
    assert info["managed"] is True
    assert info["version"] == "2026.09.15"


def test_update_downloads_standalone_binary(tmp_path, monkeypatch):
    """venv 无 pip/yt-dlp 不在 sys.prefix → 下载 standalone 到 MANAGED_BIN_DIR。"""
    mdir = tmp_path / "managed"
    monkeypatch.setattr(engine_mod, "MANAGED_BIN_DIR", mdir)
    monkeypatch.setattr(
        engine_mod,
        "ytdlp_info",
        lambda: {"version": None, "path": None, "managed": False},
    )
    monkeypatch.setattr(engine_mod, "_pip_available", lambda: True)  # 有 pip 但无 venv 内 yt-dlp

    blob = b"\x7fELF" + b"x" * (2 * 1024 * 1024)  # >1MB
    digest = hashlib.sha256(blob).hexdigest()

    def fake_fetch(url, timeout=0):
        if "SHA2-256SUMS" in url:
            return f"{digest}  yt-dlp_macos\n".encode("utf-8")
        return blob

    monkeypatch.setattr(engine_mod, "_fetch_bytes", fake_fetch)

    updater = engine_mod.EngineUpdater()
    events: list[dict] = []
    updater.add_listener(events.append)
    updater.start()
    updater.thread.join(timeout=10)

    terminal = [e for e in events if e["type"] == "engine"]
    assert len(terminal) == 1 and terminal[0]["ok"] is True
    dest = mdir / "yt-dlp"
    assert dest.exists() and os.access(dest, os.X_OK)  # chmod +x
    assert dest.read_bytes() == blob
    assert not list(mdir.glob("*.tmp"))  # tmp 已原子替换，无残留


def test_update_download_sha256_mismatch_fails(tmp_path, monkeypatch):
    mdir = tmp_path / "managed"
    monkeypatch.setattr(engine_mod, "MANAGED_BIN_DIR", mdir)
    monkeypatch.setattr(
        engine_mod,
        "ytdlp_info",
        lambda: {"version": None, "path": None, "managed": False},
    )
    blob = b"\x7fELF" + b"x" * (2 * 1024 * 1024)

    def fake_fetch(url, timeout=0):
        if "SHA2-256SUMS" in url:
            return ("0" * 64 + "  yt-dlp_macos\n").encode("utf-8")
        return blob

    monkeypatch.setattr(engine_mod, "_fetch_bytes", fake_fetch)
    updater = engine_mod.EngineUpdater()
    events: list[dict] = []
    updater.add_listener(events.append)
    updater.start()
    updater.thread.join(timeout=10)
    terminal = [e for e in events if e["type"] == "engine"]
    assert terminal[0]["ok"] is False
    assert "sha256" in terminal[0]["message"]
    assert not (mdir / "yt-dlp").exists()  # 失败不留坏二进制


def test_update_download_too_small_fails(tmp_path, monkeypatch):
    mdir = tmp_path / "managed"
    monkeypatch.setattr(engine_mod, "MANAGED_BIN_DIR", mdir)
    monkeypatch.setattr(
        engine_mod,
        "ytdlp_info",
        lambda: {"version": None, "path": None, "managed": False},
    )
    monkeypatch.setattr(engine_mod, "_fetch_bytes", lambda url, timeout=0: b"tiny")
    updater = engine_mod.EngineUpdater()
    events: list[dict] = []
    updater.add_listener(events.append)
    updater.start()
    updater.thread.join(timeout=10)
    terminal = [e for e in events if e["type"] == "engine"]
    assert terminal[0]["ok"] is False
    assert "体积异常" in terminal[0]["message"]
    assert not (mdir / "yt-dlp").exists()


def test_update_download_network_error_fails(tmp_path, monkeypatch):
    mdir = tmp_path / "managed"
    monkeypatch.setattr(engine_mod, "MANAGED_BIN_DIR", mdir)
    monkeypatch.setattr(
        engine_mod,
        "ytdlp_info",
        lambda: {"version": None, "path": None, "managed": False},
    )

    def boom(url, timeout=0):
        raise OSError("offline")

    monkeypatch.setattr(engine_mod, "_fetch_bytes", boom)
    updater = engine_mod.EngineUpdater()
    events: list[dict] = []
    updater.add_listener(events.append)
    updater.start()
    updater.thread.join(timeout=10)
    terminal = [e for e in events if e["type"] == "engine"]
    assert terminal[0]["ok"] is False
    assert "offline" in terminal[0]["message"]


def test_update_uses_pip_when_venv_managed(tmp_path, monkeypatch):
    """yt-dlp 在 sys.prefix 内且 venv 有 pip → pip install -U（不下载）。"""
    mdir = tmp_path / "managed"
    monkeypatch.setattr(engine_mod, "MANAGED_BIN_DIR", mdir)
    monkeypatch.setattr(engine_mod.sys, "prefix", "/venv")
    monkeypatch.setattr(
        engine_mod,
        "ytdlp_info",
        lambda: {
            "version": "2026.09.15",
            "path": "/venv/bin/yt-dlp",
            "managed": True,
        },
    )
    monkeypatch.setattr(engine_mod, "_pip_available", lambda: True)

    def no_download(url, timeout=0):
        raise AssertionError("venv 托管路径不应下载 standalone")

    monkeypatch.setattr(engine_mod, "_fetch_bytes", no_download)
    ran: list[list[str]] = []
    monkeypatch.setattr(
        engine_mod.subprocess,
        "run",
        lambda cmd, **kw: (ran.append(cmd), SimpleNamespace(returncode=0, stdout="", stderr=""))[1],
    )
    updater = engine_mod.EngineUpdater()
    events: list[dict] = []
    updater.add_listener(events.append)
    updater.start()
    updater.thread.join(timeout=10)
    terminal = [e for e in events if e["type"] == "engine"]
    assert terminal[0]["ok"] is True
    assert ran and ran[0][:4] == [
        engine_mod.sys.executable,
        "-m",
        "pip",
        "install",
    ]


# ---------------------------------------------------------------------------
# B3：音色克隆链路（词级时间戳选段 + 截取 + ref_text 回填 + 降级 warn）
# ---------------------------------------------------------------------------


def _continuous_words(start: float, seconds: float, word_dur: float = 0.5) -> list[Word]:
    """生成连续语音词序列（词间 0.05s 间隙）。"""
    words = []
    t = start
    n = int(seconds / word_dur)
    for i in range(n):
        words.append(Word(start=round(t, 3), end=round(t + 0.45, 3), text=f"w{i}"))
        t += word_dur
    return words


def test_pick_clone_reference_longest_run():
    short_words = _continuous_words(0.0, 2.0)
    long_words = _continuous_words(5.0, 7.0)
    short = Segment(
        id=1, start=0.0, end=2.0, text=" ".join(w.text for w in short_words), words=short_words
    )
    long_seg = Segment(
        id=2, start=5.0, end=12.0, text=" ".join(w.text for w in long_words), words=long_words
    )
    pick = synthesize.pick_clone_reference([short, long_seg])
    assert pick is not None
    start, end, text = pick
    assert start == 5.0
    assert abs(end - start - 7.0) < 0.1  # 7s < 8s 上限，取整段
    assert text.startswith("w0") and len(text.split()) == 14


def test_pick_clone_reference_caps_window_at_8s_with_complete_words():
    words = _continuous_words(3.0, 20.0)
    seg = Segment(id=1, start=3.0, end=23.0, text=" ".join(w.text for w in words), words=words)
    pick = synthesize.pick_clone_reference([seg])
    assert pick is not None
    start, end, text = pick
    assert 7.5 <= end - start <= 8.0  # 完整词窗口不超过上传的8s
    # ref_text 只含窗口内的词
    last_word_end = max(w.end for w in words if w.start < end)
    assert last_word_end <= end


def test_pick_clone_reference_splits_on_gap():
    # 两段 4s 语音、中间 2s 间隙 → 都不够 5s → None
    words = _continuous_words(0.0, 4.0) + _continuous_words(6.0, 4.0)
    seg = Segment(id=1, start=0.0, end=10.0, text=" ".join(w.text for w in words), words=words)
    assert synthesize.pick_clone_reference([seg]) is None


def test_pick_clone_reference_none_without_words():
    seg = Segment(id=1, start=0.0, end=30.0, text="no words")
    assert synthesize.pick_clone_reference([seg]) is None


def _prepare_synth_ctx(
    ctx_factory,
    transcript_segments: list[Segment],
    vocals: bool = True,
    seconds: float = 12.0,
):
    ctx = ctx_factory(options=JobOptions(mock=True, clone_voice=True))
    if vocals:
        make_test_wav(ctx.job_dir / "02_vocals.wav", seconds=seconds)
    else:
        make_test_wav(ctx.job_dir / "01_source.wav", seconds=seconds)
    (ctx.job_dir / "03_transcript.json").write_text(
        TranscriptArtifact(segments=transcript_segments).model_dump_json(indent=2),
        encoding="utf-8",
    )
    zh = Segment(id=1, start=0.0, end=2.0, text="Hello.", text_zh="你好。")
    (ctx.job_dir / "04_translation.json").write_text(
        TranslationArtifact(segments=[zh]).model_dump_json(indent=2),
        encoding="utf-8",
    )
    return ctx


def test_synthesize_extracts_clone_reference(ctx_factory):
    words = _continuous_words(1.0, 8.0)
    seg = Segment(id=1, start=1.0, end=9.0, text=" ".join(w.text for w in words), words=words)
    ctx = _prepare_synth_ctx(ctx_factory, [seg])
    synthesize.run(ctx)

    ref = json.loads((ctx.job_dir / "05_voice_ref.json").read_text(encoding="utf-8"))
    assert ref["ref_audio"].endswith("05_ref.wav")
    assert ref["ref_text"].startswith("w0 w1")
    ref_wav = ctx.job_dir / "05_ref.wav"
    assert ref_wav.exists()
    assert abs(wavutil.wav_duration(ref_wav) - 8.0) < 0.1  # 截取窗口时长
    infos = [e for e in ctx_factory.events if e.get("level") == "info"]
    assert any("音色克隆参考" in e["message"] for e in infos)


def test_synthesize_clone_uses_source_wav_without_separation(ctx_factory):
    """无分离时从 01_source.wav 截取（日志如实反映来源）。"""
    words = _continuous_words(0.0, 6.0)
    seg = Segment(id=1, start=0.0, end=6.0, text=" ".join(w.text for w in words), words=words)
    ctx = _prepare_synth_ctx(ctx_factory, [seg], vocals=False)
    synthesize.run(ctx)
    ref = json.loads((ctx.job_dir / "05_voice_ref.json").read_text(encoding="utf-8"))
    assert ref["ref_audio"].endswith("05_ref.wav")
    infos = [e for e in ctx_factory.events if e.get("level") == "info"]
    assert any("01_source.wav" in e["message"] for e in infos)


def test_synthesize_clone_transcribes_final_slice_without_word_timestamps(ctx_factory):
    # The independent Mock ASR of the 8s clip returns these same source phrases.
    seg = Segment(id=1, start=0.0, end=12.0, text=(
        "Welcome to this talk about intelligent agents. "
        "Today we explore how neural networks learn from data. "
        "The key idea is gradient descent over a loss landscape."))
    ctx = _prepare_synth_ctx(ctx_factory, [seg])
    synthesize.run(ctx)
    ref = json.loads((ctx.job_dir / "05_voice_ref.json").read_text(encoding="utf-8"))
    assert ref["ref_audio"].endswith("05_ref.wav") and ref["ref_text"]
    assert wavutil.wav_duration(ctx.job_dir / "05_ref.wav") <= 8.0
    infos = [e for e in ctx_factory.events if e.get("level") == "info"]
    assert any("独立识别文字已与全文连续匹配" in e["message"] for e in infos)


def test_synthesize_clone_degrades_on_silent_slice(ctx_factory):
    """截取窗口落在静音段 → 参考不可用，降级 + warn。"""
    words = _continuous_words(0.0, 8.0)
    seg = Segment(id=1, start=0.0, end=8.0, text=" ".join(w.text for w in words), words=words)
    ctx = ctx_factory(options=JobOptions(mock=True, clone_voice=True))
    # 纯静音人声轨
    wavutil.write_wav(ctx.job_dir / "02_vocals.wav", wavutil.silence(12.0))
    (ctx.job_dir / "03_transcript.json").write_text(
        TranscriptArtifact(segments=[seg]).model_dump_json(indent=2),
        encoding="utf-8",
    )
    zh = Segment(id=1, start=0.0, end=2.0, text="Hello.", text_zh="你好。")
    (ctx.job_dir / "04_translation.json").write_text(
        TranslationArtifact(segments=[zh]).model_dump_json(indent=2),
        encoding="utf-8",
    )
    synthesize.run(ctx)
    warns = [e for e in ctx_factory.events if e.get("level") == "warn"]
    assert any("克隆参考不可用" in e["message"] for e in warns)
    assert not (ctx.job_dir / "05_ref.wav").exists()


def test_omlx_tts_warn_visible_via_emit():
    """omlx_tts 的克隆降级 warn 经注入的 emit 上 UI（不止写 logger）。"""
    from yt2zh.backends.omlx_tts import OmlxTTS

    events: list[dict] = []
    tts = OmlxTTS(client=object(), emit=events.append)  # client 不会用到
    tts._warn("测试 warn")
    assert events == [{"type": "log", "level": "warn", "message": "测试 warn"}]


# ---------------------------------------------------------------------------
# B4：不变调变速（atempo 滤镜链 / 回退 warn）
# ---------------------------------------------------------------------------


def test_atempo_chain_decomposition():
    assert wavutil.atempo_chain(1.1) == [pytest.approx(1.1)]
    for factor in (3.0, 0.25, 4.7, 0.13):
        chain = wavutil.atempo_chain(factor)
        assert all(0.5 - 1e-9 <= c <= 2.0 + 1e-9 for c in chain)
        product = 1.0
        for c in chain:
            product *= c
        assert product == pytest.approx(factor, rel=1e-6)


def test_time_stretch_ffmpeg_preserves_duration_and_pitch_path(tmp_path):
    """真 ffmpeg（可用时）：atempo 变速时长正确。"""
    if not wavutil.shutil.which("ffmpeg"):
        pytest.skip("ffmpeg 不可用")
    samples = wavutil.sine(2.0, freq=220.0)
    out = wavutil.time_stretch(samples, 2.0, sr=SR, engine="ffmpeg")
    assert abs(wavutil.clip_seconds(out, SR) - 1.0) < 0.1
    # 链式（超 2.0 上限分级）
    out = wavutil.time_stretch(samples, 3.0, sr=SR, engine="ffmpeg")
    assert abs(wavutil.clip_seconds(out, SR) - 2.0 / 3.0) < 0.1


def _align_ctx(ctx_factory):
    backends = Backends(
        asr=MockASRBackend(), translator=MockTranslateBackend(), tts=MockTTSBackend()
    )
    return ctx_factory(backends=backends)


def test_align_wave_fallback_warns_once(ctx_factory, monkeypatch):
    """ffmpeg/rubberband 皆不可用 → 回退重采样 + warn「变速将变调」（每次 run 一次）。"""
    monkeypatch.setattr(wavutil, "preferred_stretch_engine", lambda: "wave")
    ctx = _align_ctx(ctx_factory)
    seg = Segment(
        id=1, start=0.0, end=4.0, text="s", text_zh="译文",
        tts_path="05_audio/seg_0001.wav", tts_duration=4.4,
    )
    samples = wavutil.sine(4.4)
    final, action = align_segment(ctx, seg, samples, SR, next_start=None)
    assert action == "atempo"
    assert abs(wavutil.clip_seconds(final, SR) - 4.0) < 0.05
    # 第二次变速不再重复 warn（引擎缓存于 ctx）
    seg2 = seg.model_copy()
    align_segment(ctx, seg2, samples, SR, next_start=None)
    warns = [
        e for e in ctx_factory.events
        if e.get("level") == "warn" and "变速将变调" in e["message"]
    ]
    assert len(warns) == 1


def test_align_engine_failure_falls_back_to_resample(ctx_factory, monkeypatch):
    """ffmpeg 存在但执行失败 → warn 回退重采样，任务不中断。"""
    monkeypatch.setattr(wavutil, "preferred_stretch_engine", lambda: "ffmpeg")

    def boom(*a, **k):
        raise RuntimeError("ffmpeg 炸了")

    monkeypatch.setattr(wavutil, "time_stretch", boom)
    ctx = _align_ctx(ctx_factory)
    seg = Segment(
        id=1, start=0.0, end=4.0, text="s", text_zh="译文",
        tts_path="05_audio/seg_0001.wav", tts_duration=4.4,
    )
    samples = wavutil.sine(4.4)
    final, action = align_segment(ctx, seg, samples, SR, next_start=None)
    assert action == "atempo"
    assert abs(wavutil.clip_seconds(final, SR) - 4.0) < 0.05  # 重采样结果
    warns = [e for e in ctx_factory.events if e.get("level") == "warn"]
    assert any("回退重采样变速" in e["message"] for e in warns)


# ---------------------------------------------------------------------------
# B5：背景音混流（amix）
# ---------------------------------------------------------------------------


def _prepare_mux_ctx(ctx_factory, output="m4a", duration=4.0, accompaniment=False):
    ctx = ctx_factory(options=JobOptions(mock=True, output=output))
    dubbed = ctx.job_dir / "06_dubbed.wav"
    wavutil.write_wav(dubbed, wavutil.sine(duration))
    seg = Segment(id=1, start=0.0, end=duration, text="Hello.", text_zh="你好。")
    artifact = AlignArtifact(segments=[seg], dubbed_path="06_dubbed.wav", duration=duration)
    (ctx.job_dir / "06_aligned.json").write_text(
        artifact.model_dump_json(indent=2), encoding="utf-8"
    )
    if accompaniment:
        wavutil.write_wav(
            ctx.job_dir / "02_accompaniment.wav",
            wavutil.sine(duration, freq=110.0, amp=0.1),
        )
    return ctx


def test_mux_mixes_accompaniment_when_ffmpeg(ctx_factory, monkeypatch):
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name: "/fake/ffmpeg")
    ctx = _prepare_mux_ctx(ctx_factory, accompaniment=True)
    calls: dict = {}

    def fake_mix(dubbed, acc, out, volume=0.35):
        calls["mix"] = (dubbed, acc, out, volume)
        wavutil.write_wav(out, wavutil.sine(4.0))

    def fake_m4a(track, out):
        calls["m4a"] = (track, out)
        Path(out).write_bytes(b"m4a")

    monkeypatch.setattr(mux, "run_ffmpeg_mix", fake_mix)
    monkeypatch.setattr(mux, "run_ffmpeg_m4a", fake_m4a)
    result = mux.run(ctx)

    assert calls["mix"][1].name == "02_accompaniment.wav"
    assert calls["mix"][2].name == "07_mixed.wav"
    # AAC 编码用的是混合结果，不是裸配音轨
    assert calls["m4a"][0].name == "07_mixed.wav"
    outputs = json.loads((ctx.job_dir / "07_outputs.json").read_text(encoding="utf-8"))
    assert outputs["audio"] == "07_output.m4a"
    assert "07_mixed.wav" in result.artifacts
    infos = [e for e in ctx_factory.events if e.get("level") == "info"]
    assert any("混入背景音" in e["message"] for e in infos)


def test_mux_accompaniment_without_ffmpeg_warns_and_keeps_behavior(
    ctx_factory, monkeypatch
):
    """ffmpeg 不可用：保持现行为（wav 兜底）+ warn，mock 路径不破。"""
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name: None)
    ctx = _prepare_mux_ctx(ctx_factory, accompaniment=True)
    mux.run(ctx)
    outputs = json.loads((ctx.job_dir / "07_outputs.json").read_text(encoding="utf-8"))
    assert outputs["audio"] == "07_output.wav"
    assert not (ctx.job_dir / "07_mixed.wav").exists()
    warns = [e for e in ctx_factory.events if e.get("level") == "warn"]
    assert any("无法混入背景音" in e["message"] for e in warns)


def test_run_ffmpeg_mix_command_shape(monkeypatch, tmp_path):
    """amix 滤镜参数：伴奏降 volume、duration=first、normalize=0。"""
    import shutil

    captured: list[list[str]] = []

    def fake_run(args, **kwargs):
        captured.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(shutil, "which", lambda name: "/fake/ffmpeg")
    monkeypatch.setattr(mux.subprocess, "run", fake_run)
    mux.run_ffmpeg_mix(tmp_path / "d.wav", tmp_path / "a.wav", tmp_path / "m.wav")
    args = captured[0]
    fc = args[args.index("-filter_complex") + 1]
    assert "volume=0.35" in fc
    assert "amix=inputs=2" in fc and "duration=first" in fc
    assert "normalize=0" in fc


# ---------------------------------------------------------------------------
# B7：非法输出组合与质量配置
# ---------------------------------------------------------------------------


def test_create_job_burn_subtitles_rejects_audio_output(client):
    resp = client.post(
        "/jobs",
        json={"url": "x", "options": JobOptions(output="wav", burn_subtitles=True, mock=True).model_dump()},
    )
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["code"] == "SUBTITLE_VIDEO_REQUIRED"
    assert "MP4" in err["message"]
    assert "stage" in err


def test_create_job_realign_subtitles_requires_declared_word_mode(client):
    resp = client.post(
        "/jobs",
        json={"url": "x", "options": JobOptions(realign_subtitles=True, mock=True).model_dump()},
    )
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["code"] == "ASR_TIMING_UNAVAILABLE"
    assert "word" in err["message"]


def test_create_job_quality_high_keeps_selected_default_models(client):
    options = JobOptions(quality="high", mock=True)
    before = options.services.model_dump()
    resp = client.post("/jobs", json={"url":"x", "options":options.model_dump()})
    assert resp.status_code == 200
    runner = client.app_state.manager.jobs[resp.json()["job_id"]]
    assert runner.options.services.model_dump() == before
    assert runner.options.asr_model == "Qwen3-ASR-1.7B-8bit"
    assert runner.options.translate_model == "index-translate-9b"


def test_create_job_quality_high_respects_explicit_role_models(client):
    options = JobOptions(quality="high", mock=True)
    options.services.roles["asr"].model_id = "custom/my-asr"
    options.services.roles["translate"].model_id = "custom/my-translator"
    resp = client.post("/jobs", json={"url":"x", "options":options.model_dump()})
    assert resp.status_code == 200
    runner = client.app_state.manager.jobs[resp.json()["job_id"]]
    assert runner.options.services.roles["asr"].model_id == "custom/my-asr"
    assert runner.options.services.roles["translate"].model_id == "custom/my-translator"


def test_create_job_v2_fully_encoded_config_round_trip(client):
    options = JobOptions(quality="high", mock=True)
    options.services.roles["rewrite"] = None
    resp = client.post("/jobs", json={"url":"x", "options":options.model_dump()})
    assert resp.status_code == 200
    runner = client.app_state.manager.jobs[resp.json()["job_id"]]
    assert runner.options.services == options.services
    assert runner.backends.rewriter is not runner.backends.translator


def test_create_job_rejects_placebo_tts_combinations(client):
    resp = client.post(
        "/jobs",
        json={
            "url": "x",
            "options": JobOptions(backend_mode="omlx", tts_backend="mock").model_dump(),
        },
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "CONFIG_UNSUPPORTED"

    resp = client.post(
        "/jobs",
        json={
            "url": "x",
            "options": JobOptions(backend_mode="embedded", tts_backend="f5_tts").model_dump(),
        },
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "CONFIG_UNSUPPORTED"


def test_create_job_default_quality_keeps_models(client):
    resp = client.post("/jobs", json={"url": "x", "options": JobOptions(mock=True).model_dump()})
    assert resp.status_code == 200
    runner = client.app_state.manager.jobs[resp.json()["job_id"]]
    assert runner.options.asr_model == "Qwen3-ASR-1.7B-8bit"
    assert runner.options.translate_model == "index-translate-9b"


# ---------------------------------------------------------------------------
# P1：SSE 先订阅后快照 + （类型+内容）去重
# ---------------------------------------------------------------------------


def test_sse_dedupes_overlap_between_subscribe_and_snapshot(client, tmp_path, monkeypatch):
    """事件恰在 subscribe 与 snapshot 之间到达：快照与队列重叠，去重后只出现一次。"""
    runner = JobRunner("x", JobOptions(mock=True), mock_backends(), client.app_state.manager.jobs_root)
    runner.status.state = "running"
    runner.status.current_stage = "translate"
    runner.status.stages["download"] = "done"
    runner.status.stages["translate"] = "running"
    manager = client.app_state.manager
    runner.add_listener(manager._make_emit_bridge(runner.job_id))
    manager.jobs[runner.job_id] = runner

    orig_snapshot = manager.snapshot_events

    def racy_snapshot(job_id):
        # 模拟竞态：订阅已挂上、快照尚未取，重复事件先进队列
        bridge = manager._make_emit_bridge(job_id)
        bridge({"type": "stage", "stage": "translate", "status": "running"})
        return orig_snapshot(job_id)

    monkeypatch.setattr(manager, "snapshot_events", racy_snapshot)

    bodies: list[str] = []

    def consume():
        with client.stream("GET", f"/jobs/{runner.job_id}/events") as resp:
            bodies.append(resp.read().decode("utf-8"))

    t = threading.Thread(target=consume, daemon=True)
    t.start()
    deadline = time.time() + 10
    while not manager.subscribers.get(runner.job_id):
        assert time.time() < deadline, "SSE 订阅未及时建立"
        time.sleep(0.02)
    # 终态事件结束流
    runner.emit({"type": "job", "state": "done", "outputs": None})
    t.join(timeout=10)
    assert not t.is_alive()
    events = _parse_sse(bodies[0])
    translate_running = [
        e for e in events
        if e.get("type") == "stage"
        and e.get("stage") == "translate"
        and e.get("status") == "running"
    ]
    assert len(translate_running) == 1  # 重叠事件被去重
    terminal = [e for e in events if e.get("type") == "job" and e.get("state") == "done"]
    assert len(terminal) == 1


# ---------------------------------------------------------------------------
# P2：POST /engine/update 的 ytdlp_info 走 asyncio.to_thread
# ---------------------------------------------------------------------------


def test_engine_update_managed_check_runs_off_event_loop(client, monkeypatch):
    threads: list[str] = []

    def fake_info():
        threads.append(threading.current_thread().name)
        return {"version": "1", "path": "/usr/local/bin/yt-dlp", "managed": False}

    monkeypatch.setattr(engine_mod, "ytdlp_info", fake_info)
    resp = client.post("/engine/update")
    assert resp.status_code == 409  # 非托管
    assert resp.json()["error"]["code"] == "ENGINE_UNMANAGED"
    # asyncio.to_thread 默认 executor 线程名前缀 asyncio_
    assert threads and threads[0].startswith("asyncio")


# ---------------------------------------------------------------------------
# P3：/engine/events 迟到订阅者补发缓存终态
# ---------------------------------------------------------------------------


def test_engine_events_replays_recent_terminal(client, monkeypatch):
    """更新完成后再订阅：10 分钟内补发缓存终态并结束流。"""
    monkeypatch.setattr(
        engine_mod,
        "ytdlp_info",
        lambda: {"version": "2026.09.15", "path": "/venv/bin/yt-dlp", "managed": True},
    )
    monkeypatch.setattr(engine_mod.sys, "prefix", "/venv")
    monkeypatch.setattr(engine_mod, "_pip_available", lambda: True)
    monkeypatch.setattr(
        engine_mod.subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    resp = client.post("/engine/update")
    assert resp.status_code == 200
    client.app_state.engine.thread.join(timeout=10)

    # 迟到订阅：更新已结束，仍能拿到终态
    resp = client.get("/engine/events")
    events = _parse_sse(resp.text)
    terminal = [e for e in events if e["type"] == "engine"]
    assert terminal and terminal[0]["ok"] is True


def test_engine_updater_caches_terminal_with_timestamp():
    updater = engine_mod.EngineUpdater()
    assert updater.last_terminal is None
    updater.emit({"type": "engine", "ok": True, "from": "a", "to": "b", "message": "m"})
    last = updater.last_terminal
    assert last is not None
    ts, event = last
    assert event["ok"] is True and abs(time.time() - ts) < 5


def test_engine_terminal_older_than_10min_not_replayed():
    """超过 10 分钟的缓存终态不满足补发条件。"""
    updater = engine_mod.EngineUpdater()
    updater.emit({"type": "engine", "ok": True, "from": "a", "to": "b", "message": "m"})
    with updater._lock:
        ts, event = updater._last_terminal
        updater._last_terminal = (ts - 700, event)  # 回溯到 10 分钟前
    last = updater.last_terminal
    assert last is not None
    assert (time.time() - last[0]) >= 600  # 端点的补发条件不再满足


# ---------------------------------------------------------------------------
# P4：StageError 失败写 job.log（error 级 log 事件）
# ---------------------------------------------------------------------------


def test_stage_error_logged_to_job_log(tmp_path, monkeypatch):
    def boom(ctx, source):
        raise StageError("DOWNLOAD_FAILED", "yt-dlp 炸了", "download")

    monkeypatch.setattr(download_mod, "run", boom)
    runner = JobRunner(
        "https://www.youtube.com/watch?v=12345678901",
        JobOptions(mock=True),
        mock_backends(),
        tmp_path / "j",
    )
    status = runner.run("https://www.youtube.com/watch?v=12345678901")
    assert status.state == "failed"
    log_text = (runner.job_dir / "job.log").read_text(encoding="utf-8")
    assert "[error]" in log_text
    assert "DOWNLOAD_FAILED: yt-dlp 炸了" in log_text


# ---------------------------------------------------------------------------
# P5：job.json 原子写
# ---------------------------------------------------------------------------


def test_save_atomic_no_tmp_residue(tmp_path):
    runner = JobRunner("x", JobOptions(mock=True), mock_backends(), tmp_path / "j")
    for _ in range(3):
        runner._save()
    assert not list(runner.job_dir.glob("*.tmp"))
    data = json.loads((runner.job_dir / "job.json").read_text(encoding="utf-8"))
    assert data["job_id"] == runner.job_id and "options" in data


def test_save_uses_os_replace(tmp_path, monkeypatch):
    import yt2zh.job as job_mod

    runner = JobRunner("x", JobOptions(mock=True), mock_backends(), tmp_path / "j")
    replaced: list[tuple] = []
    real_replace = job_mod.os.replace

    def spy(src, dst):
        replaced.append((Path(src).name, Path(dst).name))
        return real_replace(src, dst)

    monkeypatch.setattr(job_mod.os, "replace", spy)
    runner._save()
    assert replaced == [("job.json.tmp", "job.json")]


# ---------------------------------------------------------------------------
# P6：engine_status 并行探测 + PyPI TTL 缓存
# ---------------------------------------------------------------------------


def test_engine_status_probes_run_in_parallel(monkeypatch):
    def slow_ytdlp():
        time.sleep(0.4)
        return {"version": "1", "path": "/x", "managed": False}

    def slow_ffmpeg():
        time.sleep(0.4)
        return {"version": "7.1", "path": "/y"}

    def slow_latest():
        time.sleep(0.4)
        return "2"

    monkeypatch.setattr(engine_mod, "ytdlp_info", slow_ytdlp)
    monkeypatch.setattr(engine_mod, "ffmpeg_info", slow_ffmpeg)
    monkeypatch.setattr(engine_mod, "_latest_ytdlp_version_cached", slow_latest)
    t0 = time.monotonic()
    status = engine_mod.engine_status()
    elapsed = time.monotonic() - t0
    assert status["update"]["available"] is True
    # 串行需 ≥1.2s；并行应 <0.9s
    assert elapsed < 0.9


def test_latest_version_ttl_cache(monkeypatch):
    calls: list[int] = []

    def fake_latest():
        calls.append(1)
        return "2026.09.22"

    monkeypatch.setattr(engine_mod, "latest_ytdlp_version", fake_latest)
    engine_mod._clear_latest_cache()
    assert engine_mod._latest_ytdlp_version_cached() == "2026.09.22"
    assert engine_mod._latest_ytdlp_version_cached() == "2026.09.22"
    assert len(calls) == 1  # TTL 内不重复请求
    # 过期后重新请求
    with engine_mod._latest_cache_lock:
        engine_mod._latest_cache["ts"] -= engine_mod.LATEST_CACHE_TTL_SECONDS + 1
    assert engine_mod._latest_ytdlp_version_cached() == "2026.09.22"
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# P7：download 子进程 Popen + 轮询取消
# ---------------------------------------------------------------------------


def test_run_yt_dlp_cancel_terminates_process(monkeypatch):
    FakePopen.instances = []

    class BlockingPopen(FakePopen):
        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(self.cmd, timeout)

    monkeypatch.setattr(download_mod.subprocess, "Popen", BlockingPopen)
    monkeypatch.setattr(
        download_mod.shutil, "which", lambda name: "/usr/bin/yt-dlp"
    )
    with pytest.raises(JobCanceledError):
        download_mod.run_yt_dlp(["--version"], is_canceled=lambda: True)
    proc = FakePopen.instances[0]
    assert "terminate" in proc.calls
    assert "wait" in proc.calls
    assert "kill" not in proc.calls  # terminate 后 5s 内退出，无需 kill


def test_run_yt_dlp_cancel_kills_stubborn_process(monkeypatch):
    FakePopen.instances = []

    class StubbornPopen(FakePopen):
        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(self.cmd, timeout)

        def wait(self, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired(self.cmd, timeout)
            return 0

    monkeypatch.setattr(download_mod.subprocess, "Popen", StubbornPopen)
    monkeypatch.setattr(
        download_mod.shutil, "which", lambda name: "/usr/bin/yt-dlp"
    )
    with pytest.raises(JobCanceledError):
        download_mod.run_yt_dlp(["--version"], is_canceled=lambda: True)
    proc = FakePopen.instances[0]
    assert "terminate" in proc.calls and "kill" in proc.calls


def test_run_yt_dlp_success_path_unchanged(monkeypatch):
    FakePopen.instances = []

    def make(cmd, **kw):
        return FakePopen(cmd, stdout="ok", stderr="", returncode=0)

    monkeypatch.setattr(download_mod.subprocess, "Popen", make)
    monkeypatch.setattr(
        download_mod.shutil, "which", lambda name: "/usr/bin/yt-dlp"
    )
    download_mod.run_yt_dlp(["--version"])  # 不抛异常
    assert FakePopen.instances[0].cmd[0] == "/usr/bin/yt-dlp"


def test_run_cancellable_timeout_raises(monkeypatch):
    """超时语义与 subprocess.run 一致：TimeoutExpired 上抛。"""

    class HangingPopen(FakePopen):
        def communicate(self, timeout=None):
            if timeout is None:
                return ("", "")
            raise subprocess.TimeoutExpired(self.cmd, timeout)

    monkeypatch.setattr(download_mod.subprocess, "Popen", HangingPopen)
    with pytest.raises(subprocess.TimeoutExpired):
        download_mod._run_cancellable(["x"], timeout=0.1)


# ---------------------------------------------------------------------------
# MINOR：nsig 特征收紧 / 终态 emit 先于释放 busy / token compare_digest /
#        queued 崩溃恢复转 failed / unsubscribe 清理空条目
# ---------------------------------------------------------------------------


def test_nsig_marker_tightened(ctx_factory, monkeypatch):
    """裸「nsig」不再误判为过期；完整短语「nsig extraction」仍命中。"""
    FakePopen.instances = []

    def make(cmd, **kw):
        return FakePopen(
            cmd, stderr="[debug] nsig stats collected normally", returncode=1
        )

    monkeypatch.setattr(download_mod.subprocess, "Popen", make)
    monkeypatch.setattr(
        download_mod.shutil, "which", lambda name: "/usr/bin/yt-dlp"
    )
    ctx = ctx_factory()
    with pytest.raises(StageError) as exc_info:
        download_mod.run(ctx, "https://www.youtube.com/watch?v=12345678901")
    assert exc_info.value.code == "DOWNLOAD_FAILED"
    # 短语仍命中
    assert download_mod._is_ytdlp_outdated("ERROR: nsig extraction failed")


def test_terminal_emit_before_busy_release(monkeypatch):
    """终态事件发出时 busy 仍为 True（先 emit 后释放锁，不乱序）。"""
    monkeypatch.setattr(
        engine_mod,
        "ytdlp_info",
        lambda: {"version": "1", "path": "/venv/bin/yt-dlp", "managed": True},
    )
    monkeypatch.setattr(engine_mod.sys, "prefix", "/venv")
    monkeypatch.setattr(engine_mod, "_pip_available", lambda: True)
    monkeypatch.setattr(
        engine_mod.subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    updater = engine_mod.EngineUpdater()
    busy_at_terminal: list[bool] = []

    def listener(event):
        if event["type"] == "engine":
            busy_at_terminal.append(updater.busy)

    updater.add_listener(listener)
    updater.start()
    updater.thread.join(timeout=10)
    assert busy_at_terminal == [True]
    assert updater.busy is False


def test_auth_rejects_near_miss_token(tmp_path):
    app = create_app(jobs_root=tmp_path / "jobs", token="abcdef0123456789")
    c = TestClient(app)
    # 等长、仅末位不同：compare_digest 语义下同样 401
    resp = c.get("/jobs", headers={"X-YT2ZH-Token": "abcdef0123456788"})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "UNAUTHORIZED"


def test_manager_restore_marks_queued_as_failed(tmp_path):
    """崩溃前停在 queued 的任务恢复时转 failed（不再永远排队）。"""
    jobs_root = tmp_path / "jobs"
    runner = JobRunner("x", JobOptions(mock=True), mock_backends(), jobs_root)
    assert runner.status.state == "queued"  # 初始即 queued 并落盘

    app = create_app(jobs_root=jobs_root, token="t")
    restored = app.state.manager.jobs[runner.job_id]
    assert restored.status.state == "failed"
    assert restored.status.error is not None
    assert restored.status.error.code == "INTERNAL_ERROR"
    assert "sidecar 重启" in restored.status.error.message


def test_unsubscribe_removes_empty_entry(tmp_path):
    manager = JobManager(tmp_path / "jobs", token="t")
    runner = JobRunner("x", JobOptions(mock=True), mock_backends(), tmp_path / "j")
    manager.jobs[runner.job_id] = runner
    q = manager.subscribe(runner.job_id)
    assert runner.job_id in manager.subscribers
    manager.unsubscribe(runner.job_id, q)
    assert runner.job_id not in manager.subscribers  # 空 list 条目已清理


# ---------------------------------------------------------------------------
# R3：模型管理接口必须如实表达“由 oMLX 管理”，不能伪造下载成功
# ---------------------------------------------------------------------------


def test_models_endpoint_declares_external_inventory(client):
    resp = client.get("/models")
    assert resp.status_code == 200
    body = resp.json()
    assert body["managed_by"] == "external_services"
    assert body["services"] == {"omlx": "audio_and_legacy_text", "lmstudio": "text"}
    assert body["inventory_complete"] is False
    assert body["downloaded"] is None
    assert body["supported"]
    assert body["available"] == body["supported"]


def test_models_download_rejects_fake_sidecar_download(client):
    resp = client.post("/models/download", json={"name": "example/model"})
    assert resp.status_code == 501
    body = resp.json()
    assert body["error"]["code"] == "MODEL_DOWNLOAD_MANAGED_EXTERNALLY"
    assert "oMLX" in body["error"]["message"]
