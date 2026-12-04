"""阶段 6：align — 逐句时长对齐（ARCHITECTURE §5 分级策略）。

ratio = tts时长 / 原段时长：
- ratio ≤ 1        ：直接放置，尾部留白（action=none）
- 1 < ratio ≤ 1.15 ：atempo 加速（不变调，见 _stretch）
- ratio > 1.15     ：回调翻译 rewrite_shorter 限字重写（最多 2 次，重新 TTS）
- 仍 > 1.15        ：rubberband/atempo 变速至 ≤1.3 倍
- 仍超限           ：允许微量侵占后邻停顿 + warn 日志（action=pad）

变速引擎（审查 B4）：rubberband（有则优先）→ ffmpeg atempo 滤镜链
（0.5–2.0 分级串联）→ 皆不可用才回退 resample_speed 线性插值（变调，
每次 run 仅 warn 一次）。

产物：06_aligned.json + 06_dubbed.wav（与源音轨等长的完整配音轨）。
"""

from __future__ import annotations

from array import array
import copy
from dataclasses import dataclass
import hashlib
import os
import shutil
import tempfile
from pathlib import Path

from yt2zh import wavutil, quality, review
from yt2zh.backends.base import AuditedDurationText, DurationTranslateBackend, estimate_zh_syllables
import math
import wave
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.request_state import propagate_unknown, raise_for_speech_limit, request_scope
from yt2zh.schemas import AlignArtifact, Segment, StageResult, SynthesisArtifact, TranslationArtifact

ATEMPO_MAX = 1.15  # atempo 无感加速上限
RUBBERBAND_MAX = 1.3  # 变速硬上限
MAX_REWRITE = 2  # 限字重写最大次数


