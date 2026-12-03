"""阶段 5：synthesize — 逐句中文 TTS；明确失败保留静音质量阻断。

产物：05_audio/seg_XXXX.wav + 05_synthesis.json（segments 含 tts_path/tts_duration）
+ 05_voice_ref.json（本阶段实际使用的克隆参考：ref_audio 路径 + ref_text，
供 align 阶段 rewrite 后重合成时复用，避免音色突变）。
"""

from __future__ import annotations

import json
import hashlib
import math
import os
import re
import tempfile
import wave
from array import array
from pathlib import Path

from yt2zh import wavutil, quality, review, reference_audio
from yt2zh.generation_identity import generation_fingerprint, file_digest
from yt2zh.backends.omlx_tts import REF_AUDIO_MAX_SECONDS
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.request_state import propagate_unknown, raise_for_speech_limit, request_scope
from yt2zh.segment_audio_cache import (
    AudioObjects, MANIFEST as CACHE_MANIFEST, assert_no_uncertain_synthesis,
    reference_identity, synthesis_identity,
)
from yt2zh.schemas import (
    Segment,
    StageResult,
    SynthesisArtifact,
    TranscriptArtifact,
    TranslationArtifact,
)

MAX_RETRIES = 1  # no inference retry unless explicitly requested by the user

VOICE_REF_NAME = "05_voice_ref.json"

# 音色克隆参考（ARCHITECTURE §5）：词级时间戳覆盖下选最长的连续语音段，
# 截取 ≤8s 窗口作为 ref_audio，并使用实际完整词范围的文本。
CLONE_REF_MIN_SECONDS = 5.0
CLONE_REF_MAX_SECONDS = REF_AUDIO_MAX_SECONDS
# 相邻词间隙超过该值视为不连续（分属两段语音）
_WORD_GAP_MAX_SECONDS = 1.0
# 截取片段的最小 RMS（静音段不能当克隆参考）
_CLONE_REF_MIN_RMS = 100.0
_REFERENCE_ASR_MAX_CANDIDATES = 3
_REFERENCE_WINDOW_STEP_SECONDS = 12.0
_REFERENCE_TEXT_MIN_CHARACTERS = 12

REF_SLICE_NAME = "05_ref.wav"


def pick_clone_reference(segments: list[Segment]) -> tuple[float, float, str] | None:
    """从真实词时间选完整词组成的最长 ≤8s 短片段。"""

    best: tuple[float, float, str] | None = None
    best_window = 0.0
    runs: list[list] = []
    current = []
    for seg in segments:
        words = seg.words
        if not words or "ASR_TIMING_ESTIMATED" in seg.quality_flags:
            if current: runs.append(current); current = []
            continue
        # Restored transcripts may predate the transcription-stage cleanup.
        # A partial word list cannot supply text for the complete audio window.
        normalize = lambda text: re.sub(r"\s+", "", text).casefold()
        if normalize(seg.text) != normalize("".join(w.text for w in words)):
            if current: runs.append(current); current = []
            continue
        if any(not all(math.isfinite(x) for x in (w.start, w.end))
               or w.start < seg.start or w.end > seg.end or w.end <= w.start
               or (index and w.start < words[index - 1].end)
               for index, w in enumerate(words)):
            if current: runs.append(current); current = []
            continue
        # Original cue width is independent of reference length. Join complete
        # adjacent timed words across cues, but never cross a missing/invalid
        # word map, an overlap, or a real pause larger than the allowed gap.
        for w in words:
            if current and (w.start < current[-1].end
                            or w.start - current[-1].end > _WORD_GAP_MAX_SECONDS):
                runs.append(current)
                current = [w]
            else:
                current.append(w)
    if current: runs.append(current)
    for run in runs:
        for position, first in enumerate(run):
            start = first.start
            selected = []
            for word in run[position:]:
                if word.end > start + CLONE_REF_MAX_SECONDS: break
                selected.append(word)
            if not selected:
                continue
            end = selected[-1].end
            window = end - start
            if window < CLONE_REF_MIN_SECONDS:
                continue
            if window > best_window:
                text = " ".join(w.text for w in selected).strip()
                if text:
                    best = (start, end, text)
                    best_window = window
    return best


def _check_cancel(ctx) -> None:
    if ctx.is_canceled():
        raise JobCanceledError()


