"""Stable source lineage and failure-atomic layout commits, without providers."""
from __future__ import annotations

import copy
import json

import pytest

from conftest import make_test_wav
from yt2zh import review
from yt2zh.backends.mock import mock_backends
from yt2zh.job import JobRunner
from yt2zh.schemas import JobOptions, Segment, SourceWindow, TranscriptArtifact, Word
from yt2zh import source_review as source, source_structure as structure


@pytest.fixture
def folder(tmp_path):
    external = make_test_wav(tmp_path / 'external.wav', seconds=10)
    runner = JobRunner(str(external), JobOptions(mock=True, output='wav'), mock_backends(), tmp_path / 'jobs')
    root = runner.job_dir
    make_test_wav(root / '01_source.wav', seconds=10)
    segments = []
    for identifier, start, end, text in [(1, .5, 2.5, 'Alpha 👩‍💻 beta.'),
                                         (2, 3, 5, 'Second sentence.'), (3, 6, 8, 'Final sentence.')]:
        segments.append(Segment(id=identifier, start=start, end=end, text=text, speaker='A',
            words=[Word(start=start, end=end, text=text)],
            quality_flags=['ALIGNMENT_PHRASE_TIMING', 'ALIGNMENT_GROUPED_TOKENS', 'ALIGNMENT_TIMESTAMP_PROJECTED']))
    (root / '03_transcript.json').write_text(TranscriptArtifact(language='en', segments=segments).model_dump_json())
    (root / '03_asr_raw.json').write_text('{"original": "raw immutable"}')
    (root / '03_source_alignment.json').write_text('{"original": "FA immutable"}')
    runner.status.state = 'done'; runner.status.stages['transcribe'] = 'done'; runner._save()
    review.record_stage(root, 'transcribe', runner.options)
    return root


def files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*') if p.is_file()}


def commit(root, operations, value=None):
    value = value or source.get_source_review(root)
    return structure.save(root, value['revision'], value['translation_revision'], value['max_segment_id'], operations)


def split(identifier=1, offset=6, at=1.5):
    return {'kind': 'split', 'id': identifier, 'split_at': offset, 'at': at}


def test_preview_is_read_only_and_stable_ids_do_not_mean_positions(folder):
    value = source.get_source_review(folder); before = files(folder)
    result = structure.preview(folder, value['revision'], None, 3, [split()])
    assert [s['id'] for s in result['segments']] == [4, 5, 2, 3]
    assert [s['position'] for s in result['segments']] == [1, 2, 3, 4]
    assert result['impact']['changed_ids'] == [4, 5] and result['impact']['retired_ids'] == [1]
    assert result['impact']['unchanged_ids'] == [2, 3]
    assert result['impact']['model_requests'] == 0 and files(folder) == before


def test_split_merge_split_never_reuses_ids_and_retains_original_evidence(folder):
    before = files(folder)
    first = commit(folder, [split()])
    assert [s['id'] for s in first['segments']] == [4, 5, 2, 3]
    assert [s['text'] for s in first['segments'][:2]] == ['Alpha', '👩‍💻 beta.']
    assert first['segments'][0]['origin_ids'] == [1] and first['segments'][0]['parent_ids'] == [1]
    assert first['segments'][0]['original_text'] == 'Alpha 👩‍💻 beta.'
    effective = source.load_effective_transcript(folder)
    assert effective.segments[0].words == effective.segments[1].words == []
    original = TranscriptArtifact.model_validate_json(before['03_transcript.json'])
    assert effective.segments[2].words == original.segments[1].words
    assert effective.segments[2].quality_flags == original.segments[1].quality_flags
    assert all('ASR_TIMING_ESTIMATED' in s.quality_flags for s in effective.segments[:2])
    merged = commit(folder, [{'kind': 'merge', 'ids': [4, 5]}])
    row = merged['segments'][0]
    assert row['id'] == 6 and row['origin_ids'] == [1] and row['parent_ids'] == [4, 5]
    assert row['original_text'] == 'Alpha 👩‍💻 beta.'  # once, never duplicate shared origins
    final = commit(folder, [split(identifier=6)])
    assert [s['id'] for s in final['segments']] == [7, 8, 2, 3]
    assert source.get_source_review(folder) == final
    assert all((folder / name).read_bytes() == data for name, data in before.items())


