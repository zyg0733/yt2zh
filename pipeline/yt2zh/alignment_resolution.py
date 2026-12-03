"""Coarsen unresolved zero-duration native tokens to observed word groups.

No timestamp is created or expanded. Raw service objects are never modified.
A strict group has exactly one positive native anchor and inherits its
endpoints. Explicit phrase policy may use a small continuous group's original
first/last raw endpoints. Neither establishes an independent zero-token time.
"""
from __future__ import annotations

import math

from yt2zh.errors import StageError
from yt2zh.schemas import Word
from yt2zh.timing_evidence import normalized_text
from yt2zh.word_timeline import _scalar_map, word_text_ranges


class AlignmentResolutionError(ValueError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def _invalid(reason):
    raise AlignmentResolutionError(reason)


def resolve_native_words(items, text: str, duration: float, *, allow_phrase_groups: bool = False,
                         strict_words: bool = False) -> tuple[tuple[Word, ...], int]:
    """Return observed positive units and count of grouped lexical zero tokens.

    A consecutive zero run must share one exact timestamp. Prefer an immediately
    following positive lexical anchor starting at that point; otherwise use the
    immediately preceding positive lexical anchor ending there. Zero-only,
    isolated, differently timed, out-of-order and out-of-bounds inputs fail in
    the default policy. Explicit phrase fallback is bounded to one sentence,
    at most three zero lexical tokens per positive anchor, and at most 25%
    zero lexical tokens in the entire window. Punctuation-only zero items need
    no duration and are retained. Strict words never permits lexical zeros.
    """
    if type(allow_phrase_groups) is not bool or type(strict_words) is not bool:
        _invalid("invalid_resolution_policy")
    if (not isinstance(text, str) or not 0 < len(text) <= 100_000
            or "\0" in text or not normalized_text(text)):
        _invalid("invalid_known_text")
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0:
        _invalid("invalid_audio_duration")
    if not isinstance(items, (list, tuple)) or not 0 < len(items) <= 100_000:
        _invalid("words_unavailable")
    words, previous = [], 0.0
    for item in items:
        if isinstance(item, Word):
            start, end, token = item.start, item.end, item.text
        elif isinstance(item, dict):
            start = item.get("start", item.get("start_time"))
            end = item.get("end", item.get("end_time"))
            token = item.get("text", item.get("word"))
            if ("text" in item and "word" in item and item["text"] != item["word"]
                    or "start" in item and "start_time" in item and item["start"] != item["start_time"]
                    or "end" in item and "end_time" in item and item["end"] != item["end_time"]):
                _invalid("ambiguous_word_fields")
        else:
            _invalid("invalid_word_shape")
        if (type(start) not in (int, float) or type(end) not in (int, float)
                or not math.isfinite(start) or not math.isfinite(end)
                or start < 0 or start < previous or end < start or end > duration + 1e-6):
            _invalid("word_bounds_or_order")
        if not isinstance(token, str) or not token or len(token) > 100_000 or "\0" in token:
            _invalid("invalid_word_text_or_duration")
        words.append(Word(start=start, end=end, text=token))
        previous = end
    if normalized_text("".join(word.text for word in words)) != normalized_text(text):
        _invalid("partial_or_different_text")

    lexical_zeros = sum(bool(normalized_text(word.text)) and word.end == word.start for word in words)
    if strict_words and lexical_zeros:
        _invalid("zero_duration_token")
    lexical_total = sum(bool(normalized_text(word.text)) for word in words)
    ranges = None

    def same_sentence(first, last):
        nonlocal ranges
        if ranges is None:
            try:
                normalized, positions = _scalar_map(text)
            except StageError:
                _invalid("group_text_range_unavailable")
            ranges, cursor = [], 0
            for word in words:
                token = normalized_text(word.text)
                if not token:
                    ranges.append(None)
                    continue
                if normalized[cursor:cursor + len(token)] != token:
                    _invalid("group_text_range_unavailable")
                ranges.append((positions[cursor][0], positions[cursor + len(token) - 1][1]))
                cursor += len(token)
            if cursor != len(normalized):
                _invalid("group_text_range_unavailable")
        previous_range = None
        for source_range in ranges[first:last + 1]:
            if source_range is not None:
                if (previous_range is not None and any(character in ".?!。！？"
                        for character in text[previous_range[1]:source_range[0]])):
                    return False
                previous_range = source_range
        return True

    owner = list(range(len(words)))
    phrase_anchors = set()
    grouped = 0
    index = 0
    while index < len(words):
        if words[index].end != words[index].start:
            index += 1
            continue
        last = index + 1
        while last < len(words) and words[last].end == words[last].start:
            last += 1
        lexical = sum(bool(normalized_text(word.text)) for word in words[index:last])
        if lexical:
            point = words[index].start
            same_point = all(word.start == point for word in words[index:last])
            following = words[last] if last < len(words) else None
            preceding = words[index - 1] if index else None
            if (same_point and following is not None and following.end > following.start
                    and normalized_text(following.text) and following.start == point):
                anchor = last
            elif (same_point and preceding is not None and preceding.end > preceding.start
                    and normalized_text(preceding.text) and preceding.end == point):
                anchor = index - 1
            elif allow_phrase_groups:
                if lexical_zeros * 4 > lexical_total:
                    _invalid("phrase_zero_ratio_exceeded")
                candidates = []
                if (following is not None and following.end > following.start
                        and normalized_text(following.text) and same_sentence(index, last)):
                    candidates.append((following.start - words[last - 1].end, 0, last))
                if (preceding is not None and preceding.end > preceding.start
                        and normalized_text(preceding.text) and same_sentence(index - 1, last - 1)):
                    candidates.append((words[index].start - preceding.end, 1, index - 1))
                if not candidates:
                    _invalid("isolated_zero_duration_token")
                anchor = min(candidates)[2]
                phrase_anchors.add(anchor)
            else:
                _invalid("different_zero_timestamps" if not same_point else "isolated_zero_duration_token")
            for position in range(index, last):
                owner[position] = anchor
            grouped += lexical
        index = last
    if not grouped:
        return tuple(words), 0

    members = {}
    for index, anchor in enumerate(owner):
        members.setdefault(anchor, []).append(index)
    resolved, grouped_indexes = [], set()
    for anchor, indexes in sorted(members.items(), key=lambda pair: pair[1][0]):
        observed = words[anchor]
        if anchor in phrase_anchors:
            if (sum(bool(normalized_text(words[i].text)) and words[i].start == words[i].end
                    for i in indexes) > 3 or not same_sentence(indexes[0], indexes[-1])):
                _invalid("phrase_group_limit_exceeded")
            start, end = words[indexes[0]].start, words[indexes[-1]].end
        else:
            start, end = observed.start, observed.end
        token = "".join(words[index].text for index in indexes)
        if len(indexes) > 1:
            grouped_indexes.add(len(resolved))
        resolved.append(Word(start=start, end=end, text=token))

    # Reuse the existing Unicode/literal mapping. It uses only the actual group
    # intervals above, not dummy word times. This restores "the ChatGPT" while
    # preserving adjacent Chinese characters without inserting artificial spaces.
    try:
        spans = word_text_ranges(text, resolved)
    except StageError:
        _invalid("group_text_range_unavailable")
    lexical_indexes = [i for i, word in enumerate(resolved) if normalized_text(word.text)]
    if len(spans) == len(lexical_indexes):
        for position, span in zip(lexical_indexes, spans):
            if position in grouped_indexes:
                surface = text[span["text_start"]:span["text_end"]]
                if normalized_text(surface) != normalized_text(resolved[position].text):
                    _invalid("group_text_range_unavailable")
                resolved[position] = resolved[position].model_copy(update={"text": surface})
    # Compatibility expansion may map multiple native units onto one scalar.
    # Preserve those native text units here; the existing display mapper keeps
    # the scalar whole without assigning artificial times to its components.
    if normalized_text("".join(word.text for word in resolved)) != normalized_text(text):
        _invalid("partial_or_different_text")
    return tuple(resolved), grouped


def describe_resolution(raw_items, words) -> dict:
    """Audit each coarse unit against all original tokens and raw endpoints."""
    def record(item):
        if isinstance(item, Word):
            result = {"text": item.text, "start": item.start, "end": item.end}
        elif isinstance(item, dict):
            result = {"text": item.get("text", item.get("word")),
                      "start": item.get("start", item.get("start_time")),
                      "end": item.get("end", item.get("end_time"))}
        else:
            _invalid("invalid_word_shape")
        if (not isinstance(result["text"], str) or not result["text"]
                or type(result["start"]) not in (int, float) or type(result["end"]) not in (int, float)
                or not math.isfinite(result["start"]) or not math.isfinite(result["end"])
                or result["start"] < 0 or result["end"] < result["start"]):
            _invalid("invalid_resolution_description")
        return result
    if (not isinstance(raw_items, (list, tuple)) or not isinstance(words, (list, tuple))
            or not 0 < len(raw_items) <= 100_000 or not 0 < len(words) <= 100_000):
        _invalid("words_unavailable")
    raw, normalized = [record(item) for item in raw_items], [record(word) for word in words]
    cursor, groups, phrase = 0, [], False
    for position, word in enumerate(normalized):
        first, target, combined = cursor, normalized_text(word["text"]), ""
        if not target:
            if cursor >= len(raw) or normalized_text(raw[cursor]["text"]):
                _invalid("invalid_resolution_description")
            cursor += 1
        else:
            while cursor < len(raw):
                combined += raw[cursor]["text"]
                cursor += 1
                observed = normalized_text(combined)
                if observed == target:
                    break
                if not target.startswith(observed):
                    _invalid("invalid_resolution_description")
            if normalized_text(combined) != target:
                _invalid("invalid_resolution_description")
            # A retained punctuation-only unit has its own corresponding
            # output; otherwise retain trailing punctuation in this group's
            # provenance too, without inventing another display interval.
            following_is_punctuation = (position + 1 < len(normalized)
                and not normalized_text(normalized[position + 1]["text"]))
            if not following_is_punctuation:
                while cursor < len(raw) and not normalized_text(raw[cursor]["text"]):
                    cursor += 1
        members = raw[first:cursor]
        if len(members) == 1:
            if (word["start"], word["end"]) != (members[0]["start"], members[0]["end"]):
                _invalid("invalid_resolution_description")
            continue
        anchors = [item for item in members if item["end"] > item["start"] and normalized_text(item["text"])]
        if len(anchors) != 1:
            _invalid("invalid_resolution_description")
        positive = anchors[0]
        exact = (word["start"], word["end"]) == (positive["start"], positive["end"])
        if not exact and (word["start"], word["end"]) != (members[0]["start"], members[-1]["end"]):
            _invalid("invalid_resolution_description")
        phrase = phrase or not exact
        groups.append({"text": word["text"], "start": word["start"], "end": word["end"],
                       "kind": "word_group" if exact else "phrase",
                       "raw_tokens": [{"index": first + index, **item} for index, item in enumerate(members)]})
    if cursor != len(raw):
        _invalid("invalid_resolution_description")
    return {"mode": "mixed_word_and_phrase" if phrase else "word_groups" if groups else "words", "groups": groups}


resolve_alignment_words = resolve_native_words


# Only these two spellings currently have a real, same-PCM recovery example.
# Do not expand generic uppercase words or guess how another acronym is spoken.
_SPELLED_ACRONYMS = {"RLHF": "R L H F", "GPT": "G P T"}


def spelled_acronym_text(text: str, language: str) -> str:
    """Return one idempotent, lexically identical English alignment derivation.

    The caller must retain the original text/response and use a distinct object
    and request identity. This function alone never authorizes a retry. Mixed
    identifiers (ChatGPT, GPT-4, foo/GPT, GPT.json, GPT_4) are left untouched.
    Over-budget expansion returns the complete original; it never truncates.
    """
    import re
    if not isinstance(text, str) or not 0 < len(text) <= 100_000 or "\0" in text:
        _invalid("invalid_known_text")
    if not isinstance(language, str) or language.strip().casefold() not in {"en", "english"}:
        return text
    pattern = r"(?<![\w:/@+\\.\-#$])(?:RLHF|GPT)(?![\w:/@+\\\-#$]|\.\w|['’]\w)"
    result = re.sub(pattern, lambda match: _SPELLED_ACRONYMS[match.group(0)], text)
    if len(result) > 100_000:
        return text
    if normalized_text(result) != normalized_text(text):
        _invalid("spelled_text_changed_lexical_content")
    return result


def project_native_bounds(items, duration: float, quantum_ms: int = 80) -> tuple[list[dict], list[dict]]:
    """Project only an observed quantization ceiling onto the real PCM end.

    All original intervals are checked before changing any endpoint, so this
    cannot hide reversed/overlapping native evidence. No time is moved left of
    the true PCM end, and no audio is changed. Projection is not a word-boundary
    accuracy claim; the caller must still apply the requested resolution policy.
    ``field`` in the audit table is the logical ``start`` or ``end`` field.
    """
    if (type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0
            or type(quantum_ms) is not int or not 0 < quantum_ms <= 1000):
        _invalid("invalid_native_quantization")
    if not isinstance(items, (list, tuple)) or not 0 < len(items) <= 100_000:
        _invalid("words_unavailable")
    units = duration * 1000 / quantum_ms
    if not math.isfinite(units):
        _invalid("invalid_native_quantization")
    nearest = round(units)
    # Account only for floating-point representation at an exact grid boundary,
    # never for a material part of a PCM frame or one 80ms timestamp quantum.
    ceil_units = nearest if abs(units - nearest) <= 1e-9 else math.ceil(units)
    maximum = ceil_units * quantum_ms / 1000
    tolerance = quantum_ms / 1000 * 1e-9
    parsed, previous = [], 0.0
    for index, item in enumerate(items):
        if isinstance(item, Word):
            value = item.model_dump()
        elif isinstance(item, dict):
            value = dict(item)
        else:
            _invalid("invalid_word_shape")
        start = value.get("start", value.get("start_time"))
        end = value.get("end", value.get("end_time"))
        text = value.get("text", value.get("word"))
        if ("text" in value and "word" in value and value["text"] != value["word"]
                or "start" in value and "start_time" in value and value["start"] != value["start_time"]
                or "end" in value and "end_time" in value and value["end"] != value["end_time"]):
            _invalid("ambiguous_word_fields")
        if (not isinstance(text, str) or not text or len(text) > 100_000 or "\0" in text
                or type(start) not in (int, float) or type(end) not in (int, float)
                or not math.isfinite(start) or not math.isfinite(end)
                or start < 0 or start < previous or end < start):
            _invalid("word_bounds_or_order")
        # Validate the original complete sequence before clamping anything.
        parsed.append((value, start, end))
        previous = end
    result, projections = [], []
    for index, (value, start, end) in enumerate(parsed):
        for logical, observed in (("start", start), ("end", end)):
            if observed <= duration:
                continue
            grid_units = observed * 1000 / quantum_ms
            if (not math.isfinite(grid_units) or observed > maximum + tolerance
                    or abs(grid_units - round(grid_units)) > 1e-9):
                _invalid("native_endpoint_outside_quantization_ceiling")
            projections.append({"index": index, "field": logical, "raw": observed,
                                "projected": duration, "reason": "quantized_endpoint_at_pcm_end"})
            for alias in (logical, logical + "_time"):
                if alias in value:
                    value[alias] = duration
        result.append(value)
    return result, projections
