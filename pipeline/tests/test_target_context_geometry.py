"""Context geometry must preserve observed words and complete cue ownership.

Synthetic placements include real gaps and explicit provenance; these tests
establish projection boundaries, not model or phonetic accuracy.
"""
from copy import deepcopy

import pytest

from yt2zh.schemas import AlignArtifact, Segment, SourceWindow, Word
from yt2zh.timing_evidence import normalized_text
from yt2zh.subtitle_context_alignment import build_plan, project_words, ContextAlignmentError

RATE = 16_000


@pytest.fixture
def context():
    first = SourceWindow(index=108, start=10.0, end=18.0)
    other = SourceWindow(index=109, start=18.0, end=24.0)
    data = [(1, "太棒了！", 10.4, 11.8, first),
            (2, "不错。", 12.0, 13.8, first),
            (3, "接着说。", 14.0, 17.6, first),
            (4, "别的窗口。", 18.2, 20.0, other)]
    segments, placements = [], []
    for identifier, text, start, end, window in data:
        start_frame, end_frame = round(start * RATE), round(end * RATE)
        segments.append(Segment(id=identifier, start=start, end=end, text=f"source {identifier}",
            text_zh=text, source_window=window, rendered_start=start, rendered_end=end,
            tts_status="generated", tts_path=f"05_audio/seg_{identifier:04}.wav", tts_duration=end - start))
        placements.append({"id": identifier, "window_index": window.index,
            "start_frame": start_frame, "end_frame": end_frame, "frames": end_frame - start_frame,
            "input_frames": end_frame - start_frame, "path": f"05_audio/seg_{identifier:04}.wav",
            "pcm_sha256": str(identifier) * 64,
            "processed_input": {"text_zh": text, "frames": end_frame - start_frame},
            "input_provenance": {"text_zh": text, "frames": end_frame - start_frame}})
    timing = {"schema": 1, "policy": "complete_pcm_per_source_window", "sample_rate": RATE,
        "capacity_frames": 26 * RATE, "window_padding_seconds": 0.25,
        "groups": [{"source_window": w.model_dump(), "start_frame": round(w.start * RATE),
                    "end_capacity": w.end, "end_capacity_frame": round(w.end * RATE),
                    "placements": deepcopy([p for p in placements if p["window_index"] == w.index])}
                   for w in (first, other)], "placements": deepcopy(placements)}
    artifact = AlignArtifact(segments=segments, duration=26.0)
    return artifact, timing


def plan_for(context):
    aligned, timing = context
    return build_plan(aligned, timing, 2, RATE, 26 * RATE)


def words():
    return tuple(Word(text=text, start=start, end=end) for text, start, end in [
        ("太", 0.2, 0.36), ("棒", 0.36, 0.60), ("了", 0.60, 0.76),
        ("不", 1.90, 2.10), ("错", 2.10, 2.30),
        ("接", 4.0, 4.2), ("着", 4.2, 4.4), ("说", 4.4, 4.6)])


def test_complete_window_plan_preserves_actual_gaps_and_member_order(context):
    aligned, timing = context
    before = aligned.model_dump(), deepcopy(timing)
    plan = plan_for(context)
    assert plan.window_index == 108
    assert plan.sample_rate == RATE
    assert (plan.start_frame, plan.end_frame) == (166_400, 281_600)
    assert [m["segment_id"] for m in plan.members] == [1, 2, 3]
    assert [(m["start_frame"], m["end_frame"]) for m in plan.members] == [
        (166_400, 188_800), (192_000, 220_800), (224_000, 281_600)]
    assert normalized_text(plan.text) == "太棒了不错接着说"
    assert (plan.end_frame - plan.start_frame) / RATE == pytest.approx(7.2)
    assert sum(m["end_frame"] - m["start_frame"] for m in plan.members) < plan.end_frame - plan.start_frame
    assert (aligned.model_dump(), timing) == before


