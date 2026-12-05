"""全部数据结构的 pydantic 模型，与 docs/API_CONTRACT.md 一一对应（v1 契约冻结）。"""

from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Literal, Optional, Union

from pydantic import BaseModel, Field, StrictBool, StrictInt, field_validator, model_validator
from yt2zh.providers import ServiceConfig, local_service_config, GGUF_QUANTIZATIONS
from yt2zh.translation_glossary import GlossaryTerm, canonical_glossary

# ---------------------------------------------------------------------------
# 枚举（契约冻结项）
# ---------------------------------------------------------------------------

Quality = Literal["default", "high"]
JobState = Literal["queued", "running", "paused", "awaiting_review", "done", "failed", "canceled"]
StageName = Literal[
    "download", "separate", "transcribe", "translate", "synthesize", "align", "mux"
]
StageStatus = Literal["pending", "running", "done", "failed", "skipped"]
AlignAction = Literal["none", "atempo", "rubberband", "rewrite", "pad"]
TTSBackendName = Literal["qwen3_tts", "f5_tts", "indextts2", "mock"]
BackendMode = Literal["omlx", "embedded", "mock"]
TextBackend = Literal["omlx", "lmstudio"]

OutputFormat = Literal["mp4", "m4a", "wav", "srt"]
LogLevel = Literal["info", "warn", "error"]
RuntimeResourceName = Literal["inference", "media_cpu", "download"]
QueueStatus = Literal["waiting", "acquired"]

# quality="high" 档位的默认模型映射（ARCHITECTURE 选型表：高质量档）。
# 仅在用户未显式指定对应模型字段时由 server 层套用。
HIGH_QUALITY_DEFAULTS: dict[str, str] = {
    "asr_model": "mlx-community/whisper-large-v3",
    "translate_model": "mlx-community/Qwen3-32B-8bit",
}

# Explicit defaults for NEW oMLX jobs. Persisted jobs retain their model IDs;
# missing additive fields below keep the legacy backend mapping/rewrite path.
OMLX_FOUR_MODEL_DEFAULTS: dict[str, str] = {
    "asr_model": "Qwen3-ASR-1.7B-8bit",
    "translate_model": "Index-Translate-9B-oQ4",
    "rewrite_model": "Index-Homura-9B-oQ4",
    "tts_model": "Qwen3-TTS-12Hz-1.7B-Base-8bit",
}

# Only newly created App/CLI tasks select the dual-service profile. API calls
# and restored job snapshots with absent additive fields keep their old route.
DUAL_SERVICE_DEFAULTS: dict[str, str] = {
    "asr_model": "Qwen3-ASR-1.7B-8bit",
    "tts_model": "Qwen3-TTS-12Hz-1.7B-Base-8bit",
    "text_backend": "lmstudio",
    "translate_model": "index-translate-9b",
    "rewrite_model": "index-homura-9b",
    "translate_quantization": "Q4_K_S",
    "rewrite_quantization": "Q4_K_S",
}

