"""pipeline 级边界测试：

- ASR 返回 0 段：明确失败语义（ASR_FAILED@transcribe），不崩溃不留半成品
- ASR 无词级时间戳：插值路径跑通完整 pipeline
- synthesize 断点续跑：已存在的 seg wav 跳过合成
- wavutil 立体声 downmix 正确性
"""

from __future__ import annotations

import wave
from pathlib import Path

from yt2zh import wavutil
from yt2zh.backends.base import Backends
from yt2zh.backends.mock import (
    MockASRBackend,
    MockTranslateBackend,
    MockTTSBackend,
)
from yt2zh.job import JobRunner
from yt2zh.schemas import JobOptions, Segment

from conftest import make_test_wav


class EmptyASR(MockASRBackend):
    def transcribe(self, audio):
        return []


class NoWordsASR(MockASRBackend):
    """返回无词级时间戳的多句段，触发插值断句路径。"""

    def transcribe(self, audio):
        duration = wavutil.wav_duration(audio)
        return [
            Segment(
                id=1,
                start=0.0,
                end=duration,
                text="First sentence here. Second sentence follows. Third one ends.",
            )
        ]


class CountingTTS(MockTTSBackend):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def synthesize(self, text, out_path, ref_audio, ref_text):
        self.calls += 1
        return super().synthesize(text, out_path, ref_audio, ref_text)


def _runner(tmp_path, backends, name="jobs"):
    src = str(make_test_wav(tmp_path / "in.wav", seconds=9.0))
    return (
        JobRunner(src, JobOptions(mock=True, output="m4a"), backends, tmp_path / name),
        src,
    )


def test_asr_zero_segments_fails_cleanly(tmp_path):
    """ASR 返回 0 段：明确报 ASR_FAILED，state=failed，不崩溃。"""
    backends = Backends(
        asr=EmptyASR(), translator=MockTranslateBackend(), tts=MockTTSBackend()
    )
    runner, src = _runner(tmp_path, backends)
    status = runner.run(src)
    assert status.state == "failed"
    assert status.error is not None
    assert status.error.code == "ASR_FAILED"
    assert status.error.stage == "transcribe"
    assert status.stages["transcribe"] == "failed"
    # 下游未启动
    assert status.stages["translate"] == "pending"


def test_asr_without_words_interpolation_pipeline(tmp_path):
    """无词级时间戳：插值断句路径完整跑通 pipeline。"""
    backends = Backends(
        asr=NoWordsASR(), translator=MockTranslateBackend(), tts=MockTTSBackend()
    )
    runner, src = _runner(tmp_path, backends)
    status = runner.run(src)
    assert status.state == "done", f"pipeline 失败: {status.error}"
    import json

    transcript = json.loads(
        (runner.job_dir / "03_transcript.json").read_text(encoding="utf-8")
    )
    assert len(transcript["segments"]) >= 3  # 插值切成 3 句
    for seg in transcript["segments"]:
        assert seg["words"] == []
        assert seg["end"] > seg["start"]
        assert "ASR_TIMING_ESTIMATED" in seg["quality_flags"]
    # 时间轴覆盖原文段
    assert transcript["segments"][0]["start"] == 0.0
    assert abs(transcript["segments"][-1]["end"] - 9.0) < 0.01


def test_synthesize_resume_skips_existing_wavs(tmp_path):
    """断点续跑粒度：已存在的 seg wav 跳过合成（不重发 TTS 请求）。"""
    tts = CountingTTS()
    backends = Backends(
        asr=MockASRBackend(), translator=MockTranslateBackend(), tts=tts
    )
    runner, src = _runner(tmp_path, backends)
    status = runner.run(src)
    assert status.state == "done"
    import json
    synthesis = json.loads((runner.job_dir / "05_synthesis.json").read_text())
    assert all(segment["tts_status"] == "generated" for segment in synthesis["segments"])
    total_calls = tts.calls
    assert total_calls > 0

    # 模拟中断：synthesize 标 pending、删 05_synthesis.json，但保留 05_audio
    runner.status.stages["synthesize"] = "pending"
    runner.status.stages["align"] = "pending"
    runner.status.stages["mux"] = "pending"
    (runner.job_dir / "05_synthesis.json").unlink()
    runner._save()

    status = runner.run(src)
    assert status.state == "done"
    assert tts.calls == total_calls  # 没有任何一句被重新合成


def test_wavutil_stereo_downmix():
    """立体声 downmix：各声道取平均（切片加速实现，结果与朴素循环一致）。"""
    import struct

    path = Path(wavutil.__file__).parent / "_test_stereo.wav"
    try:
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            # L=1000, R=-200 交替 → 均值 400
            frames = b"".join(
                struct.pack("<hh", 1000, -200) for _ in range(1600)
            )
            wf.writeframes(frames)
        sr, samples = wavutil.read_wav(path)
        assert sr == 16000
        assert len(samples) == 1600
        assert all(v == 400 for v in samples)
    finally:
        path.unlink(missing_ok=True)
