"""Bounded source layout operations; stable IDs are never display positions.

The allocator reserves IDs before publishing immutable revision history. A
failed publication may leave a reservation, never permit an ID to be reused.
All mutating callers must hold the task maintenance/lease gate.
"""
from __future__ import annotations

import copy
import math
import os
from pathlib import Path
import re
import uuid
import wave

from yt2zh import review

MAX_ID = 2147483647
MAX_OPERATIONS = 1000
MAX_HISTORY_DEPTH = 256
ALLOCATOR = '03_source_id_allocations.json'
SHA = re.compile(r'[a-f0-9]{64}\Z')
_ROW_FIELDS = {'id', 'start', 'end', 'text', 'origin_ids', 'parent_ids', 'structure_kind', 'timing_kind'}


def invalid(message='句段结构或时间修改无效'):
    raise review.ReviewError('SOURCE_STRUCTURE_INVALID', message, 422)


def conflict(message='原文、译文或句段ID分配已变化，请重新载入核对'):
    raise review.ReviewError('SOURCE_STRUCTURE_CONFLICT', message)


def _identifier(value):
    return type(value) is int and 0 < value <= MAX_ID


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _durable_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def original_rows(artifact):
    return [{'id': s.id, 'start': s.start, 'end': s.end, 'text': s.text,
             'origin_ids': [s.id], 'parent_ids': [], 'structure_kind': 'original', 'timing_kind': 'original'}
            for s in artifact.segments]


def rows_for(artifact, data):
    if data and data['schema_version'] == 2:
        return copy.deepcopy(data['segments'])
    rows = original_rows(artifact)
    changes = {row['id']: row['text'] for row in data['edits']} if data else {}
    for row in rows:
        row['text'] = changes.get(row['id'], row['text'])
    return rows


def _originals(artifact):
    return {s.id: s for s in artifact.segments}


def _window(row, originals):
    values = [originals[i].source_window for i in row['origin_ids']]
    if any(value != values[0] for value in values):
        invalid('跨源窗口的合并尚不支持，请保留独立句段')
    return values[0]


def _speaker(row, originals):
    values = [originals[i].speaker for i in row['origin_ids']]
    if any(value != values[0] for value in values):
        invalid('不同或未知说话人之间不能合并句段')
    return values[0]


def bounds(job_dir, artifact, base):
    """PCM duration is measured; standalone SRT has subtitle extent only."""
    from yt2zh.generation_identity import saved_options
    try:
        if 'source_audio_sha256' in base:
            with wave.open(str(review._safe_relative(job_dir, '01_source.wav')), 'rb') as pcm:
                frames, rate = pcm.getnframes(), pcm.getframerate()
                if frames <= 0 or rate <= 0 or pcm.getcomptype() != 'NONE':
                    raise ValueError('invalid PCM extent')
                pcm.setpos(frames - 1)
                if len(pcm.readframes(1)) != pcm.getnchannels() * pcm.getsampwidth():
                    raise ValueError('truncated PCM source')
                end = frames / rate
            kind = 'pcm'
        else:
            end = max(s.end for s in artifact.segments)
            kind = 'subtitle'
        start = 0.0
        options = saved_options(job_dir)
        if options and options.source_audio_head:
            start = options.source_audio_head.end
        if options and options.source_audio_tail:
            end = min(end, options.source_audio_tail.start)
        if not _number(start) or not _number(end) or not 0 <= start < end <= 604800:
            raise ValueError('invalid source extent')
        return start, end, kind
    except (OSError, ValueError, TypeError, EOFError, wave.Error):
        raise review.ReviewError('SOURCE_STRUCTURE_NOT_READY', '源媒体时长或字幕范围无法验证，未开放结构修改') from None


def _ledger(job_dir, base, artifact, *, required=False):
    path = review._safe_relative(job_dir, ALLOCATOR)
    if not path.exists() and not path.is_symlink():
        if required:
            raise review.ReviewError('SOURCE_REVISION_INVALID', '句段ID分配记录缺失，未自动重建')
        # A valid history reservation cannot be forgotten after an interrupted
        # active commit. Do not silently reset its allocator to original IDs.
        history = review._safe_relative(job_dir, '.source-review-history')
        for candidate in history.glob('*.json') if history.is_dir() else ():
            value = review.read_json(candidate)
            if value.get('schema_version') == 2 and value.get('base') == base:
                raise review.ReviewError('SOURCE_REVISION_INVALID', '已有结构历史但ID分配记录缺失，原文件保留')
        return max(s.id for s in artifact.segments)
    value = review.read_json(path)
    if (set(value) != {'schema_version', 'base', 'max_segment_id'} or value['schema_version'] != 1
            or type(value['schema_version']) is not int or value['base'] != base
            or not _identifier(value['max_segment_id'])
            or value['max_segment_id'] < max(s.id for s in artifact.segments)):
        raise review.ReviewError('SOURCE_REVISION_INVALID', '句段ID分配记录损坏或来源改变，未自动恢复')
    return value['max_segment_id']


