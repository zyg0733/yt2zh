"""Subtitle timing derived from complete rendered audio, never invented words.

The default uses conservative activity bounds inside each already placed PCM.
Optional second-pass ASR requires genuine, complete word timestamps and exact
recognized-content coverage. It never replaces the saved or spoken translation.
"""
from __future__ import annotations

from array import array
from dataclasses import asdict
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import tempfile
import uuid
import wave

from yt2zh import review, subtitles, wavutil
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.generation_identity import file_digest
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest, request_scope, propagate_unknown
from yt2zh.schemas import Segment
from yt2zh.timing_evidence import normalized_text, require_word_timing

REPORT = "07_subtitle_timing.json"
OBJECTS = "07_subtitle_objects"
VERSION = 1
HOP_SECONDS = .01
PADDING_SECONDS = .08


def _fail(message, code="SUBTITLE_TIMING_UNAVAILABLE"):
    raise StageError(code, message, "mux")


def _cancel(ctx):
    if ctx.is_canceled():
        raise JobCanceledError()


def _normal(text):
    return normalized_text(text)


def _regular(path, limit=16 * 1024 * 1024):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
        _fail("字幕定位文件含链接、非普通文件或超限内容；原文件保留")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def activity_bounds(pcm: array, rate: int) -> tuple[int, int, str]:
    """Audible-activity heuristic with padding; not VAD or forced alignment."""
    if type(rate) is not int or rate <= 0 or not pcm:
        _fail("字幕定位缺少完整PCM")
    peak = max(map(abs, pcm), default=0)
    if not peak:
        return 0, len(pcm), "rendered_pcm"
    threshold = max(8., min(128., peak * .002))
    hop = max(1, round(rate * HOP_SECONDS))
    active = []
    for start in range(0, len(pcm), hop):
        frame = pcm[start:start + hop]
        if math.sqrt(sum(x*x for x in frame) / len(frame)) >= threshold:
            active.append((start, start + len(frame)))
    if not active:
        return 0, len(pcm), "rendered_pcm"
    padding = math.ceil(rate * PADDING_SECONDS)
    return max(0, active[0][0] - padding), min(len(pcm), active[-1][1] + padding), "acoustic_activity"


def _word_bounds(segments, expected_text, duration):
    try:
        require_word_timing(segments, duration)
    except StageError as error:
        error.stage = "mux"
        raise
    words = [word for seg in segments for word in seg.words if _normal(word.text)]
    if not words or _normal("".join(w.text for w in words)) != _normal(expected_text):
        _fail("配音后二次识别与实际采用译文不一致；请校对该句，未覆盖译文或自动重配", "SUBTITLE_TEXT_MISMATCH")
    return words[0].start, words[-1].end


def _no_uncertain(job):
    if any(row["stage"] == "mux" and row["state"] in {"sent", "unknown"}
           and not row.get("retry_authorized", False)
           for row in RequestJournal(job)._data["attempts"]):
        raise RequestReplayBlocked("mux")


def _asr_identity(ctx, pcm, text, rate):
    backend = ctx.backends.asr
    client = getattr(backend, "client", None)
    return {"schema": VERSION, "pcm_sha256": hashlib.sha256(pcm.tobytes()).hexdigest(),
            "sample_rate": rate, "text_sha256": digest(text),
            "role": ctx.options.services.role_fingerprint("asr"),
            "backend": type(backend).__module__ + "." + type(backend).__qualname__,
            "client": {name: getattr(client, name, None) for name in ("provider", "origin", "base_url")},
            "model": getattr(backend, "model", None), "max_tokens": getattr(backend, "max_tokens", None),
            "language": "auto", "prompt": None, "required_timing": "word"}


def _directory_identity(ctx):
    try:
        folder = review._safe_relative(ctx.job_dir, OBJECTS)
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode):
            _fail("字幕定位目录发生变化；未发布")
        return info.st_dev, info.st_ino
    except (OSError, review.ReviewError):
        _fail("字幕定位目录缺失或包含链接；未发布")


