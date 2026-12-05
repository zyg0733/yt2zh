"""阶段 3：transcribe — ASR + 断句（ARCHITECTURE §5）。

断句策略（标点与长度启发式，不是NLP语义解析）：
1. 标点边界粗切：按句末标点（. ! ? 。！？）切句，词级时间戳回填；
2. 完整句优先：句末标点完整且不超过 asr_max_chars 三倍的句子保留；
   极长完整句或无句末标点的长段仍按 asr_max_chars 目标在词边界切分。
   按原文字符计数（含空格与标点），不按词数，不使用字幕行宽。
   无内部定位的完整词保留，可能超出目标；不编造词内时间。

输入：02_vocals.wav（若分离开启）否则 01_source.wav。
产物：03_transcript.json（TranscriptArtifact）。
"""

from __future__ import annotations

import difflib
from itertools import islice
import math
import os
import re
import tempfile
import wave
from pathlib import Path

from yt2zh.errors import JobCanceledError, StageError
from yt2zh import quality, review
from yt2zh.generation_identity import asr_cache_fingerprint, file_digest
from yt2zh.pcm_windows import MAX_SECONDS, PCMWindow, pcm_stamp, plan_pcm_windows, write_pcm_window
from yt2zh.request_state import propagate_unknown, request_scope
from yt2zh.schemas import Segment, SourceWindow, StageResult, TranscriptArtifact, Word

