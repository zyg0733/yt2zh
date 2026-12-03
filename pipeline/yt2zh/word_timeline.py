"""Project observed word times onto literal captions using Unicode scalars.

No character is assigned an invented time. Compatibility expansions that span
multiple service tokens share one display scalar and are merged for display;
the immutable alignment object retains each original service token.
"""
from __future__ import annotations

import math
import unicodedata

from yt2zh.errors import StageError
from yt2zh.timing_evidence import normalized_text


def _invalid():
    raise StageError("ALIGNMENT_TEXT_RANGE_INVALID",
                     "逐词定位无法完整对应当前显示正文；原始响应保留，请校对该句", "mux")


def _scalar_map(text: str):
    if not isinstance(text, str) or not 0 < len(text) <= 16384:
        _invalid()
    previous, positions = "", []
    # Prefix normalization also handles composition across scalar boundaries,
    # e.g. decomposed accents and Hangul Jamo. Per-character normalization does
    # not produce the same text as whole-string NFKC in those cases.
    for end in range(1, len(text) + 1):
        current = normalized_text(text[:end])
        same = 0
        while same < min(len(previous), len(current)) and previous[same] == current[same]:
            same += 1
        first = min(end - 1, positions[same][0]) if same < len(positions) else end - 1
        positions = positions[:same] + [(first, end)] * (len(current) - same)
        if (current == previous and positions and positions[-1][1] == end - 1
                and unicodedata.category(text[end - 1]).startswith("M")):
            # Keep marks/variation selectors attached to their preceding
            # spoken scalar, without absorbing marks on intervening emoji.
            last_start, _ = positions[-1]
            positions[-1] = last_start, end
        previous = current
    if not previous or len(positions) != len(previous):
        _invalid()
    return previous, positions


def word_text_ranges(text, words):
    """Return scalar ranges and original local seconds, merging display scalars."""
    normalized, positions = _scalar_map(text)
    previous_time, cursor, groups = 0.0, 0, []
    for word in words:
        if (not isinstance(word.text, str) or type(word.start) not in (int, float)
                or type(word.end) not in (int, float) or not math.isfinite(word.start)
                or not math.isfinite(word.end) or word.start < previous_time or word.end < word.start):
            _invalid()
        previous_time = word.end
        token = normalized_text(word.text)
        if not token:
            continue
        if word.end <= word.start or normalized[cursor:cursor + len(token)] != token:
            _invalid()
        first, last = positions[cursor][0], positions[cursor + len(token) - 1][1]
        if groups and first < groups[-1]["text_end"]:
            groups[-1].update(text_end=last, end=word.end)
        else:
            groups.append({"text_start": first, "text_end": last,
                           "start": word.start, "end": word.end})
        cursor += len(token)
    if cursor != len(normalized) or not groups:
        _invalid()
    return groups


def words_to_cues(text, words, segment_id, *, offset_seconds=0.0):
    """Return half-open ms intervals and scalar ranges in exactly ``text``."""
    if (type(segment_id) is not int or segment_id < 1
            or type(offset_seconds) not in (int, float)
            or not math.isfinite(offset_seconds) or offset_seconds < 0):
        _invalid()
    groups = word_text_ranges(text, words)
    result, previous_end = [], 0
    for group in groups:
        start = round((offset_seconds + group["start"]) * 1000)
        end = round((offset_seconds + group["end"]) * 1000)
        if start < previous_end or end <= start:
            _invalid()
        result.append({"segment_id": segment_id,
                       "text": text[group["text_start"]:group["text_end"]],
                       "start_ms": start, "end_ms": end,
                       "text_start": group["text_start"], "text_end": group["text_end"]})
        previous_end = end
    return result


def valid_cues(rows, captions, *, translated=False):
    """Validate untrusted persisted/display data; never infer absent words."""
    if not isinstance(rows, list) or len(rows) > 100000:
        return False
    by_id = {cue["segment_id"]: cue for cue in captions}
    previous_end, previous_id, text_end, covered = 0, None, 0, {}
    for row in rows:
        if (not isinstance(row, dict)
                or set(row) != {"segment_id", "text", "start_ms", "end_ms", "text_start", "text_end"}
                or any(type(row.get(k)) is not int for k in
                       ("segment_id", "start_ms", "end_ms", "text_start", "text_end"))
                or not isinstance(row.get("text"), str) or not row["text"]
                or row["segment_id"] not in by_id):
            return False
        cue = by_id[row["segment_id"]]
        text = cue["translated" if translated else "original"]
        if row["segment_id"] != previous_id:
            text_end = 0
        if (not cue["start_ms"] <= row["start_ms"] < row["end_ms"] <= cue["end_ms"]
                or row["start_ms"] < previous_end
                or not text_end <= row["text_start"] < row["text_end"] <= len(text)
                or row["text"] != text[row["text_start"]:row["text_end"]]):
            return False
        previous_end, previous_id, text_end = row["end_ms"], row["segment_id"], row["text_end"]
        covered.setdefault(row["segment_id"], []).append(row["text"])
    # A present axis covers every lexical scalar, not just a convenient subset.
    for cue in captions:
        expected = normalized_text(cue["translated" if translated else "original"])
        actual = normalized_text("".join(covered.get(cue["segment_id"], [])))
        if actual != expected:
            return False
    return True