def _publish_object(path, value, ctx):
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    if len(payload) > 16 * 1024 * 1024:
        _fail("配音字幕回执超限；未发布")
    folder_identity = _directory_identity(ctx)
    fd, name = tempfile.mkstemp(prefix=".subtitle-receipt-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload); stream.flush(); os.fsync(stream.fileno())
        _cancel(ctx)
        if _directory_identity(ctx) != folder_identity:
            _fail("字幕定位目录在发布期间变化；未覆盖")
        try:
            os.link(temporary, path, follow_symlinks=False)
        except FileExistsError:
            _fail("字幕定位对象发布冲突；未覆盖")
        descriptor = os.open(path.parent, os.O_RDONLY)
        try: os.fsync(descriptor)
        finally: os.close(descriptor)
    finally:
        try:
            if _directory_identity(ctx) == folder_identity:
                temporary.unlink(missing_ok=True)
        except StageError:
            pass


def _second_pass(ctx, segment, pcm, rate):
    _no_uncertain(ctx.job_dir)
    backend = ctx.backends.asr
    generate = getattr(backend, "transcribe_subtitles", None)
    if not callable(generate):
        _fail("当前转写服务未提供配音后词级字幕定位能力；请配置支持真实词时间的外部服务")
    identity = _asr_identity(ctx, pcm, segment.text_zh or "", rate)
    key = digest(identity)
    operation = "subtitle:" + str(segment.id) + ":" + key
    folder = review._safe_relative(ctx.job_dir, OBJECTS)
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        _fail("字幕定位对象目录不安全")
    path = folder / ("asr_" + key + ".json")
    if path.exists() or path.is_symlink():
        try:
            before = _regular(path)
            value = review.read_json(path)
            if (value.get("schema") != VERSION or value.get("key") != key
                    or value.get("identity") != identity or not isinstance(value.get("segments"), list)):
                _fail("配音字幕缓存身份不匹配；未自动重新提交")
            for item in value["segments"]:
                if (not isinstance(item, dict) or any(type(item.get(k)) not in (int, float) for k in ("start", "end"))
                        or not isinstance(item.get("words"), list)
                        or any(not isinstance(word, dict) or any(type(word.get(k)) not in (int,float) for k in ("start","end"))
                               for word in item["words"])):
                    _fail("配音字幕缓存时间类型无效；未重新提交")
            values = [Segment.model_validate(item) for item in value["segments"]]
            bounds = _word_bounds(values, segment.text_zh or "", len(pcm)/rate)
            if _regular(path) != before or _asr_identity(ctx, pcm, segment.text_zh or "", rate) != identity:
                _fail("配音字幕缓存读取期间输入发生变化")
            _cancel(ctx)
            return bounds, "hit"
        except (ValueError, OSError, TypeError, KeyError, review.ReviewError):
            _fail("配音字幕缓存损坏；原文件保留，未自动重新提交")
    # Filenames in multipart bodies may change after a crash. The durable
    # operation identity, not a fresh transport hash, decides replay safety.
    if any(row["stage"] == "mux" and row["operation_hash"] == digest(["mux", operation])
           and row["state"] in {"sent", "unknown", "received", "completed"}
           and not row.get("retry_authorized", False)
           for row in RequestJournal(ctx.job_dir)._data["attempts"]):
        raise RequestReplayBlocked("mux")
    folder.mkdir(mode=0o700, exist_ok=True)
    folder_identity = _directory_identity(ctx)
    fd, name = tempfile.mkstemp(prefix=".subtitle-input-", suffix=".wav", dir=folder)
    os.close(fd)
    temporary = Path(name)
    try:
        wavutil.write_wav(temporary, pcm, rate)
        _cancel(ctx)
        try:
            with request_scope(ctx, operation, "mux"):
                values = generate(temporary)
        except Exception as error:
            propagate_unknown(error, "mux")
            if isinstance(error, StageError):
                error.stage = "mux"
            raise
        _cancel(ctx)
        if _directory_identity(ctx) != folder_identity:
            _fail("字幕定位目录在识别期间变化；未发布")
        bounds = _word_bounds(values, segment.text_zh or "", len(pcm)/rate)
        if _asr_identity(ctx, pcm, segment.text_zh or "", rate) != identity:
            _fail("字幕定位服务配置在执行期间变化；未发布")
        value = {"schema": VERSION, "key": key, "identity": identity,
                 "segments": [seg.model_dump() for seg in values]}
        if path.exists() or path.is_symlink():
            _fail("字幕定位对象发布冲突；未覆盖")
        _publish_object(path, value, ctx)
        return bounds, "generated"
    finally:
        try:
            if _directory_identity(ctx) == folder_identity:
                temporary.unlink(missing_ok=True)
        except StageError:
            pass


def _forced_configuration(ctx):
    backend = getattr(ctx.backends, "aligner", None)
    client = getattr(backend, "client", None)
    result = {"role": ctx.options.services.alignment_fingerprint(),
            "backend": type(backend).__module__ + "." + type(backend).__qualname__,
            "model": getattr(backend, "model", None), "protocol": getattr(backend, "protocol", None),
            "client": {key: getattr(client, key, None) for key in ("provider", "origin", "base_url")},
            "language": ctx.options.services.roles["tts"].language or "zh"}
    if getattr(backend, "protocol", None) == "managed_mlx": result["resolution_policy"] = getattr(backend, "resolution_policy", "word_groups")
    return result


def _forced_pass(ctx, segment, pcm, rate, *, allow_text_derivation=True):
    from yt2zh.forced_alignment import align_known_text_result
    # The object identity uses complete PCM, not this transient WAV filename.
    directory_fd = os.open(ctx.job_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    directory = os.fstat(directory_fd)
    directory_identity = directory.st_dev, directory.st_ino
    name = ".forced-subtitle-" + uuid.uuid4().hex + ".wav"
    path = ctx.job_dir / name
    fd, file_identity = None, None
    try:
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd)
        opened = os.fstat(fd); file_identity = opened.st_dev, opened.st_ino
        stream = os.fdopen(fd, "wb"); fd = None
        with stream:
            with wave.open(stream, "wb") as output:
                output.setnchannels(1); output.setsampwidth(2); output.setframerate(rate)
                output.writeframes(pcm.tobytes())
            stream.flush(); os.fsync(stream.fileno())
        before = _regular(path, 100 * 1024 * 1024)
        parent = ctx.job_dir.lstat()
        if before[:2] != file_identity or (parent.st_dev, parent.st_ino) != directory_identity:
            _fail("对齐片段目录或文件在打开期间变化；未提交")
        result = align_known_text_result(ctx, path, segment.text_zh or "",
                                        ctx.options.services.roles["tts"].language or "zh", stage="mux",
                                        expected_audio_stamp=before,
                                        expected_job_identity=directory_identity,
                                        allow_text_derivation=allow_text_derivation)
        if _regular(path, 100 * 1024 * 1024) != before:
            _fail("对齐期间完整配音片段发生变化；未发布")
        return result
    finally:
        if fd is not None:
            os.close(fd)
        try:
            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if stat.S_ISREG(current.st_mode) and (current.st_dev, current.st_ino) == file_identity:
                os.unlink(name, dir_fd=directory_fd)
        except OSError:
            pass
        finally:
            os.close(directory_fd)


def generate(ctx, aligned):
    """Build the independent subtitle axis without editing any 04/05/06 PCM."""
    job = ctx.job_dir
    word_mode = bool(ctx.options.realign_subtitles)
    forced_mode = getattr(ctx.options, "forced_alignment", None)
    if word_mode and forced_mode is not None:
        _fail("已知文本强制对齐与二次ASR模式不能同时启用")
    aligned_identity = digest(aligned.model_dump())
    configuration = (_forced_configuration(ctx) if forced_mode is not None else
                     _asr_identity(ctx, array("h"), "", 16000) if word_mode else None)
    audio = review._safe_relative(job, aligned.dubbed_path)
    aligned_path = review._safe_relative(job, "06_aligned.json")
    _regular(audio, 2 * 1024 * 1024 * 1024)
    inputs = {"audio_sha256": file_digest(audio), "alignment_sha256": file_digest(aligned_path)}
    try:
        revision = review.revision(job)
    except review.ReviewError as error:
        if error.code != "REVIEW_NOT_READY":
            raise
        revision = None  # Independent stage producers may not have a review document.
    nominal, issues = subtitles.make_cues(aligned.segments, aligned.duration)
    by_id = {seg.id: seg for seg in aligned.segments}
    raw_alignment = review.read_json(aligned_path)
    window_timing = raw_alignment.get("_window_timing", {})
    placements = {item["id"]: item for item in window_timing.get("placements", [])}
    cues, evidence, word_cues = [], [], []
    counts = {"generated": 0, "hits": 0}
    _no_uncertain(job)
    with wave.open(str(audio), "rb") as stream:
        rate, width, channels = stream.getframerate(), stream.getsampwidth(), stream.getnchannels()
        if rate <= 0 or width != 2 or channels != 1 or stream.getcomptype() != "NONE":
            _fail("字幕定位要求完整单声道PCM16音轨")
        total = stream.getnframes()
        for cue in nominal:
            _cancel(ctx)
            segment = by_id[cue.segment_id]
            source_start = segment.rendered_start if segment.rendered_start is not None else segment.start
            source_end = segment.rendered_end if segment.rendered_end is not None else segment.end
            first, last = round(source_start * rate), round(source_end * rate)
            placement = placements.get(cue.segment_id)
            if placement is not None and (window_timing.get("sample_rate") != rate
                    or placement.get("start_frame") != first or placement.get("end_frame") != last):
                _fail("字幕定位的完整配音帧与实际排布清单不一致")
            if not 0 <= first < last <= total:
                _fail("字幕定位的完整配音帧超出音轨")
            stream.setpos(first)
            raw = stream.readframes(last-first)
            if last <= first or len(raw) != (last-first)*2:
                _fail("配音字幕对应的完整PCM范围缺失或截断")
            pcm = array("h"); pcm.frombytes(raw)
            observed_words = None
            if forced_mode is not None:
                from yt2zh.alignment_contracts import AlignmentEvidenceError
                try:
                    result = _forced_pass(ctx, segment, pcm, rate)
                except AlignmentEvidenceError as error:
                    key = getattr(error, "received_alignment_key", None)
                    if (getattr(ctx.backends.aligner, "protocol", None) != "managed_mlx"
                            or not isinstance(key, str) or len(key) != 64
                            or not 0 < len(_normal(segment.text_zh or "")) <= 8):
                        error.message = f"第 {segment.id} 句：" + error.message
                        error.args = (error.message,)
                        raise
                    from yt2zh.subtitle_context_alignment import recover, ContextAlignmentError
                    def context_guard():
                        _cancel(ctx)
                        current_revision = review.revision(job) if revision is not None else None
                        if (current_revision != revision or inputs != {"audio_sha256": file_digest(audio), "alignment_sha256": file_digest(aligned_path)}
                                or digest(aligned.model_dump()) != aligned_identity
                                or _forced_configuration(ctx) != configuration):
                            _fail(f"第 {segment.id} 句上下文输入或配置变化；未提交或发布")
                    try:
                        result = recover(ctx, aligned, window_timing, segment.id, rate, total, stream, key, context_guard)
                    except ContextAlignmentError as context_error:
                        _fail(f"第 {segment.id} 句完整上下文没有提供严格落在本句内的定位（{context_error.reason}）；原音轨与响应保留")
                    except StageError as context_error:
                        context_error.message = f"第 {segment.id} 句上下文：" + context_error.message
                        context_error.args = (context_error.message,)
                        raise
                observed_words = [word for word in result.words if _normal(word.text)]
                if not observed_words:
                    _fail("强制对齐没有返回覆盖正文的发声词；原始响应保留")
                counts["hits" if result.cache_hit else "generated"] += 1
                a, b, source = (math.floor(observed_words[0].start*rate),
                                math.ceil(observed_words[-1].end*rate), "forced_alignment")
                from yt2zh.word_timeline import words_to_cues
                projected = words_to_cues(cue.translated, result.words, cue.segment_id,
                                          offset_seconds=first/rate)
                word_cues.extend(projected)
            elif word_mode:
                (a, b), source = _second_pass(ctx, segment, pcm, rate)
                counts["hits" if source == "hit" else "generated"] += 1
                a, b, source = math.floor(a*rate), math.ceil(b*rate), "service_words"
            else:
                a, b, source = activity_bounds(pcm, rate)
            # Round outwards; do not cross this complete placement or its neighbour.
            start = max(cue.start_ms, math.floor((first+a)*1000/rate))
            end = min(cue.end_ms, math.ceil((first+b)*1000/rate))
            if end <= start:
                _fail("配音字幕的可用定位范围无效")
            cues.append(subtitles.Cue(cue.segment_id, start, end, cue.original, cue.translated))
            evidence.append({"segment_id": cue.segment_id, "source": source,
                             "start_ms": start, "end_ms": end,
                             "placement_start_ms": cue.start_ms, "placement_end_ms": cue.end_ms,
                             "placement_start_frame": first, "placement_end_frame": last,
                             "sample_rate": rate,
                             "complete_pcm_sha256": hashlib.sha256(raw).hexdigest()})
            if observed_words is not None:
                evidence[-1].update(words=[word.model_dump() for word in result.words],
                                    alignment_object_key=result.key,
                                    timing_resolution=result.resolution.get("mode") if result.resolution else "word_groups" if result.grouped_tokens else "words",
                                    grouped_tokens=result.grouped_tokens, resolution_evidence=result.resolution)
                if getattr(result, "context_alignment", None) is not None:
                    evidence[-1]["context_alignment"] = result.context_alignment
                if result.grouped_tokens:
                    issues.append({"code": "ALIGNMENT_PHRASE_TIMING" if result.resolution and result.resolution.get("mode") == "mixed_word_and_phrase" else "ALIGNMENT_GROUPED_TOKENS", "severity": "warning", "stage": "mux", "segment_id": cue.segment_id})
                if result.resolution and result.resolution.get("boundary_projections"):
                    issues.append({"code": "ALIGNMENT_TIMESTAMP_PROJECTED", "severity": "warning", "stage": "mux", "segment_id": cue.segment_id})
            ctx.emit({"type": "progress", "stage": "mux", "done": len(cues), "total": len(nominal),
                      "message": ("按已知实际中文强制对齐完整配音" if forced_mode is not None else
                                  "配音后字幕词时校验" if word_mode else
                                  "按完整配音定位字幕句级声学边界，非逐词对齐")})
    _cancel(ctx)
    if inputs != {"audio_sha256": file_digest(audio), "alignment_sha256": file_digest(aligned_path)}:
        _fail("字幕定位期间实际音轨或对齐清单发生变化；未发布")
    try: current_revision = review.revision(job)
    except review.ReviewError as error:
        if error.code != "REVIEW_NOT_READY": raise
        current_revision = None
    if (current_revision != revision or word_mode != bool(ctx.options.realign_subtitles)
            or forced_mode != getattr(ctx.options, "forced_alignment", None)
            or digest(aligned.model_dump()) != aligned_identity
            or (forced_mode is not None and _forced_configuration(ctx) != configuration)
            or word_mode and _asr_identity(ctx, array("h"), "", 16000) != configuration):
        _fail("字幕定位期间译文、模式或服务配置发生变化；未发布")
    report = {"schema_version": 1, "policy_version": VERSION, "revision": revision, **inputs,
              "method": ("forced_alignment" if forced_mode is not None else
                         "service_words" if word_mode else "conservative_pcm_activity"),
              "word_alignment": word_mode or forced_mode is not None, "second_pass_cache": counts,
              "scope": "subtitle_timing_not_translation_voice_or_listening_certification",
              "cues": [asdict(cue) for cue in cues], "segments": evidence}
    if forced_mode is not None:
        from yt2zh.word_timeline import valid_cues
        if not valid_cues(word_cues, report["cues"], translated=True):
            _fail("逐词时间与当前字幕正文或范围不一致；未发布")
        report.update(word_cues=word_cues, alignment_configuration=configuration)
        report["independent_word_timing_complete"] = all(row.get("timing_resolution") == "words" for row in evidence)
        report["timing_resolution"] = ("mixed_word_and_phrase" if any(row.get("timing_resolution") == "mixed_word_and_phrase" for row in evidence) else "word_groups" if any(row.get("grouped_tokens") for row in evidence) else "words")
    review.atomic_json(review._safe_relative(job, REPORT), report)
    return cues, issues


def _source_cues(segments):
    clean = [segment.model_copy(update={"rendered_start": None, "rendered_end": None}) for segment in segments]
    return subtitles.make_cues(clean)


def generate_source_intervals(ctx, segments, revision):
    """Record source cue intervals for an SRT task without consulting audio."""
    _cancel(ctx)
    cues, issues = _source_cues(segments)
    if review.revision(ctx.job_dir) != revision:
        _fail("字幕导出期间译文发生变化；未发布")
    value = {"schema_version": 1, "policy_version": VERSION, "revision": revision,
             "method": "source_intervals", "word_alignment": False,
             "scope": "subtitle_timing_not_translation_voice_or_listening_certification",
             "cues": [asdict(cue) for cue in cues], "segments": [
                 {"segment_id": cue.segment_id, "source": "source_interval", "start_ms": cue.start_ms,
                  "end_ms": cue.end_ms} for cue in cues]}
    review.atomic_json(review._safe_relative(ctx.job_dir, REPORT), value)
    return cues, issues


def _current_source_intervals(job, revision, value):
    from yt2zh.schemas import TranslationArtifact

    document = review.load_document(job)
    artifact = TranslationArtifact.model_validate(document)
    cues, issues = _source_cues(artifact.segments)
    if (issues or not cues or value.get("schema_version") != 1 or value.get("policy_version") != VERSION
            or value.get("revision") != revision or review.digest(document) != revision
            or value.get("word_alignment") is not False
            or value.get("cues") != [asdict(cue) for cue in cues]
            or value.get("segments") != [{"segment_id": cue.segment_id, "source": "source_interval",
                                        "start_ms": cue.start_ms, "end_ms": cue.end_ms} for cue in cues]):
        return None
    return value


def current_report(job: Path, revision: str):
    """Pure receipt-bound projection. Missing evidence remains unavailable."""
    receipt = review._receipt_data(job)["stages"].get("mux")
    if (not isinstance(receipt, dict) or receipt.get("revision") != revision
            or REPORT not in receipt.get("files", {}) or not review._valid_receipt(job, receipt)):
        return None
    try:
        value = review.read_json(review._safe_relative(job, REPORT))
        if value.get("method") == "source_intervals":
            result = _current_source_intervals(job, revision, value)
            return result if review._valid_receipt(job, receipt) else None
        if (value.get("schema_version") != 1 or value.get("policy_version") != VERSION
                or value.get("revision") != revision or value.get("audio_sha256") != file_digest(job/"06_dubbed.wav")
                or value.get("alignment_sha256") != file_digest(job/"06_aligned.json")
                or value.get("method") not in {"service_words", "forced_alignment", "conservative_pcm_activity"}
                or type(value.get("word_alignment")) is not bool
                or value["word_alignment"] != (value["method"] in {"service_words", "forced_alignment"})
                or not isinstance(value.get("cues"), list) or not isinstance(value.get("segments"), list)
                or len(value["cues"]) != len(value["segments"])):
            return None
        previous = 0
        for cue in value["cues"]:
            if (set(cue) != {"segment_id", "start_ms", "end_ms", "original", "translated"}
                    or any(type(cue.get(k)) is not int for k in ("segment_id", "start_ms", "end_ms"))
                    or cue["segment_id"] < 1 or cue["start_ms"] < previous or cue["end_ms"] <= cue["start_ms"]
                    or not isinstance(cue["original"], str) or not isinstance(cue["translated"], str)):
                return None
            previous = cue["end_ms"]
        for cue, row in zip(value["cues"], value["segments"]):
            if (not isinstance(row, dict) or row.get("segment_id") != cue["segment_id"]
                    or row.get("start_ms") != cue["start_ms"] or row.get("end_ms") != cue["end_ms"]
                    or any(type(row.get(k)) is not int for k in
                           ("placement_start_frame", "placement_end_frame", "sample_rate", "placement_start_ms", "placement_end_ms"))
                    or not 0 <= row["placement_start_frame"] < row["placement_end_frame"]
                    or row["sample_rate"] <= 0 or row["placement_start_ms"] > cue["start_ms"]
                    or row["placement_end_ms"] < cue["end_ms"]
                    or row.get("source") not in ({"forced_alignment"} if value["method"] == "forced_alignment" else
                                                 {"service_words"} if value["word_alignment"] else
                                                 {"rendered_pcm", "acoustic_activity"})):
                return None
        if value["method"] == "forced_alignment":
            from yt2zh.word_timeline import valid_cues
            if not valid_cues(value.get("word_cues"), value["cues"], translated=True):
                return None
        return value if review._valid_receipt(job, receipt) else None
    except (OSError, ValueError, TypeError, KeyError, review.ReviewError):
        return None
