"""Complete narration placement bounded by real ASR input windows.

Window bounds are acoustic input provenance, not word alignment. Soft sentence
anchors may move only inside their own window; future windows never lend time.
"""
from __future__ import annotations

from dataclasses import dataclass
import copy
import hashlib
import math
import os
from pathlib import Path
import shutil
import tempfile
import wave

from yt2zh import quality, review, wavutil
from yt2zh.backends.base import AuditedDurationText, estimate_zh_syllables
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.request_state import RequestReplayBlocked, digest as request_digest, propagate_unknown, raise_for_speech_limit, request_scope
from yt2zh.schemas import AlignArtifact, Segment, SourceWindow, StageResult

MAX_WINDOW_SECONDS = 12.0
WINDOW_PADDING_SECONDS = 0.25


def _fail(message: str):
    raise StageError("ALIGN_FAILED", message, "align")


@dataclass(frozen=True)
class WindowGroup:
    source_window: SourceWindow
    segments: list[Segment]
    end_capacity: float

    @property
    def index(self): return self.source_window.index
    @property
    def start(self): return self.source_window.start
    @property
    def end(self): return self.source_window.end
    @property
    def method(self): return self.source_window.method
    @property
    def capacity(self): return self.end_capacity - self.start


def plan_windows(segments: list[Segment], total: float) -> list[WindowGroup]:
    """Return [] for wholly unwindowed input; reject every mixed/bad window.

    Empty ASR windows may leave index gaps. A previously seen index may never
    reappear, and one index must always describe exactly one <=12-second window.
    """
    if not math.isfinite(total) or total <= 0:
        _fail("源音频时长无效，无法规划局部配音窗口")
    if not segments or not any(segment.source_window is not None for segment in segments):
        return []
    if any(segment.source_window is None for segment in segments):
        _fail("句段混合了有窗口和无窗口的源时间，不能全局重排")
    grouped = []
    seen_ids = set()
    previous_start = -1.0
    for segment in segments:
        window = segment.source_window
        if (not isinstance(window, SourceWindow) or type(window.index) is not int or window.index < 1
                or window.method != "pcm_energy_v1" or not math.isfinite(window.start)
                or not math.isfinite(window.end) or window.start < 0 or window.end <= window.start
                or window.end - window.start > MAX_WINDOW_SECONDS + 1e-6 or window.end > total + 1e-6):
            _fail("源窗口无效或超过12秒，拒绝恢复全片估算排布")
        if (type(segment.id) is not int or not 0 < segment.id <= review.MAX_SEGMENT_ID
                or segment.id in seen_ids
                or not math.isfinite(segment.start) or not math.isfinite(segment.end)
                or segment.start < window.start - 1e-6 or segment.end > window.end + 1e-6
                or segment.end <= segment.start or segment.start < previous_start):
            _fail("句段编号、时间顺序或源窗口边界无效")
        if grouped and window.index == grouped[-1][0].index:
            if window != grouped[-1][0]:
                _fail("同一源窗口编号对应不同边界，不能使用混合缓存")
            grouped[-1][1].append(segment)
        else:
            if grouped and (window.index <= grouped[-1][0].index or window.start < grouped[-1][0].end - 1e-6):
                _fail("源窗口编号重复、倒序或时间重叠，不能跨窗口借时")
            grouped.append((window.model_copy(deep=True), [segment]))
        seen_ids.add(segment.id)
        previous_start = segment.start
    result = []
    for index, (window, members) in enumerate(grouped):
        next_start = grouped[index + 1][0].start if index + 1 < len(grouped) else total
        end_capacity = min(window.end + WINDOW_PADDING_SECONDS, next_start, total)
        if end_capacity <= window.start:
            _fail("源窗口没有可用配音容量")
        result.append(WindowGroup(window, members, end_capacity))
    return result


