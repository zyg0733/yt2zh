"""Workspace user glossary and read-only task glossary projection."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import stat

from yt2zh import review, source_review
from yt2zh.generation_identity import file_digest
from yt2zh.task_repository import normalize_task_root
from yt2zh.translation_glossary import GlossaryTerm, canonical_glossary, source_key

FILENAME = ".glossary-library.json"
LOCKNAME = ".glossary-library.lock"
MAX_BYTES = 2 * 1024 * 1024
MAX_ENTRIES = 200
MAX_DISMISSED = 500
_TOKEN = re.compile(r"[0-9a-f]{64}\Z")


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate glossary JSON keys")
        result[key] = value
    return result


def decode_document(payload: bytes):
    if len(payload) > MAX_BYTES:
        raise review.ReviewError("GLOSSARY_INVALID", "术语文件超过大小上限", 413)
    try:
        return json.loads(payload.decode("utf-8"), object_pairs_hook=_pairs)
    except (ValueError, RecursionError) as exc:
        raise review.ReviewError("GLOSSARY_INVALID", "术语文件不是有效的 UTF-8 JSON", 422) from exc


def _document(entries, dismissed) -> dict:
    try:
        terms = canonical_glossary(entries, maximum=MAX_ENTRIES)
        excluded = canonical_glossary(dismissed, maximum=MAX_DISMISSED, unique_source=False)
    except ValueError as exc:
        raise review.ReviewError("GLOSSARY_INVALID", "术语过多、重复或包含无效的原词/译法", 422) from exc
    # A term explicitly adopted as fixed takes precedence over its dismissal.
    accepted = {(source_key(term.en), term.zh) for term in terms}
    return {"version": 1, "entries": [term.model_dump() for term in terms],
            "dismissed": [term.model_dump() for term in excluded
                          if (source_key(term.en), term.zh) not in accepted]}


def portable_document(value) -> dict:
    if (not isinstance(value, dict) or set(value) != {"version", "entries", "dismissed"}
            or type(value["version"]) is not int or value["version"] != 1):
        raise review.ReviewError("GLOSSARY_INVALID", "需要 version=1 的术语库 JSON 文件", 422)
    return _document(value["entries"], value["dismissed"])


class GlossaryLibrary:
    """A single private document per task root, independent of task writers."""

    def __init__(self, root: Path):
        self.root = normalize_task_root(root)
        self.path = self.root / FILENAME

    def _read(self) -> dict:
        # A writer publishes an atomically replaced, fsynced document. Opening
        # the current inode pins a complete revision for each reader.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            descriptor = os.open(self.path, flags)
        except FileNotFoundError:
            return {**_document([], []), "commit": None}
        except OSError as exc:
            raise review.ReviewError("GLOSSARY_STORAGE_ERROR", "术语库文件不可读或不安全") from exc
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_BYTES or info.st_nlink > 1:
                raise review.ReviewError("GLOSSARY_STORAGE_ERROR", "术语库必须是独立、完整的普通文件")
            payload = handle.read(MAX_BYTES + 1)
            after = os.fstat(handle.fileno())
            if len(payload) != info.st_size or after.st_mtime_ns != info.st_mtime_ns:
                raise review.ReviewError("GLOSSARY_CONFLICT", "术语库在读取时发生变化，请刷新")
        try:
            value = decode_document(payload)
            if not isinstance(value, dict):
                raise ValueError("invalid glossary object")
            commit = value.pop("commit", None)
            if not isinstance(commit, str) or not _TOKEN.fullmatch(commit):
                raise ValueError("invalid glossary commit")
            return {**portable_document(value), "commit": commit}
        except (ValueError, review.ReviewError) as exc:
            raise review.ReviewError("GLOSSARY_STORAGE_ERROR", "术语库格式损坏，原文件已保留") from exc

    @staticmethod
    def _view(record: dict) -> dict:
        return {**{key: value for key, value in record.items() if key != "commit"},
                "revision": review.digest(record)}

    def get(self) -> dict:
        return self._view(self._read())

    def export_document(self) -> dict:
        value = self.get()
        return {key: value[key] for key in ("version", "entries", "dismissed")}

    @contextmanager
    def _writer(self):
        import fcntl

        self.root.mkdir(parents=True, exist_ok=True)
        root_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        lock_fd = None
        try:
            lock_fd = os.open(LOCKNAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                              0o600, dir_fd=root_fd)
            held = os.fstat(lock_fd)
            if not stat.S_ISREG(held.st_mode) or held.st_nlink != 1:
                raise review.ReviewError("GLOSSARY_STORAGE_ERROR", "术语库写锁不是独立普通文件")
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise review.ReviewError("GLOSSARY_CONFLICT", "术语库正在保存，请刷新后重试") from None
            yield root_fd, lock_fd
        finally:
            if lock_fd is not None:
                os.close(lock_fd)
            os.close(root_fd)

    def _verify_writer(self, root_fd: int, lock_fd: int) -> None:
        def identity(info):
            return info.st_dev, info.st_ino

        if (identity(self.root.lstat()) != identity(os.fstat(root_fd))
                or identity(os.stat(LOCKNAME, dir_fd=root_fd, follow_symlinks=False)) != identity(os.fstat(lock_fd))):
            raise review.ReviewError("GLOSSARY_STORAGE_ERROR", "术语库目录或写锁已被替换")

    def save(self, expected_revision: str, entries, dismissed) -> dict:
        document = _document(entries, dismissed)
        with self._writer() as (root_fd, lock_fd):
            current = self.get()
            if not isinstance(expected_revision, str) or current["revision"] != expected_revision:
                raise review.ReviewError("GLOSSARY_CONFLICT", "术语库已变化，请刷新后重新确认")
            if all(current[key] == value for key, value in document.items()):
                return current
            record = {**document, "commit": secrets.token_hex(32)}
            self._verify_writer(root_fd, lock_fd)
            review.atomic_json(self.path, record)
            os.fsync(root_fd)
            return self._view(record)

    def check_snapshot(self, revision: str, entries) -> list[GlossaryTerm]:
        """Copy a reviewed subset; later library edits cannot alter the snapshot."""
        current = self.get()
        if not isinstance(revision, str) or current["revision"] != revision:
            raise review.ReviewError("GLOSSARY_CONFLICT", "术语库已变化，请刷新后重新选择")
        try:
            selected = canonical_glossary(entries, maximum=MAX_ENTRIES)
        except ValueError as exc:
            raise review.ReviewError("GLOSSARY_INVALID", "任务术语选择无效", 422) from exc
        available = {(term["en"], term["zh"]) for term in current["entries"]}
        if any((term.en, term.zh) not in available for term in selected):
            raise review.ReviewError("GLOSSARY_INVALID", "只能应用当前术语库中的已选固定词", 422)
        return selected


def _task_bindings(folder: Path) -> dict:
    bindings = {}
    for name in ("03_transcript.json", source_review.NAME, review.TRANSLATION):
        path = review._safe_relative(folder, name)
        try:
            if review._regular(path).st_size > review.MAX_JSON_BYTES:
                raise review.ReviewError("GLOSSARY_TASK_INVALID", "任务文本超过读取上限")
        except FileNotFoundError:
            bindings[name] = None
            continue
        bindings[name] = file_digest(path)
    return bindings


def _candidates(folder: Path, bindings: dict) -> list[dict]:
    if bindings[review.TRANSLATION] is None or bindings["03_transcript.json"] is None:
        return []
    try:
        document = review.load_document(folder)
        terms = document.get("terms", {})
        if terms.get("glossary_origin") != "automatic" or not source_review.translation_matches_source(folder, document):
            return []
        transcript = source_review.load_effective_transcript(folder)
        if len(transcript.segments) != len(document["segments"]):
            return []
        if any(any(getattr(source, key) != translated.get(key) for key in ("id", "text", "start", "end"))
               for source, translated in zip(transcript.segments, document["segments"])):
            return []
        values = terms.get("terms", [])
        if not isinstance(values, list) or len(values) > MAX_ENTRIES:
            return []
        return [item.model_dump() for item in canonical_glossary(values)]
    except (ValueError, review.ReviewError):
        # A bad producer result is not a trustworthy source of suggestions.
        return []


def get_task_glossary(folder: Path, record: dict) -> dict:
    bindings = _task_bindings(folder)
    candidates = _candidates(folder, bindings)
    if bindings != _task_bindings(folder):
        raise review.ReviewError("GLOSSARY_TASK_CONFLICT", "任务文本在读取期间变化，请刷新")
    options = record["options"]
    token = review.digest({"bindings": bindings, "job_id": record["job_id"],
                           "state": record["state"], "options": options})
    return {"version": 1, "job_id": record["job_id"], "token": token,
            "can_edit": record["state"] in {"done", "failed", "canceled", "awaiting_review"},
            "entries": [term.model_dump() for term in canonical_glossary(options.get("manual_glossary") or [])],
            "candidates": candidates}