_SENTENCE_MARKS = re.compile(r"[.!?。！？]+[\"'”’」』）)\]]*")
_CJK = r"\u3400-\u9fff\uf900-\ufaff\U00020000-\U0003134f"
_TEXT_UNITS = re.compile(rf"[{_CJK}]|[^\s{_CJK}]+|\s+")
_ABBREVIATIONS = {"mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "e.g", "i.e"}
_COMPLETE_SENTENCE_TARGET_MULTIPLIER = 3


def _sentence_endings(text: str) -> list[int]:
    """Recognize visible sentence ends, without requiring CJK spaces.

    Decimal points and a small, explicit set of English initials/abbreviations
    stay in the same sentence. This is a boundary heuristic, not NLP alignment.
    """
    endings = []
    for mark in _SENTENCE_MARKS.finditer(text):
        punctuation = mark.group().rstrip("\"'”’」』）)]")
        after = text[mark.end():]
        is_cjk = any(char in "。！？" for char in punctuation)
        if not is_cjk and after and not (after[0].isspace() or re.match(rf"[{_CJK}]", after)):
            continue
        if punctuation == ".":
            token = re.search(r"([A-Za-z.]+)$", text[:mark.start()])
            if token and (token.group(1).casefold() in _ABBREVIATIONS
                          or re.fullmatch(r"(?:[A-Za-z]\.)*[A-Za-z]", token.group(1))):
                continue
        endings.append(mark.end())
    return endings


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    spans = []
    start = 0
    for end in _sentence_endings(text):
        if text[start:end].strip():
            spans.append((start, end))
        start = end
    if text[start:].strip():
        spans.append((start, len(text)))
    return spans


def _word_text_ranges(seg: Segment) -> list[tuple[int, int]] | None:
    """Map complete word text back to the original spelling and spacing."""
    positions = []
    folded = []
    for position, char in enumerate(seg.text):
        if not char.isspace():
            value = char.casefold()
            positions.extend([position] * len(value))
            folded.append(value)
    source = "".join(folded)
    texts = [re.sub(r"\s+", "", word.text).casefold() for word in seg.words]
    if not all(texts) or source != "".join(texts):
        return None
    ranges = []
    offset = 0
    for text in texts:
        ranges.append((positions[offset], positions[offset + len(text) - 1] + 1))
        offset += len(text)
    return ranges


def _segment_from_words(seg_id: int, words: list[Word], text: str | None = None,
                        source_window: SourceWindow | None = None) -> Segment:
    text = text if text is not None else " ".join(w.text for w in words)
    return Segment(
        id=seg_id,
        start=words[0].start,
        end=words[-1].end,
        text=text.strip(),
        words=list(words),
        source_window=source_window.model_copy(deep=True) if source_window else None,
    )


def _interpolate_segment(
    seg_id: int, start: float, end: float, text: str
) -> Segment:
    return Segment(id=seg_id, start=start, end=end, text=text.strip(),
                   quality_flags=["ASR_TIMING_ESTIMATED"])


def _interpolated_parts(seg: Segment, parts: list[str]) -> list[Segment]:
    parts = [part.strip() for part in parts if part.strip()]
    if len(parts) <= 1:
        return [seg]
    total_chars = sum(map(len, parts))
    span = seg.end - seg.start
    # Rounding must not turn a short source interval into zero-duration cues.
    if span <= 0 or round(span * 1000) < len(parts):
        return [seg]
    boundaries = [seg.start]
    used = 0
    for part in parts[:-1]:
        used += len(part)
        boundaries.append(round(seg.start + span * used / total_chars, 3))
    boundaries.append(seg.end)
    if any(end <= start for start, end in zip(boundaries, boundaries[1:])):
        return [seg]
    result = [_interpolate_segment(seg.id, start, end, part)
              for part, start, end in zip(parts, boundaries, boundaries[1:])]
    for part in result:
        part.source_window = seg.source_window.model_copy(deep=True) if seg.source_window else None
    return result


def split_by_punctuation(seg: Segment) -> list[Segment]:
    """按句末标点粗切。有词级时间戳时按词分组，否则按字符比例线性插值。"""
    if seg.words:
        groups: list[list[Word]] = []
        current: list[Word] = []
        ranges = _word_text_ranges(seg)
        boundaries = {end for _, end in _sentence_spans(seg.text)}
        texts = []
        group_start = 0
        for index, w in enumerate(seg.words):
            current.append(w)
            end = ranges[index][1] if ranges else None
            if end in boundaries:
                groups.append(current)
                texts.append(seg.text[ranges[group_start][0]:end])
                group_start = index + 1
                current = []
        if current:
            groups.append(current)
            texts.append(seg.text[ranges[group_start][0]:ranges[-1][1]] if ranges else None)
        if len(groups) <= 1:
            return [seg]
        return [_segment_from_words(seg.id, group, text, seg.source_window) for group, text in zip(groups, texts)]

    # 无词级时间戳：正则切句 + 字符比例插值时间
    return _interpolated_parts(seg, [seg.text[start:end] for start, end in _sentence_spans(seg.text)])


def split_by_max_chars(seg: Segment, max_chars: int) -> list[Segment]:
    """超长段二次切分：优先按词边界，无词则按字符硬切（时间线性插值）。"""
    if max_chars <= 0 or len(seg.text) <= max_chars:
        return [seg]

    if seg.words:
        groups: list[list[Word]] = []
        current: list[Word] = []
        cur_len = 0
        ranges = _word_text_ranges(seg)
        texts = []
        group_start = 0
        for index, w in enumerate(seg.words):
            add = len(w.text) + (1 if current else 0)
            candidate_len = (ranges[index][1] - ranges[group_start][0]) if ranges else cur_len + add
            if current and candidate_len > max_chars:
                groups.append(current)
                texts.append(seg.text[ranges[group_start][0]:ranges[index - 1][1]] if ranges else None)
                current = [w]
                cur_len = len(w.text)
                group_start = index
            else:
                current.append(w)
                cur_len += add
        if current:
            groups.append(current)
            texts.append(seg.text[ranges[group_start][0]:ranges[-1][1]] if ranges else None)
        if len(groups) <= 1:
            return [seg]
        return [_segment_from_words(seg.id, group, text, seg.source_window) for group, text in zip(groups, texts)]

    # CJK text has no mandatory spaces. Keep Latin terms whole while using
    # individual CJK characters as available boundaries; preserve source text.
    tokens = _TEXT_UNITS.findall(seg.text)
    lines: list[str] = []
    current = ""
    for tok in tokens:
        candidate = (current + tok).lstrip()
        if current and len(candidate) > max_chars:
            lines.append(current.rstrip())
            current = tok.lstrip()
        else:
            current = candidate
    if current:
        lines.append(current)
    return _interpolated_parts(seg, lines)


def split_segments(segments: list[Segment], max_chars: int) -> list[Segment]:
    """标点粗切 → 有界完整句保留/极长与无句末长段切分 → 重新编号。

    max_chars is a source-character target here. Never merge original ASR
    segments, and keep split_by_max_chars's direct hard-limit behavior intact.
    """
    out: list[Segment] = []
    for seg in segments:
        if seg.words:
            # A server can omit timing for some recognized words. Rebuilding
            # the sentence from the remaining words would silently lose text.
            normalize = lambda text: re.sub(r"\s+", "", text).casefold()
            complete = normalize(seg.text) == normalize("".join(w.text for w in seg.words))
            ordered = all(
                seg.start <= w.start < w.end <= seg.end
                and (not position or w.start >= seg.words[position - 1].end)
                for position, w in enumerate(seg.words)
            )
            if not complete or not ordered:
                seg = seg.model_copy(deep=True)
                seg.words = []
                quality.flag(seg, "ASR_TIMING_ESTIMATED")
        for coarse in split_by_punctuation(seg):
            complete = _sentence_endings(coarse.text) == [len(coarse.text.rstrip())]
            preserve_sentence = (max_chars > 0 and complete
                                 and len(coarse.text) <= _COMPLETE_SENTENCE_TARGET_MULTIPLIER * max_chars)
            split = [coarse] if preserve_sentence else split_by_max_chars(coarse, max_chars)
            for child in split:
                child.source_window = seg.source_window.model_copy(deep=True) if seg.source_window else None
                child.asr_readings = [r for r in seg.asr_readings if re.search(
                    r"(?<!\w)" + re.escape(r.selected) + r"(?!\w)", child.text, re.I)]
                for code in seg.quality_flags:
                    if code != "ASR_CONTEXT_DISAGREEMENT" or child.asr_readings:
                        quality.flag(child, code)
            out.extend(split)
    for i, seg in enumerate(out, start=1):
        seg.id = i
    return out


def _cancel(ctx):
    if ctx.is_canceled():
        raise JobCanceledError()


def _source_alignment_enabled(ctx):
    return (getattr(ctx.options, "forced_alignment", None) == "source_and_dubbed"
            and getattr(ctx.options, "output", None) != "srt")


def _source_surface_words(text, words):
    """Restore literal punctuation only in working words, never raw objects."""
    normalize = lambda value: re.sub(r"\s+", "", value).casefold()
    if (normalize(text) == normalize("".join(word.text for word in words))
            and all(word.end > word.start for word in words)):
        return [word.model_copy(deep=True) for word in words]
    from yt2zh.word_timeline import word_text_ranges
    try:
        spans = word_text_ranges(text, words)
    except StageError as error:
        error.stage = "transcribe"
        raise
    result = []
    for index, span in enumerate(spans):
        first = 0 if not index else span["text_start"]
        last = spans[index + 1]["text_start"] if index + 1 < len(spans) else len(text)
        result.append(Word(start=span["start"], end=span["end"], text=text[first:last].strip()))
    if normalize(text) != normalize("".join(word.text for word in result)):
        raise StageError("ALIGNMENT_TEXT_RANGE_INVALID", "源词表无法无损对应原文，未发布估算字幕", "transcribe")
    return result


def _source_alignment_guard(ctx, source):
    """Freeze source, pure-ASR generation and received raw evidence, not derived reports."""
    stamp = pcm_stamp(source)
    source_sha = file_digest(source)
    generation = asr_cache_fingerprint(ctx.job_dir, ctx.options)
    binding = ctx.options.services.alignment_fingerprint()
    directory = _cache_directory(ctx)
    def raw_stamp(path):
        try:
            info = review._regular(path)
            if info.st_nlink != 1: raise ValueError()
        except (OSError, ValueError, review.ReviewError):
            raise StageError("ASR_CACHE_INVALID", "源对齐的原始转写证据缺失或含链接，未继续请求", "transcribe") from None
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    protected = {path.name: (raw_stamp(path), file_digest(path))
                 for path in directory.glob("*.json") if path.name != "timing-summary.json"}
    def check():
        _cancel(ctx)
        if (not _source_alignment_enabled(ctx) or pcm_stamp(source) != stamp
                or file_digest(source) != source_sha
                or asr_cache_fingerprint(ctx.job_dir, ctx.options) != generation
                or ctx.options.services.alignment_fingerprint() != binding):
            raise StageError("ALIGNMENT_CONFIGURATION_CHANGED", "源对齐期间音轨、原识别或对齐配置变化，未发布", "transcribe")
        for name, (saved, sha) in protected.items():
            path = review._safe_relative(ctx.job_dir, "03_asr_cache/" + name)
            if raw_stamp(path) != saved or file_digest(path) != sha:
                raise StageError("ASR_CACHE_INVALID", "源对齐期间原始转写证据变化，原文件保留，未继续请求", "transcribe")
    return check


def _source_align_segments(ctx, audio, pieces, window):
    """One complete accepted PCM input and all its text; no estimated cue cuts."""
    from yt2zh.forced_alignment import align_known_text_result
    from yt2zh.timing_evidence import normalized_text, word_timing_issue
    text = " ".join(piece.text.strip() for piece in pieces)
    if word_timing_issue(pieces, window.end - window.start) is None:
        observed = tuple(word for piece in pieces for word in piece.words)
        key, method = None, "service_words"
        language = ctx.options.services.roles["asr"].language
    else:
        configured = ctx.options.services.alignment.source_language or ctx.options.services.roles["asr"].language
        language = configured or getattr(ctx.backends.asr, "language", None)
        if not language:
            raise StageError("ALIGNMENT_INPUT_INVALID", "源音强制对齐需要明确原语言；请先配置转写语言，未猜测语种", "transcribe")
        result = align_known_text_result(ctx, audio, text, language, stage="transcribe")
        observed, key, method = result.words, result.key, "known_text_forced_alignment"
        ctx.emit({"type": "log", "level": "info", "stage": "transcribe", "message":
                  "源音已知文本词表缓存命中，未新增推理" if result.cache_hit else "完整源窗口已知文本对齐完成"})
    if not normalized_text(text):
        raise StageError("ALIGNMENT_INPUT_INVALID", "源对齐没有完整可发声原文，未造词", "transcribe")
    words = _source_surface_words(text, observed)
    flags = list(dict.fromkeys(code for piece in pieces for code in piece.quality_flags
                               if code != "ASR_TIMING_ESTIMATED"))
    grouped_tokens = result.grouped_tokens if method == "known_text_forced_alignment" else 0
    resolution = result.resolution if method == "known_text_forced_alignment" else None
    if resolution and resolution.get("mode") == "mixed_word_and_phrase": flags.append("ALIGNMENT_PHRASE_TIMING")
    elif grouped_tokens: flags.append("ALIGNMENT_GROUPED_TOKENS")
    if resolution and resolution.get("boundary_projections"): flags.append("ALIGNMENT_TIMESTAMP_PROJECTED")
    merged = Segment(id=pieces[0].id, start=words[0].start, end=words[-1].end,
                     text=text, words=words, quality_flags=flags)
    metadata = {"schema": 1, "method": method, "object_key": key, "language": language,
                "timing_resolution": resolution.get("mode") if resolution else "word_groups" if grouped_tokens else "words", "grouped_tokens": grouped_tokens,
                "text_sha256": review.digest(text),
                "start_frame": window.start_frame, "end_frame": window.end_frame,
                "sample_rate": window.sample_rate,
                "words": [{"text": word.text, "start": word.start + window.start,
                           "end": word.end + window.start} for word in observed]}
    if method == "known_text_forced_alignment" and result.normalization_policy is not None:
        metadata["alignment_text_normalization"] = {"policy": result.normalization_policy,
            "text_sha256": result.alignment_text_sha256, "source_text_sha256": review.digest(text)}
    if resolution is not None: metadata["resolution_evidence"] = resolution
    return [merged], metadata


def _source_align_entries(ctx, source, entries, *, guard=None):
    """Align accepted root/recovery windows, never proportional sentence ranges."""
    if not _source_alignment_enabled(ctx):
        return entries
    guard = guard or _source_alignment_guard(ctx, source)
    directory, result = _cache_directory(ctx), []
    for original in entries:
        guard()
        entry = dict(original)
        window, pieces = entry["window"], entry["pieces"]
        if not pieces:
            result.append(entry)
            continue
        descriptor, name = tempfile.mkstemp(prefix=".known-text-source-", suffix=".wav", dir=directory)
        os.close(descriptor); clip = Path(name); clip_stamp = None
        try:
            write_pcm_window(source, window, clip, ctx.is_canceled)
            clip_stamp = pcm_stamp(clip)
            guard()
            entry["pieces"], entry["known_text_alignment"] = _source_align_segments(ctx, clip, pieces, window)
            entry["asr_raw_segments"] = len(pieces)
            guard()
            result.append(entry)
        finally:
            if clip_stamp is not None and clip.exists() and not clip.is_symlink() and pcm_stamp(clip) == clip_stamp:
                clip.unlink()
    return result


def group_estimated_window_segments(segments: list[Segment], max_chars: int) -> list[Segment]:
    """Keep untimed short-window speech together, instead of inventing tiny cues.

    Character-derived punctuation boundaries are not observed pauses. Keeping
    adjacent text inside its real ASR input window avoids synthesizing fillers
    such as "So." as independent utterances. Real word times, input windows,
    gaps and the source-character target remain hard grouping boundaries.
    """
    result: list[Segment] = []
    for original in segments:
        segment = original.model_copy(deep=True)
        previous = result[-1] if result else None
        combined = (previous.text + " " + segment.text) if previous else segment.text
        if (previous is not None and max_chars > 0 and len(combined) <= max_chars
                and segment.source_window is not None
                and previous.source_window == segment.source_window
                and not previous.words and not segment.words
                and "ASR_TIMING_ESTIMATED" in previous.quality_flags
                and "ASR_TIMING_ESTIMATED" in segment.quality_flags
                and abs(previous.end - segment.start) <= 1e-6):
            previous.text, previous.end = combined, segment.end
            for reading in segment.asr_readings:
                if reading not in previous.asr_readings and len(previous.asr_readings) < 8:
                    previous.asr_readings.append(reading)
            for code in segment.quality_flags:
                quality.flag(previous, code)
        else:
            result.append(segment)
    for identifier, segment in enumerate(result, 1):
        segment.id = identifier
    return result


def _raw_valid(raw, duration):
    if not isinstance(raw, list) or len(raw) > 50000:
        raise StageError('ASR_FAILED', 'ASR句段结构无效', 'transcribe')
    result, previous = [], 0.0
    for segment in raw:
        if not isinstance(segment, Segment):
            raise StageError('ASR_FAILED', 'ASR句段结构无效', 'transcribe')
        if not segment.text.strip():
            continue
        if (not math.isfinite(segment.start) or not math.isfinite(segment.end)
                or not 0 <= segment.start < segment.end <= duration + 0.001
                or segment.start < previous):
            raise StageError('ASR_FAILED', 'ASR局部时间超出实际PCM窗口或顺序无效', 'transcribe')
        segment = segment.model_copy(deep=True)
        segment.end = min(segment.end, duration)
        result.append(segment); previous = segment.end
    return result


def _cache_directory(ctx):
    directory = ctx.job_dir / '03_asr_cache'
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise StageError('ASR_CACHE_INVALID', '转写缓存路径不安全，原文件保留', 'transcribe')
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory


def check_asr_text_sanity(raw: list[Segment], duration: float) -> None:
    """Reject unmistakable untimed short-window output explosions, not speech.

    This is a conservative response sanity guard, not VAD or semantic truth.
    Normal short repetitions are allowed. Complete ordered word evidence keeps
    the existing trusted-timing path; only <=12s hypotheses without that full
    evidence are screened. All raw segments are combined before any splitting.
    """
    if not raw or not 0 < duration <= MAX_SECONDS + 1e-6:
        return
    def trusted(segment):
        return (bool(segment.words) and _word_text_ranges(segment) is not None
                and all(segment.start <= word.start < word.end <= segment.end
                        and (not index or word.start >= segment.words[index-1].end)
                        for index, word in enumerate(segment.words)))
    if all(trusted(segment) for segment in raw):
        return
    text = " ".join(" ".join(segment.text.split()) for segment in raw).casefold()
    # One CJK character is a unit; other letters/digits form complete words.
    units = list(islice(re.finditer(rf"[{_CJK}]|[^\W_{_CJK}]+(?:['’][^\W_{_CJK}]+)*", text),
                        max(128, math.ceil(60 * duration)) + 1))
    if len(units) < 32:
        return
    tokens = [match.group() for match in units]
    reason = None
    # These limits are far beyond ordinary fast speech and technical sentences.
    # Tokenization itself is bounded, while the unmodified response is retained.
    if len(text) > max(2048, math.ceil(duration * 160)):
        reason = "short_window_character_explosion"
    elif len(tokens) >= 64 and len(tokens) / duration > 60:
        reason = "short_window_unit_rate_explosion"
    else:
        longest = 0
        for period in range(1, min(8, len(tokens)//2) + 1):
            run = period
            for index in range(period, len(tokens)):
                run = run + 1 if tokens[index] == tokens[index-period] else period
                longest = max(longest, run)
        # Brief lyrics/hesitations and repeated technical terms are not loops.
        if longest / len(tokens) >= .85 and (longest >= 128
                or len(set(tokens)) == 1 and len(tokens) >= 48
                or longest >= 32 and len(tokens) / duration > 12):
            reason = "short_window_contiguous_repetition"
    if reason:
        raise StageError('ASR_TIMING_EVIDENCE_INSUFFICIENT',
                         f'局部转写出现异常重复或输出量（{reason}）；原始响应已保留，未截断、视为无语音或自动重发',
                         'transcribe')


def _recognize(ctx, audio, cache, binding, operation, duration):
    """A received response commits atomically before another window is sent."""
    _cancel(ctx)
    if cache.exists() or cache.is_symlink():
        try:
            data = review.read_json(cache)
            payload = data['segments']
            if (data.get('schema') != 1 or not isinstance(data.get('binding'), dict)
                    or not isinstance(payload, list) or data.get('payload_sha256') != review.digest(payload)):
                raise ValueError('invalid cache digest')
            if data.get('binding') == binding:
                raw = _raw_valid([Segment.model_validate(item) for item in payload], duration)
                from yt2zh.timing_evidence import sanitize_partial_words
                working = sanitize_partial_words(raw, duration)
                check_asr_text_sanity(working, duration)
                return working, True
        except (review.ReviewError, ValueError, TypeError, KeyError):
            raise StageError('ASR_CACHE_INVALID', '已保存转写响应损坏，未自动重发请求', 'transcribe') from None
    from yt2zh.asr_local_recovery import assert_operation_sendable
    assert_operation_sendable(ctx, operation)
    with request_scope(ctx, operation, 'transcribe'):
        try:
            raw = ctx.backends.asr.transcribe(audio)
        except BaseException as error:
            # A complete native response that exhausted its explicit budget is
            # evidence, not an accepted transcript or a transport retry. Keep
            # the original payload separately; the durable received operation
            # continues to prevent ordinary resume from resending this input.
            response = getattr(error, "raw_response", None)
            if (getattr(error, "code", None) == "ASR_OUTPUT_INCOMPLETE"
                    and getattr(error, "response_received", False)
                    and isinstance(response, dict)
                    and getattr(getattr(ctx.backends.asr, "client", None), "provider", None) == "native_mlx_audio"):
                value = {"schema": 1, "binding": binding, "raw_response": response,
                         "raw_sha256": review.digest(response), "status": "received_incomplete_response"}
                retained = cache.parent / (cache.stem + ".incomplete-" + review.digest(value) + ".json")
                if retained.exists():
                    if review.read_json(retained) != value:
                        raise StageError("ASR_CACHE_INVALID", "不完整转写原响应缓存不匹配，未覆盖或重发", "transcribe")
                else:
                    review.atomic_json(retained, value)
            propagate_unknown(error, 'transcribe')
            raise
    raw = _raw_valid(raw, duration)
    payload = [segment.model_dump() for segment in raw]
    review.atomic_json(cache, {'schema': 1, 'binding': binding, 'segments': payload,
                               'payload_sha256': review.digest(payload)})
    _cancel(ctx)
    from yt2zh.timing_evidence import sanitize_partial_words
    working = sanitize_partial_words(raw, duration)
    check_asr_text_sanity(working, duration)
    return working, False


def _needs_windows(raw, max_chars, model):
    for segment in raw:
        if segment.end - segment.start <= MAX_SECONDS:
            continue
        parts = split_segments([segment.model_copy(deep=True)], max_chars)
        if (any('ASR_TIMING_ESTIMATED' in part.quality_flags for part in parts)
                or ('qwen3-asr' in str(model).casefold() and not segment.words)):
            return True
    return False


def _coverage_metadata(coarse, windows, rows):
    # This compares two recognition hypotheses, not known spoken ground truth.
    tokens = lambda text: re.findall(r'[a-z0-9]+|[\u3400-\u9fff]', text.casefold())
    before = tokens(' '.join(segment.text for segment in coarse))
    after = tokens(' '.join(segment.text for segment in windows))
    if len(before) > 30000 or len(after) > 30000:
        raise StageError('ASR_TIMING_EVIDENCE_INSUFFICIENT', '转写对照文本超过有界检查上限，未宣称内容完整', 'transcribe')
    matches = difflib.SequenceMatcher(None, before, after, autojunk=False)
    covered = sum(block.size for block in matches.get_matching_blocks())
    longest_missing = max((last - first for tag, first, last, _, _ in matches.get_opcodes()
                           if tag in ('delete', 'replace')), default=0)
    empty_spans, current = [], None
    for row in rows:
        if row['status'] == 'no_text':
            if current is None: current = [row['start'], row['end']]
            else: current[1] = row['end']
        elif current is not None:
            empty_spans.append(current); current = None
    if current is not None: empty_spans.append(current)
    recall = covered / len(before) if before else 1.0
    result = {'coarse_tokens': len(before), 'window_tokens': len(after), 'matched_coarse_tokens': covered,
              'coarse_token_coverage': recall, 'largest_unmatched_coarse_token_run': longest_missing,
              'no_text_spans': empty_spans,
              'limit': 'Two ASR hypotheses; energy is not speech classification, no word alignment or complete-content certification.'}
    if any(end - start >= 8 for start, end in empty_spans) and longest_missing >= 12 and recall < 0.9:
        result['status'] = 'insufficient_coarse_content_coverage_near_empty_windows'
    else:
        result['status'] = 'hypotheses_compared_not_semantic_certification'
    return result


def _assemble_windows(entries):
    raw, rows = [], []
    for index, entry in enumerate(entries, 1):
        window, pieces, hit = entry['window'], entry['pieces'], entry['cache_hit']
        row = {'index': index, 'start': window.start, 'end': window.end,
               'start_frame': window.start_frame, 'end_frame': window.end_frame,
               'cut': window.cut, 'rms': window.rms, 'peak': window.peak,
               'status': 'recognized' if pieces else 'no_text', 'cache_hit': hit,
               'raw_segments': entry.get('asr_raw_segments', len(pieces))}
        if entry.get('known_text_alignment') is not None:
            row['known_text_alignment'] = entry['known_text_alignment']
        if entry.get('recovery') is not None:
            row['local_recovery'] = entry['recovery']
        rows.append(row)
        for original in pieces:
            segment = original.model_copy(deep=True)
            segment.start += window.start; segment.end += window.start
            for word in segment.words:
                word.start += window.start; word.end += window.start
            segment.source_window = SourceWindow(index=index, start=window.start, end=window.end)
            if entry.get('recovery') is not None:
                quality.flag(segment, 'ASR_LOCAL_RECOVERED')
            if not segment.words:
                quality.flag(segment, 'ASR_TIMING_ESTIMATED')
            raw.append(segment)
    return raw, rows


def _recovered_entries(result, parent_index):
    return [{'window': leaf.window, 'pieces': leaf.segments, 'cache_hit': leaf.cache_hit,
             'recovery': {'schema': 1, 'root': result.provenance['token'],
                          'parent_window_index': parent_index, 'depth': leaf.depth,
                          'response_cache': leaf.cache_name}}
            for leaf in result.leaves]


def _window_diagnostic(plan, binding, rows, coverage, recoveries):
    diagnostic = {'schema': 1, 'policy': 'bounded_pcm_energy_windows_not_word_alignment',
                  'sample_rate': plan.sample_rate, 'total_frames': plan.total_frames,
                  'max_window_seconds': MAX_SECONDS, 'quiet_rms_threshold': plan.quiet_rms,
                  'windows': rows, 'coarse_comparison': coverage}
    if recoveries:
        diagnostic['local_recovery'] = {'schema': 1, 'max_depth': 2,
            'max_requests_per_parent': 6, 'max_requests_per_source': 24,
            'roots': recoveries,
            'meaning': 'Complete received abnormal parents retained; distinct smaller PCM inputs, not transport retries or speech classification.'}
    if 'source_audio_tail' in binding:
        diagnostic['source_audio_tail'] = binding['source_audio_tail']
        diagnostic['full_source_frames'] = binding['source_audio_tail']['full_frames']
        diagnostic['speech_frames'] = plan.total_frames
    return diagnostic


def _windowed(ctx, source, plan, coarse, directory, binding):
    from yt2zh.asr_local_recovery import recover_window, reason_from_error
    entries_by_parent, recoveries = {}, []
    for window in plan.windows:
        _cancel(ctx)
        if pcm_stamp(source) != plan.stamp:
            raise StageError('ASR_FAILED', '转写期间输入音轨发生变化，未继续提交局部音轨', 'transcribe')
        window_binding = {**binding, 'window_index': window.index,
                          'start_frame': window.start_frame, 'end_frame': window.end_frame}
        cache = directory / f'window_{window.index:04d}.json'
        clip = directory / f'window_{window.index:04d}.wav'
        operation = f'pcm_window:{window.index}:{window.start_frame}:{window.end_frame}'
        temporary = None
        clip_stamp = None
        try:
            if window.peak == 0:
                pieces, hit = [], False
                entries = [{'window': window, 'pieces': pieces, 'cache_hit': hit}]
            else:
                if clip.is_symlink() or (clip.exists() and (not clip.is_file() or clip.stat().st_nlink != 1)):
                    raise StageError('ASR_CACHE_INVALID', '转写临时音轨路径不安全', 'transcribe')
                descriptor, name = tempfile.mkstemp(prefix='.asr-window-', suffix='.wav', dir=directory)
                os.close(descriptor); temporary = Path(name)
                write_pcm_window(source, window, temporary, ctx.is_canceled)
                if pcm_stamp(source) != plan.stamp:
                    raise StageError('ASR_FAILED', '转写期间输入音轨发生变化，未提交局部音轨', 'transcribe')
                with temporary.open('rb') as stream: os.fsync(stream.fileno())
                temporary.replace(clip); temporary = None; clip_stamp = pcm_stamp(clip)
                try:
                    pieces, hit = _recognize(ctx, clip, cache, window_binding, operation, window.end-window.start)
                    entries = [{'window': window, 'pieces': pieces, 'cache_hit': hit}]
                except StageError as error:
                    reason = reason_from_error(error)
                    if reason is None:
                        raise
                    result = recover_window(ctx, source, plan, window, directory, binding,
                        window_binding, cache, operation, reason, _recognize)
                    recoveries.append(result.provenance)
                    entries = _recovered_entries(result, window.index)
            entries_by_parent[window.index] = entries
            ctx.emit({'type': 'progress', 'stage': 'transcribe', 'done': window.index,
                      'total': len(plan.windows), 'message': f'局部音轨 {window.index}/{len(plan.windows)}，' +
                      ('已识别' if any(entry['pieces'] for entry in entries) else '未识别到文字（已记录，不造句）')})
        finally:
            if temporary is not None: temporary.unlink(missing_ok=True)
            if clip_stamp is not None and clip.exists() and not clip.is_symlink() and pcm_stamp(clip) == clip_stamp:
                clip.unlink()
    entries = [entry for values in entries_by_parent.values() for entry in values]
    raw, rows = _assemble_windows(entries)
    coverage = _coverage_metadata(coarse, raw, rows)
    # Only actual two-hypothesis omissions near complete received empty windows
    # authorize sparse recovery. Character rate or quiet energy alone do not.
    if raw and coverage['status'].startswith('insufficient'):
        review.atomic_json(directory / 'timing-summary.json',
                          _window_diagnostic(plan, binding, rows, coverage, recoveries))
        evidence = {**coverage, 'coarse_cache_sha256': file_digest(directory / 'full.json')}
        for window in plan.windows:
            original_entries = entries_by_parent[window.index]
            if (window.peak == 0 or len(original_entries) != 1
                    or original_entries[0].get('recovery') is not None or original_entries[0]['pieces']):
                continue
            window_binding = {**binding, 'window_index': window.index,
                              'start_frame': window.start_frame, 'end_frame': window.end_frame}
            result = recover_window(ctx, source, plan, window, directory, binding, window_binding,
                directory / f'window_{window.index:04d}.json',
                f'pcm_window:{window.index}:{window.start_frame}:{window.end_frame}',
                'coarse_content_gap', _recognize, coarse_evidence=evidence)
            recoveries.append(result.provenance)
            entries_by_parent[window.index] = _recovered_entries(result, window.index)
        raw, rows = _assemble_windows([entry for values in entries_by_parent.values() for entry in values])
        coverage = _coverage_metadata(coarse, raw, rows)
        if coverage['coarse_token_coverage'] < .9 and coverage['largest_unmatched_coarse_token_run'] >= 12:
            coverage['status'] = 'insufficient_coarse_content_coverage_after_local_recovery'
    diagnostic = _window_diagnostic(plan, binding, rows, coverage, recoveries)
    if raw and not coverage['status'].startswith('insufficient'):
        from yt2zh.asr_consensus import recheck
        entries = [entry for values in entries_by_parent.values() for entry in values]
        checks = recheck(ctx, source, plan, directory, binding, coarse, entries, _recognize)
        if checks:
            raw, rows = _assemble_windows(entries)
            diagnostic['context_audio_comparisons'] = checks
    review.atomic_json(directory / 'timing-summary.json', diagnostic)
    if not raw:
        raise StageError('ASR_FAILED', '所有局部音轨均未识别到文字，未生成伪字幕', 'transcribe')
    if coverage['status'].startswith('insufficient'):
        raise StageError('ASR_TIMING_EVIDENCE_INSUFFICIENT', '连续无文字窗口与全文粗转写存在明显缺口，已保留对照；未宣称内容完整', 'transcribe')
    if _source_alignment_enabled(ctx):
        guard = _source_alignment_guard(ctx, source)
        entries = [entry for values in entries_by_parent.values() for entry in values]
        raw, rows = _assemble_windows(_source_align_entries(ctx, source, entries, guard=guard))
        diagnostic['windows'] = rows
        guard()
        review.atomic_json(directory / 'timing-summary.json', diagnostic)
        diagnostic['_source_alignment_guard'] = guard
    return raw, diagnostic


def run(ctx) -> StageResult:
    if getattr(ctx.options, "subtitle_input_path", None) is not None:
        from yt2zh.subtitle_import import import_transcript
        return import_transcript(ctx)
    vocals = ctx.job_dir / "02_vocals.wav"
    source = vocals if vocals.exists() else ctx.job_dir / "01_source.wav"
    if not source.exists():
        raise StageError("ASR_FAILED", "缺少输入音轨（01_source.wav）", "transcribe")
    if ctx.options.source_audio_head is not None:
        from yt2zh.source_audio_head import validate_source_audio_head
        validate_source_audio_head(ctx.job_dir, ctx.options, ctx.is_canceled)

    from yt2zh.transcription_recovery import validate_recovery
    recovered = validate_recovery(ctx.job_dir, ctx.options)
    if recovered is not None:
        return _run_recovered_prefix(ctx, source, *recovered)

    from yt2zh.source_audio_tail import temporary_speech_source
    with temporary_speech_source(ctx.job_dir, ctx.options, source,
                                 is_canceled=ctx.is_canceled) as (speech_source, tail):
        return _run_speech_source(ctx, speech_source, tail)


def _run_recovered_prefix(ctx, source, receipt, pieces):
    """Use the exact already-recognized intervals; no new ASR or window plan."""
    from yt2zh.source_audio_tail import validate_source_audio_tail
    source_stamp = pcm_stamp(source)
    tail = validate_source_audio_tail(ctx.job_dir, ctx.options, source, is_canceled=ctx.is_canceled)
    evidence = receipt['evidence']
    raw, rows = [], []
    source_guard = _source_alignment_guard(ctx, source) if _source_alignment_enabled(ctx) else None
    for binding, segments in pieces:
        _cancel(ctx)
        index = binding['window_index']
        start = binding['start_frame']/evidence['sample_rate']
        end = binding['end_frame']/evidence['sample_rate']
        row = {'index': index, 'start': start, 'end': end,
                     'start_frame': binding['start_frame'], 'end_frame': binding['end_frame'],
                     'status': 'recognized' if segments else 'no_text',
                     'cache_hit': True, 'raw_segments': len(segments)}
        if source_guard is not None and segments:
            window = PCMWindow(index, binding['start_frame'], binding['end_frame'],
                               evidence['sample_rate'], 0.0, 1, 'verified_received_prefix_window')
            entry = _source_align_entries(ctx, source, [{'window': window, 'pieces': segments,
                                                        'cache_hit': True}], guard=source_guard)[0]
            segments = entry['pieces']
            row['known_text_alignment'] = entry['known_text_alignment']
        rows.append(row)
        for original in segments:
            segment = original.model_copy(deep=True)
            segment.start += start; segment.end += start
            for word in segment.words:
                word.start += start; word.end += start
            segment.source_window = SourceWindow(index=index, start=start, end=end)
            if not segment.words:
                quality.flag(segment, 'ASR_TIMING_ESTIMATED')
            raw.append(segment)
    timing = {'schema': 1, 'policy': 'bounded_pcm_energy_windows_not_word_alignment',
              'sample_rate': evidence['sample_rate'], 'total_frames': evidence['speech_frames'],
              'full_source_frames': evidence['total_frames'], 'speech_frames': evidence['speech_frames'],
              'max_window_seconds': MAX_SECONDS, 'windows': rows, 'source_audio_tail': tail,
              'recovery': {'prefix_cache_token': ctx.options.source_audio_tail.prefix_cache_token,
                           'policy': 'explicit_non_speech_tail_verified_prefix_cache',
                           'original_generation': evidence['generation'],
                           'prefix_window_count': len(rows), 'new_asr_requests': 0,
                           'full_response_reused': False,
                           'excluded_window_index': evidence['failure']['window_index']}}
    _cancel(ctx)
    ctx.emit({'type': 'log', 'level': 'info', 'message':
              f"已按确认保留尾段原声；复用 {len(rows)} 个完整局部转写响应，未重新提交ASR请求"})
    def before_commit():
        from yt2zh.transcription_recovery import validate_recovery
        _cancel(ctx)
        try:
            if pcm_stamp(source) != source_stamp:
                raise StageError('ASR_RECOVERY_INVALID', '聚合期间输入音轨发生变化，未发布恢复字幕', 'transcribe')
            # Recheck receipt, source paths/hashes, old response bytes and ledger
            # after segmentation, immediately before publishing the transcript.
            validate_recovery(ctx.job_dir, ctx.options)
            if source_guard is not None: source_guard()
            if pcm_stamp(source) != source_stamp:
                raise StageError('ASR_RECOVERY_INVALID', '发布前输入音轨发生变化，未发布恢复字幕', 'transcribe')
        except (OSError, ValueError) as error:
            raise StageError('ASR_RECOVERY_INVALID', '恢复期间输入路径发生变化，未发布恢复字幕', 'transcribe') from error
        review.atomic_json(_cache_directory(ctx)/'timing-summary.json', timing)
    return _publish_transcript(ctx, raw, timing, before_commit=before_commit)


def _run_speech_source(ctx, source, tail=None) -> StageResult:

    ctx.emit({"type": "log", "level": "info", "message": f"ASR 转写：{source.name}"})
    _cancel(ctx)
    try:
        plan = plan_pcm_windows(source, ctx.is_canceled)
    except JobCanceledError:
        raise
    except (OSError, ValueError, EOFError, wave.Error) as error:
        raise StageError('ASR_FAILED', '转写输入不是完整可读取的单声道PCM16', 'transcribe') from error
    directory = _cache_directory(ctx)
    binding = {'generation': asr_cache_fingerprint(ctx.job_dir, ctx.options),
               'source_sha256': file_digest(source), 'sample_rate': plan.sample_rate,
               'total_frames': plan.total_frames}
    if tail is not None:
        tail = {**tail, 'confirmation': 'explicit_user',
                'speech_source_sha256': binding['source_sha256']}
        binding['source_audio_tail'] = tail
        ctx.emit({'type': 'log', 'level': 'info', 'message':
                  f"按用户明确确认：仅转写前 {tail['start']:.3f}s，尾段保留原声，不生成译文或字幕"})
    if pcm_stamp(source) != plan.stamp:
        raise StageError('ASR_FAILED', '转写期间输入音轨发生变化，未提交识别', 'transcribe')
    recovered_short = None
    try:
        raw, cache_hit = _recognize(ctx, source, directory / 'full.json', binding, 'default', plan.total_frames / plan.sample_rate)
    except StageError as error:
        from yt2zh.asr_local_recovery import recover_window, reason_from_error
        reason = reason_from_error(error)
        if reason is None or len(plan.windows) != 1:
            raise
        recovered_short = recover_window(ctx, source, plan, plan.windows[0], directory, binding,
            binding, directory / 'full.json', 'default', reason, _recognize)
        entries = _recovered_entries(recovered_short, 1)
        source_guard = _source_alignment_guard(ctx, source) if _source_alignment_enabled(ctx) else None
        raw, rows = _assemble_windows(_source_align_entries(ctx, source, entries, guard=source_guard))
        timing = _window_diagnostic(plan, binding, rows,
            {'status': 'received_abnormal_full_response_recovered_by_smaller_pcm_inputs'},
            [recovered_short.provenance])
        review.atomic_json(directory / 'timing-summary.json', timing)
        if source_guard is not None: timing['_source_alignment_guard'] = source_guard
        cache_hit = False
    if cache_hit:
        ctx.emit({'type': 'log', 'level': 'info', 'message': '复用已保存的全文转写响应，未重复提交请求'})
    if not raw:
        raise StageError("ASR_FAILED", "ASR 未识别出任何片段", "transcribe")
    if pcm_stamp(source) != plan.stamp:
        raise StageError('ASR_FAILED', '转写期间输入音轨发生变化，未继续提交局部音轨', 'transcribe')
    if recovered_short is None:
        timing = {'schema': 1, 'policy': 'original_service_timing', 'full_response_cache_hit': cache_hit}
    if recovered_short is None and _needs_windows(raw, ctx.options.asr_max_chars, getattr(ctx.backends.asr, 'model', '')):
        ctx.emit({'type': 'log', 'level': 'info', 'message': '全文没有可信局部定位，按实际PCM低能量谷分窗识别；这不是逐词强制对齐'})
        raw, timing = _windowed(ctx, source, plan, raw, directory, binding)
        timing['full_response_cache_hit'] = cache_hit
    elif recovered_short is None and _source_alignment_enabled(ctx):
        guard = _source_alignment_guard(ctx, source)
        window = PCMWindow(1, 0, plan.total_frames, plan.sample_rate, 0.0, 1, 'complete_received_asr_input')
        # Full input is genuine PCM, not a cut from proportional segment times.
        raw, metadata = _source_align_segments(ctx, source, raw, window)
        guard()
        timing['source_alignment_window'] = metadata
        timing['_source_alignment_guard'] = guard
    if tail is not None:
        timing['source_audio_tail'] = tail
        timing['full_source_frames'] = tail['full_frames']
        timing['speech_frames'] = plan.total_frames
    if pcm_stamp(source) != plan.stamp:
        raise StageError('ASR_FAILED', '转写期间输入音轨发生变化，未发布新字幕', 'transcribe')
    return _publish_transcript(ctx, raw, timing)


def _publish_transcript(ctx, raw, timing, *, before_commit=None):
    segments = group_estimated_window_segments(
        split_segments(raw, ctx.options.asr_max_chars), ctx.options.asr_max_chars)
    if ctx.options.source_audio_head is not None:
        from yt2zh.source_audio_head import filter_confirmed_head
        segments, head = filter_confirmed_head(ctx, segments)
        timing = {**timing, 'source_audio_head': head}
    if any("ASR_TIMING_ESTIMATED" in seg.quality_flags for seg in segments):
        ctx.emit({"type": "log", "level": "warn", "message":
                  "ASR 未提供完整词级定位，部分字幕时间按音轨/段长估算，需要校对；这不是强制对齐结果"})
    artifact = TranscriptArtifact(segments=segments)
    out_path = ctx.job_dir / "03_transcript.json"
    # Cache hits describe this execution, not the ASR result. Keep them in the
    # diagnostic/event stream so replaying identical responses cannot change
    # the transcript bytes and invalidate downstream generation identities.
    stable_timing = {key: value for key, value in timing.items()
                     if key not in {'full_response_cache_hit', '_source_alignment_guard'}}
    if 'windows' in stable_timing:
        stable_timing['estimated_cue_grouping'] = 'contiguous_within_source_character_target_v1'
        stable_timing['windows'] = [
            {key: value for key, value in row.items() if key != 'cache_hit'}
            for row in stable_timing['windows']
        ]
    document = artifact.model_dump(); document['_asr_timing'] = stable_timing
    if before_commit is not None:
        before_commit()
    if timing.get('_source_alignment_guard') is not None:
        timing['_source_alignment_guard']()
    artifacts = ["03_transcript.json"]
    if _source_alignment_enabled(ctx):
        from yt2zh.forced_alignment import SOURCE_REPORT
        windows = [row['known_text_alignment'] for row in timing.get('windows', [])
                   if row.get('known_text_alignment') is not None]
        if timing.get('source_alignment_window') is not None:
            windows.append(timing['source_alignment_window'])
        methods = sorted({row['method'] for row in windows})
        audio = ctx.job_dir / '02_vocals.wav'
        if not audio.exists(): audio = ctx.job_dir / '01_source.wav'
        audio_stamp = pcm_stamp(audio)
        with wave.open(str(audio), 'rb') as source:
            rate, frames = source.getframerate(), source.getnframes()
        report = {'schema_version': 1, 'policy_version': 1,
                  'alignment_fingerprint': ctx.options.services.alignment_fingerprint(),
                  'method': methods[0] if len(methods) == 1 else 'mixed_word_evidence',
                  'source_audio': audio.name, 'source_audio_sha256': file_digest(audio),
                  'sample_rate': rate, 'full_source_frames': frames,
                  'recognized_frames': timing.get('speech_frames', timing.get('total_frames', frames)),
                  'windows': windows, 'scope': 'source_word_evidence_not_semantic_or_phonetic_certification',
                  'segments': [{'segment_id': segment.id, 'start': segment.start, 'end': segment.end,
                                'text_sha256': review.digest(segment.text),
                                'words': [word.model_dump() for word in segment.words]} for segment in segments]}
        _cancel(ctx)
        if pcm_stamp(audio) != audio_stamp:
            raise StageError('ALIGNMENT_CONFIGURATION_CHANGED', '源词表发布前音轨发生变化，未发布', 'transcribe')
        review.atomic_json(ctx.job_dir / SOURCE_REPORT, report)
        document['_asr_timing']['source_word_evidence'] = {'schema': 1, 'method': report['method'],
                                                         'report': SOURCE_REPORT}
        artifacts.append(SOURCE_REPORT)
    review.atomic_json(out_path, document)
    ctx.emit(
        {
            "type": "log",
            "level": "info",
            "message": f"转写完成：{len(raw)} 段 → 断句后 {len(segments)} 段",
        }
    )
    return StageResult(
        artifacts=artifacts, summary=f"{len(segments)} 个字幕段"
    )
