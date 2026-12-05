"""契约测试：pydantic 模型与 API_CONTRACT.md 示例字段一致、JSON round-trip、SSE 事件类型枚举。"""

import json

import pytest
from pydantic import ValidationError

from yt2zh.schemas import (
    HeartbeatEvent,
    JobEvent,
    JobOptions,
    JobStatus,
    LogEvent,
    ProgressEvent,
    QueueEvent,
    Segment,
    SSE_EVENT_TYPES,
    StageEvent,
    Word,
)

# API_CONTRACT.md §1 中的示例 JSON
WORD_JSON = {"start": 1.24, "end": 1.68, "text": "agents"}

SEGMENT_JSON = {
    "id": 1,
    "start": 0.0,
    "end": 4.32,
    "text": "Original English sentence.",
    "text_zh": "中文翻译。",
    "speaker": "SPEAKER_00",
    "words": [WORD_JSON],
    "tts_path": "05_audio/seg_0001.wav",
    "tts_duration": 3.9,
    "align_ratio": 0.9,
    "align_action": "none",
}

JOB_OPTIONS_JSON = {
    "quality": "default",
    "separate_vocals": False,
    "clone_voice": True,
    "voice_ref_path": None,
    "voice_ref_text": None,
    "tts_backend": "qwen3_tts",
    "tts_model": None,
    "rewrite_model": None,
    "asr_model": "mlx-community/whisper-large-v3-turbo",
    "translate_model": "mlx-community/Qwen3-14B-4bit",
    "max_chars_per_line": 20,
    "realign_subtitles": False,
    "output": "mp4",
    "burn_subtitles": False,
    "mock": False,
    "backend_mode": "omlx",
    # 契约 v2 §1 增量：可选，默认 null
    "omlx_base_url": None,
}

JOB_STATUS_JSON = {
    "job_id": "uuid",
    "url": "https://www.youtube.com/watch?v=x",
    "title": "...",
    "state": "queued",
    "current_stage": "transcribe",
    "stages": {
        "download": "done",
        "separate": "skipped",
        "transcribe": "running",
        "translate": "pending",
        "synthesize": "pending",
        "align": "pending",
        "mux": "pending",
    },
    "job_dir": "/abs/path",
    "error": None,
    "runtime_wait": None,
    "created_at": "2025-01-01T00:00:00+00:00",
}

# 契约 §1 SSE 示例事件
SSE_EXAMPLES = [
    {"type": "stage", "stage": "transcribe", "status": "running"},
    {"type": "progress", "stage": "synthesize", "done": 12, "total": 87, "message": "seg_0012"},
    {"type": "log", "level": "info", "message": "..."},
    {"type": "stage", "stage": "mux", "status": "done"},
    {
        "type": "job",
        "state": "done",
        "outputs": {
            "video": "...",
            "audio": "...",
            "srt_zh": "...",
            "srt_bilingual": "...",
        },
    },
    {
        "type": "queue",
        "status": "waiting",
        "resource": "inference",
        "reason": "等待本地模型推理资源",
        "position": 1,
    },
    {"type": "heartbeat"},
]


def test_word_contract_example():
    w = Word.model_validate(WORD_JSON)
    assert w.model_dump() == WORD_JSON


def test_segment_contract_example_round_trip():
    seg = Segment.model_validate(SEGMENT_JSON)
    dumped = json.loads(seg.model_dump_json())
    for key, value in SEGMENT_JSON.items():
        assert dumped[key] == value, f"字段 {key} 不一致"
    assert "asr_readings" not in dumped
    alternatives = [{"selected": "routes", "alternate": "roots"}]
    reviewed = Segment.model_validate({**SEGMENT_JSON, "asr_readings": alternatives})
    assert json.loads(reviewed.model_dump_json())["asr_readings"] == alternatives


