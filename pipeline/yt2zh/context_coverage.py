"""Exact input provenance for single-call and layered context summaries."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
import hashlib

NATIVE_GLOSSARY_CANDIDATES = 64
SUMMARY_CHARACTER_LIMIT = 12_000
LAYERED_CHARACTER_LIMIT = 6_000
LAYERED_MERGE_FAN_IN = 3
LAYERED_CONTEXT_VERSION = 1


def _rows(segments):
    return [(row["id"], row["text"]) if isinstance(row, dict) else (row.id, row.text)
            for row in segments]


def requires_layered_context(segments) -> bool:
    size = sum(len(text) + 1 for _, text in _rows(segments)) - 1
    return size > SUMMARY_CHARACTER_LIMIT


@dataclass(frozen=True)
class ContextChunk:
    text: str
    start_row: int
    end_row: int
    start_anchor: tuple[int, int]
    end_anchor: tuple[int, int]


def layered_context_input(segments) -> tuple[list[ContextChunk], dict]:
    """Partition the joined source exactly, preferring boundaries between cues."""
    rows = _rows(segments)
    source = "\n".join(text for _, text in rows)
    if len(source) <= SUMMARY_CHARACTER_LIMIT:
        raise ValueError("原文未超过单次摘要上限")
    starts = [0]
    for _, text in rows[:-1]:
        starts.append(starts[-1] + len(text) + 1)
    boundaries = [*starts, len(source)]
    chunks = []
    start = 0
    while start < len(source):
        hard_end = min(start + LAYERED_CHARACTER_LIMIT, len(source))
        end = boundaries[bisect_right(boundaries, hard_end) - 1]
        if end <= start:
            # Oversized cue. Prefer a nearby word break but keep every character.
            space = source.rfind(" ", hard_end - min(180, hard_end - start), hard_end)
            end = space + 1 if space >= start and space + 1 > start else hard_end
        first_row = bisect_right(starts, start) - 1
        last_row = bisect_left(starts, end) - 1
        chunks.append(ContextChunk(source[start:end], first_row, last_row + 1,
            (rows[first_row][0], start - starts[first_row]),
            (rows[last_row][0], end - starts[last_row])))
        start = end
    levels, merge_count = len(chunks), 0
    while levels > 1:
        groups, remaining = divmod(levels, LAYERED_MERGE_FAN_IN)
        merge_count += groups + int(remaining > 1)
        levels = groups + int(remaining > 0)
    source_digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return chunks, {
        "schema_version": 2,
        "total_characters": len(source),
        "supplied_characters": len(source),
        "character_limit": LAYERED_CHARACTER_LIMIT,
        "total_segments": len(rows),
        "complete_segments": len(rows),
        "partial_segment_id": None,
        "source_sha256": source_digest,
        "input_sha256": source_digest,
        "chunk_count": len(chunks),
        "merge_count": merge_count,
    }


def context_input(segments, character_limit: int = SUMMARY_CHARACTER_LIMIT) -> tuple[str, dict]:
    if type(character_limit) is not int or character_limit < 1:
        raise ValueError("摘要字符上限必须为正整数")
    rows = _rows(segments)
    full_text = "\n".join(text for _, text in rows)
    supplied = full_text[:character_limit]
    complete = 0
    partial = None
    offset = 0
    for index, (identifier, text) in enumerate(rows):
        if index:
            offset += 1
        if offset + len(text) <= len(supplied):
            complete += 1
        elif offset < len(supplied):
            partial = identifier
        offset += len(text)
    return supplied, {
        "schema_version": 1,
        "total_characters": len(full_text),
        "supplied_characters": len(supplied),
        "character_limit": character_limit,
        "total_segments": len(rows),
        "complete_segments": complete,
        "partial_segment_id": partial,
        "source_sha256": hashlib.sha256(full_text.encode("utf-8")).hexdigest(),
        "input_sha256": hashlib.sha256(supplied.encode("utf-8")).hexdigest(),
    }


def verified_context_coverage(terms, segments) -> dict | None:
    """Do not present missing, malformed or source-mismatched metadata as fact."""
    if not isinstance(terms, dict):
        return None
    value = terms.get("context_coverage")
    if not isinstance(value, dict):
        return None
    limit = value.get("character_limit")
    if type(limit) is not int or not 1 <= limit <= 1_000_000:
        return None
    if type(value.get("schema_version")) is int and value["schema_version"] == 2:
        if not requires_layered_context(segments):
            return None
        _, expected = layered_context_input(segments)
    else:
        _, expected = context_input(segments, limit)
    # bool compares equal to int in Python: require exact types as well.
    if set(value) != set(expected) or any(
        type(value[key]) is not type(expected[key]) or value[key] != expected[key]
        for key in expected
    ):
        return None
    return expected
