"""翻译阶段单元测试：术语库、上下文窗口、句数对齐校验与降级。"""

import pytest

from test_omlx_backends import fake_omlx
from yt2zh.backends.base import Backends
from yt2zh.backends.mock import (
    MockASRBackend,
    MockTranslateBackend,
    MockTTSBackend,
)
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.schemas import JobOptions, Segment
from yt2zh.stages import translate as translate_stage


def _segments(n: int) -> list[Segment]:
    return [
        Segment(id=i, start=float(i * 2), end=float(i * 2 + 1), text=f"Sentence number {i}.")
        for i in range(1, n + 1)
    ]


class BatchBrokenTranslator(MockTranslateBackend):
    """批次翻译返回句数不对的坏后端；单句翻译正常。"""

    def translate(self, segments, terms, max_chars):
        if len(segments) > 1:
            return super().translate(segments[:-1], terms, max_chars)  # 少一句
        return super().translate(segments, terms, max_chars)


class AlwaysBrokenTranslator(MockTranslateBackend):
    def translate(self, segments, terms, max_chars):
        raise RuntimeError("LLM 输出损坏")


class ContextRecordingTranslator(MockTranslateBackend):
    def __init__(self):
        self.calls: list[dict] = []

    def translate(self, segments, terms, max_chars):
        self.calls.append(dict(terms.get("context", {})))
        return super().translate(segments, terms, max_chars)


def _ctx_with(ctx_factory, translator) -> object:
    backends = Backends(
        asr=MockASRBackend(), translator=translator, tts=MockTTSBackend()
    )
    return ctx_factory(backends=backends)


def test_mock_translate_fills_text_zh(ctx_factory):
    ctx = ctx_factory()
    segs = _segments(3)
    out = translate_stage.translate_segments(ctx, segs, {}, 20)
    assert len(out) == 3
    for seg in out:
        assert seg.text_zh is not None
        assert seg.text_zh.startswith("译文")
        assert len(seg.text_zh) <= 20


def test_batch_size_and_progress(ctx_factory):
    ctx = ctx_factory()
    segs = _segments(25)  # > BATCH_SIZE=10 → 3 批
    out = translate_stage.translate_segments(ctx, segs, {}, 20)
    assert len(out) == 25
    progress = [e for e in ctx_factory.events if e["type"] == "progress"]
    assert progress[-1]["done"] == 25 and progress[-1]["total"] == 25


def test_context_window_injected(ctx_factory):
    translator = ContextRecordingTranslator()
    ctx = _ctx_with(ctx_factory, translator)
    segs = _segments(25)
    translate_stage.translate_segments(ctx, segs, {}, 20)
    assert len(translator.calls) == 3  # 3 批
    # 第一批：无上文，下文 2 句
    assert translator.calls[0]["prev"] == []
    assert translator.calls[0]["next"] == [segs[10].text, segs[11].text]
    # 中间批：前后各 2 句
    assert translator.calls[1]["prev"] == [segs[8].text, segs[9].text]
    assert translator.calls[1]["next"] == [segs[20].text, segs[21].text]
    # 最后一批：无下文
    assert translator.calls[2]["next"] == []


def test_count_mismatch_falls_back_to_single(ctx_factory):
    translator = BatchBrokenTranslator()
    ctx = _ctx_with(ctx_factory, translator)
    segs = _segments(5)
    out = translate_stage.translate_segments(ctx, segs, {}, 20)
    assert len(out) == 5  # 逐句降级补全
    assert all(s.text_zh for s in out)
    warns = [e for e in ctx_factory.events if e.get("level") == "warn"]
    assert any("逐句降级" in e["message"] for e in warns)


def test_always_broken_raises_stage_error(ctx_factory):
    translator = AlwaysBrokenTranslator()
    ctx = _ctx_with(ctx_factory, translator)
    with pytest.raises(StageError) as exc:
        translate_stage.translate_segments(ctx, _segments(3), {}, 20)
    assert exc.value.code == "TRANSLATE_FAILED"


def test_rewrite_shorter_truncates():
    t = MockTranslateBackend()
    assert t.rewrite_shorter("一二三四五六七八九十", 5) == "一二三四五"
    assert t.rewrite_shorter("短", 5) == "短"
    assert t.rewrite_shorter("任意文本", 0) != ""  # 至少保留 1 字


def test_summarize_terms_deterministic():
    t = MockTranslateBackend()
    segs = _segments(3)
    a = t.summarize_terms(segs)
    b = t.summarize_terms(segs)
    assert a == b
    assert "terms" in a and "summary" in a


def test_cancel_raises(ctx_factory):
    ctx = ctx_factory(canceled=True)
    with pytest.raises(JobCanceledError):
        translate_stage.translate_segments(ctx, _segments(3), {}, 20)


def test_translate_run_stage_writes_artifact(ctx_factory, tmp_path):
    ctx = ctx_factory(options=JobOptions(mock=True, max_chars_per_line=20))
    segs = _segments(4)
    from yt2zh.schemas import TranscriptArtifact

    (tmp_path / "03_transcript.json").write_text(
        TranscriptArtifact(segments=segs).model_dump_json(), encoding="utf-8"
    )
    result = translate_stage.run(ctx)
    assert "04_translation.json" in result.artifacts
    import json

    data = json.loads((tmp_path / "04_translation.json").read_text(encoding="utf-8"))
    assert data["terms"]["terms"]  # 术语库落盘
    assert len(data["segments"]) == 4
    assert all(s["text_zh"] for s in data["segments"])