def metadata(job_dir, artifact, base, data):
    maximum = _ledger(job_dir, base, artifact, required=bool(data and data['schema_version'] == 2))
    result = {'structure_version': 1, 'max_segment_id': maximum, 'can_edit_structure': False,
              'edit_start': None, 'edit_end': None, 'edit_bound_kind': 'unavailable',
              'original_segments': [{'id': s.id, 'start': s.start, 'end': s.end, 'text': s.text,
                 'speaker': s.speaker, 'source_window': s.source_window.model_dump() if s.source_window else None}
                 for s in artifact.segments]}
    try:
        first, last, kind = bounds(job_dir, artifact, base)
        result.update(edit_start=first, edit_end=last, edit_bound_kind=kind, can_edit_structure=True)
    except review.ReviewError as error:
        if error.code != 'SOURCE_STRUCTURE_NOT_READY': raise
    return result


def public_rows(artifact, rows, base):
    originals = _originals(artifact)
    result = []
    for position, row in enumerate(rows, 1):
        parents = [originals[i] for i in row['origin_ids']]
        text = parents[0].text if len(parents) == 1 else ' '.join(s.text.strip() for s in parents)
        start, end = min(s.start for s in parents), max(s.end for s in parents)
        changed_layout = (row['structure_kind'] != 'original' or row['timing_kind'] != 'original'
                          or row['id'] != row['origin_ids'][0] or row['start'] != start or row['end'] != end)
        changed = row['text'] != text
        window = _window(row, originals)
        result.append({**copy.deepcopy(row), 'position': position, 'original_text': text,
                       'original_start': start, 'original_end': end, 'layout_changed': changed_layout,
                       'changed': changed, 'speaker': _speaker(row, originals),
                       'source_window': window.model_dump() if window else None,
                       'timing_status': 'revised_segment_only' if changed_layout or changed else (
                           'imported_subtitle' if 'source_subtitle_sha256' in base else 'asr_original')})
    return result


def _check_rows(artifact, rows, maximum):
    from yt2zh.source_review import _valid_text
    originals = _originals(artifact)
    order = {s.id: i for i, s in enumerate(artifact.segments)}
    if not isinstance(rows, list) or not 0 < len(rows) <= 50000:
        invalid('句段数量超出结构编辑范围')
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != _ROW_FIELDS:
            invalid()
        if (not _identifier(row['id']) or row['id'] in seen or row['id'] > maximum
                or not _number(row['start']) or not _number(row['end'])
                or not 0 <= row['start'] < row['end'] <= 604800 or not _valid_text(row['text'])
                or row['structure_kind'] not in {'original', 'split', 'merge'}
                or row['timing_kind'] not in {'original', 'manual', 'split', 'merge'}):
            invalid()
        seen.add(row['id'])
        origins = row['origin_ids']
        parents = row['parent_ids']
        if (not isinstance(origins, list) or not origins or any(not _identifier(i) or i not in originals for i in origins)
                or len(set(origins)) != len(origins) or not isinstance(parents, list)
                or any(not _identifier(i) or i >= row['id'] for i in parents)
                or len(set(parents)) != len(parents)):
            invalid('句段来源映射无效')
        positions = [order[i] for i in origins]
        if positions != list(range(positions[0], positions[-1] + 1)):
            invalid('只能合并原始来源连续的句段')
        if row['id'] in originals and (origins != [row['id']] or parents or row['structure_kind'] != 'original'):
            invalid('原始ID不能分配给新的句段')
        if row['id'] not in originals and (not parents or row['structure_kind'] == 'original'):
            invalid('新句段必须有明确父ID')
        _speaker(row, originals); _window(row, originals)