def _reference_stamp(path: Path) -> tuple:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _slice_reference(ctx, src: Path, start: float, end: float, out: Path,
                     expected_stamp: tuple, *, start_frame: int | None = None,
                     end_frame: int | None = None) -> None:
    """只读实际短窗；不把 clamp 后音频与未截断文本配对。"""
    _check_cancel(ctx)
    if out.is_symlink() or out.parent.is_symlink():
        raise ValueError("reference output is a symlink")
    if _reference_stamp(src) != expected_stamp:
        raise ValueError("reference changed")
    with wave.open(str(src), "rb") as handle:
        rate, channels, width = handle.getframerate(), handle.getnchannels(), handle.getsampwidth()
        total_frames = handle.getnframes()
        duration = total_frames / rate
        if width != 2 or channels < 1:
            raise ValueError("invalid reference interval")
        if start_frame is not None or end_frame is not None:
            first, last = reference_audio.reference_frame_range(total_frames, rate, start_frame, end_frame)
        else:
            if (not all(math.isfinite(x) for x in (start, end)) or start < 0
                    or end <= start or end > duration):
                raise ValueError("invalid reference interval")
            first, last = round(start * rate), round(end * rate)
        count = last - first
        # The actual PCM frame range is authoritative. At a late offset an
        # exact eight seconds can subtract to 8.000000000000014; rejecting it
        # loses a complete, valid reference. Never clamp or cut a word/text to
        # make an over-budget range fit: even one excess PCM frame is refused.
        if (not 0 <= first < last <= total_frames
                or count > int(CLONE_REF_MAX_SECONDS * rate)
                or count * channels * width > 14 * 1024 * 1024):
            raise ValueError("reference audio exceeds budget")
        handle.setpos(first)
        raw = handle.readframes(count)
        if len(raw) != count * channels * width:
            raise ValueError("truncated reference audio")
        samples = array("h"); samples.frombytes(raw)
        if wavutil.rms(samples) < _CLONE_REF_MIN_RMS:
            raise ValueError("silent reference")
        if _reference_stamp(src) != expected_stamp:
            raise ValueError("reference changed")
        _check_cancel(ctx)
        fd, name = tempfile.mkstemp(prefix=".yt2zh_ref_", suffix=".wav", dir=out.parent)
        os.close(fd)
        temporary = Path(name)
        try:
            with wave.open(str(temporary), "wb") as target:
                target.setnchannels(channels); target.setsampwidth(width); target.setframerate(rate)
                target.writeframes(raw)
            _check_cancel(ctx)
            temporary.replace(out)
        finally:
            temporary.unlink(missing_ok=True)


def _actual_reference_windows(ctx, src: Path, duration: float):
    """Yield audible PCM candidates, without claiming that energy is speech.

    Leave a gap between candidates so an intro or a bad initial window does
    not decide the entire reference. The caller caps distinct ASR inputs.
    """
    with wave.open(str(src), "rb") as handle:
        rate, channels, width = handle.getframerate(), handle.getnchannels(), handle.getsampwidth()
        frames = int(CLONE_REF_MAX_SECONDS * rate)
        if frames * channels * width > 14 * 1024 * 1024:
            return
        start = 0.0
        last = None
        while start + CLONE_REF_MIN_SECONDS <= duration:
            _check_cancel(ctx)
            handle.setpos(round(start * rate))
            raw = handle.readframes(frames)
            if not raw:
                break
            samples = array("h"); samples.frombytes(raw)
            end = handle.tell() / rate
            last = start
            if end - start >= CLONE_REF_MIN_SECONDS and wavutil.rms(samples) >= _CLONE_REF_MIN_RMS:
                yield start, min(end, duration)
            start += _REFERENCE_WINDOW_STEP_SECONDS
        # A short source may have no second full window on the regular grid.
        tail = max(0.0, duration - CLONE_REF_MAX_SECONDS)
        if tail != last and duration - tail >= CLONE_REF_MIN_SECONDS:
            _check_cancel(ctx)
            handle.setpos(round(tail * rate))
            raw = handle.readframes(frames)
            samples = array("h"); samples.frombytes(raw)
            if wavutil.rms(samples) >= _CLONE_REF_MIN_RMS:
                yield tail, duration


def _reference_matches_transcript(text: str, segments: list[Segment]) -> bool:
    """Cross-check independent clip ASR; never infer clip text from cue times."""
    normalize = lambda value: "".join(char for char in value.casefold() if char.isalnum())
    recognized = normalize(text)
    source = normalize(" ".join(segment.text for segment in segments))
    return len(recognized) >= _REFERENCE_TEXT_MIN_CHARACTERS and recognized in source


