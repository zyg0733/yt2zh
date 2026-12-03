"""Per-job immutable audio objects, independent of the whole translation revision.

Only a newly generated, complete PCM with explicit input identity may create an
object. Existing stage WAVs and old receipts are never retroactively promoted.
The directory is deliberately absent from rebuildable stage cleanup. It moves
with the whole job when the job is retired; no automatic eviction is provided.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from yt2zh import quality, review
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.generation_identity import (
    REFERENCE_PROCESSING_VERSION, TTS_PROCESSING_VERSION, file_digest,
)
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest

DIRECTORY = "05_tts_objects"
MANIFEST = "05_synthesis_cache.json"
SCHEMA = 1
MAX_AUDIO_BYTES = 256 * 1024 * 1024
MAX_RECEIPT_BYTES = 128 * 1024
_KEY = re.compile(r"[0-9a-f]{64}\Z")


def _failed(message: str):
    raise StageError("TTS_FAILED", message, "synthesize")


def _cancel(check):
    if check is not None and check():
        raise JobCanceledError()


def _regular(path: Path, *, maximum: int):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > maximum:
        _failed("句级音频缓存含链接、非普通文件或超限文件，原文件保留")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _sha(path: Path, check=None) -> str:
    before = _regular(path, maximum=MAX_AUDIO_BYTES)
    value = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            _cancel(check)
            value.update(block)
    if _regular(path, maximum=MAX_AUDIO_BYTES) != before:
        _failed("句级音频缓存读取期间发生变化")
    return value.hexdigest()


def _tts_flags(flags):
    return sorted({code for code in flags if code in quality.SEVERITIES
                   and code.startswith(("TTS_", "VOICE_"))})


def reference_identity(ctx) -> dict:
    """Inputs to selection and independent reference ASR, never the translation."""
    options = ctx.options
    selected = Path(options.voice_ref_path) if options.voice_ref_path else None
    source = selected or (ctx.job_dir / "02_vocals.wav")
    if not selected and not source.exists():
        source = ctx.job_dir / "01_source.wav"
    identity = {"schema": SCHEMA, "kind": "reference", "rule": REFERENCE_PROCESSING_VERSION,
            "source_audio_sha256": file_digest(source),
            "selected": selected is not None,
            "selected_text_sha256": digest(options.voice_ref_text or ""),
            "transcript_sha256": file_digest(ctx.job_dir / "03_transcript.json"),
            "asr_role": options.services.role_fingerprint("asr")}
    first, last = (getattr(options, "voice_ref_start_frame", None),
                   getattr(options, "voice_ref_end_frame", None))
    if first is not None or last is not None:
        identity["selected_frame_range"] = {"start_frame": first, "end_frame": last}
    if options.voice_ref_processing is not None:
        from yt2zh.reference_processing import identity as processing_identity
        identity["reference_transform"] = processing_identity(ctx.job_dir, options)
    return identity


def synthesis_identity(ctx, text: str, ref_audio: Path | None, ref_text: str | None) -> dict:
    """Semantic TTS inputs; no whole 04/revision, key, label or transport settings."""
    backend = ctx.backends.tts
    # Explicit public generation fields only. Never serialize a client, repr,
    # arbitrary __dict__, credential environment or request headers.
    actual = {name: getattr(backend, name, None) for name in
              ("model", "voice", "language", "temperature", "parameters",
               "supports_preset_voice", "clone_supported", "seconds_per_char", "base_seconds")}
    # Detach nested parameter dictionaries: an in-flight mutation must not also
    # mutate the captured identity and make a before/after comparison vacuous.
    actual = json.loads(json.dumps(actual, ensure_ascii=False, sort_keys=True, allow_nan=False))
    return {"schema": SCHEMA, "kind": "tts", "rule": TTS_PROCESSING_VERSION,
            "reference_rule": REFERENCE_PROCESSING_VERSION,
            "mock": bool(ctx.options.mock or ctx.options.backend_mode == "mock"),
            "tts_role": ctx.options.services.role_fingerprint("tts"),
            "backend": type(backend).__module__ + "." + type(backend).__qualname__,
            "actual_generation": actual, "clone_voice": ctx.options.clone_voice,
            "text_sha256": digest(text),
            "reference_audio_sha256": file_digest(ref_audio) if ref_audio is not None else None,
            "reference_text_sha256": digest(ref_text) if ref_text is not None else None}


def assert_no_uncertain_synthesis(job_dir: Path) -> None:
    """A cache hit must not turn an unresolved request into apparent completion."""
    rows = RequestJournal(job_dir)._data["attempts"]
    if any(row["stage"] == "synthesize" and row["state"] in {"sent", "unknown"}
           and not row.get("retry_authorized", False) for row in rows):
        raise RequestReplayBlocked("synthesize")


class AudioObjects:
    def __init__(self, job_dir: Path):
        self.job_dir = Path(job_dir)
        self.path = self.job_dir / DIRECTORY
        if self.job_dir.is_symlink() or self.path.is_symlink():
            _failed("句级音频缓存目录不能是链接")
        if self.path.exists() and not self.path.is_dir():
            _failed("句级音频缓存目录不是普通目录")

    def paths(self, kind: str, identity: dict):
        if kind not in ("tts", "reference"):
            raise ValueError("unknown audio object kind")
        key = digest(identity)
        assert _KEY.fullmatch(key)
        prefix = "tts" if kind == "tts" else "ref"
        return key, self.path / f"{prefix}_{key}.wav", self.path / f"{prefix}_{key}.json"

    def load(self, kind: str, identity: dict, check=None) -> dict | None:
        key, audio, receipt = self.paths(kind, identity)
        if self.path.is_symlink():
            _failed("句级音频缓存目录被替换为链接")
        for path, maximum in ((audio, MAX_AUDIO_BYTES), (receipt, MAX_RECEIPT_BYTES)):
            if path.exists() or path.is_symlink():
                _regular(path, maximum=maximum)
        if not audio.exists() or not receipt.exists():
            return None  # A partial pair is never a hit or a completed request.
        try:
            data = json.loads(receipt.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or data.get("schema") != SCHEMA
                    or data.get("kind") != kind or data.get("key") != key
                    or data.get("identity") != identity or data.get("audio") != audio.name
                    or data.get("audio_sha256") != _sha(audio, check)):
                raise ValueError("object identity mismatch")
            stats = quality.audio_stats(audio, check)
            if stats != data.get("stats") or stats["peak"] <= 0:
                raise ValueError("object PCM mismatch")
            metadata = data.get("metadata")
            if not isinstance(metadata, dict):
                raise ValueError("metadata missing")
            if kind == "tts":
                flags = metadata.get("quality_flags")
                if (metadata.get("tts_status") != "generated" or not isinstance(flags, list)
                        or flags != _tts_flags(flags)
                        or any(quality.SEVERITIES[x] in ("blocker", "unknown") for x in flags)):
                    raise ValueError("unusable narration")
            elif (not isinstance(metadata.get("ref_text"), str)
                  or not metadata["ref_text"].strip() or len(metadata["ref_text"]) > 4096
                  or stats["duration"] > 8.0 or stats["rms"] < 100):
                raise ValueError("invalid clone reference")
            _cancel(check)
            return {"key": key, "path": audio, "receipt": receipt, "stats": stats,
                    "audio_sha256": data["audio_sha256"], "metadata": metadata}
        except (ValueError, TypeError, KeyError, UnicodeError, OSError, review.ReviewError):
            _failed("句级音频缓存的身份、回执或完整PCM校验失败，未覆盖或自动重新请求")

    def store(self, kind: str, identity: dict, source: Path, metadata: dict, check=None) -> dict:
        key, audio, receipt = self.paths(kind, identity)
        self.path.mkdir(mode=0o700, exist_ok=True)
        if self.path.is_symlink() or not self.path.is_dir():
            _failed("句级音频缓存目录不安全")
        existing = self.load(kind, identity, check)
        if existing is not None:
            return existing
        stats = quality.audio_stats(source, check)
        if stats["peak"] <= 0:
            _failed("静音或不可验证音频不能进入句级缓存")
        content = _sha(source, check)
        if kind == "tts":
            metadata = {"tts_status": metadata.get("tts_status"),
                        "quality_flags": _tts_flags(metadata.get("quality_flags", []))}
            if (metadata["tts_status"] != "generated"
                    or any(quality.SEVERITIES[x] in ("blocker", "unknown") for x in metadata["quality_flags"])):
                _failed("降级占位或未验证音频不能进入句级缓存")
        elif (not isinstance(metadata.get("ref_text"), str) or not metadata["ref_text"].strip()
              or len(metadata["ref_text"]) > 4096 or stats["duration"] > 8.0 or stats["rms"] < 100):
            _failed("克隆参考不能进入句级参考缓存")
        value = {"schema": SCHEMA, "kind": kind, "key": key, "identity": identity,
                 "audio": audio.name, "audio_sha256": content, "stats": stats,
                 "metadata": metadata}
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
        if len(payload) > MAX_RECEIPT_BYTES:
            _failed("句级缓存回执过大")
        # Stage and validate both new files before touching an incomplete old
        # pair. A canceled publication can leave just a WAV (or a receipt);
        # non-deterministic explicit re-execution must not be wedged by it.
        prepared_audio = self._copy(source, self.path, content, check)
        temporary = None
        try:
            if quality.audio_stats(prepared_audio, check) != stats:
                _failed("句级音频暂存期间PCM发生变化，原缓存保留")
            fd, name = tempfile.mkstemp(prefix=".object-receipt-", dir=self.path)
            temporary = Path(name)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload); stream.flush(); os.fsync(stream.fileno())
            _cancel(check)
            existing = self.load(kind, identity, check)
            if existing is not None:
                return existing
            self._preserve_partial(audio, receipt)
            self._immutable_file(audio, prepared_audio, content, check)
            _cancel(check)
            try:
                os.link(temporary, receipt)
            except FileExistsError:
                # Never overwrite a receipt, including an invalid one.
                if receipt.read_bytes() != payload:
                    _failed("句级缓存回执已存在且内容不一致")
        finally:
            prepared_audio.unlink(missing_ok=True)
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self._sync()
        result = self.load(kind, identity, check)
        if result is None:
            _failed("句级音频缓存未完整发布")
        return result

    def _preserve_partial(self, audio: Path, receipt: Path):
        """Retain only a half-published pair, never a corrupt complete object.

        Flat orphan files stay inside the protected object directory, so the
        existing bounded storage inventory counts them without traversing or
        making them deletion candidates. The job's single-writer lease applies.
        """
        present = [(path, _regular(path, maximum=maximum))
                   for path, maximum in ((audio, MAX_AUDIO_BYTES), (receipt, MAX_RECEIPT_BYTES))
                   if path.exists() or path.is_symlink()]
        if len(present) == 2:
            _failed("句级音频对象发布期间发生变化，完整对象保留")
        if not present:
            return
        path, before = present[0]
        fd, name = tempfile.mkstemp(prefix="orphan_", suffix="_" + path.name, dir=self.path)
        os.close(fd)
        backup = Path(name)
        reservation = _regular(backup, maximum=MAX_AUDIO_BYTES)
        try:
            if (self.path.is_symlink() or _regular(path, maximum=MAX_AUDIO_BYTES) != before
                    or _regular(backup, maximum=MAX_AUDIO_BYTES) != reservation):
                _failed("句级缓存半完成文件已变化，未替换")
            os.replace(path, backup)
            if _regular(backup, maximum=MAX_AUDIO_BYTES)[:4] != before[:4]:
                _failed("句级缓存半完成备份发生变化，现场保留")
            self._sync()
        except BaseException:
            # Remove only our still-empty reservation, never the retained bytes.
            if backup.exists() and _regular(backup, maximum=MAX_AUDIO_BYTES) == reservation:
                backup.unlink()
            raise

    def _sync(self):
        directory = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _immutable_file(self, target: Path, source: Path, content: str, check):
        if target.exists() or target.is_symlink():
            if _sha(target, check) != content:
                _failed("不完整句级缓存已存在，保留现场且拒绝覆盖")
            return
        temporary = self._copy(source, target.parent, content, check)
        try:
            _cancel(check)
            try:
                os.link(temporary, target)
            except FileExistsError:
                if _sha(target, check) != content:
                    _failed("句级音频缓存出现冲突，未覆盖")
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _copy(source: Path, parent: Path, content: str, check):
        before = _regular(source, maximum=MAX_AUDIO_BYTES)
        fd, name = tempfile.mkstemp(prefix=".object-copy-", suffix=".wav", dir=parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as dst, source.open("rb") as src:
                while block := src.read(1024 * 1024):
                    _cancel(check); dst.write(block)
                dst.flush(); os.fsync(dst.fileno())
            if _regular(source, maximum=MAX_AUDIO_BYTES) != before or _sha(temporary, check) != content:
                _failed("句级音频复制期间发生变化")
            return temporary
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def materialize(self, obj: dict, destination: Path, check=None):
        allowed = ((destination.parent == self.job_dir and destination.name == "05_ref.wav")
                   or (destination.parent == self.job_dir / "05_audio"
                       and re.fullmatch(r"seg_[0-9]{4,}\.wav", destination.name)))
        if destination.is_symlink() or destination.parent.is_symlink() or not allowed:
            _failed("句级缓存输出位置不安全")
        _cancel(check)
        temporary = self._copy(obj["path"], destination.parent, obj["audio_sha256"], check)
        try:
            _cancel(check)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        return obj["stats"]