def apply_operations(artifact, rows, maximum, operations, extent):
    """Pure authoritative projection, also used to verify immutable history."""
    from yt2zh.source_review import _valid_text
    if not isinstance(operations, list) or not operations or len(operations) > MAX_OPERATIONS:
        invalid('每次需提供1–1000个明确结构或正文操作')
    rows = copy.deepcopy(rows)
    _check_rows(artifact, rows, maximum)
    originals = _originals(artifact)
    low, high = extent

    def locate(identifier):
        if not _identifier(identifier): invalid('句段ID须为有效正整数')
        for index, item in enumerate(rows):
            if item['id'] == identifier: return index
        invalid('句段已退休或不在当前原文中')

    def valid_interval(index, first, last, *, row=None):
        if (not _number(first) or not _number(last) or not low <= first < last <= high):
            invalid('时间须为有限正区间，且在可编辑的源范围内')
        current = rows[index] if row is None else row
        window = _window(current, originals)
        if window and not window.start <= first < last <= window.end:
            invalid('时间修改不能超出真实ASR源窗口')
        if index > 0 and first < rows[index - 1]['end']:
            invalid('新区间与上一句重叠')
        if index + 1 < len(rows) and last > rows[index + 1]['start']:
            invalid('新区间与下一句重叠')

    for op in operations:
        if not isinstance(op, dict) or not isinstance(op.get('kind'), str): invalid()
        kind = op['kind']
        if kind == 'text':
            if set(op) != {'kind', 'id', 'text'} or not _valid_text(op['text']): invalid()
            rows[locate(op['id'])]['text'] = op['text']
        elif kind == 'retime':
            if set(op) != {'kind', 'id', 'start', 'end'}: invalid()
            index = locate(op['id']); row = rows[index]
            valid_interval(index, op['start'], op['end'])
            if (row['start'], row['end']) != (op['start'], op['end']):
                row.update(start=op['start'], end=op['end'], timing_kind='manual')
        elif kind == 'split':
            if set(op) != {'kind', 'id', 'split_at', 'at'}: invalid()
            index = locate(op['id']); parent = rows[index]
            split_at = op['split_at']; at = op['at']
            if (type(split_at) is not int or not 0 < split_at < len(parent['text'])
                    or not _number(at) or not parent['start'] < at < parent['end']):
                invalid('拆分位置须在完整Unicode标量与原句时间区间内部')
            left, right = parent['text'][:split_at].strip(), parent['text'][split_at:].strip()
            if not _valid_text(left) or not _valid_text(right): invalid('拆分两侧必须均有正文')
            valid_interval(index, parent['start'], parent['end'])
            if maximum > MAX_ID - 2: invalid('稳定ID已耗尽，未修改原文')
            children = []
            for text, first, last in [(left, parent['start'], at), (right, at, parent['end'])]:
                maximum += 1
                children.append({**copy.deepcopy(parent), 'id': maximum, 'text': text, 'start': first, 'end': last,
                                 'parent_ids': [parent['id']], 'structure_kind': 'split', 'timing_kind': 'split'})
            rows[index:index + 1] = children
        elif kind == 'merge':
            if set(op) != {'kind', 'ids'} or not isinstance(op['ids'], list) or len(op['ids']) != 2:
                invalid('仅支持合并相邻两句')
            index = locate(op['ids'][0]); other = locate(op['ids'][1])
            if other != index + 1: invalid('只能按当前顺序合并相邻两句')
            left, right = rows[index:other + 1]
            if (left['start'] > right['start'] or left['end'] > right['end']
                    or _window(left, originals) != _window(right, originals)
                    or _speaker(left, originals) != _speaker(right, originals)):
                invalid('合并要求时间正序、同说话人及同一真实源窗口')
            if maximum == MAX_ID: invalid('稳定ID已耗尽，未修改原文')
            text = left['text'].rstrip() + ' ' + right['text'].lstrip()
            if not _valid_text(text): invalid('合并后正文过长')
            origins = list(dict.fromkeys(left['origin_ids'] + right['origin_ids']))
            maximum += 1
            merged = {'id': maximum, 'start': left['start'], 'end': right['end'], 'text': text,
                      'origin_ids': origins, 'parent_ids': [left['id'], right['id']],
                      'structure_kind': 'merge', 'timing_kind': 'merge'}
            rows[index:other + 1] = [merged]
            valid_interval(index, merged['start'], merged['end'])
        else:
            invalid('未知结构操作，未修改原文')
        _check_rows(artifact, rows, maximum)
    return rows, maximum


