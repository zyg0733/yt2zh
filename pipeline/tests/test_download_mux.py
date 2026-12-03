"""download / mux 阶段回归测试：

- download：本地 wav 归一化（ffmpeg 缺失时 wave 校验 + 清晰报错）；
  yt-dlp 产物 glob 过滤中间文件（.part/.ytdl/.fXXX）
- mux：format_timestamp 毫秒进位级联；m4a 输出（ffmpeg 可用时编码 AAC，
  不可用时 wav 兜底 + warn）；混流用 -t 时长而非 -shortest
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path

import pytest

from yt2zh import wavutil
from yt2zh.errors import StageError
from yt2zh.schemas import AlignArtifact, JobOptions, Segment
from yt2zh.stages import download, mux

from conftest import make_test_wav


# ---------------------------------------------------------------------------
# download：本地 wav 归一化
# ---------------------------------------------------------------------------


def _write_wav(path: Path, sr: int, channels: int, sampwidth: int, seconds: float = 0.5):
    n = int(sr * seconds)
    frame = b"\x00\x00" * channels if sampwidth == 2 else b"\x00" * sampwidth * channels
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sr)
        wf.writeframes(frame * n)


def test_local_wav_normalized_when_compliant_no_ffmpeg(ctx_factory, monkeypatch):
    """无 ffmpeg：16k/mono/16bit 本地 wav 直接通过（copy）。"""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    src = tmp = None
    ctx = ctx_factory()
    src = ctx.job_dir / "in.wav"
    make_test_wav(src, seconds=2.0)  # 16k mono 16bit
    result = download.run(ctx, str(src))
    out = ctx.job_dir / "01_source.wav"
    assert out.exists() and "01_source.wav" in result.artifacts
    preview = download.source_presentation.read_record(ctx.job_dir, str(src))
    assert preview["title"] == "in.wav" and preview["duration_seconds"] == 2
    assert "cover_jpeg" not in preview


def test_local_wav_bad_format_clear_error_no_ffmpeg(ctx_factory, monkeypatch):
    """无 ffmpeg：44.1k 立体声 wav → 清晰 DOWNLOAD_FAILED，不静默放行。"""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    ctx = ctx_factory()
    src = ctx.job_dir / "bad.wav"
    _write_wav(src, sr=44100, channels=2, sampwidth=2)
    with pytest.raises(StageError) as exc_info:
        download.run(ctx, str(src))
    assert exc_info.value.code == "DOWNLOAD_FAILED"
    assert exc_info.value.stage == "download"
    assert "44100" in exc_info.value.message or "格式不符" in exc_info.value.message


def test_local_wav_normalized_via_ffmpeg(ctx_factory, monkeypatch):
    """有 ffmpeg：本地 wav 也走 ffmpeg 归一化（不直接 copy）。"""
    calls: list[list[str]] = []

    def fake_ffmpeg(args, **kwargs):
        calls.append(args)
        # 模拟 ffmpeg 产出归一化 wav
        out = Path(args[-1])
        wavutil.write_wav(out, wavutil.sine(1.0))

    monkeypatch.setattr(shutil, "which", lambda name: "/fake/ffmpeg")
    monkeypatch.setattr(download, "run_ffmpeg", fake_ffmpeg)
    ctx = ctx_factory()
    src = ctx.job_dir / "hifi.wav"
    _write_wav(src, sr=44100, channels=2, sampwidth=2)
    download.run(ctx, str(src))
    assert calls, "本地 wav 必须走 ffmpeg 归一化而非直接 copy"
    args = calls[0]
    assert "-ac" in args and "1" in args and "-ar" in args and "16000" in args


def test_pick_downloaded_filters_intermediate_files(tmp_path):
    """yt-dlp 中间文件（.part/.ytdl/.fXXX）不得被选中。"""
    (tmp_path / "01_source.f401.mp4").write_bytes(b"x")  # 分段中间文件
    (tmp_path / "01_source.mp4.part").write_bytes(b"x")
    (tmp_path / "01_source.ytdl").write_bytes(b"x")
    assert download._pick_downloaded(tmp_path) is None
    (tmp_path / "01_source.webm").write_bytes(b"x")
    assert download._pick_downloaded(tmp_path).name == "01_source.webm"
    (tmp_path / "01_source.mp4").write_bytes(b"x")
    picked = download._pick_downloaded(tmp_path)
    assert picked.name in ("01_source.mp4", "01_source.webm")


def test_video_suffixes_unified_with_mux():
    """download/mux 视频后缀集合统一（含 .avi）。"""
    assert ".avi" in download.VIDEO_SUFFIXES
    assert mux.VIDEO_SUFFIXES == download.VIDEO_SUFFIXES


def _download_frame(payload, info=None):
    return "YT2ZH_DOWNLOAD:" + json.dumps(payload) + "\t" + json.dumps(info or {"vcodec": "avc1", "acodec": "none"})


def test_download_progress_is_current_track_bytes_with_speed_and_eta():
    events = []
    download._report_ytdlp_progress(_download_frame({"status": "downloading", "downloaded_bytes": 1024,
        "total_bytes": 4096, "speed": 2048.0, "eta": 61.2}), events.append)
    assert events == [{"type": "progress", "stage": "download", "done": 1024, "total": 4096,
        "message": "正在下载当前视频轨：1.0 KiB / 4.0 KiB · 2.0 KiB/s · 当前轨预计剩余 1:02"}]
    download._report_ytdlp_progress(_download_frame({"status": "finished", "downloaded_bytes": 4096,
        "total_bytes": 4096}), events.append)
    assert events[-1]["total"] == 0 and events[-1]["done"] == 0
    assert "当前视频轨传输完成" in events[-1]["message"]
    # A separate audio track starts independently, rather than turning the
    # completed video track into a completed download/validation stage.
    download._report_ytdlp_progress(_download_frame({"status": "downloading", "downloaded_bytes": 10,
        "total_bytes": 100}, {"vcodec": "none", "acodec": "mp4a"}), events.append)
    assert events[-1]["done"] == 10 and "当前音频轨" in events[-1]["message"]


@pytest.mark.parametrize("total", [None, "NA", 3, True, 2**64])
def test_download_progress_unknown_or_invalid_total_never_invents_percentage(total):
    events = []
    download._report_ytdlp_progress(_download_frame({"status": "downloading", "downloaded_bytes": 100,
        "total_bytes": total, "total_bytes_estimate": 200, "speed": None, "eta": None}), events.append)
    assert len(events) == 1 and events[0]["total"] == 0 and events[0]["done"] == 100
    assert "总大小未知" in events[0]["message"] and "剩余" not in events[0]["message"]


@pytest.mark.parametrize("line", ["private website log", "YT2ZH_DOWNLOAD:bad-json", "YT2ZH_DOWNLOAD:[]\t{}",
    _download_frame({"status": "downloading", "downloaded_bytes": True}),
    _download_frame({"status": "downloading", "downloaded_bytes": -1}),
    _download_frame({"status": "downloading", "downloaded_bytes": 2**64}),
    "YT2ZH_POSTPROCESS:[]", "YT2ZH_POSTPROCESS:{\"status\": []}", "x" * 65537],
    ids=["unrelated", "bad-json", "wrong-shape", "bool-bytes", "negative-bytes", "overflow-bytes", "wrong-post-shape", "wrong-post-status", "oversized"])
def test_download_progress_rejects_malformed_or_unrelated_tool_output(line):
    events = []
    download._report_ytdlp_progress(line, events.append)
    assert events == []


def test_download_progress_postprocessing_and_nonfinite_metrics_are_safe():
    events = []
    download._report_ytdlp_progress('YT2ZH_POSTPROCESS:{"status":"started","postprocessor":"Merger","private":"secret"}', events.append)
    assert events[-1]["message"] == "正在合并视频与音频轨" and events[-1]["total"] == 0
    download._report_ytdlp_progress(_download_frame({"status": "downloading", "downloaded_bytes": 100,
        "total_bytes": 200, "speed": float("nan"), "eta": float("inf"), "url": "private"}), events.append)
    assert "secret" not in json.dumps(events) and "private" not in json.dumps(events)
    assert "/s" not in events[-1]["message"] and "剩余" not in events[-1]["message"]


def test_ytdlp_progress_uses_bounded_allowlisted_machine_templates(monkeypatch):
    calls, events = [], []
    monkeypatch.setattr(download.shutil, "which", lambda _: "/locked/yt-dlp")
    def execute(args, **kwargs):
        calls.append(args)
        kwargs["on_stdout_line"](_download_frame({"status": "downloading", "downloaded_bytes": 1, "total_bytes": 4}))
        return subprocess.CompletedProcess(args, 0, "", "")
    monkeypatch.setattr(download, "_run_cancellable", execute)
    download.run_yt_dlp(["--no-playlist", "synthetic"], on_progress=events.append)
    args = calls[0]
    assert "--ignore-config" in args and "--no-plugin-dirs" in args and "--no-remote-components" in args
    assert "--newline" in args and "--progress" in args and "--progress-delta" in args
    templates = [args[index + 1] for index, item in enumerate(args) if item == "--progress-template"]
    assert len(templates) == 2 and all("%(progress)j" not in template and "%(info)j" not in template for template in templates)
    assert events[0]["done"] == 1 and events[0]["total"] == 4


def test_process_progress_is_live_while_both_pipes_are_drained():
    received = []
    started = time.monotonic()
    code = "import sys,time;print('first',flush=True);sys.stderr.write('x'*131072);sys.stderr.flush();time.sleep(1.2);print('second',flush=True)"
    result = download._run_cancellable([sys.executable, "-u", "-c", code], timeout=5,
        on_stdout_line=lambda line: received.append((line, time.monotonic() - started)))
    assert result.returncode == 0 and len(result.stderr) == 131072
    assert [line for line, _ in received] == ["first", "second"]
    assert received[0][1] < 1.1 and received[1][1] >= 1.1


def test_process_progress_frames_partial_lines_once_and_discards_oversized_frames(monkeypatch):
    received = []
    first = b"first\npar"
    second = first + b"tial\n" + b"x" * 65537
    final = second + b"\nlast"
    class Process:
        returncode = 0
        def __init__(self, *args, **kwargs): self.polls = 0
        def communicate(self, timeout=None):
            self.polls += 1
            if self.polls == 1: raise subprocess.TimeoutExpired("synthetic", timeout, output=first)
            if self.polls == 2: raise subprocess.TimeoutExpired("synthetic", timeout, output=second)
            return final, b""
    monkeypatch.setattr(download.subprocess, "Popen", Process)
    download._run_cancellable(["synthetic"], timeout=5, on_stdout_line=received.append)
    assert received == ["first", "partial", "last"]


def test_live_progress_cancellation_reaps_child(monkeypatch):
    from yt2zh.errors import JobCanceledError
    original_popen = subprocess.Popen
    children, received = [], []
    def start(*args, **kwargs):
        child = original_popen(*args, **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(download.subprocess, "Popen", start)
    started = time.monotonic()
    with pytest.raises(JobCanceledError):
        download._run_cancellable([sys.executable, "-u", "-c", "import time;print('ready',flush=True);time.sleep(10)"],
            timeout=5, is_canceled=lambda: bool(received), on_stdout_line=received.append)
    assert time.monotonic() - started < 3 and received == ["ready"]
    assert children[0].poll() is not None


# ---------------------------------------------------------------------------
# mux：format_timestamp 进位级联
# ---------------------------------------------------------------------------


def test_format_timestamp_ms_carry_cascades():
    assert mux.format_timestamp(59.9996) == "00:01:00,000"  # 非法 00:00:60,000 修复
    assert mux.format_timestamp(3599.9997) == "01:00:00,000"
    assert mux.format_timestamp(0.0) == "00:00:00,000"
    assert mux.format_timestamp(1.5) == "00:00:01,500"
    assert mux.format_timestamp(-1.0) == "00:00:00,000"
    assert mux.format_timestamp(3661.001) == "01:01:01,001"


# ---------------------------------------------------------------------------
# mux：m4a 输出与兜底 warn、-t 时长
# ---------------------------------------------------------------------------


def _prepare_mux_ctx(ctx_factory, output="m4a", duration=4.0):
    ctx = ctx_factory(options=JobOptions(mock=True, output=output))
    dubbed = ctx.job_dir / "06_dubbed.wav"
    wavutil.write_wav(dubbed, wavutil.sine(duration))
    seg = Segment(id=1, start=0.0, end=duration, text="Hello.", text_zh="你好。")
    artifact = AlignArtifact(segments=[seg], dubbed_path="06_dubbed.wav", duration=duration)
    (ctx.job_dir / "06_aligned.json").write_text(
        artifact.model_dump_json(indent=2), encoding="utf-8"
    )
    return ctx


def test_mux_m4a_encoded_when_ffmpeg(ctx_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg 不可用")
    ctx = _prepare_mux_ctx(ctx_factory, output="m4a")
    result = mux.run(ctx)
    outputs = json.loads((ctx.job_dir / "07_outputs.json").read_text(encoding="utf-8"))
    assert outputs["audio"] == "07_output.m4a"
    assert (ctx.job_dir / "07_output.m4a").exists()
    # 兜底 wav 不应同时出现
    assert not (ctx.job_dir / "07_output.wav").exists()


def test_mux_m4a_falls_back_to_wav_with_warn(ctx_factory, monkeypatch):
    """无 ffmpeg 时 m4a 请求必须 warn 并兜底 wav（不得静默降级）。"""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    ctx = _prepare_mux_ctx(ctx_factory, output="m4a")
    mux.run(ctx)
    outputs = json.loads((ctx.job_dir / "07_outputs.json").read_text(encoding="utf-8"))
    assert outputs["audio"] == "07_output.wav"
    warns = [e for e in ctx_factory.events if e.get("level") == "warn"]
    assert any("m4a" in e["message"] and "回退" in e["message"] for e in warns)


def test_mux_mp4_uses_explicit_duration_not_shortest(ctx_factory, monkeypatch):
    """混流使用 -t <时长> 而非不可靠的 -shortest。"""
    calls: list[tuple] = []

    def fake_mux(video, dubbed, out, duration=None):
        calls.append((video, dubbed, out, duration))
        Path(out).write_bytes(b"fake mp4")

    monkeypatch.setattr(shutil, "which", lambda name: "/fake/ffmpeg")
    monkeypatch.setattr(mux, "run_ffmpeg_mux", fake_mux)
    ctx = _prepare_mux_ctx(ctx_factory, output="mp4", duration=4.0)
    (ctx.job_dir / "01_source.avi").write_bytes(b"fake video")  # .avi 也应识别
    result = mux.run(ctx)
    outputs = json.loads((ctx.job_dir / "07_outputs.json").read_text(encoding="utf-8"))
    assert outputs["video"] == "07_output.mp4"
    assert calls and calls[0][0].name == "01_source.avi"
    assert abs(calls[0][3] - 4.0) < 0.01  # 时长 = 配音轨时长


def test_run_ffmpeg_mux_uses_t_flag(monkeypatch, tmp_path):
    """真实 ffmpeg 调用参数含 -t 且不含 -shortest。"""
    captured: list[list[str]] = []

    class FakeProc:
        returncode = 0
        stderr = ""

    def fake_run(args, **kwargs):
        captured.append(args)
        return FakeProc()

    monkeypatch.setattr(shutil, "which", lambda name: "/fake/ffmpeg")
    monkeypatch.setattr(mux.subprocess, "run", fake_run)
    mux.run_ffmpeg_mux(tmp_path / "v.mp4", tmp_path / "d.wav", tmp_path / "o.mp4", duration=12.345)
    args = captured[0]
    assert "-t" in args and "12.345" in args
    assert "-shortest" not in args


def test_official_cover_uses_bounded_same_video_jpeg_and_never_follows_redirects(monkeypatch):
    from yt2zh import source_presentation as display
    url = "https://youtu.be/mockSrc0--A"
    info = {"id": "mockSrc0--A", "thumbnail": "https://i.ytimg.com/vi/mockSrc0--A/hqdefault.jpg?secret=abc"}
    requests = []

    class Connection:
        status = 200
        content = b"jpeg data"
        def __init__(self, host, timeout): assert host == "i.ytimg.com" and timeout == 2
        def request(self, method, path): requests.append((method, path))
        def getresponse(self): return self
        def getheader(self, key, default): return "image/jpeg"
        def read(self, n): return self.content[:n]
        def close(self): pass

    monkeypatch.setattr(display.http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr(display, "_render_jpeg", lambda args, picture=None: picture)
    assert display.make_record("valid", 10**400) == {"title": "valid"}
    assert display.youtube_cover(url, info) == b"jpeg data"
    assert requests == [("GET", "/vi/mockSrc0--A/mqdefault.jpg")]
    for invalid in (dict(info, id="other"), dict(info, thumbnail="https://example.org/vi/mockSrc0--A/mqdefault.jpg"),
                    dict(info, thumbnail="https://i.ytimg.com/vi/another_id/hqdefault.jpg")):
        assert display.youtube_cover(url, invalid) is None
    assert len(requests) == 1
    Connection.status = 302
    assert display.youtube_cover(url, info) is None and len(requests) == 2
    Connection.status = 200
    Connection.content = b"x" * (128 * 1024 + 1)
    assert display.youtube_cover(url, info) is None
