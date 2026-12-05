"""Reviewed Chinese wins over abandoned automatic duration glossary guesses."""
import copy
import json

import pytest

from yt2zh.backends.base import AuditedDurationText, estimate_zh_syllables
from yt2zh.backends.omlx_client import OmlxError
from yt2zh.backends.omlx_translate import OmlxTranslate
from yt2zh.schemas import Segment


class RecordingClient:
    provider, service_name = "lmstudio", "LM Studio"

    def __init__(self, reply):
        self.reply, self.requests = reply, []

    def chat_completions(self, messages, model, **kwargs):
        # Record the complete arguments at the production transport boundary;
        # no request is sent to local or cloud services in these unit tests.
        self.requests.append({"messages": copy.deepcopy(messages), "model": model, **kwargs})
        return {"choices": [{"message": {"content": self.reply}, "finish_reason": "stop"}]}


def backend(reply):
    client = RecordingClient(reply)
    return OmlxTranslate(client=client, rewrite_model="synthetic-homura"), client


def automatic(terms):
    return {"terms": terms, "glossary_origin": "automatic",
            "glossary_validation": {"origin": "automatic", "version": 1}}


def test_native_prompt_projects_global_hints_to_source_and_preserves_reviewed_constraints():
    client = RecordingClient("1. 把泵转子交给 Rivet。")
    client.provider = "managed_mlx_text"
    backend = OmlxTranslate(model="index-translate-9b", client=client)
    terms = automatic([{"en":"rotor", "zh":"转子"}, {"en":"valve", "zh":"阀门"}, {"en":"motors", "zh":"电动机"}])
    terms.update(manual_terms=[{"en":"Rivet", "zh":"Rivet"}], summary="设备交接",
                 context={"prev":["Open the valve."], "next":["Reset the gauge."]})
    cue = Segment(id=4, start=0, end=2, text="Hand the pump rotor to Rivet.")
    assert backend.translate([cue], terms, 12)[0].text_zh == "把泵转子交给 Rivet。"
    prompt = client.requests[0]["messages"][0]["content"]
    assert all(x in prompt for x in (cue.text, "rotor -> 转子", "Rivet -> Rivet", "设备交接",
                                     "Open the valve.", "valve -> 阀门", "Reset the gauge.", "仅供参考", "占位符"))
    assert "电动机" not in prompt


def test_task_snapshot_separates_fixed_spelling_from_automatic_suggestions():
    from yt2zh.text_review import analyze_segment
    from yt2zh.translation_glossary import apply_manual_glossary, canonical_glossary, for_batch

    source = Segment(id=1, start=0, end=2, text="LLM and SQL work together.")
    terms = automatic([{"en": "LLM", "zh": "旧建议"}, {"en": "SQL", "zh": "结构化查询语言"}])
    fixed = [{"en": "LLM", "zh": "大型语言模型"}, {"en": "JSON", "zh": "数据交换格式"}]
    configured = apply_manual_glossary(terms, canonical_glossary(fixed))
    translated, client = backend("LLM与SQL协同工作。")
    result = translated.translate([source], for_batch(configured, [source.text]), 20)
    assert result[0].text_zh == "大型语言模型与SQL协同工作。"
    prompt = client.requests[0]["messages"][0]["content"]
    assert "- LLM -> 大型语言模型\n自动术语候选（供参考，不是固定译法）：\n- SQL -> 结构化查询语言" in prompt
    assert "旧建议" not in prompt and "JSON" not in prompt
    issues = analyze_segment(source.text, "LLM与SQL协同工作。", configured)["issues"]
    assert issues[0]["code"] == "FIXED_TERM_MISSING" and issues[0]["source_evidence"] == ["LLM"]


@pytest.mark.parametrize("en,discarded", [("RLVR", "强化学习视觉奖励"), ("XZY", "旧的自动错误译名")])
def test_reviewed_chinese_does_not_reintroduce_abandoned_automatic_translation(en,discarded):
    reply=f"采用{en}优化模型。"
    terms=automatic([{"en":en,"zh":discarded}])
    terms["summary"]=f"旧摘要仍有{discarded}，不应作为时长任务输入。"
    terms["glossary_validation"]["candidates"]=[{"en":en,"zh":discarded}]
    before=copy.deepcopy(terms)
    value,client=backend(reply)
    actual=value.rewrite_for_duration(f"We use {en} to optimize models.",f"当前采用{en}优化模型。",estimate_zh_syllables(reply),terms)
    assert actual==reply and type(actual) is str
    assert len(client.requests)==1
    body=json.dumps(client.requests[0],ensure_ascii=False)
    assert discarded not in body
    assert client.requests[0]["messages"][-1]["content"].endswith(f"当前采用{en}优化模型。")
    assert terms==before