def test_backend_cancellation_is_not_retried(ctx_factory):
    class CanceledTranslator(MockTranslateBackend):
        calls = 0
        def translate(self, *args):
            self.calls += 1
            raise JobCanceledError()

    translator = CanceledTranslator()
    with pytest.raises(JobCanceledError):
        translate_stage.translate_segments(_ctx_with(ctx_factory, translator), _segments(3), {}, 20)
    assert translator.calls == 1


@pytest.mark.parametrize("backend_fails", [False, True])
def test_cancel_during_backend_call_stops_without_fallback(ctx_factory, backend_fails):
    canceled = False
    class CancelDuringCall(MockTranslateBackend):
        calls = 0
        def translate(self, *args):
            nonlocal canceled
            self.calls += 1
            canceled = True
            if backend_fails:
                raise RuntimeError("connection closed after cancellation")
            return super().translate(*args)

    translator = CancelDuringCall()
    ctx = _ctx_with(ctx_factory, translator)
    ctx.is_canceled = lambda: canceled
    with pytest.raises(JobCanceledError):
        translate_stage.translate_segments(ctx, _segments(3), {}, 20)
    assert translator.calls == 1
    assert not any(event["type"] == "progress" for event in ctx_factory.events)


def test_single_fallback_uses_position_for_nonconsecutive_ids(ctx_factory):
    class RecordingFallback(BatchBrokenTranslator):
        calls = []
        def translate(self, segments, terms, max_chars):
            if len(segments) == 1:
                self.calls.append((segments[0].id, terms["context"]))
            return super().translate(segments, terms, max_chars)

    segments = _segments(3)
    for seg, identity in zip(segments, [10, 30, 90]):
        seg.id = identity
    translator = RecordingFallback()
    translate_stage.translate_segments(_ctx_with(ctx_factory, translator), segments, {}, 20)
    assert translator.calls[0][1] == {"prev": [], "next": [s.text for s in segments[1:]]}
    assert translator.calls[1][1] == {"prev": [segments[0].text], "next": [segments[2].text]}


@pytest.mark.parametrize("field,value", [("id", 999), ("start", 99.0), ("end", 100.0), ("text", "wrong source")])
def test_translation_cannot_change_segment_identity(ctx_factory, field, value):
    class CorruptTranslator(MockTranslateBackend):
        def translate(self, segments, terms, max_chars):
            result = super().translate(segments, terms, max_chars)
            setattr(result[0], field, value)
            return result

    with pytest.raises(StageError) as exc:
        translate_stage.translate_segments(_ctx_with(ctx_factory, CorruptTranslator()), _segments(2), {}, 20)
    assert exc.value.code == "TRANSLATE_FAILED"


def test_mutating_backend_does_not_change_source_segments(ctx_factory):
    class MutatingBatch(MockTranslateBackend):
        def translate(self, segments, terms, max_chars):
            if len(segments) > 1:
                segments[0].id = 999
            return super().translate(segments, terms, max_chars)

    segments = _segments(3)
    result = translate_stage.translate_segments(_ctx_with(ctx_factory, MutatingBatch()), segments, {}, 20)
    assert [s.id for s in segments] == [1, 2, 3]
    assert [s.id for s in result] == [1, 2, 3]


def test_whitespace_translation_is_rejected(ctx_factory):
    class EmptyTranslator(MockTranslateBackend):
        def translate(self, segments, terms, max_chars):
            result = super().translate(segments, terms, max_chars)
            for seg in result:
                seg.text_zh = " \n\t "
            return result

    with pytest.raises(StageError) as exc:
        translate_stage.translate_segments(_ctx_with(ctx_factory, EmptyTranslator()), _segments(2), {}, 20)
    assert exc.value.code == "TRANSLATE_FAILED"


class RecordingChatClient:
    """纯内存协议替身；不创建 socket 或调用真实模型。"""

    def __init__(self, text, finish_reason="stop"):
        self.text = text
        self.finish_reason = finish_reason
        self.calls = []

    def chat_completions(self, messages, model, **kwargs):
        self.calls.append((messages, model, kwargs))
        return {"choices": [{"message": {"content": self.text}, "finish_reason": self.finish_reason}]}


def test_index_translate_keeps_constraints_and_disables_thinking():
    from yt2zh.backends.omlx_translate import OmlxTranslate

    client = RecordingChatClient("1. 神经网络会学习。\n2. 然后处理数据。")
    translator = OmlxTranslate(model="Index-Translate-9B-oQ4", client=client)
    segments = _segments(2)
    terms = {"summary": "学习机制", "terms": [{"en": "neural network", "zh": "神经网络"}],
             "context": {"prev": ["Earlier source."], "next": ["Later source."]}}
    output = translator.translate(segments, terms, 5)
    messages, model, options = client.calls[0]
    assert model == "Index-Translate-9B-oQ4"
    assert options["temperature"] == 0
    assert options["chat_template_kwargs"] == {"enable_thinking": False}
    assert "neural network -> 神经网络" in messages[0]["content"]
    assert all(value in messages[0]["content"] for value in ("学习机制", "Earlier source.", "Later source.", "占位符"))
    assert output[0].text_zh == "神经网络会学习。"  # max_chars 不允许静默截断语义
    assert segments[0].text_zh is None


