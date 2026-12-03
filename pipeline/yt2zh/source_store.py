"""Persistent, content-addressed source media shared by CLI and the desktop app.

Only complete, verified media is published. Network work holds a per-request
lock, never the metadata lock. References are explicit and survive restarts;
unknown/crashed owners remain protected until explicitly released. This store
does not perform eviction, resume partial downloads, or manage model weights.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import base64
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import selectors
import shutil
import stat
import subprocess
import sys
import threading
import time
import unicodedata
from typing import Callable, Iterator
from urllib.parse import parse_qs, urlsplit
import uuid

from yt2zh.errors import JobCanceledError, StageError

SCHEMA_VERSION = 1
_HASH = re.compile(r"^[a-f0-9]{64}$")
_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_MEDIA = {".mp4", ".webm", ".mkv", ".mov", ".avi", ".wav", ".m4a", ".mp3", ".aac", ".flac", ".ogg", ".opus"}
_CHUNK = 1024 * 1024
_UNKNOWN_RESERVE = 256 * 1024 * 1024
COMPATIBLE_VIDEO_FORMAT = "bv*[vcodec^=avc1]+ba[acodec^=mp4a]/b[vcodec^=avc1][acodec^=mp4a]"


def _error(code: str, message: str) -> StageError:
    return StageError(code, message, "download")


def _cancel(is_canceled) -> None:
    if is_canceled is not None and is_canceled():
        raise JobCanceledError()


def _json(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def resolve_sources_root(root: Path | str | None = None) -> Path:
    """Resolve the same persistent root for all entry points, never Caches."""
    configured = root if root is not None else os.environ.get("YT2ZH_SOURCES_ROOT")
    if configured is not None:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            raise _error("SOURCE_ROOT_INVALID", "素材目录必须使用绝对路径")
        return path
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "yt2zh" / "sources"
    data = os.environ.get("XDG_DATA_HOME")
    return (Path(data) if data and Path(data).is_absolute() else Path.home() / ".local" / "share") / "yt2zh" / "sources"


@dataclass(frozen=True)
class SourceConstraints:
    # The bundled runtime and native player both decode H.264/AAC. A generic
    # best-format choice can select AV1 requiring an unavailable hardware or
    # third-party decoder; an explicit policy also gets its own cache key.
    format_selector: str = COMPATIBLE_VIDEO_FORMAT
    require_video: bool = True
    audio_language: str | None = None
    max_height: int | None = None

    def __post_init__(self):
        if not isinstance(self.format_selector, str) or not self.format_selector or len(self.format_selector) > 512 or any(ord(c) < 32 for c in self.format_selector):
            raise _error("SOURCE_CONSTRAINT_INVALID", "下载格式要求无效")
        if type(self.require_video) is not bool:
            raise _error("SOURCE_CONSTRAINT_INVALID", "媒体类型要求无效")
        if self.audio_language is not None and (not isinstance(self.audio_language, str) or not re.fullmatch(r"[A-Za-z0-9-]{2,35}", self.audio_language)):
            raise _error("SOURCE_CONSTRAINT_INVALID", "音轨语言要求无效")
        if self.audio_language is not None:
            object.__setattr__(self, "audio_language", self.audio_language.lower())
        if self.max_height is not None and (type(self.max_height) is not int or not 1 <= self.max_height <= 16384):
            raise _error("SOURCE_CONSTRAINT_INVALID", "视频高度要求无效")


@dataclass(frozen=True)
class FetchedSource:
    path: Path
    metadata: dict | None = None
    tool_version: str = "unknown"


@dataclass(frozen=True)
class SourceAsset:
    content_hash: str
    path: Path
    manifest: dict
    cache_hit: bool
    request_key: str

    @property
    def size_bytes(self) -> int:
        return self.manifest["size_bytes"]


def normalize_source(url: str) -> tuple[dict, str]:
    """Known YouTube aliases share an ID; other URLs keep their exact query."""
    if not isinstance(url, str) or not url or len(url) > 8192 or any(ord(c) < 32 for c in url):
        raise _error("SOURCE_URL_INVALID", "视频地址无效")
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError()
        if parsed.port not in {None, 80, 443}:
            raise ValueError()
    except ValueError:
        raise _error("SOURCE_URL_INVALID", "视频地址无效") from None
    host = parsed.hostname.lower()
    youtube = host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtube-nocookie.com", "www.youtube-nocookie.com", "youtu.be", "www.youtu.be"}
    if not youtube:
        return {"provider": "url", "url": url}, url
    parts = [part for part in parsed.path.split("/") if part]
    video_id = None
    if host in {"youtu.be", "www.youtu.be"} and len(parts) == 1:
        video_id = parts[0]
    elif parsed.path == "/watch":
        ids = parse_qs(parsed.query).get("v", [])
        if len(ids) == 1:
            video_id = ids[0]
    elif len(parts) == 2 and parts[0] in {"shorts", "embed", "live"}:
        video_id = parts[1]
    if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
        raise _error("SOURCE_URL_INVALID", "请使用包含单个视频 ID 的 YouTube 地址")
    return {"provider": "youtube", "video_id": video_id}, "https://www.youtube.com/watch?v=" + video_id


def source_request_key(url: str, constraints: SourceConstraints | None = None) -> str:
    identity, _ = normalize_source(url)
    return hashlib.sha256(_json({"source": identity, "constraints": asdict(constraints or SourceConstraints()), "schema_version": SCHEMA_VERSION})).hexdigest()


class SourceStore:
    def __init__(self, root: Path | str | None = None):
        self._held_locks = threading.local()
        self.root = resolve_sources_root(root)
        self._check_ancestors(self.root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._root_identity = self._signature(self.root)[:2]
        for name in ("content", "staging", "locks"):
            path = self._safe(name)
            path.mkdir(exist_ok=True, mode=0o700)
        with self._metadata_lock():
            index = self._safe("index.json")
            if not index.exists():
                self._write_index({"schema_version": SCHEMA_VERSION, "store_id": uuid.uuid4().hex, "generation": 0, "assets": {}, "requests": {}, "downloads": {}, "counters": {"source_fetches": 0, "fetcher_starts": 0, "cache_hits": 0}})
            else:
                self._read_index()

    @staticmethod
    def _check_ancestors(path: Path) -> None:
        for parent in reversed((path, *path.parents)):
            try:
                info = parent.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise _error("SOURCE_PATH_UNSAFE", "素材路径包含链接或非目录节点")

    @staticmethod
    def _signature(path: Path) -> tuple:
        info = path.lstat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def _safe(self, relative: str) -> Path:
        parts = Path(relative).parts
        if not parts or Path(relative).is_absolute() or any(part in {".", ".."} for part in parts):
            raise _error("SOURCE_PATH_UNSAFE", "素材路径不在管理目录内")
        self._check_ancestors(self.root)
        if hasattr(self, "_root_identity") and self._signature(self.root)[:2] != self._root_identity:
            raise _error("SOURCE_PATH_UNSAFE", "素材目录已被替换")
        path = self.root
        for index, part in enumerate(parts):
            path = path / part
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or (index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode)):
                raise _error("SOURCE_PATH_UNSAFE", "素材路径包含链接或非目录节点")
        return path

    def _open_directory(self, relative: str = "") -> int:
        """Walk with directory descriptors so a replaced parent is not followed."""
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        self._safe(relative or "locks")
        fd = os.open(self.root, flags)
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != self._root_identity:
                raise _error("SOURCE_PATH_UNSAFE", "素材根目录已被替换")
            for part in Path(relative).parts if relative else ():
                next_fd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _open_file(self, relative: str, flags: int, mode=0o600) -> int:
        self._assert_locks_current()
        path = self._safe(relative)
        parent = Path(relative).parent.as_posix()
        fd = self._open_directory("" if parent == "." else parent)
        try:
            opened = os.open(path.name, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, mode, dir_fd=fd)
            try:
                info = os.fstat(opened)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise _error("SOURCE_PATH_UNSAFE", "素材文件必须是独立普通文件")
                return opened
            except BaseException:
                os.close(opened)
                raise
        finally:
            os.close(fd)

    def _unlink_managed(self, relative: str) -> None:
        self._assert_locks_current()
        path = self._safe(relative)
        parent = Path(relative).parent.as_posix()
        fd = self._open_directory("" if parent == "." else parent)
        try:
            os.unlink(path.name, dir_fd=fd)
        finally:
            os.close(fd)

    def _rename_managed(self, source: str, destination: str, *, replace=False) -> None:
        self._assert_locks_current()
        source_path, destination_path = self._safe(source), self._safe(destination)
        source_parent, destination_parent = Path(source).parent.as_posix(), Path(destination).parent.as_posix()
        source_fd = self._open_directory("" if source_parent == "." else source_parent)
        destination_fd = None
        try:
            destination_fd = self._open_directory("" if destination_parent == "." else destination_parent)
            rename = os.replace if replace else os.rename
            rename(source_path.name, destination_path.name, src_dir_fd=source_fd, dst_dir_fd=destination_fd)
        finally:
            os.close(source_fd)
            if destination_fd is not None:
                os.close(destination_fd)

    def _remove_staging(self, name: str, expected_identity: tuple[int, int]) -> None:
        """Delete only our completed directory through the opened safe parent."""
        self._assert_locks_current()
        if not re.fullmatch(r"[a-f0-9]{32}", name):
            raise _error("SOURCE_PATH_UNSAFE", "下载暂存目录标识无效")
        parent_fd = self._open_directory("staging")
        try:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != expected_identity:
                raise _error("SOURCE_PATH_UNSAFE", "下载暂存目录已被替换，保留现场")
            shutil.rmtree(name, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)

    def _assert_lock_current(self, relative: str, fd: int) -> None:
        path = self._safe(relative)  # Rechecks root identity and all parents.
        try:
            held, published = os.fstat(fd), path.lstat()
        except OSError:
            raise _error("SOURCE_PATH_UNSAFE", "素材锁已不可用，拒绝继续写入") from None
        if (not stat.S_ISREG(held.st_mode) or not stat.S_ISREG(published.st_mode)
                or held.st_nlink != 1 or published.st_nlink != 1
                or (held.st_dev, held.st_ino) != (published.st_dev, published.st_ino)):
            raise _error("SOURCE_PATH_UNSAFE", "素材锁已被替换，拒绝继续写入")

    def _assert_locks_current(self) -> None:
        for relative, fd in getattr(self._held_locks, "stack", ()):
            self._assert_lock_current(relative, fd)

    @contextmanager
    def _lock(self, relative: str, is_canceled=None, on_wait=None):
        self._safe(relative)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = self._open_file(relative, flags)
        notified_wait = False
        try:
            while True:
                self._assert_lock_current(relative, fd)
                _cancel(is_canceled)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not notified_wait and on_wait is not None:
                        on_wait()
                        notified_wait = True
                    time.sleep(0.025)
            self._assert_lock_current(relative, fd)
            _cancel(is_canceled)
            stack = getattr(self._held_locks, "stack", [])
            self._held_locks.stack = stack
            stack.append((relative, fd))
            try:
                yield
            finally:
                stack.pop()
        finally:
            os.close(fd)

    def _metadata_lock(self, is_canceled=None):
        return self._lock("locks/metadata.lock", is_canceled)

    def _read_json(self, relative: str) -> dict:
        path = self._safe(relative)
        try:
            fd = self._open_file(relative, os.O_RDONLY)
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode) or os.fstat(handle.fileno()).st_size > 8 * 1024 * 1024:
                    raise ValueError()
                value = json.load(handle)
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except (OSError, ValueError, UnicodeError):
            raise _error("SOURCE_CACHE_INVALID", "素材清单缺失或无效，未使用缓存") from None

    def _read_index(self) -> dict:
        index = self._read_json("index.json")
        if index.get("schema_version") != SCHEMA_VERSION or not isinstance(index.get("store_id"), str) or type(index.get("generation")) is not int or any(not isinstance(index.get(key), dict) for key in ("assets", "requests", "downloads", "counters")):
            raise _error("SOURCE_CACHE_INVALID", "素材索引版本或内容无效")
        for key, entry in index["assets"].items():
            if not _HASH.fullmatch(key) or not isinstance(entry, dict) or type(entry.get("size_bytes")) is not int or entry["size_bytes"] <= 0 or type(entry.get("pinned")) is not bool or any(not isinstance(entry.get(field), dict) for field in ("references", "leases")) or not isinstance(entry.get("filename"), str) or entry["filename"] != "source" + Path(entry["filename"]).suffix or Path(entry["filename"]).suffix not in _MEDIA or not isinstance(entry.get("manifest_hash"), str) or not _HASH.fullmatch(entry["manifest_hash"]):
                raise _error("SOURCE_CACHE_INVALID", "素材索引内容或保护记录无效")
        if any(not _HASH.fullmatch(key) or not isinstance(value, str) or not _HASH.fullmatch(value) for key, value in index["requests"].items()) or any(type(index["counters"].get(key)) is not int or index["counters"][key] < 0 for key in ("source_fetches", "fetcher_starts", "cache_hits")):
            raise _error("SOURCE_CACHE_INVALID", "素材索引引用或计数无效")
        return index

    def _atomic_json(self, relative: str, value: dict) -> None:
        self._assert_locks_current()
        path = self._safe(relative)
        temporary = self._safe(relative + "." + uuid.uuid4().hex + ".tmp")
        try:
            fd = self._open_file(str(temporary.relative_to(self.root)), os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            with os.fdopen(fd, "wb") as handle:
                handle.write(_json(value))
                handle.flush()
                os.fsync(handle.fileno())
            self._safe(relative)
            self._rename_managed(str(temporary.relative_to(self.root)), relative, replace=True)
            parent = Path(relative).parent.as_posix()
            directory_fd = self._open_directory("" if parent == "." else parent)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if temporary.exists():
                self._unlink_managed(str(temporary.relative_to(self.root)))

    def _write_index(self, index: dict) -> None:
        self._atomic_json("index.json", index)

    def _commit(self, index: dict) -> None:
        self._assert_locks_current()
        index["generation"] += 1
        self._write_index(index)

    def _hash_file(self, path: Path, is_canceled=None) -> str:
        if path.is_symlink():
            raise _error("SOURCE_PATH_UNSAFE", "素材文件不能是符号链接")
        before = self._signature(path)
        digest = hashlib.sha256()
        fd = self._open_file(path.relative_to(self.root).as_posix(), os.O_RDONLY)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode) or os.fstat(handle.fileno()).st_nlink != 1:
                raise _error("SOURCE_PATH_UNSAFE", "素材文件必须是普通文件")
            while True:
                _cancel(is_canceled)
                chunk = handle.read(_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
        if self._signature(path) != before:
            raise _error("SOURCE_INPUT_CHANGED", "素材在校验期间发生变化")
        return digest.hexdigest()

    def _sync(self, path: Path, *, directory=False) -> None:
        relative = str(path.relative_to(self.root))
        fd = self._open_directory(relative) if directory else self._open_file(relative, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _asset(self, content_hash: str, *, cache_hit=True, request_key="") -> SourceAsset:
        if not isinstance(content_hash, str) or not _HASH.fullmatch(content_hash):
            raise _error("SOURCE_ID_INVALID", "素材 ID 无效")
        manifest = self._read_json(f"content/{content_hash}/manifest.json")
        entry = self._read_index()["assets"].get(content_hash)
        if not isinstance(entry, dict) or hashlib.sha256(_json(manifest)).hexdigest() != entry["manifest_hash"]:
            raise _error("SOURCE_CACHE_INVALID", "素材完成清单与索引不一致")
        filename = manifest.get("filename")
        if manifest.get("schema_version") != SCHEMA_VERSION or manifest.get("complete") is not True or manifest.get("content_hash") != content_hash or type(manifest.get("size_bytes")) is not int or manifest["size_bytes"] <= 0 or not isinstance(filename, str) or filename != "source" + Path(filename).suffix or Path(filename).suffix not in _MEDIA or not isinstance(manifest.get("media"), dict):
            raise _error("SOURCE_CACHE_INVALID", "素材完成清单无效，未使用缓存")
        return SourceAsset(content_hash, self._safe(f"content/{content_hash}/{filename}"), manifest, cache_hit, request_key or manifest.get("request_key", ""))

    def _verify(self, asset: SourceAsset, constraints: SourceConstraints, is_canceled=None) -> None:
        try:
            info = asset.path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != asset.size_bytes or self._hash_file(asset.path, is_canceled) != asset.content_hash:
                raise ValueError()
            self._validate_media(asset.manifest["media"], constraints)
            # Existing complete bytes are still reusable without a website
            # request, but metadata alone cannot certify decoder availability.
            # New acquisitions record this bounded sample in their manifest.
            decode_validation = asset.manifest["media"].get("decode_validation")
            expected_decode = {"version": 1, "audio_sample_seconds": 0.25,
                               "video_frames": int(asset.manifest["media"].get("has_video") is True),
                               "scope": "sampled_decode_not_full_media"}
            if decode_validation != expected_decode:
                self._decode_smoke(asset.path, asset.manifest["media"].get("has_video") is True, is_canceled)
        except (OSError, ValueError, TypeError):
            raise _error("SOURCE_CACHE_INVALID", "已保存素材缺失或校验失败，未访问网站") from None

    @staticmethod
    def _validate_media(media: dict, constraints: SourceConstraints) -> None:
        duration = media.get("duration_seconds")
        if type(duration) not in {int, float} or not math.isfinite(duration) or duration <= 0 or media.get("has_audio") is not True or (constraints.require_video and media.get("has_video") is not True):
            raise _error("SOURCE_FORMAT_MISMATCH", "下载素材时长或音视频轨不符合要求")
        if constraints.audio_language and media.get("audio_language") != constraints.audio_language:
            raise _error("SOURCE_FORMAT_MISMATCH", "下载音轨语言未能核实或不符合要求")
        if constraints.max_height and (type(media.get("height")) is not int or not 0 < media["height"] <= constraints.max_height):
            raise _error("SOURCE_FORMAT_MISMATCH", "下载视频高度未能核实或不符合要求")

    @staticmethod
    def _decode_smoke(path: Path, has_video: bool, is_canceled=None) -> dict:
        """Decode short PCM and one picture; this is not a full-media quality gate."""
        from yt2zh import media_inspection
        _cancel(is_canceled)
        executable = shutil.which("ffmpeg")
        if executable is None:
            raise _error("SOURCE_DECODE_UNAVAILABLE", "缺少素材解码工具，不能确认素材可用于配音")
        initial = path.lstat()
        if not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1:
            raise _error("SOURCE_PATH_UNSAFE", "素材解码输入包含链接或不是受管普通文件")
        before = SourceStore._signature(path)
        checks = [("audio", ["-map", "0:a:0", "-t", "0.25", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1"])]
        if has_video:
            checks.append(("video", ["-map", "0:v:0", "-frames:v", "1", "-vf", "scale=1:1", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]))
        for kind, output in checks:
            _cancel(is_canceled)
            command = [executable, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-max_alloc", "67108864",
                       "-protocol_whitelist", "file", "-format_whitelist", media_inspection.LOCAL_FORMATS,
                       "-threads", "1", "-i", str(path), *output]
            process = None
            input_fd = None
            buffers = {"stdout": bytearray(), "stderr": bytearray()}
            deadline = time.monotonic() + 20
            try:
                # Decode the same opened regular file that was inspected.
                # An alias swapped between metadata and process start must
                # never redirect FFmpeg toward an outside input or a FIFO.
                input_fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                opened = os.fstat(input_fd)
                if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                        or (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != before):
                    raise _error("SOURCE_INPUT_CHANGED", "素材在解码检查前发生变化")
                command[command.index("-i") + 1] = f"/dev/fd/{input_fd}"
                environment = dict(os.environ)
                environment.pop("FFREPORT", None)
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           env=environment, pass_fds=(input_fd,), start_new_session=(os.name == "posix"))
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ, "stdout")
                    selector.register(process.stderr, selectors.EVENT_READ, "stderr")
                    while selector.get_map() or process.poll() is None:
                        _cancel(is_canceled)
                        if time.monotonic() >= deadline:
                            raise _error("SOURCE_DECODE_TIMEOUT", "素材解码检查超时，完整素材尚未发布")
                        for key, _ in selector.select(timeout=0.05):
                            name = key.data
                            limit = 32768 if name == "stdout" else 8192
                            data = os.read(key.fileobj.fileno(), min(65536, limit - len(buffers[name]) + 1))
                            if not data:
                                selector.unregister(key.fileobj)
                            elif len(buffers[name]) + len(data) > limit:
                                raise _error("SOURCE_DECODE_OUTPUT_LIMIT", "素材解码响应超过安全检查大小")
                            else:
                                buffers[name].extend(data)
                _cancel(is_canceled)
                size = len(buffers["stdout"])
                valid_sample = size == 3 if kind == "video" else size >= 2 and size % 2 == 0
                if process.wait() != 0 or buffers["stderr"].strip() or not valid_sample:
                    raise _error("SOURCE_DECODE_FAILED", "素材音视频轨无法解码，完整素材尚未发布")
            except OSError:
                raise _error("SOURCE_DECODE_FAILED", "无法启动或读取素材解码检查") from None
            finally:
                if process is not None:
                    media_inspection._stop_process(process)
                    if process.stdout is not None: process.stdout.close()
                    if process.stderr is not None: process.stderr.close()
                if input_fd is not None: os.close(input_fd)
        if SourceStore._signature(path) != before:
            raise _error("SOURCE_INPUT_CHANGED", "素材在解码检查期间发生变化")
        return {"version": 1, "audio_sample_seconds": 0.25, "video_frames": int(has_video),
                "scope": "sampled_decode_not_full_media"}

    @staticmethod
    def _default_validator(path: Path, constraints: SourceConstraints, is_canceled=None) -> dict:
        from yt2zh import media_inspection
        from yt2zh.media_inspection import inspect_local_media, require_disk_space
        result = inspect_local_media(str(path), "mp4", path.parent, is_canceled)
        require_disk_space(result)
        payload = media_inspection._wave_metadata(path, is_canceled)
        if payload is None:
            payload = media_inspection.probe_metadata(path, is_canceled)
        media = {key: result[key] for key in ("duration_seconds", "has_audio", "has_video")}
        media["container"] = payload.get("format", {}).get("format_name", path.suffix.lower().lstrip("."))
        media["streams"] = payload.get("streams", [])
        audio = [stream for stream in media["streams"] if stream.get("codec_type") == "audio"]
        video = [stream for stream in media["streams"] if stream.get("codec_type") == "video" and stream.get("disposition", {}).get("attached_pic", 0) in {0, "0"}]
        if audio:
            media["audio_language"] = audio[0].get("tags", {}).get("language")
        if video:
            media["height"] = video[0].get("height")
        media["decode_validation"] = SourceStore._decode_smoke(path, bool(video), is_canceled)
        return media

    def capacity(self, *, size_bytes: int | None = None, duration_seconds: float | None = None, job_root: Path | None = None) -> dict:
        """Count staging/source, a task copy, PCM, synthesis and final output."""
        if size_bytes is not None and (type(size_bytes) is not int or size_bytes < 0):
            raise _error("SOURCE_CONSTRAINT_INVALID", "素材大小估计无效")
        if duration_seconds is not None and (type(duration_seconds) not in {int, float} or not math.isfinite(duration_seconds) or duration_seconds <= 0):
            raise _error("SOURCE_CONSTRAINT_INVALID", "素材时长估计无效")
        pcm = math.ceil((duration_seconds or 0) * 32000)
        source = size_bytes if size_bytes is not None else _UNKNOWN_RESERVE
        task = source * 2 + pcm * 9 + 4096
        budget = {"source_bytes": source, "task_bytes": task, "known_size": size_bytes is not None}
        paths = [(self.root, source)]
        if job_root is not None:
            paths.append((Path(job_root), task))
        filesystems = {}
        for path, required in paths:
            existing = path
            while not existing.exists() and existing.parent != existing:
                existing = existing.parent
            try:
                device, free = existing.stat().st_dev, shutil.disk_usage(existing).free
            except OSError:
                budget["status"] = "unknown"
                continue
            previous = filesystems.get(device, (free, 0))
            filesystems[device] = (min(free, previous[0]), previous[1] + required)
        if any(free < required for free, required in filesystems.values()):
            raise _error("MEDIA_DISK_INSUFFICIENT", "剩余空间不足以保存完整素材、任务副本与音视频产物")
        budget.setdefault("status", "sufficient")
        return budget

    @contextmanager
    def lease(self, content_hash: str, *, purpose: str = "read", is_canceled=None) -> Iterator[SourceAsset]:
        if not isinstance(purpose, str) or not purpose or len(purpose) > 64:
            raise _error("SOURCE_LEASE_INVALID", "素材占用类型无效")
        token = uuid.uuid4().hex
        with self._metadata_lock(is_canceled):
            index = self._read_index()
            entry = index["assets"].get(content_hash)
            if not isinstance(entry, dict):
                raise _error("SOURCE_NOT_FOUND", "素材不存在")
            asset = self._asset(content_hash)
            entry.setdefault("leases", {})[token] = {"pid": os.getpid(), "purpose": purpose, "created_at": time.time()}
            self._commit(index)
        try:
            yield asset
        finally:
            with self._metadata_lock():
                index = self._read_index()
                entry = index["assets"].get(content_hash)
                if isinstance(entry, dict) and token in entry.get("leases", {}):
                    del entry["leases"][token]
                    self._commit(index)

    def acquire(self, url: str, *, fetcher: Callable, constraints: SourceConstraints | None = None, validator: Callable | None = None, refresh: bool = False, is_canceled=None, on_progress: Callable[[str], None] | None = None) -> SourceAsset:
        constraints = constraints or SourceConstraints()
        if not isinstance(constraints, SourceConstraints) or type(refresh) is not bool:
            raise _error("SOURCE_CONSTRAINT_INVALID", "素材请求配置无效")
        identity, canonical = normalize_source(url)
        key = source_request_key(url, constraints)
        def report(message):
            if on_progress is not None:
                on_progress(message)
        # Observers run outside the short metadata lock, including while the
        # same-source download lock may belong to a different task.
        report("正在检查本地素材缓存")
        with self._lock(f"locks/{key}.lock", is_canceled, on_wait=lambda: report("另一个任务正在获取同一素材，正在等待复用")):
            with self._metadata_lock(is_canceled):
                index = self._read_index()
                current = index["requests"].get(key)
            if current and not refresh:
                with self.lease(current, purpose="verify", is_canceled=is_canceled) as asset:
                    report("发现本地素材缓存，正在校验完整性")
                    self._verify(asset, constraints, is_canceled)
                    with self._metadata_lock(is_canceled):
                        index = self._read_index()
                        index["assets"][current]["last_used"] = time.time()
                        index["counters"]["cache_hits"] += 1
                        self._commit(index)
                    report("本地素材缓存校验通过，无需重新下载")
                    return SourceAsset(current, asset.path, asset.manifest, True, key)
            self.capacity()
            staging_name = uuid.uuid4().hex
            staging = self._safe(f"staging/{staging_name}")
            staging.mkdir(mode=0o700)
            staging_identity = self._signature(staging)[:2]
            self._atomic_json(f"staging/{staging_name}/owner.json", {"pid": os.getpid(), "request_key": key, "state": "fetching", "created_at": time.time()})
            with self._metadata_lock(is_canceled):
                index = self._read_index()
                index["downloads"][key] = {"pid": os.getpid(), "staging": staging_name, "previous_content_hash": current}
                index["counters"]["fetcher_starts"] += 1
                self._commit(index)
            try:
                _cancel(is_canceled)
                report("正在读取网站信息并准备下载，尚未收到传输数据")
                fetched = fetcher(staging, canonical, constraints, is_canceled)
                if isinstance(fetched, Path):
                    fetched = FetchedSource(fetched)
                if not isinstance(fetched, FetchedSource):
                    raise _error("SOURCE_DOWNLOAD_INVALID", "下载器没有返回完整素材")
                path = Path(fetched.path)
                try:
                    relative = path.relative_to(staging)
                except ValueError:
                    raise _error("SOURCE_PATH_UNSAFE", "下载器返回了暂存目录外的文件") from None
                path = self._safe(f"staging/{staging_name}/{relative.as_posix()}")
                if path.suffix.lower() not in _MEDIA or not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_size <= 0:
                    raise _error("SOURCE_DOWNLOAD_INVALID", "下载器未产出完整媒体文件")
                report("媒体已下载，正在检查音视频轨及解码")
                media = (validator or self._default_validator)(path, constraints, is_canceled)
                if not isinstance(media, dict):
                    raise _error("SOURCE_DOWNLOAD_INVALID", "下载媒体检查结果无效")
                self._validate_media(media, constraints)
                report("媒体检查通过，正在校验文件完整性")
                content_hash = self._hash_file(path, is_canceled)
                size = path.stat().st_size
                self.capacity(size_bytes=size, duration_seconds=media["duration_seconds"])
                manifest = {"schema_version": SCHEMA_VERSION, "complete": True, "content_hash": content_hash, "size_bytes": size, "filename": "source" + path.suffix.lower(), "source": identity, "canonical_url": canonical, "request_key": key, "constraints": asdict(constraints), "media": media, "metadata": fetched.metadata or {}, "tool_version": fetched.tool_version, "created_at": time.time()}
                report("文件完整性检查通过，正在保存可复用素材")
                # Publishing never replaces existing content, even for refresh.
                with self._metadata_lock(is_canceled):
                    index = self._read_index()
                    exists = content_hash in index["assets"]
                if exists:
                    with self.lease(content_hash, purpose="publish", is_canceled=is_canceled) as asset:
                        self._verify(asset, constraints, is_canceled)
                        with self._metadata_lock(is_canceled):
                            index = self._read_index()
                            index["requests"][key] = content_hash
                            index["counters"]["source_fetches"] += 1
                            self._commit(index)
                        result = SourceAsset(content_hash, asset.path, asset.manifest, False, key)
                else:
                    completed = self._safe(f"staging/{staging_name}/completed")
                    completed.mkdir(mode=0o700)
                    self._rename_managed(str(path.relative_to(self.root)), str((completed / manifest["filename"]).relative_to(self.root)), replace=True)
                    self._sync(completed / manifest["filename"])
                    self._atomic_json(f"staging/{staging_name}/completed/manifest.json", manifest)
                    self._sync(completed, directory=True)
                    _cancel(is_canceled)
                    with self._metadata_lock(is_canceled):
                        index = self._read_index()
                        final = self._safe(f"content/{content_hash}")
                        raced = content_hash in index["assets"]
                        if final.exists() and not raced:
                            raise _error("SOURCE_CACHE_COLLISION", "已有同内容素材未登记，保留现场并拒绝覆盖")
                        if not raced:
                            self._rename_managed(str(completed.relative_to(self.root)), str(final.relative_to(self.root)))
                            self._sync(final.parent, directory=True)
                            index["assets"][content_hash] = {"size_bytes": size, "filename": manifest["filename"], "manifest_hash": hashlib.sha256(_json(manifest)).hexdigest(), "last_used": time.time(), "pinned": False, "references": {}, "leases": {}}
                            index["requests"][key] = content_hash
                            index["counters"]["source_fetches"] += 1
                            self._commit(index)
                            result = self._asset(content_hash, cache_hit=False, request_key=key)
                    if raced:
                        with self.lease(content_hash, purpose="publish", is_canceled=is_canceled) as asset:
                            self._verify(asset, constraints, is_canceled)
                            with self._metadata_lock(is_canceled):
                                index = self._read_index()
                                index["requests"][key] = content_hash
                                index["counters"]["source_fetches"] += 1
                                self._commit(index)
                            result = SourceAsset(content_hash, asset.path, asset.manifest, False, key)
                self._atomic_json(f"staging/{staging_name}/owner.json", {"pid": os.getpid(), "request_key": key, "state": "complete", "content_hash": content_hash})
                # Only our own successful staging tree is disposable. Failure
                # trees remain for diagnostics and are never cleanup candidates.
                self._remove_staging(staging_name, staging_identity)
                return result
            except BaseException:
                try:
                    if self._signature(staging)[:2] == staging_identity and stat.S_ISDIR(staging.lstat().st_mode):
                        self._atomic_json(f"staging/{staging_name}/owner.json", {"pid": os.getpid(), "request_key": key, "state": "failed", "created_at": time.time()})
                except (OSError, StageError):
                    pass
                raise
            finally:
                with self._metadata_lock():
                    index = self._read_index()
                    if index["downloads"].get(key, {}).get("staging") == staging_name:
                        del index["downloads"][key]
                        self._commit(index)

    def materialize(self, asset: SourceAsset, destination: Path | str, *, reference_id: str, owner_path: Path | str | None = None, is_canceled=None) -> Path:
        """Copy, never hard-link, under a read lease; bind a durable job ref."""
        if not isinstance(reference_id, str) or not reference_id or len(reference_id) > 512 or any(ord(c) < 32 for c in reference_id):
            raise _error("SOURCE_REFERENCE_INVALID", "素材引用 ID 无效")
        destination = Path(destination)
        if not destination.is_absolute():
            raise _error("SOURCE_PATH_UNSAFE", "任务素材目标必须使用绝对路径")
        self._check_ancestors(destination.parent)
        if destination.is_symlink() or self.root == destination or self.root in destination.parents:
            raise _error("SOURCE_PATH_UNSAFE", "任务副本不能覆盖素材目录或链接")
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.parent / ("." + destination.name + "." + uuid.uuid4().hex + ".tmp")
        with self.lease(asset.content_hash, purpose="materialize", is_canceled=is_canceled) as current:
            constraints = SourceConstraints(**current.manifest["constraints"])
            self._validate_media(current.manifest["media"], constraints)
            self.capacity(size_bytes=current.size_bytes, duration_seconds=current.manifest["media"]["duration_seconds"], job_root=destination.parent)
            # Record protection before the copy. Failure conservatively leaves
            # the reference; recoverable task retirement retains it. Only an explicit
            # permanent reference release may detach it from source protection.
            with self._metadata_lock(is_canceled):
                index = self._read_index()
                index["assets"][asset.content_hash]["references"][reference_id] = {"owner_path": str(owner_path) if owner_path is not None else str(destination.parent), "created_at": time.time()}
                self._commit(index)
            try:
                digest = hashlib.sha256()
                before = self._signature(current.path)
                source_fd = self._open_file(current.path.relative_to(self.root).as_posix(), os.O_RDONLY)
                with os.fdopen(source_fd, "rb") as src, temporary.open("xb") as dst:
                    info = os.fstat(src.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != current.size_bytes:
                        raise _error("SOURCE_CACHE_INVALID", "保存素材不再是完整的独立文件")
                    while True:
                        _cancel(is_canceled)
                        chunk = src.read(_CHUNK)
                        if not chunk:
                            break
                        if shutil.disk_usage(destination.parent).free < len(chunk):
                            raise _error("MEDIA_DISK_INSUFFICIENT", "复制完整素材时剩余空间不足")
                        dst.write(chunk)
                        digest.update(chunk)
                    dst.flush()
                    os.fsync(dst.fileno())
                if digest.hexdigest() != current.content_hash or self._signature(current.path) != before:
                    raise _error("SOURCE_INPUT_CHANGED", "素材在复制期间发生变化")
                _cancel(is_canceled)
                self._check_ancestors(destination.parent)
                if destination.is_symlink():
                    raise _error("SOURCE_PATH_UNSAFE", "任务素材目标变成了链接")
                os.replace(temporary, destination)
                return destination
            finally:
                if temporary.exists():
                    temporary.unlink()

    def release_reference(self, content_hash: str, reference_id: str) -> None:
        with self._metadata_lock():
            index = self._read_index()
            entry = index["assets"].get(content_hash)
            if not isinstance(entry, dict):
                raise _error("SOURCE_NOT_FOUND", "素材不存在")
            if reference_id in entry.get("references", {}):
                del entry["references"][reference_id]
                self._commit(index)

    def _pin(self, content_hash: str, value: bool) -> None:
        with self._metadata_lock():
            index = self._read_index()
            entry = index["assets"].get(content_hash)
            if not isinstance(entry, dict):
                raise _error("SOURCE_NOT_FOUND", "素材不存在")
            if entry.get("pinned") is not value:
                entry["pinned"] = value
                self._commit(index)

    def pin(self, content_hash: str) -> None:
        self._pin(content_hash, True)

    def unpin(self, content_hash: str) -> None:
        self._pin(content_hash, False)

    def list(self) -> list[dict]:
        with self._metadata_lock():
            index = self._read_index()
            result = []
            for key, value in sorted(index["assets"].items()):
                item = {"content_hash": key, **value}
                try:
                    asset = self._asset(key)
                    item.update(source=asset.manifest["source"], metadata=asset.manifest["metadata"], media=asset.manifest["media"], complete=asset.path.exists())
                except StageError:
                    item.update(complete=False, integrity="not_verified")
                result.append(item)
            return result

    def status(self) -> dict:
        with self._metadata_lock():
            index = self._read_index()
            return {"schema_version": SCHEMA_VERSION, "root": str(self.root), "asset_count": len(index["assets"]), "size_bytes": sum(item["size_bytes"] for item in index["assets"].values()), "downloads": index["downloads"], "counters": index["counters"], "count_scope": "complete_source_acquisitions_not_http_requests"}

    def _plan(self, index: dict) -> dict:
        candidates, protected = [], []
        downloading = {item.get("previous_content_hash") for item in index["downloads"].values()}
        for key, entry in sorted(index["assets"].items()):
            reasons = []
            if entry.get("pinned"):
                reasons.append("pinned")
            if entry.get("references"):
                reasons.append("referenced")
            if entry.get("leases"):
                reasons.append("leased")
            if key in downloading:
                reasons.append("download_in_progress_or_owner_unknown")
            item = {"content_hash": key, "size_bytes": entry["size_bytes"]}
            if reasons:
                protected.append({**item, "reasons": reasons})
            else:
                directory = self._safe(f"content/{key}")
                snapshot = []
                if directory.exists():
                    if not stat.S_ISDIR(directory.lstat().st_mode):
                        raise _error("SOURCE_PATH_UNSAFE", "素材节点不是目录，拒绝清理")
                    allowed = {"manifest.json", entry["filename"]}
                    for path in sorted(directory.iterdir()):
                        self._safe(str(path.relative_to(self.root)))
                        if path.name not in allowed or not stat.S_ISREG(path.lstat().st_mode):
                            raise _error("SOURCE_PATH_UNSAFE", "素材目录包含非白名单文件，拒绝清理")
                        snapshot.append([path.name, list(self._signature(path))])
                candidates.append({**item, "snapshot": snapshot})
        return {"store_id": index["store_id"], "generation": index["generation"], "candidates": candidates, "protected": protected}

    def cleanup_preview(self) -> dict:
        with self._metadata_lock():
            plan = self._plan(self._read_index())
        payload = _json(plan)
        token = base64.urlsafe_b64encode(payload).decode("ascii") + "." + hashlib.sha256(payload).hexdigest()
        return {**plan, "token": token, "total_bytes": sum(item["size_bytes"] for item in plan["candidates"])}

    def cleanup_execute(self, token: str) -> dict:
        try:
            if not isinstance(token, str) or len(token) > 16 * 1024 * 1024:
                raise ValueError()
            encoded, digest = token.split(".")
            payload = base64.b64decode(encoded, altchars=b"-_", validate=True)
            if hashlib.sha256(payload).hexdigest() != digest:
                raise ValueError()
            requested = json.loads(payload)
        except (ValueError, UnicodeError):
            raise _error("SOURCE_CLEANUP_TOKEN_INVALID", "清理预览 token 无效") from None
        removed, failures, freed = [], [], 0
        with self._metadata_lock():
            index = self._read_index()
            plan = self._plan(index)
            if requested != plan:
                raise _error("SOURCE_CLEANUP_STALE", "素材引用或文件已变化，请重新预览清理")
            for candidate in plan["candidates"]:
                key = candidate["content_hash"]
                directory = self._safe(f"content/{key}")
                try:
                    # The entire candidate whitelist was checked before any
                    # deletion. Never traverse arbitrary trees or links.
                    for filename, _ in candidate["snapshot"]:
                        self._unlink_managed(f"content/{key}/{filename}")
                    if directory.exists():
                        content_fd = self._open_directory("content")
                        try:
                            os.rmdir(key, dir_fd=content_fd)
                        finally:
                            os.close(content_fd)
                    del index["assets"][key]
                    index["requests"] = {request: value for request, value in index["requests"].items() if value != key}
                    removed.append(key)
                    freed += candidate["size_bytes"]
                except OSError:
                    failures.append({"content_hash": key, "code": "SOURCE_CLEANUP_FAILED"})
            if removed or failures:
                self._commit(index)
        return {"removed": removed, "failures": failures, "freed_bytes": freed, "partial_failure": bool(failures)}


class _SourceReadView(SourceStore):
    """Existing FD/path validation, without store initialization or lock writes."""

    def __init__(self, root: Path):
        self.root = root
        self._held_locks = threading.local()
        self._check_ancestors(root)
        self._root_identity = self._signature(root)[:2]

    def _lock(self, *args, **kwargs):
        raise _error("SOURCE_READ_ONLY", "素材总览不能取得写入锁")

    def _atomic_json(self, *args, **kwargs):
        raise _error("SOURCE_READ_ONLY", "素材总览不能写入素材索引")


def source_overview(root: Path | str | None = None) -> dict:
    """One bounded, owner-free metadata snapshot. No media hashing or repair.

    The candidate size is media logical bytes, never physical free space or a
    cleanup authorization. Unknown leases/references remain protection. Index
    and path stamps are rechecked, without creating even a metadata lock file.
    """
    root = resolve_sources_root(root)
    SourceStore._check_ancestors(root)
    response = {"schema_version": 1, "root": str(root), "available": False,
                "generation": None, "size_kind": "logical_bytes", "total_bytes": 0,
                "reclaimable_bytes": 0, "physical_reclaimable_bytes": None, "assets": []}
    if not root.exists():
        return response
    view = _SourceReadView(root)
    stamps = {}

    def current_stamp(relative):
        view._safe(relative)
        path = Path(relative)
        parent = view._open_directory("" if path.parent == Path(".") else path.parent.as_posix())
        try:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            return info, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        finally:
            os.close(parent)

    def stamp(relative):
        info, value = current_stamp(relative)
        stamps[relative] = value
        return info

    try:
        stamp("index.json")
    except OSError:
        raise _error("SOURCE_CACHE_INVALID", "素材索引缺失或不可读，未初始化素材库") from None
    index = view._read_index()
    if (len(index["assets"]) > 50000 or not 0 <= index["generation"] <= 2**63 - 1
            or any(entry["size_bytes"] > 2**63 - 1 for entry in index["assets"].values())
            or sum(entry["size_bytes"] for entry in index["assets"].values()) > 2**63 - 1):
        raise _error("SOURCE_OVERVIEW_LIMIT", "素材数量或大小超出总览范围")
    downloading = set()
    unknown_download = False
    for download in index["downloads"].values():
        if not isinstance(download, dict) or "previous_content_hash" not in download:
            unknown_download = True
            continue
        previous = download["previous_content_hash"]
        if previous is None:  # A new acquisition has no previous managed asset.
            continue
        if isinstance(previous, str) and _HASH.fullmatch(previous):
            downloading.add(previous)
        else:
            unknown_download = True
    for key, entry in sorted(index["assets"].items()):
        reasons = []
        if entry["pinned"]:
            reasons.append("pinned")
        if entry["references"]:
            reasons.append("referenced")
        if entry["leases"]:
            reasons.append("leased")
        if key in downloading or unknown_download:
            reasons.append("download_in_progress_or_owner_unknown")
        row = {"content_hash": key, "title": None, "source_url": None,
               "size_bytes": entry["size_bytes"], "pinned": entry["pinned"],
               "reference_count": len(entry["references"]), "lease_count": len(entry["leases"]),
               "complete": False, "protection_reasons": reasons, "reclaimable_bytes": 0,
               "integrity": "not_verified"}
        try:
            directory_info = stamp(f"content/{key}")
            if not stat.S_ISDIR(directory_info.st_mode):
                raise ValueError("not directory")
            stamp(f"content/{key}/manifest.json")
            manifest = view._read_json(f"content/{key}/manifest.json")
            if (hashlib.sha256(_json(manifest)).hexdigest() != entry["manifest_hash"]
                    or manifest.get("schema_version") != SCHEMA_VERSION
                    or manifest.get("complete") is not True or manifest.get("content_hash") != key
                    or type(manifest.get("size_bytes")) is not int
                    or manifest["size_bytes"] != entry["size_bytes"]
                    or manifest.get("filename") != entry["filename"] or not isinstance(manifest.get("media"), dict)):
                raise ValueError("manifest mismatch")
            metadata = manifest.get("metadata")
            title = metadata.get("title") if isinstance(metadata, dict) else None
            url = manifest.get("canonical_url")
            row["title"] = title if isinstance(title, str) and len(title) <= 2000 and not any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in title) else None
            row["source_url"] = url if isinstance(url, str) and len(url) <= 8192 and url.startswith(("https://", "http://")) and not any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in url) else None
            media = stamp(f"content/{key}/{entry['filename']}")
            if not stat.S_ISREG(media.st_mode) or media.st_nlink != 1 or media.st_size != entry["size_bytes"]:
                raise ValueError("unsafe or incomplete media")
            row["complete"] = True
            directory_fd = view._open_directory(f"content/{key}")
            try:
                held = os.fstat(directory_fd)
                if (held.st_dev, held.st_ino) != (directory_info.st_dev, directory_info.st_ino):
                    raise ValueError("directory changed")
                if set(os.listdir(directory_fd)) != {"manifest.json", entry["filename"]}:
                    reasons.append("unknown_files")
            finally:
                os.close(directory_fd)
            if not reasons:
                row["reclaimable_bytes"] = media.st_size
        except (StageError, OSError, ValueError, TypeError):
            reasons.append("integrity_unavailable")
        response["assets"].append(row)
    # All data came from the same atomic index generation; changed paths fail
    # closed. A fresh explicit refresh may obtain a later snapshot.
    try:
        if view._signature(root)[:2] != view._root_identity:
            raise ValueError("root changed")
        for relative, before in stamps.items():
            if current_stamp(relative)[1] != before:
                raise ValueError("path changed")
        if view._read_index() != index:
            raise ValueError("index changed")
    except (OSError, StageError, ValueError):
        raise _error("SOURCE_OVERVIEW_STALE", "素材索引或文件已变化，请刷新总览") from None
    response.update(available=True, generation=index["generation"],
                    total_bytes=sum(row["size_bytes"] for row in response["assets"]),
                    reclaimable_bytes=sum(row["reclaimable_bytes"] for row in response["assets"]))
    return response
