import copy
import math

import pytest

from yt2zh.alignment_resolution import AlignmentResolutionError, resolve_native_words


def item(text, start, end):
    return {"text": text, "start_time": start, "end_time": end}


def test_actual_observed_the_chatgpt_pattern_coarsens_without_new_boundaries():
    raw = [item("After", 3.44, 4.0), item("the", 4.16, 4.16), item("ChatGPT", 4.16, 5.04), item("Era", 5.04, 5.36)]
    before = copy.deepcopy(raw)
    words, grouped = resolve_native_words(raw, "After the ChatGPT Era", 6)
    assert [(x.text, x.start, x.end) for x in words] == [("After",3.44,4.0),("the ChatGPT",4.16,5.04),("Era",5.04,5.36)]
    assert grouped == 1 and raw == before


def test_consecutive_chinese_zeros_at_same_point_share_one_positive_anchor():
    raw = [item("我", .8, .8), item("们", .8, .8), item("可", .8, 1.12), item("以", 1.12, 1.28)]
    words, grouped = resolve_native_words(raw, "我们可以", 2)
    assert [(x.text,x.start,x.end) for x in words] == [("我们可",.8,1.12),("以",1.12,1.28)]
    assert grouped == 2


def test_trailing_zero_uses_preceding_positive_exact_endpoint():
    words, grouped = resolve_native_words([item("hello",.2,.5),item("world",.5,.5)], "hello world", 1)
    assert [(x.text,x.start,x.end) for x in words] == [("hello world",.2,.5)] and grouped == 1


def test_following_anchor_is_preferred_when_both_sides_meet():
    words, grouped = resolve_native_words([item("a",.1,.3),item("b",.3,.3),item("c",.3,.5)], "a b c", 1)
    assert [(x.text,x.start,x.end) for x in words] == [("a",.1,.3),("b c",.3,.5)] and grouped == 1


def test_same_positive_can_anchor_zero_runs_at_its_start_and_end():
    raw = [item("a",.1,.1),item("b",.1,.5),item("c",.5,.5)]
    words, grouped = resolve_native_words(raw, "a b c", 1)
    assert [(x.text,x.start,x.end) for x in words] == [("a b c",.1,.5)] and grouped == 2


def test_valid_input_and_punctuation_zero_are_unchanged():
    raw = [item("Hello",.1,.3),item(",",.3,.3),item("world",.4,.8)]
    before=copy.deepcopy(raw)
    words, grouped = resolve_native_words(raw, "Hello, world", 1)
    assert [x.model_dump() for x in words] == [{"text":x["text"],"start":x["start_time"],"end":x["end_time"]} for x in raw]
    assert grouped == 0 and raw == before


@pytest.mark.parametrize("raw,text", [
    ([item("a",.2,.2)],"a"),
    ([item("a",.2,.2),item("b",.2,.2)],"ab"),
    ([item("a",.2,.2),item("b",.3,.6)],"ab"),
    ([item("a",.1,.2),item("b",.3,.3)],"ab"),
    ([item("a",.1,.1),item("b",.2,.2),item("c",.2,.4)],"abc"),
    ([item("a",.1,.4),item("b",.3,.3),item("c",.3,.5)],"abc"),
    ([item("a",.1,.1),item("b",.1,1.01)],"ab"),
    ([item("a",-.1,-.1),item("b",0,.2)],"ab"),
    ([item("a",.1,.1),item("b",.1,.3)],"abc"),
    ([item("a",.1,.1),item("b",.1,.3)],"ac"),
    ([item("a",.1,.1),item(".",.1,.3)],"a."),
])
def test_unsupported_zero_or_invalid_evidence_is_not_repaired(raw,text):
    before=copy.deepcopy(raw)
    with pytest.raises(AlignmentResolutionError):resolve_native_words(raw,text,1)
    assert raw == before


@pytest.mark.parametrize("bad", [True,float("nan"),float("inf"),"0.1",None])
def test_non_numeric_or_nonfinite_timestamps_never_resolve(bad):
    with pytest.raises(AlignmentResolutionError):
        resolve_native_words([item("a",bad,bad),item("b",.1,.3)],"ab",1)