@pytest.mark.parametrize("numbered", [False, True])
def test_translation_length_is_advisory_and_keeps_complete_long_output(numbered):
    from yt2zh.backends.omlx_translate import OmlxTranslate

    source_text = ("The system did not reject 17 of the 23 requests in 2026, and if the network was unavailable "
                   "it preserved the original result instead of uploading it.")
    full_translation = "2026年，系统并未拒绝23个请求中的17个；如果网络不可用，它会保留原有结果，而不会上传该结果。"
    source = Segment(id=9, start=1.5, end=8.0, text=source_text)
    client = RecordingChatClient(("1. " if numbered else "") + full_translation)
    translator = OmlxTranslate(model="Index-Translate-9B-oQ4", client=client)
    output = translator.translate([source], {"terms": [{"en": "requests", "zh": "请求"}]}, 20)
    assert len(full_translation) > 20 and output[0].text_zh == full_translation
    assert (output[0].id, output[0].start, output[0].end, output[0].text) == (9, 1.5, 8.0, source_text)
    assert source.text_zh is None and len(client.calls) == 1
    messages, _, options = client.calls[0]
    prompt = messages[0]["content"]
    assert all(value in prompt for value in (
        "参考每句20字", "超过参考值时保留完整含义", "初译不设必须达成的字数目标",
        "禁止跨编号迁移内容", "requests -> 请求",
    ))
    assert len(messages) == 1 and messages[0]['role'] == 'user'
    assert prompt.split('【源文】\n', 1)[1].split('\n\n【约束要求】', 1)[0] == '1. ' + source_text
    assert options["max_tokens"] == 4096


def test_translation_prompt_preserves_identifiers_negation_scope_and_technical_qualifiers():
    from yt2zh.backends.omlx_translate import OmlxTranslate

    source_text = "OpenAI does not just optimize log error rates in ChatGPT and InstructGPT."
    translated = "OpenAI在ChatGPT和InstructGPT中，不只是优化对数错误率。"
    client = RecordingChatClient("1. " + translated)
    source = Segment(id=174, start=10, end=15, text=source_text)
    output = OmlxTranslate(client=client).translate([source], {}, 20)
    assert output[0].text_zh == translated and output[0].text == source_text
    assert output[0].id == source.id and source.text_zh is None and len(client.calls) == 1
    prompt = client.calls[0][0][0]["content"]
    assert all(value in prompt for value in (
        "保留原始拼写与大小写", "技术修饰、动作、属性和程度须具体", "部分或递进否定",
        "不仅/不只", "log", "对数",
    ))
    assert client.calls[0][0][-1]["content"] == "1. " + source_text


@pytest.mark.parametrize("result", [
    "<think>reasoning</think>\n1. 译文内容。",
    "以下是翻译：\n1. 译文内容。", "2. 译文内容。", "1. 解释：此句表示学习。",
    "1. 译文内容。\n3. 第二句译文。", "1. 译文内容。\n1. 第二句译文。",
])
def test_index_translation_rejects_thinking_explanation_or_wrong_numbering(result):
    from yt2zh.backends.omlx_translate import OmlxTranslate
    from yt2zh.backends.omlx_client import OmlxError

    translator = OmlxTranslate(model="Index-Translate-9B-oQ4", client=RecordingChatClient(result))
    with pytest.raises((OmlxError, ValueError)):
        translator.translate(_segments(2 if result.count("\n") and result.startswith("1.") else 1), {}, 20)


def test_duration_uses_saved_chinese_glossary_and_separate_budget():
    from yt2zh.backends.omlx_translate import OmlxTranslate

    client = RecordingChatClient("神经网络学习。")
    translator = OmlxTranslate(model="Index-Homura-9B-oQ4", rewrite_model="Index-Homura-9B-oQ4", temperature=0.3, client=client)
    assert translator.supports_duration_rewrite
    assert translator.rewrite_for_duration("The neural network learns.", "神经网络能够通过训练来学习。", 6,
        {"summary": "机器学习", "terms": [{"en": "neural network", "zh": "神经网络"}]}) == "神经网络学习。"
    messages, model, options = client.calls[0]
    assert model == "Index-Homura-9B-oQ4"
    assert options["temperature"] == 0.3
    assert options["chat_template_kwargs"] == {"enable_thinking": False}
    assert options["max_tokens"] == 4096 and options["max_tokens"] != 6
    assert len(messages) == 1 and messages[0]["role"] == "user"
    prompt = messages[0]["content"]
    assert all(value in prompt for value in (
        "请将以下文本翻译为中文，译文严格控制在 6 个音节。",
        "请严格遵循以下术语对应关系进行翻译：", "neural network -> 神经网络",
        "直接输出翻译结果，不要进行任何解释。",
    ))
    assert prompt.endswith("\n\n神经网络能够通过训练来学习。")
    assert prompt.count("神经网络能够通过训练来学习。") == 1
    assert "The neural network learns." not in prompt and "机器学习" not in prompt
    assert "保留原意" not in prompt  # The provider receives its minimal official task.


@pytest.mark.parametrize("units,accepted", [(38, False), (39, True), (59, True), (60, False)])
def test_duration_rewrite_keeps_existing_49_unit_validation_boundaries(units, accepted):
    from yt2zh.backends.omlx_client import OmlxError
    from yt2zh.backends.omlx_translate import OmlxTranslate

    result = "甲" * units
    client = RecordingChatClient(result)
    backend = OmlxTranslate(client=client, rewrite_model="synthetic-rewrite")
    if accepted:
        assert backend.rewrite_for_duration("A complete source.", "乙" * 70, 49, {}) == result
    else:
        with pytest.raises(OmlxError, match="音节预算") as failure:
            backend.rewrite_for_duration("A complete source.", "乙" * 70, 49, {})
        assert failure.value.execution_state == "invalid_response"
    assert len(client.calls) == 1