def test_manual_time_retains_identity_and_clears_only_affected_word_evidence(folder):
    value = commit(folder, [{'kind': 'retime', 'id': 2, 'start': 3.1, 'end': 4.9}])
    row = value['segments'][1]
    assert row['id'] == 2 and not row['changed'] and row['layout_changed']
    assert row['timing_kind'] == 'manual' and row['timing_status'] == 'revised_segment_only'
    effective = source.load_effective_transcript(folder)
    assert effective.segments[1].words == []
    assert effective.segments[0].words and effective.segments[2].words
    assert not any(flag.startswith('ALIGNMENT_') for flag in effective.segments[1].quality_flags)


def test_text_save_after_structure_preserves_ids_times_lineage_and_allocator(folder):
    value = commit(folder, [split()])
    edits = [{'id': s['id'], 'text': s['text']} for s in value['segments']]
    edits[2]['text'] = 'Corrected second.'
    result = source.save_source_review(folder, value['revision'], None, edits)
    assert [s['id'] for s in result['segments']] == [4, 5, 2, 3]
    assert result['max_segment_id'] == 5 and result['segments'][2]['text'] == 'Corrected second.'
    assert result['segments'][0]['parent_ids'] == [1]
    assert source.load_effective_transcript(folder).segments[2].words == []


@pytest.mark.parametrize('operations', [
    [{'kind': 'text', 'id': 1, 'text': 'Alpha 👩‍💻 beta.'}],
    [{'kind': 'retime', 'id': 1, 'start': .5, 'end': 2.5}],
])
def test_noop_operations_do_not_write_any_file(folder, operations, monkeypatch):
    before = files(folder)
    monkeypatch.setattr(review, 'atomic_json', lambda *a: pytest.fail('noop wrote a file'))
    assert commit(folder, operations)['revision_number'] == 0
    assert files(folder) == before


@pytest.mark.parametrize('operation', [
    {}, {'kind': 'unknown'}, {'kind': 'text', 'id': True, 'text': 'x'},
    {'kind': 'text', 'id': 1, 'text': ''}, {'kind': 'text', 'id': 1, 'text': '\ud800'},
    {'kind': 'text', 'id': 1, 'text': 'x', 'extra': 1},
    split(offset=0), split(offset=True), split(offset=1000), split(at=True), split(at=float('nan')),
    split(at=float('inf')), split(at=.5), split(at=2.5), split(identifier=99),
    {'kind': 'merge', 'ids': [1, 3]}, {'kind': 'merge', 'ids': [2, 1]},
    {'kind': 'merge', 'ids': [1, 1]}, {'kind': 'merge', 'ids': [1, 2, 3]},
    {'kind': 'retime', 'id': 1, 'start': -.1, 'end': 2.5},
    {'kind': 'retime', 'id': 1, 'start': True, 'end': 2.5},
    {'kind': 'retime', 'id': 1, 'start': float('nan'), 'end': 2.5},
    {'kind': 'retime', 'id': 1, 'start': 1, 'end': 1},
    {'kind': 'retime', 'id': 1, 'start': 1, 'end': 3.1},
    {'kind': 'retime', 'id': 2, 'start': 2, 'end': 4},
    {'kind': 'retime', 'id': 3, 'start': 6, 'end': 10.1},
])
def test_invalid_operations_are_zero_write(folder, operation):
    before = files(folder)
    with pytest.raises(review.ReviewError) as error:
        commit(folder, [operation])
    assert error.value.code == 'SOURCE_STRUCTURE_INVALID' and files(folder) == before


@pytest.mark.parametrize('field,value', [('revision', 'a'*64), ('translation_revision', 'b'*64), ('max_segment_id', 99)])
def test_three_bases_reject_conflicts_before_backup(folder, field, value):
    current = source.get_source_review(folder); current[field] = value; before = files(folder)
    with pytest.raises(review.ReviewError): commit(folder, [split()], current)
    assert files(folder) == before


def test_retired_parent_cannot_be_referred_to_again(folder):
    commit(folder, [split()]); before = files(folder)
    with pytest.raises(review.ReviewError): commit(folder, [split()])
    assert files(folder) == before


