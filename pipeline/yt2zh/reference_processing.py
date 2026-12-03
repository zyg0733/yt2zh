"""Bounded reference DSP and immutable inputs; no inference or task mutation.

Preview is entirely in memory. prepare_save/prepare_undo return options for the
single-writer task use case to commit after retaining previous outputs.
"""
from __future__ import annotations

from array import array
import base64
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import wave

from yt2zh import media_inspection as media, reference_audio, review
from yt2zh.generation_identity import file_digest
from yt2zh.schemas import JobOptions

DIRECTORY = ".reference-processing"
MAX_WAV = 2 * 1024 * 1024
MAX_DESCRIPTOR = 32768
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_SCOPE = "reference_processing_preview_not_voice_quality"
_SLOTS = threading.BoundedSemaphore(2)


def _fail(message="参考处理记录或音频已变化，请重新选择原始参考", code="REFERENCE_PROCESSING_INVALID", status=422):
    raise review.ReviewError(code, message, status)


def validate_recipe(value) -> dict:
    if (not isinstance(value, dict) or set(value) != {"version", "normalize_peak", "trim_edges"}
            or type(value["version"]) is not int or value["version"] != 1
            or any(type(value[key]) is not bool for key in ("normalize_peak", "trim_edges"))):
        _fail("参考处理参数无效或版本不支持")
    return dict(value)


def _text(value):
    if value is not None:
        if (not isinstance(value, str) or len(value) > 4096 or "\0" in value
                or any(0xD800 <= ord(c) <= 0xDFFF for c in value)):
            _fail("参考文字必须为不超过4096字的有效文本")
        value = value.strip() or None
    return value


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _wav(pcm, rate, channels):
    out = io.BytesIO()
    with wave.open(out, "wb") as stream:
        stream.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        stream.writeframes(pcm)
    value = out.getvalue()
    if len(value) > MAX_WAV:
        _fail("本版处理仅支持不超过2MiB的短参考")
    return value


def _samples(pcm):
    values = array("h"); values.frombytes(pcm)
    if sys.byteorder != "little":
        values.byteswap()
    return values


def _audio(pcm, rate, channels, *, payload=True):
    values = _samples(pcm)
    if not values or len(pcm) % (2 * channels):
        _fail("参考PCM不完整")
    rms = math.sqrt(sum(x*x for x in values) / len(values))
    peak = max(abs(x) for x in values)
    if rms < 100:
        _fail("参考声音太弱或静音，未用于处理")
    wav = _wav(pcm, rate, channels)
    result = {"wav_sha256": _hash(wav), "pcm_sha256": _hash(pcm),
              "frames": len(values) // channels, "sample_rate": rate, "channels": channels,
              "peak_dbfs": 20 * math.log10(peak / 32768),
              "rms_dbfs": 20 * math.log10(rms / 32768),
              "clipped_samples": sum(x <= -32768 or x >= 32767 for x in values)}
    if payload:
        result["wav_base64"] = base64.b64encode(wav).decode("ascii")
    return result


def _read_selection(source, first, last, token):
    if (type(first) is not int or type(last) is not int or not 0 <= first < last
            or not isinstance(token, str) or not _SHA.fullmatch(token)):
        _fail("请选择有效参考选区并重新检查")
    path = media.resolve_source(source)
    before = media._signature(path)
    check = reference_audio.inspect_reference(str(path), start_frame=first, end_frame=last)
    if check["selection"]["token"] != token:
        _fail("参考文件或选区已变化，请重新检查", "REFERENCE_SELECTION_CHANGED", 409)
    if not check["usable"]:
        _fail("所选原始参考不可用，不能通过处理绕过检查")
    rate, channels = check["sample_rate"], check["channels"]
    if not 8000 <= rate <= 48000 or channels not in (1, 2) or (last-first)*channels*2 + 44 > MAX_WAV:
        _fail("本版处理支持8–48kHz、单/双通道、2MiB以内的16位PCM参考")
    with path.open("rb") as stream:
        bounded = media._BoundedWaveReader(stream, None)
        with wave.open(bounded, "rb") as audio:
            if (audio.getsampwidth(), audio.getframerate(), audio.getnchannels(), audio.getnframes()) != (
                    2, rate, channels, check["total_frames"]):
                _fail()
            bounded.bytes_left = MAX_WAV
            audio.setpos(first); pcm = audio.readframes(last-first)
    if (len(pcm) != (last-first)*channels*2 or media._signature(path) != before
            or _hash(pcm) != check["selection"]["pcm_sha256"]):
        _fail("参考读取期间发生变化", "REFERENCE_SELECTION_CHANGED", 409)
    return pcm, rate, channels


