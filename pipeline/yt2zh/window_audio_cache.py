"""Immutable, per-source-window duration decisions, independent of revision.

Only a successfully measured rewrite may create a decision. Existing 06 files
are never promoted. Complete accepted PCM is content addressed; a final JSON
receipt commits the group only after all referenced audio has been published.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import wave

from yt2zh import quality, review, wavutil
from yt2zh.backends.base import estimate_zh_syllables
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.generation_identity import ALIGNMENT_PROCESSING_VERSION, file_digest
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest
from yt2zh.segment_audio_cache import synthesis_identity

DIRECTORY = "06_window_objects"
SCHEMA = 1
MAX_AUDIO_BYTES = 64 * 1024 * 1024
MAX_RECEIPT_BYTES = 512 * 1024
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_MUTABLE = {"text_zh", "tts_path", "tts_duration", "tts_status", "quality_flags"}


def _fail():
    raise StageError("ALIGN_FAILED", "超长窗口缓存的身份、回执或完整PCM校验失败；原文件保留，未自动重新请求", "align") from None


def _safe(operation):
    def call(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except (OSError, ValueError, TypeError, KeyError, EOFError, wave.Error, OverflowError, review.ReviewError):
            _fail()
    return call


def _cancel(ctx):
    if ctx.is_canceled():
        raise JobCanceledError()


def assert_no_uncertain_alignment(job_dir):
    rows = RequestJournal(job_dir)._data["attempts"]
    if any(row["stage"] == "align" and row["state"] in {"sent", "unknown"}
           and not row.get("retry_authorized", False) for row in rows):
        raise RequestReplayBlocked("align")


def assert_no_uncommitted_alignment_operation(job_dir, operation):
    """A changed payload cannot replay an operation whose result is uncommitted.

    Call only immediately before inference. Valid immutable window decisions may
    still restore received audio/text without issuing any request.
    """
    operation_hash = digest(["align", operation])
    rows = RequestJournal(job_dir)._data["attempts"]
    if any(row["stage"] == "align" and row["operation_hash"] == operation_hash
           and row["state"] in {"sent", "unknown", "received"}
           and not row.get("retry_authorized", False) for row in rows):
        raise RequestReplayBlocked("align")


def _regular(path, maximum):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > maximum:
        _fail()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _pcm(clip):
    return hashlib.sha256(clip.tobytes()).hexdigest()


def identity(ctx, prepared, group, clips, first, last, sr, context):
    from yt2zh.stages import align
    terms, ref_audio, ref_text = context
    rewriter = ctx.backends.rewriter
    actual = {name: getattr(rewriter, name, None) for name in
              ("model", "rewrite_model", "max_tokens", "temperature", "parameters", "language", "supports_duration_rewrite")}
    client = getattr(rewriter, "client", None)
    if getattr(client, "role", None) == "translate" and getattr(client, "provider", None) == "managed_mlx_text":
        actual["compact_translator"] = ctx.options.services.role_fingerprint("translate")
        if getattr(rewriter, "compact_reviewed_text", False):
            actual["input_mode"] = "saved_translation"
    return json.loads(json.dumps({"schema": SCHEMA, "rule": ALIGNMENT_PROCESSING_VERSION,
        "source_audio_sha256": file_digest(prepared.source if hasattr(prepared, "source")
                                               else ctx.job_dir / "01_source.wav"),
        "source_window": group.source_window.model_dump(), "end_capacity": group.end_capacity,
        "first": first, "last": last, "sample_rate": sr,
        "policy": {"preferred": align.ATEMPO_MAX, "hard": align.RUBBERBAND_MAX,
                   "attempts": align.MAX_REWRITE, "budget_headroom_seconds": .02},
        "members": [{"segment": segment.model_dump(), "frames": len(clip), "pcm_sha256": _pcm(clip)}
                    for segment, clip in clips],
        "terms": terms, "rewrite_role": ctx.options.services.role_fingerprint("rewrite"),
        "rewrite_backend": type(rewriter).__module__ + "." + type(rewriter).__qualname__,
        "rewrite_generation": actual,
        "tts": synthesis_identity(ctx, "", ref_audio, ref_text)},
        ensure_ascii=False, sort_keys=True, allow_nan=False))


class WindowObjects:
    def __init__(self, ctx):
        self.ctx, self.path = ctx, Path(ctx.job_dir) / DIRECTORY
        self._directory()

    def _directory(self):
        if (Path(self.ctx.job_dir).is_symlink() or self.path.is_symlink()
                or (self.path.exists() and not self.path.is_dir())):
            _fail()

    def _audio(self, value, sr):
        if (not isinstance(value, dict) or set(value) != {"object", "file_sha256", "pcm_sha256", "frames"}
                or not isinstance(value["pcm_sha256"], str) or not _SHA.fullmatch(value["pcm_sha256"])
                or not isinstance(value["file_sha256"], str) or not _SHA.fullmatch(value["file_sha256"])
                or value["object"] != f"pcm_{value['pcm_sha256']}.wav"
                or type(value["frames"]) is not int or value["frames"] <= 0):
            _fail()
        path = self.path / value["object"]
        before = _regular(path, MAX_AUDIO_BYTES)
        _cancel(self.ctx)
        if file_digest(path) != value["file_sha256"]:
            _fail()
        stats = quality.audio_stats(path, self.ctx.is_canceled)
        actual_sr, pcm = wavutil.read_wav(path)
        if (actual_sr != sr or len(pcm) != value["frames"] or not any(pcm)
                or stats["sample_rate"] != sr or stats["channels"] != 1 or stats["duration"] != len(pcm)/sr
                or _pcm(pcm) != value["pcm_sha256"] or _regular(path, MAX_AUDIO_BYTES) != before):
            _fail()
        return pcm

    def _validate(self, value, expected, clips, sr):
        from yt2zh.stages import window_alignment as windows
        if (not isinstance(value, dict) or set(value) != {"schema", "identity", "key", "members"}
                or type(value["schema"]) is not int or value["schema"] != SCHEMA
                or value["identity"] != expected or value["key"] != digest(expected)
                or not isinstance(value["members"], list) or len(value["members"]) != len(clips)):
            _fail()
        restored, history, candidates = [], {}, []
        accepted_count = 0
        for entry, (original, original_pcm) in zip(value["members"], clips):
            if (not isinstance(entry, dict) or set(entry) != {"id", "segment", "history", "accepted_audio"}
                    or type(entry["id"]) is not int or entry["id"] != original.id
                    or not isinstance(entry["history"], list) or len(entry["history"]) > expected["policy"]["attempts"]
                    or not isinstance(entry["accepted_audio"], dict)):
                _fail()
            current, pcm = original.model_copy(deep=True), original_pcm
            used = set()
            for attempt, record in enumerate(entry["history"], 1):
                if (not isinstance(record, dict) or type(record.get("attempt")) is not int
                        or not set(record).issubset({"attempt", "budget", "source_text", "before", "accepted",
                                                    "text_adjustment", "result", "text_zh", "after"})
                        or record["attempt"] != attempt or type(record.get("budget")) is not int
                        or not 0 < record["budget"] < estimate_zh_syllables(current.text_zh or "")
                        or record.get("source_text") != original.text
                        or record.get("before") != windows._pcm_provenance(current, pcm, sr)
                        or type(record.get("accepted")) is not bool):
                    _fail()
                audit = record.get("text_adjustment")
                if audit is not None and (not isinstance(audit, dict)
                        or not set(audit).issubset({"raw_text", "adopted_text", "reason", "restored_qualifier", "restored_terms"})
                        or not isinstance(audit.get("raw_text"), str)
                        or not isinstance(audit.get("adopted_text"), str)
                        or ("text_zh" in record and audit["adopted_text"] != record["text_zh"])
                        or not isinstance(audit.get("reason"), str)):
                    _fail()
                if audit is not None:
                    if ("restored_qualifier" in audit and not isinstance(audit["restored_qualifier"], str)
                            or ("restored_terms" in audit and (not isinstance(audit["restored_terms"], list)
                                or any(not isinstance(term, dict) or set(term) != {"en", "alias", "zh"}
                                       or any(not isinstance(item, str) for item in term.values())
                                       for term in audit["restored_terms"])))):
                        _fail()
                if not record["accepted"]:
                    if record.get("result") not in {"received_validation_failed", "received_not_shorter_text",
                            "received_duplicate_candidate", "received_invalid_audio", "received_not_shorter_audio"}:
                        _fail()
                    continue
                text, after = record.get("text_zh"), record.get("after")
                relative = f"06_audio/seg_{original.id:04d}_rewrite_{attempt}.wav"
                audio = entry["accepted_audio"].get(str(attempt))
                candidate = self._audio(audio, sr)
                if (record.get("result") != "shorter_complete_pcm" or not isinstance(text, str) or not text.strip()
                        or estimate_zh_syllables(text) >= estimate_zh_syllables(current.text_zh or "")
                        or len(candidate) >= len(pcm)
                        or after != {"path": relative, "text_zh": text, "frames": len(candidate),
                                     "duration": len(candidate)/sr, "pcm_sha256": _pcm(candidate)}):
                    _fail()
                current.text_zh, current.tts_path = text, relative
                current.tts_duration, current.tts_status = len(candidate)/sr, "generated"
                pcm = candidate
                candidates.append((relative, candidate))
                accepted_count += 1
                used.add(str(attempt))
            if set(entry["accepted_audio"]) != used:
                _fail()
            saved = entry["segment"]
            if not isinstance(saved, dict) or set(saved) != set(original.model_dump()):
                _fail()
            if any(saved[name] != original.model_dump()[name] for name in saved if name not in _MUTABLE):
                _fail()
            if any(saved[name] != getattr(current, name) for name in ("text_zh", "tts_path", "tts_duration", "tts_status")):
                _fail()
            flags = saved["quality_flags"]
            if (not isinstance(flags, list) or any(not isinstance(code, str) for code in flags)
                    or not set(original.quality_flags).issubset(flags)
                    or any(code not in quality.SEVERITIES or quality.SEVERITIES[code] in {"blocker", "unknown"}
                           or (code != "ALIGN_REWRITTEN" and not code.startswith(("TTS_", "VOICE_")))
                           for code in set(flags) - set(original.quality_flags))
                    or (bool(used) != ("ALIGN_REWRITTEN" in flags))):
                _fail()
            current.quality_flags = list(flags)
            restored.append((current, pcm))
            history[original.id] = copy.deepcopy(entry["history"])
        if not accepted_count or sum(len(pcm) for unused, pcm in restored) > (expected["last"]-expected["first"]) * expected["policy"]["hard"]:
            _fail()
        return restored, history, candidates

    @_safe
    def load(self, expected, clips, sr):
        assert_no_uncertain_alignment(self.ctx.job_dir)
        self._directory()
        path = self.path / f"window_{digest(expected)}.json"
        if not path.exists() and not path.is_symlink():
            return None
        try:
            before = _regular(path, MAX_RECEIPT_BYTES)
            value = json.loads(path.read_text(encoding="utf-8"))
            restored, history, candidates = self._validate(value, expected, clips, sr)
            if _regular(path, MAX_RECEIPT_BYTES) != before:
                _fail()
            _cancel(self.ctx)
            return restored, history, candidates
        except (OSError, ValueError, TypeError, KeyError, EOFError, wave.Error, OverflowError):
            _fail()

    def _publish(self, target, temporary):
        self._directory()
        if target.exists() or target.is_symlink():
            _regular(target, MAX_AUDIO_BYTES if target.suffix == ".wav" else MAX_RECEIPT_BYTES)
            if target.read_bytes() != temporary.read_bytes():
                _fail()
            return
        _cancel(self.ctx)
        os.link(temporary, target, follow_symlinks=False)

    @_safe
    def store(self, expected, original_clips, clips, history, sr):
        assert_no_uncertain_alignment(self.ctx.job_dir)
        self.path.mkdir(mode=0o700, exist_ok=True)
        self._directory()
        entries = []
        for segment, unused_pcm in clips:
            audio = {}
            for record in history.get(segment.id, []):
                if not record["accepted"]:
                    continue
                source = review._safe_relative(self.ctx.job_dir, record["after"]["path"])
                from yt2zh.stages import align
                samples = align._load_tts_samples(source, sr)
                content = _pcm(samples)
                if (content != record["after"]["pcm_sha256"] or len(samples) != record["after"]["frames"]):
                    _fail()
                fd, name = tempfile.mkstemp(prefix=".window-pcm-", suffix=".wav", dir=self.path)
                os.close(fd)
                temporary = Path(name)
                try:
                    wavutil.write_wav(temporary, samples, sr)
                    with temporary.open("rb") as stream:
                        os.fsync(stream.fileno())
                    _regular(temporary, MAX_AUDIO_BYTES)
                    target = self.path / f"pcm_{content}.wav"
                    self._publish(target, temporary)
                    audio[str(record["attempt"])] = {"object": target.name, "file_sha256": file_digest(target),
                        "pcm_sha256": content, "frames": len(samples)}
                finally:
                    temporary.unlink(missing_ok=True)
            entries.append({"id": segment.id, "segment": segment.model_dump(),
                            "history": history.get(segment.id, []), "accepted_audio": audio})
        value = {"schema": SCHEMA, "identity": expected, "key": digest(expected), "members": entries}
        self._validate(value, expected, original_clips, sr)
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
        if len(payload) > MAX_RECEIPT_BYTES:
            _fail()
        fd, name = tempfile.mkstemp(prefix=".window-decision-", dir=self.path)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload); stream.flush(); os.fsync(stream.fileno())
            self._publish(self.path / f"window_{digest(expected)}.json", temporary)
            directory = os.open(self.path, os.O_RDONLY)
            try: os.fsync(directory)
            finally: os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)

    @_safe
    def restore(self, candidates, prepared):
        """Reconstruct only current 06 scratch; objects never become stage paths."""
        from yt2zh.stages import align
        for relative, pcm in candidates:
            path = review._safe_relative(self.ctx.job_dir, relative)
            path.parent.mkdir(exist_ok=True)
            if path.exists():
                if align._load_tts_samples(path, wavutil.DEFAULT_SR) != pcm:
                    _fail()
            else:
                fd, name = tempfile.mkstemp(prefix=".window-hit-", suffix=".wav", dir=path.parent)
                os.close(fd)
                temporary = Path(name)
                try:
                    wavutil.write_wav(temporary, pcm, wavutil.DEFAULT_SR)
                    _cancel(self.ctx)
                    os.link(temporary, path, follow_symlinks=False)
                finally:
                    temporary.unlink(missing_ok=True)
            prepared.stamps[relative] = align._input_stamp(path)
        align._check_preparation(self.ctx, prepared)
