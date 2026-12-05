"""FastAPI sidecar：REST + SSE（契约 §1/§2）。

- loopback HTTP，启动时端口绑定 0 由系统分配，写入 ~/.yt2zh/sidecar.port，
  并向 stdout 打印首行 JSON {"port": N, "token": "..."} 供父进程读取。
- 所有请求（除 /health）带 header X-YT2ZH-Token。
- 进度推送：GET /jobs/{job_id}/events（SSE），用 asyncio.Queue 桥接
  后台工作线程的 emit 回调。

沙箱/CI 若未安装 fastapi/uvicorn，模块仍可 import（app=None），
create_app() 会抛出友好错误；测试不依赖本模块。
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, asynccontextmanager
import json
import math
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Annotated, Optional, Literal

from yt2zh import review, quality
from yt2zh import media_inspection, reference_audio
from yt2zh.glossary_library import GlossaryLibrary, MAX_DISMISSED, MAX_ENTRIES
from yt2zh.translation_glossary import GlossaryTerm
from yt2zh import __version__
from yt2zh import engine as engine_mod
from yt2zh.backends.base import Backends
from yt2zh.backends.omlx_client import OmlxError
from yt2zh.errors import StageError, JobCanceledError
from yt2zh.capabilities import discover_capabilities
from yt2zh.diagnostics import build_bundle
from yt2zh.telemetry import CostHistory
from yt2zh.storage import (StorageService, StorageError, checked_job_dir,
                            RECORD_MARKER, local_path)
from yt2zh.job import JobRunner
from yt2zh.runtime import ResourceScheduler, option_issue, freeze_service_endpoints, preflight as runtime_preflight
from yt2zh.schemas import (
    HIGH_QUALITY_DEFAULTS,
    STAGE_ORDER,
    ENGINE_EVENT_TYPES,
    JobOptions,
    JobStatus,
    Segment,
    SSE_EVENT_TYPES,
    StageName,
    TranslationArtifact,
)

try:
    import uvicorn
    from fastapi import Depends, FastAPI, Header, HTTPException, Request
    from fastapi.exceptions import RequestValidationError
    from fastapi.exception_handlers import request_validation_exception_handler
    from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
    from pydantic import BaseModel, Field, StrictInt, StrictBool, field_validator, model_validator

    _HAS_FASTAPI = True
except ImportError:  # pragma: no cover - 沙箱兜底
    _HAS_FASTAPI = False

_FASTAPI_HINT = (
    "fastapi/uvicorn 未安装。请执行：uv pip install 'yt2zh[server]' "
    "或 uv pip install fastapi uvicorn"
)

HEARTBEAT_SECONDS = 15

TERMINAL_STATES = ("done", "failed", "canceled")
IDLE_STATES = (*TERMINAL_STATES, "awaiting_review")

# HTTP 状态码 → 契约 §4 错误信封 code
_HTTP_ERROR_CODES = {
    401: "UNAUTHORIZED",
    404: "NOT_FOUND",
    409: "CONFLICT",
}


def is_mock_enabled(options: Optional[JobOptions] = None) -> bool:
    return bool(
        (options and options.mock) or os.environ.get("YT2ZH_MOCK") == "1"
    )


def default_backends(options: JobOptions) -> Backends:
    """按 options 构建后端；实现见 backends/factory.build_backends。

    向后兼容：mock=true 或 YT2ZH_MOCK=1 时无视 backend_mode 强制 mock。
    """
    from yt2zh.backends.factory import build_backends

    return build_backends(options)


if _HAS_FASTAPI:

    class NewOptionsRequest(BaseModel):
        model_config = {"extra": "forbid"}
        options: JobOptions = Field(default_factory=JobOptions)

        @field_validator("options", mode="before")
        @classmethod
        def versioned_options(cls, value):
            if isinstance(value, dict) and value.get("config_version") != 2:
                raise ValueError("需要 config_version=2 的任务配置")
            return value

    class CreateJobRequest(NewOptionsRequest):
        url: str

    class AlignmentInspectRequest(BaseModel):
        model_config = {"extra": "forbid"}
        model_path: Optional[str] = Field(default=None, max_length=8192)

    class AudioInspectRequest(BaseModel):
        model_config = {"extra": "forbid"}
        role: Literal["asr", "tts"]
        model_path: Optional[str] = Field(default=None, max_length=8192)

    class TextInspectRequest(BaseModel):
        model_config = {"extra": "forbid"}
        role: Literal["translate", "rewrite"]
        model_path: Optional[str] = Field(default=None, max_length=4096)

    class RerunRequest(BaseModel):
        # Literal 校验：非法阶段名在 HTTP 层直接 422，
        # 而非 ValueError 在工作线程里静默炸掉（HTTP 已返回 200）
        from_stage: StageName
        retry_unknown: StrictBool = False

    class TranslateEditSegment(Segment):
        id: StrictInt = Field(gt=0, le=2147483647)

    class TranslateEditRequest(BaseModel):
        segments: list[TranslateEditSegment]
        base_revision: Optional[str] = None

    class ReviewEdit(BaseModel):
        model_config = {"extra": "forbid"}
        id: StrictInt
        text_zh: str = Field(max_length=20000)

    class ReviewSaveRequest(BaseModel):
        model_config = {"extra": "forbid"}
        base_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
        edits: list[ReviewEdit] = Field(max_length=50000)

    class SourceReviewEdit(BaseModel):
        model_config = {"extra": "forbid"}
        id: StrictInt = Field(gt=0)
        text: str = Field(strict=True, min_length=1, max_length=20000)

    class SourceReviewRevisionRequest(BaseModel):
        model_config = {"extra": "forbid"}
        base_revision: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")
        # Required even before a translation exists: omitted is not explicit null.
        base_translation_revision: str | None = Field(..., strict=True, pattern=r"^[a-f0-9]{64}$")

    class SourceReviewSaveRequest(SourceReviewRevisionRequest):
        edits: list[SourceReviewEdit] = Field(min_length=1, max_length=50000)

    class SourceStructureOperation(BaseModel):
        model_config = {"extra": "forbid", "strict": True}

    class SourceStructureText(SourceStructureOperation):
        kind: Literal["text"]
        id: StrictInt = Field(gt=0, le=2147483647)
        text: str = Field(strict=True, min_length=1, max_length=20000)

    class SourceStructureSplit(SourceStructureOperation):
        kind: Literal["split"]
        id: StrictInt = Field(gt=0, le=2147483647)
        split_at: StrictInt = Field(gt=0)
        at: float = Field(allow_inf_nan=False)

        @field_validator("at", mode="before")
        @classmethod
        def numeric_split_time(cls, value):
            if type(value) not in (int, float):
                raise ValueError("分句时间必须是有限数字")
            return value

    class SourceStructureMerge(SourceStructureOperation):
        kind: Literal["merge"]
        ids: list[StrictInt] = Field(min_length=2, max_length=2)

        @field_validator("ids")
        @classmethod
        def distinct_merge_ids(cls, values):
            if len(set(values)) != 2 or any(not 1 <= value <= 2147483647 for value in values):
                raise ValueError("合并需要两个不同的正整数句段编号")
            return values

    class SourceStructureRetime(SourceStructureOperation):
        kind: Literal["retime"]
        id: StrictInt = Field(gt=0, le=2147483647)
        start: float = Field(allow_inf_nan=False)
        end: float = Field(allow_inf_nan=False)

        @field_validator("start", "end", mode="before")
        @classmethod
        def numeric_interval(cls, value):
            if type(value) not in (int, float):
                raise ValueError("时间范围必须是有限数字")
            return value

    class SourceStructureRequest(SourceReviewRevisionRequest):
        base_max_segment_id: StrictInt = Field(ge=1, le=2147483647)
        operations: list[Annotated[SourceStructureText | SourceStructureSplit | SourceStructureMerge | SourceStructureRetime,
                                   Field(discriminator="kind")]] = Field(max_length=1000)

    class SourceAudioTailRequest(BaseModel):
        model_config = {"extra": "forbid"}
        diagnostic_token: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")
        confirm_non_speech: StrictBool

        @field_validator('confirm_non_speech')
        @classmethod
        def explicit_confirmation(cls, value):
            if value is not True:
                raise ValueError('需要明确确认没有对白')
            return value

    class DurationSuggestionRequest(BaseModel):
        model_config = {"extra": "forbid"}
        base_revision: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")
        segment_ids: list[StrictInt] = Field(min_length=1, max_length=20)

        @field_validator("segment_ids")
        @classmethod
        def distinct_positive_ids(cls, values):
            if min(values) < 1 or len(set(values)) != len(values):
                raise ValueError("句段编号必须为互不重复的正整数")
            return values

    class SourceCheckpointRequest(BaseModel):
        model_config = {"extra": "forbid"}
        base_token: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")
        confirmed: StrictBool

        @field_validator("confirmed")
        @classmethod
        def explicit_source_confirmation(cls, value):
            if value is not True:
                raise ValueError("需要明确确认已保存原文与任务术语")
            return value

    class ReviewCheckpointRequest(BaseModel):
        model_config = {"extra": "forbid"}
        base_revision: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")
        confirmed: StrictBool

        @field_validator("confirmed")
        @classmethod
        def explicit_review_confirmation(cls, value):
            if value is not True:
                raise ValueError("需要明确确认已保存译文")
            return value

    class ReviewExportRequest(BaseModel):
        model_config = {"extra": "forbid"}
        revision: str = Field(pattern=r"^[a-f0-9]{64}$")
        result_token: str = Field(pattern=r"^[a-f0-9]{64}$")
        quality_token: Optional[str] = Field(default=None, pattern=r"^[a-f0-9]{64}$")
        acknowledge_warnings: StrictBool = False
        destination: Optional[str] = Field(default=None, min_length=1, max_length=8192)

    class ModelDownloadRequest(BaseModel):
        name: str

    class CleanupRequest(BaseModel):
        model_config = {"extra": "forbid"}
        plan_token: str

    class StorageActionRequest(BaseModel):
        model_config = {"extra": "forbid"}

    class StorageDeleteRequest(BaseModel):
        model_config = {"extra": "forbid"}
        # Missing intent may hide a record, but may never move its files.
        keep_files: StrictBool = True

    class StorageRestoreRequest(BaseModel):
        model_config = {"extra": "forbid", "strict": True}
        expected_token: str = Field(strict=True, min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")

    class MediaOpenRequest(BaseModel):
        model_config = {"extra": "forbid"}
        request_id: str = Field(min_length=32, max_length=36)

    class ExplicitOptionsRequest(BaseModel):
        model_config = {"extra": "forbid"}
        options: JobOptions = Field(default_factory=JobOptions)
        @field_validator("options", mode="before")
        @classmethod
        def versioned_options(cls, value):
            if isinstance(value, dict) and (value.get("config_version") != 2 or "services" not in value):
                raise ValueError("需要config_version=2和四角色services")
            return value

    class MediaInspectRequest(BaseModel):
        model_config = {"extra": "forbid"}
        source: str = Field(min_length=1, max_length=8192)
        output: Literal["mp4", "m4a", "wav", "srt"]

    class ReferenceInspectRequest(BaseModel):
        model_config = {"extra": "forbid"}
        source: str = Field(strict=True, min_length=1, max_length=8192)
        output: Literal["mp4", "m4a", "wav"] = "wav"
        start_frame: StrictInt | None = Field(default=None, ge=0)
        end_frame: StrictInt | None = Field(default=None, gt=0)

        @model_validator(mode="after")
        def paired_frames(self):
            if (self.start_frame is None) != (self.end_frame is None):
                raise ValueError("参考音频起止帧必须同时提供")
            if self.start_frame is not None and self.start_frame >= self.end_frame:
                raise ValueError("参考音频结束帧必须大于开始帧")
            return self

    class GlossarySaveRequest(BaseModel):
        model_config = {"extra": "forbid", "strict": True}
        expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
        entries: list[GlossaryTerm] = Field(max_length=MAX_ENTRIES)
        dismissed: list[GlossaryTerm] = Field(max_length=MAX_DISMISSED)

    class TaskGlossarySaveRequest(BaseModel):
        model_config = {"extra": "forbid", "strict": True}
        expected_token: str = Field(pattern=r"^[a-f0-9]{64}$")
        library_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
        entries: list[GlossaryTerm] = Field(max_length=MAX_ENTRIES)

    class ReferenceSettingsRequest(BaseModel):
        model_config = {"extra": "forbid"}
        expected_token: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")
        source: str = Field(strict=True, min_length=1, max_length=8192)
        start_frame: StrictInt = Field(ge=0)
        end_frame: StrictInt = Field(gt=0)
        text: str | None = Field(default=None, strict=True, max_length=4096)
        selection_token: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")

        @model_validator(mode="after")
        def ordered_frames(self):
            if self.start_frame >= self.end_frame:
                raise ValueError("参考音频结束帧必须大于开始帧")
            return self

    class ReferenceProcessingRecipeRequest(BaseModel):
        model_config = {"extra": "forbid"}
        version: StrictInt = Field(ge=1, le=1)
        normalize_peak: StrictBool
        trim_edges: StrictBool

    class ReferenceProcessingPreviewRequest(ReferenceSettingsRequest):
        recipe: ReferenceProcessingRecipeRequest

    class ReferenceProcessingSaveRequest(ReferenceProcessingPreviewRequest):
        preview_token: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")

    class ReferenceProcessingUndoRequest(BaseModel):
        model_config = {"extra": "forbid"}
        expected_token: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")


from yt2zh.task_core import TaskManager


class JobManager(TaskManager):
    """HTTP adapter delegates all task use cases to the shared core."""
    def __init__(self, jobs_root, token=None, runtime_limits=None):
        super().__init__(jobs_root, token=token, runtime_limits=runtime_limits,
                         backend_factory=lambda options: default_backends(options))


def _apply_quality_defaults(options: JobOptions) -> list[str]:
    """Mutate options to the effective quality preset and return changed fields."""
    # Quality changes batching/checks; it must never replace selected service models.
    return []


def create_app(
    jobs_root: Path | str = Path.home() / ".yt2zh" / "jobs",
    token: Optional[str] = None,
    runtime_limits: Optional[dict[str, int]] = None,
):
    if not _HAS_FASTAPI:  # pragma: no cover - 沙箱兜底
        raise RuntimeError(_FASTAPI_HINT)
    manager = JobManager(
        Path(jobs_root), token=token, runtime_limits=runtime_limits
    )
    glossary = GlossaryLibrary(manager.jobs_root)
    @asynccontextmanager
    async def lifespan(app):
        manager.loop = asyncio.get_running_loop()
        try:
            yield
        finally:
            await asyncio.to_thread(manager.shutdown)
            from yt2zh.managed_alignment import close_alignment_workers
            await asyncio.to_thread(close_alignment_workers)
            from yt2zh.managed_audio import close_audio_workers
            await asyncio.to_thread(close_audio_workers)
            from yt2zh.managed_text import close_text_workers
            await asyncio.to_thread(close_text_workers)

    app = FastAPI(title="yt2zh sidecar", version=__version__, lifespan=lifespan)
    app.state.manager = manager

    # 引擎更新器（契约 v2 §2）：终态/进度事件经 manager 桥接广播到 SSE
    updater = engine_mod.EngineUpdater()
    updater.add_listener(manager.engine_broadcast)
    app.state.engine = updater

    def _format_sse(event: dict) -> str:
        # 校验事件结构（契约 §1 + v2 §4）；by_alias 保证 EngineEvent 的
        # from_ 序列化为 "from"。v1 冻结的 SSE_EVENT_TYPES 不收录 engine，
        # 这里单独合并查找。
        model = SSE_EVENT_TYPES.get(
            event.get("type", "")
        ) or ENGINE_EVENT_TYPES.get(event.get("type", ""))
        payload = model(**event).model_dump(by_alias=True) if model else event
        for optional in ("review_checkpoint", "source_review_checkpoint", "review_checkpoint_kind"):
            if payload.get(optional) is None:
                payload.pop(optional, None)
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    async def auth(x_yt2zh_token: Optional[str] = Header(default=None)):
        # 常数时间比较，避免时序侧信道泄露 token
        if not x_yt2zh_token or not secrets.compare_digest(
            x_yt2zh_token, manager.token
        ):
            raise HTTPException(status_code=401, detail="invalid token")

    def error_response(code: str, message: str, stage: Optional[str], http: int):
        return JSONResponse(
            status_code=http,
            content={"error": {"code": code, "message": message, "stage": stage}},
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.exception_handler(review.ReviewError)
    async def review_error_handler(request: Request, exc: review.ReviewError):
        return error_response(exc.code, exc.message, None, exc.http)

    @app.exception_handler(StorageError)
    async def storage_error_handler(request: Request, exc: StorageError):
        return error_response(exc.code, exc.message, None, exc.http)

    @app.exception_handler(StageError)
    async def stage_error_handler(request: Request, exc: StageError):
        return error_response(exc.code, exc.message, exc.stage, 429 if exc.code == "MEDIA_INSPECTION_BUSY" else 422)

    @app.exception_handler(JobCanceledError)
    async def inspection_canceled_handler(request: Request, exc: JobCanceledError):
        return error_response("MEDIA_INSPECTION_CANCELED", "媒体检查已取消", None, 499)

    @app.exception_handler(RequestValidationError)
    async def media_request_error_handler(request: Request, exc: RequestValidationError):
        if request.url.path.startswith("/storage/recovery/"):
            return error_response("STORAGE_RECOVERY_INVALID", "恢复条目或校验令牌格式无效", None, 422)
        if request.url.path in ("/media/inspect", "/media/reference-inspect"):
            return error_response("MEDIA_INSPECTION_REQUEST_INVALID", "媒体检查请求格式无效，请重新选择输入和输出", None, 422)
        if request.url.path.startswith("/jobs/") and request.url.path.endswith("/reference-settings"):
            return error_response("REFERENCE_INVALID", "参考配置格式无效，请检查选区与校验令牌", None, 422)
        if request.url.path.startswith("/jobs/") and request.url.path.endswith(("/reference-processing", "/reference-processing/preview", "/reference-processing/undo")):
            return error_response("REFERENCE_PROCESSING_INVALID", "参考处理参数或校验令牌无效", None, 422)
        if request.url.path.startswith("/jobs/") and request.url.path.endswith(("/source-review/structure", "/source-review/structure/preview")):
            return error_response("SOURCE_STRUCTURE_INVALID", "原文结构操作或版本参数无效", None, 422)
        if request.url.path == "/glossary" or (request.url.path.startswith("/jobs/") and request.url.path.endswith("/glossary")):
            return error_response("GLOSSARY_INVALID", "术语保存请求格式无效", None, 422)
        if request.url.path in ("/jobs", "/runtime/preflight", "/runtime/capabilities"):
            return error_response("CONFIG_INVALID", "需要有效的v2任务配置与独立四角色services", None, 422)
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        """契约 §4 错误信封：所有 HTTPException 统一转为
        {"error": {"code", "message", "stage}}（而非 FastAPI 默认 {"detail"}）。"""
        code = _HTTP_ERROR_CODES.get(exc.status_code, f"HTTP_{exc.status_code}")
        return error_response(code, str(exc.detail), None, exc.status_code)

    # ------------------------------------------------------------------
    @app.get("/environment", dependencies=[Depends(auth)])
    def environment_status():
        from .environment import environment_snapshot
        return JSONResponse(environment_snapshot(), headers={"Cache-Control": "no-store"})

    @app.get("/health")
    async def health():
        return {"ok": True, "version": __version__, "models": {}}

    @app.post("/media/inspect", dependencies=[Depends(auth)])
    async def inspect_media(req: MediaInspectRequest, request: Request):
        report = await media_inspection.inspect_local_async(req.source, req.output, manager.jobs_root, request.is_disconnected)
        return JSONResponse(report, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.post("/alignment/inspect", dependencies=[Depends(auth)])
    async def inspect_native_alignment(req: AlignmentInspectRequest):
        from yt2zh.managed_alignment import inspect_alignment
        report = await asyncio.to_thread(inspect_alignment, req.model_path)
        return JSONResponse(report, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/runtime/model-candidates/{role}", dependencies=[Depends(auth)])
    async def local_model_candidates(role: Literal["asr", "translate", "rewrite", "tts"]):
        from yt2zh.model_discovery import installed_candidates
        rows = await asyncio.to_thread(installed_candidates, role)
        return JSONResponse(rows, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.post("/audio/inspect", dependencies=[Depends(auth)])
    async def inspect_native_audio(req: AudioInspectRequest):
        from yt2zh.managed_audio import inspect_audio
        report = await asyncio.to_thread(inspect_audio, req.role, req.model_path)
        return JSONResponse(report, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.post("/text/inspect", dependencies=[Depends(auth)])
    async def inspect_native_text(req: TextInspectRequest):
        from yt2zh.managed_text import inspect_text
        report = await asyncio.to_thread(inspect_text, req.role, req.model_path)
        return JSONResponse(report, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.post("/media/reference-inspect", dependencies=[Depends(auth)])
    async def inspect_voice_reference(req: ReferenceInspectRequest, request: Request):
        selection = {} if req.start_frame is None else {"start_frame": req.start_frame, "end_frame": req.end_frame}
        report = await reference_audio.inspect_reference_async(req.source, request.is_disconnected, **selection)
        return JSONResponse(report, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/models", dependencies=[Depends(auth)])
    async def models():
        # 这里仅描述本项目支持的模型组合，不再伪装成“已扫描本机模型”。
        # 真正的模型安装/管理由 oMLX 面板负责；downloaded=null 明确表示
        # sidecar 不掌握远端/外部 oMLX 的本地缓存状态。
        supported = [
            "Qwen3-ASR-1.7B-8bit",
            "Index-Translate-9B-oQ4",
            "Index-Homura-9B-oQ4",
            "Qwen3-TTS-1.7B-Base-8bit",
            "Qwen3-TTS-12Hz-1.7B-Base-8bit",
            "index-translate-9b",
            "index-homura-9b",
            "mlx-community/whisper-large-v3-turbo",
            "mlx-community/whisper-large-v3",
            "mlx-community/Qwen3-14B-4bit",
            "mlx-community/Qwen3-32B-8bit",
            "mlx-community/Qwen3-TTS-1.7B-Base-4bit",
            "htdemucs",
        ]
        return {
            "downloaded": None,
            # available 保留 v1 客户端兼容；语义是“项目支持的候选”，不是
            # “已在机器上安装”。新客户端优先读 supported/managed_by。
            "available": supported,
            "supported": supported,
            "managed_by": "external_services",
            "services": {"omlx": "audio_and_legacy_text", "lmstudio": "text"},
            "inventory_complete": False,
        }

    @app.post("/models/download", dependencies=[Depends(auth)])
    async def models_download(req: ModelDownloadRequest):
        # 旧实现会播放“假下载进度”并返回成功，但并未下载任何字节；这是比
        # 501 更危险的产品行为。模型生命周期由 oMLX 管理时，sidecar 明确
        # 告知调用方到 oMLX 面板执行，不制造成功假象。
        return error_response(
            "MODEL_DOWNLOAD_MANAGED_EXTERNALLY",
            "模型由外部服务管理，请在对应的 oMLX 或 LM Studio 中安装/更新",
            None,
            501,
        )

    # ------------------------------------------------------------------
    # Runtime / Scheduler（契约 v3）
    # ------------------------------------------------------------------
    @app.get("/runtime/status", dependencies=[Depends(auth)])
    async def runtime_status():
        snapshot = await asyncio.to_thread(manager.scheduler.snapshot)
        snapshot["telemetry"] = await asyncio.to_thread(manager.history.summary)
        snapshot["sse_dropped_events"] = manager.dropped_events
        return snapshot

    async def resolve_new_services(options, source=None):
        if ("services" in options.model_fields_set or is_mock_enabled(options)
                or options.backend_mode != "omlx"):
            return None
        from yt2zh.native_services import configure_new_native_job
        try:
            await asyncio.to_thread(configure_new_native_job, source, options)
        except ValueError as error:
            return error_response("LOCAL_MODEL_UNAVAILABLE", str(error), None, 422)
        return None

    @app.post("/runtime/preflight", dependencies=[Depends(auth)])
    async def runtime_preflight_endpoint(req: NewOptionsRequest):
        if failure := await resolve_new_services(req.options):
            return failure
        try:
            freeze_service_endpoints(req.options)
        except OmlxError:
            return error_response("CONFIG_UNSUPPORTED", "模型服务地址无效，请检查音频和文本服务配置", None, 422)
        # 与 POST /jobs 使用同一套 quality 映射，避免预检模型与实际运行模型不一致。
        _apply_quality_defaults(req.options)
        result = await asyncio.to_thread(runtime_preflight, req.options)
        budget = await asyncio.to_thread(manager.scheduler.assess_memory, float(result.get("estimated_peak_gb") or 0.0))
        result["memory_budget"] = budget
        if result.get("ok") and not budget["possible"]:
            result["ok"] = False
            result["message"] = (
                f"模型预计需要 {budget['required_gb']:.1f} GB，但当前 Runtime 最大可用预算约 "
                f"{budget['capacity_gb']:.1f} GB。请改用更小/更高量化模型，或调整 Runtime 内存预算。"
            )
        return result

    @app.post("/runtime/capabilities", dependencies=[Depends(auth)])
    async def capabilities(req: NewOptionsRequest):
        if failure := await resolve_new_services(req.options):
            return failure
        # Explicit user action only: no model load/unload, no guessed route calls.
        return await asyncio.to_thread(discover_capabilities, req.options)

    def job_metrics(runner: JobRunner, *, include_models: bool = False) -> dict:
        metrics = runner.telemetry.snapshot(dict(runner.status.stages), runner.status.state)
        if include_models:
            metrics["native_models"] = runner.requests.native_model_summary()
        return metrics

    def diagnostic_response(runners: list[JobRunner]) -> Response:
        runtime = manager.scheduler.snapshot()
        from yt2zh.managed_alignment import alignment_diagnostics
        runtime["alignment_worker"] = alignment_diagnostics()
        from yt2zh.managed_audio import audio_diagnostics
        runtime["audio_workers"] = audio_diagnostics()
        runtime["sse_dropped_events"] = manager.dropped_events
        payload = build_bundle(runtime, ((r.status.model_dump(), job_metrics(r)) for r in runners))
        return Response(content=payload, media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="yt2zh-diagnostics.zip"',
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/runtime/diagnostics", dependencies=[Depends(auth)])
    async def runtime_diagnostics():
        return await asyncio.to_thread(diagnostic_response, list(manager.jobs.values())[-100:])

    # V6 additive storage API; never accepts caller-supplied deletion paths.
    async def storage_call(function, *args):
        try:
            return await asyncio.to_thread(function, *args)
        except KeyError:
            raise HTTPException(status_code=404, detail="job not found")
        except OSError:
            return error_response("STORAGE_IO_ERROR", "存储操作失败，未确认完成；请重新检查状态", None, 500)

    async def review_call(function, *args):
        value = await storage_call(function, *args)
        if isinstance(value, dict):
            return JSONResponse(value, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
        return value

    @app.get("/storage/sources", dependencies=[Depends(auth)])
    async def storage_sources():
        from yt2zh.source_store import source_overview, resolve_sources_root
        return await review_call(source_overview, resolve_sources_root())

    @app.get("/storage/recovery", dependencies=[Depends(auth)])
    async def storage_recovery():
        return await review_call(manager.repository.recovery_catalog)

    @app.get("/storage/recovery/{recovery_id}", dependencies=[Depends(auth)])
    async def storage_recovery_detail(recovery_id: Annotated[str, Field(strict=True, min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")]):
        return await review_call(manager.repository.recovery_detail, recovery_id)

    @app.post("/storage/recovery/{recovery_id}/restore", dependencies=[Depends(auth)])
    async def storage_restore(recovery_id: Annotated[str, Field(strict=True, min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")],
                              req: StorageRestoreRequest):
        return await review_call(manager.restore_record, recovery_id, req.expected_token)

    @app.get("/glossary", dependencies=[Depends(auth)])
    async def get_glossary_library():
        return await review_call(glossary.get)

    @app.put("/glossary", dependencies=[Depends(auth)])
    async def save_glossary_library(req: GlossarySaveRequest):
        return await review_call(glossary.save, req.expected_revision, req.entries, req.dismissed)

    @app.get("/jobs/{job_id}/glossary", dependencies=[Depends(auth)])
    async def get_task_glossary(job_id: str):
        return await review_call(manager.get_task_glossary, job_id)

    @app.put("/jobs/{job_id}/glossary", dependencies=[Depends(auth)])
    async def apply_task_glossary(job_id: str, req: TaskGlossarySaveRequest):
        return await review_call(lambda: manager.apply_task_glossary(job_id, **req.model_dump()))

    @app.get("/jobs/{job_id}/review", dependencies=[Depends(auth)])
    async def get_review(job_id: str):
        return await review_call(manager.get_review, job_id)

    @app.post("/jobs/{job_id}/review/duration-suggestions", dependencies=[Depends(auth)])
    async def suggest_duration(job_id: str, req: DurationSuggestionRequest):
        return await review_call(manager.suggest_duration, job_id, req.base_revision, req.segment_ids)

    @app.get("/jobs/{job_id}/source-review", dependencies=[Depends(auth)])
    async def get_source_review(job_id: str):
        return await review_call(manager.get_source_review, job_id)

    @app.put("/jobs/{job_id}/source-review", dependencies=[Depends(auth)])
    async def put_source_review(job_id: str, req: SourceReviewSaveRequest):
        return await review_call(manager.save_source_review, job_id, req.base_revision,
                                 req.base_translation_revision, [item.model_dump() for item in req.edits])

    @app.post("/jobs/{job_id}/source-review/structure/preview", dependencies=[Depends(auth)])
    async def preview_source_structure(job_id: str, req: SourceStructureRequest):
        return await review_call(manager.get_source_structure_preview, job_id, req.base_revision,
                                 req.base_translation_revision, req.base_max_segment_id,
                                 [item.model_dump() for item in req.operations])

    @app.post("/jobs/{job_id}/source-review/structure", dependencies=[Depends(auth)])
    async def save_source_structure(job_id: str, req: SourceStructureRequest):
        return await review_call(manager.save_source_structure, job_id, req.base_revision,
                                 req.base_translation_revision, req.base_max_segment_id,
                                 [item.model_dump() for item in req.operations])

    @app.post("/jobs/{job_id}/source-review/retranslate", dependencies=[Depends(auth)])
    async def retranslate_source(job_id: str, req: SourceReviewRevisionRequest):
        accepted = await storage_call(lambda: manager.retranslate_source(
            job_id, req.base_revision, req.base_translation_revision, synchronous=False))
        if isinstance(accepted, Response):
            return accepted
        # A background worker may already be updating its in-memory status.
        record = await asyncio.to_thread(manager.repository.read, job_id)
        return JSONResponse(JobStatus.model_validate(record).model_dump(), headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/jobs/{job_id}/source-review-checkpoint", dependencies=[Depends(auth)])
    async def get_source_checkpoint(job_id: str):
        return await review_call(manager.source_review_checkpoint, job_id)

    @app.post("/jobs/{job_id}/source-review-checkpoint", dependencies=[Depends(auth)])
    async def continue_source_checkpoint(job_id: str, req: SourceCheckpointRequest):
        accepted = await storage_call(manager.confirm_source_review_checkpoint, job_id,
                                      req.base_token, req.confirmed)
        if isinstance(accepted, Response):
            return accepted
        record = await asyncio.to_thread(manager.repository.read, job_id)
        return JSONResponse(JobStatus.model_validate(record).model_dump(), headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/jobs/{job_id}/review-checkpoint", dependencies=[Depends(auth)])
    async def get_review_checkpoint(job_id: str):
        return await review_call(manager.review_checkpoint, job_id)

    @app.post("/jobs/{job_id}/review-checkpoint", dependencies=[Depends(auth)])
    async def continue_review_checkpoint(job_id: str, req: ReviewCheckpointRequest):
        accepted = await storage_call(manager.confirm_review_checkpoint, job_id,
                                      req.base_revision, req.confirmed)
        if isinstance(accepted, Response):
            return accepted
        # Match other execution actions: POST returns JobStatus; the pure GET
        # above returns the diagnostic checkpoint report. Read the atomic file
        # rather than serializing a status object while its worker mutates it.
        record = await asyncio.to_thread(manager.repository.read, job_id)
        return JSONResponse(JobStatus.model_validate(record).model_dump(), headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/jobs/{job_id}/transcription-diagnostic", dependencies=[Depends(auth)])
    async def transcription_diagnostic(job_id: str):
        return await review_call(manager.transcription_diagnostic, job_id)

    @app.post("/jobs/{job_id}/source-audio-tail", dependencies=[Depends(auth)])
    async def confirm_source_audio_tail(job_id: str, req: SourceAudioTailRequest):
        return await storage_call(manager.confirm_source_audio_tail, job_id,
                                  req.diagnostic_token, req.confirm_non_speech)

    @app.put("/jobs/{job_id}/review", dependencies=[Depends(auth)])
    async def put_review(job_id: str, req: ReviewSaveRequest):
        return await review_call(manager.save_review, job_id, req.base_revision,
                                  [item.model_dump() for item in req.edits])

    @app.put("/jobs/{job_id}/options", dependencies=[Depends(auth)])
    async def update_job_options(job_id: str, req: ExplicitOptionsRequest):
        return await storage_call(manager.update_options, job_id, req.options)

    @app.get("/jobs/{job_id}/quality", dependencies=[Depends(auth)])
    async def get_quality(job_id: str):
        return await review_call(manager.get_quality, job_id)

    @app.get("/jobs/{job_id}/reference", dependencies=[Depends(auth)])
    async def get_voice_reference(job_id: str):
        return await review_call(manager.get_reference, job_id)

    @app.get("/jobs/{job_id}/reference-settings", dependencies=[Depends(auth)])
    async def get_reference_settings(job_id: str):
        return await review_call(manager.get_reference_settings, job_id)

    @app.put("/jobs/{job_id}/reference-settings", dependencies=[Depends(auth)])
    async def replace_reference(job_id: str, req: ReferenceSettingsRequest):
        return await review_call(lambda: manager.replace_reference(job_id, **req.model_dump()))

    @app.post("/jobs/{job_id}/reference-processing/preview", dependencies=[Depends(auth)])
    async def preview_reference_processing(job_id: str, req: ReferenceProcessingPreviewRequest):
        return await review_call(lambda: manager.preview_reference_processing(job_id, **req.model_dump()))

    @app.post("/jobs/{job_id}/reference-processing", dependencies=[Depends(auth)])
    async def save_reference_processing(job_id: str, req: ReferenceProcessingSaveRequest):
        return await review_call(lambda: manager.save_reference_processing(job_id, **req.model_dump()))

    @app.post("/jobs/{job_id}/reference-processing/undo", dependencies=[Depends(auth)])
    async def undo_reference_processing(job_id: str, req: ReferenceProcessingUndoRequest):
        return await review_call(lambda: manager.undo_reference_processing(job_id, **req.model_dump()))

    @app.post("/jobs/{job_id}/media/open", dependencies=[Depends(auth)])
    async def open_media(job_id: str, req: MediaOpenRequest):
        return await review_call(manager.open_media, job_id, req.request_id)

    @app.delete("/jobs/{job_id}/media/lease/{lease_id}", dependencies=[Depends(auth)])
    async def release_media(job_id: str, lease_id: str):
        return await storage_call(manager.release_read_lease, job_id, lease_id)

    @app.delete("/jobs/{job_id}/media/session/{request_id}", dependencies=[Depends(auth)])
    async def close_media_request(job_id: str, request_id: str):
        return await storage_call(manager.close_media_session, job_id, request_id)

    @app.post("/jobs/{job_id}/review/export-lease", dependencies=[Depends(auth)])
    async def export_review(job_id: str, req: ReviewExportRequest):
        return await review_call(manager.export_review, job_id, req.revision, req.result_token,
                                 req.quality_token, req.acknowledge_warnings, req.destination)

    @app.get("/jobs/{job_id}/storage", dependencies=[Depends(auth)])
    async def storage_plan(job_id: str):
        return await storage_call(manager.storage_plan, job_id)

    @app.post("/jobs/{job_id}/storage/cleanup", dependencies=[Depends(auth)])
    async def storage_cleanup(job_id: str, req: CleanupRequest):
        return await storage_call(manager.cleanup, job_id, req.plan_token)

    @app.post("/jobs/{job_id}/storage/delete-record", dependencies=[Depends(auth)])
    async def storage_delete(job_id: str, req: StorageDeleteRequest):
        return await storage_call(lambda value: manager.delete_record(value, keep_files=req.keep_files), job_id)

    @app.post("/jobs/{job_id}/storage/lease", dependencies=[Depends(auth)])
    async def storage_lease(job_id: str, req: StorageActionRequest):
        return await storage_call(manager.acquire_read_lease, job_id)

    @app.delete("/jobs/{job_id}/storage/lease/{lease_id}", dependencies=[Depends(auth)])
    async def storage_release(job_id: str, lease_id: str):
        return await storage_call(manager.release_read_lease, job_id, lease_id)

    @app.get("/jobs/{job_id}/metrics", dependencies=[Depends(auth)])
    async def metrics(job_id: str):
        try:
            runner = manager.get(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="job not found")
        return await asyncio.to_thread(job_metrics, runner, include_models=True)

    @app.get("/jobs/{job_id}/diagnostics", dependencies=[Depends(auth)])
    async def job_diagnostics(job_id: str):
        try:
            runner = manager.get(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="job not found")
        return await asyncio.to_thread(diagnostic_response, [runner])

    # ------------------------------------------------------------------
    # 引擎管理（契约 v2 §2）
    # ------------------------------------------------------------------
    @app.get("/engine/status", dependencies=[Depends(auth)])
    async def engine_status():
        """yt-dlp/ffmpeg 状态 + 更新检查；版本探测失败静默降级为 null。"""
        return await asyncio.to_thread(engine_mod.engine_status)

    @app.post("/engine/update", dependencies=[Depends(auth)])
    async def engine_update():
        """托管模式异步更新 yt-dlp；进度/终态走 GET /engine/events（SSE）。

        非托管（用户 PATH 自装）→ 409 ENGINE_UNMANAGED；
        更新进行中 → 409 ENGINE_UPDATE_BUSY。
        """
        if engine_mod.is_bundled():
            return error_response("ENGINE_BUNDLED_READ_ONLY", "内置引擎由应用版本管理，请更新整个应用", None, 409)
        # ytdlp_info 走 subprocess（最坏 5s），移出事件循环避免阻塞全服务
        info = await asyncio.to_thread(engine_mod.ytdlp_info)
        if not info["managed"]:
            return error_response(
                "ENGINE_UNMANAGED",
                "yt-dlp 来自用户 PATH（非 App 托管），请自行更新（brew upgrade yt-dlp）",
                None,
                409,
            )
        try:
            updater.start()
        except StageError as e:
            return error_response(e.code, e.message, None, 409)
        # 异步执行：终态 {"type":"engine","ok","from","to"} 经 SSE 下发
        return {"ok": True, "started": True}

    @app.get("/engine/events", dependencies=[Depends(auth)])
    async def engine_events(request: Request):
        """引擎更新事件 SSE 流：log 进度 + engine 终态事件（契约 v2 §4）。"""
        if manager.loop is None:
            manager.loop = asyncio.get_running_loop()
        # 先订阅再补发缓存终态：根除「终态发生在订阅前」的丢事件窗口
        q = manager.engine_subscribe()
        # 迟到订阅者补发最近一次终态（10 分钟内），随后结束流
        last = updater.last_terminal
        if last is not None and (time.time() - last[0]) < 600:
            q.put_nowait(last[1])

        async def stream():
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(
                            q.get(), timeout=HEARTBEAT_SECONDS
                        )
                    except asyncio.TimeoutError:
                        event = {"type": "heartbeat"}
                    yield _format_sse(event)
                    if event.get("type") == "engine":
                        break  # 终态事件后结束流（与 job events 终态语义一致）
            finally:
                manager.engine_unsubscribe(q)

        return StreamingResponse(stream(), media_type="text/event-stream")

    # ------------------------------------------------------------------
    @app.post("/jobs", dependencies=[Depends(auth)])
    async def create_job(req: CreateJobRequest, request: Request):
        if failure := await resolve_new_services(req.options, req.url):
            return failure
        try:
            freeze_service_endpoints(req.options)
        except OmlxError:
            return error_response("CONFIG_UNSUPPORTED", "模型服务地址无效，请检查音频和文本服务配置", None, 422)
        await manager.prepare_async(req.url, req.options, request.is_disconnected)
        effective = []

        runner = manager.create(req.url, req.options)
        if effective:
            # 生效模型落 job log（随 emit 落盘机制进 job.log）
            runner.emit(
                {
                    "type": "log",
                    "level": "info",
                    "message": f"quality=high 生效模型：{'，'.join(effective)}",
                }
            )
        manager.start(runner, req.url)
        return runner.status

    @app.get("/jobs", dependencies=[Depends(auth)])
    async def list_jobs() -> list[JobStatus]:
        with manager._threads_lock:
            return [r.status for r in manager.jobs.values()]

    @app.get("/jobs/{job_id}", dependencies=[Depends(auth)])
    async def get_job(job_id: str) -> JobStatus:
        try:
            return manager.get(job_id).status
        except KeyError:
            raise HTTPException(status_code=404, detail="job not found")

    @app.post("/jobs/{job_id}/source-preview/fill", dependencies=[Depends(auth)])
    async def fill_job_source_preview(job_id: str, request: Request):
        try:
            return await manager.fill_source_preview(job_id, request.is_disconnected)
        except KeyError:
            raise HTTPException(status_code=404, detail="job not found")

    @app.get("/jobs/{job_id}/cover/{digest}", dependencies=[Depends(auth)])
    def job_cover(job_id: str, digest: str):
        import hashlib
        from yt2zh import source_presentation
        try:
            runner = manager.get(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="cover not found")
        preview = runner.status.source_preview
        if not preview or preview.cover_sha256 != digest:
            raise HTTPException(status_code=404, detail="cover not found")
        record = source_presentation.read_record(runner.job_dir, runner.status.url)
        data = source_presentation.cover_bytes(record)
        if not data or hashlib.sha256(data).hexdigest() != digest:
            raise HTTPException(status_code=404, detail="cover not found")
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})

    @app.get("/jobs/{job_id}/events", dependencies=[Depends(auth)])
    async def job_events(job_id: str, request: Request):
        try:
            manager.get(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="job not found")
        if manager.loop is None:
            manager.loop = asyncio.get_running_loop()
        # 先 subscribe 再 snapshot（审查 P1：根除快照/订阅之间丢终态的
        # 竞态窗口）；快照与队列重复的事件按（类型+内容）去重后回放
        q = manager.subscribe(job_id)
        # 订阅时补发状态快照：终态任务立即回放 job 事件并结束流，
        # 运行中任务补发当前各阶段 status（否则订阅者永远只有心跳）
        snapshot = manager.snapshot_events(job_id)
        snapshot_keys = {
            (e.get("type"), json.dumps(e, sort_keys=True, ensure_ascii=False))
            for e in snapshot
        }

        async def stream():
            try:
                terminal = False
                for event in snapshot:
                    yield _format_sse(event)
                    if event.get("type") == "job" and event.get("state") in IDLE_STATES:
                        terminal = True
                if terminal:
                    return
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(
                            q.get(), timeout=HEARTBEAT_SECONDS
                        )
                    except asyncio.TimeoutError:
                        event = {"type": "heartbeat"}
                    # 快照已回放的重复事件（订阅先于快照导致的重叠）跳过
                    if event.get("type") != "heartbeat":
                        key = (
                            event.get("type"),
                            json.dumps(event, sort_keys=True, ensure_ascii=False),
                        )
                        if key in snapshot_keys:
                            continue
                    # 校验事件结构（契约 §1）
                    yield _format_sse(event)
                    if event.get("type") == "job" and event.get("state") in IDLE_STATES:
                        break
            finally:
                manager.unsubscribe(job_id, q)

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.get("/jobs/{job_id}/logs", dependencies=[Depends(auth)])
    async def job_logs(job_id: str, tail: int = 200):
        """契约 v2 §2：job_dir/job.log 最后 tail 行（默认 200，上限 2000）。"""
        try:
            runner = manager.get(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="job not found")
        tail = max(1, min(tail, 2000))
        log_path = runner.job_dir / "job.log"
        lines: list[str] = []
        if log_path.exists():
            lines = log_path.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()[-tail:]
        return {"lines": lines}

    @app.post("/jobs/{job_id}/cancel", dependencies=[Depends(auth)])
    async def cancel_job(job_id: str) -> JobStatus:
        try:
            status = manager.cancel(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="job not found")
        return status

    @app.post("/jobs/{job_id}/rerun", dependencies=[Depends(auth)])
    async def rerun_job(job_id: str, req: RerunRequest) -> JobStatus:
        try:
            runner = manager.get(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="job not found")
        if runner.status.state == "running" or manager.is_active(job_id):
            raise HTTPException(status_code=409, detail="job is running")
        try:
            manager.start(runner, runner.status.url, from_stage=req.from_stage,
                          retry_unknown_requests=req.retry_unknown)
        except RuntimeError:
            raise HTTPException(status_code=409, detail="job is running")
        return runner.status

    @app.get("/jobs/{job_id}/artifacts/{stage}", dependencies=[Depends(auth)])
    async def get_artifact(job_id: str, stage: str):
        """取中间产物（契约 §2）。JSON 产物直接返回内容，二进制走 /file 子路径。"""
        artifact_map = {
            "transcribe": "03_transcript.json",
            "translate": "04_translation.json",
            "synthesize": "05_synthesis.json",
            "align": "06_aligned.json",
            "mux": "07_outputs.json",
        }
        try:
            runner = manager.get(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="job not found")
        rel = artifact_map.get(stage)
        if rel is None:
            raise HTTPException(status_code=404, detail="unknown stage")
        path = runner.job_dir / rel
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"artifact {rel} not found")
        return json.loads(path.read_text(encoding="utf-8"))

    @app.get("/jobs/{job_id}/artifacts/{stage}/file", dependencies=[Depends(auth)])
    async def get_artifact_file(job_id: str, stage: str):
        artifact_map = {
            "download": "01_source.wav",
            "transcribe": "03_transcript.json",
            "translate": "04_translation.json",
            "synthesize": "05_synthesis.json",
            "align": "06_aligned.json",
            "mux": "07_outputs.json",
        }
        try:
            runner = manager.get(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="job not found")
        rel = artifact_map.get(stage)
        if rel is None:
            raise HTTPException(status_code=404, detail="unknown stage")
        path = runner.job_dir / rel
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"artifact {rel} not found")
        return FileResponse(path)

    def _validate_translation_segments(segments: list[Segment]) -> None:
        """Validate timeline order while keeping IDs as stable identities."""
        seen: set[int] = set()
        previous_start = -1.0
        for seg in segments:
            if (not math.isfinite(seg.start) or not math.isfinite(seg.end)
                    or seg.start < 0 or seg.end <= seg.start or seg.start < previous_start):
                raise HTTPException(
                    status_code=422,
                    detail=f"seg_{seg.id:04d} 时间轴非法：start({seg.start}) >= end({seg.end})",
                )
            if type(seg.id) is not int or seg.id <= 0 or seg.id in seen:
                raise HTTPException(
                    status_code=422,
                    detail=f"segment id 必须是唯一正整数（违规 id={seg.id}）",
                )
            seen.add(seg.id)
            previous_start = seg.start

    def save_translation(job_id: str, segments: list[Segment], base: str | None):
        with manager.operation(job_id, require_terminal=False) as runner:
            _validate_translation_segments(segments)
            current_path = runner.job_dir / review.TRANSLATION
            if current_path.exists():
                current = review.read_json(current_path)
                if [seg.id for seg in segments] != [row.get("id") for row in current.get("segments", [])]:
                    raise HTTPException(status_code=422, detail="句段编号与顺序必须匹配当前译文，不允许重新编号或排序")
            review.save_legacy(runner.job_dir, segments, base)
            return {"ok": True}

    @app.put("/jobs/{job_id}/artifacts/translate", dependencies=[Depends(auth)])
    async def put_translation(job_id: str, req: TranslateEditRequest):
        try:
            return await asyncio.to_thread(save_translation, job_id, req.segments, req.base_revision)
        except KeyError:
            raise HTTPException(status_code=404, detail="job not found")
        except StorageError:
            # Preserve the existing translation endpoint's V1 conflict envelope.
            raise HTTPException(status_code=409, detail="job is running or busy")

    app.state.manager = manager
    return app


def serve(host: str = "127.0.0.1", port: int = 0, jobs_root: Optional[Path] = None):
    """sidecar 入口：绑定动态端口，写 ~/.yt2zh/sidecar.port，首行打印 JSON。"""
    if not _HAS_FASTAPI:  # pragma: no cover
        raise RuntimeError(_FASTAPI_HINT)
    import socket

    token = secrets.token_hex(16)
    app = create_app(jobs_root or (Path.home() / ".yt2zh" / "jobs"), token=token)

    # Hold the bound descriptor until uvicorn adopts it. Closing then rebinding
    # the advertised port creates a TOCTOU race during App handshake/restart.
    with socket.socket() as sock:
        sock.bind((host, port))
        actual_port = sock.getsockname()[1]
        state_dir = Path.home() / ".yt2zh"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "sidecar.port").write_text(str(actual_port), encoding="utf-8")
        print(json.dumps({"port": actual_port, "token": token}), flush=True)
        config = uvicorn.Config(app, host=host, port=actual_port, log_level="warning")
        uvicorn.Server(config).run(sockets=[sock])