@pytest.mark.parametrize('failure', ['backup', 'history', 'active'])
def test_failed_commit_preserves_active_and_never_reuses_reserved_ids(folder, monkeypatch, failure):
    before = files(folder); original = review.atomic_json
    def fault(path, data):
        if ((failure == 'active' and path.name == source.NAME)
                or (failure == 'history' and path.parent.name == source.HISTORY)):
            raise OSError('owned injected failure')
        return original(path, data)
    with monkeypatch.context() as patch:
        if failure == 'backup': patch.setattr(source, '_preserve_outputs', lambda *a: (_ for _ in ()).throw(OSError('backup failed')))
        else: patch.setattr(review, 'atomic_json', fault)
        with pytest.raises(OSError): commit(folder, [split()])
    assert all((folder / name).read_bytes() == data for name, data in before.items())
    value = source.get_source_review(folder)
    assert value['revision_number'] == 0
    expected = 3 if failure == 'backup' else 5
    assert value['max_segment_id'] == expected
    final = commit(folder, [split()], value)
    assert [s['id'] for s in final['segments'][:2]] == [expected+1, expected+2]


def test_proposed_history_depth_failure_does_not_poison_active(folder, monkeypatch):
    monkeypatch.setattr(structure, 'MAX_HISTORY_DEPTH', 1)
    value = commit(folder, [split()])
    value = commit(folder, [{'kind': 'text', 'id': 4, 'text': 'First updated'}])
    active = (folder / source.NAME).read_bytes()
    with pytest.raises(review.ReviewError):
        commit(folder, [{'kind': 'text', 'id': 4, 'text': 'Second update'}])
    assert (folder / source.NAME).read_bytes() == active
    assert source.get_source_review(folder)['revision'] == value['revision']


@pytest.mark.parametrize('damage', ['missing_ledger', 'bad_ledger', 'missing_parent', 'history_tamper', 'active_tamper'])
def test_corrupt_structure_is_not_repaired_on_read(folder, damage):
    first = commit(folder, [split()])
    value = commit(folder, [{'kind': 'text', 'id': 4, 'text': 'Updated.'}])
    if damage == 'missing_ledger': (folder / structure.ALLOCATOR).unlink()
    elif damage == 'bad_ledger': (folder / structure.ALLOCATOR).write_text('{}')
    elif damage == 'missing_parent': (folder / source.HISTORY / (first['revision']+'.json')).unlink()
    elif damage == 'history_tamper': (folder / source.HISTORY / (value['revision']+'.json')).write_text('{}')
    else:
        active = json.loads((folder / source.NAME).read_text()); active['segments'][0]['origin_ids'] = [2]
        (folder / source.NAME).write_text(json.dumps(active))
    before = files(folder)
    with pytest.raises(review.ReviewError): source.get_source_review(folder)
    assert files(folder) == before


def test_same_window_split_keeps_real_window_and_cross_window_merge_is_rejected(folder):
    raw = json.loads((folder/'03_transcript.json').read_text())
    for index, row in enumerate(raw['segments']):
        row['source_window'] = {'index':1 if index<2 else 2, 'start':0 if index<2 else 6,
                                'end':6 if index<2 else 10, 'method':'pcm_energy_v1'}
    (folder/'03_transcript.json').write_text(json.dumps(raw))
    value = commit(folder, [split()])
    effective = source.load_effective_transcript(folder)
    assert effective.segments[0].source_window == effective.segments[1].source_window
    assert effective.segments[0].source_window.index == 1
    before = files(folder)
    with pytest.raises(review.ReviewError): commit(folder, [{'kind':'merge','ids':[2,3]}])
    assert files(folder) == before


def test_cross_speaker_merge_rejected_and_no_false_pcm_duration_for_srt(folder):
    raw = json.loads((folder/'03_transcript.json').read_text()); raw['segments'][1]['speaker']='B'
    (folder/'03_transcript.json').write_text(json.dumps(raw))
    with pytest.raises(review.ReviewError): commit(folder, [{'kind':'merge','ids':[1,2]}])
    raw['subtitle_import'] = {'sha256':'a'*64}; (folder/'01_source.wav').unlink()
    (folder/'03_transcript.json').write_text(json.dumps(raw))
    value = source.get_source_review(folder)
    assert value['edit_bound_kind']=='subtitle' and value['edit_end']==8
    final = commit(folder, [split()])
    assert final['edit_bound_kind']=='subtitle' and final['segments'][0]['timing_status']=='revised_segment_only'


def test_truncated_pcm_header_is_not_an_editable_media_extent(folder):
    audio = folder / '01_source.wav'
    audio.write_bytes(audio.read_bytes()[:-512])
    value = source.get_source_review(folder)
    assert not value['can_edit_structure'] and value['edit_bound_kind'] == 'unavailable'
    before = files(folder)
    with pytest.raises(review.ReviewError) as error:
        commit(folder, [split()])
    assert error.value.code == 'SOURCE_STRUCTURE_NOT_READY' and files(folder) == before
