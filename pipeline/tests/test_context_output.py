"""Explicit context protocols, strict grounded JSON and bounded single requests."""
import json

import pytest

from yt2zh.backends.omlx_client import OmlxError
from yt2zh.backends.omlx_translate import OmlxTranslate
from yt2zh.context_coverage import context_input
from yt2zh.providers import ServiceConfig, local_service_config
from yt2zh.schemas import Segment

SEGMENTS = [Segment(id=1, start=0, end=1, text="A neural network uses RLHF.")]
VALID = {"summary": "神经网络使用人类反馈强化学习。", "terms": [{"en": "RLHF", "zh": "人类反馈强化学习"}]}


class Client:
    provider, service_name = "lmstudio", "LM Studio"
    def __init__(self, content=None, finish="stop", failure=None):
        self.content = json.dumps(VALID, ensure_ascii=False) if content is None else content
        self.finish, self.failure, self.calls = finish, failure, []
    def chat_completions(self, messages, model, **kwargs):
        self.calls.append((messages, model, kwargs))
        if self.failure: raise self.failure
        return {"choices": [{"message": {"content": self.content}, "finish_reason": self.finish}]}


@pytest.mark.parametrize("mode,structured", [(None, False), ("prompt_json", False), ("json_schema", True)])
def test_context_output_is_explicit_and_wire_schema_is_complete(mode, structured):
    client = Client()
    backend = OmlxTranslate(model="explicit-model", client=client, context_output=mode)
    assert backend.summarize_terms(SEGMENTS) == {
        **VALID, "glossary_origin": "automatic", "context_coverage": context_input(SEGMENTS)[1]}
    assert len(client.calls) == 1
    _, model, parameters = client.calls[0]
    assert model == "explicit-model" and parameters["max_tokens"] == 2048
    assert ("response_format" in parameters) == structured
    if structured:
        spec = parameters["response_format"]
        assert spec["type"] == "json_schema" and spec["json_schema"]["strict"] is True
        schema = spec["json_schema"]["schema"]
        assert set(schema["required"]) == {"summary", "terms"} and schema["additionalProperties"] is False
        assert schema["properties"]["terms"]["maxItems"] == 20
        assert set(schema["properties"]["terms"]["items"]["required"]) == {"en", "zh"}


def test_schema_only_applies_to_context_and_preserves_explicit_budget():
    client = Client()
    backend = OmlxTranslate(client=client, context_output="json_schema", max_tokens=128)
    backend.summarize_terms(SEGMENTS)
    assert client.calls[0][2]["max_tokens"] == 128
    client.content = "1. 神经网络使用人类反馈强化学习。"
    backend.translate(SEGMENTS, VALID, 30)
    assert "response_format" not in client.calls[1][2]
    assert client.calls[1][2]["max_tokens"] == 128


@pytest.mark.parametrize("content", ["plain translated text", "```json\n" + json.dumps(VALID) + "\n```", "prefix " + json.dumps(VALID)])
def test_structured_mode_refuses_text_wrappers_without_fallback(content):
    client = Client(content=content)
    with pytest.raises(OmlxError) as failure:
        OmlxTranslate(client=client, context_output="json_schema").summarize_terms(SEGMENTS)
    assert failure.value.execution_state == "invalid_response" and len(client.calls) == 1


@pytest.mark.parametrize(("damage", "diagnostic"), [
    ("missing", "字段集合不符（实际 1 项）"), ("extra", "字段集合不符（实际 3 项）"),
    ("blank_summary", "摘要应为非空文本"), ("summary_type", "摘要应为非空文本"),
    ("huge_summary", "摘要长度超限（2049/2048）"), ("terms_type", "候选集合应为数组"),
    ("too_many", "候选数量超限（21/20）"), ("blank_term", "第 1 个候选需要两项非空文本"),
    ("term_extra", "第 1 个候选的对象结构不符"), ("term_type", "第 1 个候选需要两项非空文本"),
])
def test_invalid_context_structure_is_blocked_without_fallback(damage, diagnostic):
    data = json.loads(json.dumps(VALID))
    if damage == "missing": data.pop("summary")
    elif damage == "extra": data["private-column"] = "private-value"
    elif damage == "blank_summary": data["summary"] = "   "
    elif damage == "summary_type": data["summary"] = 1
    elif damage == "huge_summary": data["summary"] = "字" * 2049
    elif damage == "terms_type": data["terms"] = {}
    elif damage == "too_many": data["terms"] *= 21
    elif damage == "blank_term": data["terms"][0]["zh"] = "   "
    elif damage == "term_extra": data["terms"][0]["private-column"] = "private-value"
    else: data["terms"][0]["en"] = 1
    client = Client(content=json.dumps(data))
    with pytest.raises(OmlxError) as failure:
        OmlxTranslate(client=client, context_output="json_schema").summarize_terms(SEGMENTS)
    assert failure.value.execution_state == "invalid_response" and len(client.calls) == 1
    assert diagnostic in str(failure.value)
    assert "private-column" not in str(failure.value) and "private-value" not in str(failure.value)


