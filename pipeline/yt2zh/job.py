"""Job 状态机：job.json 落盘、每阶段产物检查（断点续跑）、rerun(from_stage)。

阶段产物清单（ARCHITECTURE §4）：
  download:   01_source.wav（可能还有 01_source.mp4）
  separate:   02_vocals.wav 02_accompaniment.wav
  transcribe: 03_transcript.json
  translate:  04_translation.json
  synthesize: 05_synthesis.json + 05_audio/
  align:      06_aligned.json + 06_dubbed.wav
  mux:        07_bilingual.srt 07_subtitles.zh.srt 07_outputs.json
"""

from __future__ import annotations

import json
import hashlib
import os
import shutil
import stat
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Callable, Optional

from yt2zh import review
from yt2zh.generation_identity import GENERATION_STAGES
from yt2zh.backends.base import Backends
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, outcome_unknown, request_scope
from yt2zh.schemas import (
    ErrorInfo,
    JobOptions,
    JobOutputs,
    JobStatus,
    STAGE_ORDER,
    StageName,
    StageResult,
    SynthesisArtifact,
    RuntimeWaitInfo,
    PreDubbingReviewCheckpoint,
    utc_now_iso,
)
from yt2zh.runtime import ResourceScheduler, stage_admission, stage_model_bindings, stage_resource
from yt2zh.telemetry import CostHistory, JobTelemetry
from yt2zh.storage import CLEANUP_JOURNAL
from yt2zh.stages import (
    align,
    download,
    mux,
    separate,
    synthesize,
    transcribe,
    translate,
)

# 每阶段用于断点续跑判定的必需产物（相对 job_dir）
STAGE_ARTIFACTS: dict[str, list[str]] = {
    "download": ["01_source.wav"],
    "separate": ["02_vocals.wav", "02_accompaniment.wav"],
    "transcribe": ["03_transcript.json"],
    "translate": ["04_translation.json"],
    "synthesize": ["05_synthesis.json", "05_synthesis_cache.json"],
    "align": ["06_aligned.json", "06_dubbed.wav"],
    "mux": ["07_outputs.json", "07_subtitle_timing.json"],
}

# rerun 失效时额外清理的残留产物（glob，相对 job_dir）
STAGE_EXTRA_CLEANUP: dict[str, list[str]] = {
    "download": ["01_source.*"],
    "separate": [],
    "transcribe": ["03_asr_cache/*.json", "03_source_alignment.json"],
    "translate": [],
    "synthesize": ["05_audio/*.wav", "05_audio/*.quality.json", "05_voice_ref.json", "05_ref.wav"],
    "align": ["06_audio/*.wav"],
    "mux": ["07_output.*", "07_bilingual.srt", "07_subtitles.zh.srt", "07_quality.json", "07_subtitle_timing.json"],
}

# 阶段 → 契约 §4 错误码（与 stage 内部 StageError 使用的错误码统一，
# 避免 job.py 拼出的 {STAGE}_FAILED 与阶段内部码不一致，如 transcribe→ASR_FAILED）
STAGE_ERROR_CODES: dict[str, str] = {
    "download": "DOWNLOAD_FAILED",
    "separate": "SEPARATE_FAILED",
    "transcribe": "ASR_FAILED",
    "translate": "TRANSLATE_FAILED",
    "synthesize": "TTS_FAILED",
    "align": "ALIGN_FAILED",
    "mux": "MUX_FAILED",
}

_STAGE_MODULES = {
    "download": download,
    "separate": separate,
    "transcribe": transcribe,
    "translate": translate,
    "synthesize": synthesize,
    "align": align,
    "mux": mux,
}

EmitFn = Callable[[dict], None]


class JobContext:
    """契约 §3：job_dir / options / backends / emit / is_canceled。"""

    def __init__(
        self,
        job_dir: Path,
        options: JobOptions,
        backends: Backends,
        emit: EmitFn,
        is_canceled: Callable[[], bool],
        requests: RequestJournal | None = None,
    ):
        self.job_dir = job_dir
        self.options = options
        self.backends = backends
        self.emit = emit
        self.is_canceled = is_canceled
        self.requests = requests
        self.request_stage = "transcribe"