def validate_revision(job_dir, artifact, base, data):
    """Verify content-addressed history by replay, never repair it on read."""
    from yt2zh import source_review
    maximum = _ledger(job_dir, base, artifact, required=True)
    visited = set()

    def parent_rows(value, depth=0):
        if depth > MAX_HISTORY_DEPTH: raise ValueError('history too deep')
        digest = review.digest(value)
        if digest in visited: raise ValueError('history cycle')
        visited.add(digest)
        fields = {'schema_version', 'base', 'revision_number', 'commit', 'previous_revision',
                  'allocation_base', 'max_segment_id', 'segments', 'operations', 'edit_bounds', 'request_barrier'}
        if (not isinstance(value, dict) or set(value) != fields or value['schema_version'] != 2
                or type(value['schema_version']) is not int or value['base'] != base
                or type(value['revision_number']) is not int or value['revision_number'] < 1
                or not isinstance(value['commit'], str) or not re.fullmatch('[a-f0-9]{32}', value['commit'])
                or not _identifier(value['allocation_base']) or not _identifier(value['max_segment_id'])
                or not value['allocation_base'] <= value['max_segment_id'] <= maximum
                or not isinstance(value['previous_revision'], str) or not SHA.fullmatch(value['previous_revision'])):
            raise ValueError('invalid structure history')
        barrier = value['request_barrier']
        if (not isinstance(barrier, list) or len(barrier) > 100000 or len(set(barrier)) != len(barrier)
                or any(not isinstance(item, str) or not re.fullmatch('[a-f0-9]{32}', item) for item in barrier)):
            raise ValueError('invalid parent request barrier')
        pristine = review.digest({'schema_version': 1, 'base': base})
        if value['previous_revision'] == pristine:
            parent, number, parent_max = original_rows(artifact), 0, max(s.id for s in artifact.segments)
        else:
            previous = review.read_json(review._safe_relative(job_dir, f'{source_review.HISTORY}/{value["previous_revision"]}.json'))
            if review.digest(previous) != value['previous_revision'] or previous.get('base') != base:
                raise ValueError('invalid parent history')
            if previous.get('schema_version') == 2:
                parent = parent_rows(previous, depth + 1)
                parent_max = previous['max_segment_id']
            elif previous.get('schema_version') == 1:
                source_review._validate_text_revision(artifact, base, previous)
                parent, parent_max = rows_for(artifact, previous), max(s.id for s in artifact.segments)
            else: raise ValueError('unsupported parent history')
            number = previous['revision_number']
        if value['revision_number'] != number + 1 or value['allocation_base'] < parent_max:
            raise ValueError('non-monotonic history')
        extent = value['edit_bounds']
        if (not isinstance(extent, list) or len(extent) != 2 or not all(_number(x) for x in extent)
                or not 0 <= extent[0] < extent[1] <= 604800):
            raise ValueError('invalid historical edit bounds')
        expected, end = apply_operations(artifact, parent, value['allocation_base'], value['operations'], extent)
        if end != value['max_segment_id'] or expected != value['segments']:
            raise ValueError('structure history does not match operations')
        _check_rows(artifact, value['segments'], maximum)
        return value['segments']

    try:
        return parent_rows(data)
    except (ValueError, TypeError, KeyError, review.ReviewError, RecursionError):
        raise review.ReviewError('SOURCE_REVISION_INVALID', '结构修订或来源历史损坏；原文件保留，未自动恢复') from None


def _prepare(job_dir, base_revision, base_translation_revision, base_max_segment_id, operations):
    from yt2zh import source_review
    value = source_review.check_base(job_dir, base_revision, base_translation_revision)
    artifact, base, data = source_review._load(Path(job_dir))
    maximum = _ledger(job_dir, base, artifact, required=bool(data and data['schema_version'] == 2))
    if not _identifier(base_max_segment_id) or maximum != base_max_segment_id: conflict()
    first, last, _ = bounds(Path(job_dir), artifact, base)
    before = rows_for(artifact, data)
    after, end = apply_operations(artifact, before, maximum, operations, (first, last))
    return value, artifact, base, before, after, end, [first, last]


def preview(job_dir, base_revision, base_translation_revision, base_max_segment_id, operations, state='done'):
    value, artifact, base, before, after, end, _ = _prepare(
        job_dir, base_revision, base_translation_revision, base_max_segment_id, operations)
    changed = [row['id'] for row in after if row not in before]
    retired = [row['id'] for row in before if row['id'] not in {r['id'] for r in after}]
    return {'base_revision': base_revision, 'base_translation_revision': base_translation_revision,
            'base_max_segment_id': base_max_segment_id, 'segments': public_rows(artifact, after, base),
            'max_segment_id': end, 'impact': {'changed_ids': changed, 'retired_ids': retired,
                'unchanged_ids': [row['id'] for row in after if row in before], 'no_op': before == after,
                'invalidated_stages': [] if before == after else ['translate', 'synthesize', 'align', 'mux'],
                'preserved_inputs': ['03_transcript.json', '01_source.wav', '03_source_alignment.json'],
                'model_requests': 0}}