def transform(pcm: bytes, rate: int, channels: int, parameters: dict, *, is_canceled=None) -> tuple[bytes, dict]:
    media._check_cancel(is_canceled)
    parameters = validate_recipe(parameters)
    if (type(rate) is not int or not 8000 <= rate <= 48000 or type(channels) is not int
            or channels not in (1, 2) or not isinstance(pcm, bytes) or not pcm
            or len(pcm) % (channels*2) or len(pcm) > MAX_WAV-44 or len(pcm)//(channels*2) > 8*rate):
        _fail("处理输入不是支持的完整短PCM")
    original = _audio(pcm, rate, channels, payload=False)
    values = _samples(pcm); frames = len(values)//channels
    first, last = 0, frames
    if parameters["trim_edges"]:
        block = max(1, rate//100)
        active = []
        threshold = 32768 * 10 ** (-50/20)
        for start in range(0, frames, block):
            media._check_cancel(is_canceled)
            end = min(frames, start+block)
            active.append(any(math.sqrt(sum(values[i*channels+c]**2 for i in range(start, end))/(end-start))
                              > threshold for c in range(channels)))
        if not any(active):
            _fail("未找到可安全保留的参考区间，未处理")
        pad = rate//10
        first = max(0, active.index(True)*block-pad)
        last = min(frames, (len(active)-active[::-1].index(True))*block+pad)
    selected = values[first*channels:last*channels]
    gain = 1.0
    if parameters["normalize_peak"]:
        peak = max(abs(value) for value in selected)
        target = math.floor(32767 * 10 ** (-3/20))
        gain = min(target / peak, 10 ** (12/20))
        normalized = array("h")
        for offset in range(0, len(selected), 8192):
            media._check_cancel(is_canceled)
            normalized.extend(max(-32768, min(32767, int(math.copysign(math.floor(abs(value)*gain+0.5), value))))
                              for value in selected[offset:offset+8192])
        selected = normalized
    if sys.byteorder != "little":
        selected.byteswap()
    output = selected.tobytes()
    _audio(output, rate, channels, payload=False)
    warnings = []
    if original["clipped_samples"]:
        warnings.append("REFERENCE_ORIGINAL_CLIPPING_NOT_REPAIRED")
    if first or frames-last:
        warnings.append("REFERENCE_EDGE_TRIM_NOT_WORD_BOUNDARIES")
    media._check_cancel(is_canceled)
    return output, {"removed_start_frames": first, "removed_end_frames": frames-last,
                    "gain_db": 20*math.log10(gain), "warnings": warnings}


def _preview(job_dir: Path, record: dict, *, expected_token: str, source: str,
            start_frame: int, end_frame: int, text: str | None,
            selection_token: str, recipe: dict, is_canceled=None) -> dict:
    from yt2zh import reference_settings as settings
    parameters = validate_recipe(recipe)
    text = _text(text)
    current = settings.check_token(job_dir, record, expected_token)
    if not current["can_edit"]:
        _fail("请等待任务停止后处理参考", "REFERENCE_PROCESSING_NOT_READY", 409)
    options = JobOptions.model_validate(record["options"])
    path = media.resolve_source(source)
    if options.voice_ref_processing and (str(path) == options.voice_ref_path or path == job_dir / "05_ref.wav"):
        _fail("请使用保留的原始参考重新处理，不累计处理当前结果")
    if path.is_relative_to(job_dir):
        if path == job_dir / "05_ref.wav":
            snapshot = reference_audio.task_reference(job_dir)
            if snapshot["state"] != "current":
                _fail("任务参考尚未生成或已经过期，请先选择原始参考", "REFERENCE_PROCESSING_NOT_READY", 409)
            if (start_frame != 0
                    or end_frame != snapshot["inspection"]["total_frames"]
                    or selection_token != snapshot["inspection"]["selection"]["token"]):
                _fail("当前参考快照与候选不一致，请重新载入", "REFERENCE_SELECTION_CHANGED", 409)
        elif path != job_dir / "01_source.wav" and not settings.owned_reference(job_dir, str(path)):
            _fail("请选择原始输入或可信参考，不能直接处理任务中的普通产物")
    media._check_cancel(is_canceled)
    before = media._signature(path)
    pcm, rate, channels = _read_selection(source, start_frame, end_frame, selection_token)
    after, detail = transform(pcm, rate, channels, parameters, is_canceled=is_canceled)
    result = {"schema_version": 1, "scope": _SCOPE, "job_id": record["job_id"],
              "expected_token": expected_token, "selection_token": selection_token,
              "recipe": parameters, "text": text, "original": _audio(pcm, rate, channels),
              "processed": _audio(after, rate, channels), "changes_audio": pcm != after, **detail}
    identity = {key: value for key, value in result.items() if key not in ("original", "processed")}
    identity.update({key: {name: value for name, value in result[key].items() if name != "wav_base64"}
                     for key in ("original", "processed")})
    result["token"] = review.digest(identity)
    settings.check_token(job_dir, record, expected_token)
    try:
        if media._signature(path) != before:
            _fail("参考在处理期间发生变化，请重新检查后试听", "REFERENCE_SELECTION_CHANGED", 409)
    except OSError:
        _fail("参考在处理期间已不可用，请重新选择", "REFERENCE_SELECTION_CHANGED", 409)
    media._check_cancel(is_canceled)
    return result


def preview(job_dir: Path, record: dict, **request):
    if not _SLOTS.acquire(blocking=False):
        _fail("参考处理预览繁忙，请稍后重试", "REFERENCE_PROCESSING_BUSY", 409)
    try:
        return _preview(job_dir, record, **request)
    finally:
        _SLOTS.release()


def _sync(path, directory=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if directory else 0))
    try: os.fsync(fd)
    finally: os.close(fd)


def _publish(job_dir, directory, data, suffix):
    folder = review._safe_relative(job_dir, directory)
    folder.mkdir(mode=0o700, exist_ok=True)
    if not folder.is_dir():
        _fail()
    digest = _hash(data)
    target = review._safe_relative(job_dir, f"{directory}/{digest}{suffix}")
    if target.exists():
        review._regular(target)
        if target.read_bytes() != data:
            _fail("已有参考副本损坏，未覆盖")
    else:
        fd, name = tempfile.mkstemp(prefix=".processing-", dir=folder)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data); stream.flush(); os.fsync(stream.fileno())
            try: os.link(temporary, target, follow_symlinks=False)
            except FileExistsError:
                review._regular(target)
                if target.read_bytes() != data: _fail("已有参考副本损坏，未覆盖")
        finally:
            temporary.unlink(missing_ok=True)
    _sync(target); _sync(folder, True); _sync(job_dir, True)
    return target, digest


