"""No tiny utterance or false sentence precision inside estimated ASR windows."""
import re

import pytest

from yt2zh.schemas import Segment, SourceWindow, Word
from yt2zh.stages.transcribe import group_estimated_window_segments, split_segments


def cue(identifier, start, end, text, window=None):
    return Segment(id=identifier, start=start, end=end, text=text,
                   source_window=window or SourceWindow(index=1, start=0, end=8),
                   quality_flags=["ASR_TIMING_ESTIMATED"])


def test_actual_short_window_keeps_filler_in_natural_utterance_and_preserves_text():
    original = cue(1, 0, 6.09,
        "Oh, excellent! I might be able to skip through that part quickly and get into the interactive stuff. So.")
    pieces = split_segments([original], 160)
    assert len(pieces) == 3
    grouped = group_estimated_window_segments(pieces, 160)
    assert len(grouped) == 1 and grouped[0].text == original.text
    assert grouped[0].start == original.start and grouped[0].end == original.end
    assert grouped[0].source_window == original.source_window and not grouped[0].words
    assert len(pieces) == 3 and pieces[-1].text == "So."


@pytest.mark.parametrize("boundary", ["window", "gap", "word_times", "trusted_segment", "budget", "unwindowed"])
def test_grouping_does_not_cross_evidence_or_character_boundaries(boundary):
    first, second = cue(3, 0, 1, "First."), cue(8, 1, 2, "So.")
    budget = 160
    if boundary == "window": second.source_window = SourceWindow(index=2, start=1, end=8)
    elif boundary == "gap": second.start = 1.1
    elif boundary == "word_times": second.words = [Word(start=1, end=2, text="So.")]
    elif boundary == "trusted_segment": second.quality_flags = []
    elif boundary == "budget": budget = 9
    else: first.source_window = second.source_window = None
    result = group_estimated_window_segments([first, second], budget)
    assert len(result) == 2 and [segment.id for segment in result] == [1, 2]
    assert first.id == 3 and second.id == 8


def test_grouping_keeps_all_characters_and_quality_flags_without_mutating_inputs():
    first, second = cue(1, 0, 1, "好的。"), cue(2, 1, 2, "下一步。")
    second.quality_flags.append("VOICE_REFERENCE_UNAVAILABLE")
    originals = [first.model_dump(), second.model_dump()]
    result = group_estimated_window_segments([first, second], 160)
    assert re.sub(r"\s", "", result[0].text) == first.text + second.text
    assert result[0].quality_flags == ["ASR_TIMING_ESTIMATED", "VOICE_REFERENCE_UNAVAILABLE"]
    assert [first.model_dump(), second.model_dump()] == originals


def test_grouping_keeps_long_cues_and_stops_at_budget_without_cross_window_merges():
    segments = [cue(1, 0, 1, "A" * 12), cue(2, 1, 2, "B" * 7), cue(3, 2, 3, "C" * 7)]
    result = group_estimated_window_segments(segments, 15)
    assert [segment.text for segment in result] == ["A" * 12, "B" * 7 + " " + "C" * 7]
    assert [(segment.start, segment.end) for segment in result] == [(0, 1), (1, 3)]
