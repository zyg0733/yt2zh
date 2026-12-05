from collections import Counter
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from yt2zh import wavutil
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.generation_identity import generation_fingerprint
from yt2zh.request_state import RequestJournal, digest
from yt2zh.schemas import JobOptions, Segment, SourceWindow, Word
from yt2zh.stages import transcribe


class JournalASR:
    model = 'Qwen3-ASR-1.7B-8bit'

    def __init__(self, journal, local=None, full=None):
        self.journal, self.local = journal, local
        self.full = full or (lambda seconds: [Segment(id=1, start=0, end=seconds,
            text='A complete first sentence. A complete second sentence. A complete third sentence.')])
        self.sent = []

    def transcribe(self, audio):
        data = audio.read_bytes()
        event = {'request_key': digest(data.hex()), 'role': 'asr', 'input_hash': digest(data.hex()),
                 'config_hash': digest(self.model)}
        identifier = self.journal({'phase': 'prepared', **event})
        self.journal({'phase': 'sent', 'attempt_id': identifier, **event})
        self.sent.append(audio.name)
        seconds = wavutil.wav_duration(audio)
        try:
            if audio.name == '01_source.wav':
                result = self.full(seconds)
            elif self.local is not None:
                result = self.local(audio, seconds)
            else:
                result = [Segment(id=1, start=0, end=seconds, text=f'Window {audio.stem} sentence. Next thought.')]
        except StageError as error:
            self.journal({'phase': 'unknown', 'attempt_id': identifier, **event})
            error.execution_state = 'unknown'
            raise
        self.journal({'phase': 'received', 'attempt_id': identifier, **event})
        return result


def context(tmp_path, *, seconds=30, local=None, full=None):
    source = tmp_path / '01_source.wav'
    wavutil.write_wav(source, wavutil.sine(seconds, sr=1000), 1000)
    journal = RequestJournal(tmp_path)
    backend = JournalASR(journal, local, full)
    canceled = {'value': False}
    events = []
    ctx = SimpleNamespace(job_dir=tmp_path, options=JobOptions(), requests=journal,
        request_stage='transcribe', backends=SimpleNamespace(asr=backend), emit=events.append,
        is_canceled=lambda: canceled['value'])
    return ctx, backend, canceled, events


def document(tmp_path):
    return json.loads((tmp_path / '03_transcript.json').read_text())


def test_bounded_windows_offset_all_split_children_and_resume_without_new_posts(tmp_path):
    ctx, backend, _, events = context(tmp_path)
    ctx.options.asr_max_chars = 30  # Keep two budget-separated cues inside each window.
    transcribe.run(ctx)
    result = document(tmp_path)
    windows = result['_asr_timing']['windows']
    assert len(windows) >= 3
    assert len(backend.sent) == len(windows) + 1
    assert not list((tmp_path / '03_asr_cache').glob('*.wav'))
    assert [segment['id'] for segment in result['segments']] == list(range(1, len(result['segments']) + 1))
    assert Counter(segment['source_window']['index'] for segment in result['segments']) == {row['index']: 2 for row in windows}
    for segment in result['segments']:
        window = segment['source_window']
        assert window['method'] == 'pcm_energy_v1'
        assert window['start'] <= segment['start'] < segment['end'] <= window['end']
        assert segment['words'] == [] and 'ASR_TIMING_ESTIMATED' in segment['quality_flags']
    sent = backend.sent[:]
    transcript_bytes = (tmp_path / '03_transcript.json').read_bytes()
    downstream_identity = generation_fingerprint(tmp_path, 'translate', ctx.options)
    transcribe.run(ctx)
    assert backend.sent == sent
    assert (tmp_path / '03_transcript.json').read_bytes() == transcript_bytes
    assert generation_fingerprint(tmp_path, 'translate', ctx.options) == downstream_identity
    assert 'full_response_cache_hit' not in document(tmp_path)['_asr_timing']
    assert all('cache_hit' not in row for row in document(tmp_path)['_asr_timing']['windows'])
    diagnostic = json.loads((tmp_path / '03_asr_cache/timing-summary.json').read_text())
    assert all(row['cache_hit'] for row in diagnostic['windows'])
    assert any('复用已保存的全文转写响应' in event.get('message', '') for event in events)
    assert any(event.get('stage') == 'transcribe' and event.get('total') == len(windows) for event in events)


def test_existing_complete_word_timing_is_not_retranscribed_into_windows(tmp_path):
    def timed(seconds):
        return [Segment(id=1, start=0, end=seconds, text='One. Two.', words=[
            Word(start=1, end=3, text='One.'), Word(start=10, end=12, text='Two.')])]
    ctx, backend, _, _ = context(tmp_path, full=timed)
    transcribe.run(ctx)
    assert backend.sent == ['01_source.wav']
    assert [(row['start'], row['end']) for row in document(tmp_path)['segments']] == [(1, 3), (10, 12)]
    assert all(row['source_window'] is None and not row['quality_flags'] for row in document(tmp_path)['segments'])


