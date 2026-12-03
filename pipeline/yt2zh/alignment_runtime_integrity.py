"""Read-only integrity checks for the bundled alignment interpreter (stdlib).

No tools-package import, interpreter execution, model load, network or repair.
The manifest detects changed supplies; the containing App signature remains the
publisher trust boundary. A validated manifest is not a remote attestation.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import threading

MANIFEST = "alignment-runtime-manifest.json"
PROFILE = "mlx-audio-alignment"
MAX_FILES = 100_000
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_RUNTIME_BYTES = 4 * 1024**3
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_CACHE: dict[tuple, bool] = {}
_LOCK = threading.Lock()
_SOURCE_PREFIX = "lib/python3.13/site-packages/yt2zh/"


class AlignmentRuntimeIntegrityError(ValueError):
    pass


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            info.st_mode, info.st_nlink)


def _relative(name: str) -> Path:
    if not isinstance(name, str) or not name or any(c in name for c in "\0\r\n\\"):
        raise AlignmentRuntimeIntegrityError("invalid alignment runtime entry")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or str(path) != name or name == ".":
        raise AlignmentRuntimeIntegrityError("unsafe alignment runtime entry")
    return Path(*path.parts)


def _open_file(root_fd: int, relative: Path):
    parent = os.dup(root_fd)
    try:
        for component in relative.parts[:-1]:
            next_parent = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = next_parent
        return os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)


def _read(root_fd: int, relative: Path, before, *, limit=MAX_MANIFEST_BYTES, content=False):
    if not stat.S_ISREG(before.st_mode) or before.st_size < 0 or before.st_size > limit or before.st_nlink != 1:
        raise AlignmentRuntimeIntegrityError("unsafe alignment runtime file")
    fd = _open_file(root_fd, relative)
    try:
        if _stamp(os.fstat(fd)) != _stamp(before):
            raise AlignmentRuntimeIntegrityError("alignment runtime changed during check")
        digest, total, chunks = hashlib.sha256(), 0, []
        while block := os.read(fd, 1024 * 1024):
            total += len(block)
            if total > limit:
                raise AlignmentRuntimeIntegrityError("alignment runtime file exceeds limit")
            digest.update(block)
            if content:
                chunks.append(block)
        if total != before.st_size or _stamp(os.fstat(fd)) != _stamp(before):
            raise AlignmentRuntimeIntegrityError("alignment runtime changed during read")
        return digest.hexdigest(), b"".join(chunks)
    finally:
        os.close(fd)


def _object(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise AlignmentRuntimeIntegrityError("duplicate alignment manifest key")
            result[key] = value
        return result
    result = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(result, dict):
        raise AlignmentRuntimeIntegrityError("invalid alignment runtime manifest")
    return result


def verify_alignment_runtime(python_path: str | Path, *, full: bool = False,
                             source_root: str | Path | None = None) -> dict:
    """Inspect without starting anything; hash all supplies before execution.

    A full verification cache is valid only while the complete file inventory,
    manifest and all inode/size/ctime/mtime/mode/link stamps remain unchanged.
    """
    candidate = Path(python_path)
    if not candidate.is_absolute() or candidate.name != "python3" or candidate.parent.name != "bin" or ".." in candidate.parts:
        raise AlignmentRuntimeIntegrityError("invalid alignment interpreter path")
    root = candidate.parent.parent
    before_root = root.lstat()
    if not stat.S_ISDIR(before_root.st_mode):
        raise AlignmentRuntimeIntegrityError("alignment runtime root is not a real directory")
    root = root.resolve(strict=True)
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if _stamp(os.fstat(root_fd)) != _stamp(before_root):
            raise AlignmentRuntimeIntegrityError("alignment runtime root changed")
        manifest_path = root / MANIFEST
        manifest_stat = manifest_path.lstat()
        manifest_sha, raw = _read(root_fd, Path(MANIFEST), manifest_stat, content=True)
        manifest = _object(raw)
        if type(manifest.get("schema")) is not int or manifest["schema"] != 1 or manifest.get("profile") != PROFILE or manifest.get("interpreter") != "bin/python3":
            raise AlignmentRuntimeIntegrityError("unsupported alignment runtime manifest")
        entries = manifest.get("files")
        if not isinstance(entries, dict) or not 1 <= len(entries) <= MAX_FILES:
            raise AlignmentRuntimeIntegrityError("invalid alignment file inventory")
        expected = {}
        for name, entry in entries.items():
            relative = _relative(name)
            if name == MANIFEST or not isinstance(entry, dict) or not isinstance(entry.get("sha256"), str) or not _SHA.fullmatch(entry["sha256"]):
                raise AlignmentRuntimeIntegrityError("invalid alignment file identity")
            if entry.get("kind") == "file":
                if set(entry) != {"kind", "size", "sha256", "executable"} or type(entry["size"]) is not int or entry["size"] < 0 or type(entry["executable"]) is not bool:
                    raise AlignmentRuntimeIntegrityError("invalid alignment file metadata")
            elif entry.get("kind") == "symlink":
                if set(entry) != {"kind", "target", "sha256"} or not isinstance(entry["target"], str) or not entry["target"] or any(c in entry["target"] for c in "\0\r\n\\") or Path(entry["target"]).is_absolute():
                    raise AlignmentRuntimeIntegrityError("invalid alignment file link")
            else:
                raise AlignmentRuntimeIntegrityError("unsupported alignment runtime entry")
            expected[name] = (relative, entry)
        actual, link_targets, total = {}, {}, 0
        for parent, directories, files in os.walk(root, followlinks=False):
            for name in directories:
                if (Path(parent) / name).is_symlink():
                    raise AlignmentRuntimeIntegrityError("alignment runtime directory link forbidden")
            for name in files:
                path = Path(parent) / name
                relative = path.relative_to(root).as_posix()
                if relative == MANIFEST:
                    continue
                if relative not in expected or name == "pyvenv.cfg":
                    raise AlignmentRuntimeIntegrityError("unexpected alignment runtime file")
                info = path.lstat()
                entry = expected[relative][1]
                if entry["kind"] == "file":
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != entry["size"] or bool(info.st_mode & 0o111) != entry["executable"]:
                        raise AlignmentRuntimeIntegrityError("alignment runtime file metadata mismatch")
                    total += info.st_size
                else:
                    if not stat.S_ISLNK(info.st_mode) or os.readlink(path) != entry["target"]:
                        raise AlignmentRuntimeIntegrityError("alignment runtime link mismatch")
                    target = path.resolve(strict=True)
                    if not target.is_relative_to(root) or not target.is_file():
                        raise AlignmentRuntimeIntegrityError("alignment runtime link escapes root")
                    target_name = target.relative_to(root).as_posix()
                    if target_name not in expected or expected[target_name][1]["kind"] != "file":
                        raise AlignmentRuntimeIntegrityError("alignment runtime link target missing")
                    if entry["sha256"] != expected[target_name][1]["sha256"]:
                        raise AlignmentRuntimeIntegrityError("alignment runtime link digest mismatch")
                    link_targets[relative] = target_name
                actual[relative] = info
                if len(actual) > MAX_FILES or total > MAX_RUNTIME_BYTES:
                    raise AlignmentRuntimeIntegrityError("alignment runtime inventory exceeds limit")
        if actual.keys() != expected.keys():
            raise AlignmentRuntimeIntegrityError("alignment runtime files missing")
        for name in ("bin/python3", "lib/python3.13/os.py", "lib/python3.13/encodings/__init__.py",
                     "lib/python3.13/site-packages/mlx_audio/__init__.py", "lib/python3.13/site-packages/transformers/__init__.py",
                     "lib/python3.13/site-packages/numpy/__init__.py", "lib/python3.13/site-packages/certifi/__init__.py",
                     _SOURCE_PREFIX + "__init__.py", _SOURCE_PREFIX + "alignment_worker.py",
                     "THIRD_PARTY_NOTICES.txt", "ssl/cert.pem", "build-provenance/source-python.json"):
            if name not in expected:
                raise AlignmentRuntimeIntegrityError("alignment runtime required file missing")
        if not any(name.startswith("lib/python3.13/site-packages/mlx/core") and name.endswith(".so") for name in expected):
            raise AlignmentRuntimeIntegrityError("alignment native MLX extension missing")
        python_target = link_targets.get("bin/python3", "bin/python3")
        if not expected[python_target][1].get("executable") or not os.access(root / python_target, os.X_OK):
            raise AlignmentRuntimeIntegrityError("alignment interpreter is not executable")
        source_manifest_name = "build-provenance/source-python.json"
        _, raw_source = _read(root_fd, Path(source_manifest_name), actual[source_manifest_name], content=True)
        source_files = _object(raw_source)
        packaged_source = {name[len(_SOURCE_PREFIX):]: entry["sha256"] for name, (_, entry) in expected.items()
                           if name.startswith(_SOURCE_PREFIX) and name.endswith(".py") and entry["kind"] == "file"}
        if not source_files or source_files != packaged_source:
            raise AlignmentRuntimeIntegrityError("alignment packaged source manifest mismatch")
        source_sha = hashlib.sha256(json.dumps(source_files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if source_root is not None:
            source = Path(source_root)
            if source.is_symlink() or not source.is_dir():
                raise AlignmentRuntimeIntegrityError("alignment caller source missing")
            caller = {}
            for path in source.rglob("*.py"):
                if path.is_symlink() or not path.is_file():
                    raise AlignmentRuntimeIntegrityError("unsafe alignment caller source")
                caller[path.relative_to(source).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
            if caller != source_files:
                raise AlignmentRuntimeIntegrityError("alignment runtime source differs from caller")
        stamps = tuple((name, _stamp(info)) for name, info in sorted(actual.items()))
        cache_key = (str(root), _stamp(before_root), _stamp(manifest_stat), manifest_sha, stamps)
        with _LOCK:
            cached = cache_key in _CACHE
        if full and not cached:
            for name, info in actual.items():
                if expected[name][1]["kind"] != "file":
                    continue
                digest, _ = _read(root_fd, expected[name][0], info, limit=MAX_RUNTIME_BYTES)
                if digest != expected[name][1]["sha256"]:
                    raise AlignmentRuntimeIntegrityError("alignment runtime file hash mismatch")
        if (_stamp(root.stat()) != _stamp(before_root) or _stamp(manifest_path.lstat()) != _stamp(manifest_stat)
                or any(_stamp((root / name).lstat()) != _stamp(info) for name, info in actual.items())):
            raise AlignmentRuntimeIntegrityError("alignment runtime changed during verification")
        if full and not cached:
            with _LOCK:
                if len(_CACHE) >= 8:
                    _CACHE.clear()
                _CACHE[cache_key] = True
        return {"runtime_root": str(root), "python": str(root / "bin/python3"), "files": len(actual),
                "source_python_sha256": source_sha, "source_python_files": len(source_files), "fully_verified": bool(full),
                "hash_cache_hit": bool(full and cached)}
    finally:
        os.close(root_fd)