def _descriptor(job_dir: Path, options: JobOptions, *, full: bool):
    pointer = options.voice_ref_processing
    if pointer is None:
        return None
    path = review._safe_relative(job_dir, f"{DIRECTORY}/{pointer}.json")
    try:
        size = review._regular(path).st_size
        if size > MAX_DESCRIPTOR:
            _fail()
        raw = path.read_bytes()
    except OSError:
        _fail()
    if _hash(raw) != pointer:
        _fail()
    try:
        value = json.loads(raw)
        if (set(value) != {"schema_version", "job_id", "source_selection_token", "preview_token", "recipe", "text", "original",
                           "processed", "removed_start_frames", "removed_end_frames", "gain_db", "warnings"}
                or value["schema_version"] != 1 or type(value["schema_version"]) is not int
                or value["job_id"] != job_dir.name
                or validate_recipe(value["recipe"]) != value["recipe"] or _text(value["text"]) != value["text"]):
            _fail()
        if (any(not isinstance(value[key], str) or not _SHA.fullmatch(value[key])
                for key in ("source_selection_token", "preview_token"))
                or any(type(value[key]) is not int or value[key] < 0 for key in ("removed_start_frames", "removed_end_frames"))
                or type(value["gain_db"]) not in (float, int) or not math.isfinite(value["gain_db"])
                or not -96 <= value["gain_db"] <= 12.000000001
                or not isinstance(value["warnings"], list)
                or any(item not in {"REFERENCE_ORIGINAL_CLIPPING_NOT_REPAIRED", "REFERENCE_EDGE_TRIM_NOT_WORD_BOUNDARIES"}
                       for item in value["warnings"])):
            _fail()
        if any(value["original"][key] != value["processed"][key] for key in ("sample_rate", "channels")):
            _fail("处理描述改变了采样率或通道，未使用该参考")
        if value["original"]["frames"] - value["removed_start_frames"] - value["removed_end_frames"] != value["processed"]["frames"]:
            _fail()
        for key in ("original", "processed"):
            audio = value[key]
            if (not isinstance(audio, dict) or set(audio) != {"path", "wav_sha256", "pcm_sha256", "frames", "sample_rate",
                                                            "channels", "peak_dbfs", "rms_dbfs", "clipped_samples", "selection_token"}
                    or any(not isinstance(audio[field], str) or not _SHA.fullmatch(audio[field])
                           for field in ("wav_sha256", "pcm_sha256", "selection_token"))
                    or type(audio["frames"]) is not int or type(audio["sample_rate"]) is not int
                    or type(audio["channels"]) is not int or audio["channels"] not in (1, 2)
                    or not 8000 <= audio["sample_rate"] <= 48000 or not 0 < audio["frames"] <= 8*audio["sample_rate"]
                    or type(audio["clipped_samples"]) is not int or not 0 <= audio["clipped_samples"] <= audio["frames"]*audio["channels"]
                    or any(type(audio[field]) not in (float, int) or not math.isfinite(audio[field]) or audio[field] > 0
                           for field in ("rms_dbfs", "peak_dbfs"))
                    or audio["path"] != f".reference-inputs/{audio['wav_sha256']}.wav"):
                _fail()
            item = review._safe_relative(job_dir, audio["path"])
            review._regular(item)
            if item.stat().st_size > MAX_WAV or file_digest(item) != audio["wav_sha256"]:
                _fail()
            if full:
                pcm, rate, channels = _read_selection(str(item), 0, audio["frames"], audio["selection_token"])
                actual = _audio(pcm, rate, channels, payload=False)
                if any(audio.get(name) != field for name, field in actual.items()):
                    _fail()
                if key == "original":
                    original = pcm
                else:
                    output, detail = transform(original, rate, channels, value["recipe"])
                    if output != pcm or any(value.get(name) != field for name, field in detail.items()):
                        _fail()
        active = value["processed"]
        if (not options.clone_voice or options.voice_ref_path != str(job_dir / active["path"])
                or options.voice_ref_start_frame != 0 or options.voice_ref_end_frame != active["frames"]
                or options.voice_ref_token != active["selection_token"] or options.voice_ref_text != value["text"]):
            _fail()
    except (KeyError, TypeError, ValueError, OSError, wave.Error):
        _fail()
    return value


