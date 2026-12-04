"""Shared task use cases. No FastAPI or HTTP server dependency."""
from __future__ import annotations
import asyncio
from contextlib import contextmanager
from copy import deepcopy
import json, os, secrets, threading, time, uuid, tempfile
from pathlib import Path
from typing import Optional
from yt2zh import review, quality, reference_audio, media_inspection
from yt2zh.backends.base import Backends
from yt2zh.errors import StageError, JobCanceledError
from yt2zh.telemetry import CostHistory
from yt2zh.storage import StorageService, StorageError, TaskRecycleStore, TaskRecoveryStore, checked_job_dir, RECORD_MARKER, local_path
from yt2zh.job import JobRunner
from yt2zh.runtime import ResourceScheduler, option_issue, freeze_service_endpoints, preflight
from yt2zh.schemas import STAGE_ORDER, JobOptions, PreDubbingReviewCheckpoint
from yt2zh.backends.factory import build_backends
from yt2zh.task_repository import TaskRepository, TaskRootOwner, normalize_task_root
TERMINAL_STATES = ("done", "failed", "canceled")
IDLE_STATES = (*TERMINAL_STATES, "awaiting_review")


def preview_reference_processing(repository, job_id: str, **arguments) -> dict:
    """Shared pure query for HTTP and owner-free CLI candidate previews."""
    from yt2zh import reference_processing, reference_settings
    record = repository.read(job_id)
    folder = repository.root / job_id
    result = reference_processing.preview(folder, record, **arguments)
    # A long PCM read must not make a stale settings response usable.
    reference_settings.check_token(folder, repository.read(job_id), arguments["expected_token"])
    return result