STAGE_ORDER: list[str] = [
    "download",
    "separate",
    "transcribe",
    "translate",
    "synthesize",
    "align",
    "mux",
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# 核心数据结构（契约 §1）
# ---------------------------------------------------------------------------


class Word(BaseModel):
    start: float
    end: float
    text: str


class SourceWindow(BaseModel):
    """An actual PCM interval supplied to ASR, never a word-time claim."""

    model_config = {"extra": "forbid"}
    index: int = Field(ge=1)
    start: float = Field(ge=0, allow_inf_nan=False)
    end: float = Field(gt=0, allow_inf_nan=False)
    method: Literal["pcm_energy_v1"] = "pcm_energy_v1"

    @model_validator(mode="after")
    def ordered_interval(self):
        if not math.isfinite(self.start) or not math.isfinite(self.end) or self.end <= self.start:
            raise ValueError("ASR源窗口时间无效")
        return self


class SourceAudioHead(BaseModel):
    """Explicit source-bound intro that remains original audio, never narration."""
    model_config = {"extra": "forbid"}
    source_sha256: str = Field(strict=True, pattern=r"^[0-9a-f]{64}$")
    end: float = Field(gt=0, allow_inf_nan=False)
    kind: Literal["user_confirmed_non_speech"] = "user_confirmed_non_speech"

    @field_validator("end", mode="before")
    @classmethod
    def numeric_end(cls, value):
        if type(value) not in (int, float):
            raise ValueError("片头边界必须是有限正秒数")
        return value


class SourceAudioTail(BaseModel):
    """A source-bound tail explicitly confirmed by the user as non-speech."""

    model_config = {"extra": "forbid"}
    source_sha256: str = Field(strict=True, pattern=r"^[0-9a-f]{64}$")
    start: float = Field(ge=0, allow_inf_nan=False)
    kind: Literal["user_confirmed_non_speech"] = "user_confirmed_non_speech"
    prefix_cache_token: Optional[str] = Field(default=None, strict=True, pattern=r"^[0-9a-f]{64}$")

    @field_validator("start", mode="before")
    @classmethod
    def numeric_start(cls, value):
        if type(value) not in (int, float):
            raise ValueError("人工确认尾段起点必须是有限数字")
        return value


class ASRReading(BaseModel):
    selected: str = Field(min_length=1, max_length=65, pattern=r"^[A-Za-z]+(?: [A-Za-z]+)?$")
    alternate: str = Field(min_length=1, max_length=65, pattern=r"^[A-Za-z]+(?: [A-Za-z]+)?$")


class Segment(BaseModel):
    """转写/翻译/合成的最小单元。"""

    id: int
    start: float
    end: float
    text: str
    text_zh: Optional[str] = None
    speaker: Optional[str] = None
    words: list[Word] = Field(default_factory=list)
    source_window: Optional[SourceWindow] = None
    asr_readings: list[ASRReading] = Field(default_factory=list, max_length=8, exclude_if=lambda value: not value)
    tts_path: Optional[str] = None
    tts_duration: Optional[float] = None
    align_ratio: Optional[float] = None
    align_action: Optional[AlignAction] = None
    # V8: generated-speech provenance, not a perceptual quality score.
    tts_status: Literal["unknown", "generated", "silence_fallback", "cached_unverified"] = "unknown"
    quality_flags: list[str] = Field(default_factory=list)
    rendered_start: Optional[float] = None
    rendered_end: Optional[float] = None


class JobOptions(BaseModel):
    model_config = {"extra": "forbid"}
    config_version: Literal[2] = 2
    services: ServiceConfig = Field(default_factory=local_service_config)
    source_audio_tail: Optional[SourceAudioTail] = None
    source_audio_head: Optional[SourceAudioHead] = Field(default=None, exclude_if=lambda value: value is None)
    refresh_source: bool = False
    review_before_tts: StrictBool = False
    review_before_translate: StrictBool = False
    priority: Literal["low", "normal", "high"] = "normal"
    quality: Quality = "default"
    separate_vocals: bool = False
    clone_voice: bool = True
    voice_ref_path: Optional[str] = None
    voice_ref_text: Optional[str] = Field(default=None, max_length=4096)
    voice_ref_start_frame: StrictInt | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    voice_ref_end_frame: StrictInt | None = Field(default=None, gt=0, exclude_if=lambda value: value is None)
    voice_ref_token: str | None = Field(default=None, strict=True, pattern=r"^[a-f0-9]{64}$",
                                       exclude_if=lambda value: value is None)
    voice_ref_processing: str | None = Field(default=None, strict=True, pattern=r"^[a-f0-9]{64}$",
                                            exclude_if=lambda value: value is None)
    tts_backend: TTSBackendName = "qwen3_tts"
    tts_model: Optional[str] = Field(default=None, max_length=256)
    rewrite_model: Optional[str] = Field(default=None, max_length=256)
    asr_model: str = "mlx-community/whisper-large-v3-turbo"
    translate_model: str = "mlx-community/Qwen3-14B-4bit"
    max_chars_per_line: int = Field(default=20, ge=8, le=120)
    asr_max_chars: int = Field(default=160, ge=8, le=240,
                               description="原文分段字符目标，含空格与标点；完整句可至3倍目标，极长句按完整词切分")
    translation_max_chars: int = Field(default=20, ge=8, le=240)
    manual_glossary: list[GlossaryTerm] | None = Field(default=None, exclude_if=lambda value: value is None)
    realign_subtitles: bool = False
    forced_alignment: Literal["dubbed", "source_and_dubbed"] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    output: OutputFormat = "mp4"
    subtitle_input_path: str | None = Field(default=None, strict=True, min_length=1, max_length=4096,
                                           exclude_if=lambda value: value is None)
    embed_subtitles: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    burn_subtitles: bool = False
    mock: bool = False
    # 外部执行统一由 services 四角色绑定；mock 是显式测试模式。
    # embedded 值在执行边界拒绝，不提供内置模型或自动回退。
    backend_mode: BackendMode = "omlx"
    # 以下平面字段只用于界面展示/内部计算；不参与端点或模型路由。
    # 新任务与持久任务必须提供版本化 services，不恢复旧单服务配置。
    omlx_base_url: Optional[str] = None
    text_backend: TextBackend = "omlx"
    lmstudio_base_url: Optional[str] = None
    # Explicit, unverified-by-inventory configuration hints for working-set
    # admission; these are not measurements of a service's loaded weights.
    translate_quantization: Optional[str] = Field(default=None, max_length=16)
    rewrite_quantization: Optional[str] = Field(default=None, max_length=16)

    @field_validator("translate_quantization", "rewrite_quantization")
    @classmethod
    def clean_quantization(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        value = value.strip().upper()
        if value not in GGUF_QUANTIZATIONS:
            raise ValueError("不支持的 GGUF 量化提示")
        return value

    @field_validator("tts_model", "rewrite_model")
    @classmethod
    def clean_optional_model_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        value = value.strip()
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("模型 ID 不能包含控制字符")
        return value

    @field_validator("voice_ref_text")
    @classmethod
    def clean_reference_text(cls, value: Optional[str]) -> Optional[str]:
        return (value.strip() or None) if value is not None else None

    @field_validator("manual_glossary", mode="before")
    @classmethod
    def clean_manual_glossary(cls, value):
        if value is None:
            return None
        return canonical_glossary(value) or None

    @field_validator("subtitle_input_path")
    @classmethod
    def clean_subtitle_path(cls, value):
        if value is not None and (not value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ValueError("SRT 文件路径无效")
        return value

    @model_validator(mode="after")
    def exclusive_timing_protocols(self):
        if (self.voice_ref_start_frame is None) != (self.voice_ref_end_frame is None):
            raise ValueError("参考音频起止帧必须同时提供")
        if self.voice_ref_start_frame is not None:
            if self.voice_ref_start_frame >= self.voice_ref_end_frame:
                raise ValueError("参考音频结束帧必须大于开始帧")
        if self.voice_ref_start_frame is not None or self.voice_ref_token is not None:
            if not self.voice_ref_path or not self.voice_ref_path.strip():
                raise ValueError("参考音频范围或校验令牌需要参考音频路径")
        if self.voice_ref_processing is not None:
            if not self.clone_voice or self.voice_ref_start_frame != 0 or self.voice_ref_token is None:
                raise ValueError("处理参考必须启用克隆并绑定完整有效参考区间")
        if self.forced_alignment is not None and self.realign_subtitles:
            raise ValueError("已知文本强制对齐与配音后二次ASR不可同时选择")
        if self.source_audio_head is not None and self.source_audio_tail is not None:
            if (self.source_audio_head.source_sha256 != self.source_audio_tail.source_sha256
                    or self.source_audio_head.end >= self.source_audio_tail.start):
                raise ValueError("已确认片头与尾段必须绑定同一源，且保留有效正文区间")
        return self


class ErrorInfo(BaseModel):
    code: str
    message: str
    stage: Optional[StageName] = None


class RuntimeWaitInfo(BaseModel):
    resource: RuntimeResourceName
    reason: str
    position: int = Field(ge=1)
    queued_at: str = Field(default_factory=utc_now_iso)
    required_memory_gb: Optional[float] = None
    available_memory_gb: Optional[float] = None
    models: list[str] = Field(default_factory=list)


class PreDubbingReviewCheckpoint(BaseModel):
    model_config = {"extra": "forbid"}
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision_number: int = Field(ge=1)
    approved: StrictBool = False


class SourceReviewCheckpoint(BaseModel):
    model_config = {"extra": "forbid"}
    kind: Literal["source"] = "source"
    token: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")
    source_revision: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")
    source_revision_number: StrictInt = Field(ge=0)
    glossary_token: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")
    approved: StrictBool = False


class SourcePreview(BaseModel):
    title: str | None = Field(default=None, max_length=500)
    duration_seconds: float | None = Field(default=None, gt=0, le=10**9, allow_inf_nan=False)
    cover_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class JobStatus(BaseModel):
    source_preview: SourcePreview | None = Field(default=None, exclude_if=lambda value: value is None)
    job_id: str
    url: str
    title: Optional[str] = None
    state: JobState = "queued"
    current_stage: Optional[StageName] = None
    stages: dict[str, StageStatus] = Field(
        default_factory=lambda: {s: "pending" for s in STAGE_ORDER}
    )
    job_dir: str
    error: Optional[ErrorInfo] = None
    runtime_wait: Optional[RuntimeWaitInfo] = None
    review_checkpoint: Optional[PreDubbingReviewCheckpoint] = None
    source_review_checkpoint: Optional[SourceReviewCheckpoint] = None
    review_checkpoint_kind: Optional[Literal["source", "translation"]] = None
    output_format: Literal["srt"] | None = Field(default=None, exclude_if=lambda value: value is None)
    subtitle_imported: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)
    created_at: str = Field(default_factory=utc_now_iso)


# ---------------------------------------------------------------------------
# SSE 事件（契约 §1，每行 data: {...}，类型字段 type）
# ---------------------------------------------------------------------------


class StageEvent(BaseModel):
    source_preview: SourcePreview | None = Field(default=None, exclude_if=lambda value: value is None)
    type: Literal["stage"] = "stage"
    stage: StageName
    status: StageStatus


class ProgressEvent(BaseModel):
    type: Literal["progress"] = "progress"
    stage: StageName
    done: int
    total: int
    message: Optional[str] = None


class LogEvent(BaseModel):
    type: Literal["log"] = "log"
    level: LogLevel
    message: str


class NativeTextMetrics(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    phase: Literal["loading", "prefill", "generate", "complete", "stopped"]
    prompt_tokens: int | None = Field(default=None, ge=0)
    processed_tokens: int | None = Field(default=None, ge=0)
    cached_tokens: int | None = Field(default=None, ge=0)
    generated_tokens: int | None = Field(default=None, ge=0)
    tokens_per_second: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class InferenceEvent(BaseModel):
    type: Literal["inference"] = "inference"
    stage: StageName
    role: Literal["translate", "rewrite"]
    model: Literal["index-translate-9b", "index-homura-9b"]
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    activity: NativeTextMetrics


class JobOutputs(BaseModel):
    video: Optional[str] = None
    audio: Optional[str] = None
    srt_zh: Optional[str] = None
    srt_bilingual: Optional[str] = None


class JobEvent(BaseModel):
    type: Literal["job"] = "job"
    state: JobState
    outputs: Optional[JobOutputs] = None
    review_checkpoint: Optional[PreDubbingReviewCheckpoint] = None
    source_review_checkpoint: Optional[SourceReviewCheckpoint] = None
    review_checkpoint_kind: Optional[Literal["source", "translation"]] = None


class QueueEvent(BaseModel):
    type: Literal["queue"] = "queue"
    status: QueueStatus
    resource: RuntimeResourceName
    reason: Optional[str] = None
    position: Optional[int] = None
    required_memory_gb: Optional[float] = None
    available_memory_gb: Optional[float] = None
    models: list[str] = Field(default_factory=list)


class HeartbeatEvent(BaseModel):
    type: Literal["heartbeat"] = "heartbeat"


class EngineEvent(BaseModel):
    """契约 v2 §4：引擎更新终态事件（GET /engine/events）。"""

    model_config = {"populate_by_name": True}

    type: Literal["engine"] = "engine"
    ok: bool
    from_: Optional[str] = Field(default=None, alias="from")
    to: Optional[str] = None
    message: str = ""


SSEEvent = Union[StageEvent, ProgressEvent, LogEvent, JobEvent, QueueEvent, HeartbeatEvent, InferenceEvent]

# 契约 v3：任务事件流新增 queue，供 Runtime 排队状态实时可观测。
SSE_EVENT_TYPES: dict[str, type[BaseModel]] = {
    "stage": StageEvent,
    "progress": ProgressEvent,
    "log": LogEvent,
    "job": JobEvent,
    "queue": QueueEvent,
    "heartbeat": HeartbeatEvent,
    "inference": InferenceEvent,
}

# 契约 v2 §4：引擎事件流（/engine/events）新增 "engine" 终态事件，
# 单独注册，不改变 v1 冻结的 SSE_EVENT_TYPES。
ENGINE_EVENT_TYPES: dict[str, type[BaseModel]] = {
    "engine": EngineEvent,
}


# ---------------------------------------------------------------------------
# Pipeline 内部结构（契约 §3）
# ---------------------------------------------------------------------------


class StageResult(BaseModel):
    artifacts: list[str] = Field(default_factory=list)  # 相对 job_dir 的路径
    summary: str = ""


# ---------------------------------------------------------------------------
# 中间产物落盘格式（ARCHITECTURE §4）
# ---------------------------------------------------------------------------


class TranscriptArtifact(BaseModel):
    """03_transcript.json"""

    segments: list[Segment]


class TranslationArtifact(BaseModel):
    """04_translation.json"""

    terms: dict = Field(default_factory=dict)
    summary: str = ""
    segments: list[Segment]


class SynthesisArtifact(BaseModel):
    """05_synthesis.json（segments 含 tts_path/tts_duration）"""

    segments: list[Segment]


class AlignArtifact(BaseModel):
    """06_aligned.json"""

    segments: list[Segment]
    dubbed_path: str = "06_dubbed.wav"
    duration: float = 0.0


class MuxOutputsArtifact(BaseModel):
    """07_outputs.json"""

    video: Optional[str] = None
    audio: Optional[str] = None
    srt_zh: Optional[str] = None
    srt_bilingual: Optional[str] = None
