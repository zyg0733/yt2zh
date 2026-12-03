"""Read-only task queries and process-wide task-root write ownership."""
from __future__ import annotations
import json
import os
import stat
import sys
from pathlib import Path
from yt2zh.storage import StorageError, checked_job_dir, RECORD_MARKER, JOB_ID


def normalize_task_root(root: Path) -> Path:
    """Canonicalize Darwin's system aliases, preserving user-link rejection."""
    path = Path(root).expanduser().absolute()
    for part in (path, *path.parents):
        if not part.is_symlink(): continue
        system_alias = (sys.platform == "darwin" and part != path
                        and part in {Path("/var"), Path("/tmp"), Path("/etc")}
                        and part.resolve() == Path("/private") / part.name)
        if not system_alias:
            raise StorageError("STORAGE_UNSAFE_PATH", "任务根不能通过用户符号链接")
    return path.resolve()


class TaskRootOwner:
    def __init__(self, root: Path):
        import fcntl
        root = normalize_task_root(root)
        root.mkdir(parents=True, exist_ok=True)
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            self.root = root.absolute()
            info = os.fstat(root_fd)
            self.root_identity = (info.st_dev, info.st_ino)
            self.fd = os.open(".task-owner.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=root_fd)
        finally:
            os.close(root_fd)
        try:
            lock_info = os.fstat(self.fd)
            if not stat.S_ISREG(lock_info.st_mode) or lock_info.st_nlink != 1:
                raise StorageError("STORAGE_UNSAFE_PATH", "任务所有权锁必须为独立普通文件")
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assert_current()
        except BlockingIOError:
            os.close(self.fd)
            self.fd = None
            raise StorageError("JOB_BUSY", "另一App或CLI已拥有此任务根；查询仍可使用，写操作请使用独立任务根") from None
        except BaseException:
            os.close(self.fd)
            self.fd = None
            raise

    def assert_current(self):
        if self.fd is None:
            raise StorageError("JOB_BUSY", "任务写入所有权已释放")
        try:
            info = self.root.lstat()
            held = os.fstat(self.fd)
            published = (self.root / ".task-owner.lock").lstat()
        except OSError:
            raise StorageError("STORAGE_UNSAFE_PATH", "任务根或所有权锁已不可用，不能继续写入") from None
        if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != self.root_identity:
            raise StorageError("STORAGE_UNSAFE_PATH", "任务根已被替换，不能继续写入")
        if (not stat.S_ISREG(held.st_mode) or not stat.S_ISREG(published.st_mode)
                or held.st_nlink != 1 or published.st_nlink != 1
                or (held.st_dev, held.st_ino) != (published.st_dev, published.st_ino)):
            raise StorageError("STORAGE_UNSAFE_PATH", "任务所有权锁已被替换，不能继续写入")

    def job_location(self, job_id: str, path: Path, *, allow_missing=False) -> tuple[int, int] | None:
        """Only ENOENT below the owned root means missing, never a link."""
        self.assert_current()
        if (not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id)
                or Path(path).absolute() != self.root / job_id):
            raise StorageError("STORAGE_UNSAFE_PATH", "任务路径与登记标识不一致")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(self.root, flags)
        try:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != self.root_identity:
                raise StorageError("STORAGE_UNSAFE_PATH", "任务根已被替换")
            try:
                entry = os.stat(job_id, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                if allow_missing:
                    self.assert_current()
                    return None
                raise StorageError("STORAGE_UNSAFE_PATH", "任务目录已不存在") from None
            if not stat.S_ISDIR(entry.st_mode):
                raise StorageError("STORAGE_UNSAFE_PATH", "任务目录是链接或非普通目录")
            self.assert_current()
            return entry.st_dev, entry.st_ino
        finally:
            os.close(fd)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __del__(self):
        if getattr(self, "fd", None) is not None:
            self.close()


class TaskRepository:
    def __init__(self, root: Path):
        self.root = normalize_task_root(root)

    def read(self, job_id: str) -> dict:
        from yt2zh.storage import JOB_ID
        if JOB_ID.fullmatch(job_id) and not (self.root / job_id).exists():
            raise KeyError(job_id)
        folder = checked_job_dir(self.root, job_id, self.root / job_id)
        if (folder / RECORD_MARKER).exists():
            raise KeyError(job_id)
        path = folder / "job.json"
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
            raise KeyError(job_id)
        value = json.loads(path.read_text())
        if not isinstance(value, dict) or value.get("job_id") != job_id:
            raise StorageError("STORAGE_INVALID_RECORD", "任务记录标识不一致")
        return value

    def list(self) -> list[dict]:
        if not self.root.exists():
            return []
        result = []
        for path in sorted(self.root.glob("*/job.json")):
            if (path.parent / RECORD_MARKER).exists():
                continue
            try:
                result.append(self.read(path.parent.name))
            except (KeyError, OSError, ValueError, StorageError):
                continue
        return result

    def recovery_catalog(self) -> dict:
        from yt2zh.storage import TaskRecoveryStore
        if not self.root.exists():
            return {"schema_version": 1, "records": [], "size_kind": "logical_bytes", "space_released_bytes": 0}
        return TaskRecoveryStore.read_only(self.root).catalog()

    def recovery_detail(self, recovery_id: str) -> dict:
        from yt2zh.storage import TaskRecoveryStore
        if not self.root.exists():
            raise KeyError(recovery_id)
        return TaskRecoveryStore.read_only(self.root).detail(recovery_id)

    def transcription_diagnostic(self, job_id: str) -> dict:
        from yt2zh.transcription_recovery import inspect
        record = self.read(job_id)
        return inspect(self.root / job_id, record)[0]

    def review_checkpoint(self, job_id: str) -> dict:
        return pre_dubbing_checkpoint(self.root / job_id, self.read(job_id))

    def source_review_checkpoint(self, job_id: str) -> dict:
        from yt2zh.source_checkpoint import checkpoint
        record = self.read(job_id)
        return checkpoint(self.root / job_id, record)


def pre_dubbing_checkpoint(job_dir: Path, record: dict) -> dict:
    """Pure checkpoint query: no owner, runner, backend or request is created."""
    from yt2zh import review
    from yt2zh.schemas import JobOptions, PreDubbingReviewCheckpoint
    raw_options = record.get("options")
    if (not isinstance(raw_options, dict) or raw_options.get("config_version") != 2
            or "services" not in raw_options):
        raise review.ReviewError("CONFIG_VERSION_UNSUPPORTED", "需要当前版本任务配置，不能为查询迁移旧任务", 422)
    options = JobOptions.model_validate(raw_options)
    response = {"schema_version": 1, "state": record.get("state"),
                "enabled": options.review_before_tts, "available": False,
                "revision": None, "revision_number": None, "approved": False,
                "can_continue": False}
    if not options.review_before_tts:
        return response
    if (not review.stage_current(job_dir, "transcribe", options)
            or not review.stage_current(job_dir, "translate", options)):
        return response
    document = review.load_document(job_dir)
    revision = review.digest(document)
    saved = record.get("review_checkpoint")
    checkpoint = PreDubbingReviewCheckpoint.model_validate(saved) if saved is not None else None
    approved = bool(checkpoint and checkpoint.approved and checkpoint.revision == revision)
    response.update(available=True, revision=revision, revision_number=review.number(document),
                    approved=approved, can_continue=record.get("state") == "awaiting_review"
                    and record.get("review_checkpoint_kind") != "source")
    return response