def test_duration_prompt_does_not_apply_unrelated_global_terms_or_mutate_them():
    from copy import deepcopy
    from yt2zh.backends.omlx_translate import OmlxTranslate

    source = "That is the state of AI. I can blitz through the what is RHF part."
    saved = "这就是目前 AI 的真实状态。关于 RLHF 是什么，我可以快速带过。"
    terms = {"summary": "关于模型训练的讨论", "terms": [
        {"en": "RLHF", "zh": "强化学习结合人类反馈"},
        {"en": "ai", "zh": "AI"},
        {"en": "GPT-4", "zh": "生成式预训练模型 4"},
    ]}
    before = deepcopy(terms)
    client = RecordingChatClient("AI现状如此。RLHF部分可快速带过。")
    result = OmlxTranslate(client=client, rewrite_model="synthetic-rewrite").rewrite_for_duration(
        source, saved, 15, terms)
    assert result == "AI现状如此。RLHF部分可快速带过。" and len(client.calls) == 1
    prompt = client.calls[0][0][0]["content"]
    assert source not in prompt and prompt.endswith("\n\n" + saved) and "- ai -> AI" in prompt
    assert prompt.count(saved) == 1 and terms["summary"] not in prompt
    assert "- RLHF ->" not in prompt and "强化学习结合人类反馈" not in prompt
    assert "- GPT-4 ->" not in prompt and "生成式预训练模型 4" not in prompt
    assert 'RLHF:RLHF' in prompt and 'RHF:RHF' not in prompt
    assert terms == before


@pytest.mark.parametrize("result,accepted", [("应采用强化学习。", True), ("应采用其他方法。", False)])
def test_duration_rewrite_keeps_source_matched_fixed_terms_mandatory(result, accepted):
    from yt2zh.backends.omlx_client import OmlxError
    from yt2zh.backends.omlx_translate import OmlxTranslate

    terms = {"terms": [{"en": "rlhf", "zh": "强化学习"}, {"en": "GPT-4", "zh": "无关固定译法"}]}
    client = RecordingChatClient(result)
    backend = OmlxTranslate(client=client, rewrite_model="synthetic-rewrite")
    if accepted:
        assert backend.rewrite_for_duration("RLHF is used.", "我们应该采用强化学习的方法。", 7, terms) == result
    else:
        with pytest.raises(OmlxError, match="遗漏固定术语") as failure:
            backend.rewrite_for_duration("RLHF is used.", "我们应该采用强化学习的方法。", 7, terms)
        assert failure.value.execution_state == "invalid_response"
    assert len(client.calls) == 1
    prompt = client.calls[0][0][0]["content"]
    assert "- rlhf -> 强化学习" in prompt and "- GPT-4 ->" not in prompt


def test_duration_prompt_filter_does_not_hide_invalid_unrelated_glossary():
    from yt2zh.backends.omlx_client import OmlxError
    from yt2zh.backends.omlx_translate import OmlxTranslate

    client = RecordingChatClient("有效中文句子。")
    backend = OmlxTranslate(client=client, rewrite_model="synthetic-rewrite")
    with pytest.raises(OmlxError, match="术语数据无效"):
        backend.rewrite_for_duration("A source without the term.", "当前保存的完整中文句子。", 6,
                                     {"terms": [{"en": "unrelated", "zh": ""}]})
    assert client.calls == []


@pytest.mark.parametrize("result", [
    "", " \t ", "<think>thinking</think>神经网络学习。", "解释：神经网络会学习。",
    "音节数：6", "6", "1. 神经网络学习。", "1. 神经网络学习。\n2. 更多信息。",
    "神经网络需要经过很多训练才能最终学会处理信息。", "好。", "机器会学。",
])
def test_homura_rejects_invalid_or_obviously_wrong_budget_output(result):
    from yt2zh.backends.omlx_translate import OmlxTranslate
    from yt2zh.backends.omlx_client import OmlxError

    translator = OmlxTranslate(rewrite_model="Index-Homura-9B-oQ4", client=RecordingChatClient(result))
    with pytest.raises(OmlxError):
        translator.rewrite_for_duration("The neural network learns.", "神经网络能够通过训练来学习。", 6,
            {"terms": [{"en": "neural network", "zh": "神经网络"}]})


@pytest.mark.parametrize("budget", [0, -1, True, 2.5, 10001])
def test_homura_rejects_invalid_budget_before_request(budget):
    from yt2zh.backends.omlx_translate import OmlxTranslate

    client = RecordingChatClient("神经网络学习。")
    translator = OmlxTranslate(rewrite_model="Index-Homura-9B-oQ4", client=client)
    with pytest.raises(ValueError):
        translator.rewrite_for_duration("Source", "保存译文", budget, {})
    assert client.calls == []


def test_main_translator_has_no_duration_role_enabled():
    from yt2zh.backends.omlx_translate import OmlxTranslate

    client = RecordingChatClient("压缩译文。")
    translator = OmlxTranslate(model="legacy-model", client=client)
    assert not translator.supports_duration_rewrite
    assert translator.rewrite_shorter("保留原来翻译模型的兼容行为。", 6) == "压缩译文。"
    assert client.calls[0][1] == "legacy-model"
    assert "chat_template_kwargs" not in client.calls[0][2]