def _uncommitted_attempts(job_dir, previous_barrier=()):
    from yt2zh.request_state import RequestJournal, is_known_speech_limit
    rows = RequestJournal(job_dir)._data['attempts']
    if not set(previous_barrier).issubset({row['attempt_id'] for row in rows}):
        raise review.ReviewError('SOURCE_REVISION_INVALID', '结构修订保护的旧请求记录缺失，未提交新修订')
    return [row['attempt_id'] for row in rows
            if row['stage'] in {'translate', 'synthesize', 'align', 'mux'}
            and row['state'] in {'sent', 'unknown', 'received'}
            and not row.get('retry_authorized', False) and not is_known_speech_limit(row)]


def assert_request_barrier(job_dir):
    """New row IDs cannot launder old received-but-uncommitted operations.

    Existing unchanged-layout cache recovery keeps its normal semantics. This
    barrier is specific to the source revision that captured unresolved work.
    It never changes the journal or grants retry authorization.
    """
    from yt2zh import source_review
    from yt2zh.request_state import RequestJournal, RequestReplayBlocked, is_known_speech_limit
    path = review._safe_relative(Path(job_dir), source_review.NAME)
    if not path.exists() and not path.is_symlink(): return
    _, _, data = source_review._load(Path(job_dir))
    if not data or data['schema_version'] != 2: return
    captured = set(data['request_barrier'])
    if not captured: return
    rows = {row['attempt_id']: row for row in RequestJournal(job_dir)._data['attempts']}
    for attempt in captured:
        row = rows.get(attempt)
        if row is None:
            raise review.ReviewError('SOURCE_REVISION_INVALID', '结构修订所保护的旧请求记录缺失，未继续生成')
        if (row['state'] in {'sent', 'unknown', 'received'} and not row.get('retry_authorized', False)
                and not is_known_speech_limit(row)):
            raise RequestReplayBlocked(row['stage'])


def save(job_dir, base_revision, base_translation_revision, base_max_segment_id, operations, state='done'):
    from yt2zh import source_review
    job_dir = Path(job_dir)
    value, artifact, base, before, after, maximum, extent = _prepare(
        job_dir, base_revision, base_translation_revision, base_max_segment_id, operations)
    if before == after: return source_review.get_source_review(job_dir, state)
    _, _, current = source_review._load(job_dir)
    request_barrier = _uncommitted_attempts(job_dir, current['request_barrier']
                                          if current and current['schema_version'] == 2 else ())
    review.snapshot_previous(job_dir)
    source_review._preserve_outputs(job_dir)
    # Recheck all three bases before reserving IDs. Reservations are durable
    # even if history or active publication later fails.
    _prepare(job_dir, base_revision, base_translation_revision, base_max_segment_id, operations)
    review.atomic_json(review._safe_relative(job_dir, ALLOCATOR),
                       {'schema_version': 1, 'base': base, 'max_segment_id': maximum})
    _durable_directory(job_dir)
    data = {'schema_version': 2, 'base': base, 'revision_number': value['revision_number'] + 1,
            'commit': uuid.uuid4().hex, 'previous_revision': value['revision'],
            'allocation_base': base_max_segment_id, 'max_segment_id': maximum,
            'segments': after, 'operations': copy.deepcopy(operations), 'edit_bounds': extent,
            'request_barrier': request_barrier}
    # Reject a too-deep/corrupt proposed history before making it active.
    # A reservation is allowed to survive a failed commit; unreadable active
    # source state is not.
    validate_revision(job_dir, artifact, base, data)
    history = review._safe_relative(job_dir, source_review.HISTORY)
    history.mkdir(exist_ok=True)
    _durable_directory(job_dir)
    target = review._safe_relative(job_dir, f'{source_review.HISTORY}/{review.digest(data)}.json')
    if target.exists() or target.is_symlink():
        raise review.ReviewError('SOURCE_REVISION_INVALID', '结构历史目标已存在，未覆盖')
    review.atomic_json(target, data)
    _durable_directory(history)
    source_review.check_base(job_dir, base_revision, base_translation_revision)
    review.atomic_json(review._safe_relative(job_dir, source_review.NAME), data)
    _durable_directory(job_dir)
    return source_review.get_source_review(job_dir, state)