@pytest.mark.parametrize("mode", ["prompt_json", "json_schema"])
@pytest.mark.parametrize("source,candidate,expected", [
    ("These human in the\nloop tasks matter.", "human-in-the-loop tasks", "human in the loop tasks"),
    ("These human\u2011in\u2011the\u2011loop tasks matter.", "human in the loop tasks", "human\u2011in\u2011the\u2011loop tasks"),
    ("A neural\n network uses RLHF.", "NEURAL   NETWORK", "neural network"),
])
def test_automatic_terms_map_word_breaks_back_to_real_source_without_more_requests(mode, source, candidate, expected):
    data = {"summary": "任务摘要。", "terms": [{"en": candidate, "zh": "固定译法"}]}
    client = Client(content=json.dumps(data))
    result = OmlxTranslate(client=client, context_output=mode).summarize_terms([
        Segment(id=1, start=0, end=1, text=source)])
    assert result["terms"] == [{"en": expected, "zh": "固定译法"}]
    report = result["glossary_validation"]
    assert report["origin"] == "automatic" and report["candidates"] == data["terms"]
    assert report["adjustments"] == [{"candidate_index": 0, "action": "source_spelling_normalized", "reason": "source_word_break_or_case"}]
    assert len(client.calls) == 1
    assert "逐字复制" in client.calls[0][0][0]["content"]


@pytest.mark.parametrize("source,candidate", [
    ("An asymmetry within the reward model.", "reward model asymmetry"),
    ("A nonhuman task uses RLHF.", "human"),
    ("A neural network uses RLHF.", "RL"),
    ("A neural network uses RLHF.", "reinforcement learning from human feedback"),
    ("GPT 4 is available.", "GPT-4"),
    ("A minus B is different.", "A\u2212B"),
])
def test_ungrounded_optional_candidate_is_omitted_and_preserved_for_review(source, candidate):
    data = {"summary": "摘要。", "terms": [{"en": candidate, "zh": "候选译法"}]}
    client = Client(content=json.dumps(data))
    result = OmlxTranslate(client=client, context_output="json_schema").summarize_terms([
        Segment(id=1, start=0, end=1, text=source)])
    assert result["terms"] == [] and result["summary"] == data["summary"]
    assert result["glossary_validation"]["candidates"] == data["terms"]
    assert result["glossary_validation"]["adjustments"] == [
        {"candidate_index": 0, "action": "omitted", "reason": "not_in_source"}]
    assert len(client.calls) == 1


@pytest.mark.parametrize("conflicting", [False, True])
def test_automatic_duplicate_terms_are_deduplicated_or_entire_conflict_is_omitted(conflicting):
    candidates = [{"en": "RLHF", "zh": "人类反馈强化学习"},
                  {"en": "rlhf", "zh": "另一译法" if conflicting else "人类反馈强化学习"}]
    client = Client(content=json.dumps({"summary": "摘要。", "terms": candidates}))
    result = OmlxTranslate(client=client).summarize_terms(SEGMENTS)
    assert result["terms"] == ([] if conflicting else candidates[:1])
    report = result["glossary_validation"]
    assert report["candidates"] == candidates and report["candidate_count"] == 2
    assert report["accepted_count"] == (0 if conflicting else 1)
    assert {entry["reason"] for entry in report["adjustments"]} == {
        "conflicting_translations" if conflicting else "duplicate_same_translation"}
    assert len(client.calls) == 1


@pytest.mark.parametrize("term", [
    {"en": "caller-specific preferred spelling", "zh": "固定译法"},
    {"en": "ChatGPT", "zh": "聊天机器人GPT-4"},
    {"en": "ChatGPT", "zh": "聊天机器人模型"},
    {"en": "RLV art", "zh": "强化学习价值方法（推测为术语变体）"},
])
def test_caller_fixed_terms_are_not_filtered_like_automatic_candidates(term):
    client = Client(content=f"1. {term['zh']}。")
    fixed = {"terms": [dict(term)], "glossary_origin": "manual"}
    backend = OmlxTranslate(client=client)
    assert backend.translate(SEGMENTS, fixed, 40)[0].text_zh == f"{term['zh']}。"
    assert f"{term['en']} -> {term['zh']}" in client.calls[0][0][0]["content"]
    assert "人工固定词表优先" in client.calls[0][0][0]["content"]
    assert fixed == {"terms": [term], "glossary_origin": "manual"}


