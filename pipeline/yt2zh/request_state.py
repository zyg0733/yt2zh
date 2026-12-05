"""Persistent inference attempts; an uncertain POST is never ordinary resume work.

Only digests and bounded execution metadata belong here. Responses remain in
stage artifacts; receiving HTTP bytes does not prove those artifacts committed.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import uuid

from yt2zh.errors import StageError
from yt2zh.model_performance import milliseconds, model_identity, model_totals, text_usage
from yt2zh.schemas import utc_now_iso

JOURNAL_NAME = "request_attempts.json"
JOURNAL_SCHEMA_VERSION = 2
_STATES = frozenset({"prepared", "sent", "not_sent", "rejected", "unknown", "received", "completed"})
_BLOCKED = frozenset({"sent", "unknown", "received", "completed"})
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_INFERENCE_STAGES = ("transcribe", "translate", "synthesize", "align", "mux")
_scope: ContextVar[tuple[str, str]] = ContextVar("yt2zh_request_scope", default=("transcribe", "default"))
_activity_sink = ContextVar("yt2zh_request_activity_sink", default=None)


def inference_activity_sink():
    return _activity_sink.get()


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


class RequestReplayBlocked(StageError):
    def __init__(self, stage: str | None = None):
        super().__init__("REQUEST_RESULT_UNKNOWN",
                         "此前推理可能已执行或响应尚未保存；普通恢复不会再次提交，请显式重新执行该请求。", stage)
        self.execution_state = "unknown"


class SpeechGenerationLimit(StageError):
    """The service received the TTS request and explicitly stopped on length."""

    execution_state = "invalid_response"
    error_kind = "tts_generation_length"

    def __init__(self, stage: str, segment_id: int | None = None):
        cue = f"第 {segment_id} 句" if segment_id is not None else "该次"
        super().__init__("ALIGN_FAILED" if stage == "align" else "TTS_FAILED",
                         f"{cue}配音达到服务生成上限，音频未采用。请核对译文和模型配置后显式重新执行。", stage)


def raise_for_speech_limit(error: Exception, stage: str, segment_id: int) -> None:
    if getattr(error, "error_kind", None) == SpeechGenerationLimit.error_kind:
        raise SpeechGenerationLimit(stage, segment_id) from error


def is_known_speech_limit(row: dict) -> bool:
    return (row.get("role") == "tts" and row.get("state") == "received"
            and row.get("tts_finish_reason") == "length" and row.get("tts_finish_header_present") is True)


def _valid_speech_finish(data: dict, role: str, state: str) -> bool:
    if "tts_finish_reason" not in data and "tts_finish_header_present" not in data:
        return True
    reason = data.get("tts_finish_reason")
    present = data.get("tts_finish_header_present")
    return (role == "tts" and state in ("received", "completed") and type(present) is bool
            and reason in ("length", "stop", "unknown") and (present or reason == "unknown")
            and (reason != "length" or state == "received"))


def outcome_unknown(error: BaseException) -> bool:
    """Do not infer safety from an exception message or a generic network error."""
    return isinstance(error, RequestReplayBlocked) or getattr(error, "execution_state", None) == "unknown"


def propagate_unknown(error: BaseException, stage: str) -> None:
    if isinstance(error, StageError) and error.code == "REQUEST_STATE_INVALID":
        error.stage = stage
        raise error
    if outcome_unknown(error):
        if isinstance(error, RequestReplayBlocked):
            if error.stage is None:
                error.stage = stage
            raise error
        raise RequestReplayBlocked(stage) from error


@contextmanager
def request_scope(ctx, operation: str, stage: str | None = None):
    """Give repeated text in distinct segments distinct durable operations."""
    current_stage = stage or getattr(ctx, "request_stage", "transcribe")
    token = _scope.set((current_stage, operation))
    activity = _activity_sink.set((current_stage, ctx.emit) if callable(getattr(ctx, "emit", None)) else None)
    try:
        yield
    finally:
        _scope.reset(token)
        _activity_sink.reset(activity)


class RequestJournal:
    """Synchronous transport observer. Job-root ownership is enforced upstream."""

    def __init__(self, job_dir: Path):
        self.path = Path(job_dir) / JOURNAL_NAME
        self._lock = threading.RLock()
        self._active: dict[str, str] = {}
        self._native_starts: dict[str, float] = {}
        self._data = self._read()

    def native_model_summary(self) -> list[dict]:
        with self._lock:
            return model_totals(self._data["attempts"])

    def _read(self) -> dict:
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise StageError("REQUEST_STATE_INVALID", "推理记录路径不安全")
        if not self.path.exists():
            return {"schema_version": JOURNAL_SCHEMA_VERSION, "attempts": []}
        try:
            if not self.path.is_file() or self.path.stat().st_size > 32 * 1024 * 1024:
                raise ValueError()
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or type(data.get("schema_version")) is not int:
                raise ValueError()
            if data["schema_version"] != JOURNAL_SCHEMA_VERSION:
                raise StageError("REQUEST_STATE_INVALID", "推理记录版本不支持；原记录保留，拒绝自动恢复或转换")
            rows = data["attempts"]
            if not isinstance(rows, list) or len(rows) > 100000:
                raise ValueError()
            ids = set()
            for row in rows:
                if (not isinstance(row, dict) or row.get("state") not in _STATES
                        or not re.fullmatch(r"[0-9a-f]{32}", row.get("attempt_id", ""))
                        or row["attempt_id"] in ids
                        or row.get("stage") not in _INFERENCE_STAGES
                        or row.get("role") not in ("asr", "translate", "rewrite", "tts", "alignment")
                        or not _valid_speech_finish(row, row["role"], row["state"])
                        or ("retry_authorized" in row and type(row["retry_authorized"]) is not bool)
                        or any(not _DIGEST.fullmatch(row.get(key, "")) for key in
                               ("request_key", "input_hash", "config_hash", "operation_hash"))):
                    raise ValueError()
                ids.add(row["attempt_id"])
            return data
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            raise StageError("REQUEST_STATE_INVALID", "推理记录无效；拒绝自动重新提交") from None

    def _save(self) -> None:
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise StageError("REQUEST_STATE_INVALID", "推理记录路径不安全")
        fd, name = tempfile.mkstemp(prefix=".request-attempts-", dir=self.path.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._data, handle, ensure_ascii=False, sort_keys=True, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError:
            raise StageError("REQUEST_STATE_INVALID", "无法持久保存推理执行状态；未允许自动继续提交") from None
        finally:
            temporary.unlink(missing_ok=True)

    def __call__(self, event: dict) -> str | None:
        with self._lock:
            phase = event.get("phase")
            key = event.get("request_key")
            if phase not in _STATES or not isinstance(key, str) or not _DIGEST.fullmatch(key):
                raise StageError("REQUEST_STATE_INVALID", "推理执行事件无效")
            if phase == "prepared":
                stage, operation = _scope.get()
                operation_hash = digest([stage, operation])
                actual_key = digest([key, operation_hash])
                role = event.get("role")
                if (stage not in _INFERENCE_STAGES or role not in ("asr", "translate", "rewrite", "tts", "alignment")
                        or any(not isinstance(event.get(field), str)
                               or not _DIGEST.fullmatch(event[field]) for field in ("input_hash", "config_hash"))):
                    raise StageError("REQUEST_STATE_INVALID", "推理配置摘要无效")
                prior = [row for row in self._data["attempts"] if row["request_key"] == actual_key]
                if prior and prior[-1]["state"] in _BLOCKED and not prior[-1].get("retry_authorized", False):
                    if is_known_speech_limit(prior[-1]):
                        raise SpeechGenerationLimit(stage)
                    raise RequestReplayBlocked(stage)
                if len(self._data["attempts"]) >= 100000:
                    raise StageError("REQUEST_STATE_INVALID", "推理记录已达到上限")
                now = utc_now_iso()
                row = {"attempt_id": uuid.uuid4().hex, "request_key": actual_key,
                       "role": role, "stage": stage, "operation_hash": operation_hash,
                       "input_hash": event["input_hash"], "config_hash": event["config_hash"],
                       "state": "prepared", "created_at": now, "updated_at": now}
                model = model_identity(event.get("native_model"), role)
                if model:
                    row["native_model"] = model
                    setup_ms = milliseconds(event.get("native_setup_ms")) or 0
                    self._native_starts[row["attempt_id"]] = time.monotonic() - setup_ms / 1000
                self._data["attempts"].append(row)
                self._active[key] = row["attempt_id"]
                self._save()
                return row["attempt_id"]
            attempt_id = event.get("attempt_id") or self._active.get(key)
            row = next((row for row in reversed(self._data["attempts"])
                        if row["attempt_id"] == attempt_id), None)
            if row is None:
                raise StageError("REQUEST_STATE_INVALID", "推理执行事件缺少对应尝试")
            allowed = {"prepared": {"sent", "not_sent"},
                       "sent": {"received", "rejected", "unknown"},
                       "received": {"completed"}}
            if phase != row["state"] and phase not in allowed.get(row["state"], set()):
                raise StageError("REQUEST_STATE_INVALID", "推理执行状态转换无效")
            if not _valid_speech_finish(event, row["role"], phase):
                raise StageError("REQUEST_STATE_INVALID", "配音终态记录无效")
            if is_known_speech_limit(row) and phase == "completed":
                raise StageError("REQUEST_STATE_INVALID", "达到生成上限的音频不可视为已发布")
            if "tts_finish_reason" in event:
                if row["state"] != "sent" or phase != "received":
                    raise StageError("REQUEST_STATE_INVALID", "配音终态只可随完整响应记录一次")
                row["tts_finish_reason"] = event["tts_finish_reason"]
                row["tts_finish_header_present"] = event["tts_finish_header_present"]
            if phase in ("received", "not_sent", "rejected", "unknown") and "native_model" in row:
                started = self._native_starts.pop(row["attempt_id"], None)
                if started is not None:
                    row["native_elapsed_ms"] = round(max(0, time.monotonic() - started) * 1000, 2)
                    if phase == "received" and row["role"] in ("translate", "rewrite"):
                        usage = text_usage(event.get("native_usage"))
                        if usage:
                            row["native_usage"] = usage
            row["state"] = phase
            row["updated_at"] = utc_now_iso()
            self._save()
            return row["attempt_id"]

    def mark_attempt_completed(self, attempt_id: str) -> None:
        """Commit a single received response after its durable object is published."""
        with self._lock:
            row = next((row for row in reversed(self._data["attempts"])
                        if row["attempt_id"] == attempt_id), None)
            if row is None:
                raise StageError("REQUEST_STATE_INVALID", "持久推理结果缺少对应尝试")
            self({"phase": "completed", "request_key": row["request_key"], "attempt_id": attempt_id})

    def mark_stage_completed(self, stage: str) -> None:
        with self._lock:
            changed = False
            for row in self._data["attempts"]:
                if (row["stage"] == stage and row["state"] == "received"
                        and not is_known_speech_limit(row)):
                    row["state"] = "completed"
                    row["updated_at"] = utc_now_iso()
                    changed = True
            if changed:
                self._save()

    def authorize_reexecution(self, from_stage: str, attempt_id: str | None = None,
                              *, include_unknown: bool = True, retry_known_speech_limit: bool = False) -> None:
        """Preserve old attempts. Ordinary invalidation only refreshes completed work."""
        order = ("download", "separate", "transcribe", "translate", "synthesize", "align", "mux")
        if from_stage not in order:
            raise ValueError("unknown stage")
        eligible = set(order[order.index(from_stage):])
        with self._lock:
            changed = False
            for row in self._data["attempts"]:
                retryable = (row["state"] == "completed" or (include_unknown and row["state"] in _BLOCKED)
                             or (retry_known_speech_limit and is_known_speech_limit(row)))
                if (row["stage"] in eligible and retryable
                        and (attempt_id is None or row["attempt_id"] == attempt_id)):
                    row["retry_authorized"] = True
                    changed = True
            if attempt_id is not None and not changed:
                raise ValueError("attempt not eligible")
            if changed:
                self._save()