def test_conflicting_aliases_are_rejected_before_grouping():
    raw=[{**item("a",.1,.1),"start":.2},item("b",.1,.3)]
    with pytest.raises(AlignmentResolutionError) as caught:resolve_native_words(raw,"ab",1)
    assert caught.value.reason=="ambiguous_word_fields"


def test_group_keeps_known_unicode_and_english_literal_surface():
    words, grouped = resolve_native_words([item("ＡＩ",.1,.1),item("assistant",.1,.5)],"ＡＩ assistant",1)
    assert words[0].text=="ＡＩ assistant" and grouped==1


def test_two_independent_groups_never_expand_or_bridge_positive_intervals():
    raw=[item("the",.1,.1),item("cat",.1,.3),item("a",.8,.8),item("dog",.8,1.2)]
    words, grouped=resolve_native_words(raw,"the cat a dog",2)
    assert [(x.text,x.start,x.end) for x in words]==[("the cat",.1,.3),("a dog",.8,1.2)] and grouped==2


@pytest.mark.parametrize("language", ["en", "English", " english "])
def test_explicitly_spelled_acronym_derivation_matches_real_probe_and_is_idempotent(language):
    from yt2zh.alignment_resolution import spelled_acronym_text
    from yt2zh.timing_evidence import normalized_text
    original = "RLHF slash instruct GPT. The team I was part of basically invented post training as a concept, so."
    expected = "R L H F slash instruct G P T. The team I was part of basically invented post training as a concept, so."
    actual = spelled_acronym_text(original, language)
    assert actual == expected and normalized_text(actual) == normalized_text(original)
    assert spelled_acronym_text(actual, language) == actual


@pytest.mark.parametrize("text", ["NASA USA ALL CAPS AI LLM API GPU CPU", "ChatGPT GPT4 GPT_4", "GPT-4 X-RLHF foo/GPT", "https://GPT.local GPT.json", "GPT's GPT’s RLHF-based", "ＧＰＴ gpt rlhf", "αGPT GPTβ", "#GPT $RLHF"])
def test_unproven_words_and_mixed_identifiers_are_not_rewritten(text):
    from yt2zh.alignment_resolution import spelled_acronym_text
    assert spelled_acronym_text(text, "English") == text


@pytest.mark.parametrize("language", ["Chinese", "zh", "fr", "auto", None])
def test_spelled_acronym_is_english_only(language):
    from yt2zh.alignment_resolution import spelled_acronym_text
    assert spelled_acronym_text("RLHF GPT", language) == "RLHF GPT"


def test_spelled_acronyms_keep_punctuation_and_literal_case():
    from yt2zh.alignment_resolution import spelled_acronym_text
    assert spelled_acronym_text('“RLHF”, (GPT). GPT!', "en") == '“R L H F”, (G P T). G P T!'


def test_spelled_expansion_never_exceeds_budget_or_truncates():
    from yt2zh.alignment_resolution import spelled_acronym_text
    original = "RLHF " * 20_000
    assert len(original) == 100_000
    assert spelled_acronym_text(original, "English") == original
    with pytest.raises(AlignmentResolutionError):
        spelled_acronym_text(original + "x", "English")


def test_strict_words_rejects_exact_groups_while_default_remains_unchanged():
    raw=[item("the",.1,.1),item("team",.1,.4)]
    assert resolve_native_words(raw,"the team",1)[1]==1
    with pytest.raises(AlignmentResolutionError) as caught:
        resolve_native_words(raw,"the team",1,strict_words=True)
    assert caught.value.reason=="zero_duration_token"