def test_chinese_budget_does_not_count_punctuation_or_drop_digits():
    from yt2zh.backends.base import estimate_zh_syllables

    assert estimate_zh_syllables("你好，世界！") == 4
    assert estimate_zh_syllables("2026年 API") == 12  # 数字/字母预留，不是标点字符数
    assert estimate_zh_syllables("。！？ ") == 0


@pytest.mark.parametrize("result", ["not json", '<think>notes</think>{"summary":"摘要","terms":[]}'])
def test_invalid_summary_cannot_silently_discard_glossary(result):
    from yt2zh.backends.omlx_translate import OmlxTranslate
    from yt2zh.backends.omlx_client import OmlxError

    with pytest.raises(OmlxError):
        OmlxTranslate(client=RecordingChatClient(result)).summarize_terms(_segments(1))


@pytest.mark.parametrize("raw,returned_count,empty_count", [
    ("1. 太棒了。\n2. 我想说，我可能会\n3. 快速跳过这段内容。\n"
     "4. 如果你不同意什么，\n5. 尽管大声说出来吧！\n"
     "6. 如果事情变得有趣，\n7. 我会更有乐趣哦。", 7, 0),
    ("1. 太棒了。\n2. 我会说，我可能会\n3. 快速跳过这段内容。\n4. \n"
     "5. 如果你不同意什么，\n6. 尽管大声说出来！\n"
     "7. 这样会让我更开心，\n8. 如果事情变得有趣的话。", 8, 1),
])
def test_complete_real_style_merged_response_reports_counts_without_raw_text(raw, returned_count, empty_count):
    from yt2zh.backends.omlx_translate import OmlxTranslate
    from yt2zh.errors import TranslationResponseMismatch

    # Both stop responses reproduce real 10-cue failures, including an empty cue.
    client = RecordingChatClient(raw)
    with pytest.raises(TranslationResponseMismatch) as failure:
        OmlxTranslate(client=client).translate(_segments(10), {}, 20)
    error = failure.value
    assert error.expected_count == 10 and error.returned_count == returned_count
    assert error.numbered_count == returned_count and error.empty_count == empty_count
    assert error.response_received is True and error.execution_state == "invalid_response"
    assert f"输入 10 条，返回 {returned_count} 条" in str(error) and "太棒了" not in str(error)
    if empty_count:
        assert "其中 1 条空译文" in str(error)
    assert len(client.calls) == 1


@pytest.mark.parametrize("raw", ["2. 可配音译文。", "1. 可配音译文。\n1. 第二条译文。"])
def test_complete_plain_wrong_numbering_is_explicit_received_mismatch(raw):
    from yt2zh.backends.omlx_translate import OmlxTranslate
    from yt2zh.errors import TranslationResponseMismatch

    client = RecordingChatClient(raw)
    with pytest.raises(TranslationResponseMismatch) as failure:
        OmlxTranslate(client=client).translate(_segments(1 if raw.startswith("2.") else 2), {}, 20)
    assert failure.value.response_received is True and len(client.calls) == 1


@pytest.mark.parametrize("raw,finish", [
    ("1. 截断内容。", "length"),
    ("<think>notes</think>\n1. 可配音译文。", "stop"),
    ("没有编号的译文。", "stop"),
    ("1. 解释：不能用于配音。", "stop"),
    ("1.\n2. 截断内容。", "length"),
    ("1.\n2. <think>notes</think>译文。", "stop"),
    ("1.\n没有编号的译文。", "stop"),
    ("1.\n2. 解释：不能用于配音。", "stop"),
])
def test_partial_thinking_unparseable_or_explanation_response_never_triggers_correction(ctx_factory, raw, finish):
    from yt2zh.backends.omlx_translate import OmlxTranslate

    client = RecordingChatClient(raw, finish_reason=finish)
    with pytest.raises(StageError):
        translate_stage.translate_segments(_ctx_with(ctx_factory, OmlxTranslate(client=client)), _segments(2), {}, 20)
    assert len(client.calls) == 1
    assert not any("校正" in event.get("message", "") for event in ctx_factory.events)


@pytest.mark.parametrize("raw", ["1. 完整但缺少另一条。", "1."])
def test_cancel_after_complete_mismatched_response_prevents_correction(ctx_factory, raw):
    from yt2zh.backends.omlx_translate import OmlxTranslate

    canceled = False
    class CancelAfterResponse(RecordingChatClient):
        def chat_completions(self, *args, **kwargs):
            nonlocal canceled
            result = super().chat_completions(*args, **kwargs)
            canceled = True
            return result
    client = CancelAfterResponse(raw)
    ctx = _ctx_with(ctx_factory, OmlxTranslate(client=client))
    ctx.is_canceled = lambda: canceled
    with pytest.raises(JobCanceledError):
        translate_stage.translate_segments(ctx, _segments(2), {}, 20)
    assert len(client.calls) == 1
    assert not any("校正" in event.get("message", "") for event in ctx_factory.events)


@pytest.mark.parametrize("correction", ["1. 第一条。\n2. 多余一条。", "1."])
def test_single_correction_mismatch_stops_without_another_correction_round(ctx_factory, correction):
    from yt2zh.backends.omlx_translate import OmlxTranslate

    class AlwaysOne(RecordingChatClient):
        def chat_completions(self, *args, **kwargs):
            self.text = "1. 单条译文。" if not self.calls else correction
            return super().chat_completions(*args, **kwargs)
    client = AlwaysOne("")
    with pytest.raises(StageError) as failure:
        translate_stage.translate_segments(_ctx_with(ctx_factory, OmlxTranslate(client=client)), _segments(3), {}, 20)
    assert "第 1 句翻译失败" in str(failure.value)
    assert ("输入 1 条，返回 2 条" if "多余" in correction else "其中 1 条空译文") in str(failure.value)
    assert len(client.calls) == 2