def _reference_text(ctx, audio: Path) -> str | None:
    _check_cancel(ctx)
    recognize = getattr(ctx.backends.asr, "transcribe_reference", None)
    if not callable(recognize):
        if ctx.options.mock or ctx.options.backend_mode == "mock":
            recognize = ctx.backends.asr.transcribe
        else:
            ctx.emit({"type": "log", "level": "warn",
                      "message": "转写服务缺少独立参考识别能力，无法取得无语言或术语提示的参考原文"})
            return None
    ctx.emit({"type": "log", "level": "info",
              "message": "独立识别最终克隆参考：自动语言，不使用主转写的术语提示"})
    with request_scope(ctx, "reference_asr", "synthesize"):
        segments = recognize(audio)
    _check_cancel(ctx)
    text = " ".join(segment.text.strip() for segment in segments if segment.text.strip()).strip()
    return text if text and len(text) <= 4096 else None


def _extract_clone_reference(ctx, selected: Path | None = None,
                             selected_text: str | None = None) -> tuple[Path | None, str | None]:
    """准备最终短音频及同一短片段的文本；Base 失败由后端如实保留。"""
    _check_cancel(ctx)
    out = ctx.job_dir / REF_SLICE_NAME
    created = False
    try:
        vocals = ctx.job_dir / "02_vocals.wav"
        src = selected or (vocals if vocals.exists() else ctx.job_dir / "01_source.wav")
        source_stamp = _reference_stamp(src)
        first = getattr(ctx.options, "voice_ref_start_frame", None)
        last = getattr(ctx.options, "voice_ref_end_frame", None)
        explicit_range = selected is not None and (first is not None or last is not None)
        if explicit_range:
            inspection = reference_audio.inspect_reference(str(src), ctx.is_canceled,
                                                          start_frame=first, end_frame=last)
            if not inspection["usable"]:
                return None, None
            duration = inspection["duration_seconds"]
        else:
            stats = quality.audio_stats(src, ctx.is_canceled)
            duration = stats["duration"]
            if stats["rms"] < _CLONE_REF_MIN_RMS:
                return None, None
        if selected is not None:
            # Explicit range text belongs to that exact selected PCM, even
            # when the original file is long. Default slicing keeps its prior
            # independent-ASR policy because whole-file text is not clip text.
            text = selected_text.strip() if isinstance(selected_text, str) else None
            if explicit_range:
                rate = inspection["sample_rate"]
                start, end = first / rate, last / rate
            else:
                start, end = 0.0, min(duration, CLONE_REF_MAX_SECONDS)
            if not explicit_range and duration > CLONE_REF_MAX_SECONDS:
                text = None
                ctx.emit({"type": "log", "level": "info",
                          "message": "手选参考超过 8 秒，截取最终短片段并独立识别对应参考文字"})
        else:
            # Reference audio/text is an independent input. Source-text review
            # must not silently replace its wording or trigger whole-video
            # voice regeneration; reference replacement is a separate explicit
            # action. Keep selection tied to original 03 timing evidence and
            # the existing reference-cache identity.
            transcript = TranscriptArtifact.model_validate_json(
                (ctx.job_dir / "03_transcript.json").read_text(encoding="utf-8")
            )
            pick = pick_clone_reference(transcript.segments)
            if pick is not None:
                start, end, text = pick
            else:
                seen = set()
                attempts = 0
                for start, end in _actual_reference_windows(ctx, src, duration):
                    _slice_reference(ctx, src, start, end, out, source_stamp)
                    created = True
                    fingerprint = hashlib.sha256(out.read_bytes()).hexdigest()
                    if fingerprint in seen:
                        continue  # never issue a new POST for identical audio
                    seen.add(fingerprint)
                    reference_stamp = _reference_stamp(out)
                    text = _reference_text(ctx, out)
                    attempts += 1
                    if (_reference_stamp(src) != source_stamp
                            or _reference_stamp(out) != reference_stamp):
                        raise ValueError("reference changed during recognition")
                    if text and _reference_matches_transcript(text, transcript.segments):
                        ctx.emit({"type": "log", "level": "info", "message":
                                  f"自动克隆参考：实际音轨 [{start:.2f}s, {end:.2f}s]；独立识别文字已与全文连续匹配"})
                        return out, text
                    ctx.emit({"type": "log", "level": "warn", "message":
                              "当前参考识别为空、过短或未与全文原文匹配，未用于克隆"})
                    if attempts >= _REFERENCE_ASR_MAX_CANDIDATES:
                        break
                if created: out.unlink(missing_ok=True)
                return None, None
        frame_selection = {"start_frame": first, "end_frame": last} if explicit_range else {}
        _slice_reference(ctx, src, start, end, out, source_stamp, **frame_selection)
        created = True
        if text is None:
            reference_stamp = _reference_stamp(out)
            text = _reference_text(ctx, out)
            if (_reference_stamp(src) != source_stamp
                    or _reference_stamp(out) != reference_stamp):
                raise ValueError("reference changed during recognition")
        if not text:
            out.unlink(missing_ok=True)
            return None, None
        _check_cancel(ctx)
        ctx.emit({"type": "log", "level": "info",
                  "message": f"音色克隆参考：{src.name} [{start:.2f}s, {end:.2f}s]，文本对应最终短片段"})
        return out, text
    except JobCanceledError:
        if created: out.unlink(missing_ok=True)
        raise
    except Exception as error:  # noqa: BLE001 - unavailable reference remains a quality issue
        if created: out.unlink(missing_ok=True)
        propagate_unknown(error, "synthesize")
        return None, None