class TaskManager:
    """任务注册表：JobRunner + 后台线程 + SSE 订阅队列。

    启动时扫描 jobs_root/*/job.json 重建注册表（重启恢复）：
    恢复的 JobRunner 取消标志为空、无运行线程；崩溃前停在 running 的
    任务由 JobRunner.from_existing 标记为 failed（可重跑恢复）。
    """

    def __init__(
        self, jobs_root: Path, token: Optional[str] = None,
        runtime_limits: Optional[dict[str, int]] = None, backend_factory=None,
    ):
        self.jobs_root = normalize_task_root(jobs_root)
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self._owner = TaskRootOwner(self.jobs_root)
        self.backend_factory = backend_factory or build_backends
        self.repository = TaskRepository(self.jobs_root)
        self.token = token or secrets.token_hex(16)
        self.jobs: dict[str, JobRunner] = {}
        self.scheduler = ResourceScheduler(runtime_limits)
        self.history = CostHistory(self.jobs_root / ".runtime" / "history.sqlite3")
        self.dropped_events = 0
        self._threads_lock = threading.RLock()
        self._maintenance: set[str] = set()
        self._read_leases: dict[str, set[str]] = {}
        self._media_sessions: dict[tuple[str, str], dict] = {}
        self._export_destinations: dict[tuple[str, str], Path] = {}
        self._pending_references: dict[str, Path] = {}
        self._deleted: set[str] = set()
        self._deleted_results: dict[str, dict] = {}
        self._retained_sources: list[Path] = []
        self._recycle = TaskRecycleStore(self._owner)
        self._recycle_protection_error = False
        self.threads: dict[str, threading.Thread] = {}
        self.subscribers: dict[str, list[asyncio.Queue]] = {}
        # 引擎事件（契约 v2 §2 GET /engine/events）的订阅队列
        self.engine_subscribers: list[asyncio.Queue] = []
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        try:
            for item in self._recycle.records():
                self._deleted.add(item["job_id"])
                self._deleted_results[item["job_id"]] = item["result"]
                self._retained_sources.extend(Path(path) for path in item["protected_paths"])
        except StorageError:
            # Queries/startup remain available, but destructive maintenance
            # must not proceed with an unknown retained-input protection set.
            self._recycle_protection_error = True
        self._restore_existing()

    def close(self):
        with self._threads_lock:
            if (self._maintenance or self._read_leases or self._export_destinations
                    or any(thread.is_alive() for thread in self.threads.values())
                    or any(runner._lock.locked() for runner in self.jobs.values())):
                raise StorageError("JOB_BUSY", "仍有任务运行或编辑，不能释放写入所有权")
            self._owner.close()

    def shutdown(self, timeout: float = 10):
        """Keep ownership until all writers have actually stopped."""
        with self._threads_lock:
            for runner in self.jobs.values(): runner.cancel()
            threads = list(self.threads.values())
        deadline = time.monotonic() + timeout
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))
        self.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _restore_existing(self) -> None:
        for job_json in sorted(self.jobs_root.glob("*/job.json")):
            try:
                checked_job_dir(self.jobs_root, job_json.parent.name, job_json.parent)
                data = json.loads(job_json.read_text(encoding="utf-8"))
                job_id = data.get("job_id", "")
                stored = data.get("options") or {}
                if stored.get("config_version") != 2 or "services" not in stored:
                    continue  # unsupported historical configs are never migrated
                options = JobOptions.model_validate(stored)
                if (job_json.parent / RECORD_MARKER).exists():
                    self._deleted.add(job_id)
                    self._deleted_results[job_id] = TaskRecycleStore._result("retained")
                    self._retained_sources.extend(p for p in (
                        local_path(data.get("url")), local_path(options.voice_ref_path), local_path(options.subtitle_input_path)
                    ) if p is not None)
                    continue  # tombstones never become active tasks on restart
                self._deleted.discard(job_id)
                self._deleted_results.pop(job_id, None)
                runner = JobRunner.from_existing(
                    job_json.parent,
                    backends=self.backend_factory(options),
                    jobs_root=self.jobs_root,
                    scheduler=self.scheduler,
                    history=self.history,
                )
                runner.add_listener(self._make_emit_bridge(runner.job_id))
                self.jobs[runner.job_id] = runner
            except Exception:  # noqa: BLE001 - 单个损坏任务不阻塞启动
                import logging

                logging.getLogger(__name__).warning(
                    "跳过无法恢复的任务目录：%s（配置或记录无效，未输出原始字段）", job_json.parent
                )

    # -- SSE 桥接：工作线程 emit → asyncio.Queue ----------------------
    def _enqueue(self, q: asyncio.Queue, event: dict) -> None:
        """Event-loop only. Bounded latest-state stream; REST remains authoritative.

        Drop the oldest event rather than throwing QueueFull from an unrelated
        loop callback. Terminal events are always admitted as newest events.
        Log consumers must use /logs when they need the persisted tail.
        """
        if q.full():
            try:
                q.get_nowait()
                self.dropped_events += 1
            except asyncio.QueueEmpty:
                pass
        q.put_nowait(event)

    def _post_event(self, q: asyncio.Queue, event: dict) -> None:
        loop = self.loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._enqueue, q, event)
            except RuntimeError:
                pass  # loop closed concurrently during shutdown

    def _make_emit_bridge(self, job_id: str):
        def bridge(event: dict) -> None:
            queues = list(self.subscribers.get(job_id, []))
            if not queues or self.loop is None:
                return
            for q in queues:
                self._post_event(q, event)

        return bridge

    def subscribe(self, job_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self.subscribers.setdefault(job_id, []).append(q)
        return q

    def unsubscribe(self, job_id: str, q: asyncio.Queue) -> None:
        if job_id in self.subscribers and q in self.subscribers[job_id]:
            self.subscribers[job_id].remove(q)
            # 清理空 list 条目，避免 subscribers 随任务数无限增长
            if not self.subscribers[job_id]:
                del self.subscribers[job_id]

    # -- 引擎事件 SSE 桥接（契约 v2 §2）--------------------------------
    def engine_broadcast(self, event: dict) -> None:
        """EngineUpdater 监听器：工作线程 emit → 各 asyncio.Queue。"""
        if not self.engine_subscribers or self.loop is None:
            return
        for q in list(self.engine_subscribers):
            self._post_event(q, event)

    def engine_subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self.engine_subscribers.append(q)
        return q

    def engine_unsubscribe(self, q: asyncio.Queue) -> None:
        if q in self.engine_subscribers:
            self.engine_subscribers.remove(q)

    def snapshot_events(self, job_id: str) -> list[dict]:
        """订阅时的状态快照（SSE 回放）：

        - 终态（done/failed/canceled）：补发一条 job 事件，订阅端随即结束流；
        - 运行中/排队：补发各阶段当前 status（跳过 pending 降低噪声）。
        """
        runner = self.get(job_id)
        status = runner.status
        if status.state in IDLE_STATES:
            outputs = None
            if status.state == "done":
                from yt2zh.stages import mux

                outputs = mux.outputs_from_artifact(Path(status.job_dir)).model_dump()
            return [{"type": "job", "state": status.state, "outputs": outputs,
                     **({"review_checkpoint_kind": status.review_checkpoint_kind}
                        if status.review_checkpoint_kind else {}),
                     **({"source_review_checkpoint": status.source_review_checkpoint.model_dump()}
                        if status.source_review_checkpoint else {}),
                     **({"review_checkpoint": status.review_checkpoint.model_dump()}
                        if status.review_checkpoint else {})}]
        events = [
            {"type": "stage", "stage": stage, "status": status.stages[stage],
             **({"source_preview": status.source_preview.model_dump(exclude_none=True)}
                if stage == "download" and status.stages[stage] == "done" and status.source_preview else {})}
            for stage in STAGE_ORDER
            if status.stages.get(stage) not in (None, "pending")
        ]
        if progress := runner.latest_progress_event():
            events.append(progress)
        if inference := runner.latest_progress_event(inference=True):
            events.append(inference)
        if status.runtime_wait is not None:
            queue_event = {
                "type": "queue",
                "status": "waiting",
                "resource": status.runtime_wait.resource,
                "reason": status.runtime_wait.reason,
                "position": status.runtime_wait.position,
            }
            if status.runtime_wait.required_memory_gb is not None:
                queue_event["required_memory_gb"] = status.runtime_wait.required_memory_gb
            if status.runtime_wait.available_memory_gb is not None:
                queue_event["available_memory_gb"] = status.runtime_wait.available_memory_gb
            if status.runtime_wait.models:
                queue_event["models"] = status.runtime_wait.models
            events.append(queue_event)
        return events

    # -- 任务生命周期 --------------------------------------------------
    @staticmethod
    def _configure_subtitle_input(source: str, options: JobOptions) -> None:
        primary = local_path(source)
        if options.subtitle_input_path:
            attachment = local_path(options.subtitle_input_path)
            if attachment is None or attachment.suffix.lower() != ".srt":
                raise StageError("SUBTITLE_INPUT_INVALID", "请选择本地 .srt 字幕文件")
            options.subtitle_input_path = str(attachment.expanduser().absolute())
        if primary is None or primary.suffix.lower() != ".srt":
            return
        source = str(primary.expanduser().absolute())
        if options.burn_subtitles or options.embed_subtitles:
            raise StageError("SUBTITLE_VIDEO_REQUIRED", "请先选择视频，再导入对应 SRT")
        if options.subtitle_input_path and options.subtitle_input_path != source:
            raise StageError("SUBTITLE_INPUT_INVALID", "仅字幕任务请直接选择一份 SRT")
        options.output = "srt"
        options.subtitle_input_path = source

    def prepare(self, source: str, options: JobOptions, is_canceled=None) -> JobOptions:
        """The same validation and local-media preparation for CLI and HTTP."""
        self._owner.assert_current()
        self._configure_subtitle_input(source, options)
        if options.subtitle_input_path:
            subtitle = media_inspection.inspect_local_media(options.subtitle_input_path, "srt", self.jobs_root, is_canceled)
            if subtitle["source_kind"] != "subtitle":
                raise StageError("SUBTITLE_INPUT_INVALID", "请选择 .srt 字幕")
            if options.output == "srt":
                media_inspection.require_disk_space(subtitle)
            elif options.forced_alignment == "source_and_dubbed":
                options.forced_alignment = "dubbed"
        freeze_service_endpoints(options)
        if issue := option_issue(options): raise StageError(issue[0], issue[1])
        readiness = preflight(options)
        if not readiness["ok"]: raise StageError("RUNTIME_PREFLIGHT_FAILED", readiness["message"])
        budget = self.scheduler.assess_memory(readiness["estimated_peak_gb"])
        if not budget["possible"]: raise StageError("RUNTIME_MEMORY_BUDGET_EXCEEDED", "当前本地服务预计内存超过运行预算")
        if not source.startswith(("http://", "https://")) and not (options.output == "srt" and options.subtitle_input_path):
            media = media_inspection.inspect_local_media(source, options.output, self.jobs_root, is_canceled)
            media_inspection.require_disk_space(media)
            if (options.burn_subtitles or options.embed_subtitles) and not media["has_video"]:
                raise StageError("SUBTITLE_VIDEO_REQUIRED", "请选择带画面的视频，以添加软字幕或烧录字幕")
            options.output = media["effective_output"]
        return options

    async def prepare_async(self, source, options, is_disconnected):
        canceled = threading.Event()
        finished = threading.Event()
        async def watch():
            while not finished.is_set():
                if await is_disconnected(): canceled.set(); return
                if finished.is_set(): return
                await asyncio.sleep(0.05)
        watcher = asyncio.create_task(watch())
        try:
            return await asyncio.to_thread(self.prepare, source, options, canceled.is_set)
        finally:
            finished.set()
            watcher.cancel()
            try: await watcher
            except asyncio.CancelledError: pass

    def create(self, url: str, options: JobOptions) -> JobRunner:
        if options.voice_ref_processing is not None:
            raise review.ReviewError("REFERENCE_PROCESSING_INVALID", "请先创建任务，再对照试听并显式保存参考处理", 422)
        self._owner.assert_current()
        self._configure_subtitle_input(url, options)
        freeze_service_endpoints(options)
        with self._threads_lock:
            # Source registration and worker/maintenance publication share this
            # lock. A new reference must not appear after deletion checks while
            # the owning task can still replace that media.
            for value in (url, options.voice_ref_path, options.subtitle_input_path):
                path = local_path(value)
                if path is not None:
                    if path.resolve() in self._export_destinations.values():
                        raise StorageError("JOB_BUSY", "输入文件正在被导出替换，请稍后导入")
                    for busy_id, busy in self.jobs.items():
                        thread = self.threads.get(busy_id)
                        mutating = (busy_id in self._maintenance or (thread and thread.is_alive())
                                    or busy._lock.locked() or busy.status.state == "running")
                        if mutating and path.resolve().is_relative_to(busy.job_dir.resolve()):
                            raise StorageError("JOB_BUSY", "输入文件正在进行存储维护或重生成，请稍后导入")
            backends = self.backend_factory(options)
            runner = JobRunner(
                url, options, backends, self.jobs_root, scheduler=self.scheduler, history=self.history
            )
            runner.add_listener(self._make_emit_bridge(runner.job_id))
            self.jobs[runner.job_id] = runner
            return runner

    @contextmanager
    def operation(self, job_id: str, *, require_terminal: bool = True, allow_missing=False):
        """Reserve a task for bounded maintenance/edit IO without blocking the loop.

        Worker start, editor save, cleanup and read leases share this gate.
        The runner lock also rejects a directly executing run() in tests/CLI.
        """
        with self._threads_lock:
            if allow_missing:
                self._owner.assert_current()
                runner = self.jobs.get(job_id)
                if runner is None: raise KeyError(job_id)
                self._owner.job_location(job_id, runner.job_dir, allow_missing=True)
            else:
                runner = self.get(job_id)
            thread = self.threads.get(job_id)
            if (job_id in self._maintenance or self._read_leases.get(job_id)
                    or (thread and thread.is_alive()) or runner.status.state == "running"
                    or (require_terminal and runner.status.state not in IDLE_STATES)
                    or not runner._lock.acquire(blocking=False)):
                raise StorageError("JOB_BUSY", "任务正在运行、编辑、导出或进行存储操作，请稍后重试")
            self._maintenance.add(job_id)
        try:
            yield runner
        finally:
            with self._threads_lock:
                self._maintenance.discard(job_id)
                runner._lock.release()

    def _storage(self, runner):
        with self._threads_lock:
            if self._recycle_protection_error:
                raise StorageError("STORAGE_RECOVERY_UNAVAILABLE", "任务回收记录无法验证，暂不能确认输入保护范围")
            protected = list(self._retained_sources)
            protected.extend(self._pending_references.values())
            for item in self.jobs.values():
                protected.extend(p for p in (local_path(item.status.url),
                                            local_path(item.options.voice_ref_path),
                                            local_path(item.options.subtitle_input_path)) if p is not None)
        return StorageService(self.jobs_root, runner, protected)

    def get_review(self, job_id: str) -> dict:
        record = self.repository.read(job_id)
        return review.get_review(self.jobs_root / job_id, record["state"])

    def suggest_duration(self, job_id: str, base_revision: str, segment_ids: list[int]) -> dict:
        from yt2zh.duration_review import suggest
        with self.operation(job_id) as runner:
            if runner.status.state == "canceled":
                # This explicit operation starts a new cancelable request on an idle task.
                runner._cancel.clear()
            return suggest(runner, base_revision, segment_ids)

    def get_source_review(self, job_id: str) -> dict:
        from yt2zh.source_review import get_source_review
        record=self.repository.read(job_id)
        return get_source_review(self.jobs_root/job_id,record['state'])

    def get_source_structure_preview(self, job_id: str, base_revision: str,
                                     base_translation_revision: str | None,
                                     base_max_segment_id: int, operations: list[dict]) -> dict:
        from yt2zh.source_structure import preview
        record = self.repository.read(job_id)
        return preview(self.jobs_root / job_id, base_revision, base_translation_revision,
                       base_max_segment_id, operations, record["state"])

    def save_source_structure(self, job_id: str, base_revision: str,
                              base_translation_revision: str | None,
                              base_max_segment_id: int, operations: list[dict]) -> dict:
        from yt2zh.source_structure import save
        with self.operation(job_id) as runner:
            checked_job_dir(self.jobs_root, runner.job_id, runner.job_dir)
            if not review.stage_current(runner.job_dir, "transcribe", runner.options):
                raise review.ReviewError("SOURCE_STRUCTURE_NOT_READY", "原始转写已失效；未自动重新识别或提交结构修改")
            result = save(runner.job_dir, base_revision, base_translation_revision,
                          base_max_segment_id, operations, runner.status.state)
            if (result["revision"] != base_revision and runner.status.state == "awaiting_review"
                    and runner.status.review_checkpoint_kind == "source"):
                from yt2zh.source_checkpoint import pending
                runner.status.source_review_checkpoint = pending(self.repository.source_review_checkpoint(job_id))
                runner._save()
            return result

    def save_source_review(self, job_id: str, base_revision: str,
                           base_translation_revision: str | None, edits: list[dict]) -> dict:
        from yt2zh.source_review import save_source_review
        with self.operation(job_id) as runner:
            checked_job_dir(self.jobs_root,runner.job_id,runner.job_dir)
            result = save_source_review(runner.job_dir,base_revision,base_translation_revision,edits,runner.status.state)
            if (result["revision"] != base_revision and runner.status.state == "awaiting_review"
                    and runner.status.review_checkpoint_kind == "source"):
                from yt2zh.source_checkpoint import pending
                runner.status.source_review_checkpoint = pending(self.repository.source_review_checkpoint(job_id))
                runner._save()
            return result

    def retranslate_source(self, job_id: str, base_revision: str,
                           base_translation_revision: str | None, *, synchronous: bool=False):
        from yt2zh.source_review import check_base, _preserve_outputs
        with self._threads_lock:
            with self.operation(job_id) as runner:
                check_base(runner.job_dir,base_revision,base_translation_revision)
                if not review.stage_current(runner.job_dir,'transcribe',runner.options):
                    raise review.ReviewError('SOURCE_ASR_STALE','原始转写已失效；未自动重新识别，请先检查源输入及转写配置')
                review.snapshot_previous(runner.job_dir)
                _preserve_outputs(runner.job_dir)
                check_base(runner.job_dir,base_revision,base_translation_revision)
            self._check_execution(runner,runner.status.url)
            if not synchronous:
                self.start(runner,runner.status.url,'translate')
                return runner.status
            self._maintenance.add(runner.job_id)
        try:
            return self._execute_sync(runner,runner.status.url,'translate')
        finally:
            with self._threads_lock:
                self._maintenance.discard(runner.job_id)

    def review_checkpoint(self, job_id: str) -> dict:
        return self.repository.review_checkpoint(job_id)

    def source_review_checkpoint(self, job_id: str) -> dict:
        return self.repository.source_review_checkpoint(job_id)

    def confirm_source_review_checkpoint(self, job_id: str, base_token: str,
                                         confirmed: bool, *, synchronous=False) -> dict:
        """Approve saved source/terms/config and reserve exactly one continuation."""
        from yt2zh.source_checkpoint import pending
        if confirmed is not True:
            raise review.ReviewError("SOURCE_CONFIRMATION_REQUIRED", "需要明确确认已保存原文与任务术语", 422)
        with self._threads_lock:
            repeated = self.repository.source_review_checkpoint(job_id)
            if repeated["approved"] and repeated["token"] == base_token:
                return repeated
            with self.operation(job_id) as runner:
                report = self.repository.source_review_checkpoint(job_id)
                if not report["available"] or report["token"] != base_token:
                    raise review.ReviewError("SOURCE_CHECKPOINT_CONFLICT", "原文、任务术语或翻译配置已变化，请重新载入确认")
                if not report["can_continue"]:
                    raise review.ReviewError("SOURCE_CHECKPOINT_UNAVAILABLE", "任务当前不在翻译前原文确认检查点")
                runner.status.source_review_checkpoint = pending(report, approved=True)
                runner._save()
            try:
                if synchronous:
                    self._check_execution(runner, runner.status.url)
                    self._maintenance.add(job_id)
                else:
                    self.start(runner, runner.status.url)
            except BaseException:
                if not self.is_active(job_id) and runner.status.state == "awaiting_review":
                    runner.status.source_review_checkpoint.approved = False
                    runner._save()
                raise
        if synchronous:
            try:
                self._execute_sync(runner, runner.status.url)
            finally:
                with self._threads_lock:
                    self._maintenance.discard(job_id)
                    if runner.status.state == "awaiting_review" and runner.status.review_checkpoint_kind == "source":
                        runner.status.source_review_checkpoint.approved = False
                        runner._save()
        return self.repository.source_review_checkpoint(job_id)

    def confirm_review_checkpoint(self, job_id: str, base_revision: str,
                                  confirmed: bool, *, synchronous: bool = False) -> dict:
        """Persist one revision-bound approval, then explicitly continue once.

        Repeating a POST after a lost response only returns current status. It
        never starts a second worker or reauthorizes uncertain requests.
        """
        if confirmed is not True:
            raise review.ReviewError("REVIEW_CONFIRMATION_REQUIRED", "需要明确确认当前已保存译文", 422)
        with self._threads_lock:
            repeated = self.repository.review_checkpoint(job_id)
            if repeated["approved"] and repeated["revision"] == base_revision:
                return repeated  # a worker may now be running; no new POST work
            with self.operation(job_id) as runner:
                checkpoint = self.repository.review_checkpoint(job_id)
                if (not checkpoint["available"] or checkpoint["revision"] != base_revision):
                    raise review.ReviewError("REVIEW_CONFLICT", "译文或生成配置已改变，请重新载入后确认")
                if not checkpoint["can_continue"]:
                    raise review.ReviewError("REVIEW_CHECKPOINT_UNAVAILABLE", "任务当前不在配音前校对检查点")
                runner.status.review_checkpoint = PreDubbingReviewCheckpoint(
                    revision=base_revision, revision_number=checkpoint["revision_number"], approved=True)
                runner._save()
            # Reserve an asynchronous worker before another playback/edit can
            # enter between the durable approval and the execution gate. This
            # lock does not cover network/media work performed by that worker.
            if not synchronous:
                try:
                    self.start(runner, runner.status.url)
                except BaseException:
                    if not self.is_active(job_id) and runner.status.state == "awaiting_review":
                        runner.status.review_checkpoint.approved = False
                        runner._save()
                    raise
        if synchronous:
            try:
                self.run_sync(runner, runner.status.url)
            except BaseException:
                with self._threads_lock:
                    if not self.is_active(job_id) and runner.status.state == "awaiting_review":
                        runner.status.review_checkpoint.approved = False
                        runner._save()
                raise
        return self.repository.review_checkpoint(job_id)

    def cancel(self, job_id: str):
        with self._threads_lock:
            runner = self.get(job_id)
            if runner.status.state == "awaiting_review":
                if (job_id in self._maintenance or self.is_active(job_id)
                        or not runner._lock.acquire(blocking=False)):
                    raise StorageError("JOB_BUSY", "任务正在修改，请稍后取消")
                try:
                    runner.cancel()
                    runner.status.state = "canceled"
                    runner.status.current_stage = runner.status.runtime_wait = None
                    if runner.status.review_checkpoint is not None:
                        runner.status.review_checkpoint.approved = False
                    if runner.status.source_review_checkpoint is not None:
                        runner.status.source_review_checkpoint.approved = False
                    runner.status.review_checkpoint_kind = None
                    runner._save()
                finally:
                    runner._lock.release()
                runner.emit({"type": "job", "state": "canceled", "outputs": None,
                             "source_review_checkpoint": (runner.status.source_review_checkpoint.model_dump()
                                                          if runner.status.source_review_checkpoint else None),
                             "review_checkpoint_kind": None,
                             "review_checkpoint": (runner.status.review_checkpoint.model_dump()
                                                   if runner.status.review_checkpoint else None)})
            else:
                runner.cancel()
            return runner.status

    def transcription_diagnostic(self, job_id: str) -> dict:
        return self.repository.transcription_diagnostic(job_id)

    def confirm_source_audio_tail(self, job_id: str, diagnostic_token: str,
                                  confirm_non_speech: bool):
        from yt2zh.transcription_recovery import inspect
        from yt2zh.schemas import SourceAudioTail
        import tempfile
        if confirm_non_speech is not True:
            raise review.ReviewError('TRANSCRIPTION_RECOVERY_UNAVAILABLE', '需要明确确认尾段没有需要翻译的对白')
        # Keep commit + normal-resume reservation atomic with respect to play,
        # edit, cleanup and other starts. No supplied defaults replace options.
        with self._threads_lock:
            runner = self.get(job_id)
            self._check_execution(runner, runner.status.url)
            with self.operation(job_id):
                diagnostic, receipt = inspect(runner.job_dir, self.repository.read(job_id))
                if (receipt is None or not isinstance(diagnostic_token, str)
                        or not secrets.compare_digest(diagnostic_token, diagnostic['diagnostic_token'])):
                    raise review.ReviewError('TRANSCRIPTION_DIAGNOSTIC_STALE', '诊断已变化或不再适用，请刷新后重新试听确认')
                old_options = runner.options
                # A stale in-memory configuration must not overwrite a newer
                # on-disk edit, even if the diagnostic itself was refreshed.
                persisted_options = self.repository.read(job_id)['options']
                if (review.digest(persisted_options) != receipt['diagnostic_binding']['options_sha256']
                        or JobOptions.model_validate(persisted_options).model_dump() != old_options.model_dump()):
                    raise review.ReviewError('TRANSCRIPTION_DIAGNOSTIC_STALE', '任务配置已改变，请重新载入任务')
                options = old_options.model_copy(deep=True)
                options.source_audio_tail = SourceAudioTail(
                    source_sha256=diagnostic['source_sha256'], start=diagnostic['failure']['start'],
                    prefix_cache_token=diagnostic_token)
                folder = review._safe_relative(runner.job_dir, '03_asr_recoveries')
                folder.mkdir(mode=0o700, exist_ok=True)
                target = review._safe_relative(runner.job_dir, f'03_asr_recoveries/{diagnostic_token}.json')
                if target.exists():
                    if review.read_json(target) != receipt:
                        raise review.ReviewError('TRANSCRIPTION_DIAGNOSTIC_STALE', '已有恢复凭据不匹配，原文件保留')
                else:
                    descriptor, name = tempfile.mkstemp(prefix='.recovery-', dir=folder)
                    try:
                        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                            json.dump(receipt, stream, ensure_ascii=False, sort_keys=True, allow_nan=False)
                            stream.flush(); os.fsync(stream.fileno())
                        os.link(name, target)  # immutable publication, never replace an old receipt
                    finally:
                        os.unlink(name)
                # The options commit must never reference a receipt whose
                # directory entry is only in memory after the atomic link.
                for durable_directory in (folder, runner.job_dir):
                    folder_fd = os.open(durable_directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                    try:
                        os.fsync(folder_fd)
                    finally:
                        os.close(folder_fd)
                runner.options = options
                try:
                    runner._save()
                except BaseException:
                    runner.options = old_options
                    raise
            try:
                self.start(runner, runner.status.url, from_stage=None, retry_unknown_requests=False)
            except BaseException:
                runner.options = old_options
                runner._save()
                raise
            return runner.status

    def save_review(self, job_id: str, base: str, edits: list[dict]) -> dict:
        with self.operation(job_id) as runner:
            checked_job_dir(self.jobs_root, runner.job_id, runner.job_dir)
            result = review.save_review(runner.job_dir, base, edits, runner.status.state)
            if (runner.options.review_before_tts and runner.status.state == "awaiting_review"
                    and runner.status.review_checkpoint_kind != "source"):
                previous = runner.status.review_checkpoint
                if previous is None or previous.revision != result["revision"]:
                    runner.status.review_checkpoint = PreDubbingReviewCheckpoint(
                        revision=result["revision"], revision_number=result["revision_number"])
                    runner._save()
            # REST is authoritative; terminal SSE streams may already have closed.
            return result

    def update_options(self, job_id: str, options: JobOptions):
        with self.operation(job_id) as runner:
            previous = runner.options
            if (options.voice_ref_processing != previous.voice_ref_processing
                    or (previous.voice_ref_processing is not None and any(
                        getattr(options, field) != getattr(previous, field) for field in (
                            "voice_ref_path", "voice_ref_text", "voice_ref_start_frame", "voice_ref_end_frame",
                            "voice_ref_token", "clone_voice")))):
                raise review.ReviewError("REFERENCE_PROCESSING_INVALID", "请通过参考处理的显式保存、撤销或更换参考修改处理配置", 422)
            self._configure_subtitle_input(runner.status.url, options)
            if options.subtitle_input_path != runner.options.subtitle_input_path:
                raise StageError("SUBTITLE_INPUT_LOCKED", "已有任务的原字幕不可更换，请用新字幕创建任务")
            with self._threads_lock:
                if (reference := local_path(options.voice_ref_path)) is not None:
                    if reference.resolve() in self._export_destinations.values():
                        raise StorageError("JOB_BUSY", "参考文件正在被导出替换，请稍后配置")
                    for busy_id, busy in self.jobs.items():
                        if busy_id != job_id and busy_id in self._maintenance and reference.resolve().is_relative_to(busy.job_dir.resolve()):
                            raise StorageError("JOB_BUSY", "参考文件所在任务正在进行存储维护，请稍后配置")
                    self._pending_references[job_id] = reference
            try:
                self.prepare(runner.status.url, options)
                backends = self.backend_factory(options)
                self._commit_options(runner, options, backends)
                return runner.status
            finally:
                with self._threads_lock:
                    self._pending_references.pop(job_id, None)

    def _commit_options(self, runner, options, backends):
        with self._threads_lock:
            old_options, old_backends = runner.options, runner.backends
            old_checkpoint = runner.status.source_review_checkpoint
            runner.options, runner.backends = options, backends
            try:
                if runner.status.state == "awaiting_review" and runner.status.review_checkpoint_kind == "source":
                    from yt2zh.source_checkpoint import checkpoint, pending
                    report = checkpoint(runner.job_dir, {**runner.status.model_dump(), "options": options.model_dump()})
                    if report["available"] and (old_checkpoint is None or old_checkpoint.token != report["token"]):
                        runner.status.source_review_checkpoint = pending(report)
                runner._bind_backend_cancellation()
                runner._save()
            except BaseException:
                runner.options, runner.backends = old_options, old_backends
                runner.status.source_review_checkpoint = old_checkpoint
                runner._bind_backend_cancellation()
                raise

    async def fill_source_preview(self, job_id, is_disconnected):
        """Reserve one idle job; the registry lock is released during remote IO."""
        from yt2zh import source_presentation as display
        from yt2zh.schemas import SourcePreview
        from yt2zh.storage import _write_json_at
        with self.operation(job_id) as runner:
            identity = self._owner.job_location(job_id, runner.job_dir)
            fd = os.open(runner.job_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                opened = os.fstat(fd)
                if (opened.st_dev, opened.st_ino) != identity:
                    raise StorageError("STORAGE_UNSAFE_PATH", "任务目录发生变化")
                stamp = display.record_stamp(fd)
                record = display.read_record(runner.job_dir, runner.status.url)
                enriched = await asyncio.to_thread(display.fetch_missing, runner.status.url, record)
                if await is_disconnected():
                    raise review.ReviewError("SOURCE_PREVIEW_CANCELED", "请求已取消")
                if self._owner.job_location(job_id, runner.job_dir) != identity or display.record_stamp(fd) != stamp:
                    raise StorageError("STORAGE_PLAN_CHANGED", "任务展示信息已经变化，请重新打开任务")
                if enriched != record:
                    _write_json_at(fd, display.RECORD, enriched)
                runner.status.source_preview = SourcePreview.model_validate(display.summary(enriched))
                return {"job_id": job_id, "source_preview": runner.status.source_preview}
            finally:
                os.close(fd)

    def get_reference_settings(self, job_id: str) -> dict:
        from yt2zh.reference_settings import get_settings
        record = self.repository.read(job_id)
        return get_settings(self.jobs_root / job_id, record)

    def preview_reference_processing(self, job_id: str, **arguments) -> dict:
        return preview_reference_processing(self.repository, job_id, **arguments)

    def _reference_mutation_record(self, runner, expected_token):
        from yt2zh import reference_settings
        record = self.repository.read(runner.job_id)
        reference_settings.check_token(runner.job_dir, record, expected_token)
        if JobOptions.model_validate(record["options"]) != runner.options:
            raise review.ReviewError("REFERENCE_CONFLICT", "任务配置已变化，请重新载入参考设置")
        return record

    @staticmethod
    def _guard_reference_requests(job_dir):
        from yt2zh.request_state import RequestJournal, RequestReplayBlocked, is_known_speech_limit
        for row in RequestJournal(job_dir)._data["attempts"]:
            if (row["stage"] in {"synthesize", "align", "mux"}
                    and row["state"] in {"sent", "unknown", "received"}
                    and not row.get("retry_authorized", False) and not is_known_speech_limit(row)):
                raise RequestReplayBlocked(row["stage"])

    def save_reference_processing(self, job_id: str, **arguments) -> dict:
        from yt2zh import reference_processing, reference_settings
        expected_token = arguments["expected_token"]
        with self.operation(job_id) as runner:
            record = self._reference_mutation_record(runner, expected_token)
            self._guard_reference_requests(runner.job_dir)
            reference = media_inspection.resolve_source(arguments["source"])
            with self._threads_lock:
                if reference in self._export_destinations.values():
                    raise StorageError("JOB_BUSY", "参考文件正在被导出替换，请稍后配置")
                for busy_id, busy in self.jobs.items():
                    if busy_id != job_id and busy_id in self._maintenance and reference.is_relative_to(busy.job_dir.resolve()):
                        raise StorageError("JOB_BUSY", "参考所在任务正在维护，请稍后配置")
                self._pending_references[job_id] = reference
            try:
                options = reference_processing.prepare_save(runner.job_dir, record, **arguments)
                if options == runner.options:
                    return self.get_reference_settings(job_id)
                reference_settings.preserve_outputs(runner.job_dir)
                reference_processing.get_processing(runner.job_dir, options)
                checked = reference_audio.inspect_reference(str(reference), start_frame=arguments["start_frame"],
                                                            end_frame=arguments["end_frame"])
                if checked["selection"]["token"] != arguments["selection_token"]:
                    raise review.ReviewError("REFERENCE_SELECTION_CHANGED", "参考文件或选段已变化，请重新试听后确认")
                self._reference_mutation_record(runner, expected_token)
                self._commit_options(runner, options, runner.backends)
                return self.get_reference_settings(job_id)
            finally:
                with self._threads_lock:
                    self._pending_references.pop(job_id, None)

    def undo_reference_processing(self, job_id: str, *, expected_token: str) -> dict:
        from yt2zh import reference_processing, reference_settings
        with self.operation(job_id) as runner:
            record = self._reference_mutation_record(runner, expected_token)
            self._guard_reference_requests(runner.job_dir)
            options = reference_processing.prepare_undo(runner.job_dir, record, expected_token=expected_token)
            if options == runner.options:
                return self.get_reference_settings(job_id)
            reference_settings.preserve_outputs(runner.job_dir)
            self._reference_mutation_record(runner, expected_token)
            self._commit_options(runner, options, runner.backends)
            return self.get_reference_settings(job_id)

    def get_task_glossary(self, job_id: str) -> dict:
        from yt2zh.glossary_library import get_task_glossary

        return get_task_glossary(self.jobs_root / job_id, self.repository.read(job_id))

    def apply_task_glossary(self, job_id: str, *, expected_token: str,
                            library_revision: str, entries: list[dict]) -> dict:
        from yt2zh.glossary_library import GlossaryLibrary
        from yt2zh.request_state import RequestJournal, RequestReplayBlocked, is_known_speech_limit
        from yt2zh.source_review import _preserve_outputs

        def check_task_token():
            current = self.get_task_glossary(job_id)
            if not current["can_edit"] or current["token"] != expected_token:
                raise review.ReviewError("GLOSSARY_TASK_CONFLICT", "任务已变化，请重新查看术语并应用")
            return current

        with self.operation(job_id) as runner:
            current = check_task_token()
            selected = GlossaryLibrary(self.jobs_root).check_snapshot(library_revision, entries)
            if [term.model_dump() for term in selected] == current["entries"]:
                return current
            for row in RequestJournal(runner.job_dir)._data["attempts"]:
                if (row["stage"] in {"translate", "synthesize", "align", "mux"}
                        and row["state"] in {"sent", "unknown", "received"}
                        and not is_known_speech_limit(row)
                        and not row.get("retry_authorized", False)):
                    raise RequestReplayBlocked(row["stage"])

            saved = self.repository.read(job_id)["options"]
            if JobOptions.model_validate(saved) != runner.options:
                raise review.ReviewError("GLOSSARY_TASK_CONFLICT", "任务配置已变化，请重新载入任务")
            options = JobOptions.model_validate({**saved, "manual_glossary": selected or None})
            _preserve_outputs(runner.job_dir, history_name=".glossary-history")
            review.snapshot_previous(runner.job_dir)
            check_task_token()
            self._commit_options(runner, options, runner.backends)
            return self.get_task_glossary(job_id)

    def replace_reference(self, job_id: str, *, expected_token: str, source: str,
                          start_frame: int, end_frame: int, text: str | None,
                          selection_token: str) -> dict:
        from yt2zh import reference_settings as settings
        if type(start_frame) is not int or type(end_frame) is not int or not 0 <= start_frame < end_frame:
            raise review.ReviewError("REFERENCE_INVALID", "请选择完整有效的参考帧范围", 422)
        if (text is not None and (not isinstance(text, str) or len(text) > 4096 or "\0" in text)):
            raise review.ReviewError("REFERENCE_INVALID", "参考原文必须为不超过4096字的文本", 422)
        text = text.strip() or None if isinstance(text, str) else None
        with self.operation(job_id) as runner:
            record = self._reference_mutation_record(runner, expected_token)
            current = settings.get_settings(runner.job_dir, record)
            reference = media_inspection.resolve_source(source)
            with self._threads_lock:
                if reference in self._export_destinations.values():
                    raise StorageError("JOB_BUSY", "参考文件正在被导出替换，请稍后配置")
                for busy_id, busy in self.jobs.items():
                    if busy_id != job_id and busy_id in self._maintenance and reference.is_relative_to(busy.job_dir.resolve()):
                        raise StorageError("JOB_BUSY", "参考所在任务正在维护，请稍后配置")
                self._pending_references[job_id] = reference
            try:
                report = reference_audio.inspect_reference(str(reference), start_frame=start_frame, end_frame=end_frame)
                if report["selection"]["token"] != selection_token:
                    raise review.ReviewError("REFERENCE_SELECTION_CHANGED", "参考文件或选段已变化，请重新试听后确认")
                if not report["usable"]:
                    raise review.ReviewError("REFERENCE_INVALID", "选定片段声音太弱，未更换参考", 422)
                if (runner.options.voice_ref_processing is None and current["clone_voice"] and current["voice_ref_path"] == str(reference)
                        and current["voice_ref_start_frame"] == start_frame
                        and current["voice_ref_end_frame"] == end_frame
                        and current["voice_ref_text"] == text
                        and current["voice_ref_token"] == selection_token):
                    return current
                self._guard_reference_requests(runner.job_dir)
                snapshot, inspection = settings.snapshot_selection(runner.job_dir, str(reference),
                                                                    start_frame, end_frame, selection_token)
                updated = runner.options.model_dump()
                updated.update(clone_voice=True, voice_ref_path=str(snapshot), voice_ref_text=text,
                               voice_ref_start_frame=0, voice_ref_end_frame=end_frame-start_frame,
                               voice_ref_token=inspection["selection"]["token"], voice_ref_processing=None)
                options = JobOptions.model_validate(updated)
                if options == runner.options:
                    return self.get_reference_settings(job_id)
                settings.preserve_outputs(runner.job_dir)
                self._reference_mutation_record(runner, expected_token)
                # No invalidation deletes and no backend construction here.
                # The existing generation fingerprints make TTS and downstream
                # stale as soon as job.json commits; explicit regeneration uses
                # the existing backup/cache/invalidation pipeline.
                self._commit_options(runner, options, runner.backends)
                return self.get_reference_settings(job_id)
            finally:
                with self._threads_lock:
                    self._pending_references.pop(job_id, None)

    def get_quality(self, job_id: str) -> dict:
        with self._threads_lock:
            runner = self.get(job_id)
            return quality.get_quality(runner.job_dir, self.repository.read(job_id)["state"])

    def get_reference(self, job_id: str) -> dict:
        self.repository.read(job_id)
        return reference_audio.task_reference(self.jobs_root / job_id)

    def export_review(self, job_id: str, revision: str, result_token: str,
                      quality_token: str | None = None, acknowledge_warnings: bool = False,
                      destination: str | None = None) -> dict:
        with self._threads_lock:
            lease = self.acquire_read_lease(job_id)
            try:
                runner = self.get(job_id)
                checked_job_dir(self.jobs_root, runner.job_id, runner.job_dir)
                result = review.get_review(runner.job_dir, runner.status.state)
                if (not result["result"]["latest_exportable"]
                        or result["revision"] != revision or result["result"]["token"] != result_token):
                    raise review.ReviewError("REVIEW_RESULT_NOT_CURRENT", "结果不对应当前译文，或已被替换；请刷新并重新生成")
                quality.guard_export(runner.job_dir, runner.status.state, quality_token, acknowledge_warnings)
                if destination is not None:
                    self.guard_export_destination(destination)
                    self._export_destinations[(job_id, lease["lease_id"])] = Path(destination).expanduser().resolve()
                return lease
            except BaseException:
                self.release_read_lease(job_id, lease["lease_id"])
                raise

    def guard_export_destination(self, destination):
        from yt2zh.source_store import resolve_sources_root
        with self._threads_lock:
            self._owner.assert_current()
            target = Path(destination).expanduser().resolve()
            roots = [self.jobs_root.resolve(), resolve_sources_root().resolve()]
            inputs = list(self._retained_sources)
            inputs.extend(self._pending_references.values())
            for runner in self.jobs.values():
                inputs.extend(p for p in (local_path(runner.status.url), local_path(runner.options.voice_ref_path),
                                         local_path(runner.options.subtitle_input_path)) if p is not None)
                provenance = runner.job_dir / "01_source_store.json"
                if provenance.exists():
                    data = review.read_json(review._safe_relative(runner.job_dir, provenance.name))
                    if isinstance(data.get("source_store"), str): roots.append(Path(data["source_store"]).resolve())
            if (any(target.is_relative_to(root) for root in roots)
                    or any(target == path.resolve() for path in inputs)):
                raise StorageError("STORAGE_SOURCE_IN_USE", "导出目标不能覆盖受管素材、任务文件、原始输入或参考音频")

    def storage_plan(self, job_id: str) -> dict:
        with self.operation(job_id) as runner:
            return self._storage(runner).plan()

    def cleanup(self, job_id: str, plan_token: str) -> dict:
        with self.operation(job_id) as runner:
            return self._storage(runner).cleanup(plan_token)

    def delete_record(self, job_id: str, *, keep_files: bool = True) -> dict:
        if type(keep_files) is not bool:
            raise StorageError("STORAGE_INVALID_REQUEST", "删除方式必须显式使用布尔值")
        with self._threads_lock:
            self._owner.assert_current()
            if self._recycle_protection_error:
                raise StorageError("STORAGE_RECOVERY_UNAVAILABLE", "任务回收记录无法验证，暂不能安全移除任务")
            if job_id in self._deleted and job_id not in self.jobs:
                location = self._owner.job_location(job_id, self.jobs_root / job_id, allow_missing=True)
                result = self._deleted_results.get(job_id, TaskRecycleStore._result("retained"))
                if location is not None:
                    if result["disposition"] != "retained":
                        raise StorageError("STORAGE_PLAN_CHANGED", "已移除任务的位置出现新的目录，请刷新后检查")
                    path = checked_job_dir(self.jobs_root, job_id, self.jobs_root / job_id)
                    if not (path / RECORD_MARKER).is_file():
                        raise StorageError("STORAGE_PLAN_CHANGED", "任务移除标记已变化，请刷新后检查")
                return deepcopy(result)
        with self.operation(job_id, allow_missing=True) as runner:
            missing = self._owner.job_location(job_id, runner.job_dir, allow_missing=True) is None
            own_sources = [p for p in (local_path(runner.status.url), local_path(runner.options.voice_ref_path),
                                       local_path(runner.options.subtitle_input_path)) if p is not None]
            from yt2zh.reference_settings import owned_reference
            if not missing:
                own_sources = [p for p in own_sources if not owned_reference(runner.job_dir, str(p))]
            if missing:
                result = self._recycle.retire(runner, own_sources, missing=True)
            elif keep_files:
                self._storage(runner).delete_record()
                result = TaskRecycleStore._result("retained")
            else:
                with self._threads_lock:
                    references = list(self._retained_sources)
                    references.extend(self._pending_references.values())
                    for other in self.jobs.values():
                        if (original := local_path(other.status.url)) is not None:
                            references.append(original)
                        if (subtitle := local_path(other.options.subtitle_input_path)) is not None:
                            references.append(subtitle)
                        if (reference := local_path(other.options.voice_ref_path)) is not None:
                            if other is not runner or not owned_reference(runner.job_dir, str(reference)):
                                references.append(reference)
                    candidate = runner.job_dir.absolute()
                    for path in references:
                        try:
                            if path.absolute().is_relative_to(candidate) or path.resolve().is_relative_to(candidate):
                                raise StorageError("STORAGE_SOURCE_IN_USE", "任务目录内文件仍被用作输入或参考音频，请先调整引用再删除")
                        except (OSError, RuntimeError):
                            raise StorageError("STORAGE_PROTECTION_UNAVAILABLE", "无法确认输入或参考音频的保护范围") from None
                result = self._recycle.retire(runner, own_sources)
            # Recycled jobs remain recoverable. Shared sources and pins are
            # never purged or dereferenced by this record/directory operation.
            result["source_reference_retained"] = True
            with self._threads_lock:
                self._retained_sources.extend(own_sources)
                self._deleted.add(job_id)
                self._deleted_results[job_id] = deepcopy(result)
                self.jobs.pop(job_id, None)
                self.threads.pop(job_id, None)
                self.subscribers.pop(job_id, None)
            return result

    def restore_record(self, recovery_id: str, expected_token: str) -> dict:
        """Explicitly register a retired task; never start/resume inference."""
        if (not isinstance(expected_token, str) or len(expected_token) != 64
                or any(char not in "0123456789abcdef" for char in expected_token)):
            raise StorageError("STORAGE_RECOVERY_INVALID", "恢复token必须是SHA256", 422)
        recovery = TaskRecoveryStore(self._owner)
        record = recovery.detail(recovery_id)
        job_id = record["job_id"]
        if record["state"] == "restored":
            if record["token"] != expected_token:
                raise StorageError("STORAGE_PLAN_CHANGED", "恢复token已变化，请刷新")
            return deepcopy(record["restoration"])
        target = self.jobs_root / job_id
        with self._threads_lock:
            self._owner.assert_current()
            if self._recycle_protection_error:
                raise StorageError("STORAGE_RECOVERY_UNAVAILABLE", "回收保护范围无法验证，文件保留")
            existing = self.jobs.get(job_id)
            thread = self.threads.get(job_id)
            pending = record["reason"] == "RESTORE_REGISTRATION_PENDING"
            if (job_id in self._maintenance or self._read_leases.get(job_id)
                    or (thread is not None and thread.is_alive())
                    or (existing is not None and (not pending or existing._lock.locked()
                                                 or existing.status.state not in IDLE_STATES))):
                raise StorageError("JOB_BUSY", "该任务正在使用或ID已登记，不能恢复")
            protected = list(self._pending_references.values()) + list(self._export_destinations.values())
            for other in self.jobs.values():
                if other is existing: continue
                protected.extend(path for path in (local_path(other.status.url), local_path(other.options.voice_ref_path),
                                                   local_path(other.options.subtitle_input_path)) if path is not None)
            for path in protected:
                try:
                    if path.absolute().is_relative_to(target) or path.resolve().is_relative_to(target):
                        raise StorageError("STORAGE_SOURCE_IN_USE", "恢复位置正在被其他操作用作输入、参考或导出，文件保留")
                except (OSError, RuntimeError):
                    raise StorageError("STORAGE_PROTECTION_UNAVAILABLE", "无法确认恢复位置的引用保护") from None
            self._maintenance.add(job_id)
        try:
            prepared = recovery.prepare_restore(recovery_id, expected_token)
            if prepared["state"] == "restored": return deepcopy(prepared["restoration"])
            if not prepared["can_restore"]:
                raise StorageError("STORAGE_PLAN_CHANGED", "恢复内容已变化，文件保留")
            from yt2zh.storage import _recovery_directory, _recovery_metadata_at
            directory = _recovery_directory(target)
            runner = existing
            try:
                inputs = recovery.registration_inputs(recovery_id, expected_token, directory)
                if existing is None:
                    try:
                        # The standard restore constructor may normalize job/metrics.
                        # It only sees our three private copies, never a mutable public path.
                        with tempfile.TemporaryDirectory(prefix="yt2zh-restore-registration-") as temporary:
                            stage = Path(temporary).resolve(strict=True)
                            for name, item in inputs["files"].items():
                                if item["bytes"] is None: continue
                                fd = os.open(stage / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                                with os.fdopen(fd, "wb") as stream: stream.write(item["bytes"])
                            data = json.loads(inputs["files"]["job.json"]["bytes"])
                            options = JobOptions.model_validate(data["options"])
                            runner = JobRunner.from_existing(stage, backends=self.backend_factory(options),
                                jobs_root=self.jobs_root, scheduler=self.scheduler, history=self.history)
                            stage_fd = _recovery_directory(stage)
                            try:
                                updates = {name: _recovery_metadata_at(stage_fd, name, optional=name == "metrics.json")["bytes"]
                                           for name in ("job.json", "metrics.json")}
                            finally: os.close(stage_fd)
                            updates = {name: raw for name, raw in updates.items() if raw is not None}
                            recovery.publish_registration_metadata(recovery_id, expected_token, directory,
                                                                  inputs["files"], updates)
                            runner.job_dir = target
                            runner.status.job_dir = str(target)
                            runner.telemetry.job_dir = target
                            runner.telemetry.path = target / "metrics.json"
                            runner.requests.path = target / "request_attempts.json"
                    except Exception as error:
                        raise StorageError("STORAGE_RECOVERY_UNAVAILABLE",
                            "任务文件已回到原位置，登记尚未完成；请重新检查后显式完成登记。") from error
                    runner.add_listener(self._make_emit_bridge(job_id))
                    with self._threads_lock:
                        recovery.validate_registration(recovery_id, expected_token, directory)
                        if job_id in self.jobs:
                            raise StorageError("STORAGE_RESTORE_CONFLICT", "任务ID在登记期间被占用，恢复现场保留")
                        self.jobs[job_id] = runner
                recovery.validate_registration(recovery_id, expected_token, directory)
                receipt = recovery.finish_restore(recovery_id, expected_token)
                recovery.validate_registration(recovery_id, expected_token, directory, allow_restored=True)
                with self._threads_lock:
                    self._deleted.discard(job_id)
                    self._deleted_results.pop(job_id, None)
                return receipt
            except Exception:
                if runner is not None:
                    try:
                        recovery.validate_registration(recovery_id, expected_token, directory, allow_restored=True)
                    except Exception:
                        with self._threads_lock:
                            if self.jobs.get(job_id) is runner:
                                self.jobs.pop(job_id, None)
                raise
            finally:
                os.close(directory)
        finally:
            with self._threads_lock:
                self._maintenance.discard(job_id)

    def _read_lease_snapshot(self, job_id: str) -> tuple[Path, str]:
        """Read under the mutation gate without restoring a runner or backends.

        The root owner prevents another process from mutating these files. The
        in-process gate also checks a loaded runner, whose state may already be
        ahead of its durable checkpoint (or whose direct run holds its lock).
        Callers must retain ``_threads_lock`` until the lease is published.
        """
        self._owner.assert_current()
        record = self.repository.read(job_id)
        job_dir = self.jobs_root / job_id
        self._owner.job_location(job_id, job_dir)
        runner = self.jobs.get(job_id)
        if runner is not None:
            checked_job_dir(self.jobs_root, job_id, runner.job_dir)
        if (job_id in self._maintenance or self.is_active(job_id)
                or record.get("state") not in IDLE_STATES
                or (runner is not None and (runner._lock.locked()
                                            or runner.status.state not in IDLE_STATES))):
            raise StorageError("JOB_BUSY", "任务正在运行或修改，暂时无法读取媒体或导出")
        return job_dir, record["state"]

    def acquire_read_lease(self, job_id: str) -> dict:
        with self._threads_lock:
            self._read_lease_snapshot(job_id)
            token = secrets.token_hex(16)
            self._read_leases.setdefault(job_id, set()).add(token)
            return {"lease_id": token}

    def release_read_lease(self, job_id: str, lease_id: str) -> dict:
        with self._threads_lock:
            self._export_destinations.pop((job_id, lease_id), None)
            leases = self._read_leases.get(job_id)
            if leases:
                leases.discard(lease_id)
                if not leases:
                    self._read_leases.pop(job_id, None)
            for key, session in self._media_sessions.items():
                if key[0] == job_id and session.get("lease_id") == lease_id:
                    self._media_sessions[key] = {"closed": True}
            return {"ok": True}

    @staticmethod
    def _media_request_id(request_id):
        try:
            return str(uuid.UUID(request_id))
        except (ValueError, TypeError, AttributeError):
            raise review.ReviewError("MEDIA_REQUEST_INVALID", "播放会话需要有效的request_id", 422) from None

    def open_media(self, job_id: str, request_id: str) -> dict:
        """Atomically snapshot media and protect it from CAS/regeneration.

        Retrying the same request after a lost HTTP response returns its lease.
        Closing a request before a delayed open reaches us prevents that open.
        """
        from yt2zh.media_manifest import build_media_manifest
        key = (job_id, self._media_request_id(request_id))
        with self._threads_lock:
            self._owner.assert_current()
            existing = self._media_sessions.get(key)
            if existing is not None:
                if existing.get("closed"):
                    raise review.ReviewError("MEDIA_SESSION_CLOSED", "播放会话已关闭")
                return deepcopy(existing)
            job_dir, state = self._read_lease_snapshot(job_id)
            if len([k for k, v in self._media_sessions.items() if k[0] == job_id and not v.get("closed")]) >= 8:
                raise StorageError("JOB_BUSY", "该任务仍有播放会话，请先关闭")
            manifest = build_media_manifest(job_dir, state)
            lease = self.acquire_read_lease(job_id)
            response = {**manifest, **lease, "request_id": key[1]}
            self._media_sessions[key] = deepcopy(response)
            return response

    def close_media_session(self, job_id: str, request_id: str) -> dict:
        key = (job_id, self._media_request_id(request_id))
        with self._threads_lock:
            session = self._media_sessions.get(key)
            if session and session.get("lease_id"):
                self.release_read_lease(job_id, session["lease_id"])
            self._media_sessions[key] = {"closed": True}
            return {"ok": True}

    def is_active(self, job_id: str) -> bool:
        with self._threads_lock:
            thread = self.threads.get(job_id)
            return bool(thread and thread.is_alive())

    def start(self, runner: JobRunner, source: str, from_stage: Optional[str] = None,
              *, retry_unknown_requests: bool = False):
        if type(retry_unknown_requests) is not bool:
            raise ValueError("重新执行未知请求必须由明确布尔值授权")
        def target() -> None:
            if from_stage or retry_unknown_requests:
                runner.rerun(source, from_stage or "transcribe", reset_cancel=False,
                             retry_unknown_requests=retry_unknown_requests)
            else:
                runner.run(source)

        with self._threads_lock:
            self._check_execution(runner, source)
            t = threading.Thread(target=target, daemon=True, name=f"job-{runner.job_id}")
            previous_state = runner.status.state
            if from_stage or retry_unknown_requests: runner._cancel.clear()
            runner.status.state = "queued"
            runner._save()
            self.threads[runner.job_id] = t
            try: t.start()
            except BaseException:
                self.threads.pop(runner.job_id, None)
                runner.status.state = previous_state
                runner._save()
                raise

    def _check_execution(self, runner, source):
            self._owner.assert_current()
            checked_job_dir(self.jobs_root, runner.job_id, runner.job_dir)
            # Both explicit rerun and implicit resume can replace downstream
            # artifacts. Protect every registered/retained source before either
            # worker starts, including the source argument used by this call.
            references = list(self._retained_sources)
            if (input_path := local_path(source)) is not None:
                references.append(input_path)
            for item in self.jobs.values():
                if (input_path := local_path(item.status.url)) is not None:
                    references.append(input_path)
                if (subtitle := local_path(item.options.subtitle_input_path)) is not None:
                    references.append(subtitle)
                if (reference := local_path(item.options.voice_ref_path)) is not None:
                    from yt2zh.reference_settings import owned_reference
                    if item is not runner or not owned_reference(runner.job_dir, str(reference)):
                        references.append(reference)
            if any(path.resolve() in self._export_destinations.values() for path in references):
                raise StorageError("JOB_BUSY", "输入或参考文件正在被导出替换，请稍后开始")
            if any(path.resolve().is_relative_to(runner.job_dir.resolve()) for path in references):
                raise StorageError("STORAGE_SOURCE_IN_USE", "本任务文件正被用作输入或参考音频；请先复制为独立文件并调整引用，再重跑")
            if (self.jobs.get(runner.job_id) is not runner or runner.job_id in self._maintenance
                    or self._read_leases.get(runner.job_id) or runner._lock.locked()):
                raise StorageError("JOB_BUSY", "任务正被播放、编辑或运行，无法开始")
            existing = self.threads.get(runner.job_id)
            if existing is not None and existing.is_alive():
                raise StorageError("JOB_BUSY", "任务正在运行")

    def run_sync(self, runner, source, from_stage=None, *, retry_unknown_requests=False):
        with self._threads_lock:
            self._check_execution(runner, source)
            self._maintenance.add(runner.job_id)
        try:
            return self._execute_sync(runner, source, from_stage, retry_unknown_requests=retry_unknown_requests)
        finally:
            with self._threads_lock: self._maintenance.discard(runner.job_id)

    def _execute_sync(self, runner, source, from_stage=None, *, retry_unknown_requests=False):
        """Execute after the caller reserves maintenance, including CLI cancellation."""
        try:
            if from_stage or retry_unknown_requests:
                return runner.rerun(source, from_stage or "transcribe", retry_unknown_requests=retry_unknown_requests)
            return runner.run(source)
        except KeyboardInterrupt:
            runner.cancel()
            cur = runner.status.current_stage
            if cur and runner.status.stages.get(cur) == "running": runner.status.stages[cur] = "pending"
            runner.status.state = "canceled"
            runner.status.current_stage = runner.status.runtime_wait = None
            runner.status.error = None
            runner.telemetry.finish_current("canceled")
            runner._save()
            raise

    def get(self, job_id: str) -> JobRunner:
        self._owner.assert_current()
        runner = self.jobs.get(job_id)
        if runner is None:
            raise KeyError(job_id)
        checked_job_dir(self.jobs_root, job_id, runner.job_dir)
        return runner