@pytest.mark.parametrize("plain", ["Diego Almeida。", "阿尔梅达。", "2026年发布。"])
def test_unique_input_accepts_strict_single_plain_line_and_preserves_source_identity(plain):
    from yt2zh.backends.omlx_translate import OmlxTranslate

    source = Segment(id=25, start=8.0, end=8.8, text="Almeida.", quality_flags=["ASR_TIMING_ESTIMATED"])
    before = source.model_dump()
    client = RecordingChatClient(plain)
    result = OmlxTranslate(client=client).translate([source], {}, 20)
    assert len(result) == 1 and result[0].text_zh == plain
    assert {key: value for key, value in result[0].model_dump().items() if key != "text_zh"} == {
        key: value for key, value in before.items() if key != "text_zh"}
    assert source.model_dump() == before and len(client.calls) == 1


@pytest.mark.parametrize("plain,finish", [
    ("姓名译文。\n第二行。", "stop"),
    ("姓名译文。\u2028第二行。", "stop"),
    ("姓名译文。\u2029第二行。", "stop"),
    ("解释：姓名译文。", "stop"),
    ("<think>notes</think>姓名译文。", "stop"),
    ("姓名译文。", "length"),
])
def test_unique_input_still_rejects_multiline_explanation_thinking_and_truncation_without_correction(
        ctx_factory, plain, finish):
    from yt2zh.backends.omlx_translate import OmlxTranslate

    client = RecordingChatClient(plain, finish_reason=finish)
    with pytest.raises(StageError):
        translate_stage.translate_segments(_ctx_with(ctx_factory, OmlxTranslate(client=client)), _segments(1), {}, 20)
    assert len(client.calls) == 1
    assert not any("校正" in event.get("message", "") for event in ctx_factory.events)


@pytest.mark.parametrize("numbered", ["1) 姓名译文。", "[1] 姓名译文。"])
def test_unique_input_never_speaks_unsupported_numbering_as_plain_translation(numbered):
    from yt2zh.backends.omlx_translate import OmlxTranslate

    client = RecordingChatClient(numbered)
    with pytest.raises(ValueError):
        OmlxTranslate(client=client).translate(_segments(1), {}, 20)
    assert len(client.calls) == 1


def test_multiple_inputs_do_not_accept_one_unnumbered_line_or_send_corrections(ctx_factory):
    from yt2zh.backends.omlx_translate import OmlxTranslate

    client = RecordingChatClient("Diego Almeida。")
    with pytest.raises(StageError):
        translate_stage.translate_segments(_ctx_with(ctx_factory, OmlxTranslate(client=client)), _segments(2), {}, 20)
    assert len(client.calls) == 1
    assert not any("校正" in event.get("message", "") for event in ctx_factory.events)


def _save_transcript(ctx, segments):
    from yt2zh.schemas import TranscriptArtifact
    path = ctx.job_dir / "03_transcript.json"
    path.write_text(TranscriptArtifact(segments=segments).model_dump_json())
    return path


def test_translation_uses_one_effective_source_for_summary_batches_context_and_lineage(ctx_factory, monkeypatch):
    import json
    from yt2zh import source_review
    from yt2zh.schemas import TranscriptArtifact, Word, SourceWindow
    class EffectiveRecorder(MockTranslateBackend):
        def __init__(self): self.summary = []; self.batches = []
        def summarize_terms(self, segments):
            self.summary = [segment.text for segment in segments]
            return super().summarize_terms(segments)
        def translate(self, segments, terms, max_chars):
            self.batches.append(([segment.text for segment in segments], terms["context"]))
            return super().translate(segments, terms, max_chars)
    translator = EffectiveRecorder()
    ctx = _ctx_with(ctx_factory, translator)
    original = _segments(12)
    for segment in original:
        segment.words = [Word(start=segment.start, end=segment.end, text=segment.text)]
        segment.source_window = SourceWindow(index=segment.id, start=segment.start, end=segment.end)
    path = _save_transcript(ctx, original)
    before = path.read_bytes()
    effective = TranscriptArtifact(segments=[segment.model_copy(deep=True) for segment in original])
    changed = effective.segments[10]
    changed.text = "Corrected source number eleven."
    changed.words = []; changed.quality_flags = ["ASR_TIMING_ESTIMATED"]
    monkeypatch.setattr(source_review, "load_effective_transcript", lambda job: effective.model_copy(deep=True))
    monkeypatch.setattr(source_review, "current_source_identity", lambda job: "a" * 64)
    translate_stage.run(ctx)
    assert translator.summary[10] == changed.text
    assert translator.batches[0][1]["next"] == [changed.text, original[11].text]
    assert translator.batches[1][0] == [changed.text, original[11].text]
    saved = json.loads((ctx.job_dir / "04_translation.json").read_text())["segments"]
    assert saved[10]["text"] == changed.text and saved[10]["words"] == []
    assert saved[10]["quality_flags"] == ["ASR_TIMING_ESTIMATED"]
    assert saved[10]["source_window"] == original[10].source_window.model_dump()
    assert saved[9]["words"] == [word.model_dump() for word in original[9].words]
    assert path.read_bytes() == before


