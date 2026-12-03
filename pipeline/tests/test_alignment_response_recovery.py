"""Synthetic durable replies exercise local recovery, with zero real model calls."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from yt2zh import forced_alignment as alignment, wavutil
from yt2zh.alignment_contracts import AlignmentEvidenceError
from yt2zh.backends.forced_aligner import KnownTextAligner, canonical_alignment_language
from yt2zh.errors import StageError
from yt2zh.providers import AlignmentBinding, ProviderProfile
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest
from yt2zh.schemas import JobOptions
from yt2zh.timing_evidence import normalized_text


class SyntheticNativeClient:
    provider = 'native_mlx'
    origin = 'native-mlx://local-alignment'
    base_url = 'http://127.0.0.1/v1'

    def validate_configuration(self):
        # This fixture never opens a model or starts a worker.
        pass


class RetainedReplyAligner:
    model = 'qwen3-forcedaligner-0.6b'
    protocol = 'managed_mlx'
    language_policy_version = 1
    wire_language = staticmethod(canonical_alignment_language)
    decode_response = KnownTextAligner.decode_response

    def __init__(self, journal):
        self.journal = journal
        self.client = SyntheticNativeClient()
        self.calls = 0
        self.legacy_invalid = True
        self.reply = {'items': [
            {'text': 'the', 'start_time': .1, 'end_time': .1},
            {'text': 'ChatGPT', 'start_time': .1, 'end_time': .8}],
            'worker_protocol': 'yt2zh_known_text_v1', 'model': self.model}

    def align(self, audio, text, language):
        event = {'role': 'alignment', 'request_key': digest([audio.name, text, language]),
                 'input_hash': digest([audio.read_bytes().hex(), text, language]),
                 'config_hash': digest(self.model)}
        attempt = self.journal({'phase': 'prepared', **event})
        self.journal({'phase': 'sent', 'attempt_id': attempt, **event})
        self.calls += 1
        self.journal({'phase': 'received', 'attempt_id': attempt, **event})
        if self.legacy_invalid:
            raise AlignmentEvidenceError('historical_zero_width_word', raw_response=deepcopy(self.reply))
        return self.decode_response(deepcopy(self.reply), text, wavutil.wav_duration(audio))


def context(tmp_path):
    options = JobOptions()
    options.services.providers.append(ProviderProfile(id='local-alignment', name='本机字幕对齐',
        dialect='openai_compatible', base_url='http://127.0.0.1/v1', discovery='disabled',
        max_upload_bytes=16 * 1024 * 1024))
    options.services.alignment = AlignmentBinding(provider_id='local-alignment',
        model_id='qwen3-forcedaligner-0.6b', protocol='managed_mlx',
        local_model_path='/synthetic/forced-aligner', local_model_sha256='a' * 64)
    journal = RequestJournal(tmp_path)
    backend, logs = RetainedReplyAligner(journal), []
    ctx = SimpleNamespace(job_dir=tmp_path, options=options, backends=SimpleNamespace(aligner=backend),
        requests=journal, is_canceled=lambda: False, emit=logs.append)
    audio = tmp_path / 'source.wav'
    wavutil.write_wav(audio, wavutil.sine(1))
    return ctx, audio, backend, logs


def run(ctx, audio, *, text='the ChatGPT', stage='transcribe'):
    return alignment.align_known_text_result(ctx, audio, text, 'en', stage=stage)


def seed_invalid(ctx, audio):
    with pytest.raises(AlignmentEvidenceError):
        run(ctx, audio)
    folder = ctx.job_dir / alignment.OBJECTS
    raw_path = next(folder.glob('response_*.json'))
    assert json.loads(raw_path.read_text())['status'] == 'received_invalid_response'
    assert RequestJournal(ctx.job_dir)._data['attempts'][-1]['state'] == 'received'
    return raw_path


def test_complete_invalid_reply_recovers_coarser_groups_without_any_new_submission(tmp_path):
    ctx, audio, backend, logs = context(tmp_path)
    raw_path = seed_invalid(ctx, audio)
    raw_before, journal_before = raw_path.read_bytes(), ctx.requests.path.read_bytes()
    backend.legacy_invalid = False
    result = run(ctx, audio)
    assert result.cache_hit and result.grouped_tokens > 0
    assert len(result.words) == 1
    assert normalized_text(result.words[0].text) == normalized_text('the ChatGPT')
    assert result.words[0].start == .1 and result.words[0].end == .8
    assert backend.calls == 1  # Only the synthetic historical attempt exists.
    assert raw_path.read_bytes() == raw_before and ctx.requests.path.read_bytes() == journal_before
    assert any('不提供独立词时' in item.get('message', '') for item in logs)
    saved = json.loads((tmp_path / alignment.OBJECTS / ('align_' + result.key + '.json')).read_text())
    assert saved['resolution_policy'] == 'touching_word_groups_v1'
    assert saved['raw_response'] == json.loads(raw_before)['raw_response']
    assert saved['grouped_tokens'] == result.grouped_tokens
    second = run(ctx, audio, stage='mux')
    assert second.cache_hit and second.words == result.words and second.grouped_tokens == result.grouped_tokens
    assert backend.calls == 1 and raw_path.read_bytes() == raw_before


@pytest.mark.parametrize('state', ['received', 'completed'])
def test_ordinary_received_reply_with_missing_object_remains_blocked(tmp_path, state):
    ctx, audio, backend, _ = context(tmp_path)
    backend.legacy_invalid = False
    backend.reply['items'] = [{'text': 'Hello', 'start_time': .1, 'end_time': .8}]
    result = run(ctx, audio, text='Hello')
    if state == 'completed':
        ctx.requests.mark_stage_completed('transcribe')
    (tmp_path / alignment.OBJECTS / ('align_' + result.key + '.json')).unlink()
    raw_path = next((tmp_path / alignment.OBJECTS).glob('response_*.json'))
    before = raw_path.read_bytes()
    with pytest.raises(RequestReplayBlocked):
        run(ctx, audio, text='Hello', stage='mux')
    assert backend.calls == 1 and raw_path.read_bytes() == before


@pytest.mark.parametrize('state', ['sent', 'unknown'])
def test_complete_raw_does_not_override_an_uncertain_journal_state(tmp_path, state):
    ctx, audio, backend, _ = context(tmp_path)
    raw_path = seed_invalid(ctx, audio)
    # A crash snapshot may contain raw bytes while transport completion is
    # unconfirmed. The durable state must win; never infer safety from JSON.
    data = json.loads(ctx.requests.path.read_text())
    data['attempts'][-1]['state'] = state
    ctx.requests.path.write_text(json.dumps(data))
    ctx.requests = RequestJournal(tmp_path)
    before = raw_path.read_bytes(), ctx.requests.path.read_bytes()
    with pytest.raises(RequestReplayBlocked):
        run(ctx, audio)
    assert backend.calls == 1
    assert (raw_path.read_bytes(), ctx.requests.path.read_bytes()) == before
    assert not list((tmp_path / alignment.OBJECTS).glob('align_*.json'))


@pytest.mark.parametrize('group_count', [0, 999, True, -1])
def test_tampered_group_count_cannot_claim_a_different_resolution(tmp_path, group_count):
    ctx, audio, backend, _ = context(tmp_path)
    raw_path = seed_invalid(ctx, audio)
    result = run(ctx, audio)
    object_path = tmp_path / alignment.OBJECTS / ('align_' + result.key + '.json')
    value = json.loads(object_path.read_text())
    assert value['grouped_tokens'] != group_count or isinstance(group_count, bool)
    value['grouped_tokens'] = group_count
    object_path.write_text(json.dumps(value))
    before = raw_path.read_bytes()
    with pytest.raises(StageError):
        run(ctx, audio)
    assert backend.calls == 1 and raw_path.read_bytes() == before


@pytest.mark.parametrize('corruption', ['schema', 'identity', 'digest'])
def test_invalid_retained_envelope_never_becomes_a_recovered_object(tmp_path, corruption):
    ctx, audio, backend, _ = context(tmp_path)
    raw_path = seed_invalid(ctx, audio)
    value = json.loads(raw_path.read_text())
    if corruption == 'schema':
        value['schema'] = 999
    elif corruption == 'identity':
        value['identity']['frames'] += 1
    else:
        value['raw_sha256'] = '0' * 64
    raw_path.write_text(json.dumps(value))
    before = raw_path.read_bytes()
    with pytest.raises(StageError):
        run(ctx, audio)
    assert backend.calls == 1 and raw_path.read_bytes() == before
    assert not list((tmp_path / alignment.OBJECTS).glob('align_*.json'))


class SpellingReplyAligner(RetainedReplyAligner):
    """Two explicit synthetic inputs, never a retry of the original request."""
    def __init__(self, journal):
        super().__init__(journal)
        self.inputs = []
        self.child_mode = 'valid'
        self.force_parent_invalid = False
        self.parent_bytes_at_child = None
        self.parent_reply = {'items': [
            {'text': 'RLHF', 'start_time': .1, 'end_time': .1},
            {'text': 'slash', 'start_time': .5, 'end_time': .8}]}

    def align(self, audio, text, language):
        event = {'role': 'alignment', 'request_key': digest([audio.name, text, language]),
                 'input_hash': digest([audio.read_bytes().hex(), text, language]),
                 'config_hash': digest(self.model)}
        attempt = self.journal({'phase': 'prepared', **event})
        self.journal({'phase': 'sent', 'attempt_id': attempt, **event})
        self.calls += 1
        self.inputs.append(text)
        if text == 'R L H F slash':
            retained = list((self.journal.path.parent / alignment.OBJECTS).glob('response_*.json'))
            assert len(retained) == 1, 'the original complete reply must be durable before the child request'
            self.parent_bytes_at_child = retained[0].read_bytes()
            assert json.loads(self.parent_bytes_at_child)['status'] == 'received_invalid_response'
            if self.child_mode == 'unknown':
                self.journal({'phase': 'unknown', 'attempt_id': attempt, **event})
                error = StageError('SYNTHETIC_LOST_RESPONSE', 'synthetic child transport outcome unknown')
                error.execution_state = 'unknown'
                raise error
            reply = {'items': [
                {'text': 'R', 'start_time': .1, 'end_time': .2},
                {'text': 'L', 'start_time': .2, 'end_time': .3},
                {'text': 'H', 'start_time': .3, 'end_time': .4},
                {'text': 'F', 'start_time': .4, 'end_time': .5},
                {'text': 'slash', 'start_time': .5, 'end_time': .8}]}
            if self.child_mode == 'invalid':
                reply['items'][0]['end_time'] = .1
        else:
            assert text == 'RLHF slash', 'an unexpected third normalization input was submitted'
            reply = deepcopy(self.parent_reply)
        self.journal({'phase': 'received', 'attempt_id': attempt, **event})
        if text == 'RLHF slash' and self.force_parent_invalid:
            raise AlignmentEvidenceError('synthetic_prior_contract_failure', raw_response=reply)
        return self.decode_response(reply, text, wavutil.wav_duration(audio))


def spelling_context(tmp_path):
    ctx, audio, _, logs = context(tmp_path)
    backend = SpellingReplyAligner(ctx.requests)
    ctx.backends.aligner = backend
    return ctx, audio, backend, logs


def test_isolated_acronym_zero_uses_one_distinct_child_after_retaining_original_raw(tmp_path):
    ctx, audio, backend, _ = spelling_context(tmp_path)
    result = run(ctx, audio, text='RLHF slash')
    assert backend.inputs == ['RLHF slash', 'R L H F slash']
    assert result.normalization_policy == 'spelled_acronyms_v1'
    assert result.alignment_text_sha256 == digest('R L H F slash')
    assert normalized_text(''.join(word.text for word in result.words)) == normalized_text('RLHF slash')
    assert all(word.end > word.start for word in result.words)
    rows = RequestJournal(tmp_path)._data['attempts']
    assert [row['state'] for row in rows] == ['received', 'received']
    assert len({row['operation_hash'] for row in rows}) == len({row['input_hash'] for row in rows}) == 2
    raw_files = list((tmp_path / alignment.OBJECTS).glob('response_*.json'))
    assert len(raw_files) == 2
    assert backend.parent_bytes_at_child in [path.read_bytes() for path in raw_files]


def test_failed_spelling_child_cannot_create_a_second_normalization_level_or_repeat_parent(tmp_path):
    ctx, audio, backend, _ = spelling_context(tmp_path)
    backend.child_mode = 'invalid'
    with pytest.raises(AlignmentEvidenceError):
        run(ctx, audio, text='RLHF slash')
    assert backend.inputs == ['RLHF slash', 'R L H F slash']
    before = {path.name: path.read_bytes() for path in (tmp_path / alignment.OBJECTS).glob('response_*.json')}
    with pytest.raises(StageError):
        run(ctx, audio, text='RLHF slash')
    assert backend.calls == 2
    assert {path.name: path.read_bytes() for path in (tmp_path / alignment.OBJECTS).glob('response_*.json')} == before


def test_unknown_spelling_child_blocks_parent_and_unrelated_inputs_without_any_new_call(tmp_path):
    ctx, audio, backend, _ = spelling_context(tmp_path)
    backend.child_mode = 'unknown'
    with pytest.raises(RequestReplayBlocked):
        run(ctx, audio, text='RLHF slash')
    assert backend.inputs == ['RLHF slash', 'R L H F slash']
    rows = RequestJournal(tmp_path)._data['attempts']
    assert [row['state'] for row in rows] == ['received', 'unknown']
    before = ctx.requests.path.read_bytes()
    for text in ['RLHF slash', 'R L H F slash', 'A different input']:
        with pytest.raises(RequestReplayBlocked):
            run(ctx, audio, text=text)
    assert backend.calls == 2 and ctx.requests.path.read_bytes() == before


@pytest.mark.parametrize('state', ['received', 'completed'])
def test_parent_resume_reuses_completed_child_cache_with_zero_additional_submissions(tmp_path, state):
    ctx, audio, backend, _ = spelling_context(tmp_path)
    first = run(ctx, audio, text='RLHF slash')
    if state == 'completed':
        ctx.requests.mark_stage_completed('transcribe')
    before = {path.name: path.read_bytes() for path in (tmp_path / alignment.OBJECTS).glob('*.json')}
    journal = ctx.requests.path.read_bytes()
    result = run(ctx, audio, text='RLHF slash', stage='mux')
    assert result.cache_hit and result.key == first.key and result.words == first.words
    assert result.normalization_policy == 'spelled_acronyms_v1'
    assert backend.inputs == ['RLHF slash', 'R L H F slash']
    assert {path.name: path.read_bytes() for path in (tmp_path / alignment.OBJECTS).glob('*.json')} == before
    assert ctx.requests.path.read_bytes() == journal


@pytest.mark.parametrize('kind', ['positive', 'partial', 'missing'])
def test_other_invalid_reply_reasons_never_trigger_acronym_child(tmp_path, kind):
    ctx, audio, backend, _ = spelling_context(tmp_path)
    if kind == 'positive':
        backend.parent_reply['items'][0]['end_time'] = .2
        backend.force_parent_invalid = True
    elif kind == 'partial':
        backend.parent_reply['items'] = backend.parent_reply['items'][:1]
    else:
        backend.parent_reply = {'model': backend.model}
    with pytest.raises(StageError):
        run(ctx, audio, text='RLHF slash')
    with pytest.raises(StageError):
        run(ctx, audio, text='RLHF slash')
    assert backend.inputs == ['RLHF slash']


def test_ordinary_received_acronym_reply_with_missing_object_does_not_trigger_child(tmp_path):
    ctx, audio, backend, _ = spelling_context(tmp_path)
    backend.parent_reply['items'][0]['end_time'] = .2
    first = run(ctx, audio, text='RLHF slash')
    (tmp_path / alignment.OBJECTS / ('align_' + first.key + '.json')).unlink()
    with pytest.raises(RequestReplayBlocked):
        run(ctx, audio, text='RLHF slash')
    assert backend.inputs == ['RLHF slash']
