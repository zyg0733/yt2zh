"""Mock 端到端集成测试：本地合成测试音频 → 7 阶段 → dubbed wav + SRT。

断言（DEV_PLAN 测试策略）：
- 7 个阶段产物齐备（separate 默认 skipped）；
- SRT 时间轴单调递增、无重叠；
- 06_dubbed.wav 时长 ≈ 源时长（±5%）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from yt2zh import wavutil
from yt2zh.job import STAGE_ARTIFACTS, JobRunner
from yt2zh.backends.mock import mock_backends
from yt2zh.schemas import JobOptions

from conftest import make_test_wav

_SRT_TS = re.compile(r"(\d+):(\d+):(\d+),(\d+)")


def _to_seconds(m: re.Match) -> float:
    h, mnt, s, ms = (int(g) for g in m.groups())
    return h * 3600 + mnt * 60 + s + ms / 1000.0


def parse_srt(path: Path) -> list[tuple[float, float, str]]:
    content = path.read_text(encoding="utf-8")
    blocks = [b for b in content.strip().split("\n\n") if b.strip()]
    out = []
    for block in blocks:
        lines = block.strip().splitlines()
        assert len(lines) >= 3, f"SRT block 不完整: {block!r}"
        times = list(_SRT_TS.finditer(lines[1]))
        assert len(times) == 2, f"SRT 时间行非法: {lines[1]!r}"
        out.append((_to_seconds(times[0]), _to_seconds(times[1]), "\n".join(lines[2:])))
    return out


def assert_srt_timeline_valid(entries: list[tuple[float, float, str]]) -> None:
    assert entries, "SRT 为空"
    prev_end = 0.0
    for start, end, _ in entries:
        assert start >= prev_end - 1e-6, "时间轴重叠或倒退"
        assert end > start, "end 必须大于 start"
        prev_end = end


@pytest.fixture()
def e2e_job(tmp_path):
    src = make_test_wav(tmp_path / "speech.wav", seconds=12.0)
    options = JobOptions(mock=True, output="m4a")
    runner = JobRunner(str(src), options, mock_backends(), tmp_path / "jobs")
    status = runner.run(str(src))
    assert status.state == "done", f"pipeline 失败: {status.error}"
    return runner, src


def test_all_stage_artifacts_exist(e2e_job):
    runner, _ = e2e_job
    for stage in ("download", "transcribe", "translate", "synthesize", "align", "mux"):
        for rel in STAGE_ARTIFACTS[stage]:
            assert (runner.job_dir / rel).exists(), f"缺少产物 {rel}"
    assert runner.status.stages["separate"] == "skipped"
    # 05_audio 下每句一个 wav
    synthesis = json.loads((runner.job_dir / "05_synthesis.json").read_text(encoding="utf-8"))
    for seg in synthesis["segments"]:
        assert seg["tts_path"] and (runner.job_dir / seg["tts_path"]).exists()
        assert seg["tts_duration"] and seg["tts_duration"] > 0


def test_srt_monotonic_no_overlap(e2e_job):
    runner, _ = e2e_job
    for name in ("07_bilingual.srt", "07_subtitles.zh.srt"):
        entries = parse_srt(runner.job_dir / name)
        assert_srt_timeline_valid(entries)


def test_bilingual_srt_has_both_languages(e2e_job):
    runner, _ = e2e_job
    entries = parse_srt(runner.job_dir / "07_bilingual.srt")
    for _, _, text in entries:
        lines = text.splitlines()
        assert len(lines) == 2, "双语 SRT 每块应为英文+中文两行"
        assert any("一" <= ch <= "鿿" for ch in lines[1]), "第二行应为中文"


def test_dubbed_duration_matches_source(e2e_job):
    runner, src = e2e_job
    src_dur = wavutil.wav_duration(src)
    dub_dur = wavutil.wav_duration(runner.job_dir / "06_dubbed.wav")
    assert abs(dub_dur - src_dur) / src_dur < 0.05


def test_aligned_segments_have_ratio_and_action(e2e_job):
    runner, _ = e2e_job
    aligned = json.loads((runner.job_dir / "06_aligned.json").read_text(encoding="utf-8"))
    actions = set()
    for seg in aligned["segments"]:
        assert seg["align_ratio"] is not None and seg["align_ratio"] > 0
        assert seg["align_action"] in ("none", "atempo", "rubberband", "rewrite", "pad")
        actions.add(seg["align_action"])
    assert aligned["duration"] > 0


def test_translation_zh_present(e2e_job):
    runner, _ = e2e_job
    data = json.loads((runner.job_dir / "04_translation.json").read_text(encoding="utf-8"))
    assert data["terms"]["terms"], "术语库为空"
    for seg in data["segments"]:
        assert seg["text_zh"], f"seg {seg['id']} 缺译文"


def test_output_wav_and_outputs_json(e2e_job):
    runner, _ = e2e_job
    outputs = json.loads((runner.job_dir / "07_outputs.json").read_text(encoding="utf-8"))
    import shutil

    if shutil.which("ffmpeg"):
        # output=m4a 且 ffmpeg 可用 → 必须产出 AAC/m4a（不允许静默降级 wav）
        assert outputs["audio"] == "07_output.m4a"
        assert (runner.job_dir / "07_output.m4a").exists()
    else:
        assert outputs["audio"] == "07_output.wav"  # 无 ffmpeg → 音频兜底 + warn
        assert (runner.job_dir / "07_output.wav").exists()
    assert outputs["srt_zh"] == "07_subtitles.zh.srt"
    assert outputs["srt_bilingual"] == "07_bilingual.srt"


def test_determinism_same_input_same_output(tmp_path):
    """Mock 内容确定性；每个独立生成的修订身份必须不同（V7）。"""
    src = make_test_wav(tmp_path / "speech.wav", seconds=10.0)
    results = []
    revision_metadata = []
    for i in range(2):
        runner = JobRunner(
            str(src), JobOptions(mock=True, output="m4a"), mock_backends(),
            tmp_path / f"jobs{i}",
        )
        status = runner.run(str(src))
        assert status.state == "done"
        translation = json.loads((runner.job_dir / "04_translation.json").read_text(encoding="utf-8"))
        revision_metadata.append(translation.pop("_review"))
        results.append(
            (
                (runner.job_dir / "03_transcript.json").read_text(encoding="utf-8"),
                translation,
            )
        )
    assert results[0] == results[1]  # every model/content field still compared
    assert all(m["schema"] == 1 and m["number"] == 1 for m in revision_metadata)
    assert revision_metadata[0]["commit"] != revision_metadata[1]["commit"]