def test_original_service_timing_cache_replay_keeps_transcript_bytes_identical(tmp_path):
    ctx, backend, _, _ = context(tmp_path, seconds=8)
    transcribe.run(ctx)
    transcript_bytes = (tmp_path / '03_transcript.json').read_bytes()
    downstream_identity = generation_fingerprint(tmp_path, 'translate', ctx.options)
    transcribe.run(ctx)
    assert backend.sent == ['01_source.wav']
    assert (tmp_path / '03_transcript.json').read_bytes() == transcript_bytes
    assert generation_fingerprint(tmp_path, 'translate', ctx.options) == downstream_identity


def test_genuine_local_words_are_offset_without_inventing_or_dropping_words(tmp_path):
    def timed(audio, seconds):
        return [Segment(id=1, start=0, end=seconds, text='One. Two.', words=[
            Word(start=0, end=seconds / 4, text='One.'), Word(start=seconds / 2, end=3 * seconds / 4, text='Two.')])]
    ctx, _, _, _ = context(tmp_path, local=timed)
    transcribe.run(ctx)
    for row in document(tmp_path)['segments']:
        assert len(row['words']) == 1
        assert row['words'][0]['start'] == row['start'] and row['words'][0]['end'] == row['end']
        assert row['source_window']['start'] <= row['start'] < row['end'] <= row['source_window']['end']
        assert 'ASR_TIMING_ESTIMATED' not in row['quality_flags']


def test_unknown_window_is_not_reposted_and_saved_full_and_prior_windows_are_reused(tmp_path):
    def local(audio, seconds):
        if audio.stem == 'window_0002': raise StageError('NETWORK_FAILED', 'synthetic dropped reply')
        return [Segment(id=1, start=0, end=seconds, text='A window sentence.')]
    ctx, backend, _, _ = context(tmp_path, local=local)
    with pytest.raises(StageError) as failure: transcribe.run(ctx)
    assert failure.value.code == 'REQUEST_RESULT_UNKNOWN'
    sent = backend.sent[:]
    assert sent == ['01_source.wav', 'window_0001.wav', 'window_0002.wav']
    assert not (tmp_path / '03_transcript.json').exists()
    backend.journal = RequestJournal(tmp_path)
    with pytest.raises(StageError) as repeated: transcribe.run(ctx)
    assert repeated.value.code == 'REQUEST_RESULT_UNKNOWN' and backend.sent == sent
    rows = json.loads((tmp_path / 'request_attempts.json').read_text())['attempts']
    assert len(rows) == 3 and rows[-1]['state'] == 'unknown'


def test_received_full_without_cache_cannot_be_resent_by_ordinary_resume(tmp_path):
    ctx, backend, _, _ = context(tmp_path, full=lambda seconds: [])
    with pytest.raises(StageError, match='未识别'): transcribe.run(ctx)
    (tmp_path / '03_asr_cache/full.json').unlink()
    backend.journal = RequestJournal(tmp_path)
    with pytest.raises(StageError) as failure: transcribe.run(ctx)
    assert failure.value.code == 'REQUEST_RESULT_UNKNOWN' and backend.sent == ['01_source.wav']


def test_cancel_after_received_window_keeps_safe_cache_for_resume(tmp_path):
    ctx, backend, canceled, _ = context(tmp_path)
    def local(audio, seconds):
        if audio.stem == 'window_0001': canceled['value'] = True
        return [Segment(id=1, start=0, end=seconds, text='A window sentence.')]
    backend.local = local
    with pytest.raises(JobCanceledError): transcribe.run(ctx)
    assert (tmp_path / '03_asr_cache/window_0001.json').is_file()
    assert not list((tmp_path / '03_asr_cache').glob('*.wav'))
    canceled['value'] = False
    transcribe.run(ctx)
    assert backend.sent.count('01_source.wav') == backend.sent.count('window_0001.wav') == 1


def test_legal_empty_intro_is_recorded_and_not_replaced_by_fake_text(tmp_path):
    text = 'Only later actual recognized source text.'
    def local(audio, seconds):
        return [] if audio.stem == 'window_0001' else [Segment(id=1, start=0, end=seconds, text=text)]
    ctx, _, _, _ = context(tmp_path, local=local, full=lambda seconds: [Segment(id=1, start=0, end=seconds, text=text)])
    transcribe.run(ctx)
    result = document(tmp_path)
    assert result['_asr_timing']['windows'][0]['status'] == 'no_text'
    assert min(row['source_window']['index'] for row in result['segments']) == 2
    assert all(row['text'] == text for row in result['segments'])