def test_projection_only_changes_coordinate_origin_not_observed_intervals(context):
    plan = plan_for(context)
    source = words()
    before = [w.model_dump() for w in source]
    projected = project_words(plan, source)
    assert set(projected) == {1, 2, 3}
    members = {m["segment_id"]: m for m in plan.members}
    cursor = 0
    for identifier in [1, 2, 3]:
        for word in projected[identifier]:
            original = source[cursor]
            assert word.text == original.text
            assert word.start + members[identifier]["start_frame"] / RATE == pytest.approx(original.start + plan.start_frame / RATE)
            assert word.end + members[identifier]["start_frame"] / RATE == pytest.approx(original.end + plan.start_frame / RATE)
            assert word.end - word.start == pytest.approx(original.end - original.start)
            cursor += 1
    assert projected[2][0].start == pytest.approx(0.3)
    assert projected[3][0].start == pytest.approx(0.4)
    assert [w.model_dump() for w in source] == before


def test_observed_group_inside_one_cue_is_not_split_or_averaged(context):
    plan = plan_for(context)
    source = (Word(text="太棒了", start=0.2, end=0.76), *words()[3:])
    projected = project_words(plan, source)
    assert len(projected[1]) == 1
    assert projected[1][0].text == source[0].text
    assert projected[1][0].start == pytest.approx(source[0].start)
    assert projected[1][0].end == pytest.approx(source[0].end)


def test_normalized_unicode_and_punctuation_preserve_exact_provider_word(context):
    aligned, timing = context
    aligned.segments[0].text_zh = "ＡＩ，很好。"
    for placement in (timing["groups"][0]["placements"][0], timing["placements"][0]):
        placement["processed_input"]["text_zh"] = aligned.segments[0].text_zh
        placement["input_provenance"]["text_zh"] = aligned.segments[0].text_zh
    plan = plan_for(context)
    source = (Word(text="AI", start=0.2, end=0.4), Word(text="很", start=0.4, end=0.6),
              Word(text="好", start=0.6, end=0.76), *words()[3:])
    result = project_words(plan, source)
    assert result[1][0].text == "AI"
    assert normalized_text("".join(w.text for w in result[1])) == normalized_text(aligned.segments[0].text_zh)


def test_group_crossing_cue_characters_is_rejected_instead_of_split(context):
    plan = plan_for(context)
    source = (Word(text="太棒", start=0.2, end=0.60),
              Word(text="了不", start=0.60, end=2.10),
              Word(text="错", start=2.10, end=2.30),
              Word(text="接着说", start=4.0, end=4.6))
    with pytest.raises(ContextAlignmentError):
        project_words(plan, source)


@pytest.mark.parametrize("edge", ["start", "end"])
def test_even_one_frame_outside_placement_is_rejected_without_80ms_clamp(context, edge):
    plan = plan_for(context)
    source = list(words())
    if edge == "start":
        source[3] = source[3].model_copy(update={"start": 1.6 - 1 / RATE})
    else:
        source[2] = source[2].model_copy(update={"end": 1.4 + 1 / RATE})
    with pytest.raises(ContextAlignmentError):
        project_words(plan, tuple(source))


@pytest.mark.parametrize("mutation", ["missing_word", "different_word", "missing_last_cue", "zero_duration", "reversed", "overlap", "nan"])
def test_incomplete_or_invalid_word_evidence_cannot_be_projected(context, mutation):
    plan = plan_for(context)
    source = list(words())
    if mutation == "missing_word":
        source.pop(3)
    elif mutation == "different_word":
        source[3] = source[3].model_copy(update={"text": "有"})
    elif mutation == "missing_last_cue":
        source = source[:5]
    elif mutation == "zero_duration":
        source[3] = source[3].model_copy(update={"end": source[3].start})
    elif mutation == "reversed":
        source[3] = source[3].model_copy(update={"end": source[3].start - 0.1})
    elif mutation == "overlap":
        source[1] = source[1].model_copy(update={"start": 0.30})
    else:
        source[3] = source[3].model_copy(update={"start": float("nan")})
    with pytest.raises(ContextAlignmentError):
        project_words(plan, tuple(source))


