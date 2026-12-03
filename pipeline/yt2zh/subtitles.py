"""Deterministic bounded SRT cues, using rendered speech intervals when present.

This is segment-level placement, not forced word alignment. Integer milliseconds
are the source of truth for both validation and serialization.
"""
from __future__ import annotations
from dataclasses import dataclass
import math
import re
import unicodedata
from yt2zh.schemas import Segment

@dataclass(frozen=True)
class Cue:
    segment_id: int
    start_ms: int
    end_ms: int
    original: str
    translated: str


def timestamp_ms(value: int) -> str:
    value = max(0, value)
    seconds, ms = divmod(value, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}'


def clean_text(value: str) -> str:
    # No blank-line cue injection or embedded controls. Keep Unicode letters,
    # emoji/ZWJ and combining marks; escape SRT's common HTML-like formatting.
    value = ''.join(' ' if unicodedata.category(ch) == 'Cc' else ch for ch in value)
    return ' '.join(value.split())


def _caption_clusters(value: str) -> list[str]:
    """Keep accents, emoji modifiers, flag pairs and ZWJ sequences on one line."""
    clusters = []
    start = 0
    for index in range(1, len(value)):
        char = value[index]
        if (unicodedata.category(char).startswith('M') or char == '\u200d' or value[index - 1] == '\u200d'
                or 0x1F3FB <= ord(char) <= 0x1F3FF or 0xE0020 <= ord(char) <= 0xE007F):
            continue
        if (index == start + 1 and 0x1F1E6 <= ord(char) <= 0x1F1FF
                and 0x1F1E6 <= ord(value[start]) <= 0x1F1FF):
            continue
        clusters.append(value[start:index])
        start = index
    clusters.append(value[start:])
    return clusters


def _break_preferences(clusters: list[str]) -> list[tuple[int, int]]:
    bases = [unit[0] for unit in clusters]
    word = []
    for i, base in enumerate(bases):
        # Half/full-width Latin names, version numbers, units and identifiers.
        char = unicodedata.normalize('NFKC', base)
        is_letter = char.isalnum() and unicodedata.east_asian_width(char[0]) not in 'WF'
        numeric_comma = (char == ',' and 0 < i < len(bases) - 1
                         and bases[i - 1].isdecimal() and bases[i + 1].isdecimal())
        word.append(is_letter or char in ("_", "-", "'", "’", ".", "/", ":", "+", "@", "#", "%", "$", "€", "£", "¥")
                    or numeric_comma)

    preferences = [(0, 0)]
    for cut in range(1, len(bases)):
        left, right = bases[cut - 1], bases[cut]
        # Spaces adjacent to punctuation still belong to that punctuation's line.
        before = bases[cut - 2] if left.isspace() and cut >= 2 else left
        after = bases[cut + 1] if right.isspace() and cut + 1 < len(bases) else right
        if word[cut - 1] and word[cut]:
            preferences.append((2, 0))
        elif (unicodedata.category(before) in ('Ps', 'Pi') or unicodedata.category(after) in ('Pe', 'Pf')
                or after in '，。！？、；：,.!?;:…%％' or before == after == '—'):
            preferences.append((1, 0))
        else:
            phrase_break = left.isspace() or right.isspace() or left in '，。！？、；：,.!?;:'
            preferences.append((0, 0 if phrase_break else 1))
    return preferences