def test_automatic_term_cannot_add_an_ascii_model_version_to_an_unnumbered_source_name():
    candidates = [{"en": "ChatGPT", "zh": "聊天机器人GPT-4"},
                  {"en": "RLHF", "zh": "人类反馈强化学习"}]
    client = Client(content=json.dumps({"summary": "摘要。", "terms": candidates}))
    source = [Segment(id=1, start=0, end=1, text="ChatGPT uses RLHF.")]
    result = OmlxTranslate(client=client).summarize_terms(source)
    assert result["terms"] == candidates[1:]
    report = result["glossary_validation"]
    assert report["candidate_count"] == 2 and report["accepted_count"] == 1
    assert report["candidates"] == candidates
    assert report["adjustments"] == [
        {"candidate_index": 0, "action": "omitted", "reason": "added_ascii_numeric_specificity"}]
    assert len(client.calls) == 1


@pytest.mark.parametrize("term", [
    {"en": "GPT-4", "zh": "GPT-4模型"},
    {"en": "ChatGPT", "zh": "ChatGPT四"},
])
def test_automatic_numeric_specificity_check_stays_limited_to_added_ascii_digits(term):
    client = Client(content=json.dumps({"summary": "摘要。", "terms": [term]}))
    result = OmlxTranslate(client=client).summarize_terms([
        Segment(id=1, start=0, end=1, text=f"We use {term['en']}.")])
    assert result["terms"] == [term] and "glossary_validation" not in result
    assert len(client.calls) == 1


def test_automatic_terms_omit_explicit_parenthetical_meta_but_keep_normal_uncertainty_terms():
    candidates = [
        {"en": "RLV art", "zh": "强化学习价值方法（推测为术语变体）"},
        {"en": "Alpha", "zh": "学习方法（可能指强化学习）"},
        {"en": "Beta", "zh": "学习方法 (possibly reinforcement learning)"},
        {"en": "Gamma", "zh": "解释：这是某种学习方法"},
        {"en": "Delta", "zh": "可能性理论"},
        {"en": "Epsilon", "zh": "推测性执行（分支预测）"},
    ]
    client = Client(content=json.dumps({"summary": "摘要。", "terms": candidates}))
    source = [Segment(id=1, start=0, end=1, text="RLV art, Alpha, Beta, Gamma, Delta and Epsilon.")]
    result = OmlxTranslate(client=client).summarize_terms(source)
    assert result["terms"] == candidates[4:]
    report = result["glossary_validation"]
    assert report["candidates"] == candidates and report["candidate_count"] == 6 and report["accepted_count"] == 2
    assert report["adjustments"] == [
        {"candidate_index": index, "action": "omitted", "reason": "explicit_term_meta_explanation"}
        for index in range(4)]
    assert len(client.calls) == 1


def test_automatic_mixed_case_identifiers_cannot_be_replaced_by_generic_categories():
    candidates = [
        {"en": "ChatGPT", "zh": "聊天机器人模型"},
        {"en": "OpenAI", "zh": "人工智能公司"},
        {"en": "InstructGPT", "zh": "指令微调的GPT模型"},
        {"en": "chatgpt", "zh": "聊天模型"},
        {"en": "RLHF", "zh": "人类反馈强化学习"},
        {"en": "LLM", "zh": "大语言模型"},
        {"en": "Diego", "zh": "迭戈"},
    ]
    client = Client(content=json.dumps({"summary": "摘要。", "terms": candidates}))
    source = [Segment(id=1, start=0, end=1, text="Diego uses ChatGPT, OpenAI, InstructGPT, RLHF and LLM.")]
    result = OmlxTranslate(client=client).summarize_terms(source)
    assert result["terms"] == candidates[4:]
    report = result["glossary_validation"]
    assert report["candidates"] == candidates and report["accepted_count"] == 3
    assert report["adjustments"] == [
        {"candidate_index": index, "action": "omitted", "reason": "mixed_case_identifier_not_preserved"}
        for index in range(4)]
    assert len(client.calls) == 1


