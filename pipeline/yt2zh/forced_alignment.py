"""Known-text timing objects shared by source and final narrated audio.

These are local immutable response objects, not a model runtime. Identity is
complete PCM, exact text/language and the actual external service generation;
cue IDs, revisions, temporary names and global placement offsets are absent.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import stat
import uuid
import wave

from yt2zh import review
from yt2zh.alignment_contracts import AlignmentEvidenceError, AlignmentResult, validate_alignment_words
from yt2zh.backends.forced_aligner import canonical_alignment_language
from yt2zh.backends.omlx_client import OmlxError
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.request_state import JOURNAL_NAME, RequestJournal, RequestReplayBlocked, digest, propagate_unknown, request_scope
from yt2zh.schemas import Word

OBJECTS = "07_alignment_objects"
SOURCE_REPORT = "03_source_alignment.json"
VERSION = 1
MAX_OBJECT_BYTES = 16 * 1024 * 1024
MAX_PCM_BYTES = 100 * 1024 * 1024
_STAGES = ("transcribe", "mux")


@dataclass(frozen=True)
class KnownTextAlignment:
    words: tuple[Word, ...]
    cache_hit: bool
    key: str
    grouped_tokens: int = 0
    normalization_policy: str | None = None
    alignment_text_sha256: str | None = None
    resolution: dict | None = None


def _fail(stage, message, code="ALIGNMENT_CACHE_INVALID"):
    raise StageError(code, message, stage)


def _cancel(ctx):
    if ctx.is_canceled():
        raise JobCanceledError()


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _regular(info, stage, maximum=None):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or maximum is not None and info.st_size > maximum):
        _fail(stage, "已知文本对齐文件含链接、非普通文件或超限内容；原文件保留")
    return _stamp(info)


def _pcm(ctx, audio, stage):
    """Read every frame; neither RIFF metadata nor rounded cue milliseconds key PCM."""
    try:
        before = _regular(audio.lstat(), stage, MAX_PCM_BYTES)
        fd = os.open(audio, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if _regular(os.fstat(handle.fileno()), stage) != before:
                _fail(stage, "对齐音频在打开期间变化，未提交")
            with wave.open(handle, "rb") as source:
                rate, frames = source.getframerate(), source.getnframes()
                if (source.getnchannels() != 1 or source.getsampwidth() != 2
                        or source.getcomptype() != "NONE" or rate <= 0 or frames <= 0):
                    _fail(stage, "已知文本对齐需要完整单声道PCM16音频", "ALIGNMENT_INPUT_INVALID")
                chunks, seen, sha = [], 0, hashlib.sha256()
                while block := source.readframes(65536):
                    _cancel(ctx)
                    if len(block) % 2:
                        _fail(stage, "已知文本对齐音频帧不完整", "ALIGNMENT_INPUT_INVALID")
                    chunks.append(block); sha.update(block); seen += len(block) // 2
                if seen != frames:
                    _fail(stage, "已知文本对齐音频被截断", "ALIGNMENT_INPUT_INVALID")
            if _regular(os.fstat(handle.fileno()), stage) != before:
                _fail(stage, "对齐音频在读取期间变化，未提交")
        if _regular(audio.lstat(), stage) != before:
            _fail(stage, "对齐音频路径在读取期间变化，未提交")
        return {"pcm_sha256": sha.hexdigest(), "sample_rate": rate, "frames": frames}, before, chunks
    except (OSError, EOFError, wave.Error) as error:
        raise StageError("ALIGNMENT_INPUT_INVALID", "对齐输入不是完整安全的PCM音频；未提交", stage) from error


def _generation(ctx, language, stage):
    backend = getattr(ctx.backends, "aligner", None)
    if backend is None or not callable(getattr(backend, "align", None)):
        _fail(stage, "当前未配置已知文本对齐服务；请配置可透传正文的外部服务", "ALIGNMENT_UNAVAILABLE")
    services = ctx.options.services
    binding = getattr(services, "alignment", None)
    if binding is None:
        _fail(stage, "当前未配置已知文本对齐绑定", "ALIGNMENT_UNAVAILABLE")
    model, protocol = getattr(backend, "model", None), getattr(backend, "protocol", None)
    if model != binding.model_id or protocol != binding.protocol:
        _fail(stage, "实际对齐后端与已应用服务配置不一致，未提交", "ALIGNMENT_CONFIGURATION_CHANGED")
    client = getattr(backend, "client", None)
    if protocol == "managed_mlx":
        if getattr(backend, "resolution_policy", "word_groups") != (binding.resolution_policy or "word_groups"):
            _fail(stage, "对齐精度策略与实际后端不一致", "ALIGNMENT_CONFIGURATION_CHANGED")
        # Local weights are explicitly pinned by this binding. Verify even on
        # cache hits without starting a child or loading a model.
        if not callable(getattr(client, "validate_configuration", None)):
            _fail(stage, "本机对齐后端未绑定受管传输", "ALIGNMENT_CONFIGURATION_CHANGED")
        try: client.validate_configuration()
        except OmlxError:
            _fail(stage, "本机对齐模型缺失或已变化，请重新检查模型目录", "ALIGNMENT_MODEL_CHANGED")
    try:
        wire = getattr(backend, "wire_language", canonical_alignment_language)(language)
    except (OmlxError, ValueError, TypeError):
        _fail(stage, "已知文本对齐需要服务声明支持的明确语言；未提交", "ALIGNMENT_INPUT_INVALID")
    # Explicit fields only: never repr(client), credentials or mutable option objects.
    value = {"binding": services.alignment_fingerprint(),
             "backend": type(backend).__module__ + "." + type(backend).__qualname__,
             "model": model, "protocol": protocol,
             "client": {name: getattr(client, name, None) for name in ("provider", "origin", "base_url")},
             "language": wire, "language_policy_version": getattr(backend, "language_policy_version", 1)}
    return backend, json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False))


def _journal_guard(ctx, stage, operation, *, missing):
    rows = RequestJournal(ctx.job_dir)._data["attempts"]
    if any(row["role"] == "alignment" and row["state"] in {"sent", "unknown"}
           and not row.get("retry_authorized", False) for row in rows):
        raise RequestReplayBlocked(stage)
    hashes = {digest([name, operation]) for name in _STAGES}
    matching = [row for row in rows if row["role"] == "alignment" and row["operation_hash"] in hashes]
    if missing and any(row["state"] in {"sent", "unknown", "received", "completed"}
                       and not row.get("retry_authorized", False) for row in matching):
        raise RequestReplayBlocked(stage)
    return matching


def _require_transport_journal(ctx, backend, stage):
    client = getattr(backend, "client", None)
    if callable(getattr(client, "set_request_observer", None)):
        journal = getattr(ctx, "requests", None)
        if (not isinstance(journal, RequestJournal)
                or journal.path.absolute() != (ctx.job_dir / JOURNAL_NAME).absolute()
                or getattr(client, "request_observer", None) is not journal
                or getattr(client, "request_role", None) != "alignment"):
            _fail(stage, "对齐服务未绑定当前任务的持久请求记录，未提交；请检查运行器接线", "REQUEST_STATE_INVALID")


class _Folder:
    """Hold the original owned directory through reads/publication and races."""
    def __init__(self, ctx, stage, expected_job_identity=None):
        self.ctx, self.stage, self.rootfd, self.fd = ctx, stage, None, None
        try:
            self.rootfd = os.open(ctx.job_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            self.root_identity = _stamp(os.fstat(self.rootfd))[:2]
            if expected_job_identity is not None and self.root_identity != expected_job_identity:
                _fail(stage, "对齐任务目录与调用方绑定不一致，未创建缓存或提交", "ALIGNMENT_CONFIGURATION_CHANGED")
            try: os.mkdir(OBJECTS, 0o700, dir_fd=self.rootfd)
            except FileExistsError: pass
            self.fd = os.open(OBJECTS, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.rootfd)
            self.identity = _stamp(os.fstat(self.fd))[:2]
            self.check()
        except BaseException as error:
            self.close()
            if isinstance(error, (StageError, JobCanceledError)):
                raise
            if not isinstance(error, (OSError, review.ReviewError)):
                raise
            raise StageError("ALIGNMENT_CACHE_INVALID", "已知文本对齐对象目录不安全；未提交", stage) from error

    def close(self):
        if self.fd is not None: os.close(self.fd); self.fd = None
        if self.rootfd is not None: os.close(self.rootfd); self.rootfd = None

    def check(self):
        try:
            root, folder = self.ctx.job_dir.lstat(), os.stat(OBJECTS, dir_fd=self.rootfd, follow_symlinks=False)
            if (not stat.S_ISDIR(root.st_mode) or _stamp(root)[:2] != self.root_identity
                    or not stat.S_ISDIR(folder.st_mode) or _stamp(folder)[:2] != self.identity):
                raise ValueError()
        except (OSError, ValueError):
            _fail(self.stage, "对齐对象目录在执行期间发生变化；未发布或重发")

    def exists(self, name):
        try: os.stat(name, dir_fd=self.fd, follow_symlinks=False); return True
        except FileNotFoundError: return False

    def read(self, name):
        try:
            before = _regular(os.stat(name, dir_fd=self.fd, follow_symlinks=False), self.stage, MAX_OBJECT_BYTES)
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
            with os.fdopen(fd, "rb") as stream:
                if _regular(os.fstat(stream.fileno()), self.stage, MAX_OBJECT_BYTES) != before:
                    raise ValueError()
                data = stream.read(MAX_OBJECT_BYTES + 1)
                if len(data) > MAX_OBJECT_BYTES or _regular(os.fstat(stream.fileno()), self.stage, MAX_OBJECT_BYTES) != before:
                    raise ValueError()
            if _regular(os.stat(name, dir_fd=self.fd, follow_symlinks=False), self.stage, MAX_OBJECT_BYTES) != before:
                raise ValueError()
            result = json.loads(data, parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
            if not isinstance(result, dict): raise ValueError()
            self.check()
            return result
        except (OSError, ValueError, TypeError, RecursionError):
            _fail(self.stage, "已保存对齐对象损坏或在读取期间变化；未自动重发")

    def publish(self, name, value, *, check_path=True):
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
        if len(payload) > MAX_OBJECT_BYTES:
            _fail(self.stage, "对齐响应对象超过保存上限；未发布")
        temporary = ".alignment-object-" + uuid.uuid4().hex
        try:
            fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload); stream.flush(); os.fsync(stream.fileno())
            if check_path: self.check()
            try:
                os.link(temporary, name, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
            except FileExistsError:
                _fail(self.stage, "对齐对象发布冲突；原对象保留")
            os.fsync(self.fd)
            if check_path: self.check()
        finally:
            try: os.unlink(temporary, dir_fd=self.fd)
            except FileNotFoundError: pass


def align_known_text_result(ctx, audio: Path, text: str, language: str, *, stage: str,
                            expected_audio_stamp: tuple[int, int, int, int, int] | None = None,
                            expected_job_identity: tuple[int, int] | None = None,
                            allow_text_derivation: bool = True) -> KnownTextAlignment:
    if stage not in _STAGES:
        raise ValueError("known-text alignment is a transcribe or mux operation")
    for expected, size in ((expected_audio_stamp, 5), (expected_job_identity, 2)):
        if expected is not None and (not isinstance(expected, tuple) or len(expected) != size
                                     or any(type(value) is not int for value in expected)):
            raise ValueError("expected alignment identities must be exact filesystem integer tuples")
    audio = Path(audio)
    _cancel(ctx)
    try:
        if expected_job_identity is not None:
            root = ctx.job_dir.lstat()
            if not stat.S_ISDIR(root.st_mode) or _stamp(root)[:2] != expected_job_identity:
                _fail(stage, "对齐任务目录与调用方绑定不一致，未读取缓存或提交", "ALIGNMENT_CONFIGURATION_CHANGED")
        backend, generation = _generation(ctx, language, stage)
        pcm, audio_stamp, chunks = _pcm(ctx, audio, stage)
        if expected_audio_stamp is not None and audio_stamp != expected_audio_stamp:
            _fail(stage, "对齐音频与调用方绑定的完整PCM不一致，未创建缓存或提交", "ALIGNMENT_CONFIGURATION_CHANGED")
        # The shared validator also rejects empty or unsupported known text.
        from yt2zh.timing_evidence import normalized_text
        if not isinstance(text, str) or not normalized_text(text) or "\0" in text or len(text) > 100_000:
            _fail(stage, "已知文本对齐需要非空完整正文", "ALIGNMENT_INPUT_INVALID")
        identity = {"schema": VERSION, **pcm, "text_sha256": digest(text), "generation": generation}
        key = digest(identity); operation = "known_text_alignment:" + key
        filename = "align_" + key + ".json"
        _journal_guard(ctx, stage, operation, missing=False)
        folder = _Folder(ctx, stage, expected_job_identity)
        snapshot_name = None
        try:
            def check_inputs():
                _cancel(ctx); folder.check()
                if (_regular(audio.lstat(), stage) != audio_stamp
                        or _generation(ctx, language, stage)[1] != generation):
                    _fail(stage, "对齐期间完整PCM或实际服务配置发生变化；未发布", "ALIGNMENT_CONFIGURATION_CHANGED")

            def normalized_recovery(raw):
                """One different, reversible input after a complete zero reply.

                The original response was durably captured before this call.
                The child uses its own PCM/text identity, ledger and raw object;
                an unknown child blocks every subsequent attempt normally.
                """
                if generation["protocol"] != "managed_mlx" or not allow_text_derivation: return None
                from yt2zh.alignment_resolution import spelled_acronym_text
                normalized = spelled_acronym_text(text, generation["language"])
                if normalized == text: return None
                try:
                    backend.decode_response(raw, text, pcm["frames"] / pcm["sample_rate"])
                except StageError as error:
                    if getattr(error, "reason", None) not in {"isolated_zero_duration_token", "different_zero_timestamps", "invalid_word_text_or_duration"}:
                        return None
                else: return None
                check_inputs()
                _require_transport_journal(ctx, backend, stage)
                child = align_known_text_result(ctx, audio, normalized, language, stage=stage,
                    expected_audio_stamp=audio_stamp, expected_job_identity=folder.root_identity)
                check_inputs()
                ctx.emit({"type": "log", "level": "info", "stage": stage,
                    "message": "使用独立的缩写拼读对齐证据；原文和原响应保留，未重发原请求"})
                return KnownTextAlignment(child.words, child.cache_hit, child.key, child.grouped_tokens,
                    "spelled_acronyms_v1", digest(normalized), child.resolution)

            def mark_received_zero(error, raw_name):
                # Only durable, exact-identity, known received native zero
                # evidence may authorize a different target-context input.
                eligible = {"isolated_zero_duration_token", "different_zero_timestamps",
                    "invalid_word_text_or_duration", "zero_duration_token", "phrase_zero_ratio_exceeded",
                    "phrase_group_limit_exceeded", "phrase_resolution_limit"}
                if (stage != "mux" or generation["protocol"] != "managed_mlx"
                        or not isinstance(error, AlignmentEvidenceError) or error.reason not in eligible):
                    return
                check_inputs()
                saved = folder.read(raw_name)
                raw = saved.get("raw_response")
                if (saved.get("schema") != VERSION or saved.get("status") != "received_invalid_response"
                        or saved.get("identity") != identity or saved.get("key") != key
                        or not isinstance(raw, dict) or saved.get("raw_sha256") != digest(raw)):
                    _fail(stage, "短句对齐原响应身份或摘要无效，未提交上下文请求")
                # Revalidate the exact retained native data independently of
                # the broad error reason. Only complete, finite, ordered text
                # whose sole strict failure is a real in-PCM lexical zero may
                # trigger a different context request.
                from yt2zh.backends.forced_aligner import _response_words
                from yt2zh.alignment_resolution import project_native_bounds, resolve_native_words, AlignmentResolutionError
                native = _response_words(raw)
                try:
                    projected, _ = project_native_bounds(native, pcm["frames"] / pcm["sample_rate"],
                        quantum_ms=getattr(getattr(backend, "client", None), "timestamp_quantum_ms", 80))
                    resolve_native_words(projected, text, pcm["frames"] / pcm["sample_rate"], strict_words=True)
                except AlignmentResolutionError as verified:
                    if verified.reason != "zero_duration_token": return
                else: return
                if not any(isinstance(item, dict)
                           and type(item.get("start", item.get("start_time"))) in (int,float)
                           and type(item.get("end", item.get("end_time"))) in (int,float)
                           and item.get("start", item.get("start_time")) == item.get("end", item.get("end_time"))
                           and 0 <= item.get("start", item.get("start_time")) <= pcm["frames"] / pcm["sample_rate"]
                           and normalized_text(item.get("text", item.get("word", ""))) for item in native):
                    return
                rows = _journal_guard(ctx, stage, operation, missing=False)
                if (any(row["state"] in {"sent", "unknown"} for row in rows)
                        or not rows or rows[-1]["state"] not in {"received", "completed"}):
                    raise RequestReplayBlocked(stage)
                error.received_alignment_key = key

            if folder.exists(filename):
                value = folder.read(filename)
                if (type(value.get("schema")) is not int or value["schema"] != VERSION
                        or value.get("key") != key or value.get("identity") != identity
                        or not isinstance(value.get("raw_response"), dict)
                        or value.get("raw_sha256") != digest(value["raw_response"])
                        or value.get("payload_sha256") != digest({"words": value.get("words"), "raw_response": value["raw_response"]})):
                    _fail(stage, "已保存对齐对象的身份或响应摘要不匹配；未自动重发")
                words = validate_alignment_words(value.get("words"), text, pcm["frames"] / pcm["sample_rate"])
                grouped_tokens = value.get("grouped_tokens", 0)
                if type(grouped_tokens) is not int or grouped_tokens < 0:
                    _fail(stage, "已保存对齐对象的词组证据无效")
                if generation["protocol"] == "managed_mlx":
                    decoded = backend.decode_response(value["raw_response"], text, pcm["frames"] / pcm["sample_rate"])
                    if decoded.words != words or decoded.grouped_tokens != grouped_tokens:
                        _fail(stage, "已保存对齐词表不能从原始响应验证")
                    if value.get("resolution", decoded.resolution) != decoded.resolution:
                        _fail(stage, "已保存对齐对象的原始粒度证据无效")
                    expected_policy = ("phrase_model_envelope_v1" if decoded.resolution and decoded.resolution.get("mode") == "mixed_word_and_phrase" else "touching_word_groups_v1" if grouped_tokens else "native_positive_words")
                    if value.get("resolution_policy", expected_policy) != expected_policy:
                        _fail(stage, "已保存对齐对象的时间粒度声明无效")
                check_inputs()
                return KnownTextAlignment(words, True, key, grouped_tokens, resolution=decoded.resolution if generation["protocol"] == "managed_mlx" else None)
            matching = _journal_guard(ctx, stage, operation, missing=False)
            raw_prefix = "response_" + key + "_"
            retained = [name for name in os.listdir(folder.fd) if name.startswith(raw_prefix)]
            if (generation["protocol"] == "managed_mlx" and len(retained) == 1
                    and any(row["state"] in {"received", "completed"} for row in matching)):
                # A complete, retained reply with an adjacent zero-width token
                # can be interpreted at coarser word-group resolution. This is
                # local response recovery, never another inference submission.
                saved = folder.read(retained[0])
                raw = saved.get("raw_response")
                if (type(saved.get("schema")) is int and saved["schema"] == VERSION
                        and saved.get("status") == "received_invalid_response" and saved.get("identity") == identity
                        and saved.get("key") == key and isinstance(raw, dict) and saved.get("raw_sha256") == digest(raw)):
                    alternate = normalized_recovery(raw)
                    if alternate is not None: return alternate
                    try:
                        recovered = backend.decode_response(raw, text, pcm["frames"] / pcm["sample_rate"])
                    except AlignmentEvidenceError as error:
                        mark_received_zero(error, retained[0])
                        raise
                    if recovered.grouped_tokens > 0 or recovered.resolution and recovered.resolution.get("boundary_projections"):
                        check_inputs()
                        payload = {"words": [word.model_dump() for word in recovered.words], "raw_response": raw}
                        folder.publish(filename, {"schema": VERSION, "key": key, "identity": identity, **payload,
                            "grouped_tokens": recovered.grouped_tokens, "resolution_policy": "phrase_model_envelope_v1" if recovered.resolution and recovered.resolution.get("mode") == "mixed_word_and_phrase" else "touching_word_groups_v1" if recovered.grouped_tokens else "native_positive_words",
                            "resolution": recovered.resolution,
                            "raw_sha256": digest(raw), "payload_sha256": digest(payload)})
                        check_inputs()
                        ctx.emit({"type": "log", "level": "warn", "stage": stage,
                            "message": "已从完整原响应恢复时间定位，未重新请求；粒度与边界处理已记入报告" +
                                ("；词组或短语内不提供独立词时" if recovered.grouped_tokens else "")})
                        return KnownTextAlignment(recovered.words, True, key, recovered.grouped_tokens, resolution=recovered.resolution)
            matching = _journal_guard(ctx, stage, operation, missing=True)
            if retained and (not matching or any(not row.get("retry_authorized", False) for row in matching)):
                raise RequestReplayBlocked(stage)
            if len(retained) >= 32:
                _fail(stage, "该对齐输入已保留过多响应；未追加请求")
            check_inputs()
            _require_transport_journal(ctx, backend, stage)
            snapshot_name = ".alignment-audio-" + uuid.uuid4().hex + ".wav"
            fd = os.open(snapshot_name, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=folder.fd)
            with os.fdopen(fd, "w+b") as stream:
                with wave.open(stream, "wb") as target:
                    target.setparams((1, 2, pcm["sample_rate"], 0, "NONE", "not compressed"))
                    for chunk in chunks: target.writeframesraw(chunk)
                stream.flush(); os.fsync(stream.fileno())
            snapshot = ctx.job_dir / OBJECTS / snapshot_name
            snapshot_stamp = _regular(os.stat(snapshot_name, dir_fd=folder.fd, follow_symlinks=False), stage)

            def capture(raw, status):
                # Even cancellation or a directory replacement after HTTP must
                # retain bytes in the original held owned directory.
                raw_name = raw_prefix + uuid.uuid4().hex + ".json"
                folder.publish(raw_name, {"schema": VERSION, "key": key, "identity": identity,
                     "status": status, "raw_response": raw, "raw_sha256": digest(raw)}, check_path=False)
                return raw_name

            check_inputs()
            try:
                with request_scope(ctx, operation, stage):
                    result = backend.align(snapshot, text, generation["language"])
            except BaseException as error:
                raw = getattr(error, "raw_response", None)
                raw_name = capture(raw, "received_invalid_response") if isinstance(raw, dict) else None
                if isinstance(raw, dict) and getattr(error, "response_received", False):
                    alternate = normalized_recovery(raw)
                    if alternate is not None: return alternate
                propagate_unknown(error, stage)
                if isinstance(error, StageError): error.stage = stage
                if raw_name is not None: mark_received_zero(error, raw_name)
                raise
            if not isinstance(result, AlignmentResult) or not isinstance(result.raw_response, dict):
                _fail(stage, "对齐后端未返回已知正文词表及原始响应", "ALIGNMENT_EVIDENCE_INVALID")
            capture(result.raw_response, "received")
            words = validate_alignment_words(result.words, text, pcm["frames"] / pcm["sample_rate"])
            check_inputs()
            if _regular(os.stat(snapshot_name, dir_fd=folder.fd, follow_symlinks=False), stage) != snapshot_stamp:
                _fail(stage, "已提交的完整PCM快照发生变化；未发布")
            payload = {"words": [word.model_dump() for word in words], "raw_response": result.raw_response}
            folder.publish(filename, {"schema": VERSION, "key": key, "identity": identity,
                **payload, "grouped_tokens": result.grouped_tokens, "resolution_policy": "phrase_model_envelope_v1" if result.resolution and result.resolution.get("mode") == "mixed_word_and_phrase" else "touching_word_groups_v1" if result.grouped_tokens else "native_positive_words",
                "resolution": result.resolution,
                "raw_sha256": digest(result.raw_response), "payload_sha256": digest(payload)})
            check_inputs()
            return KnownTextAlignment(words, False, key, result.grouped_tokens, resolution=result.resolution)
        finally:
            if snapshot_name is not None:
                try: os.unlink(snapshot_name, dir_fd=folder.fd)
                except FileNotFoundError: pass
            folder.close()
    except StageError as error:
        error.stage = stage
        raise
    except OSError as error:
        raise StageError("ALIGNMENT_CACHE_INVALID", "对齐对象读取或发布失败；原响应保留，未自动重发", stage) from error


def align_known_text(ctx, audio: Path, text: str, language: str, *, stage: str,
                     expected_audio_stamp: tuple[int, int, int, int, int] | None = None,
                     expected_job_identity: tuple[int, int] | None = None) -> list[Word]:
    return list(align_known_text_result(ctx, audio, text, language, stage=stage,
                expected_audio_stamp=expected_audio_stamp, expected_job_identity=expected_job_identity).words)
