"""Conservative whole-response guard: preserve raw evidence, never trim speech."""
import pytest

from yt2zh.errors import StageError
from yt2zh.schemas import Segment, Word
from yt2zh.stages.transcribe import check_asr_text_sanity


def raw(text, duration=12):
    return [Segment(id=1, start=0, end=duration, text=text)]


@pytest.mark.parametrize('text,duration,reason', [
    ('Oh, '*4096, 11.1458125, 'character_explosion'),
    ('Oh, '*63, 11.1458125, 'contiguous_repetition'),
    ('alpha beta '*80, 12, 'contiguous_repetition'),
    ('哈哈'*80, 12, 'contiguous_repetition'),
    (' '.join(f'word{i}' for i in range(72)), 1, 'unit_rate_explosion'),
    (' '.join('a'*100+str(i) for i in range(32)), 12, 'character_explosion'),
])
def test_obvious_output_explosions_are_blocked_without_changing_text(text, duration, reason):
    values = raw(text, duration); before = [s.model_dump() for s in values]
    with pytest.raises(StageError) as failure: check_asr_text_sanity(values, duration)
    assert failure.value.code == 'ASR_TIMING_EVIDENCE_INSUFFICIENT'
    assert reason in failure.value.message
    assert [s.model_dump() for s in values] == before


def test_multiple_raw_segments_cannot_bypass_whole_window_loop_check():
    values = [Segment(id=i+1, start=i*1.5, end=(i+1)*1.5, text='oh '*16) for i in range(8)]
    with pytest.raises(StageError, match='contiguous_repetition'):
        check_asr_text_sanity(values, 12)


@pytest.mark.parametrize('text,duration', [
    ('Oh, excellent! Oh, yes. Oh, oh, I see.', 3),
    ('la la la la '*10, 12),  # A short repeated lyric is not a 128-unit loop.
    ('So. Then what comes after', 3),  # An unfinished clip is not a repetition.
    (' '.join(f'parameter{i}' for i in range(100)), 12),
    (' '.join(f'item {i}' for i in range(60)), 12),
    ('模型需要可靠的数据，并明确区分训练和推理。'*5, 12),
    ('Oh, '*4096, 45),  # Full coarse audio is not a <=12s local hypothesis.
])
def test_normal_short_repetitions_enumerations_and_sentences_are_not_rejected(text, duration):
    values = raw(text, duration); before = values[0].model_dump()
    check_asr_text_sanity(values, duration)
    assert values[0].model_dump() == before


def test_complete_real_word_timing_keeps_existing_trusted_path():
    words = [Word(start=i*.09, end=(i+1)*.09, text='oh') for i in range(128)]
    value = Segment(id=1, start=0, end=12, text=' '.join(w.text for w in words), words=words)
    check_asr_text_sanity([value], 12)


@pytest.mark.parametrize('kind', ['incomplete', 'reversed'])
def test_incomplete_or_bad_word_arrays_do_not_hide_an_untimed_loop(kind):
    value = raw('oh '*128)[0]
    value.words = [Word(start=0, end=1, text='oh')]
    if kind == 'reversed':
        value.words = [Word(start=1 if i==1 else 0, end=2, text='oh') for i in range(128)]
    with pytest.raises(StageError): check_asr_text_sanity([value], 12)


def test_empty_response_remains_empty_instead_of_becoming_a_loop_or_fake_text():
    check_asr_text_sanity([], 12)