@pytest.mark.parametrize("translated,preserved", [("OpenAI公司", True), ("FakeOpenAI公司", False)])
def test_automatic_mixed_case_target_keeps_a_distinct_original_identifier(translated, preserved):
    candidate = {"en": "OpenAI", "zh": translated}
    client = Client(content=json.dumps({"summary": "摘要。", "terms": [candidate]}))
    result = OmlxTranslate(client=client).summarize_terms([
        Segment(id=1, start=0, end=1, text="We use OpenAI.")])
    assert result["terms"] == ([candidate] if preserved else [])
    if not preserved:
        assert result["glossary_validation"]["adjustments"] == [
            {"candidate_index": 0, "action": "omitted", "reason": "mixed_case_identifier_not_preserved"}]
    assert len(client.calls) == 1


def test_glossary_screening_is_visible_and_original_candidates_are_saved(ctx_factory, tmp_path):
    from yt2zh.backends.base import Backends
    from yt2zh.backends.mock import MockASRBackend, MockTranslateBackend, MockTTSBackend
    from yt2zh.schemas import TranscriptArtifact
    from yt2zh.stages import translate as translate_stage

    candidates = [{"en": "RLHF", "zh": "人类反馈强化学习"}, {"en": "invented concept", "zh": "虚构概念"}]
    client = Client(content=json.dumps({"summary": "摘要。", "terms": candidates}))

    class SummaryTranslator(MockTranslateBackend):
        def summarize_terms(self, segments):
            return OmlxTranslate(client=client).summarize_terms(segments)

    ctx = ctx_factory(backends=Backends(MockASRBackend(), SummaryTranslator(), MockTTSBackend()))
    (tmp_path / "03_transcript.json").write_text(TranscriptArtifact(segments=SEGMENTS).model_dump_json())
    translate_stage.run(ctx)
    artifact = json.loads((tmp_path / "04_translation.json").read_text())
    report = artifact["terms"]["glossary_validation"]
    assert report["candidates"] == candidates and artifact["terms"]["terms"] == candidates[:1]
    warnings = [event["message"] for event in ctx_factory.events if event.get("level") == "warn"]
    assert any("2 条候选保留 1 条" in message and "未追加模型请求" in message for message in warnings)
    assert not any("invented concept" in message or "虚构概念" in message for message in warnings)
    assert len(client.calls) == 1


@pytest.mark.parametrize("state,status", [("unknown", None), ("rejected", 400)])
def test_request_failure_never_changes_context_protocol_or_retries(state, status):
    error = OmlxError("synthetic failure", status=status, execution_state=state)
    client = Client(failure=error)
    with pytest.raises(OmlxError) as failure:
        OmlxTranslate(client=client, context_output="json_schema").summarize_terms(SEGMENTS)
    assert failure.value is error and len(client.calls) == 1


@pytest.mark.parametrize("content,finish", [(json.dumps(VALID), "length"), ("<think>reasoning</think>" + json.dumps(VALID), "stop")])
def test_incomplete_or_thinking_context_still_blocks(content, finish):
    client = Client(content=content, finish=finish)
    with pytest.raises(OmlxError): OmlxTranslate(client=client, context_output="json_schema").summarize_terms(SEGMENTS)
    assert len(client.calls) == 1


@pytest.mark.parametrize("content", ['{"summary":"first","summary":"second","terms":[]}',
    '{"summary":"摘要","terms":[{"en":"RLHF","en":"neural network","zh":"神经网络"}]}',
    '{"summary":"摘要","terms":[],"terms":[]}'])
def test_duplicate_context_keys_are_invalid_response(content):
    client = Client(content=content)
    with pytest.raises(OmlxError) as failure:
        OmlxTranslate(client=client, context_output="json_schema").summarize_terms(SEGMENTS)
    assert failure.value.execution_state == "invalid_response" and len(client.calls) == 1


@pytest.mark.parametrize("role", ["asr", "rewrite", "tts"])
def test_context_protocol_cannot_be_assigned_to_another_role(role):
    raw = local_service_config().model_dump()
    raw["roles"][role]["context_output"] = "json_schema"
    with pytest.raises(ValueError): ServiceConfig.model_validate(raw)


def test_prompt_json_default_and_explicit_mode_have_same_generation_identity():
    config = local_service_config()
    config.roles["translate"].context_output = None
    default = config.role_fingerprint("translate")
    config.roles["translate"].context_output = "prompt_json"
    assert config.role_fingerprint("translate") == default