def test_explicit_phrase_policy_keeps_gap_envelope_and_audits_all_raw_endpoints():
    from yt2zh.alignment_resolution import describe_resolution
    raw=[item("RLHF",.16,.16),item("slash",.8,1.2),item("instruct",1.3,1.6),item("GPT",1.76,2.32),
         item("The",2.64,2.64),item("team",3.6,3.84),item("was",4,4.2),item("great",4.3,4.8)]
    before=copy.deepcopy(raw)
    with pytest.raises(AlignmentResolutionError):resolve_native_words(raw,"RLHF slash instruct GPT. The team was great",5)
    words,count=resolve_native_words(raw,"RLHF slash instruct GPT. The team was great",5,allow_phrase_groups=True)
    assert [(x.text,x.start,x.end) for x in words]==[("RLHF slash",.16,1.2),("instruct",1.3,1.6),("GPT",1.76,2.32),
        ("The team",2.64,3.84),("was",4,4.2),("great",4.3,4.8)] and count==2
    report=describe_resolution(raw,words)
    assert report["mode"]=="mixed_word_and_phrase" and len(report["groups"])==2
    assert report["groups"][0]["kind"]=="phrase"
    assert report["groups"][0]["raw_tokens"]==[{"index":0,"text":"RLHF","start":.16,"end":.16},
        {"index":1,"text":"slash","start":.8,"end":1.2}]
    assert raw==before


def test_phrase_picks_nearest_positive_in_same_sentence_without_inventing_time():
    raw=[item("one",.1,.3),item("the",.4,.4),item("team",1.5,1.8),item("works",1.9,2.2)]
    words,count=resolve_native_words(raw,"one the team works",3,allow_phrase_groups=True)
    assert [(x.text,x.start,x.end) for x in words]==[("one the",.1,.4),("team",1.5,1.8),("works",1.9,2.2)] and count==1


@pytest.mark.parametrize("punctuation",[".","?","!","。","！","？"])
def test_phrase_never_crosses_original_sentence_boundary(punctuation):
    raw=[item("one",.1,.2),item("two",.3,.4),item("The",.8,.8),item("team",1.3,1.6)]
    # The trailing one-word sentence cannot use the next sentence's team, nor
    # reach back across the prior sentence end to a positive anchor.
    text=f"one two{punctuation} The{punctuation} team"
    with pytest.raises(AlignmentResolutionError):resolve_native_words(raw,text,2,allow_phrase_groups=True)


def test_phrase_limit_rejects_more_than_quarter_zero_tokens():
    raw=[item("the",.1,.1),item("team",.4,.8),item("works",.9,1.2)]
    with pytest.raises(AlignmentResolutionError) as caught:
        resolve_native_words(raw,"the team works",2,allow_phrase_groups=True)
    assert caught.value.reason=="phrase_zero_ratio_exceeded"


def test_phrase_limit_rejects_four_zero_tokens_even_with_many_positive_words():
    raw=[item(x,.1+i*.01,.1+i*.01) for i,x in enumerate("abcd")]
    raw += [item(chr(101+i),.5+i*.2,.6+i*.2) for i in range(12)]
    with pytest.raises(AlignmentResolutionError) as caught:
        resolve_native_words(raw," ".join(x["text"] for x in raw),4,allow_phrase_groups=True)
    assert caught.value.reason=="phrase_group_limit_exceeded"


def test_strict_valid_group_is_identical_across_coarser_policies():
    raw=[item("the",.1,.1),item("team",.1,.4),item("works",.5,.8),item("well",.9,1.2)]
    assert resolve_native_words(raw,"the team works well",2)==resolve_native_words(raw,"the team works well",2,allow_phrase_groups=True)


def test_describe_words_and_exact_groups_are_distinct_from_phrase():
    from yt2zh.alignment_resolution import describe_resolution
    positive=[item("a",.1,.2),item("b",.3,.4)]
    words,_=resolve_native_words(positive,"a b",1)
    assert describe_resolution(positive,words)=={"mode":"words","groups":[]}
    raw=[item("the",.1,.1),item("team",.1,.4)]
    words,_=resolve_native_words(raw,"the team",1)
    report=describe_resolution(raw,words)
    assert report["mode"]=="word_groups" and report["groups"][0]["kind"]=="word_group"
    assert [x["index"] for x in report["groups"][0]["raw_tokens"]]==[0,1]