def test_unchanged_automatic_fixed_translation_still_constrains_and_restores_reply():
    raw="采用RLVR优化模型。"
    expected="采用可验证奖励强化学习优化模型。"
    terms=automatic([{"en":"RLVR","zh":"可验证奖励强化学习"}])
    value,client=backend(raw)
    actual=value.rewrite_for_duration("Use RLVR to optimize models.","当前采用可验证奖励强化学习优化模型。",estimate_zh_syllables(expected),terms)
    assert actual==expected and isinstance(actual,AuditedDurationText)
    assert actual.audit.raw_text==raw and actual.audit.adopted_text==expected
    assert actual.audit.as_dict()["restored_terms"]==[{"en":"RLVR","alias":"RLVR","zh":"可验证奖励强化学习"}]
    assert "- RLVR -> 可验证奖励强化学习" in client.requests[0]["messages"][-1]["content"]


def test_unchanged_automatic_fixed_translation_cannot_be_omitted_by_rewriter():
    reply="采用新方法优化模型。"
    value,client=backend(reply)
    with pytest.raises(OmlxError,match="固定术语") as caught:
        value.rewrite_for_duration("Use RLVR to optimize models.","采用可验证奖励强化学习优化模型。",estimate_zh_syllables(reply),
            automatic([{"en":"RLVR","zh":"可验证奖励强化学习"}]))
    assert caught.value.execution_state=="invalid_response" and len(client.requests)==1


@pytest.mark.parametrize("marker", [None, {}, {"origin":"caller"}, {"origin":"Automatic"}])
def test_explicit_fixed_terms_remain_strict_even_when_saved_chinese_uses_ascii(marker):
    terms={"glossary_origin":"manual","terms":[{"en":"LLM","zh":"大型语言模型"}]}
    if marker is not None:terms["glossary_validation"]=marker
    value,client=backend("采用新模型优化任务。")
    with pytest.raises(OmlxError,match="固定术语") as caught:
        value.rewrite_for_duration("Use LLM for tasks.","当前采用LLM处理任务。",8,terms)
    assert caught.value.execution_state=="invalid_response" and len(client.requests)==1
    assert "- LLM -> 大型语言模型" in client.requests[0]["messages"][-1]["content"]


def test_explicit_fixed_term_spelling_is_still_restored_when_saved_text_omits_zh():
    expected="采用大型语言模型处理任务。"
    value,client=backend("采用LLM处理任务。")
    actual=value.rewrite_for_duration("Use LLM for tasks.","当前采用LLM处理任务。",estimate_zh_syllables(expected),
        {"glossary_origin":"manual","terms":[{"en":"LLM","zh":"大型语言模型"}]})
    assert actual==expected and isinstance(actual,AuditedDurationText) and len(client.requests)==1


def test_mixed_auto_glossary_keeps_adopted_term_without_reviving_removed_guess():
    raw="RLVR改善LLM。"
    expected="RLVR改善大型语言模型。"
    terms=automatic([{"en":"RLVR","zh":"强化学习视觉奖励"},{"en":"LLM","zh":"大型语言模型"}])
    value,client=backend(raw)
    actual=value.rewrite_for_duration("RLVR improves LLM.","RLVR可以改善大型语言模型。",estimate_zh_syllables(expected),terms)
    assert actual==expected and isinstance(actual,AuditedDurationText)
    body=json.dumps(client.requests[0],ensure_ascii=False)
    assert "强化学习视觉奖励" not in body and "- LLM -> 大型语言模型" in body
    assert actual.audit.as_dict()["restored_terms"]==[{"en":"LLM","alias":"LLM","zh":"大型语言模型"}]


def test_invalid_auto_terms_are_validated_before_filtering_and_before_transport():
    value,client=backend("采用RLVR。")
    with pytest.raises(OmlxError,match="术语数据无效"):
        value.rewrite_for_duration("Use RLVR.","采用RLVR。",8,automatic([{"en":"RLVR","zh":""}]))
    assert client.requests==[]