@pytest.mark.parametrize("mutation", ["missing_group_placement", "missing_outer_placement", "wrong_placement_text", "frame_count_mismatch", "rendered_drift", "source_window_mismatch", "duplicate_member", "duplicate_group", "placement_overlap", "outside_window", "missing_rendered", "empty_text", "silence_fallback"])
def test_context_requires_complete_consistent_real_placement_provenance(context, mutation):
    aligned, timing = context
    if mutation == "missing_group_placement":
        timing["groups"][0]["placements"].pop(1)
    elif mutation == "missing_outer_placement":
        timing["placements"].pop(1)
    elif mutation == "wrong_placement_text":
        timing["groups"][0]["placements"][1]["processed_input"]["text_zh"] = "改变正文。"
        timing["placements"][1]["processed_input"]["text_zh"] = "改变正文。"
    elif mutation == "frame_count_mismatch":
        timing["groups"][0]["placements"][1]["frames"] += 1
        timing["placements"][1]["frames"] += 1
    elif mutation == "rendered_drift":
        aligned.segments[1].rendered_start += 1 / RATE
    elif mutation == "source_window_mismatch":
        aligned.segments[1].source_window = SourceWindow(index=108, start=10.1, end=18.0)
    elif mutation == "duplicate_member":
        aligned.segments.append(aligned.segments[1].model_copy(deep=True))
    elif mutation == "duplicate_group":
        timing["groups"].append(deepcopy(timing["groups"][0]))
    elif mutation == "placement_overlap":
        for placement in (timing["groups"][0]["placements"][1], timing["placements"][1]):
            placement["start_frame"] = 188_799
            placement["frames"] = placement["end_frame"] - placement["start_frame"]
        aligned.segments[1].rendered_start = 188_799 / RATE
    elif mutation == "outside_window":
        for placement in (timing["groups"][0]["placements"][2], timing["placements"][2]):
            placement["end_frame"] = 288_001
            placement["frames"] = placement["end_frame"] - placement["start_frame"]
        aligned.segments[2].rendered_end = 288_001 / RATE
    elif mutation == "missing_rendered":
        aligned.segments[1].rendered_end = None
    elif mutation == "empty_text":
        aligned.segments[1].text_zh = ""
    else:
        aligned.segments[1].tts_status = "silence_fallback"
    before = aligned.model_dump(), deepcopy(timing)
    with pytest.raises(ContextAlignmentError):
        plan_for(context)
    assert (aligned.model_dump(), timing) == before


def test_missing_target_is_not_replaced_by_nearby_or_next_window(context):
    aligned, timing = context
    with pytest.raises(ContextAlignmentError):
        build_plan(aligned, timing, 999, RATE, 26 * RATE)


def test_unrelated_window_changes_leave_target_plan_identical(context):
    original = plan_for(context)
    aligned, timing = context
    aligned.segments[3].text_zh = "另一个窗口已修改。"
    aligned.segments[3].rendered_start += 0.2
    timing["groups"][1]["placements"][0]["processed_input"]["text_zh"] = "另一个窗口已修改。"
    timing["groups"][1]["placements"][0]["start_frame"] += 3200
    timing["groups"][1]["placements"][0]["frames"] -= 3200
    timing["placements"][3] = deepcopy(timing["groups"][1]["placements"][0])
    assert plan_for(context) == original


@pytest.mark.parametrize("rate,total_frames", [(0, 26 * RATE), (True, 26 * RATE), (8000, 26 * RATE), (RATE, 0), (RATE, True), (RATE, 17 * RATE)])
def test_invalid_or_inconsistent_pcm_geometry_is_rejected(context, rate, total_frames):
    aligned, timing = context
    with pytest.raises(ContextAlignmentError):
        build_plan(aligned, timing, 2, rate, total_frames)