def test_segment_and_options_field_names_v9():
    """Freeze field names including the optional alternatives from ASR review."""
    assert set(Segment.model_fields) == {
        "id", "start", "end", "text", "text_zh", "speaker", "words", "source_window",
        "tts_path", "tts_duration", "align_ratio", "align_action",
        "tts_status", "quality_flags", "asr_readings", "rendered_start", "rendered_end",
    }
    assert set(JobOptions.model_fields) == {
        "quality", "separate_vocals", "clone_voice", "voice_ref_path", "voice_ref_text",
        "voice_ref_start_frame", "voice_ref_end_frame", "voice_ref_token", "voice_ref_processing",
        "tts_backend", "asr_model", "translate_model", "max_chars_per_line",
        "tts_model", "rewrite_model",
        "realign_subtitles", "forced_alignment", "output", "burn_subtitles", "embed_subtitles", "subtitle_input_path", "mock",
        "backend_mode",
        # 契约 v2 §1 与 v5 的明确增量，旧字段仍冻结
        "omlx_base_url", "priority",
        "text_backend", "lmstudio_base_url", "translate_quantization", "rewrite_quantization",
        "config_version", "services", "asr_max_chars", "translation_max_chars", "refresh_source", "source_audio_tail",
        "review_before_tts", "review_before_translate", "source_audio_head", "manual_glossary",
    }
    assert set(JobStatus.model_fields) == {
        "job_id", "url", "title", "state", "current_stage", "stages",
        "job_dir", "error", "runtime_wait", "created_at", "review_checkpoint", "output_format", "subtitle_imported",
        "source_review_checkpoint", "review_checkpoint_kind", "source_preview",
    }


def test_job_options_contract_example():
    from yt2zh.providers import local_service_config
    current = {**JOB_OPTIONS_JSON, "config_version": 2, "services": local_service_config().model_dump()}
    options = JobOptions.model_validate(current)
    assert JobOptions.model_validate_json(options.model_dump_json()) == options
    assert options.config_version == 2
    assert options.services.roles["asr"].model_id == "Qwen3-ASR-1.7B-8bit"
    assert options.services.roles["translate"].provider_id == "text"
    assert options.services.roles["rewrite"].model_id == "index-homura-9b"
    assert options.priority == "normal"


def test_four_model_options_roundtrip_and_optional_blank_ids():
    from yt2zh.schemas import OMLX_FOUR_MODEL_DEFAULTS
    options = JobOptions(**OMLX_FOUR_MODEL_DEFAULTS, voice_ref_text="  Synthetic reference.  ")
    assert JobOptions.model_validate_json(options.model_dump_json()) == options
    assert options.voice_ref_text == "Synthetic reference."
    assert JobOptions(tts_model="  ", rewrite_model="").tts_model is None
    assert JobOptions(tts_model="  ", rewrite_model="").rewrite_model is None


@pytest.mark.parametrize("field", ["tts_model", "rewrite_model"])
@pytest.mark.parametrize("bad", ["bad\nmodel", "bad\x00model", "x" * 257])
def test_optional_model_ids_reject_control_characters_and_unbounded_text(field, bad):
    with pytest.raises(ValidationError):
        JobOptions(**{field: bad})


def test_job_status_contract_example():
    s = JobStatus.model_validate(JOB_STATUS_JSON)
    assert s.current_stage == "transcribe"
    assert s.stages["separate"] == "skipped"
    assert json.loads(s.model_dump_json())["stages"] == JOB_STATUS_JSON["stages"]
    assert s.source_preview is None and "source_preview" not in s.model_dump()
    preview = {"title": "Example", "duration_seconds": 12.5, "cover_sha256": "a" * 64}
    with_preview = JobStatus.model_validate({**JOB_STATUS_JSON, "source_preview": preview})
    assert json.loads(with_preview.model_dump_json())["source_preview"] == preview


@pytest.mark.parametrize("payload", SSE_EXAMPLES)
def test_sse_event_examples_parse(payload):
    model = SSE_EVENT_TYPES[payload["type"]]
    event = model.model_validate(payload)
    assert event.model_dump()["type"] == payload["type"]


def test_sse_event_type_enum_v3():
    """契约 v3：新增 queue，用于 Runtime 排队可观测性。"""
    assert set(SSE_EVENT_TYPES) == {"stage", "progress", "log", "job", "queue", "heartbeat", "inference"}
    assert StageEvent(stage="mux", status="done").type == "stage"
    assert ProgressEvent(stage="align", done=1, total=2).type == "progress"
    assert LogEvent(level="warn", message="m").type == "log"
    assert JobEvent(state="done").type == "job"
    assert QueueEvent(status="waiting", resource="inference", position=1).type == "queue"
    assert HeartbeatEvent().type == "heartbeat"


def test_invalid_enum_rejected():
    with pytest.raises(ValidationError):
        JobOptions(quality="ultra")
    with pytest.raises(ValidationError):
        JobStatus(
            job_id="x", url="u", job_dir="/tmp", state="exploded"  # type: ignore[arg-type]
        )
