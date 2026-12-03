"""Bounded native target-context recovery, with strict per-cue projection.

A context is the continuous real rendered PCM covering one existing source
window's complete placements. It never concatenates clips, invents times,
splits a grouped unit across cues, or substitutes its object for a cue object.
"""
from __future__ import annotations
from array import array
from dataclasses import dataclass
import hashlib
import math
from types import SimpleNamespace

from yt2zh.request_state import digest
from yt2zh.schemas import Word
from yt2zh.timing_evidence import normalized_text
from yt2zh.word_timeline import _scalar_map
from yt2zh.errors import StageError


class ContextAlignmentError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _invalid(reason):
    raise ContextAlignmentError(reason)


@dataclass(frozen=True)
class ContextPlan:
    text: str
    start_frame: int
    end_frame: int
    sample_rate: int
    window_index: int
    members: tuple[dict, ...]

    @property
    def placement_sha256(self):
        return digest(self.members)


def _window(segment):
    value = segment.source_window
    return value.model_dump() if hasattr(value, 'model_dump') else value


def build_plan(aligned, window_timing, target_id, rate, total_frames) -> ContextPlan:
    if (type(rate) is not int or rate <= 0 or type(total_frames) is not int or total_frames <= 0
            or not isinstance(window_timing, dict) or window_timing.get('sample_rate') != rate):
        _invalid('context_invalid_timeline')
    segments = aligned.segments
    if len({s.id for s in segments}) != len(segments):
        _invalid('context_duplicate_segment')
    target = next((s for s in segments if s.id == target_id), None)
    if target is None or not isinstance(_window(target), dict):
        _invalid('context_target_missing')
    window = _window(target)
    groups = [g for g in window_timing.get('groups', []) if g.get('source_window') == window]
    if len(groups) != 1:
        _invalid('context_source_window_ambiguous')
    group = groups[0]
    chosen = group.get('placements')
    flat = window_timing.get('placements')
    if not isinstance(chosen, list) or not isinstance(flat, list) or len(chosen) < 2:
        _invalid('context_complete_placements_missing')
    ids = [p.get('id') for p in flat]
    if len(set(ids)) != len(ids):
        _invalid('context_duplicate_placement')
    flat_by_id = {p['id']: p for p in flat}
    selected = [s for s in segments if _window(s) == window]
    if [p.get('id') for p in chosen] != [s.id for s in selected]:
        _invalid('context_complete_placements_missing')
    text, members, previous = '', [], -1
    for segment, placement in zip(selected, chosen):
        if flat_by_id.get(segment.id) != placement:
            _invalid('context_placement_mismatch')
        first, last = placement.get('start_frame'), placement.get('end_frame')
        if (type(first) is not int or type(last) is not int or not 0 <= first < last <= total_frames
                or first < previous or placement.get('window_index') != window['index']
                or segment.rendered_start is None or segment.rendered_end is None
                or round(segment.rendered_start*rate) != first or round(segment.rendered_end*rate) != last
                or type(group.get('start_frame')) is not int or type(group.get('end_capacity_frame')) is not int
                or first < group['start_frame'] or last > group['end_capacity_frame']
                or placement.get('frames') != last-first or placement.get('path') != segment.tts_path
                or segment.tts_status != 'generated'):
            _invalid('context_placement_mismatch')
        value = segment.text_zh
        if (not isinstance(value, str) or not normalized_text(value) or '\0' in value
                or not isinstance(placement.get('processed_input'), dict)
                or placement['processed_input'].get('text_zh') != value):
            _invalid('context_actual_text_missing')
        if text: text += ' '
        text_start = len(text); text += value
        members.append({'segment_id': segment.id, 'text': value, 'text_start': text_start,
                        'text_end': len(text), 'start_frame': first, 'end_frame': last})
        previous = last
    first, last = members[0]['start_frame'], members[-1]['end_frame']
    if len(text) > 100_000 or last-first > round(12.25*rate):
        _invalid('context_window_limit')
    return ContextPlan(text, first, last, rate, window['index'], tuple(members))