def needs_duration_rewrite(groups: list[WindowGroup], sr: int) -> bool:
    """Conservative admission estimate; actual complete PCM decides execution.

    A resampled clip may round up one frame. Never admit a model-free stage on
    a rounded duration that could put its local window over the existing limit.
    """
    from yt2zh.stages import align
    if type(sr) is not int or sr <= 0:
        _fail("局部窗口采样率无效")
    needed = False
    for group in groups:
        capacity = math.floor(group.end_capacity * sr + 1e-9) - math.ceil(group.start * sr - 1e-9)
        if capacity <= 0:
            _fail("源窗口没有可用配音帧")
        frames = 0
        for segment in group.segments:
            duration = segment.tts_duration
            if duration is None or not math.isfinite(duration) or duration <= 0:
                _fail("源窗口缺少有效的实测配音时长")
            frames += math.ceil(duration * sr) + 1
        needed |= frames > capacity * align.RUBBERBAND_MAX
    return needed


def _pcm_provenance(segment, clip, sr):
    return {"path": segment.tts_path, "text_zh": segment.text_zh,
            "frames": len(clip), "duration": len(clip)/sr,
            "pcm_sha256": hashlib.sha256(clip.tobytes()).hexdigest()}


def _rewrite_log(ctx, group, message, *, segment=None, attempt=None, level="info"):
    prefix = f"源窗口 {group.index}"
    if segment is not None: prefix += f" seg_{segment.id:04d}"
    if attempt is not None: prefix += f" 第{attempt}次"
    ctx.emit({"type": "log", "level": level, "message": f"{prefix}：{message}"})


def _validation_reason(error):
    # Inspect only to select a fixed safe label. Never copy an exception/body,
    # endpoint, credential or model response into diagnostic output.
    text = str(error)
    for needle, reason in (("音节预算", "budget_out_of_range"), ("编号", "numbered_translation"),
                           ("固定术语", "fixed_term_missing"), ("中文句子", "not_chinese"),
                           ("纯译文", "not_plain_translation"), ("思考内容", "not_plain_translation"),
                           ("没有可用于配音", "empty_translation"), ("完整文本", "incomplete_text")):
        if needle in text: return reason
    return "received_validation_failed"


def _received_validation(ctx, operation, error):
    """Only a complete received, unusable answer permits a different request.

    The observer is authoritative: a backend's local validation exception may
    otherwise look not_sent. Unknown/sent never becomes a shortening retry.
    """
    propagate_unknown(error, "align")
    journal = getattr(ctx, "requests", None)
    if journal is None:
        return False
    rows = [row for row in journal._read()["attempts"]
            if row["operation_hash"] == request_digest(["align", operation])]
    if rows and rows[-1]["state"] in ("sent", "unknown"):
        raise RequestReplayBlocked("align") from error
    return bool(rows and rows[-1]["state"] == "received"
                and getattr(error, "execution_state", None) == "invalid_response")


def _rewrite_context(ctx, prepared):
    from yt2zh.stages import align
    from yt2zh.reference_audio import task_reference

    # Capture these inputs before parsing/inspection and verify them after it.
    names = ["04_translation.json"]
    if ctx.options.clone_voice:
        names += ["05_voice_ref.json", "05_ref.wav"]
    try:
        for name in names:
            prepared.stamps[name] = align._input_stamp(review._safe_relative(ctx.job_dir, name))
        terms = align.load_duration_terms(ctx.job_dir, prepared.synthesis.segments)
        ref_audio, ref_text = None, None
        if ctx.options.clone_voice:
            reference = task_reference(ctx.job_dir)
            if reference["state"] != "current":
                _fail("局部时长重合成缺少当前合成绑定的有效参考音频，未改用预置音色")
            ref_audio = review._safe_relative(ctx.job_dir, reference["audio"])
            ref_text = reference["text"]
        align._check_preparation(ctx, prepared)
        return terms, ref_audio, ref_text
    except (OSError, review.ReviewError):
        _fail("局部时长重合成缺少安全、匹配的译文或参考音频")