def test_all_empty_local_responses_fail_without_fake_subtitles_and_are_cached(tmp_path):
    ctx, backend, _, _ = context(tmp_path, local=lambda audio, seconds: [])
    with pytest.raises(StageError) as failure: transcribe.run(ctx)
    assert failure.value.code == 'ASR_FAILED' and not (tmp_path / '03_transcript.json').exists()
    summary = json.loads((tmp_path / '03_asr_cache/timing-summary.json').read_text())
    assert all(row['status'] == 'no_text' for row in summary['windows'])
    sent = backend.sent[:]
    with pytest.raises(StageError): transcribe.run(ctx)
    assert backend.sent == sent


def test_malformed_pcm_fails_with_stage_error_before_any_request(tmp_path):
    ctx, backend, _, _ = context(tmp_path)
    (tmp_path / '01_source.wav').write_bytes(b'not a wave file')
    with pytest.raises(StageError) as failure: transcribe.run(ctx)
    assert failure.value.code == 'ASR_FAILED' and backend.sent == []


def test_large_coarse_omission_with_consecutive_empty_windows_is_evidence_insufficient(tmp_path):
    missing = 'zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen'
    def local(audio, seconds):
        return [] if audio.stem in ('window_0001', 'window_0002') else [Segment(id=1, start=0, end=seconds, text='Later end.')]
    ctx, _, _, _ = context(tmp_path, seconds=38, local=local,
        full=lambda seconds: [Segment(id=1, start=0, end=seconds, text=missing + '. Later end.')])
    with pytest.raises(StageError) as failure: transcribe.run(ctx)
    assert failure.value.code == 'ASR_TIMING_EVIDENCE_INSUFFICIENT'
    summary = json.loads((tmp_path / '03_asr_cache/timing-summary.json').read_text())
    assert summary['coarse_comparison']['status'].startswith('insufficient')
    assert not (tmp_path / '03_transcript.json').exists()


def test_corrupt_cached_response_is_not_silently_replaced_by_a_new_request(tmp_path):
    ctx, backend, _, _ = context(tmp_path)
    (tmp_path / '03_asr_cache').mkdir(); (tmp_path / '03_asr_cache/full.json').write_text('{}')
    with pytest.raises(StageError) as failure: transcribe.run(ctx)
    assert failure.value.code == 'ASR_CACHE_INVALID' and backend.sent == []


def test_saved_response_with_different_generation_is_not_reused_or_silently_reposted(tmp_path):
    ctx, backend, _, _ = context(tmp_path)
    transcribe.run(ctx)
    sent = backend.sent[:]
    ctx.options.asr_max_chars += 1
    with pytest.raises(StageError) as failure: transcribe.run(ctx)
    assert failure.value.code == 'REQUEST_RESULT_UNKNOWN' and backend.sent == sent


def test_saved_response_payload_digest_cannot_be_changed_into_fabricated_text(tmp_path):
    ctx, backend, _, _ = context(tmp_path)
    transcribe.run(ctx)
    sent = backend.sent[:]
    cache = tmp_path / '03_asr_cache/full.json'
    data = json.loads(cache.read_text())
    data['segments'][0]['text'] = 'Unverified replacement text.'
    cache.write_text(json.dumps(data))
    with pytest.raises(StageError) as failure: transcribe.run(ctx)
    assert failure.value.code == 'ASR_CACHE_INVALID' and backend.sent == sent


def test_received_repetition_is_cached_then_blocked_and_resume_never_posts_it_again(tmp_path):
    def loop(audio, seconds):
        # Aggregate multiple locally short raw segments before any splitting.
        return [Segment(id=i+1, start=i*seconds/8, end=(i+1)*seconds/8, text='oh '*512) for i in range(8)]
    ctx, backend, _, _ = context(tmp_path, local=loop)
    with pytest.raises(StageError) as failure: transcribe.run(ctx)
    assert failure.value.code == 'ASR_TIMING_EVIDENCE_INSUFFICIENT'
    cache = tmp_path/'03_asr_cache/window_0001.json'
    saved = json.loads(cache.read_text())
    assert len(saved['segments']) == 8
    assert sum(s['text'].casefold().count('oh') for s in saved['segments']) == 4096
    assert saved['payload_sha256'] == digest(saved['segments'])
    assert not (tmp_path/'03_transcript.json').exists()
    assert not (tmp_path/'03_asr_cache/timing-summary.json').exists()
    assert backend.sent[:2] == ['01_source.wav', 'window_0001.wav']
    assert 1 <= len(backend.sent)-2 <= 6
    assert all(name.startswith('recovery-raw_') for name in backend.sent[2:])
    cache_bytes = cache.read_bytes(); sent = backend.sent[:]
    backend.journal = RequestJournal(tmp_path)
    with pytest.raises(StageError) as repeated: transcribe.run(ctx)
    assert repeated.value.code == 'ASR_TIMING_EVIDENCE_INSUFFICIENT'
    assert backend.sent == sent and cache.read_bytes() == cache_bytes
    assert all(row['state'] == 'received' for row in backend.journal._read()['attempts'])