@pytest.mark.parametrize("outer_brace", ["}", ""])
def test_native_context_single_user_preserves_grounded_terms_with_normal_stop(outer_brace):
    payload = {"summary": VALID["summary"], "terms": VALID["terms"] + [{"en": "BERT", "zh": "伯特"}]}
    client = Client(json.dumps(payload, ensure_ascii=False)[:-1] + outer_brace)
    client.provider = "managed_mlx_text"
    out = OmlxTranslate(client=client).summarize_terms(SEGMENTS)
    assert out["summary"] == VALID["summary"] and out["terms"] == VALID["terms"]
    assert out["glossary_validation"]["candidate_count"] == 2
    assert out["glossary_validation"]["adjustments"][0]["reason"] == "not_in_source"
    (messages, _, arguments), = client.calls
    assert [m["role"] for m in messages] == ["user"]
    assert "【源文】" in messages[0]["content"] and SEGMENTS[0].text in messages[0]["content"]
    assert "【约束要求】" in messages[0]["content"] and "response_format" not in arguments


@pytest.mark.parametrize("content,finish", [
    ('{"summary":"摘要","terms":[{"en":"RLHF","zh":"强化学习"}]', "length"),
    ('{"summary":"摘要","terms":[{"en":"RLHF"}]', "stop"),
    ('{"summary":"摘要","terms":[{"en":"RLHF","zh":"强化学习}', "stop"),
    ('{"summary":"摘要","terms":[{"en":"RLHF","zh":"强化学习"}', "stop"),
    ('{"terms":[]', "stop"),
    ('{"summary":"原始","summary":"重复键","terms":[]', "stop"),
    ('{"summary":"摘要","terms":[]} 其他文字', "stop"),
])
def test_native_context_rejects_incomplete_values_duplicate_keys_and_truncation(content, finish):
    client = Client(content, finish=finish)
    client.provider = "managed_mlx_text"
    with pytest.raises(OmlxError):
        OmlxTranslate(client=client).summarize_terms(SEGMENTS)
    assert len(client.calls) == 1


def test_native_context_merge_uses_same_one_turn_contract():
    client = Client('{"summary":"两段合并后的上下文。","terms":[]')
    client.provider = "managed_mlx_text"
    out = OmlxTranslate(client=client).merge_context_summaries(["第一段", "第二段"])
    assert out == {"summary": "两段合并后的上下文。", "terms": []}
    (messages, _, _), = client.calls
    assert len(messages) == 1 and all(s in messages[0]["content"] for s in ["第一段", "第二段", "合并"])


def test_native_merge_rejects_terms_that_would_otherwise_be_discarded():
    client = Client(json.dumps(VALID))
    client.provider = "managed_mlx_text"
    with pytest.raises(OmlxError, match="响应结构无效"):
        OmlxTranslate(client=client).merge_context_summaries(["段落甲", "段落乙"])


def test_native_oversupply_is_grounded_and_deduplicated_before_acceptance_limit():
    valid = [{"en": f"term{i}", "zh": f"术语{i}"} for i in range(21)]
    candidates = [{"en": "absent", "zh": "缺席"}, *valid, valid[0]]
    client = Client(json.dumps({"summary": "术语汇总", "terms": candidates}))
    client.provider = "managed_mlx_text"
    report = OmlxTranslate(client=client).summarize_context_chunk(" ".join(t["en"] for t in valid))
    assert report["terms"] == valid[:20]
    audit = report["glossary_validation"]
    assert audit["candidates"] == candidates and audit["candidate_count"] == 23 and audit["accepted_count"] == 20
    assert audit["adjustments"] == [
        {"candidate_index": 0, "action": "omitted", "reason": "not_in_source"},
        {"candidate_index": 21, "action": "omitted", "reason": "automatic_term_limit"},
        {"candidate_index": 22, "action": "omitted", "reason": "duplicate_same_translation"},
    ]


@pytest.mark.parametrize("count,bad_index,provider", [
    (64, None, "managed_mlx_text"), (65, None, "managed_mlx_text"),
    (62, 60, "managed_mlx_text"), (21, None, "lmstudio"),
])
def test_native_candidate_bound_validates_every_received_item(count, bad_index, provider):
    terms = [{"en": "RLHF", "zh": "强化学习"} for _ in range(count)]
    if bad_index is not None:
        terms[bad_index]["extra"] = True
    client = Client(json.dumps({"summary": "摘要", "terms": terms}))
    client.provider = provider
    backend = OmlxTranslate(client=client)
    if count == 64:
        result = backend.summarize_terms(SEGMENTS)
        assert result["terms"] == terms[:1] and result["glossary_validation"]["candidate_count"] == count
    else:
        with pytest.raises(OmlxError, match="响应结构无效"):
            backend.summarize_terms(SEGMENTS)
    assert len(client.calls) == 1
