"""Conservative cache cleanup and reversible managed task retirement.

Built-in v1 ownership allowlist supports older jobs without trusting arbitrary
artifact paths as deletion instructions. Descriptor-relative unlink prevents a
renamed parent from redirecting deletion. This is not a multi-process sandbox.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid
import ctypes
import errno
import sys
import unicodedata
from typing import Iterable
from urllib.parse import unquote, urlparse

RECORD_MARKER = ".record-deleted.json"
CLEANUP_JOURNAL = ".cache-cleanup.json"
CACHE_TOP = ("02_vocals.wav", "02_accompaniment.wav", "05_ref.wav",
             "06_dubbed.wav", "07_mixed.wav")
SEGMENT_NAME = re.compile(r"seg_[0-9]{4,}\.wav\Z")
JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
MAX_CANDIDATES = 100_000


def _write_json_at(directory: int, name: str, value: dict) -> None:
    """Write recovery metadata through an owned directory descriptor."""
    temporary = ".write-" + uuid.uuid4().hex
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.rename(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try: os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError: pass


def _read_json_at(directory: int, name: str) -> dict:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 64 * 1024:
            raise StorageError("STORAGE_UNSAFE_PATH", "回收记录不是安全的普通文件")
        value = json.load(handle)
        if not isinstance(value, dict):
            raise StorageError("STORAGE_INVALID_RECORD", "回收记录结构无效")
        return value


class TaskRecycleStore:
    """Reversible whole-directory moves, never recursive or permanent deletion.

    A durable manifest is written before rename. Its task child establishes
    commit, so a crash between rename and acknowledgement retains recovery.
    Prepared entries without a task child do not hide the original task.
    """
    def __init__(self, owner):
        self.owner = owner
        self.root = owner.root
        identity = json.dumps([str(self.root), list(owner.root_identity)], separators=(",", ":"))
        token = hashlib.sha256(identity.encode()).hexdigest()[:12]
        self.path = self.root.parent / f"{self.root.name[:40]}-recycle-{token}"
        self.owner_record = {"schema": 1, "policy": "managed_job_recycle", "job_root": str(self.root),
                             "root_device": owner.root_identity[0], "root_inode": owner.root_identity[1]}

    @contextmanager
    def _directory(self, *, create=False):
        self.owner.assert_current()
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        parent = os.open(self.root.parent, flags)
        fd = None
        try:
            created = False
            try:
                info = os.stat(self.path.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                if not create:
                    yield None
                    return
                os.mkdir(self.path.name, 0o700, dir_fd=parent)
                created = True
                info = os.stat(self.path.name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                raise StorageError("STORAGE_UNSAFE_PATH", "任务回收位置不是安全的普通目录")
            fd = os.open(self.path.name, flags, dir_fd=parent)
            current = os.fstat(fd)
            if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
                raise StorageError("STORAGE_UNSAFE_PATH", "任务回收位置已变化")
            if created:
                _write_json_at(fd, "owner.json", self.owner_record)
            if _read_json_at(fd, "owner.json") != self.owner_record:
                raise StorageError("STORAGE_UNSAFE_PATH", "任务回收位置的所有权不匹配")
            self.owner.assert_current()
            yield fd
        except (StorageError,):
            raise
        except (OSError, ValueError, UnicodeError):
            raise StorageError("STORAGE_RECOVERY_UNAVAILABLE", "无法安全读取或写入任务回收位置，未执行永久删除") from None
        finally:
            if fd is not None: os.close(fd)
            os.close(parent)

    def records(self) -> list[dict]:
        results = []
        with self._directory() as fd:
            if fd is None: return results
            names = os.listdir(fd)
            if len(names) > MAX_CANDIDATES:
                raise StorageError("STORAGE_LIMIT", "任务回收条目过多，无法确认保护范围")
            for name in sorted(names):
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}-[a-f0-9]{32}", name):
                    continue
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                try:
                    try:
                        data = _read_json_at(child, "manifest.json")
                    except FileNotFoundError:
                        # mkdir may have completed before a metadata write
                        # failed/crashed. An empty preparation cannot hide a
                        # task; an unaccounted-for moved task must fail closed.
                        try: os.stat("task", dir_fd=child, follow_symlinks=False)
                        except FileNotFoundError: continue
                        raise StorageError("STORAGE_INVALID_RECORD", "回收任务缺少可验证的记录") from None
                    job_id = data.get("job_id")
                    if (data.get("schema") != 1 or not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id)
                            or not name.startswith(job_id + "-") or data.get("job_root") != str(self.root)
                            or data.get("root_identity") != list(self.owner.root_identity)
                            or data.get("operation") not in ("recycle", "forget_missing")
                            or not isinstance(data.get("protected_paths"), list)
                            or any(not isinstance(path, str) or not Path(path).is_absolute()
                                   or "\x00" in path for path in data["protected_paths"])):
                        raise StorageError("STORAGE_INVALID_RECORD", "任务回收记录身份无效")
                    if data["operation"] == "recycle":
                        try: task = os.stat("task", dir_fd=child, follow_symlinks=False)
                        except FileNotFoundError: continue  # Prepared, not moved.
                        if not stat.S_ISDIR(task.st_mode) or [task.st_dev, task.st_ino] != data.get("job_identity"):
                            raise StorageError("STORAGE_UNSAFE_PATH", "已回收任务的目录身份已变化")
                        result = self._result("recycled", str(self.path / name / "task"))
                    else:
                        if data.get("job_identity") is not None:
                            raise StorageError("STORAGE_INVALID_RECORD", "已缺失任务的回收记录无效")
                        try: os.stat("task", dir_fd=child, follow_symlinks=False)
                        except FileNotFoundError: pass
                        else: raise StorageError("STORAGE_INVALID_RECORD", "已缺失任务的记录包含未知目录")
                        result = self._result("already_missing")
                    result["source_reference_retained"] = True
                    results.append({"job_id": job_id, "result": result, "protected_paths": data["protected_paths"]})
                finally:
                    os.close(child)
        return results

    @staticmethod
    def _result(disposition: str, recovery_path: str | None = None) -> dict:
        return dict(ok=True, record_deleted=True, files_retained=disposition == "retained",
                    disposition=disposition, recovery_path=recovery_path, source_reference_retained=True)

    def retire(self, runner, protected_paths: list[Path], *, missing=False) -> dict:
        job_id = runner.job_id
        expected = self.owner.job_location(job_id, runner.job_dir, allow_missing=True)
        if missing != (expected is None):
            raise StorageError("STORAGE_PLAN_CHANGED", "任务目录状态已变化，请刷新后重试")
        if expected is not None:
            checked_job_dir(self.root, job_id, runner.job_dir)
        manifest = {"schema": 1, "job_root": str(self.root), "root_identity": list(self.owner.root_identity),
                    "job_id": job_id, "job_identity": list(expected) if expected else None,
                    "operation": "forget_missing" if missing else "recycle",
                    "protected_paths": [str(path.absolute()) for path in protected_paths]}
        name = job_id + "-" + uuid.uuid4().hex
        with self._directory(create=True) as fd:
            os.mkdir(name, 0o700, dir_fd=fd)
            os.fsync(fd)
            entry = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            source = None
            try:
                _write_json_at(entry, "manifest.json", manifest)
                if self.owner.job_location(job_id, runner.job_dir, allow_missing=True) != expected:
                    raise StorageError("STORAGE_PLAN_CHANGED", "任务目录在确认期间发生变化，未执行永久删除")
                if missing:
                    return self._result("already_missing")
                source = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                current = os.fstat(source)
                if (current.st_dev, current.st_ino) != self.owner.root_identity:
                    raise StorageError("STORAGE_UNSAFE_PATH", "任务根目录已变化")
                published = self.path.lstat()
                held = os.fstat(fd)
                if not stat.S_ISDIR(published.st_mode) or (published.st_dev, published.st_ino) != (held.st_dev, held.st_ino):
                    raise StorageError("STORAGE_UNSAFE_PATH", "任务回收位置在移动前已变化")
                # Rename is descriptor-relative and stays on the same volume;
                # there is deliberately no copy/delete fallback for EXDEV.
                os.rename(job_id, "task", src_dir_fd=source, dst_dir_fd=entry)
                moved = os.stat("task", dir_fd=entry, follow_symlinks=False)
                if not stat.S_ISDIR(moved.st_mode) or (moved.st_dev, moved.st_ino) != expected:
                    raise StorageError("STORAGE_RECOVERY_UNAVAILABLE", "任务目录在移动时被替换；回收现场已保留，请检查")
                os.fsync(entry)
                os.fsync(source)
                return self._result("recycled", str(self.path / name / "task"))
            finally:
                if source is not None: os.close(source)
                os.close(entry)


def _recovery_digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _rename_directory_exclusive(source_fd: int, source: str, target_fd: int, target: str) -> None:
    """Atomic no-clobber directory rename, including an existing empty directory."""
    library = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin" and hasattr(library, "renameatx_np"):
        function, flag = library.renameatx_np, 0x00000004  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(library, "renameat2"):
        function, flag = library.renameat2, 1  # RENAME_NOREPLACE
    else:
        raise StorageError("STORAGE_RECOVERY_UNAVAILABLE", "当前系统不支持禁止覆盖的原子目录恢复，文件保留")
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    if function(source_fd, os.fsencode(source), target_fd, os.fsencode(target), flag):
        code = ctypes.get_errno()
        if code in (errno.EEXIST, errno.ENOTEMPTY):
            raise StorageError("STORAGE_RESTORE_CONFLICT", "原任务位置已存在文件或目录，双方保留")
        raise OSError(code, os.strerror(code))


class _RecoveryReadOwner:
    """Existing-root identity only. No writer lock is created by a query."""
    def __init__(self, root: Path):
        self.root = root
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise StorageError("STORAGE_UNSAFE_PATH", "任务根不是安全目录")
        self.root_identity = (info.st_dev, info.st_ino)

    def assert_current(self):
        info = self.root.lstat()
        if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != self.root_identity:
            raise StorageError("STORAGE_UNSAFE_PATH", "任务根已变化")


def _recovery_directory(path: Path) -> int:
    """Walk absolute ancestors through descriptors; never follow a swapped parent."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path.anchor, flags)
    try:
        for name in path.parts[1:]:
            before = os.stat(name, dir_fd=fd, follow_symlinks=False)
            child = os.open(name, flags, dir_fd=fd)
            opened = os.fstat(child)
            if not stat.S_ISDIR(before.st_mode) or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
                os.close(child)
                raise StorageError("STORAGE_PLAN_CHANGED", "恢复目录在打开期间变化")
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _recovery_stamp(info):
    return (info.st_mode, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)