def _shorten_group(ctx, prepared, group, clips, capacity, sr, context):
    """Normal rewrite/TTS, only for a window exceeding the existing hard tier.

    All candidates are measured whole. A candidate changes the in-memory align
    artifact only after it is non-silent and truly shorter; 04/05 stay immutable.
    """
    from yt2zh.stages import align
    from yt2zh.window_audio_cache import assert_no_uncommitted_alignment_operation

    rewriter = getattr(getattr(ctx, "backends", None), "rewriter", None)
    if not align._uses_duration_rewrite(rewriter):
        _fail(f"源窗口 {group.index} 完整配音超过局部1.3倍上限，且未配置可用时长改写能力；未跨窗借时或裁剪音频")
    terms, ref_audio, ref_text = context
    clips = list(clips)
    history = {segment.id: [] for segment, unused in clips}
    _rewrite_log(ctx, group, f"局部配音 {sum(len(clip) for unused, clip in clips)/sr:.3f}s，"
                 f"窗口容量 {capacity/sr:.3f}s，1.3倍上限 {capacity*align.RUBBERBAND_MAX/sr:.3f}s；开始有界时长改写")
    # Predict toward the existing preferred speed tier, leaving room for TTS
    # duration variance. This is a budget target, not a stricter acceptance cap:
    # every complete synthesized PCM still passes the unchanged 1.3 hard gate.
    target = max(1, math.floor(capacity * align.ATEMPO_MAX) - math.ceil(.02 * sr))
    order = sorted(range(len(clips)), key=lambda i: len(clips[i][1]), reverse=True)
    for position in order:
        segment, pcm = clips[position]
        previous_budget = None
        synthesized_texts = set()
        for attempt in range(1, align.MAX_REWRITE + 1):
            total = sum(len(clip) for unused, clip in clips)
            if total <= capacity * align.RUBBERBAND_MAX:
                return clips, history
            align._check_preparation(ctx, prepared)
            units = estimate_zh_syllables(segment.text_zh or "")
            if units < 2:
                break
            desired = max(1, len(pcm) - (total - target))
            budget = max(1, min(units-1, math.floor(units * desired / len(pcm))))
            if previous_budget is not None:
                # A one-unit decrement leaves almost the same +/-20% backend
                # interval. Cross the prior tolerance width, while retaining
                # actual measured-deficit calibration and a positive budget.
                tighter = max(1, previous_budget - max(2, math.ceil(previous_budget * .2)))
                budget = min(budget, tighter)
                if budget >= previous_budget:
                    break  # Budget one cannot become a distinct tighter request.
            if budget < 1:
                break
            previous_budget = budget
            relative = f"06_audio/seg_{segment.id:04d}_rewrite_{attempt}.wav"
            candidate = review._safe_relative(ctx.job_dir, relative)
            if candidate.exists():
                _fail("局部重合成缓存已存在，未覆盖或自动重放请求；请显式重新执行")
            operation = f"window:{group.index}:segment:{segment.id}:rewrite:{attempt}"
            record = {"attempt": attempt, "budget": budget, "source_text": segment.text,
                      "before": _pcm_provenance(segment, pcm, sr), "accepted": False}
            history[segment.id].append(record)
            _rewrite_log(ctx, group, f"改写预算 {budget} 发音单位，当前 {units} 单位/{len(pcm)/sr:.3f}s，"
                         f"窗口配音 {total/sr:.3f}s", segment=segment, attempt=attempt)
            try:
                assert_no_uncommitted_alignment_operation(ctx.job_dir, operation)
                with request_scope(ctx, operation, "align"):
                    text = rewriter.rewrite_for_duration(segment.text, segment.text_zh or "",
                                                         budget, align.terms_for_shortening(terms, segment.id))
            except JobCanceledError:
                raise
            except Exception as error:
                try:
                    received = _received_validation(ctx, operation, error)
                except RequestReplayBlocked:
                    _rewrite_log(ctx, group, "改写结果未确认，停止提交后续请求；reason=unknown_result",
                                 segment=segment, attempt=attempt, level="warn")
                    raise
                if ctx.is_canceled(): raise JobCanceledError()
                if (getattr(error, "execution_state", None) == "rejected"
                        and getattr(error, "error_kind", None) == "model_unavailable"):
                    ctx._duration_model_unavailable = rewriter
                    _rewrite_log(ctx, group, "改写模型不可用，停止本阶段；reason=model_unavailable",
                                 segment=segment, attempt=attempt, level="warn")
                    _fail(f"源窗口 {group.index} 时长改写模型不可用，未重试或替换服务")
                if received:
                    record["result"] = "received_validation_failed"
                    _rewrite_log(ctx, group, "已收到改写响应但校验未通过；reason="+_validation_reason(error),
                                 segment=segment, attempt=attempt, level="warn")
                    continue
                _rewrite_log(ctx, group, "改写未得到可确认结果，停止提交后续请求；reason=unconfirmed_response",
                             segment=segment, attempt=attempt, level="warn")
                _fail(f"源窗口 {group.index} 时长改写未得到可确认结果，未自动重试")
            align._check_preparation(ctx, prepared)
            if isinstance(text, AuditedDurationText):
                # Capture before strip() returns a plain str; provenance belongs
                # to this one response, never mutable backend-global state.
                record["text_adjustment"] = text.audit.as_dict()
            # This is a completed return, not an uncertain POST. A different,
            # tighter budget is allowed within the bounded normal algorithm.
            if (not isinstance(text, str) or not text.strip()
                    or estimate_zh_syllables(text) >= units):
                record["result"] = "received_not_shorter_text"
                reason = "empty_translation" if not isinstance(text, str) or not text.strip() else "text_not_shorter"
                _rewrite_log(ctx, group, "已收到改写结果但未接受；reason="+reason,
                             segment=segment, attempt=attempt, level="warn")
                continue
            text = text.strip()
            record["text_zh"] = text
            if text in synthesized_texts:
                record["result"] = "received_duplicate_candidate"
                _rewrite_log(ctx, group, "再次收到相同候选译文，不重复提交已尝试的配音；reason=duplicate_received_candidate",
                             segment=segment, attempt=attempt, level="warn")
                continue
            _rewrite_log(ctx, group, f"改写结果 {estimate_zh_syllables(text)} 发音单位，开始重合成并测量完整音频",
                         segment=segment, attempt=attempt)
            folder = review._safe_relative(ctx.job_dir, "06_audio")
            folder.mkdir(exist_ok=True)
            fd, name = tempfile.mkstemp(prefix=".window-rewrite-", suffix=".wav", dir=folder)
            os.close(fd)
            temporary = Path(name)
            operation = f"window:{group.index}:segment:{segment.id}:tts:{attempt}"
            synthesized_texts.add(text)
            try:
                try:
                    assert_no_uncommitted_alignment_operation(ctx.job_dir, operation)
                    with request_scope(ctx, operation, "align"):
                        ctx.backends.tts.synthesize(text, temporary, ref_audio, ref_text)
                except JobCanceledError:
                    raise
                except Exception as error:
                    raise_for_speech_limit(error, "align", segment.id)
                    try:
                        received = _received_validation(ctx, operation, error)
                    except RequestReplayBlocked:
                        _rewrite_log(ctx, group, "重合成结果未确认，停止提交后续请求；reason=unknown_result",
                                     segment=segment, attempt=attempt, level="warn")
                        raise
                    if ctx.is_canceled(): raise JobCanceledError()
                    if received:
                        record["result"] = "received_invalid_audio"
                        _rewrite_log(ctx, group, "已收到重合成响应但音频校验未通过；reason=invalid_audio",
                                     segment=segment, attempt=attempt, level="warn")
                        continue
                    _rewrite_log(ctx, group, "重合成未得到可确认结果，停止提交后续请求；reason=unconfirmed_response",
                                 segment=segment, attempt=attempt, level="warn")
                    _fail(f"源窗口 {group.index} 重合成未得到可确认结果，未自动重试")
                align._check_preparation(ctx, prepared)
                try:
                    review._regular(temporary)
                    replacement = align._load_tts_samples(temporary, sr)
                except (OSError, ValueError, EOFError, wave.Error, review.ReviewError):
                    record["result"] = "received_invalid_audio"
                    _rewrite_log(ctx, group, "重合成已返回但完整WAV不可用；reason=invalid_audio",
                                 segment=segment, attempt=attempt, level="warn")
                    continue
                record["after"] = {"path": relative, "text_zh": text, "frames": len(replacement),
                                   "duration": len(replacement)/sr,
                                   "pcm_sha256": hashlib.sha256(replacement.tobytes()).hexdigest()}
                if not replacement or not any(replacement) or len(replacement) >= len(pcm):
                    record["result"] = "received_not_shorter_audio"
                    reason = "empty_audio" if not replacement else "silent_audio" if not any(replacement) else "audio_not_shorter"
                    _rewrite_log(ctx, group, f"实测候选 {len(replacement)/sr:.3f}s，原配音 {len(pcm)/sr:.3f}s，"
                                 f"未接受；reason={reason}", segment=segment, attempt=attempt, level="warn")
                    continue
                # Exclusive publish: neither a previous cache nor an input can
                # be overwritten, even if a candidate appears during inference.
                review._safe_relative(ctx.job_dir, relative)
                try:
                    os.link(temporary, candidate, follow_symlinks=False)
                except FileExistsError:
                    _fail("局部重合成缓存发生冲突，未覆盖现有文件")
                temporary.unlink()
                prepared.stamps[relative] = align._input_stamp(candidate)
                align._check_preparation(ctx, prepared)
                segment.text_zh, segment.tts_path = text, relative
                segment.tts_duration, segment.tts_status = len(replacement)/sr, "generated"
                quality.flag(segment, "ALIGN_REWRITTEN")
                for code in getattr(ctx.backends.tts, "last_quality_flags", []):
                    if code in quality.SEVERITIES:
                        quality.flag(segment, code)
                pcm = replacement
                clips[position] = (segment, pcm)
                record["accepted"], record["result"] = True, "shorter_complete_pcm"
                _rewrite_log(ctx, group, f"实测候选 {len(replacement)/sr:.3f}s，原配音 {record['before']['duration']:.3f}s，"
                             f"接受完整缩短音频；窗口配音现为 {sum(len(clip) for unused, clip in clips)/sr:.3f}s；reason=accepted",
                             segment=segment, attempt=attempt)
            finally:
                temporary.unlink(missing_ok=True)
    if sum(len(clip) for unused, clip in clips) > capacity * align.RUBBERBAND_MAX:
        _rewrite_log(ctx, group, f"有界改写后配音仍为 {sum(len(clip) for unused, clip in clips)/sr:.3f}s，"
                     f"超过窗口1.3倍上限 {capacity*align.RUBBERBAND_MAX/sr:.3f}s；停止且未裁尾或跨窗借时；reason=window_still_overflow",
                     level="warn")
        _fail(f"源窗口 {group.index} 经有界时长改写与实测配音后仍超过局部1.3倍上限；未裁尾或跨窗借时")
    return clips, history


