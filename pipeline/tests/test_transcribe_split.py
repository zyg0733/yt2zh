"""断句逻辑单元测试：标点粗切 + max_chars 二次切分 + 词级时间戳回填。"""

import pytest

from yt2zh.backends.omlx_asr import verbose_json_to_segments
from yt2zh.schemas import Segment, Word
from yt2zh.stages.transcribe import (
    split_by_max_chars,
    split_by_punctuation,
    split_segments,
)


def _words(text: str, start: float = 0.0, step: float = 0.5) -> list[Word]:
    out = []
    t = start
    for tok in text.split():
        out.append(Word(start=t, end=t + step, text=tok))
        t += step
    return out


def test_punctuation_split_with_words():
    seg = Segment(
        id=1,
        start=0.0,
        end=4.0,
        text="Hello world. How are you? I am fine.",
        words=_words("Hello world. How are you? I am fine."),
    )
    parts = split_by_punctuation(seg)
    assert len(parts) == 3
    assert parts[0].text == "Hello world."
    assert parts[1].text == "How are you?"
    assert parts[2].text == "I am fine."
    # 词级时间戳回填：边界与词对齐
    assert parts[0].start == 0.0
    assert parts[0].end == 1.0
    assert parts[1].start == 1.0
    assert parts[2].end == seg.end


def test_punctuation_split_without_words_interpolates():
    seg = Segment(id=1, start=0.0, end=6.0, text="One two. Three four five.")
    parts = split_by_punctuation(seg)
    assert len(parts) == 2
    assert parts[0].text == "One two."
    assert parts[1].text == "Three four five."
    # 时间按字符比例插值，且首尾与段一致
    assert parts[0].start == 0.0
    assert abs(parts[-1].end - 6.0) < 0.01
    assert parts[1].start > parts[0].start


def test_no_split_when_single_sentence():
    seg = Segment(id=1, start=0.0, end=2.0, text="Just one sentence.",
                  words=_words("Just one sentence."))
    assert split_by_punctuation(seg) == [seg]


def test_max_chars_split_by_words():
    text = "aa bb cc dd ee ff gg hh"  # 23 chars
    seg = Segment(id=1, start=0.0, end=8.0, text=text, words=_words(text))
    parts = split_by_max_chars(seg, max_chars=8)
    assert len(parts) == 3
    for p in parts:
        assert len(p.text) <= 8
        assert p.words  # 词级时间戳保留
    # 时间单调且不重叠
    for a, b in zip(parts, parts[1:]):
        assert b.start >= a.end - 1e-9


def test_max_chars_split_without_words():
    text = "aa bb cc dd ee ff gg hh"
    seg = Segment(id=1, start=0.0, end=8.0, text=text)
    parts = split_by_max_chars(seg, max_chars=8)
    assert len(parts) == 3
    assert all(len(p.text) <= 8 for p in parts)
    assert abs(parts[-1].end - 8.0) < 0.01


def test_short_segment_untouched():
    seg = Segment(id=1, start=0.0, end=2.0, text="short", words=_words("short"))
    assert split_by_max_chars(seg, 20) == [seg]


def test_split_segments_renumbers_ids():
    text = "First sentence here. Second one follows. Third."
    seg = Segment(id=7, start=0.0, end=9.0, text=text, words=_words(text))
    out = split_segments([seg], max_chars=20)
    assert [s.id for s in out] == list(range(1, len(out) + 1))
    assert all(len(s.text) <= 3 * 20 for s in out)
    joined = " ".join(s.text for s in out)
    assert joined == text
    assert [s.text for s in out] == ["First sentence here.", "Second one follows.", "Third."]


def test_split_segments_combined_pipeline():
    # A complete sentence within 3x the character target stays intact.
    text = "This is a very long sentence that exceeds the limit badly. Short."
    seg = Segment(id=1, start=0.0, end=12.0, text=text, words=_words(text))
    out = split_segments([seg], max_chars=20)
    assert [part.text for part in out] == [
        "This is a very long sentence that exceeds the limit badly.", "Short."]
    assert all(len(s.text) <= 3 * 20 for s in out)
    assert [word for part in out for word in part.words] == seg.words
    assert all(part.start < part.end for part in out)
    assert all(first.end <= second.start for first, second in zip(out, out[1:]))
    assert (out[0].start, out[-1].end) == (seg.words[0].start, seg.words[-1].end)
    assert not any("ASR_TIMING_ESTIMATED" in s.quality_flags for s in out)