def identity(job_dir, options):
    value = _descriptor(job_dir, options, full=False)
    return None if value is None else {"version": 1, "descriptor": options.voice_ref_processing,
                                       "recipe": value["recipe"], "original_sha256": value["original"]["wav_sha256"],
                                       "processed_sha256": value["processed"]["wav_sha256"]}


def get_processing(job_dir, options):
    value = _descriptor(job_dir, options, full=True)
    if value is None:
        return None
    result = {"schema_version": 1, "token": options.voice_ref_processing,
              **{key: value[key] for key in ("recipe", "text", "removed_start_frames", "removed_end_frames", "gain_db", "warnings")}}
    for key in ("original", "processed"):
        result[key] = {**value[key], "path": str(job_dir / value[key]["path"])}
    return result


def prepare_save(job_dir, record, *, preview_token, **request):
    from yt2zh import reference_settings as settings
    candidate = preview(job_dir, record, **request)
    if not isinstance(preview_token, str) or candidate["token"] != preview_token:
        _fail("处理候选已变化，请重新对照试听后确认", "REFERENCE_PROCESSING_CONFLICT", 409)
    old = JobOptions.model_validate(record["options"])
    if not candidate["changes_audio"]:
        return old
    previous = _descriptor(job_dir, old, full=True)
    if previous is not None and all(previous[key] == candidate[key] for key in ("recipe", "text")) and all(
            previous[key]["pcm_sha256"] == candidate[key]["pcm_sha256"] for key in ("original", "processed")):
        return old
    descriptor = {"schema_version": 1, "job_id": record["job_id"], "source_selection_token": candidate["selection_token"],
                  "preview_token": candidate["token"],
                  **{key: candidate[key] for key in ("recipe", "text", "removed_start_frames", "removed_end_frames", "gain_db", "warnings")}}
    for key in ("original", "processed"):
        audio = candidate[key]
        path, _ = _publish(job_dir, settings.INPUTS, base64.b64decode(audio["wav_base64"], validate=True), ".wav")
        check = reference_audio.inspect_reference(str(path), start_frame=0, end_frame=audio["frames"])
        descriptor[key] = {name: value for name, value in audio.items() if name != "wav_base64"}
        descriptor[key].update(path=path.relative_to(job_dir).as_posix(), selection_token=check["selection"]["token"])
    data = json.dumps(descriptor, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    _, pointer = _publish(job_dir, DIRECTORY, data, ".json")
    audio = descriptor["processed"]
    options = old.model_dump()
    options.update(clone_voice=True, voice_ref_processing=pointer, voice_ref_path=str(job_dir / audio["path"]),
                   voice_ref_start_frame=0, voice_ref_end_frame=audio["frames"],
                   voice_ref_token=audio["selection_token"], voice_ref_text=descriptor["text"])
    result = JobOptions.model_validate(options)
    _descriptor(job_dir, result, full=True)
    return result


def prepare_undo(job_dir, record, *, expected_token):
    from yt2zh import reference_settings as settings
    settings.check_token(job_dir, record, expected_token)
    old = JobOptions.model_validate(record["options"])
    value = _descriptor(job_dir, old, full=True)
    if value is None:
        return old
    original = value["original"]
    options = old.model_dump()
    options.update(clone_voice=True, voice_ref_processing=None, voice_ref_path=str(job_dir / original["path"]),
                   voice_ref_start_frame=0, voice_ref_end_frame=original["frames"],
                   voice_ref_token=original["selection_token"], voice_ref_text=value["text"])
    return JobOptions.model_validate(options)