def _partition_words(plan: ContextPlan, words):
    """Map observed context seconds to each complete placement's local seconds."""
    try:
        normalized, positions = _scalar_map(plan.text)
    except StageError:
        _invalid('context_text_ranges_invalid')
    cursor, previous, collected = 0, 0.0, {m['segment_id']: [] for m in plan.members}
    assigned_indexes = {}
    for word_index, word in enumerate(words):
        token = normalized_text(word.text)
        if (not token or type(word.start) not in (int,float) or type(word.end) not in (int,float)
                or not math.isfinite(word.start) or not math.isfinite(word.end)
                or normalized[cursor:cursor+len(token)] != token or word.start < previous
                or word.start < 0 or word.end <= word.start or word.end > (plan.end_frame-plan.start_frame)/plan.sample_rate):
            _invalid('context_words_invalid')
        first, last = positions[cursor][0], positions[cursor+len(token)-1][1]
        matches = [m for m in plan.members if first < m['text_end'] and last > m['text_start']]
        if len(matches) != 1 or not matches[0]['text_start'] <= first < last <= matches[0]['text_end']:
            _invalid('context_unit_crosses_cue_text')
        member = matches[0]
        start = (member['start_frame']-plan.start_frame)/plan.sample_rate
        end = (member['end_frame']-plan.start_frame)/plan.sample_rate
        if word.start < start or word.end > end:
            _invalid('context_word_outside_placement')
        collected[member['segment_id']].append(Word(text=word.text, start=word.start-start, end=word.end-start))
        assigned_indexes[word_index] = member['segment_id']
        cursor += len(token); previous = word.end
    if cursor != len(normalized):
        _invalid('context_text_incomplete')
    for member in plan.members:
        assigned = collected[member['segment_id']]
        if not assigned or normalized_text(''.join(w.text for w in assigned)) != normalized_text(member['text']):
            _invalid('context_cue_text_incomplete')
    return {key: tuple(value) for key, value in collected.items()}, assigned_indexes


def project_words(plan: ContextPlan, words) -> dict[int, tuple[Word, ...]]:
    return _partition_words(plan, words)[0]


@dataclass(frozen=True)
class ContextRecovery:
    words: tuple[Word, ...]
    cache_hit: bool
    key: str
    grouped_tokens: int
    resolution: dict | None
    context_alignment: dict


def recover(ctx, aligned, window_timing, target_id, rate, total_frames, stream, parent_failed_key, guard):
    """One real native request/cache operation; no nested context derivation."""
    from yt2zh import subtitle_alignment
    plan = build_plan(aligned, window_timing, target_id, rate, total_frames)
    guard()
    stream.setpos(plan.start_frame)
    raw = stream.readframes(plan.end_frame-plan.start_frame)
    if len(raw) != 2*(plan.end_frame-plan.start_frame):
        _invalid('context_pcm_incomplete')
    pcm = array('h'); pcm.frombytes(raw)
    guard()
    result = subtitle_alignment._forced_pass(ctx, SimpleNamespace(text_zh=plan.text), pcm, rate,
                                             allow_text_derivation=False)
    guard()
    if result.resolution and result.resolution.get('boundary_projections'):
        _invalid('context_projected_native_boundary')
    mapped, indexes = _partition_words(plan, result.words)
    member = next(m for m in plan.members if m['segment_id'] == target_id)
    offset = (member['start_frame']-plan.start_frame)/rate
    selected = [word for index,word in enumerate(result.words) if indexes[index] == target_id]
    groups = []
    for group in (result.resolution or {}).get('groups',[]):
        if any(normalized_text(group['text'])==normalized_text(word.text)
               and abs(group['start']-word.start)<1e-9 and abs(group['end']-word.end)<1e-9 for word in selected):
            localized = dict(group)
            localized.update(start=group['start']-offset,end=group['end']-offset,
                             raw_token_index_space='context_native_response',
                             raw_token_time_coordinate='context_relative_seconds')
            groups.append(localized)
    grouped_tokens = sum(bool(normalized_text(token['text'])) and token['start']==token['end']
                         for group in groups for token in group['raw_tokens'])
    resolution = {'mode': 'mixed_word_and_phrase' if any(g.get('kind')=='phrase' for g in groups)
                  else 'word_groups' if groups else 'words', 'groups': groups,
                  'coordinate_space': 'cue_relative_seconds'}
    context = {'schema_version': 1, 'object_key': result.key, 'window_index': plan.window_index,
               'window_start_frame': plan.start_frame, 'window_end_frame': plan.end_frame,
               'sample_rate': rate, 'cue_text_start': member['text_start'], 'cue_text_end': member['text_end'],
               'context_text_sha256': digest(plan.text), 'context_pcm_sha256': hashlib.sha256(raw).hexdigest(),
               'placement_sha256': plan.placement_sha256, 'members': list(plan.members),
               'parent_failed_key': parent_failed_key, 'resolution_evidence': result.resolution,
               'projection': 'literal_cue_range_and_exact_complete_placement',
               'word_time_coordinate': 'context_relative_seconds'}
    return ContextRecovery(mapped[target_id], result.cache_hit, result.key, grouped_tokens, resolution, context)