def _check_reference_token(ctx) -> None:
    """Explicit selections cannot bypass checks through cache or preset fallback."""
    if ctx.options.voice_ref_processing is not None:
        from yt2zh.reference_processing import get_processing
        get_processing(ctx.job_dir, ctx.options)
    token = getattr(ctx.options, "voice_ref_token", None)
    first = getattr(ctx.options, "voice_ref_start_frame", None)
    last = getattr(ctx.options, "voice_ref_end_frame", None)
    if token is None and first is None and last is None:
        return
    if not ctx.options.voice_ref_path:
        raise StageError("VOICE_REFERENCE_CHANGED", "参考音频检查已失效，请重新选择并检查参考", "synthesize")
    inspection = reference_audio.inspect_reference(ctx.options.voice_ref_path, ctx.is_canceled,
                                                   start_frame=first, end_frame=last)
    if not inspection["usable"]:
        raise StageError("VOICE_REFERENCE_INVALID", "所选参考声音太弱或静音，请重新选择后再配音", "synthesize")
    if token is not None and inspection["selection"]["token"] != token:
        raise StageError("VOICE_REFERENCE_CHANGED", "参考音频或所选范围已变化，请重新检查后再配音", "synthesize")


def synthesize_segment(
    ctx, seg: Segment, out_path: Path, ref_audio: Path | None, ref_text: str | None
) -> float:
    """一次 TTS；确定失败写质量阻断占位，结果未知直接停止。"""
    if out_path.is_symlink() or out_path.parent.is_symlink():
        raise StageError("TTS_FAILED", "合成缓存不能指向符号链接", "synthesize")
    last_err: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        if ctx.is_canceled(): raise JobCanceledError()
        fd, name = tempfile.mkstemp(prefix=".tts-new-", suffix=".wav", dir=out_path.parent)
        os.close(fd)
        temporary = Path(name)
        try:
            with request_scope(ctx, f"segment:{seg.id}", "synthesize"):
                ctx.backends.tts.synthesize(seg.text_zh or "", temporary, ref_audio, ref_text)
            if ctx.is_canceled(): raise JobCanceledError()
            stats = quality.audio_stats(temporary, ctx.is_canceled)
            seg.tts_status = "generated"
            for code in getattr(ctx.backends.tts, "last_quality_flags", []):
                if code in quality.SEVERITIES: quality.flag(seg, code)
            if stats["peak"] == 0: quality.flag(seg, "TTS_SILENT_AUDIO")
            if stats["peak"] == 0 and out_path.exists():
                raise ValueError("静音新音频未替换原音频")
            _check_cancel(ctx)
            temporary.replace(out_path)
            return stats["duration"]  # trust produced samples, not backend estimates
        except JobCanceledError:
            raise
        except Exception as e:  # noqa: BLE001 - 契约要求捕获并降级
            raise_for_speech_limit(e, "synthesize", seg.id)
            propagate_unknown(e, "synthesize")
            last_err = e
            ctx.emit(
                {
                    "type": "log",
                    "level": "warn",
                    "message": f"seg_{seg.id:04d} TTS 第 {attempt}/{MAX_RETRIES} 次失败：{e}",
                }
            )
        finally:
            temporary.unlink(missing_ok=True)
    if ctx.is_canceled(): raise JobCanceledError()
    if out_path.exists():
        raise StageError("TTS_FAILED", "新配音失败，已保留旧音频而未用静音覆盖", "synthesize")
    seg.tts_status = "silence_fallback"
    quality.flag(seg, "TTS_SILENCE_FALLBACK")
    seg_dur = max(0.2, seg.end - seg.start)
    wavutil.write_wav(out_path, wavutil.silence(seg_dur))
    ctx.emit(
        {
            "type": "log",
            "level": "warn",
            "message": f"seg_{seg.id:04d} TTS 重试 {MAX_RETRIES} 次仍失败（{last_err}），静音占位",
        }
    )
    return seg_dur