def test_summary_backend_cannot_mutate_authoritative_effective_source(ctx_factory):
    from yt2zh import review
    class MutatingSummary(MockTranslateBackend):
        def summarize_terms(self, segments):
            result = super().summarize_terms(segments)
            segments[0].text = "Backend changed the authoritative source."
            segments[0].quality_flags.append("ASR_TIMING_ESTIMATED")
            return result
    ctx = _ctx_with(ctx_factory, MutatingSummary())
    original = _segments(2); source = _save_transcript(ctx, original)
    before = source.read_bytes()
    translate_stage.run(ctx)
    saved = review.load_document(ctx.job_dir)["segments"]
    assert [segment["text"] for segment in saved] == [segment.text for segment in original]
    assert saved[0]["quality_flags"] == [] and source.read_bytes() == before


def test_saved_source_revision_reaches_translation_without_rewriting_asr_or_source_words(ctx_factory):
    from yt2zh import review, source_review, wavutil
    from yt2zh.schemas import Word
    ctx = ctx_factory()
    original = _segments(2)
    for segment in original:
        segment.words = [Word(start=segment.start, end=segment.end, text=segment.text)]
    _save_transcript(ctx, original)
    wavutil.write_wav(ctx.job_dir / "01_source.wav", wavutil.sine(6))
    review.atomic_json(ctx.job_dir / "03_source_alignment.json", {"original_evidence": True})
    raw = ctx.job_dir / "03_asr_cache"; raw.mkdir()
    (raw / "received.json").write_text('{"original_raw":"untouched"}')
    before = {p: p.read_bytes() for p in ctx.job_dir.rglob("*") if p.is_file()}
    current = source_review.get_source_review(ctx.job_dir)
    source_review.save_source_review(ctx.job_dir, current["revision"], current["translation_revision"],
        [{"id": 1, "text": "The corrected source sentence."}, {"id": 2, "text": original[1].text}])
    translate_stage.run(ctx)
    document = review.load_document(ctx.job_dir)
    assert document["segments"][0]["text"] == "The corrected source sentence."
    assert document["segments"][0]["words"] == []
    assert "ASR_TIMING_ESTIMATED" in document["segments"][0]["quality_flags"]
    assert document["segments"][1]["words"] == [word.model_dump() for word in original[1].words]
    assert document["_review"]["source_revision"] == source_review.current_source_identity(ctx.job_dir)
    assert all(p.read_bytes() == contents for p, contents in before.items())


def test_source_revision_change_at_publication_cannot_bind_old_result_to_new_source(ctx_factory, monkeypatch):
    from yt2zh import review, source_review, wavutil
    ctx = ctx_factory(); original = _segments(2)
    source = _save_transcript(ctx, original)
    wavutil.write_wav(ctx.job_dir / "01_source.wav", wavutil.sine(6))
    original_bytes = source.read_bytes()
    publish = translate_stage.new_translation
    def changed_source(*args, **kwargs):
        assert kwargs["source_revision"] is None  # The initial input identity is explicit, including None.
        current = source_review.get_source_review(ctx.job_dir)
        source_review.save_source_review(ctx.job_dir, current["revision"], current["translation_revision"],
            [{"id": 1, "text": "Corrected exactly before publication."}, {"id": 2, "text": original[1].text}])
        return publish(*args, **kwargs)
    monkeypatch.setattr(translate_stage, "new_translation", changed_source)
    with pytest.raises(review.ReviewError) as failure: translate_stage.run(ctx)
    assert failure.value.code == "SOURCE_REVIEW_CONFLICT"
    assert not (ctx.job_dir / "04_translation.json").exists()
    assert source.read_bytes() == original_bytes


@pytest.mark.parametrize("when", ["summary", "batch", "correction", "progress"])
@pytest.mark.parametrize("change", ["source_revision", "raw_transcript", "configuration"])
def test_translation_input_changes_never_publish_or_trigger_more_fallbacks(ctx_factory, monkeypatch, when, change):
    from yt2zh import source_review
    identity = [None]
    monkeypatch.setattr(source_review, "current_source_identity", lambda job: identity[0])
    calls = []
    def mutate():
        if change == "source_revision": identity[0] = "b" * 64
        elif change == "raw_transcript": _save_transcript(ctx, _segments(3))
        else: ctx.options.translation_max_chars += 1
    class ChangingTranslator(MockTranslateBackend):
        def summarize_terms(self, segments):
            calls.append("summary")
            if when == "summary": mutate()
            return super().summarize_terms(segments)
        def translate(self, segments, terms, max_chars):
            calls.append("batch" if len(segments) > 1 else "correction")
            if when == "correction" and len(segments) > 1: return []
            if when == calls[-1]: mutate()
            return super().translate(segments, terms, max_chars)
    ctx = _ctx_with(ctx_factory, ChangingTranslator())
    _save_transcript(ctx, _segments(2))
    previous = b'{"previous":"must remain untouched"}'
    output = ctx.job_dir / "04_translation.json"; output.write_bytes(previous)
    emit = ctx.emit
    def changed_progress(event):
        emit(event)
        if when == "progress" and event.get("type") == "progress": mutate()
    ctx.emit = changed_progress
    with pytest.raises(StageError) as failure:
        translate_stage.run(ctx)
    assert failure.value.code == "TRANSLATION_INPUT_CHANGED"
    assert calls == (["summary"] if when == "summary" else
                     ["summary", "batch", "correction"] if when == "correction" else ["summary", "batch"])
    assert output.read_bytes() == previous