def load_voice_ref(job_dir: Path) -> tuple[Path | None, str | None]:
    """读取 synthesize 阶段落盘的 05_voice_ref.json（克隆参考路径+文本）。

    文件缺失/损坏时返回 (None, None)，重合成退化为预置音色。
    """
    import json

    ref_path = job_dir / "05_voice_ref.json"
    if not ref_path.exists():
        return None, None
    try:
        data = json.loads(ref_path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None, None
    ref_audio = data.get("ref_audio")
    return (Path(ref_audio) if ref_audio else None), data.get("ref_text")


def _load_tts_samples(path: Path, sr: int) -> array:
    wav_sr, samples = wavutil.read_wav(path)
    if wav_sr != sr:
        samples = wavutil.resample_speed(samples, wav_sr / sr)
    return samples


def _stretch_engine(ctx) -> str:
    """探测并缓存本次 run 的变速引擎；wave 回退时只 warn 一次。"""
    engine = getattr(ctx, "_stretch_engine", None)
    if engine is None:
        engine = wavutil.preferred_stretch_engine()
        ctx._stretch_engine = engine
        if engine == "wave":
            ctx.emit(
                {
                    "type": "log",
                    "level": "warn",
                    "message": "ffmpeg 不可用，变速将变调（安装 ffmpeg 后可不变调变速）",
                }
            )
    return engine


def _stretch(ctx, samples: array, factor: float, sr: int) -> array:
    """不变调变速；外部引擎缺失/失败时回退 resample_speed（变调）。"""
    if factor <= 1.0 + 1e-6:
        return samples
    engine = _stretch_engine(ctx)
    if engine != "wave":
        try:
            return wavutil.time_stretch(samples, factor, sr=sr, engine=engine)
        except JobCanceledError:
            raise
        except Exception as e:  # noqa: BLE001 - 变速失败不中断任务
            ctx.emit(
                {
                    "type": "log",
                    "level": "warn",
                    "message": f"变速引擎 {engine} 执行失败（{e}），"
                    "回退重采样变速（将变调）",
                }
            )
            # 后续句不再重复尝试失败的引擎
            ctx._stretch_engine = "wave"
    segment = getattr(ctx, "_quality_segment", None)
    if segment is not None: quality.flag(segment, "ALIGN_PITCH_SHIFT")
    return wavutil.resample_speed(samples, factor)


def _fit(ctx, samples: array, ratio: float, sr: int) -> array:
    """按 ratio 变速（ratio ≤ 1 时原样返回）。"""
    if ratio <= 1.0:
        return samples
    return _stretch(ctx, samples, ratio, sr)


def _uses_duration_rewrite(translator) -> bool:
    return isinstance(translator, DurationTranslateBackend) and translator.supports_duration_rewrite


def load_duration_terms(job_dir: Path, segments: list[Segment]) -> dict:
    """只使用与当前合成相符的保存译文术语，拒绝另一修订的上下文。"""
    from yt2zh.review import read_json, ReviewError

    try:
        translation = TranslationArtifact.model_validate(read_json(job_dir / "04_translation.json"))
        if len(translation.segments) != len(segments) or any(
            any(getattr(source, key) != getattr(synthesized, key)
                for key in ("id", "start", "end", "text", "text_zh"))
            for source, synthesized in zip(translation.segments, segments)
        ):
            raise ValueError("translation differs from synthesis")
    except (ReviewError, ValueError, TypeError):
        raise StageError("ALIGN_FAILED", "时长翻译缺少与当前合成一致的保存译文，需先重新合成", "align") from None
    terms = dict(translation.terms)
    terms.setdefault("summary", translation.summary)
    from yt2zh.contextual_terminology import cue_senses, conflicts
    fixed = terms.get("manual_terms", terms.get("terms", []) if terms.get("glossary_origin") == "manual" else [])
    topic = [item["en"] for item in terms.get("terms", []) if isinstance(item, dict) and isinstance(item.get("en"), str)]
    senses = {}
    for index, segment in enumerate(segments):
        neighbors = segments[max(0, index - 2):index] + segments[index + 1:index + 3]
        advice = cue_senses(segment.text, [s.text for s in neighbors], fixed, topic)
        if advice and not conflicts(advice, segment.text_zh or ""):
            senses[str(segment.id)] = advice
    terms.pop("duration_cue_senses", None)
    if senses:
        terms["duration_cue_senses"] = senses
    return terms


def terms_for_shortening(terms, cue_id):
    result = copy.deepcopy(terms or {})
    result.pop("duration_senses", None)
    if senses := result.pop("duration_cue_senses", {}).get(str(cue_id)):
        result["duration_senses"] = senses
    return result


@dataclass
class _AlignmentPreparation:
    synthesis: SynthesisArtifact
    source: Path
    total: float
    stamps: dict[str, tuple]
    usable: set[int]
    requires_models: bool
    estimated_reflow: bool
    window_groups: list | None = None
    source_audio_tail: dict | None = None


def _input_stamp(path: Path) -> tuple:
    info = review._regular(path)
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _check_preparation(ctx, prepared: _AlignmentPreparation, relative: str | None = None) -> None:
    try:
        inputs = prepared.stamps.items() if relative is None else [(relative, prepared.stamps[relative])]
        for relative, expected in inputs:
            if ctx.is_canceled():
                raise JobCanceledError()
            if _input_stamp(review._safe_relative(ctx.job_dir, relative)) != expected:
                raise ValueError("input changed")
    except JobCanceledError:
        raise
    except (OSError, ValueError, review.ReviewError):
        raise StageError("ALIGN_FAILED", "对齐输入在检查或等待期间发生变化，请重新检查配音", "align") from None


def prepare_admission(ctx) -> bool:
    """Inspect actual narration before reserving optional rewrite/TTS models.

    PCM is scanned in bounded chunks once, not retained in memory. The stage
    reuses parsed metadata and verifies file identities after a scheduler wait.
    Partial failures keep their quality flags and never trigger new inference.
    """
    ctx._align_preparation = None
    if ctx.is_canceled():
        raise JobCanceledError()
    ctx.emit({"type": "progress", "stage": "align", "done": 0, "total": 0,
              "message": "正在检查实际配音，判断是否需要时长改写"})
    try:
        synthesis_path = review._safe_relative(ctx.job_dir, "05_synthesis.json")
        stamps = {"05_synthesis.json": _input_stamp(synthesis_path)}
        document = review.read_json(synthesis_path)
        rows = document.get("segments")
        if not isinstance(rows, list) or any(
                not isinstance(row, dict) or type(row.get("id")) is not int
                or not 0 < row["id"] <= review.MAX_SEGMENT_ID for row in rows):
            raise ValueError("invalid segment identifiers")
        synthesis = SynthesisArtifact.model_validate(document)
        source_name = "02_vocals.wav" if (ctx.job_dir / "02_vocals.wav").exists() or (ctx.job_dir / "02_vocals.wav").is_symlink() else "01_source.wav"
        source = review._safe_relative(ctx.job_dir, source_name)
        stamps[source_name] = _input_stamp(source)
        total = wavutil.wav_duration(source)
        if not math.isfinite(total) or total <= 0:
            raise ValueError("invalid source duration")
        from yt2zh.source_audio_tail import validate_source_audio_tail
        source_audio_tail = validate_source_audio_tail(ctx.job_dir, ctx.options, source,
                                                      is_canceled=ctx.is_canceled)
        source_audio_head = None
        if ctx.options.source_audio_head is not None:
            from yt2zh.source_audio_head import validate_source_audio_head
            source_audio_head = validate_source_audio_head(ctx.job_dir, ctx.options, ctx.is_canceled)
            original_audio = review._safe_relative(ctx.job_dir, '01_source.wav')
            stamps['01_source.wav'] = _input_stamp(original_audio)
        if source_audio_tail is not None:
            original_audio = review._safe_relative(ctx.job_dir, "01_source.wav")
            stamps["01_source.wav"] = _input_stamp(original_audio)
            # Narration ends at a real PCM frame. The full original source is
            # retained and appended only after every narration route succeeds.
            total = round(source_audio_tail['start'] * wavutil.DEFAULT_SR) / wavutil.DEFAULT_SR
        segments = synthesis.segments
        if not segments:
            raise StageError("ALIGN_FAILED", "没有可用于对齐的配音句段，请先完成配音", "align")
        if source_audio_head is not None and any(
                segment.start < source_audio_head['end'] - .5/source_audio_head['source_audio_sample_rate']
                for segment in segments):
            raise StageError('ALIGN_FAILED', '配音正文仍包含已确认片头；请先恢复源转写与校对，未调用改写或配音', 'align')
        usable = set()
        seen_ids = set()
        requires_models = False
        for index, segment in enumerate(segments):
            if ctx.is_canceled():
                raise JobCanceledError()
            if (segment.id in seen_ids or not math.isfinite(segment.start) or not math.isfinite(segment.end)
                    or segment.start < 0 or segment.end <= segment.start or segment.start >= total
                    or (source_audio_tail is not None and segment.end > total + 1e-6)
                    or (index and segment.start < segments[index - 1].start)):
                raise StageError("ALIGN_FAILED", "句段时间轴或编号无效，不能进行对齐", "align")
            seen_ids.add(segment.id)
            if not segment.tts_path:
                raise StageError("ALIGN_FAILED", f"seg_{segment.id:04d} 缺少配音文件", "align")
            path = review._safe_relative(ctx.job_dir, segment.tts_path)
            stamps[segment.tts_path] = _input_stamp(path)
            stats = quality.audio_stats(path, ctx.is_canceled)
            # Saved estimates cannot decide whether inference is necessary.
            segment.tts_duration = stats["duration"]
            if segment.tts_status == "silence_fallback":
                quality.flag(segment, "TTS_SILENCE_FALLBACK")
            elif segment.tts_status != "generated":
                quality.flag(segment, "TTS_CACHE_UNVERIFIED")
            if stats["peak"] == 0:
                quality.flag(segment, "TTS_SILENT_AUDIO")
            if segment.tts_status == "generated" and stats["peak"] > 0 and not any(
                    code in segment.quality_flags for code in ("TTS_SILENCE_FALLBACK", "TTS_SILENT_AUDIO", "TTS_CACHE_UNVERIFIED")):
                usable.add(segment.id)
                requires_models |= stats["duration"] > ATEMPO_MAX * max(0.05, segment.end - segment.start)
        if not usable:
            placeholders = sum(segment.tts_status == "silence_fallback" for segment in segments)
            silent = sum("TTS_SILENT_AUDIO" in segment.quality_flags for segment in segments)
            unverified = sum("TTS_CACHE_UNVERIFIED" in segment.quality_flags for segment in segments)
            raise StageError("ALIGN_FAILED", f"{len(segments)} 句配音均不可用（静音占位 {placeholders} 句、实测静音 {silent} 句、未验证 {unverified} 句）；请先检查配音服务与参考音频，重新合成后再对齐", "align")
        if len(usable) != len(segments):
            ctx.emit({"type": "log", "level": "warn",
                      "message": f"配音检查：{len(usable)}/{len(segments)} 句可用；其余句段保留失败/未验证质量标记，不为其追加改写或配音请求"})
        # Character-interpolated cue windows are soft anchors, not evidence of
        # where a word was spoken. Reflow only the wholly estimated, wholly
        # usable case that fits an existing pitch-preserving speed tier as a whole.
        from yt2zh.stages.window_alignment import needs_duration_rewrite, plan_windows
        window_groups = plan_windows(segments, total)
        estimated_reflow = (not window_groups and len(usable) == len(segments)
                            and all("ASR_TIMING_ESTIMATED" in segment.quality_flags and not segment.words for segment in segments)
                            and sum(segment.tts_duration for segment in segments) <= total * RUBBERBAND_MAX)
        if window_groups:
            requires_models = (len(usable) == len(segments)
                               and needs_duration_rewrite(window_groups, wavutil.DEFAULT_SR)
                               and _uses_duration_rewrite(ctx.backends.rewriter))
        else:
            requires_models = bool(requires_models and not estimated_reflow
                                   and _uses_duration_rewrite(ctx.backends.rewriter))
        prepared = _AlignmentPreparation(synthesis, source, total, stamps, usable, requires_models,
                                         estimated_reflow, window_groups, source_audio_tail)
        _check_preparation(ctx, prepared)
    except (JobCanceledError, StageError):
        raise
    except (OSError, ValueError, TypeError, EOFError, wave.Error, review.ReviewError):
        raise StageError("ALIGN_FAILED", "配音输入缺失、损坏或不安全，无法进行对齐；请先检查并重新合成", "align") from None
    ctx._align_preparation = prepared
    ctx.emit({"type": "progress", "stage": "align", "done": 0, "total": 0,
              "message": "配音检查完成，等待时长改写与重合成资源" if requires_models else "配音检查完成，仅需本地音轨对齐，无需模型推理"})
    return requires_models


def _estimated_atempo(ctx, samples: array, factor: float, sr: int) -> array:
    """Cancelable, pitch-preserving local filter; no wave/pitch fallback."""
    from yt2zh.stages.download import run_ffmpeg
    if ctx.is_canceled():
        raise JobCanceledError()
    with tempfile.TemporaryDirectory(prefix=".align-estimated-", dir=ctx.job_dir) as name:
        source, target = Path(name) / "input.wav", Path(name) / "output.wav"
        wavutil.write_wav(source, samples, sr)
        try:
            run_ffmpeg(["-y", "-protocol_whitelist", "file", "-i", str(source),
                        "-af", f"atempo={factor:.6f}", "-ac", "1", "-ar", str(sr), str(target)],
                       is_canceled=ctx.is_canceled)
            out_sr, output = wavutil.read_wav(target)
            if out_sr != sr or not output or not any(output):
                raise ValueError("invalid filtered PCM")
        except JobCanceledError:
            raise
        except Exception:
            raise StageError("ALIGN_FAILED", "估算时间排布的本地不变调变速失败；未裁剪音频或追加模型请求", "align") from None
        if ctx.is_canceled():
            raise JobCanceledError()
        return output


def _estimated_rubberband(ctx, samples: array, factor: float, sr: int, executable: str) -> array:
    """Use the existing preferred rubberband tool with cooperative cancel."""
    from yt2zh.stages.download import _run_cancellable
    if ctx.is_canceled():
        raise JobCanceledError()
    with tempfile.TemporaryDirectory(prefix=".align-estimated-", dir=ctx.job_dir) as name:
        source, target = Path(name) / "input.wav", Path(name) / "output.wav"
        wavutil.write_wav(source, samples, sr)
        try:
            result = _run_cancellable([executable, "--time", f"{1.0 / factor:.6f}", str(source), str(target)],
                                      timeout=300, is_canceled=ctx.is_canceled)
            if result.returncode != 0:
                raise ValueError("rubberband failed")
            out_sr, output = wavutil.read_wav(target)
            if out_sr != sr or not output or not any(output):
                raise ValueError("invalid filtered PCM")
        except JobCanceledError:
            raise
        except Exception:
            raise StageError("ALIGN_FAILED", "估算时间排布的本地 rubberband 不变调变速失败；未裁剪音频或追加模型请求", "align") from None
        if ctx.is_canceled():
            raise JobCanceledError()
        return output


def _save_estimated_pcm(ctx, segment: Segment, samples: array, sr: int) -> str:
    directory = ctx.job_dir / "06_audio"
    if directory.is_symlink():
        raise StageError("ALIGN_FAILED", "对齐缓存目录不能是符号链接", "align")
    directory.mkdir(exist_ok=True)
    path = directory / f"seg_{segment.id:04d}_estimated.wav"
    if path.is_symlink():
        raise StageError("ALIGN_FAILED", "对齐缓存不能是符号链接", "align")
    fd, name = tempfile.mkstemp(prefix=".estimated-pcm-", suffix=".wav", dir=directory)
    os.close(fd)
    temporary = Path(name)
    try:
        wavutil.write_wav(temporary, samples, sr)
        if ctx.is_canceled():
            raise JobCanceledError()
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return str(path.relative_to(ctx.job_dir))


def _estimated_retry_factor(factor: float, used: int, capacity: int, limit: float, attempt: int) -> float:
    # Tiny tempo increments can leave the filter's tail on the same output
    # frame plateau. Spend the final existing pass at the locked tier cap
    # before declaring failure; never promote the tier or extend the budget.
    if attempt == 1:
        return limit
    return min(limit, max(factor + 0.000001, factor * used / capacity * 1.001))


def _run_estimated_reflow(ctx, prepared: _AlignmentPreparation) -> StageResult:
    """Place complete rendered clips against soft anchors, with no hard crop."""
    segments = prepared.synthesis.segments
    sr = wavutil.DEFAULT_SR
    capacity = max(1, round(prepared.total * sr))
    original_seconds = sum(segment.tts_duration for segment in segments)
    factor = max(1.0, original_seconds * sr / capacity)
    # The same two existing limits apply to the complete estimated timeline.
    # Filter-tail correction cannot promote a light-tier input to a new tier.
    tempo_limit = ATEMPO_MAX if factor <= ATEMPO_MAX else RUBBERBAND_MAX
    ctx.emit({"type": "log", "level": "warn", "message":
              "全部句段时间为估算值；按实际配音时长重新排布，保留完整音频。字幕需校对，不代表与原声精确对齐"})
    measured = []
    for attempt in range(3):
        if factor > tempo_limit:
            raise StageError("ALIGN_FAILED", "完整配音超过既有不变调变速容限，未裁剪音频", "align")
        tier = "none" if factor <= 1 else "atempo" if tempo_limit == ATEMPO_MAX else "rubberband"
        executable = shutil.which("rubberband") if tier == "rubberband" else None
        method = "none" if tier == "none" else "rubberband_cli" if executable else "ffmpeg_atempo"
        measured = []
        for index, segment in enumerate(segments):
            if ctx.is_canceled():
                raise JobCanceledError()
            samples = _load_tts_samples(review._safe_relative(ctx.job_dir, segment.tts_path), sr)
            _check_preparation(ctx, prepared, segment.tts_path)
            original_frames = len(samples)
            if factor > 1.0:
                samples = (_estimated_rubberband(ctx, samples, factor, sr, executable)
                           if executable else _estimated_atempo(ctx, samples, factor, sr))
                path = _save_estimated_pcm(ctx, segment, samples, sr)
            else:
                path = segment.tts_path
            if not samples:
                raise StageError("ALIGN_FAILED", "估算时间排布缺少完整配音，未裁剪音频", "align")
            measured.append({"id": segment.id, "path": path, "frames": len(samples),
                             "input_frames": original_frames, "pcm_sha256": hashlib.sha256(samples.tobytes()).hexdigest(),
                             "filter_method": method, "stretch_tier": tier, "tempo": factor})
            ctx.emit({"type": "progress", "stage": "align", "done": index + 1, "total": len(segments),
                      "message": f"实测完整配音 {index + 1}/{len(segments)}，统一倍率 {factor:.6f}（第 {attempt + 1} 次）"})
        used = sum(item["frames"] for item in measured)
        if used <= capacity:
            break
        # Refilter the originals at one uniform corrected rate, never refilter
        # a previously stretched clip and never discard an overflowing tail.
        if attempt == 2 or factor >= tempo_limit:
            raise StageError("ALIGN_FAILED", "本地变速后的完整配音仍超出视频时长，未裁剪音频；需调整译文或配音后重试", "align")
        factor = _estimated_retry_factor(factor, used, capacity, tempo_limit, attempt)
    _check_preparation(ctx, prepared)
    out = wavutil.silence(capacity / sr, sr)
    cursor = 0
    remaining = sum(item["frames"] for item in measured)
    placements = []
    for index, (segment, item) in enumerate(zip(segments, measured)):
        if ctx.is_canceled():
            raise JobCanceledError()
        latest = capacity - remaining
        start = max(cursor, min(round(segment.start * sr), latest))
        end = start + item["frames"]
        if start < cursor or end > capacity:
            raise StageError("ALIGN_FAILED", "完整配音无法无重叠放入时间轴，未裁剪音频", "align")
        samples = _load_tts_samples(review._safe_relative(ctx.job_dir, item["path"]), sr)
        if len(samples) != item["frames"] or hashlib.sha256(samples.tobytes()).hexdigest() != item["pcm_sha256"]:
            raise StageError("ALIGN_FAILED", "完整配音在排布期间发生变化，未发布成品", "align")
        wavutil.overlay(out, samples, start)
        # The range is exactly the complete filtered PCM, not a cropped cue.
        if hashlib.sha256(out[start:end].tobytes()).hexdigest() != item["pcm_sha256"]:
            raise StageError("ALIGN_FAILED", "完整配音放置校验失败，未发布成品", "align")
        segment.tts_path = item["path"]
        segment.tts_duration = item["frames"] / sr
        segment.align_action = tier
        segment.align_ratio = round(segment.tts_duration / max(0.05, segment.end - segment.start), 3)
        segment.rendered_start, segment.rendered_end = start / sr, end / sr
        quality.flag(segment, "ALIGN_ESTIMATED_REFLOW")
        placements.append({**item, "start_frame": start, "end_frame": end})
        cursor, remaining = end, remaining - item["frames"]
        ctx.emit({"type": "progress", "stage": "align", "done": index + 1, "total": len(segments),
                  "message": f"seg_{segment.id:04d} 完整配音按估算锚点排布，字幕需校对"})
    _check_preparation(ctx, prepared)
    wavutil.write_wav(ctx.job_dir / "06_dubbed.wav", out, sr)
    artifact = AlignArtifact(segments=segments, dubbed_path="06_dubbed.wav", duration=capacity / sr).model_dump()
    artifact["_estimated_timing"] = {"schema": 1, "policy": "complete_pcm_soft_anchors", "source_timing": "estimated_not_word_alignment",
                                     "sample_rate": sr, "capacity_frames": capacity, "input_seconds": original_seconds,
                                     "uniform_tempo": factor, "stretch_tier": tier, "filter_method": method,
                                     "tempo_limit": tempo_limit, "filter_passes": attempt + 1, "placements": placements}
    if method == "ffmpeg_atempo":
        artifact["_estimated_timing"]["uniform_atempo"] = factor
    review.atomic_json(ctx.job_dir / "06_aligned.json", artifact)
    return StageResult(artifacts=["06_aligned.json", "06_dubbed.wav"],
                       summary=f"完整配音重新排布：{len(segments)} 句，统一倍率 {factor:.6f}；估算字幕仍需校对")


def align_segment(
    ctx,
    seg: Segment,
    samples: array,
    sr: int,
    next_start: float | None,
    ref_audio: Path | None = None,
    ref_text: str | None = None,
    terms: dict | None = None,
) -> tuple[array, str]:
    """对单句做时长对齐决策与渲染，返回 (最终采样, action)。

    独立函数便于单测分级策略。会就地更新 seg.text_zh / tts_duration / align_ratio。
    ref_audio/ref_text 为 synthesize 阶段落盘的克隆参考（05_voice_ref.json），
    rewrite 重合成时复用，避免克隆音色突变。
    """
    from yt2zh.window_audio_cache import assert_no_uncommitted_alignment_operation

    ctx._quality_segment = seg
    seg_dur = max(0.05, seg.end - seg.start)
    tts_dur = (
        seg.tts_duration
        if seg.tts_duration is not None
        else wavutil.clip_seconds(samples, sr)
    )
    ratio = tts_dur / seg_dur
    seg.align_ratio = round(ratio, 3)

    if ratio <= 1.0:
        return samples, "none"
    if ratio <= ATEMPO_MAX:
        return _fit(ctx, samples, ratio, sr), "atempo"

    # ratio > 1.15：限字重写回调（最多 MAX_REWRITE 次）
    action = "rewrite"
    rewriter = ctx.backends.rewriter
    duration_rewrite = (_uses_duration_rewrite(rewriter)
                        and getattr(ctx, "_duration_model_unavailable", None) is not rewriter)
    saved_text = seg.text_zh or ""
    if rewriter is not None and not duration_rewrite:
        quality.flag(seg, "ALIGN_REWRITE_FAILED")
    for _ in range(MAX_REWRITE if duration_rewrite else 0):
        adjustment = None
        if ctx.is_canceled(): raise JobCanceledError()
        try:
            units = estimate_zh_syllables(seg.text_zh or "")
            measured_duration = wavutil.clip_seconds(samples, sr)
            if units < 2 or measured_duration <= 0:
                raise ValueError("当前译文或音频不足以校准音节预算")
            budget = max(1, min(units - 1, int(units * seg_dur / measured_duration)))
            operation = f"segment:{seg.id}:rewrite:{_}"
            assert_no_uncommitted_alignment_operation(ctx.job_dir, operation)
            with request_scope(ctx, operation, "align"):
                new_text = rewriter.rewrite_for_duration(
                    seg.text, saved_text, budget, terms_for_shortening(terms, seg.id),
                )
            if ctx.is_canceled(): raise JobCanceledError()
            if not isinstance(new_text, str) or not new_text.strip():
                raise ValueError("重写返回空白或非法译文")
            if isinstance(new_text, AuditedDurationText):
                adjustment = {"segment_id": seg.id, "attempt": _ + 1, "accepted": False,
                              "text_adjustment": new_text.audit.as_dict()}
                if not hasattr(ctx, "_duration_rewrite_adjustments"):
                    ctx._duration_rewrite_adjustments = []
                ctx._duration_rewrite_adjustments.append(adjustment)
            new_text = new_text.strip()
        except JobCanceledError:
            raise
        except Exception as error:
            propagate_unknown(error, "align")
            if ctx.is_canceled(): raise JobCanceledError()
            quality.flag(seg, "ALIGN_REWRITE_FAILED")
            if (getattr(error, "execution_state", None) == "rejected"
                    and getattr(error, "error_kind", None) == "model_unavailable"):
                ctx._duration_model_unavailable = rewriter
                ctx.emit({"type": "log", "level": "warn",
                          "message": "时长改写服务无法执行所选模型，本阶段停止后续改写；"
                                     "保留原译文，超时长片段继续接受质量检查"})
            else:
                ctx.emit({"type":"log","level":"warn","message":f"seg_{seg.id:04d} 重写失败，保留原文字并退回变速"})
            break
        if (new_text == seg.text_zh or (
            estimate_zh_syllables(new_text) >= units if duration_rewrite
            else len(new_text) >= len(seg.text_zh or "")
        )):
            break
        # Keep original synthesis samples immutable; rewritten text belongs to
        # the alignment artifact, not 05_synthesis.json.
        rewrite_dir = ctx.job_dir / "06_audio"
        if rewrite_dir.is_symlink():
            raise StageError("ALIGN_FAILED", "对齐缓存目录不能是符号链接", "align")
        rewrite_dir.mkdir(exist_ok=True)
        tts_path = rewrite_dir / f"seg_{seg.id:04d}_rewrite_{_ + 1}.wav"
        if tts_path.is_symlink():
            raise StageError("ALIGN_FAILED", "对齐缓存不能是符号链接", "align")
        try:
            # 重合成成功后才提交 new_text：失败时 seg.text_zh/tts_duration 保持
            # 旧值，字幕（文本）与音频（旧合成）保持一致（回滚语义）
            operation = f"segment:{seg.id}:tts:{_}"
            assert_no_uncommitted_alignment_operation(ctx.job_dir, operation)
            with request_scope(ctx, operation, "align"):
                ctx.backends.tts.synthesize(new_text, tts_path, ref_audio, ref_text)
            if ctx.is_canceled(): raise JobCanceledError()
            stats = quality.audio_stats(tts_path, ctx.is_canceled)
            if stats["peak"] == 0: raise ValueError("重合成返回静音")
            new_duration = round(stats["duration"], 3)
            new_samples = _load_tts_samples(tts_path, sr)
        except JobCanceledError:
            tts_path.unlink(missing_ok=True)
            raise
        except Exception as e:
            raise_for_speech_limit(e, "align", seg.id)
            propagate_unknown(e, "align")
            if ctx.is_canceled():
                tts_path.unlink(missing_ok=True)
                raise JobCanceledError()
            quality.flag(seg, "ALIGN_REWRITE_FAILED")  # noqa: BLE001 - 重写重合成失败则退回变速
            ctx.emit(
                {
                    "type": "log",
                    "level": "warn",
                    "message": f"seg_{seg.id:04d} 重写后重合成失败（{e}），退回变速",
                }
            )
            break
        for code in getattr(ctx.backends.tts, "last_quality_flags", []):
            if code in quality.SEVERITIES: quality.flag(seg, code)
        quality.flag(seg, "ALIGN_REWRITTEN")
        seg.text_zh = new_text
        seg.tts_path = str(tts_path.relative_to(ctx.job_dir))
        seg.tts_duration = new_duration
        if adjustment is not None:
            adjustment["accepted"] = True
        samples = new_samples
        ratio = seg.tts_duration / seg_dur
        if ratio <= ATEMPO_MAX:
            return _fit(ctx, samples, ratio, sr), action

    # 仍超 1.15：变速至 ≤1.3
    if ratio <= RUBBERBAND_MAX:
        return _stretch(ctx, samples, ratio, sr), "rubberband"

    # 变速超限：允许微量侵占后邻停顿
    borrow = 0.0
    if next_start is not None:
        borrow = max(0.0, next_start - seg.end)
    available = seg_dur + borrow
    need = seg.tts_duration / available if available > 0 else ratio
    if need <= RUBBERBAND_MAX:
        quality.flag(seg, "ALIGN_BORROWED_PAUSE")
        ctx.emit(
            {
                "type": "log",
                "level": "warn",
                "message": f"seg_{seg.id:04d} 侵占后邻停顿 {borrow:.2f}s（ratio={ratio:.2f}）",
            }
        )
        return _stretch(ctx, samples, need, sr), "pad"

    # 极端情况：1.3 倍变速后截断到可用窗口
    ctx.emit(
        {
            "type": "log",
            "level": "error",
            "message": f"seg_{seg.id:04d} ratio={ratio:.2f} 超硬上限，强制 1.3× 并截断",
        }
    )
    quality.flag(seg, "ALIGN_TRUNCATED")
    fitted = _stretch(ctx, samples, RUBBERBAND_MAX, sr)
    max_len = int(available * sr)
    return fitted[:max_len], "pad"


def _finish_source_tail(ctx, prepared, result):
    if getattr(prepared, 'source_audio_tail', None) is not None:
        from yt2zh.stages.source_tail_audio import finalize_source_audio_tail
        result = finalize_source_audio_tail(ctx, prepared, result)
    if ctx.options.source_audio_head is not None:
        from yt2zh.source_audio_head import finalize_source_audio_head
        result = finalize_source_audio_head(ctx, prepared, result)
    return result


def run(ctx) -> StageResult:
    # A changed prompt/configuration must not turn a prior uncertain operation
    # into a fresh automatic request, including the non-window alignment route.
    from yt2zh.window_audio_cache import assert_no_uncertain_alignment
    assert_no_uncertain_alignment(ctx.job_dir)
    # A determinate model rejection suppresses only this run and this backend.
    ctx._duration_model_unavailable = None
    ctx._duration_rewrite_adjustments = []
    prepared = getattr(ctx, "_align_preparation", None)
    if prepared is None:
        prepare_admission(ctx)
        prepared = ctx._align_preparation
    ctx._align_preparation = None  # A subsequent explicit run scans its own input.
    _check_preparation(ctx, prepared)
    synthesis = prepared.synthesis

    sr = wavutil.DEFAULT_SR
    total = prepared.total
    if prepared.window_groups:
        from yt2zh.stages.window_alignment import run_windowed
        return _finish_source_tail(ctx, prepared, run_windowed(ctx, prepared, prepared.window_groups))
    if prepared.estimated_reflow:
        return _finish_source_tail(ctx, prepared, _run_estimated_reflow(ctx, prepared))
    out = wavutil.silence(total, sr)

    # rewrite 重合成时复用 synthesize 阶段落盘的克隆参考，避免音色突变
    ref_audio, ref_text = load_voice_ref(ctx.job_dir)

    segments = synthesis.segments
    terms = load_duration_terms(ctx.job_dir, segments) if prepared.requires_models else {}
    n = len(segments)
    for i, seg in enumerate(segments):
        if (not math.isfinite(seg.start) or not math.isfinite(seg.end)
                or seg.start < 0 or seg.end <= seg.start or seg.start >= total
                or (i and seg.start < segments[i-1].start)):
            raise StageError("ALIGN_FAILED", "句段时间轴无效或超出源媒体", "align")
        if ctx.is_canceled():
            raise JobCanceledError()
        if not seg.tts_path:
            raise StageError(
                "ALIGN_FAILED", f"seg_{seg.id:04d} 缺少 tts_path", "align"
            )
        samples = _load_tts_samples(review._safe_relative(ctx.job_dir, seg.tts_path), sr)
        _check_preparation(ctx, prepared, seg.tts_path)
        next_start = segments[i + 1].start if i + 1 < n else None
        if seg.id in prepared.usable:
            final, action = align_segment(ctx, seg, samples, sr, next_start, ref_audio, ref_text, terms)
        else:
            # Keep partial-failure evidence for quality/export; never request a
            # rewrite or TTS correction for a failed/unverified input segment.
            final, action = samples, "none"
            seg.align_ratio = round(seg.tts_duration / max(0.05, seg.end - seg.start), 3)
        seg.align_action = action  # type: ignore[assignment]

        # 放置窗口：段起点开始，不越过下一段起点（pad 情况允许借用停顿）
        window_end = total
        if next_start is not None:
            window_end = min(window_end, next_start)
        start_sample = int(seg.start * sr)
        max_len = max(0, int(window_end * sr) - start_sample)
        if prepared.source_audio_tail is not None and start_sample + len(final) > round(total * sr):
            raise StageError("ALIGN_FAILED", "完整配音越过用户确认的原声尾段起点，未裁剪或覆盖原声", "align")
        if len(final) > max_len + int(0.02 * sr):
            quality.flag(seg, "ALIGN_TRUNCATED")
        final = final[:max_len]
        seg.rendered_start = start_sample / sr
        seg.rendered_end = (start_sample + len(final)) / sr
        wavutil.overlay(out, final, start_sample)
        ctx.emit(
            {
                "type": "progress",
                "stage": "align",
                "done": i + 1,
                "total": n,
                "message": f"seg_{seg.id:04d} action={action} ratio={seg.align_ratio}",
            }
        )

    dubbed = ctx.job_dir / "06_dubbed.wav"
    _check_preparation(ctx, prepared)
    wavutil.write_wav(dubbed, out, sr)
    artifact = AlignArtifact(segments=segments, dubbed_path="06_dubbed.wav", duration=total).model_dump()
    if ctx._duration_rewrite_adjustments:
        artifact["_duration_rewrite_adjustments"] = ctx._duration_rewrite_adjustments
    review.atomic_json(ctx.job_dir / "06_aligned.json", artifact)
    return _finish_source_tail(ctx, prepared, StageResult(
        artifacts=["06_aligned.json", "06_dubbed.wav"],
        summary=f"对齐完成：{n} 句，配音轨 {total:.2f}s",
    ))