def run(ctx) -> StageResult:
    translation_path = ctx.job_dir / "04_translation.json"
    if not translation_path.exists():
        raise StageError("TTS_FAILED", "缺少 04_translation.json", "synthesize")
    translation = TranslationArtifact.model_validate_json(
        translation_path.read_text(encoding="utf-8")
    )

    audio_dir = ctx.job_dir / "05_audio"
    if audio_dir.is_symlink(): raise StageError("TTS_FAILED", "合成目录不能指向符号链接", "synthesize")
    audio_dir.mkdir(parents=True, exist_ok=True)

    # No old receipt is migrated into this layer. A new-rule complete stage
    # output or a new model result must explicitly carry the segment key.
    objects = AudioObjects(ctx.job_dir)
    assert_no_uncertain_synthesis(ctx.job_dir)

    ref_audio: Path | None = None
    ref_text: str | None = None
    if ctx.options.clone_voice:
        _check_reference_token(ctx)
        ref_identity = reference_identity(ctx)
        cached_reference = objects.load("reference", ref_identity, ctx.is_canceled)
        if cached_reference is not None:
            ref_audio = ctx.job_dir / REF_SLICE_NAME
            objects.materialize(cached_reference, ref_audio, ctx.is_canceled)
            ref_text = cached_reference["metadata"]["ref_text"]
            ctx.emit({"type": "log", "level": "info", "message": "复用已校验的相同来源克隆参考，未重新识别"})
        else:
            if ctx.options.voice_ref_path:
                ref_audio, ref_text = _extract_clone_reference(
                    ctx, Path(ctx.options.voice_ref_path), getattr(ctx.options, "voice_ref_text", None)
                )
            else:
                # 可靠words选完整词短窗，否则实际音轨短窗独立ASR。
                ref_audio, ref_text = _extract_clone_reference(ctx)
            if ref_audio is not None:
                if reference_identity(ctx) != ref_identity:
                    raise StageError("TTS_FAILED", "参考准备期间输入来源变化，未保存缓存", "synthesize")
                objects.store("reference", ref_identity, ref_audio, {"ref_text": ref_text}, ctx.is_canceled)
        if ref_audio is not None and reference_identity(ctx) != ref_identity:
            raise StageError("TTS_FAILED", "参考来源变化，未开始配音", "synthesize")
        _check_reference_token(ctx)
        if ((ref_audio is None or not isinstance(ref_text, str) or not ref_text.strip())
                and getattr(ctx.backends.tts, "supports_preset_voice", None) is False):
            raise StageError(
                "VOICE_REFERENCE_REQUIRED",
                "当前Base克隆模型缺少可用参考音频和对应文本；尚未逐句配音，请检查或重新选择参考音频",
                "synthesize",
            )
        if ref_audio is None:
            ctx.emit(
                {
                    "type": "log",
                    "level": "warn",
                    "message": "克隆参考不可用；Base 克隆模型需要有效参考，预置音色模型保留质量提示",
                }
            )

    # omlx TTS 后端的克隆降级 warn（服务端拒绝 ref_audio 字段等）
    # 同时经 emit 上 UI（后端本身拿不到 emit，这里前置注入）
    tts_emit = getattr(ctx.backends.tts, "emit", None)
    if tts_emit is None:
        try:
            ctx.backends.tts.emit = ctx.emit
        except (AttributeError, TypeError):
            pass

    # 落盘本阶段实际使用的克隆参考，供 align rewrite 重合成复用（ARCHITECTURE §5）
    review.atomic_json(ctx.job_dir / VOICE_REF_NAME,
                       {"ref_audio": str(ref_audio) if ref_audio else None, "ref_text": ref_text})

    total = len(translation.segments)
    generation = generation_fingerprint(ctx.job_dir, "synthesize", ctx.options)
    tts_configuration = synthesis_identity(ctx, "", ref_audio, ref_text)
    cache_entries = []
    generated_count = 0
    hit_count = 0
    for i, seg in enumerate(translation.segments, start=1):
        if ctx.options.clone_voice and ref_audio is None:
            quality.flag(seg, "VOICE_REFERENCE_UNAVAILABLE")
        if ctx.is_canceled():
            raise JobCanceledError()
        if synthesis_identity(ctx, "", ref_audio, ref_text) != tts_configuration:
            raise StageError("TTS_FAILED", "配音期间参考或实际生成参数变化，未继续请求", "synthesize")
        rel = f"05_audio/seg_{seg.id:04d}.wav"
        out_path = ctx.job_dir / rel
        if out_path.is_symlink():
            raise StageError("TTS_FAILED", "合成缓存不能指向符号链接", "synthesize")
        identity = synthesis_identity(ctx, seg.text_zh or "", ref_audio, ref_text)
        key, _, _ = objects.paths("tts", identity)
        cached = objects.load("tts", identity, ctx.is_canceled)
        if cached is not None:
            stats = objects.materialize(cached, out_path, ctx.is_canceled)
            duration = stats["duration"]
            seg.tts_status = "generated"
            for code in cached["metadata"]["quality_flags"]:
                quality.flag(seg, code)
            hit_count += 1
            source = "object_cache"
        else:
            current_stage_cache = False
            if out_path.exists() and quality.cache_current(out_path, seg.text_zh or "", generation):
                receipt = review.read_json(out_path.with_suffix(".quality.json"))
                current_stage_cache = receipt.get("segment_key") == key
            if current_stage_cache:
                stats = quality.audio_stats(out_path, ctx.is_canceled)
                duration = stats["duration"]
                quality.restore_cache(out_path, seg, seg.text_zh or "", generation)
                hit_count += 1
                source = "same_generation_stage_cache"
            else:
                duration = synthesize_segment(ctx, seg, out_path, ref_audio, ref_text)
                generated_count += 1
                source = "generated"
            if synthesis_identity(ctx, seg.text_zh or "", ref_audio, ref_text) != identity:
                raise StageError("TTS_FAILED", "配音请求期间参考或生成参数变化，未提交句级缓存", "synthesize")
            # Blocked placeholders remain stage evidence, never reusable objects.
            if (seg.tts_status == "generated" and not any(
                    quality.SEVERITIES.get(code) in ("blocker", "unknown")
                    for code in seg.quality_flags)):
                objects.store("tts", identity, out_path,
                              {"tts_status": seg.tts_status, "quality_flags": seg.quality_flags}, ctx.is_canceled)
        quality.cache_receipt(out_path, seg, seg.text_zh or "", generation, segment_key=key)
        cache_entries.append({"id": seg.id, "key": key, "source": source,
                              "tts_status": seg.tts_status,
                              "audio_sha256": file_digest(out_path)})
        seg.tts_path = rel
        seg.tts_duration = round(duration, 3)
        ctx.emit(
            {
                "type": "progress",
                "stage": "synthesize",
                "done": i,
                "total": total,
                "message": f"seg_{seg.id:04d}",
            }
        )

    artifact = SynthesisArtifact(segments=translation.segments)
    if (generation_fingerprint(ctx.job_dir, "synthesize", ctx.options) != generation
            or synthesis_identity(ctx, "", ref_audio, ref_text) != tts_configuration):
        raise StageError("TTS_FAILED", "配音期间输入或生成配置变化，未提交合成清单", "synthesize")
    review.atomic_json(ctx.job_dir / "05_synthesis.json", artifact.model_dump(mode="json"))
    review.atomic_json(ctx.job_dir / CACHE_MANIFEST,
                       {"schema": 1, "generation": generation, "segments": cache_entries,
                        "generated": generated_count, "cache_hits": hit_count,
                        "scope": "sentence_audio_identity_not_semantic_or_voice_certification"})
    ctx.emit({"type": "log", "level": "info",
              "message": f"句级配音：新生成 {generated_count}，校验复用 {hit_count}；共 {total} 句"})
    artifacts = ["05_synthesis.json", CACHE_MANIFEST] + [
        s.tts_path for s in translation.segments if s.tts_path
    ]
    return StageResult(artifacts=artifacts, summary=f"TTS 完成：{total} 句（新生成 {generated_count}，复用 {hit_count}）")