@pytest.mark.parametrize("nested_words", [False, True])
def test_partial_word_timing_keeps_complete_server_text(nested_words):
    words = [
        {"word": "One.", "start": 0, "end": 1},
        {"word": "missing", "start": None, "end": None},
        {"word": "Two.", "start": 2, "end": 3},
    ]
    server_segment = {"start": 0, "end": 3, "text": "One. missing Two."}
    response = {"segments": [server_segment]}
    if nested_words:
        server_segment["words"] = words
    else:
        response["words"] = words
    raw = verbose_json_to_segments(response)

    out = split_segments(raw, max_chars=12)

    assert " ".join(s.text for s in out) == "One. missing Two."
    assert out[0].start == 0 and out[-1].end == 3
    assert all(not s.words and "ASR_TIMING_ESTIMATED" in s.quality_flags for s in out)
    assert len(raw[0].words) == 2  # Input remains available for diagnostics.


@pytest.mark.parametrize("second_start", [0.5, 1.5])
def test_unusable_word_intervals_fall_back_without_losing_text(second_start):
    seg = Segment(
        id=1, start=0, end=3, text="One. Two.",
        words=[Word(start=0, end=1, text="One."),
               Word(start=second_start, end=1.5, text="Two.")],
    )

    out = split_segments([seg], max_chars=20)

    assert " ".join(s.text for s in out) == seg.text
    assert out[0].start == 0 and out[-1].end == 3
    assert all(not s.words and "ASR_TIMING_ESTIMATED" in s.quality_flags for s in out)


@pytest.mark.parametrize("text, expected", [
    ("第一句。第二句！第三句？", ["第一句。", "第二句！", "第三句？"]),
    ("他说：“好！”接着走。", ["他说：“好！”", "接着走。"]),
    ("真的吗！？是的。", ["真的吗！？", "是的。"]),
])
def test_chinese_punctuation_does_not_require_spaces(text, expected):
    original = Segment(id=1, start=3, end=9, text=text)
    parts = split_segments([original], max_chars=40)
    assert [part.text for part in parts] == expected
    assert "".join(part.text for part in parts) == original.text
    assert parts[0].start == 3 and parts[-1].end == 9
    assert all(part.start < part.end and "ASR_TIMING_ESTIMATED" in part.quality_flags for part in parts)


def test_no_space_chinese_long_sentence_keeps_every_character():
    text = "这是一段没有空格而且很长的中文说明需要在合理边界显示"
    original = Segment(id=1, start=0, end=12, text=text)
    parts = split_segments([original], max_chars=8)
    assert len(parts) > 1 and all(len(part.text) <= 8 for part in parts)
    assert "".join(part.text for part in parts) == text
    assert all(not part.words and "ASR_TIMING_ESTIMATED" in part.quality_flags for part in parts)
    assert all(a.end == b.start for a, b in zip(parts, parts[1:]))
    assert parts[0].start == 0 and parts[-1].end == 12


def test_mixed_chinese_does_not_split_latin_model_or_person_name():
    text = "今天使用OpenAI完成中文配音任务"
    parts = split_segments([Segment(id=1, start=0, end=10, text=text)], max_chars=8)
    assert "".join(part.text for part in parts) == text
    assert sum("OpenAI" in part.text for part in parts) == 1
    assert all(len(part.text) <= 8 for part in parts)


def test_complete_chinese_word_timing_preserves_source_spelling_and_true_boundaries():
    words = [Word(start=1, end=1.3, text="今天"), Word(start=1.4, end=2.0, text="晴天。"),
             Word(start=3.1, end=3.5, text="明天"), Word(start=3.6, end=4.2, text="下雨！")]
    text = "今天晴天。明天下雨！"
    parts = split_segments([Segment(id=9, start=1, end=5, text=text, words=words)], max_chars=40)
    assert [part.text for part in parts] == ["今天晴天。", "明天下雨！"]
    assert [(part.start, part.end) for part in parts] == [(1, 2.0), (3.1, 4.2)]
    assert not any("ASR_TIMING_ESTIMATED" in part.quality_flags for part in parts)
    assert [word for part in parts for word in part.words] == words


def test_single_overlong_timed_word_is_not_given_invented_inner_timestamps():
    text = "一个整体识别而没有内部词时间的中文片段"
    word = Word(start=2, end=5, text=text)
    parts = split_segments([Segment(id=1, start=2, end=5, text=text, words=[word])], max_chars=8)
    assert len(parts) == 1 and parts[0].text == text
    assert parts[0].words == [word] and (parts[0].start, parts[0].end) == (2, 5)
    assert "ASR_TIMING_ESTIMATED" not in parts[0].quality_flags


@pytest.mark.parametrize("text", [
    "Dr. Chen measured 3.14 volts. Next sentence.",
    "A. Smith worked here. Next sentence.",
    "We met in the U.S. last year. Next sentence.",
    "Use e.g. these names. Next sentence.",
])
def test_limited_english_abbreviation_and_decimal_protection(text):
    parts = split_by_punctuation(Segment(id=1, start=0, end=8, text=text))
    assert len(parts) == 2
    assert parts[1].text == "Next sentence."
    assert " ".join(part.text for part in parts) == text