def wrap_text(value: str, width: int) -> str:
    """Balance display lines within one cue, preserving its text and timing."""
    if width < 1:
        raise ValueError('subtitle width must be positive')
    if len(value) <= width:
        return value
    units = _caption_clusters(value)
    preferences = _break_preferences(units)
    lines = []
    start, end = 0, len(units)
    while end - start > width:
        remaining = end - start
        line_count = math.ceil(remaining / width)
        target = start + math.ceil(remaining / line_count)
        # Prefer a nearby clause/space boundary that leaves enough room for
        # the remaining lines. Internal word cuts are the last resort.
        minimum = end - (line_count - 1) * width
        def cost(cut):
            constraint, mid_phrase = preferences[cut]
            return constraint, cut < minimum, abs(cut - target) + mid_phrase * (width // 4), -cut

        cut = min(range(start + 1, start + width + 1), key=cost)
        line = ''.join(units[start:cut]).strip()
        if line:
            lines.append(line)
        start = cut
        while start < end and units[start].isspace():
            start += 1
    if start < end:
        lines.append(''.join(units[start:]))
    return '\n'.join(lines)


def make_cues(segments: list[Segment], duration: float | None = None) -> tuple[list[Cue], list[dict]]:
    if duration is not None and (not math.isfinite(duration) or duration <= 0):
        raise ValueError('invalid subtitle media duration')
    limit = round(duration * 1000) if duration is not None else None
    cues, issues = [], []
    previous_end = 0
    previous_start = -1.0
    for seg in segments:
        start = seg.rendered_start if seg.rendered_start is not None else seg.start
        end = seg.rendered_end if seg.rendered_end is not None else seg.end
        if not math.isfinite(start) or not math.isfinite(end) or end <= start or start < 0 or start < previous_start:
            issues.append(dict(code='SUBTITLE_INVALID_INTERVAL', severity='blocker', stage='mux', segment_id=seg.id))
            continue
        previous_start = start
        text, zh = clean_text(seg.text), clean_text(seg.text_zh or '')
        if not zh:
            issues.append(dict(code='SUBTITLE_EMPTY_TRANSLATION', severity='blocker', stage='mux', segment_id=seg.id))
            continue
        a, b = round(start * 1000), round(end * 1000)
        old_a, old_b = a, b
        a = max(previous_end, a)
        if limit is not None: b = min(b, limit)
        if b <= a:
            issues.append(dict(code='SUBTITLE_INVALID_INTERVAL', severity='blocker', stage='mux', segment_id=seg.id))
            continue
        if a != old_a or b != old_b:
            issues.append(dict(code='SUBTITLE_INTERVAL_ADJUSTED', severity='warning', stage='mux', segment_id=seg.id))
        cues.append(Cue(seg.id, a, b, text, zh)); previous_end = b
    return cues, issues


def serialize(cues: list[Cue], bilingual: bool, width: int = 20) -> str:
    if not 8 <= width <= 120: raise ValueError('subtitle width must be 8..120')
    import html
    blocks = []
    for index, cue in enumerate(cues, 1):
        # English is retained on its own line. Chinese wrapping is intentional;
        # bilingual does not promise exactly two lines for long translations.
        lines = ([cue.original] if bilingual and cue.original else []) + [wrap_text(cue.translated, width)]
        blocks.append(f'{index}\n{timestamp_ms(cue.start_ms)} --> {timestamp_ms(cue.end_ms)}\n' + '\n'.join(html.escape(line, quote=False) for line in lines) + '\n')
    return '\n'.join(blocks)


TIME = re.compile(r'^(\d{2,}):([0-5]\d):([0-5]\d),(\d{3}) --> (\d{2,}):([0-5]\d):([0-5]\d),(\d{3})$')

def validate_srt(text: str, duration: float) -> int:
    if not math.isfinite(duration) or duration <= 0: raise ValueError('invalid duration')
    blocks = text.strip().split('\n\n') if text.strip() else []
    if not blocks: raise ValueError('empty subtitles')
    previous = 0
    for index, block in enumerate(blocks, 1):
        lines = block.splitlines()
        if len(lines) < 3 or lines[0] != str(index) or not any(s.strip() for s in lines[2:]):
            raise ValueError('invalid subtitle block')
        match = TIME.fullmatch(lines[1])
        if not match: raise ValueError('invalid subtitle timestamp')
        v = list(map(int, match.groups()))
        start = ((v[0]*60+v[1])*60+v[2])*1000+v[3]
        end = ((v[4]*60+v[5])*60+v[6])*1000+v[7]
        if start < previous or end <= start or end > round(duration*1000):
            raise ValueError('subtitle exceeds or overlaps media timeline')
        previous = end
    return len(blocks)