def test_description_rejects_unsupported_derived_endpoints():
    from yt2zh.alignment_resolution import describe_resolution
    raw=[item("the",.1,.1),item("team",.4,.8)]
    with pytest.raises(AlignmentResolutionError):describe_resolution(raw,[{"text":"the team","start":.05,"end":.8}])


def test_actual_7_98_second_pcm_ceiling_is_projected_without_touching_audio_or_raw():
    from yt2zh.alignment_resolution import project_native_bounds,describe_resolution
    raw=[item("what",7.68,8.0),item("it",8.0,8.0)]
    before=copy.deepcopy(raw)
    projected,table=project_native_bounds(raw,7.98)
    assert projected==[item("what",7.68,7.98),item("it",7.98,7.98)]
    assert table==[{"index":0,"field":"end","raw":8.0,"projected":7.98,"reason":"quantized_endpoint_at_pcm_end"},
        {"index":1,"field":"start","raw":8.0,"projected":7.98,"reason":"quantized_endpoint_at_pcm_end"},
        {"index":1,"field":"end","raw":8.0,"projected":7.98,"reason":"quantized_endpoint_at_pcm_end"}]
    words,grouped=resolve_native_words(projected,"what it",7.98)
    assert [(x.text,x.start,x.end) for x in words]==[("what it",7.68,7.98)] and grouped==1
    assert describe_resolution(projected,words)["mode"]=="word_groups"
    with pytest.raises(AlignmentResolutionError):resolve_native_words(projected,"what it",7.98,strict_words=True)
    assert raw==before


@pytest.mark.parametrize("end",[8.08,8.16,8.001,7.999,8.000001])
def test_far_or_non_grid_endpoints_are_not_projected(end):
    from yt2zh.alignment_resolution import project_native_bounds
    with pytest.raises(AlignmentResolutionError):project_native_bounds([item("x",7.68,end)],7.98)


def test_original_overlap_and_reverse_are_not_hidden_by_projection():
    from yt2zh.alignment_resolution import project_native_bounds
    for raw in [[item("a",7.68,8.0),item("b",7.99,8.0)], [item("a",8.0,7.99)], [item("a",-.08,.08)]]:
        with pytest.raises(AlignmentResolutionError):project_native_bounds(raw,7.98)


def test_exact_grid_pcm_duration_does_not_accidentally_allow_next_grid_due_to_float():
    from yt2zh.alignment_resolution import project_native_bounds
    # 1.12 / .08 is 14.000000000000002 on ordinary binary floats.
    raw=[item("x",1.04,1.12)]
    assert project_native_bounds(raw,1.12)==(raw,[])
    with pytest.raises(AlignmentResolutionError):project_native_bounds([item("x",1.04,1.20)],1.12)


def test_aliases_project_together_and_conflicting_aliases_fail():
    from yt2zh.alignment_resolution import project_native_bounds
    raw=[{"text":"x","word":"x","start":7.68,"start_time":7.68,"end":8.0,"end_time":8.0,"confidence":.8}]
    projected,table=project_native_bounds(raw,7.98)
    assert projected[0]["end"]==projected[0]["end_time"]==7.98 and projected[0]["confidence"]==.8
    assert len(table)==1 and raw[0]["end"]==8.0
    raw[0]["end_time"]=8.08
    with pytest.raises(AlignmentResolutionError) as caught:project_native_bounds(raw,7.98)
    assert caught.value.reason=="ambiguous_word_fields"


@pytest.mark.parametrize("bad",[True,float("nan"),float("inf"),"8.0",None])
def test_projector_rejects_nonfinite_or_non_numeric_time(bad):
    from yt2zh.alignment_resolution import project_native_bounds
    with pytest.raises(AlignmentResolutionError):project_native_bounds([item("x",7.68,bad)],7.98)


def test_projector_leaves_in_bounds_values_and_metadata_unchanged():
    from yt2zh.alignment_resolution import project_native_bounds
    raw=[item("x",.1,.35)]
    projected,table=project_native_bounds(raw,1)
    assert projected==raw and projected is not raw and projected[0] is not raw[0] and table==[]
