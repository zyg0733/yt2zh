"""schemas 单元测试：默认值、round-trip、契约字段一致性。"""

from yt2zh.schemas import (
    AlignArtifact,
    JobOptions,
    JobOutputs,
    JobStatus,
    Segment,
    STAGE_ORDER,
    StageResult,
    TranslationArtifact,
    Word,
)


def test_word_fields():
    w = Word(start=1.24, end=1.68, text="agents")
    assert w.model_dump() == {"start": 1.24, "end": 1.68, "text": "agents"}


def test_segment_defaults_are_null():
    """契约：text_zh/tts_*/align_* 未到达对应阶段时为 null。"""
    seg = Segment(id=1, start=0.0, end=4.32, text="Original English sentence.")
    assert seg.text_zh is None
    assert seg.speaker is None
    assert seg.words == []
    assert seg.tts_path is None
    assert seg.tts_duration is None
    assert seg.align_ratio is None
    assert seg.align_action is None


def test_segment_round_trip():
    seg = Segment(
        id=1,
        start=0.0,
        end=4.32,
        text="Original English sentence.",
        text_zh="中文翻译。",
        speaker="SPEAKER_00",
        words=[Word(start=1.24, end=1.68, text="agents")],
        tts_path="05_audio/seg_0001.wav",
        tts_duration=3.9,
        align_ratio=0.9,
        align_action="none",
    )
    seg2 = Segment.model_validate_json(seg.model_dump_json())
    assert seg2 == seg
    assert seg2.align_action == "none"


def test_source_window_round_trip_preserves_physical_interval_without_words():
    from yt2zh.schemas import SourceWindow
    seg = Segment(id=3, start=24.1, end=25.8, text="A source phrase.",
                  source_window=SourceWindow(index=4, start=24, end=32),
                  quality_flags=["ASR_TIMING_ESTIMATED"])
    restored = Segment.model_validate_json(seg.model_dump_json())
    assert restored == seg and restored.words == []
    assert restored.source_window.end == 32


def test_source_window_rejects_nonphysical_intervals():
    import pytest
    from pydantic import ValidationError
    from yt2zh.schemas import SourceWindow
    for start, end in ((-1, 2), (2, 2), (3, 1), (float("nan"), 2), (0, float("inf"))):
        with pytest.raises(ValidationError):
            SourceWindow(index=1, start=start, end=end)


def test_segment_align_action_enum():
    for action in ("none", "atempo", "rubberband", "rewrite", "pad"):
        Segment(id=1, start=0, end=1, text="x", align_action=action)


def test_job_options_defaults_match_contract():
    o = JobOptions()
    assert o.quality == "default"
    assert o.separate_vocals is False
    assert o.clone_voice is True
    assert o.voice_ref_path is None
    assert o.tts_backend == "qwen3_tts"
    assert o.asr_model == "mlx-community/whisper-large-v3-turbo"
    assert o.translate_model == "mlx-community/Qwen3-14B-4bit"
    assert o.max_chars_per_line == 20
    assert o.realign_subtitles is False
    assert o.output == "mp4"
    assert o.burn_subtitles is False
    assert o.mock is False


def test_job_status_defaults():
    s = JobStatus(job_id="abc", url="https://www.youtube.com/watch?v=x", job_dir="/tmp/abc")
    assert s.state == "queued"
    assert s.current_stage is None
    assert s.error is None
    assert set(s.stages.keys()) == set(STAGE_ORDER)
    assert all(v == "pending" for v in s.stages.values())
    assert s.created_at  # iso8601 非空


def test_artifact_models_round_trip():
    seg = Segment(id=1, start=0, end=1, text="a", text_zh="甲")
    t = TranslationArtifact(terms={"terms": []}, summary="s", segments=[seg])
    t2 = TranslationArtifact.model_validate_json(t.model_dump_json())
    assert t2.segments[0].text_zh == "甲"

    a = AlignArtifact(segments=[seg], dubbed_path="06_dubbed.wav", duration=12.0)
    assert AlignArtifact.model_validate_json(a.model_dump_json()).duration == 12.0


def test_stage_result():
    r = StageResult(artifacts=["03_transcript.json"], summary="ok")
    assert r.artifacts == ["03_transcript.json"]


def test_job_outputs_all_none_by_default():
    o = JobOutputs()
    assert o.video is None and o.audio is None
    assert o.srt_zh is None and o.srt_bilingual is None