def run_windowed(ctx, prepared, groups: list[WindowGroup]) -> StageResult:
    # Lazy import avoids align -> window_alignment -> align import cycles.
    from yt2zh.stages import align

    align._check_preparation(ctx, prepared)
    expected = plan_windows(prepared.synthesis.segments, prepared.total)
    signature = lambda values: [(group.source_window.model_dump(), group.end_capacity,
                                [segment.id for segment in group.segments]) for group in values]
    if not groups or signature(groups) != signature(expected):
        _fail("局部窗口规划与当前合成不一致，请重新检查配音")
    segments = prepared.synthesis.segments
    forbidden = {"TTS_SILENCE_FALLBACK", "TTS_SILENT_AUDIO", "TTS_CACHE_UNVERIFIED", "ALIGN_TRUNCATED"}
    if any(segment.id not in prepared.usable or segment.tts_status != "generated"
           or forbidden.intersection(segment.quality_flags) or not segment.tts_path
           or len(Path(segment.tts_path).parts) < 2
           or Path(segment.tts_path).parts[0] != "05_audio" for segment in segments):
        _fail("局部窗口配音含静音、失败或未验证缓存，不能发布")
    sr = wavutil.DEFAULT_SR
    capacity = max(1, round(prepared.total * sr))
    inputs = []
    provenance = {}
    # Measure every group before inference or filtered output publication.
    for group in groups:
        first = math.ceil(group.start * sr - 1e-9)
        last = min(capacity, math.floor(group.end_capacity * sr + 1e-9))
        clips = []
        for segment in group.segments:
            align._check_preparation(ctx, prepared, segment.tts_path)
            clip = align._load_tts_samples(review._safe_relative(ctx.job_dir, segment.tts_path), sr)
            if not clip or not any(clip): _fail(f"源窗口 {group.index} 缺少完整非静音配音")
            clips.append((segment, clip))
            provenance[segment.id] = _pcm_provenance(segment, clip, sr)
        frames = sum(len(clip) for unused, clip in clips)
        if last <= first:
            _fail(f"源窗口 {group.index} 没有可用配音帧")
        inputs.append((group, first, last, clips, frames))
    overflow = any(frames > (last-first) * align.RUBBERBAND_MAX for unused, first, last, clips, frames in inputs)
    context = None
    if overflow:
        rewriter = getattr(getattr(ctx, "backends", None), "rewriter", None)
        if not align._uses_duration_rewrite(rewriter):
            index = next(group.index for group, first, last, clips, frames in inputs
                         if frames > (last-first) * align.RUBBERBAND_MAX)
            _fail(f"源窗口 {index} 完整配音超过局部1.3倍上限，且未配置可用时长改写能力；未跨窗借时或裁剪音频")
        context = _rewrite_context(ctx, prepared)
    rewritten_inputs = []
    cache_counts = {"hits": 0, "generated": 0}
    semantic_checks = []
    def check_semantic_inputs():
        for group, original_clips, first, last, expected in semantic_checks:
            if window_audio_cache.identity(ctx, prepared, group, original_clips, first, last, sr, context) != expected:
                _fail("超长窗口生成配置在执行期间变化，未缓存或发布")
    for group, first, last, clips, frames in inputs:
        history = {}
        cache = {"source": "not_needed", "key": None}
        original_frames = frames
        if frames > (last-first) * align.RUBBERBAND_MAX:
            from yt2zh import window_audio_cache
            objects = window_audio_cache.WindowObjects(ctx)
            original_clips = [(segment.model_copy(deep=True), pcm) for segment, pcm in clips]
            identity = window_audio_cache.identity(ctx, prepared, group, original_clips, first, last, sr, context)
            semantic_checks.append((group, original_clips, first, last, identity))
            cached = objects.load(identity, original_clips, sr)
            align._check_preparation(ctx, prepared)
            check_semantic_inputs()
            if cached is not None:
                restored, history, candidates = cached
                objects.restore(candidates, prepared)
                check_semantic_inputs()
                for (original, unused), (saved, unused_pcm) in zip(clips, restored):
                    for field in window_audio_cache._MUTABLE:
                        setattr(original, field, copy.deepcopy(getattr(saved, field)))
                clips = [(original, pcm) for (original, unused), (saved, pcm) in zip(clips, restored)]
                cache["source"] = "hit"
                cache_counts["hits"] += 1
                _rewrite_log(ctx, group, "复用已校验超长窗口改写与完整配音，未提交Homura或TTS请求")
            else:
                clips, history = _shorten_group(ctx, prepared, group, clips, last-first, sr, context)
                check_semantic_inputs()
                align._check_preparation(ctx, prepared)
                objects.store(identity, original_clips, clips, history, sr)
                cache["source"] = "generated"
                cache_counts["generated"] += 1
            cache["key"] = request_digest(identity)
            frames = sum(len(clip) for unused, clip in clips)
        rewritten_inputs.append((group, first, last, clips, frames, original_frames, history, cache))
    out = wavutil.silence(capacity / sr, sr)
    flat = []
    diagnostics = []
    completed = 0
    for group, first, last, originals, frames, original_frames, history, cache in rewritten_inputs:
        processed_inputs = {segment.id: _pcm_provenance(segment, clip, sr) for segment, clip in originals}
        factor = max(1.0, frames / (last-first))
        limit = align.ATEMPO_MAX if factor <= align.ATEMPO_MAX else align.RUBBERBAND_MAX
        for attempt in range(3):
            if factor > limit + 1e-12: _fail(f"源窗口 {group.index} 配音超过既有变速容限，未裁剪音频")
            tier = "none" if factor <= 1 else "atempo" if limit == align.ATEMPO_MAX else "rubberband"
            executable = shutil.which("rubberband") if tier == "rubberband" else None
            method = "none" if tier == "none" else "rubberband_cli" if executable else "ffmpeg_atempo"
            processed = []
            for segment, original in originals:
                if ctx.is_canceled(): raise JobCanceledError()
                clip = (align._estimated_rubberband(ctx, original, factor, sr, executable) if executable
                        else align._estimated_atempo(ctx, original, factor, sr)) if factor > 1 else original
                if not clip or not any(clip): _fail(f"源窗口 {group.index} 的变速配音为空或静音")
                processed.append((segment, original, clip))
            used = sum(len(clip) for unused, unused_original, clip in processed)
            if used <= last-first: break
            if attempt == 2 or factor >= limit:
                _fail(f"源窗口 {group.index} 的本地变速尾部仍超出容量，未裁剪音频或跨窗借时")
            factor = align._estimated_retry_factor(factor, used, last-first, limit, attempt)
        align._check_preparation(ctx, prepared)
        cursor, remaining = first, used
        placements = []
        for segment, original, clip in processed:
            start = max(cursor, min(round(segment.start*sr), last-remaining))
            end = start + len(clip)
            if start < first or start < cursor or end > last:
                _fail(f"源窗口 {group.index} 完整配音无法在局部边界内排布")
            path = align._save_estimated_pcm(ctx, segment, clip, sr) if factor > 1 else segment.tts_path
            align._check_preparation(ctx, prepared)
            wavutil.overlay(out, clip, start)
            digest = hashlib.sha256(clip.tobytes()).hexdigest()
            if hashlib.sha256(out[start:end].tobytes()).hexdigest() != digest:
                _fail("局部窗口完整PCM放置校验失败，未发布成品")
            segment.tts_path, segment.tts_duration = path, len(clip)/sr
            segment.rendered_start, segment.rendered_end = start/sr, end/sr
            segment.align_action = tier
            segment.align_ratio = round(segment.tts_duration/max(0.05, segment.end-segment.start), 3)
            quality.flag(segment, "ALIGN_WINDOW_REFLOW")
            placement = {"id": segment.id, "window_index": group.index, "path": path,
                         "input_frames": len(original), "frames": len(clip), "start_frame": start,
                         "end_frame": end, "pcm_sha256": digest, "tempo": factor,
                         "filter_method": method, "stretch_tier": tier,
                         "input_provenance": provenance[segment.id],
                         "processed_input": processed_inputs[segment.id],
                         "rewrites": history.get(segment.id, [])}
            placements.append(placement); flat.append(placement)
            cursor, remaining = end, remaining-len(clip)
            completed += 1
            ctx.emit({"type": "progress", "stage": "align", "done": completed, "total": len(segments),
                      "message": f"源窗口 {group.index} 内完整配音排布，不代表逐词对齐"})
        diagnostics.append({"source_window": group.source_window.model_dump(), "start_frame": first,
                            "end_capacity": group.end_capacity, "end_capacity_frame": last,
                            "original_input_seconds": original_frames/sr,
                            "input_seconds": frames/sr, "uniform_tempo": factor, "tempo_limit": limit,
                            "stretch_tier": tier, "filter_method": method, "filter_passes": attempt+1,
                            "rewrite_cache": cache,
                            "placements": placements})
    align._check_preparation(ctx, prepared)
    check_semantic_inputs()
    if ctx.is_canceled(): raise JobCanceledError()
    artifact = AlignArtifact(segments=segments, dubbed_path="06_dubbed.wav", duration=capacity/sr).model_dump()
    artifact["_window_timing"] = {"schema": 1, "policy": "complete_pcm_per_source_window",
        "source_timing": "asr_pcm_window_not_word_alignment", "sample_rate": sr,
        "capacity_frames": capacity, "max_source_window_seconds": MAX_WINDOW_SECONDS,
        "rewrite_cache": {"schema": 1, **cache_counts},
        "window_padding_seconds": WINDOW_PADDING_SECONDS, "groups": diagnostics, "placements": flat}
    target = review._safe_relative(ctx.job_dir, "06_dubbed.wav")
    review._safe_relative(ctx.job_dir, "06_aligned.json")
    fd, name = tempfile.mkstemp(prefix=".window-dubbed-", suffix=".wav", dir=ctx.job_dir)
    os.close(fd)
    try:
        wavutil.write_wav(Path(name), out, sr)
        align._check_preparation(ctx, prepared)
        check_semantic_inputs()
        if ctx.is_canceled(): raise JobCanceledError()
        review._safe_relative(ctx.job_dir, "06_dubbed.wav")
        os.replace(name, target)
        review.atomic_json(ctx.job_dir/"06_aligned.json", artifact)
    finally:
        Path(name).unlink(missing_ok=True)
    return StageResult(artifacts=["06_aligned.json", "06_dubbed.wav"],
                       summary=f"{len(segments)}句完整配音按{len(groups)}个真实源窗口排布；局部估算仍非逐词对齐")