def _recovery_marker(marker: Path):
    directory = _recovery_directory(marker.parent)
    try:
        fd = os.open(marker.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 64 * 1024:
                raise StorageError("STORAGE_INVALID_RECORD", "移除标记不安全")
            raw = stream.read()
            if (_recovery_stamp(os.fstat(stream.fileno())) != _recovery_stamp(info)
                    or _recovery_stamp(os.stat(marker.name, dir_fd=directory, follow_symlinks=False)) != _recovery_stamp(info)):
                raise StorageError("STORAGE_PLAN_CHANGED", "移除标记在读取期间变化")
            return info, raw
    finally: os.close(directory)


def _recovery_metadata_at(directory, name, *, optional=False):
    limit = 2 * 1024 * 1024 if name == "job.json" else 32 * 1024 * 1024 if name == "request_attempts.json" else 8 * 1024 * 1024
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    except FileNotFoundError:
        if optional: return {"bytes": None, "stamp": None}
        raise
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise StorageError("STORAGE_INVALID_RECORD", "恢复登记元数据不安全或过大")
        raw = stream.read(limit + 1)
        if (len(raw) > limit or _recovery_stamp(os.fstat(stream.fileno())) != _recovery_stamp(info)
                or _recovery_stamp(os.stat(name, dir_fd=directory, follow_symlinks=False)) != _recovery_stamp(info)):
            raise StorageError("STORAGE_PLAN_CHANGED", "恢复登记元数据在读取期间变化")
        return {"bytes": raw, "stamp": _recovery_stamp(info)}


def _write_recovery_bytes_at(directory, name, raw):
    temporary = ".register-" + uuid.uuid4().hex
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.rename(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try: os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError: pass


def _recovery_task(folder: Path, job_id: str, *, directory_fd=None) -> tuple[dict, dict]:
    """Bound metadata and preserved tree stamps, never follow media links."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory = _recovery_directory(folder) if directory_fd is None else os.dup(directory_fd)
    try:
        fd = os.open("job.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 2 * 1024 * 1024:
                raise StorageError("STORAGE_INVALID_RECORD", "恢复任务记录不安全或过大")
            raw = stream.read()
            if (_recovery_stamp(os.fstat(stream.fileno())) != _recovery_stamp(info)
                    or _recovery_stamp(os.stat("job.json", dir_fd=directory, follow_symlinks=False)) != _recovery_stamp(info)):
                raise StorageError("STORAGE_PLAN_CHANGED", "任务记录在读取期间变化")
        value = json.loads(raw)
        from yt2zh.schemas import JobOptions, JobStatus
        if not isinstance(value, dict) or value.get("job_id") != job_id:
            raise ValueError()
        options = value.get("options")
        if not isinstance(options, dict) or options.get("config_version") != 2 or "services" not in options:
            raise ValueError()
        typed_options = JobOptions.model_validate(options)
        typed_status = JobStatus.model_validate({key: item for key, item in value.items() if key != "options"})
        business = typed_status.model_dump(exclude={"state", "current_stage", "error", "runtime_wait"})
        business["options"] = typed_options.model_dump()
        business["stages"] = {key: "pending" if state == "running" else state
                              for key, state in business["stages"].items()}
        for checkpoint in ("review_checkpoint", "source_review_checkpoint"):
            if isinstance(business.get(checkpoint), dict):
                business[checkpoint].pop("approved", None)
        business["output_format"] = "srt" if typed_options.output == "srt" else None
        business["subtitle_imported"] = True if typed_options.subtitle_input_path is not None else None
        rows, total = [], 0
        def walk(parent_fd, prefix):
            nonlocal total
            parent_before = os.fstat(parent_fd)
            for name in sorted(os.listdir(parent_fd)):
                relative = prefix + name
                if not prefix and name in {"job.json", "metrics.json", RECORD_MARKER}:
                    metadata = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                            or metadata.st_size > 8 * 1024 * 1024):
                        raise StorageError("STORAGE_INVALID_RECORD", "恢复登记元数据不安全或过大")
                    if name != "job.json": total += metadata.st_size
                    continue  # These are the existing explicit registration metadata boundary.
                item = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if relative == "request_attempts.json" and not stat.S_ISREG(item.st_mode):
                    raise StorageError("STORAGE_INVALID_RECORD", "原请求账本不是独立普通文件")
                row = [relative, item.st_mode, item.st_dev, item.st_ino, item.st_size,
                       item.st_mtime_ns, item.st_ctime_ns, item.st_nlink]
                if stat.S_ISDIR(item.st_mode):
                    child_fd = os.open(name, flags, dir_fd=parent_fd)
                    try:
                        child_info = os.fstat(child_fd)
                        if (item.st_dev, item.st_ino) != (child_info.st_dev, child_info.st_ino):
                            raise StorageError("STORAGE_PLAN_CHANGED", "恢复子目录在打开期间变化")
                        walk(child_fd, relative + "/")
                    finally: os.close(child_fd)
                elif stat.S_ISLNK(item.st_mode):
                    row.append(os.readlink(name, dir_fd=parent_fd))
                elif stat.S_ISREG(item.st_mode):
                    total += item.st_size
                    if relative == "request_attempts.json":
                        if item.st_nlink != 1 or item.st_size > 32 * 1024 * 1024:
                            raise StorageError("STORAGE_INVALID_RECORD", "原请求账本不安全或过大")
                        journal = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent_fd)
                        with os.fdopen(journal, "rb") as stream:
                            opened = os.fstat(stream.fileno())
                            if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                                    or (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
                                    != (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns)):
                                raise StorageError("STORAGE_PLAN_CHANGED", "原请求账本在打开期间变化")
                            row.append(hashlib.sha256(stream.read()).hexdigest())
                            if _recovery_stamp(os.fstat(stream.fileno())) != _recovery_stamp(opened):
                                raise StorageError("STORAGE_PLAN_CHANGED", "原请求账本在读取期间变化")
                rows.append(row)
                if len(rows) > MAX_CANDIDATES:
                    raise StorageError("STORAGE_LIMIT", "任务文件太多，无法安全核对恢复")
            parent_after = os.fstat(parent_fd)
            if (parent_before.st_dev, parent_before.st_ino, parent_before.st_mtime_ns, parent_before.st_ctime_ns) != (
                    parent_after.st_dev, parent_after.st_ino, parent_after.st_mtime_ns, parent_after.st_ctime_ns):
                raise StorageError("STORAGE_PLAN_CHANGED", "恢复目录在扫描期间变化")
        walk(directory, "")
        before = os.fstat(directory)
        after = folder.lstat()
        if not stat.S_ISDIR(after.st_mode) or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise StorageError("STORAGE_PLAN_CHANGED", "任务目录在核对期间变化")
        return value, {"job_identity": [before.st_dev, before.st_ino], "job_sha256": hashlib.sha256(raw).hexdigest(),
                       "payload_token": _recovery_digest(sorted(rows)), "business_token": _recovery_digest(business),
                       "logical_bytes": total + len(raw)}
    except (ValueError, TypeError, UnicodeError):
        raise StorageError("STORAGE_INVALID_RECORD", "恢复任务记录无效或版本不支持") from None
    finally:
        os.close(directory)


class TaskRecoveryStore(TaskRecycleStore):
    """Pure catalogue plus explicit filesystem/registration commit receipts."""
    @classmethod
    def read_only(cls, root: Path):
        return cls(_RecoveryReadOwner(root))

    def _base(self, recovery_id, job_id, disposition, path):
        return dict(recovery_id=recovery_id, job_id=job_id, title=None, disposition=disposition,
                    state="unavailable", token="0" * 64, can_restore=False, reason=None,
                    recovery_path=str(path) if path is not None else None, logical_bytes=None, restoration=None)

    def _inspect(self) -> list[tuple[dict, dict]]:
        try:
            return self._inspect_unchecked()
        except (StorageError, KeyError):
            raise
        except (OSError, ValueError, UnicodeError, TypeError):
            raise StorageError("STORAGE_RECOVERY_UNAVAILABLE", "恢复清单无法安全读取，原文件保留") from None

    def _inspect_unchecked(self) -> list[tuple[dict, dict]]:
        self.owner.assert_current()
        entries, retained_intents = [], {}
        with self._directory() as fd:
            if fd is not None:
                names = sorted(os.listdir(fd))
                if len(names) > MAX_CANDIDATES:
                    raise StorageError("STORAGE_LIMIT", "恢复记录太多")
                for name in names:
                    if re.fullmatch(r"retained-[a-f0-9]{64}\.json", name):
                        intent = _read_json_at(fd, name)
                        retained_intents[name[9:-5]] = intent
                        continue
                    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}-[a-f0-9]{32}", name):
                        continue
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                    try:
                        try: manifest = _read_json_at(child, "manifest.json")
                        except FileNotFoundError:
                            try: os.stat("task", dir_fd=child, follow_symlinks=False)
                            except FileNotFoundError: continue
                            raise StorageError("STORAGE_INVALID_RECORD", "回收任务缺少清单") from None
                        job_id = manifest.get("job_id")
                        if (manifest.get("schema") != 1 or not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id)
                                or not name.startswith(job_id + "-") or manifest.get("job_root") != str(self.root)
                                or manifest.get("root_identity") != list(self.owner.root_identity)
                                or manifest.get("operation") not in {"recycle", "forget_missing"}
                                or not isinstance(manifest.get("protected_paths"), list)
                                or any(not isinstance(path, str) or not Path(path).is_absolute() or "\x00" in path
                                       for path in manifest["protected_paths"])):
                            raise StorageError("STORAGE_INVALID_RECORD", "回收清单身份不匹配")
                        recovery_id = _recovery_digest([str(self.root), list(self.owner.root_identity), name])
                        disposition = "recycled" if manifest["operation"] == "recycle" else "already_missing"
                        path = self.path / name / "task" if disposition == "recycled" else None
                        record = self._base(recovery_id, job_id, disposition, path)
                        try: intent = _read_json_at(child, "restore.json")
                        except FileNotFoundError: intent = None
                        try: task = os.stat("task", dir_fd=child, follow_symlinks=False)
                        except FileNotFoundError: task = None
                        if disposition == "already_missing":
                            if manifest.get("job_identity") is not None or task is not None:
                                raise StorageError("STORAGE_INVALID_RECORD", "缺失任务清单与目录不一致")
                            record.update(reason="TASK_FILES_MISSING", token=_recovery_digest(manifest))
                            entries.append((record, {"kind": disposition, "entry": name}))
                            continue
                        if task is None and intent is None:
                            continue  # Failed preparation never becomes a recovery action.
                        context = {"kind": disposition, "entry": name, "manifest": manifest,
                                   "manifest_token": _recovery_digest(manifest), "intent": intent,
                                   "entry_identity": [os.fstat(child).st_dev, os.fstat(child).st_ino]}
                        if task is not None and (not stat.S_ISDIR(task.st_mode)
                                or [task.st_dev, task.st_ino] != manifest.get("job_identity")):
                            record.update(reason="TASK_DIRECTORY_CHANGED", token=_recovery_digest(manifest))
                        else:
                            self._describe_recovery(record, context, path if task is not None else self.root / job_id)
                        entries.append((record, context))
                    finally:
                        os.close(child)
        seen = set()
        for marker in sorted(self.root.glob("*/" + RECORD_MARKER)):
            job_id = marker.parent.name
            if not JOB_ID.fullmatch(job_id):
                raise StorageError("STORAGE_INVALID_RECORD", "移除任务标识无效")
            info, raw = _recovery_marker(marker)
            data = json.loads(raw)
            if data != {"version": 1, "job_id": job_id, "policy": "retain_all_files"}:
                raise StorageError("STORAGE_INVALID_RECORD", "移除标记身份不一致")
            identity = [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]
            recovery_id = _recovery_digest([str(self.root), list(self.owner.root_identity), "retained", job_id, identity])
            seen.add(recovery_id)
            record = self._base(recovery_id, job_id, "retained", marker.parent)
            context = {"kind": "retained", "marker_identity": identity, "marker_hash": hashlib.sha256(raw).hexdigest(),
                       "intent": retained_intents.get(recovery_id)}
            self._describe_recovery(record, context, marker.parent)
            entries.append((record, context))
        for recovery_id, intent in retained_intents.items():
            if recovery_id in seen: continue
            job_id = intent.get("job_id")
            if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
                raise StorageError("STORAGE_INVALID_RECORD", "恢复登记记录无效")
            record = self._base(recovery_id, job_id, "retained", self.root / job_id)
            context = {"kind": "retained", "intent": intent}
            self._describe_recovery(record, context, self.root / job_id)
            entries.append((record, context))
        self.owner.assert_current()
        return entries

    def _describe_recovery(self, record: dict, context: dict, folder: Path):
        intent = context.get("intent")
        if intent is not None:
            if (intent.get("schema_version") != 1 or intent.get("recovery_id") != record["recovery_id"]
                    or intent.get("job_id") != record["job_id"] or intent.get("job_root") != str(self.root)
                    or intent.get("root_identity") != list(self.owner.root_identity)
                    or not re.fullmatch(r"[a-f0-9]{64}", intent.get("request_token", ""))
                    or not re.fullmatch(r"[a-f0-9]{64}", intent.get("payload_token", ""))
                    or not re.fullmatch(r"[a-f0-9]{64}", intent.get("business_token", ""))
                    or not isinstance(intent.get("job_identity"), list) or len(intent["job_identity"]) != 2
                    or any(type(number) is not int for number in intent["job_identity"])
                    or context.get("manifest_token", intent.get("manifest_token")) != intent.get("manifest_token")):
                raise StorageError("STORAGE_INVALID_RECORD", "恢复意图身份无效")
            record["token"] = intent["request_token"]
            if intent.get("receipt") is not None:
                expected = self.receipt(record["recovery_id"], record["job_id"], intent["request_token"])
                if intent["receipt"] != expected:
                    raise StorageError("STORAGE_INVALID_RECORD", "恢复回执无效")
                try:
                    target = self.root / record["job_id"]
                    info = target.lstat()
                    valid = (stat.S_ISDIR(info.st_mode) and [info.st_dev, info.st_ino] == intent["job_identity"]
                             and not os.path.lexists(target / RECORD_MARKER))
                except OSError:
                    valid = False
                if not valid:
                    record.update(reason="RESTORED_TASK_UNAVAILABLE", can_restore=False)
                    return
                record.update(state="restored", restoration=expected, reason=None)
                return
        try:
            value, snapshot = _recovery_task(folder, record["job_id"])
            if context.get("manifest") is not None and snapshot["job_identity"] != context["manifest"].get("job_identity"):
                raise StorageError("STORAGE_PLAN_CHANGED", "回收任务目录身份已变化")
            if context["kind"] == "recycled" and os.path.lexists(folder / RECORD_MARKER):
                raise StorageError("STORAGE_INVALID_RECORD", "回收任务包含额外移除标记")
            title = value.get("title")
            if (not isinstance(title, str) or len(title) > 2000
                    or any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in title)):
                title = None
            record.update(title=title,
                          logical_bytes=snapshot["logical_bytes"], recovery_path=str(folder))
            if intent is None:
                context["snapshot"] = snapshot
                record["token"] = _recovery_digest([record["recovery_id"], snapshot,
                    context.get("manifest_token"), context.get("marker_identity"), context.get("marker_hash")])
            elif (snapshot["job_identity"] != intent.get("job_identity")
                  or snapshot["payload_token"] != intent.get("payload_token")
                  or snapshot["business_token"] != intent.get("business_token")):
                record["reason"] = "RESTORE_CONTENT_CHANGED"
                return
            if (intent is not None and context["kind"] == "retained" and "marker_identity" not in context
                    and os.path.lexists(folder / RECORD_MARKER)):
                record["reason"] = "RESTORE_CONTENT_CHANGED"
                return
            if context["kind"] == "recycled" and folder != self.root / record["job_id"]:
                if os.path.lexists(self.root / record["job_id"]):
                    record["reason"] = "RESTORE_TARGET_EXISTS"
                    return
            record.update(state="available", can_restore=True,
                          reason="RESTORE_REGISTRATION_PENDING" if intent else None)
        except (OSError, ValueError, StorageError):
            record.update(reason="TASK_FILES_INVALID", can_restore=False)
            if record["token"] == "0" * 64:
                record["token"] = _recovery_digest([record["recovery_id"], "unavailable"])

    def catalog(self) -> dict:
        records = [item[0] for item in self._inspect()]
        if len(records) > 50_000:
            raise StorageError("STORAGE_LIMIT", "恢复记录超过界面安全上限")
        return {"schema_version": 1, "records": records,
                "size_kind": "logical_bytes", "space_released_bytes": 0}

    def detail(self, recovery_id: str) -> dict:
        return self._find(recovery_id)[0]

    def _find(self, recovery_id: str) -> tuple[dict, dict]:
        if not isinstance(recovery_id, str) or not re.fullmatch(r"[a-f0-9]{64}", recovery_id):
            raise StorageError("STORAGE_RECOVERY_INVALID", "恢复标识必须是受管SHA256", 422)
        for record, context in self._inspect():
            if record["recovery_id"] == recovery_id: return record, context
        raise KeyError(recovery_id)

    def _write_intent(self, record, context, intent):
        with self._directory(create=True) as fd:
            self._assert_recycle_directory(fd)
            if context["kind"] == "retained":
                _write_json_at(fd, "retained-" + record["recovery_id"] + ".json", intent)
            else:
                child = self._open_recovery_entry(fd, context)
                try: _write_json_at(child, "restore.json", intent)
                finally: os.close(child)
            self._assert_recycle_directory(fd)

    def _assert_recycle_directory(self, directory):
        self.owner.assert_current()
        held = os.fstat(directory)
        published = self.path.lstat()
        if (not stat.S_ISDIR(published.st_mode)
                or (held.st_dev, held.st_ino) != (published.st_dev, published.st_ino)
                or _read_json_at(directory, "owner.json") != self.owner_record):
            raise StorageError("STORAGE_PLAN_CHANGED", "恢复记录目录在操作期间被替换，现场保留")

    def _open_recovery_entry(self, directory, context):
        self._assert_recycle_directory(directory)
        child = os.open(context["entry"], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
        try:
            held = os.fstat(child)
            published = os.stat(context["entry"], dir_fd=directory, follow_symlinks=False)
            identity = [held.st_dev, held.st_ino]
            if (identity != context.get("entry_identity") or not stat.S_ISDIR(published.st_mode)
                    or identity != [published.st_dev, published.st_ino]
                    or _recovery_digest(_read_json_at(child, "manifest.json")) != context["manifest_token"]):
                raise StorageError("STORAGE_PLAN_CHANGED", "回收条目在操作期间被替换，现场保留")
            return child
        except BaseException:
            os.close(child)
            raise

    def receipt(self, recovery_id, job_id, token):
        return dict(schema_version=1, recovery_id=recovery_id, job_id=job_id,
                    request_token=token, restored=True, job_dir=str(self.root / job_id))

    def prepare_restore(self, recovery_id: str, token: str) -> dict:
        record, context = self._find(recovery_id)
        if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{64}", token):
            raise StorageError("STORAGE_RECOVERY_INVALID", "恢复token必须是SHA256", 422)
        if record["token"] != token:
            raise StorageError("STORAGE_PLAN_CHANGED", "恢复内容已变化，请刷新")
        if record["state"] == "restored": return record
        if not record["can_restore"]:
            if record["reason"] == "RESTORE_TARGET_EXISTS":
                raise StorageError("STORAGE_RESTORE_CONFLICT", "恢复目标已被占用，双方文件保留")
            raise StorageError("STORAGE_RECOVERY_UNAVAILABLE", "当前条目不能安全恢复，原文件保留")
        intent = context.get("intent")
        if intent is None:
            intent = dict(schema_version=1, recovery_id=recovery_id, job_id=record["job_id"],
                          job_root=str(self.root), root_identity=list(self.owner.root_identity),
                          request_token=token, manifest_token=context.get("manifest_token"),
                          **context["snapshot"])
            self._write_intent(record, context, intent)
        # Re-check after durable intent. Pending registration never moves twice.
        record, context = self._find(recovery_id)
        if not record["can_restore"] or record["token"] != token:
            raise StorageError("STORAGE_PLAN_CHANGED", "恢复内容在提交前变化")
        target = self.root / record["job_id"]
        if context["kind"] == "recycled" and Path(record["recovery_path"]) != target:
            with self._directory() as fd:
                child = self._open_recovery_entry(fd, context)
                destination = None
                try:
                    destination = _recovery_directory(self.root)
                    self.owner.assert_current()
                    destination_info = os.fstat(destination)
                    if (destination_info.st_dev, destination_info.st_ino) != self.owner.root_identity:
                        raise StorageError("STORAGE_PLAN_CHANGED", "恢复目标根描述符身份已变化")
                    self._assert_recycle_directory(fd)
                    source_info = os.stat("task", dir_fd=child, follow_symlinks=False)
                    if [source_info.st_dev, source_info.st_ino] != intent["job_identity"]:
                        raise StorageError("STORAGE_PLAN_CHANGED", "回收目录已变化")
                    _rename_directory_exclusive(child, "task", destination, record["job_id"])
                    os.fsync(child)
                    os.fsync(destination)
                finally:
                    os.close(child)
                    if destination is not None: os.close(destination)
        elif context["kind"] == "retained":
            marker = target / RECORD_MARKER
            if marker.exists():
                info = marker.lstat()
                if [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns] != context.get("marker_identity"):
                    raise StorageError("STORAGE_PLAN_CHANGED", "移除标记已变化")
                directory = _recovery_directory(target)
                try:
                    held = os.fstat(directory)
                    if [held.st_dev, held.st_ino] != intent["job_identity"]:
                        raise StorageError("STORAGE_PLAN_CHANGED", "移除任务目录描述符身份已变化")
                    self.owner.assert_current()
                    current = os.stat(RECORD_MARKER, dir_fd=directory, follow_symlinks=False)
                    if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                            or [current.st_dev, current.st_ino, current.st_mtime_ns, current.st_ctime_ns]
                            != context.get("marker_identity")):
                        raise StorageError("STORAGE_PLAN_CHANGED", "移除标记在提交前变化")
                    os.unlink(RECORD_MARKER, dir_fd=directory)
                    os.fsync(directory)
                finally: os.close(directory)
        return self.detail(recovery_id)

    def finish_restore(self, recovery_id: str, token: str) -> dict:
        record, context = self._find(recovery_id)
        if record["token"] != token or not record["can_restore"]:
            if record["state"] == "restored" and record["token"] == token: return record["restoration"]
            raise StorageError("STORAGE_PLAN_CHANGED", "恢复文件在登记期间变化，现场保留")
        intent = context["intent"]
        intent["receipt"] = dict(schema_version=1, recovery_id=recovery_id, job_id=record["job_id"],
                               request_token=token, restored=True, job_dir=str(self.root / record["job_id"]))
        self._write_intent(record, context, intent)
        return intent["receipt"]

    def validate_registration(self, recovery_id: str, token: str, directory: int, *, allow_restored=False) -> dict:
        record, context = self._find(recovery_id)
        intent = context.get("intent")
        if (record["token"] != token or intent is None
                or (not record["can_restore"] and not (allow_restored and record["state"] == "restored"))):
            raise StorageError("STORAGE_PLAN_CHANGED", "恢复登记依据已变化，现场保留")
        held = os.fstat(directory)
        if [held.st_dev, held.st_ino] != intent["job_identity"]:
            raise StorageError("STORAGE_PLAN_CHANGED", "恢复任务描述符身份已变化")
        target = self.root / record["job_id"]
        if self.owner.job_location(record["job_id"], target) != (held.st_dev, held.st_ino):
            raise StorageError("STORAGE_PLAN_CHANGED", "恢复任务发布位置已变化")
        _, snapshot = _recovery_task(target, record["job_id"], directory_fd=directory)
        if any(snapshot[field] != intent.get(field) for field in ("job_identity", "payload_token", "business_token")):
            raise StorageError("STORAGE_PLAN_CHANGED", "恢复任务内容或业务配置已变化")
        return record

    def registration_inputs(self, recovery_id: str, token: str, directory: int) -> dict:
        record = self.validate_registration(recovery_id, token, directory)
        files = {name: _recovery_metadata_at(directory, name, optional=name != "job.json")
                 for name in ("job.json", "metrics.json", "request_attempts.json")}
        self.validate_registration(recovery_id, token, directory)
        return {"record": record, "files": files}

    def publish_registration_metadata(self, recovery_id, token, directory, originals, updates):
        if any(name not in {"job.json", "metrics.json"} for name in updates):
            raise StorageError("STORAGE_RECOVERY_INVALID", "恢复登记不能改写原始推理记录", 422)
        self.validate_registration(recovery_id, token, directory)
        for name, original in originals.items():
            current = _recovery_metadata_at(directory, name, optional=name != "job.json")
            if current != original:
                raise StorageError("STORAGE_PLAN_CHANGED", "登记期间元数据发生变化，现场保留")
        for name, raw in updates.items():
            if raw != originals[name]["bytes"]:
                self.validate_registration(recovery_id, token, directory)
                _write_recovery_bytes_at(directory, name, raw)
        self.validate_registration(recovery_id, token, directory)


class StorageError(Exception):
    def __init__(self, code: str, message: str, http: int = 409):
        super().__init__(message)
        self.code, self.message, self.http = code, message, http


def atomic_json(path: Path, value: dict) -> None:
    """Publish a complete metadata file. No deletion has happened if this fails."""
    fd, name = tempfile.mkstemp(prefix=".storage-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def checked_job_dir(root: Path, job_id: str, path: Path) -> Path:
    root = root.absolute()
    path = path.absolute()
    if (not JOB_ID.fullmatch(job_id) or root.is_symlink() or path.is_symlink()
            or path.parent != root or path.name != job_id
            or not path.is_dir() or path.resolve() != root.resolve() / job_id):
        raise StorageError("STORAGE_UNSAFE_PATH", "任务目录不在已登记的安全存储范围内")
    metadata = path / "job.json"
    if metadata.is_symlink() or not metadata.is_file():
        raise StorageError("STORAGE_UNSAFE_PATH", "任务记录不是安全的普通文件")
    try:
        if metadata.stat().st_size > 2 * 1024 * 1024:
            raise ValueError("metadata too large")
        data = json.loads(metadata.read_text(encoding="utf-8"))
        if data.get("job_id") != job_id:
            raise ValueError("identity mismatch")
    except (OSError, ValueError, AttributeError) as exc:
        raise StorageError("STORAGE_INVALID_RECORD", "任务记录损坏或标识不一致") from exc
    for name in (RECORD_MARKER, CLEANUP_JOURNAL):
        target = path / name
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise StorageError("STORAGE_UNSAFE_PATH", "存储标记不是安全的普通文件")
    return path


def local_path(value: str | None) -> Path | None:
    if not value:
        return None
    if value.startswith(("http://", "https://")):
        return None
    if value.startswith("file://"):
        parsed = urlparse(value)
        if parsed.netloc not in ("", "localhost"):
            return None
        return Path(unquote(parsed.path))
    return Path(value)


@dataclass(frozen=True)
class Candidate:
    name: str
    size: int
    device: int
    inode: int
    modified_ns: int

    def stamp(self):
        return (self.name, self.size, self.device, self.inode, self.modified_ns)


class StorageService:
    def __init__(self, root: Path, runner, protected_paths: Iterable[Path] = ()):
        self.runner = runner
        self.path = checked_job_dir(root, runner.job_id, runner.job_dir)
        self.protected = list(protected_paths)

    @contextmanager
    def _directory(self, relative: str = ""):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        root_fd = os.open(self.path, flags)
        fd = root_fd
        try:
            if relative:
                fd = os.open(relative, flags, dir_fd=root_fd)
            yield fd
        finally:
            if fd != root_fd:
                os.close(fd)
            os.close(root_fd)

    def _protected(self) -> tuple[set[Path], set[tuple[int, int]]]:
        paths = self.protected + [p for p in (
            local_path(self.runner.status.url), local_path(self.runner.options.voice_ref_path),
            local_path(self.runner.options.subtitle_input_path)
        ) if p is not None]
        outputs = self.path / "07_outputs.json"
        if outputs.is_symlink():
            raise StorageError("STORAGE_UNSAFE_PATH", "结果清单为符号链接，拒绝清理")
        if outputs.exists():
            try:
                if outputs.stat().st_size > 2 * 1024 * 1024:
                    raise ValueError("manifest too large")
                data = json.loads(outputs.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("invalid manifest")
                for key in ("audio", "video", "srt_zh", "srt_bilingual"):
                    value = data.get(key)
                    if value is not None and not isinstance(value, str):
                        raise ValueError("invalid output path")
                    if value:
                        paths.append(self.path / value)
            except (ValueError, OSError) as exc:
                raise StorageError("STORAGE_INVALID_OUTPUTS", "结果清单损坏，无法安全确认保留范围") from exc
        resolved, identities = set(), set()
        for path in paths:
            try:
                resolved.add(path.resolve())
                info = path.stat()
                identities.add((info.st_dev, info.st_ino))
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise StorageError("STORAGE_PROTECTION_UNAVAILABLE", "无法确认输入文件的保护状态") from exc
        return resolved, identities

    def _scan(self) -> tuple[list[Candidate], int, int]:
        protected, identities = self._protected()
        names = list(CACHE_TOP)
        audio = self.path / "05_audio"
        if audio.is_symlink() or (audio.exists() and not audio.is_dir()):
            raise StorageError("STORAGE_UNSAFE_PATH", "合成缓存目录不是安全的普通目录")
        if audio.exists():
            # No recursive traversal; unknown filenames and directories survive.
            names += ["05_audio/" + p.name for p in audio.iterdir() if SEGMENT_NAME.fullmatch(p.name)]
        alignment = self.path / "06_audio"
        if alignment.is_symlink() or (alignment.exists() and not alignment.is_dir()):
            raise StorageError("STORAGE_UNSAFE_PATH", "对齐缓存目录不是安全的普通目录")
        if alignment.exists():
            names += ["06_audio/" + p.name for p in alignment.iterdir()
                      if re.fullmatch(r"seg_[0-9]{4,}_(?:rewrite_[12]|estimated)\.wav", p.name)]
        if len(names) > MAX_CANDIDATES:
            raise StorageError("STORAGE_LIMIT", "缓存条目过多，拒绝自动清理")
        candidates, retained, retained_bytes = [], 0, 0
        for name in sorted(names):
            path = self.path / name
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                raise StorageError("STORAGE_UNSAFE_PATH", "缓存候选包含链接或非普通文件，未执行清理")
            if (path.resolve() in protected or (info.st_dev, info.st_ino) in identities
                    or info.st_nlink != 1):
                retained += 1
                retained_bytes += info.st_size
                continue
            candidates.append(Candidate(name, info.st_size, info.st_dev, info.st_ino, info.st_mtime_ns))
        return candidates, retained, retained_bytes

    def plan(self) -> dict:
        return self._describe(*self._scan())

    def _retained_objects(self) -> list[tuple]:
        # This immutable layer is not rebuildable stage scratch. Count it but
        # never recursively traverse or add its contents to deletion candidates.
        rows = []
        from yt2zh.layered_context import DIRECTORY as CONTEXT_DIRECTORY
        for directory in (CONTEXT_DIRECTORY, "05_tts_objects", "06_window_objects", "07_subtitle_objects", "07_alignment_objects"):
            objects = self.path / directory
            if objects.is_symlink() or (objects.exists() and not objects.is_dir()):
                raise StorageError("STORAGE_UNSAFE_PATH", "不可变复用对象目录不安全，未清理")
            if not objects.exists():
                continue
            for path in sorted(objects.iterdir()):
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise StorageError("STORAGE_UNSAFE_PATH", "不可变复用对象包含链接或非普通文件，未清理")
                rows.append((directory + "/" + path.name, info.st_size, info.st_dev, info.st_ino, info.st_mtime_ns))
                if len(rows) > MAX_CANDIDATES:
                    raise StorageError("STORAGE_LIMIT", "不可变复用对象数量超限，未清理")
        return rows

    def _describe(self, candidates, retained, retained_bytes=0) -> dict:
        objects = self._retained_objects()
        object_bytes = sum(row[1] for row in objects)
        token = hashlib.sha256(json.dumps({"job": self.runner.job_id, "version": 1,
            "files": [c.stamp() for c in candidates], "protected": retained,
            "retained_objects": objects}, sort_keys=True).encode()).hexdigest()
        last = None
        journal = self.path / CLEANUP_JOURNAL
        if journal.exists():
            try:
                value = json.loads(journal.read_text())
                last = value.get("status")
                if last not in ("in_progress", "complete", "partial"):
                    last = "unknown"
            except (ValueError, OSError, AttributeError):
                last = "unknown"
        return dict(job_id=self.runner.job_id, plan_token=token, cache_files=len(candidates),
                    cache_bytes=sum(c.size for c in candidates), protected_files=retained + len(objects),
                    retained_object_files=len(objects), retained_object_bytes=object_bytes,
                    retained_cache_bytes=retained_bytes + object_bytes,
                    managed_cache_bytes=sum(c.size for c in candidates) + retained_bytes + object_bytes,
                    last_cleanup=last, policy="rebuildable_v1", original_media_preserved=True,
                    outputs_preserved=True, size_kind="logical_bytes")

    def _unlink(self, item: Candidate) -> None:
        parent, basename = os.path.split(item.name)
        with self._directory(parent) as fd:
            current = os.stat(basename, dir_fd=fd, follow_symlinks=False)
            stamp = (item.name, current.st_size, current.st_dev, current.st_ino, current.st_mtime_ns)
            if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1 or stamp != item.stamp()):
                raise StorageError("STORAGE_PLAN_CHANGED", "缓存文件已变化，请重新检查")
            os.unlink(basename, dir_fd=fd)

    def cleanup(self, expected_plan: str) -> dict:
        candidates, retained, retained_bytes = self._scan()
        plan = self._describe(candidates, retained, retained_bytes)
        if expected_plan != plan["plan_token"]:
            raise StorageError("STORAGE_PLAN_CHANGED", "缓存内容已变化，请重新检查并确认")
        journal = dict(version=1, status="in_progress", planned_files=len(candidates),
                       deleted_files=0, deleted_bytes=0, failed_files=0)
        atomic_json(self.path / CLEANUP_JOURNAL, journal)
        deleted, size, failed = 0, 0, 0
        for item in candidates:
            try:
                self._unlink(item)
                deleted += 1
                size += item.size
            except (OSError, StorageError):
                failed = len(candidates) - deleted
                break  # conservative stop; all remaining files are left untouched
        journal.update(status="partial" if failed else "complete", deleted_files=deleted,
                       deleted_bytes=size, failed_files=failed)
        persisted = True
        try:
            atomic_json(self.path / CLEANUP_JOURNAL, journal)
        except OSError:
            # The durable in_progress journal remains. Never claim all-or-nothing.
            persisted = False
        return dict(ok=not failed and persisted, **journal,
                    journal_persisted=persisted, original_media_preserved=True, outputs_preserved=True)

    def delete_record(self) -> dict:
        atomic_json(self.path / RECORD_MARKER, dict(version=1, job_id=self.runner.job_id,
                                                   policy="retain_all_files"))
        return dict(ok=True, record_deleted=True, files_retained=True)