@pytest.mark.parametrize("with_adjustment", [False, True])
def test_summary_origin_survives_stage_and_review_then_never_restores_abandoned_guess(ctx_factory, with_adjustment):
    from yt2zh import review
    from yt2zh.backends.base import Backends
    from yt2zh.backends.mock import MockASRBackend, MockTranslateBackend, MockTTSBackend
    from yt2zh.schemas import TranscriptArtifact
    from yt2zh.stages import translate

    candidate = {"en": "RLVR", "zh": "自动错误译名"}
    candidates = [candidate] + ([{"en": "not present", "zh": "未采用"}] if with_adjustment else [])
    raw = json.dumps({"summary": "模型优化。", "terms": candidates}, ensure_ascii=False)
    summary_client = RecordingClient(raw)
    class SummaryTranslator(MockTranslateBackend):
        def summarize_terms(self, segments):
            return OmlxTranslate(client=summary_client).summarize_terms(segments)
    ctx = ctx_factory(backends=Backends(MockASRBackend(), SummaryTranslator(), MockTTSBackend()))
    source = Segment(id=1, start=0, end=3, text="Use RLVR to optimize models.")
    (ctx.job_dir / "03_transcript.json").write_text(TranscriptArtifact(segments=[source]).model_dump_json())
    translate.run(ctx)
    path = ctx.job_dir / "04_translation.json"
    terms = json.loads(path.read_text())["terms"]
    assert terms["glossary_origin"] == "automatic"
    assert ("glossary_validation" in terms) is with_adjustment
    assert terms["terms"] == [candidate] and summary_client.reply == raw
    assert len(summary_client.requests) == 1
    saved = "采用RLVR优化模型。"
    current = review.get_review(ctx.job_dir)
    review.save_review(ctx.job_dir, current["revision"], [{"id": 1, "text_zh": saved}])
    before = path.read_bytes()
    adopted = json.loads(before)
    rewriter, client = backend(saved)
    result = rewriter.rewrite_for_duration(source.text, adopted["segments"][0]["text_zh"],
                                           estimate_zh_syllables(saved), adopted["terms"])
    assert result == saved and type(result) is str
    assert "自动错误译名" not in json.dumps(client.requests, ensure_ascii=False)
    assert len(client.requests) == 1 and path.read_bytes() == before


@pytest.mark.parametrize("provenance", [{}, {"glossary_origin": "unknown"},
    {"glossary_validation": {}}, {"glossary_validation": {"origin": "caller"}},
    {"glossary_validation": {"origin": "Automatic"}},
    {"glossary_validation": {"origin": "automatic"}}, {"glossary_origin": "automatic"}])
def test_unattributed_or_automatic_glossary_cannot_become_manual(provenance):
    saved = "采用RLVR优化模型。"
    terms = {**provenance, "terms": [{"en": "RLVR", "zh": "已弃用旧译名"}]}
    before = copy.deepcopy(terms)
    value, client = backend(saved)
    assert value.rewrite_for_duration("Use RLVR to optimize models.", saved,
                                     estimate_zh_syllables(saved), terms) == saved
    assert "已弃用旧译名" not in json.dumps(client.requests, ensure_ascii=False)
    assert len(client.requests) == 1 and terms == before


@pytest.mark.parametrize("provenance", [{}, {"glossary_origin": "unknown"}])
def test_unknown_origin_keeps_the_spelling_current_chinese_actually_adopted(provenance):
    terms = {**provenance, "terms": [{"en": "LLM", "zh": "大型语言模型"}]}
    value, client = backend("采用LLM处理任务。")
    expected = "采用大型语言模型处理任务。"
    actual = value.rewrite_for_duration("Use LLM for tasks.", "当前采用大型语言模型处理任务。",
                                        estimate_zh_syllables(expected), terms)
    assert actual == expected and actual.audit.raw_text == "采用LLM处理任务。"
    assert len(client.requests) == 1


@pytest.mark.parametrize("origin", [None, "", "Automatic", "caller", True, 1, {}, []])
@pytest.mark.parametrize("route", ["translate", "homura", "generic_rewrite"])
def test_invalid_glossary_origin_rejected_before_any_request(origin, route):
    value, client = backend("采用中文处理任务。")
    terms = {"glossary_origin": origin, "terms": []}
    if route == "generic_rewrite":
        value.rewrite_model = None
    with pytest.raises(OmlxError, match="术语来源无效"):
        if route == "translate":
            value.translate([Segment(id=1, start=0, end=1, text="Use words.")], terms, 20)
        else:
            value.rewrite_for_duration("Use words.", "采用中文处理任务。", 8, terms)
    assert client.requests == []


def test_model_cannot_label_its_suggestion_as_manual():
    raw = json.dumps({"summary": "摘要", "terms": [], "glossary_origin": "manual"})
    client = RecordingClient(raw)
    with pytest.raises(OmlxError, match="响应结构无效"):
        OmlxTranslate(client=client).summarize_terms([Segment(id=1, start=0, end=1, text="Words.")])
    assert client.reply == raw and len(client.requests) == 1