def test_short_interval_not_rounded_to_empty_subtitle_cues():
    source = Segment(id=1, start=1.0001, end=1.0003, text="甲。乙。")
    parts = split_segments([source], max_chars=8)
    assert len(parts) == 1 and parts[0].text == source.text
    assert parts[0].start == source.start and parts[0].end == source.end


def test_estimated_split_keeps_precise_original_interval_edges():
    source = Segment(id=1, start=1.0004, end=1.0099, text="第一句。第二句。")
    parts = split_by_punctuation(source)
    assert len(parts) == 2 and parts[0].start == source.start and parts[-1].end == source.end
    assert all(source.start <= part.start < part.end <= source.end for part in parts)


@pytest.mark.parametrize("text", [
    "This is an old meta study, and the the numbers probably have changed, but by construction, "
    "every RLHF model will always have a big difference between human preference and results, "
    "even if the results are good, because the main objective you're optimizing for is for human preference.",
    "Claude Code is still RLHF, and it'll it would look very very different if it was purely "
    "this is a little advanced, but if it was purely RLV art, it would look very very different.",
])
@pytest.mark.parametrize("timed", [False, True])
def test_full_video_object_clause_is_not_cut_into_adjacent_translation_cues(text, timed):
    # Literal source text from the full-video 94/95 and 115/116 failures.
    # Word times below are synthetic unit fixtures, not new video alignment.
    words = _words(text, start=2) if timed else []
    end = words[-1].end if timed else 30
    source = Segment(id=9, start=2, end=end, text=text, words=words,
                     quality_flags=[] if timed else ["ASR_TIMING_ESTIMATED"])
    assert 160 < len(text) <= 480
    assert len(split_by_max_chars(source, 160)) > 1  # Direct hard limit remains.

    parts = split_segments([source], 160)

    assert len(parts) == 1 and parts[0].text == text
    assert (parts[0].start, parts[0].end) == (2, end)
    assert parts[0].words == words
    assert ("ASR_TIMING_ESTIMATED" in parts[0].quality_flags) is (not timed)


@pytest.mark.parametrize("suffix", [".", "。", "！”"])
def test_complete_sentence_at_three_times_target_keeps_all_characters(suffix):
    text = "甲" * (24 - len(suffix)) + suffix
    source = Segment(id=1, start=1, end=8, text=text)
    parts = split_segments([source], 8)
    assert len(parts) == 1 and parts[0].text == text
    assert (parts[0].start, parts[0].end) == (1, 8)
    assert not parts[0].words


@pytest.mark.parametrize("timed", [False, True])
def test_sentence_over_three_times_target_keeps_hard_word_boundary_splitting(timed):
    text = "one two three four five six seven eight nine ten."
    words = _words(text, start=1) if timed else []
    source = Segment(id=3, start=1, end=10, text=text, words=words)
    assert len(text) > 3 * 12
    parts = split_segments([source], 12)
    assert len(parts) > 1 and all(len(part.text) <= 12 for part in parts)
    assert " ".join(part.text for part in parts) == text
    assert all(part.start < part.end for part in parts)
    assert all(first.end <= second.start for first, second in zip(parts, parts[1:]))
    if timed:
        assert [word for part in parts for word in part.words] == words
        assert (parts[0].start, parts[-1].end) == (words[0].start, words[-1].end)
        assert not any("ASR_TIMING_ESTIMATED" in part.quality_flags for part in parts)
    else:
        assert (parts[0].start, parts[-1].end) == (source.start, source.end)
        assert all(not part.words and "ASR_TIMING_ESTIMATED" in part.quality_flags for part in parts)


@pytest.mark.parametrize("ending", ["", " Dr.", " 3.14"])
def test_long_tail_without_real_sentence_end_still_uses_character_target(ending):
    text = "one two three four five six seven eight nine ten" + ending
    source = Segment(id=1, start=0, end=10, text=text)
    parts = split_segments([source], 20)
    assert len(parts) > 1 and all(len(part.text) <= 20 for part in parts)
    assert " ".join(part.text for part in parts) == text
    assert all(not part.words and "ASR_TIMING_ESTIMATED" in part.quality_flags for part in parts)


def test_complete_sentence_target_never_merges_original_asr_segments_or_pause():
    first = Segment(id=8, start=1, end=3, text="A difference between human",
                    words=_words("A difference between human", start=1))
    second = Segment(id=9, start=7, end=9, text="preference and results.",
                     words=_words("preference and results.", start=7))
    parts = split_segments([first, second], 160)
    assert [part.text for part in parts] == [first.text, second.text]
    assert [(part.start, part.end) for part in parts] == [(1, 3), (7, 9)]
    assert [part.id for part in parts] == [1, 2]
    assert [word for part in parts for word in part.words] == first.words + second.words
    assert not any("ASR_TIMING_ESTIMATED" in part.quality_flags for part in parts)