class JobRunner:
    """单任务状态机。run() 可重复调用：已完成且产物齐备的阶段自动跳过。"""

    def __init__(
        self,
        url: str,
        options: JobOptions,
        backends: Backends,
        jobs_root: Path | str,
        job_id: Optional[str] = None,
        title: Optional[str] = None,
        scheduler: Optional[ResourceScheduler] = None,
        history: Optional[CostHistory] = None,
    ):
        self.job_id = job_id or uuid.uuid4().hex[:12]
        self.jobs_root = Path(jobs_root)
        self.job_dir = self.jobs_root / self.job_id
        self.job_dir.mkdir(parents=True, exist_ok=True)
        self.backends = backends
        self.options = options
        self.scheduler = scheduler
        self.telemetry = JobTelemetry(self.job_dir, options, history or CostHistory(self.jobs_root / ".runtime" / "history.sqlite3"))
        self._cancel = threading.Event()
        self.requests = RequestJournal(self.job_dir)
        self._bind_backend_cancellation()
        self._listeners: list[EmitFn] = []
        self._lock = threading.Lock()
        self._progress_lock = threading.Lock()
        self._latest_progress: dict | None = None
        self._latest_inference: dict | None = None
        # job.log 追加写专用锁（不能用 _lock：run() 全程持有它）
        self._log_lock = threading.Lock()

        self.status = JobStatus(
            job_id=self.job_id,
            url=url,
            title=title,
            state="queued",
            stages={s: "pending" for s in STAGE_ORDER},
            job_dir=str(self.job_dir),
        )
        self._save()

    @classmethod
    def from_existing(
        cls,
        job_dir: Path | str,
        backends: Backends,
        jobs_root: Path | str | None = None,
        scheduler: Optional[ResourceScheduler] = None,
        history: Optional[CostHistory] = None,
    ) -> "JobRunner":
        """从已有 job_dir/job.json 恢复 JobRunner（sidecar 重启恢复用）。

        不重建/覆盖产物；取消标志初始化为未取消、无运行线程。若崩溃前
        状态停在 running（进程已死），转为 failed（INTERNAL_ERROR），
        running 中的阶段回置 pending，可随后 rerun 恢复。
        """
        job_dir = Path(job_dir)
        data = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
        raw_options = data.get("options")
        if (not isinstance(raw_options, dict) or raw_options.get("config_version") != 2
                or "services" not in raw_options):
            raise StageError("CONFIG_VERSION_UNSUPPORTED", "任务配置版本不受支持；请使用当前配置创建新任务")
        options = JobOptions.model_validate(raw_options)
        status_data = {k: v for k, v in data.items() if k != "options"}

        runner = cls.__new__(cls)
        runner.job_id = status_data["job_id"]
        runner.jobs_root = Path(jobs_root) if jobs_root else job_dir.parent
        runner.job_dir = job_dir
        runner.backends = backends
        runner.options = options
        runner.scheduler = scheduler
        runner.telemetry = JobTelemetry(job_dir, options, history or CostHistory(runner.jobs_root / ".runtime" / "history.sqlite3"), restore=True)
        runner._cancel = threading.Event()
        runner.requests = RequestJournal(job_dir)
        runner._bind_backend_cancellation()
        runner._listeners = []
        runner._lock = threading.Lock()
        runner._progress_lock = threading.Lock()
        runner._latest_progress = None
        runner._latest_inference = None
        runner._log_lock = threading.Lock()
        runner.status = JobStatus.model_validate(status_data)
        if runner.status.stages.get("download") == "done" or (job_dir / "01_source.presentation.json").exists():
            runner._load_source_preview()
        runner._sync_subtitle_status()
        # 排队信息只属于上一次进程生命周期；恢复后不能保留陈旧队列位置。
        runner.status.runtime_wait = None
        if (runner.status.state == "awaiting_review" and runner.status.review_checkpoint_kind == "source"
                and runner.status.source_review_checkpoint is not None
                and runner.status.source_review_checkpoint.approved):
            runner.status.source_review_checkpoint.approved = False
            runner._save()
        if (runner.status.state == "awaiting_review"
                and runner.status.review_checkpoint_kind != "source"
                and runner.status.review_checkpoint is not None
                and runner.status.review_checkpoint.approved):
            # start() durably writes queued before dispatch. A fresh owner
            # finding awaiting_review+approved therefore recovered the gap
            # between approval and dispatch, not a running inference. Keep it
            # idle and require a new explicit confirmation; ordinary resume
            # must neither bypass this checkpoint nor replay unknown requests.
            runner.status.review_checkpoint.approved = False
            runner._save()
        # 崩溃恢复：running（执行中被打断）与 queued（还没轮到执行）都转
        # failed——queued 永远不会被调度，留着只会永远卡住
        if runner.status.state in ("running", "queued"):
            interrupted = runner.status.state == "running"
            runner.status.state = "failed"
            runner.status.current_stage = None
            runner.status.error = ErrorInfo(
                code="INTERNAL_ERROR",
                message=(
                    "sidecar 重启导致任务中断，可重跑恢复"
                    if interrupted
                    else "sidecar 重启导致排队任务失效，可重跑恢复"
                ),
                stage=None,
            )
            for stage, st in runner.status.stages.items():
                if st == "running":
                    runner.status.stages[stage] = "pending"  # type: ignore[index]
            runner._save()
        return runner

    # ------------------------------------------------------------------
    # 状态持久化 / 事件
    # ------------------------------------------------------------------
    @property
    def status_path(self) -> Path:
        return self.job_dir / "job.json"

    def _load_source_preview(self) -> None:
        from yt2zh import source_presentation
        from yt2zh.schemas import SourcePreview
        record = source_presentation.read_record(self.job_dir, self.status.url)
        preview = source_presentation.summary(record)
        self.status.source_preview = SourcePreview.model_validate(preview) if preview else None

    def _sync_subtitle_status(self) -> None:
        self.status.output_format = "srt" if self.options.output == "srt" else None
        self.status.subtitle_imported = True if self.options.subtitle_input_path is not None else None

    def _save(self) -> None:
        # job.json = JobStatus + options 参数快照（ARCHITECTURE §4）
        # 原子写：临时文件 + os.replace，崩溃不会留下截断的半个 JSON
        self._sync_subtitle_status()
        data = self.status.model_dump(exclude={"source_preview"})
        data["options"] = self.options.model_dump()
        tmp = self.status_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        os.replace(tmp, self.status_path)

    def add_listener(self, fn: EmitFn) -> None:
        self._listeners.append(fn)

    def emit(self, event: dict) -> None:
        with self._progress_lock:
            if event.get("type") in ("progress", "inference"):
                stage = event.get("stage")
                if self.status.state == "running" and self.status.current_stage == stage and self.status.stages.get(stage) == "running":
                    if event["type"] == "inference":
                        self._latest_inference = dict(event)
                    else:
                        self._latest_progress = dict(event)
            elif event.get("type") in {"stage", "job"}:
                self._latest_progress = None
                self._latest_inference = None
        if event.get("type") == "log":
            self._append_log(event)
        for fn in list(self._listeners):
            try:
                fn(event)
            except Exception:  # noqa: BLE001 - 监听器异常不影响任务
                pass

    def latest_progress_event(self, *, inference=False) -> dict | None:
        """Reconnect snapshot only; observing progress never rewrites job.json."""
        with self._progress_lock:
            event = self._latest_inference if inference else self._latest_progress
            stage = self.status.current_stage
            if self.status.state != "running" or self.status.stages.get(stage) != "running" or event is None or event.get("stage") != stage:
                return None
            return dict(event)

    def _append_log(self, event: dict) -> None:
        """log 事件同步落盘 job_dir/job.log（契约 v2：GET /jobs/{id}/logs 数据源）。

        格式："ISO时间 [level] stage message"；线程安全（_log_lock），
        写盘失败不影响任务本身。
        """
        stage = self.status.current_stage or "-"
        line = (
            f"{utc_now_iso()} [{event.get('level', 'info')}] "
            f"{stage} {event.get('message', '')}\n"
        )
        try:
            with self._log_lock:
                with open(self.job_dir / "job.log", "a", encoding="utf-8") as f:
                    f.write(line)
        except OSError:  # noqa: BLE001 - 日志落盘失败不阻塞任务
            pass

    def cancel(self) -> None:
        self._cancel.set()

    def _bind_backend_cancellation(self) -> None:
        seen = set()
        for role, backend in (("asr", self.backends.asr), ("translate", self.backends.translator),
                              ("tts", self.backends.tts), ("rewrite", self.backends.rewriter),
                              ("alignment", getattr(self.backends, "aligner", None))):
            client = getattr(backend, "client", None)
            if client is None or id(client) in seen:
                continue
            seen.add(id(client))
            if getattr(client, "request_role", "inference") == "inference":
                client.request_role = role
            cancel = getattr(client, "set_cancel_event", None)
            if callable(cancel):
                cancel(self._cancel)
            observe = getattr(client, "set_request_observer", None)
            if callable(observe):
                observe(self.requests)

    def is_canceled(self) -> bool:
        return self._cancel.is_set()

    # ------------------------------------------------------------------
    # 断点续跑 / 重跑
    # ------------------------------------------------------------------
    def _stage_artifacts(self, stage):
        required = list(STAGE_ARTIFACTS[stage])
        if (stage == "transcribe" and self.options.forced_alignment == "source_and_dubbed"
                and self.options.subtitle_input_path is None and self.options.output != "srt"):
            required.append("03_source_alignment.json")
        return required

    def _asr_cache_generation_current(self):
        """A new source aligner does not invalidate the original ASR requests."""
        from yt2zh.generation_identity import asr_cache_fingerprint
        try:
            folder = review._safe_relative(self.job_dir, "03_asr_cache")
            if not folder.is_dir():
                return False
            files = list(folder.glob("*.json"))
            if len(files) > 10000:
                return False
            expected = asr_cache_fingerprint(self.job_dir, self.options)
            found = False
            for path in files:
                data = review.read_json(review._safe_relative(self.job_dir, "03_asr_cache/" + path.name))
                binding = data.get("binding")
                if isinstance(binding, dict) and "generation" in binding:
                    found = True
                    if binding["generation"] != expected:
                        return False
            return found
        except (OSError, ValueError, review.ReviewError):
            return False

    def _stage_done(self, stage: str) -> bool:
        if self.status.stages.get(stage) != "done":
            return False
        if not all(
            (self.job_dir / rel).exists() for rel in self._stage_artifacts(stage)
        ):
            return False
        if stage in GENERATION_STAGES and not review.stage_current(self.job_dir, stage, self.options):
            return False
        if stage == "synthesize":
            # 逐句核验：05_synthesis.json 里每个 tts_path 都必须存在
            try:
                art = SynthesisArtifact.model_validate_json(
                    (self.job_dir / "05_synthesis.json").read_text(encoding="utf-8")
                )
            except Exception:  # noqa: BLE001 - 产物损坏视为未完成
                return False
            return all(
                bool(seg.tts_path) and (self.job_dir / seg.tts_path).exists()
                for seg in art.segments
            )
        return True

    def _invalidate_from(self, from_stage: str, *, preserve_asr_cache: bool = False) -> None:
        idx = STAGE_ORDER.index(from_stage)
        # A new ASR base must never silently orphan or overwrite user revisions.
        from yt2zh.source_review import NAME as source_revision_name
        source_revision_path = review._safe_relative(self.job_dir, source_revision_name)
        if idx <= STAGE_ORDER.index('transcribe') and source_revision_path.exists():
            raise review.ReviewError('SOURCE_REVISION_BASE_CHANGED','已有原文修订，未自动重识别或覆盖原始ASR；请先核对源输入和配置')
        if self.job_dir.is_symlink() or self.jobs_root.is_symlink():
            raise review.ReviewError("REVIEW_UNSAFE_PATH", "任务目录不能指向符号链接")
        deletions: set[Path] = set()
        # Validate the entire existing whitelist before changing receipts or
        # deleting anything. glob follows linked cache directories; those must
        # never turn an ordinary rerun into deletion of external media.
        for stage in STAGE_ORDER[idx:]:
            for rel in self._stage_artifacts(stage):
                path = review._safe_relative(self.job_dir, rel)
                if path.exists():
                    if not path.is_file():
                        raise review.ReviewError("REVIEW_UNSAFE_PATH", "阶段产物不是普通文件")
                    deletions.add(path)
            for pattern in STAGE_EXTRA_CLEANUP[stage]:
                if preserve_asr_cache and stage == "transcribe" and pattern == "03_asr_cache/*.json":
                    continue
                parent = Path(pattern).parent.as_posix()
                if parent != ".":
                    review._safe_relative(self.job_dir, parent)
                for path in self.job_dir.glob(pattern):
                    checked = review._safe_relative(self.job_dir, path.relative_to(self.job_dir).as_posix())
                    if checked.is_file():
                        deletions.add(checked)
        if idx <= STAGE_ORDER.index("synthesize"):
            self._snapshot_synthesis_previous()
        if from_stage == "download":
            self.status.source_preview = None
        review.invalidate_receipts(self.job_dir, from_stage)
        self.telemetry.invalidate_from(from_stage)
        for stage in STAGE_ORDER[idx:]:
            self.status.stages[stage] = "pending"  # type: ignore[index]
        for path in sorted(deletions):
            path.unlink()
        self._save()

    def _snapshot_synthesis_previous(self) -> None:
        """Preserve real old05 bytes before replacement; never certify migration.

        Current04 may already contain a new CAS edit. The manifest labels it as
        an invalidation-time snapshot, not proof of what the old05 actually said.
        Immutable new TTS objects are outside this whitelist and stay in place.
        """
        audio_dir = review._safe_relative(self.job_dir, "05_audio")
        names = {name for name in ("05_synthesis.json", "05_synthesis_cache.json",
                                  "05_voice_ref.json", "05_ref.wav")
                 if (self.job_dir / name).exists()}
        if audio_dir.exists():
            if not audio_dir.is_dir():
                raise review.ReviewError("REVIEW_BACKUP_INVALID", "旧配音目录不是普通目录，未开始替换")
            names.update(str(path.relative_to(self.job_dir))
                         for path in audio_dir.iterdir()
                         if path.suffix == ".wav" or path.name.endswith(".quality.json"))
        if not names:
            return
        names.update(name for name in (review.TRANSLATION, review.RECEIPTS)
                     if (self.job_dir / name).exists())

        def checksum(path):
            value = hashlib.sha256()
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise review.ReviewError("REVIEW_BACKUP_INVALID", "旧配音包含非普通文件，未开始替换")
                while block := stream.read(1024 * 1024):
                    value.update(block)
                after = os.fstat(stream.fileno())
                if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                    raise review.ReviewError("REVIEW_BACKUP_INVALID", "备份时旧配音发生变化，未开始替换")
            return value.hexdigest()

        paths = {name: review._safe_relative(self.job_dir, name) for name in sorted(names)}
        manifest = {"schema_version": 1,
                    "scope": "original_synthesis_bytes_not_new_generation_receipts",
                    "translation_scope": "current_at_invalidation_not_certified_old_tts_source",
                    "files": {name: checksum(path) for name, path in paths.items()}}
        backups = review._safe_relative(self.job_dir, "05_previous")
        backups.mkdir(mode=0o700, exist_ok=True)
        destination = review._safe_relative(self.job_dir, "05_previous/" + review.digest(manifest))
        if destination.exists():
            if not destination.is_dir() or review.read_json(destination / "manifest.json") != manifest:
                raise review.ReviewError("REVIEW_BACKUP_INVALID", "已有旧配音备份不能验证，未开始替换")
            for name, expected in manifest["files"].items():
                relative = (destination.relative_to(self.job_dir) / name).as_posix()
                if checksum(review._safe_relative(self.job_dir, relative)) != expected:
                    raise review.ReviewError("REVIEW_BACKUP_INVALID", "已有旧配音备份发生变化，未开始替换")
            return
        staging = Path(tempfile.mkdtemp(prefix=".05-backup-", dir=self.job_dir))
        # Incomplete staging is deliberately retained on failure. No user or
        # previously published backup is removed in an error cleanup handler.
        for name, path in paths.items():
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target, follow_symlinks=False)
            if checksum(target) != manifest["files"][name] or checksum(path) != manifest["files"][name]:
                raise review.ReviewError("REVIEW_BACKUP_INVALID", "旧配音备份校验失败，原文件保留")
        review.atomic_json(staging / "manifest.json", manifest)
        os.rename(staging, destination)
        folder_fd = os.open(backups, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fsync(folder_fd)
        finally:
            os.close(folder_fd)

    def rerun(self, source: str, from_stage: str, *, reset_cancel: bool = True,
              retry_unknown_requests: bool = False) -> JobStatus:
        """产物编辑后从某阶段重跑（契约：POST /jobs/{id}/rerun）。"""
        if from_stage not in STAGE_ORDER:
            raise ValueError(f"未知阶段：{from_stage}")
        subtitle_only = self.options.output == "srt"
        if subtitle_only and from_stage in ("synthesize", "align"):
            from_stage = "mux"
        if (STAGE_ORDER.index(from_stage)>STAGE_ORDER.index('translate')
                and (self.job_dir/review.TRANSLATION).exists()
                and not review.stage_current(self.job_dir,'translate',self.options)):
            from_stage='translate'
        # cancel 是一次运行生命周期内的信号。只有显式 rerun 才复位，避免
        # “线程尚未真正进入 run() 时用户先点取消”被 run() 开头清掉的竞态。
        if reset_cancel:
            self._cancel.clear()
        if (not subtitle_only and STAGE_ORDER.index(from_stage) > STAGE_ORDER.index("synthesize")
                and self.status.stages.get("synthesize") == "done"
                and (not self._stage_done("synthesize")
                     or ((self.job_dir / CLEANUP_JOURNAL).exists() and not self._stage_done("align")))):
            from_stage = "synthesize"  # cleaned/partial cache: rebuild alignment too
        # Preserve verifiable previous outputs BEFORE unlinking any downstream file.
        # A failed backup must not be reported as an accepted successful regeneration.
        try:
            review.snapshot_previous(self.job_dir)
            if (not subtitle_only and STAGE_ORDER.index(from_stage) > STAGE_ORDER.index("synthesize")
                    and (self.job_dir / review.TRANSLATION).exists()
                    and not review.stage_current(self.job_dir, "synthesize")):
                from_stage = "synthesize"
            if (not subtitle_only and from_stage == "mux" and (self.job_dir / review.TRANSLATION).exists()
                    and not review.stage_current(self.job_dir, "align")):
                from_stage = "align"
            if self.is_canceled():
                return self.run(source)  # no unlink after cancel during preparation
            # Explicit rerun can repeat completed work and a reported TTS limit.
            # Other uncommitted or uncertain work needs the separate retry choice.
            self.requests.authorize_reexecution(from_stage, include_unknown=retry_unknown_requests,
                                               retry_known_speech_limit=True)
            self._invalidate_from(from_stage)
        except Exception as exc:
            self.status.state = "failed"
            self.status.error = ErrorInfo(code="REVIEW_PREPARE_FAILED", message=str(exc), stage=None)
            self._save()
            self.emit({"type": "job", "state": "failed", "outputs": None})
            return self.status
        return self.run(source)

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    def _wait_for_source_review(self) -> bool:
        if not self.options.review_before_translate:
            return False
        from yt2zh.source_checkpoint import checkpoint, pending
        report = checkpoint(self.job_dir, {**self.status.model_dump(), "options": self.options.model_dump()})
        if not report["available"]:
            raise StageError("SOURCE_CHECKPOINT_NOT_READY", "当前原文尚不可确认，请先恢复识别或字幕导入", "transcribe")
        if report["approved"]:
            return False
        self.status.source_review_checkpoint = pending(report)
        self.status.review_checkpoint_kind = "source"
        self.status.state = "awaiting_review"
        self.status.current_stage = self.status.runtime_wait = None
        self.status.error = None
        self._save()
        self.emit({"type": "log", "level": "info", "message": "原文已保存，等待校订原文与任务术语并确认后翻译"})
        return True

    def _wait_for_pre_dubbing_review(self) -> bool:
        if not self.options.review_before_tts:
            return False
        from yt2zh.task_repository import pre_dubbing_checkpoint
        record = {**self.status.model_dump(), "options": self.options.model_dump()}
        checkpoint = pre_dubbing_checkpoint(self.job_dir, record)
        if not checkpoint["available"]:
            raise StageError("REVIEW_CHECKPOINT_NOT_READY", "当前转写与译文尚不可校对，请先恢复上游阶段", "translate")
        if checkpoint["approved"]:
            return False
        self.status.review_checkpoint = PreDubbingReviewCheckpoint(
            revision=checkpoint["revision"], revision_number=checkpoint["revision_number"])
        self.status.state = "awaiting_review"
        self.status.review_checkpoint_kind = "translation"
        self.status.current_stage = self.status.runtime_wait = None
        self.status.error = None
        self._save()
        next_output = "字幕" if self.options.output == "srt" else "配音"
        self.emit({"type": "log", "level": "info", "message": f"译文已保存，等待校对确认后生成{next_output}"})
        return True

    def run(self, source: str) -> JobStatus:
        with self._lock:
            self.telemetry.new_attempt()
            self.status.state = "running"
            self.status.review_checkpoint_kind = None
            self.status.error = None
            self._save()
            ctx = JobContext(
                job_dir=self.job_dir,
                options=self.options,
                backends=self.backends,
                emit=self.emit,
                is_canceled=self.is_canceled,
                requests=self.requests,
            )
            terminal_outputs = None
            subtitle_only = self.options.output == "srt"
            no_media_needed = subtitle_only and self.options.subtitle_input_path is not None
            try:
                for stage in STAGE_ORDER:
                    if self.is_canceled():
                        raise JobCanceledError()
                    skipped = (
                        no_media_needed and stage in ("download", "separate")
                        or subtitle_only and stage in ("synthesize", "align")
                        or stage == "separate" and (not self.options.separate_vocals or self.backends.separator is None)
                    )
                    if skipped:
                        self.status.stages[stage] = "skipped"  # type: ignore[index]
                        self.emit({"type": "stage", "stage": stage, "status": "skipped"})
                        self._save()
                        continue
                    # Consent must also guard an existing/current translation:
                    # resume or a later-stage rerun cannot skip this boundary.
                    if stage == "translate" and self._wait_for_source_review():
                        break
                    if stage == "translate":
                        # A changed layout must not abandon unresolved work
                        # under retired IDs, even when stage caches are current.
                        from yt2zh.source_structure import assert_request_barrier
                        assert_request_barrier(self.job_dir)
                    if self._stage_done(stage):
                        continue  # 断点续跑：产物齐备，跳过
                    checkpoint_stage = "mux" if subtitle_only else "synthesize"
                    if stage == checkpoint_stage and self._wait_for_pre_dubbing_review():
                        break
                    generation_changed = (stage in GENERATION_STAGES
                                          and review.generation_changed(self.job_dir, stage, self.options))
                    if stage not in review.DOWNSTREAM:
                        recovery = None
                        if (stage == 'transcribe' and self.options.source_audio_tail is not None
                                and self.options.subtitle_input_path is None):
                            from yt2zh.transcription_recovery import validate_recovery
                            recovery = validate_recovery(self.job_dir, self.options)
                        # Rebuilding an upstream input may change every later
                        # stage. Preserve the last complete result before
                        # discarding old translation/TTS caches; otherwise
                        # resume can pair a new transcript with old speech.
                        review.snapshot_previous(self.job_dir)
                        if self.is_canceled():
                            raise JobCanceledError()
                        if generation_changed and recovery is None:
                            # Same wire can belong to a new requested generation
                            # (clamped summary budget or unbiased reference ASR).
                            # Only committed prior work may be regenerated here;
                            # UNKNOWN/received still require explicit retry.
                            self.requests.authorize_reexecution(stage, include_unknown=False)
                        # Partial window responses are durable inference work.
                        # Ordinary resume reuses their verified bytes; explicit
                        # rerun and changed upstream generations clear them.
                        self._invalidate_from(stage, preserve_asr_cache=(stage == "transcribe"
                                              and (not generation_changed or recovery is not None
                                                   or self._asr_cache_generation_current())))
                    # A changed/missing upstream artifact invalidates ALL downstream
                    # receipts, even on direct resume rather than explicit rerun.
                    if stage in review.DOWNSTREAM:
                        review.snapshot_previous(self.job_dir)
                        if self.is_canceled():
                            raise JobCanceledError()
                        if generation_changed:
                            self.requests.authorize_reexecution(stage, include_unknown=False)
                            self._invalidate_from(stage)
                        else:
                            review.invalidate_receipts(self.job_dir, stage)
                    self.status.current_stage = stage  # type: ignore[assignment]
                    self._save()

                    def on_wait(info: RuntimeWaitInfo) -> None:
                        self.status.runtime_wait = info
                        self._save()
                        self.emit(
                            {
                                "type": "queue",
                                "status": "waiting",
                                "resource": info.resource,
                                "reason": info.reason,
                                "position": info.position,
                                "required_memory_gb": info.required_memory_gb,
                                "available_memory_gb": info.available_memory_gb,
                                "models": info.models,
                            }
                        )

                    def on_acquired() -> None:
                        waited = self.status.runtime_wait
                        self.status.runtime_wait = None
                        self._save()
                        if waited is not None:
                            self.emit(
                                {
                                    "type": "queue",
                                    "status": "acquired",
                                    "resource": waited.resource,
                                    "reason": waited.reason,
                                    "position": None,
                                }
                            )

                    self.telemetry.queued(stage)
                    if stage == "align" and not align.prepare_admission(ctx):
                        resource, memory_gb, models, model_bindings = "media_cpu", 0.0, [], []
                    else:
                        resource = stage_resource(stage, self.options)
                        memory_gb, models = stage_admission(stage, self.options)
                        model_bindings = stage_model_bindings(stage, self.options)
                    def prepare_native_memory():
                        from yt2zh.managed_audio import release_idle_native_workers
                        release_idle_native_workers(self.is_canceled, on_wait=lambda: on_wait(RuntimeWaitInfo(
                            resource="inference", reason="等待本机模型结束后释放上一阶段内存", position=1)))
                    admission_prepare = memory_preparation_needed = None
                    if resource == "inference":
                        from yt2zh.managed_audio import has_native_workers
                        admission_prepare = prepare_native_memory
                        native_stage = any(binding.get("execution_scope") == "managed_local_process" for binding in model_bindings)
                        memory_preparation_needed = lambda: native_stage or has_native_workers()
                    if (self.scheduler is None and admission_prepare is not None
                            and memory_preparation_needed()):
                        admission_prepare()
                        on_acquired()
                    def acquire_stage_memory(required, stage_models, bindings, **reservation):
                        return self.scheduler.acquire(
                            job_id=self.job_id,
                            resource=resource,
                            is_canceled=self.is_canceled,
                            on_wait=on_wait,
                            on_acquired=on_acquired,
                            memory_gb=required,
                            priority=self.options.priority,
                            models=stage_models,
                            model_bindings=bindings,
                            before_memory_admission=admission_prepare,
                            memory_preparation_needed=memory_preparation_needed,
                            **reservation,
                        )
                    lease = None
                    if self.scheduler is not None:
                        if stage == "align" and resource == "inference":
                            from yt2zh.native_rewrite_route import acquire
                            lease = acquire(ctx, acquire_stage_memory, memory_gb, models, model_bindings)
                        else:
                            lease = acquire_stage_memory(memory_gb, models, model_bindings)
                    try:
                        if self.is_canceled():
                            raise JobCanceledError()
                        self.telemetry.started(stage)
                        self.status.stages[stage] = "running"  # type: ignore[index]
                        self.emit({"type": "stage", "stage": stage, "status": "running"})
                        self._save()

                        module = _STAGE_MODULES[stage]
                        ctx.request_stage = stage
                        with request_scope(ctx, "default", stage):
                            if stage == "download":
                                result: StageResult = module.run(ctx, source)
                            else:
                                result = module.run(ctx)
                    finally:
                        if lease is not None:
                            lease.release()

                    if self.is_canceled():
                        raise JobCanceledError()
                    missing = [
                        rel for rel in self._stage_artifacts(stage)
                        if not (self.job_dir / rel).exists()
                    ]
                    if missing:
                        raise StageError(
                            STAGE_ERROR_CODES[stage],
                            f"阶段产物缺失：{missing}",
                            stage,
                        )
                    if stage in GENERATION_STAGES:
                        review.record_stage(self.job_dir, stage, self.options)
                    self.requests.mark_stage_completed(stage)
                    self.telemetry.finish_current("done")
                    self.status.stages[stage] = "done"  # type: ignore[index]
                    stage_event = {"type": "stage", "stage": stage, "status": "done"}
                    if stage == "download":
                        self._load_source_preview()
                        if self.status.source_preview:
                            stage_event["source_preview"] = self.status.source_preview.model_dump(exclude_none=True)
                    self.emit(stage_event)
                    self.emit(
                        {"type": "log", "level": "info", "message": result.summary}
                    )
                    self._save()

                if self.is_canceled():
                    raise JobCanceledError()
                if self.status.state != "awaiting_review":
                    self.status.current_stage = None
                    self.status.runtime_wait = None
                    self.status.state = "done"
                    outputs = mux.outputs_from_artifact(self.job_dir)
                    terminal_outputs = outputs.model_dump()
            except JobCanceledError:
                self.telemetry.finish_current("canceled")
                # 取消时把仍在 running 的阶段回置 pending，便于后续续跑/重跑
                cur = self.status.current_stage
                if cur and self.status.stages.get(cur) == "running":
                    self.status.stages[cur] = "pending"  # type: ignore[index]
                self.status.current_stage = None
                self.status.runtime_wait = None
                self.status.state = "canceled"
            except StageError as e:
                self.telemetry.finish_current("failed")
                self.status.current_stage = None
                self.status.runtime_wait = None
                self.status.state = "failed"
                self.status.error = ErrorInfo(code=e.code, message=e.message, stage=e.stage)  # type: ignore[arg-type]
                if e.stage:
                    self.status.stages[e.stage] = "failed"  # type: ignore[index]
                    # 仅当错误确属某阶段时才发 stage 事件，不谎报 mux failed
                    self.emit({"type": "stage", "stage": e.stage, "status": "failed"})
                # 失败原因同步落 job.log（契约 v2：logs 端点排障数据源）
                self.emit(
                    {
                        "type": "log",
                        "level": "error",
                        "message": f"{e.code}: {e.message}",
                    }
                )
            except Exception as e:  # noqa: BLE001
                self.telemetry.finish_current("failed")
                stage = self.status.current_stage
                self.status.current_stage = None
                self.status.runtime_wait = None
                self.status.state = "failed"
                if outcome_unknown(e):
                    error = RequestReplayBlocked(stage)
                    self.status.error = ErrorInfo(code=error.code, message=error.message, stage=stage)
                else:
                    self.status.error = ErrorInfo(code="INTERNAL_ERROR", message=str(e), stage=stage)
                if stage:
                    self.status.stages[stage] = "failed"  # type: ignore[index]
                self.emit({"type": "log", "level": "error", "message": self.status.error.message})
            self._save()
            # Terminal SSE may trigger immediate app exit. Publish only after
            # job.json contains the same outcome, so restart cannot lose it.
            self.emit({"type": "job", "state": self.status.state, "outputs": terminal_outputs,
                       "source_review_checkpoint": (self.status.source_review_checkpoint.model_dump()
                                                    if self.status.source_review_checkpoint else None),
                       "review_checkpoint_kind": self.status.review_checkpoint_kind,
                       "review_checkpoint": (self.status.review_checkpoint.model_dump()
                                             if self.status.review_checkpoint else None)})
        return self.status

def new_runner(
    url: str,
    options: JobOptions,
    backends: Backends,
    jobs_root: Path | str,
    job_id: Optional[str] = None,
    title: Optional[str] = None,
) -> JobRunner:
    return JobRunner(
        url, options, backends, jobs_root, job_id=job_id, title=title
    )