def test_short_full_response_guard_preserves_original_received_text_cache(tmp_path):
    ctx, backend, _, _ = context(tmp_path, seconds=11,
        full=lambda seconds: [Segment(id=1, start=0, end=seconds, text='Oh, '*4096)],
        local=lambda audio,seconds:[Segment(id=1,start=0,end=seconds,text='Oh, '*4096)])
    with pytest.raises(StageError) as failure: transcribe.run(ctx)
    assert failure.value.code == 'ASR_TIMING_EVIDENCE_INSUFFICIENT'
    cache = tmp_path/'03_asr_cache/full.json'
    raw = cache.read_bytes()
    assert len(json.loads(raw)['segments'][0]['text']) == 4*4096
    assert not (tmp_path/'03_transcript.json').exists()
    sent = backend.sent[:]
    assert sent[0] == '01_source.wav' and 1 < len(sent) <= 7
    with pytest.raises(StageError): transcribe.run(ctx)
    assert backend.sent == sent and cache.read_bytes() == raw


def test_source_mutation_after_whole_response_stops_before_window_requests(tmp_path):
    ctx, backend, _, _ = context(tmp_path)
    original = backend.full
    def mutate(seconds):
        wavutil.write_wav(tmp_path / '01_source.wav', wavutil.sine(31, sr=1000), 1000)
        return original(seconds)
    backend.full = mutate
    with pytest.raises(StageError) as failure: transcribe.run(ctx)
    assert failure.value.code == 'ASR_FAILED' and backend.sent == ['01_source.wav']
    assert not (tmp_path / '03_transcript.json').exists()


@pytest.mark.parametrize('with_words', [False, True])
def test_all_public_split_paths_preserve_source_window(with_words):
    window = SourceWindow(index=7, start=50, end=60)
    words = [Word(start=51, end=53, text='First.'), Word(start=55, end=58, text='Second.')] if with_words else []
    segment = Segment(id=1, start=50, end=60, text='First. Second.', words=words, source_window=window)
    for split in (transcribe.split_by_punctuation(segment), transcribe.split_by_max_chars(segment, 8), transcribe.split_segments([segment], 8)):
        assert all(child.source_window == window for child in split)


def test_context_audio_corroboration_keeps_timing_and_divergent_readings():
    from yt2zh.asr_consensus import proposals, apply_reading
    segment = lambda text: Segment(id=1, start=0, end=6, text=text)
    history = "Our sensors use local and direct checks. Local measurement is cheap. Direct measurement uses optics."
    before = "We now compare local indirect measurement across the region."
    after = "We now compare local and direct measurement across the region."
    entries = [{"pieces": [segment(history)]}, {"pieces": [segment(before)]}]
    full = [segment(history+" "+after)]
    edits = proposals(full, entries)[1]
    assert len(edits) == 1 and edits[0].corroborated_list
    audit = apply_reading(entries[1], edits, [segment(before)])
    result = entries[1]["pieces"][0]
    assert result.text == after and result.start == 0 and result.end == 6 and not result.words
    assert audit[0]["decision"] == "adopted_recurring_coordination"
    assert result.quality_flags == ["ASR_CONTEXT_DISAGREEMENT"]
    assert result.asr_readings[0].model_dump() == {"selected": "and direct", "alternate": "indirect"}
    grouped = transcribe.split_segments([result], 240)
    assert grouped[0].asr_readings == result.asr_readings
    # A real earlier contrast forbids a language-only override; a further
    # actual reading can still establish precise agreement on both anchors.
    history += " We also record indirect measurement for comparison."
    entries = [{"pieces": [segment(history)]}, {"pieces": [segment(before)]}]
    edits = proposals([segment(history+" "+after)], entries)[1]
    assert not edits[0].corroborated_list
    previous = entries[1]["pieces"][0]
    assert apply_reading(entries[1], edits, [previous])[0]["decision"] == "kept_window_reading"
    assert entries[1]["pieces"][0].text == before
    entries[1]["pieces"] = [previous]
    assert apply_reading(entries[1], edits, [segment(after)])[0]["decision"] == "confirmed_by_context_audio"
    assert entries[1]["pieces"][0].text == after and not entries[1]["pieces"][0].quality_flags