@pytest.mark.parametrize("when", ["read", "event"])
def test_translation_snapshot_change_before_summary_makes_zero_requests(ctx_factory, monkeypatch, when):
    from yt2zh import source_review
    ctx = ctx_factory(); _save_transcript(ctx, _segments(2))
    load = source_review.load_effective_transcript
    def mutate_read(job):
        result = load(job)
        if when == "read": ctx.options.translation_max_chars += 1
        return result
    monkeypatch.setattr(source_review, "load_effective_transcript", mutate_read)
    if when == "event":
        ctx.emit = lambda event: setattr(ctx.options, "translation_max_chars", ctx.options.translation_max_chars + 1)
    def unexpected(*args): raise AssertionError("source changed before inference")
    ctx.backends.translator.summarize_terms = unexpected
    with pytest.raises(StageError) as failure: translate_stage.run(ctx)
    assert failure.value.code == "TRANSLATION_INPUT_CHANGED"
    assert not (ctx.job_dir / "04_translation.json").exists()


@pytest.mark.parametrize("state", ["sent", "unknown", "received", "completed"])
@pytest.mark.parametrize("authorize", [False, True])
def test_translate_entry_respects_uncommitted_prior_work_and_explicit_retry(ctx_factory, state, authorize):
    from yt2zh.request_state import RequestJournal, RequestReplayBlocked, request_scope, digest
    ctx = ctx_factory(); _save_transcript(ctx, _segments(2))
    journal = RequestJournal(ctx.job_dir); key = digest("a previous source version")
    with request_scope(ctx, "batch:0", "translate"):
        attempt = journal({"phase": "prepared", "request_key": key, "input_hash": key,
                           "config_hash": key, "role": "translate"})
        phases = ["sent"] + (["unknown"] if state == "unknown" else
                              ["received", "completed"] if state == "completed" else
                              ["received"] if state == "received" else [])
        for phase in phases: journal({"phase": phase, "request_key": key})
    if authorize: journal.authorize_reexecution("translate", attempt)
    original = journal.path.read_bytes()
    if state != "completed" and not authorize:
        def unexpected(*args): raise AssertionError("uncommitted inference must not replay")
        ctx.backends.translator.summarize_terms = unexpected
        with pytest.raises(RequestReplayBlocked): translate_stage.run(ctx)
        assert not (ctx.job_dir / "04_translation.json").exists()
    else:
        translate_stage.run(ctx)
        assert (ctx.job_dir / "04_translation.json").exists()
    assert journal.path.read_bytes() == original


@pytest.mark.parametrize("state", ["unknown", "received"])
@pytest.mark.parametrize("authorize", [False, True])
def test_changed_source_does_not_bypass_real_loopback_uncommitted_summary(ctx_factory, fake_omlx, state, authorize):
    import json
    import socket
    from yt2zh.backends.lmstudio_client import LMStudioClient
    from yt2zh.backends.omlx_client import OmlxError
    from yt2zh.backends.omlx_translate import OmlxTranslate
    from yt2zh.request_state import RequestJournal, RequestReplayBlocked, request_scope
    from yt2zh import source_review, wavutil
    url, server = fake_omlx
    client = LMStudioClient(base_url=url, api_key="", timeout=2)
    client.request_role = "translate"
    backend = OmlxTranslate(client=client)
    ctx = _ctx_with(ctx_factory, backend)
    journal = RequestJournal(ctx.job_dir); client.set_request_observer(journal)
    original = _segments(1); _save_transcript(ctx, original)
    wavutil.write_wav(ctx.job_dir / "01_source.wav", wavutil.sine(4))
    def reply(handler, body):
        messages = json.loads(body)["messages"]
        summary = "只输出 JSON" in messages[0]["content"]
        content = json.dumps({"summary": "摘要", "terms": []}) if summary else "1. 修正后的译文。"
        handler._json({"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})
    def disconnect(handler, body):
        handler.connection.shutdown(socket.SHUT_RDWR); handler.connection.close()
    server.override = disconnect if state == "unknown" else reply
    with request_scope(ctx, "terms", "translate"):
        if state == "unknown":
            with pytest.raises(OmlxError): backend.summarize_terms(original)
        else: backend.summarize_terms(original)
    assert len(server.requests) == 1
    before_rows = journal._read()["attempts"]
    assert before_rows[0]["state"] == state
    current = source_review.get_source_review(ctx.job_dir)
    source_review.save_source_review(ctx.job_dir, current["revision"], current["translation_revision"],
                                    [{"id": 1, "text": "A newly corrected source sentence."}])
    server.override = reply
    if authorize: journal.authorize_reexecution("translate", before_rows[0]["attempt_id"])
    before = {p: p.read_bytes() for p in ctx.job_dir.rglob("*") if p.is_file()}
    if not authorize:
        with pytest.raises(RequestReplayBlocked): translate_stage.run(ctx)
        assert len(server.requests) == 1
        assert all(p.read_bytes() == content for p, content in before.items())
    else:
        translate_stage.run(ctx)
        assert len(server.requests) == 3
        rows = journal._read()["attempts"]
        assert rows[0]["operation_hash"] == rows[1]["operation_hash"]
        assert rows[0]["input_hash"] != rows[1]["input_hash"]
        assert rows[0]["retry_authorized"] and rows[0]["state"] == state
        assert [row["state"] for row in rows[1:]] == ["received", "received"]
