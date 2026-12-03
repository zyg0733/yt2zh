"""Received-but-invalid duration replies never become safe-to-resend work."""
import json
import socket
from types import SimpleNamespace

import pytest

from test_omlx_backends import fake_omlx
from yt2zh import wavutil
from yt2zh.backends.base import Backends
from yt2zh.backends.base import estimate_zh_syllables
from yt2zh.backends.lmstudio_client import LMStudioClient
from yt2zh.backends.mock import MockASRBackend, MockTranslateBackend
from yt2zh.backends.omlx_client import OmlxError
from yt2zh.backends.omlx_translate import OmlxTranslate
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, request_scope
from yt2zh.schemas import Segment
from yt2zh.stages import align


def local_reply_backend(content):
    class Client:
        provider, service_name = 'lmstudio', 'LM Studio'
        calls = 0
        def chat_completions(self, *args, **kwargs):
            self.calls += 1
            return {'choices': [{'message': {'content': content}, 'finish_reason': 'stop'}]}
    return OmlxTranslate(client=Client(), rewrite_model='synthetic-rewrite')


def test_predub_candidate_uses_source_translation_and_main_role_without_rewrite_or_json_task():
    class Client:
        provider, service_name = 'lmstudio', 'local fixture'
        def __init__(self): self.calls = []
        def chat_completions(self, messages, model, **kwargs):
            self.calls.append((messages, model, kwargs))
            return {'choices': [{'finish_reason': 'stop', 'message': {'content': 'REST接口省时。'}}]}
    client = Client()
    backend = OmlxTranslate('main-model', client=client, rewrite_model='other-duration-role')
    result = backend.suggest_duration(source_text='The REST API saves time.', text_zh='这个接口能够节省我们很多时间。',
                                     available_seconds=2.0, target_units=10,
                                     fixed_terms=[{'en':'API','zh':'接口'}], context={})
    assert result == 'REST接口省时。'
    [([message], model, options)] = client.calls
    assert model == 'main-model' and message['role'] == 'user'
    assert '【源文】\nThe REST API saves time.\n' in message['content']
    assert 'REST -> REST' in message['content'] and 'API -> 接口' in message['content']
    assert 'API -> API' not in message['content']
    assert '这个接口能够节省我们很多时间。' not in message['content']
    assert 'response_format' not in options and 'chat_template_kwargs' not in options
    assert options['temperature'] == 0.0


@pytest.mark.parametrize('reply', ['1. 完整短译', '解释：这是一条候选', '<think>分析</think>短译'])
def test_predub_candidate_invalid_complete_response_is_not_retried(reply):
    backend = local_reply_backend(reply)
    with pytest.raises(OmlxError):
        backend.suggest_duration(source_text='A neutral source.', text_zh='这是一条完整中性原译。',
                                 available_seconds=1., target_units=2, fixed_terms=[], context={})
    assert backend.client.calls == 1


@pytest.mark.parametrize('saved,prefix', [
    ('通常当技术变化时，结果发生变化。', '通常'),
    ('往往在技术变化时，结果发生变化。', '往往'),
    ('有时会出现新的技术结果。', '有时'),
    ('一般来说，技术变化带来新的结果。', '一般来说'),
    ('通常如果技术变化，结果随之改变。', '通常'),
    ('通常一旦技术变化，结果随之改变。', '通常'),
])
def test_duration_restores_only_clear_saved_leading_frequency(saved, prefix):
    from yt2zh.backends.base import AuditedDurationText
    raw = '技术变化带来新结果。'
    backend = local_reply_backend(raw)
    result = backend.rewrite_for_duration('Synthetic source.', saved, 12, {})
    assert isinstance(result, str) and isinstance(result, AuditedDurationText)
    assert result == prefix + '，' + raw
    assert result.audit.raw_text == raw and result.audit.adopted_text == result
    assert result.audit.restored_qualifier == prefix
    assert backend.client.calls == 1


@pytest.mark.parametrize('saved', ['通常的模型表现很好。', '有时钟的模型表现很好。', '有时间就研究模型。'])
def test_duration_does_not_invent_frequency_from_noun_or_time_phrase(saved):
    result = local_reply_backend('模型表现很好。').rewrite_for_duration('Source.', saved, 6, {})
    assert type(result) is str and result == '模型表现很好。'


@pytest.mark.parametrize('saved,result', [
    ('通常会成功。', '总是会成功。'),
    ('通常会成功。', '从不失败。'),
    ('通常会成功。', '一般来说会成功。'),
    ('通常会成功。', '通常会成功，但总是出错。'),
    ('通常会成功。', '这个过程通常会成功。'),
    ('通常在测试时不会出错。', '过程正常运行。'),
    ('通常不会出错。', '这个过程现在正常运行。'),
    ('通常会成功。', '过程不会出错。'),
    ('通常会成功。另一种则不同。', '过程正常运行。'),
    ('通常会成功。', '过程正常。结果很好。'),
    ('通常会成功，但有时会出错。', '过程正常运行。'),
])
def test_duration_rejects_frequency_conflicts_or_ambiguous_restoration_scope(saved, result):
    backend = local_reply_backend(result)
    with pytest.raises(OmlxError, match='频率限定') as failure:
        backend.rewrite_for_duration('Source.', saved, 10, {})
    assert failure.value.execution_state == 'invalid_response' and backend.client.calls == 1


@pytest.mark.parametrize('raw,saved', [
    ('通常会出现新结果。', '通常会出现重要的新技术结果。'),
    ('通常不会出错。', '通常不会出现严重错误。'),
])
def test_duration_existing_exact_frequency_keeps_plain_response(raw, saved):
    result = local_reply_backend(raw).rewrite_for_duration('Source.', saved, 8, {})
    assert type(result) is str and result == raw


def test_duration_budget_applies_after_restoration_and_audit_cannot_cross_calls():
    from dataclasses import FrozenInstanceError
    from yt2zh.backends.base import AuditedDurationText
    raw = '甲' * 6
    backend = local_reply_backend(raw)
    result = backend.rewrite_for_duration('Source.', '通常会产生许多新的结果。', 10, {})
    assert isinstance(result, AuditedDurationText) and estimate_zh_syllables(result) == 8
    assert result.audit.raw_text == raw  # Six raw units were below the unchanged lower bound.
    with pytest.raises(AttributeError): result._audit = None
    with pytest.raises(AttributeError): del result._audit
    with pytest.raises(FrozenInstanceError): result.audit.raw_text = 'changed'
    copied = result.audit.as_dict(); copied['raw_text'] = 'changed'
    assert result.audit.raw_text == raw
    plain = backend.rewrite_for_duration('Source.', '没有句首频率限定的文本。', 6, {})
    assert type(plain) is str and not hasattr(plain, 'audit')
    assert result.audit.raw_text == raw and backend.client.calls == 2
    too_long = local_reply_backend('甲' * 12)
    with pytest.raises(OmlxError, match='音节预算') as failure:
        too_long.rewrite_for_duration('Source.', '通常会产生许多新的结果。', 10, {})
    assert failure.value.execution_state == 'invalid_response'


@pytest.mark.parametrize('source,saved,result,accepted', [
    ('A source.', '保存的中文句子。', '技術が変わる。', False),
    ('ソニー develops technology.', '索尼开发技术。', 'ソニー开发技术。', True),
    ('ソニー develops technology.', '索尼开发技术。', 'ソニーが开发技术。', False),
    ('A source.', '保存的ソニー原名。', 'ソニー开发技术。', True),
    ('A source.', '保存的中文句子。', '甲・乙开发技术。', True),
])
def test_duration_new_kana_is_rejected_without_rejecting_existing_name_or_punctuation(source, saved, result, accepted):
    backend = local_reply_backend(result)
    if accepted:
        assert backend.rewrite_for_duration(source, saved, 6, {}) == result
    else:
        with pytest.raises(OmlxError, match='日文假名') as failure:
            backend.rewrite_for_duration(source, saved, 6, {})
        assert failure.value.execution_state == 'invalid_response'
    assert backend.client.calls == 1


@pytest.mark.parametrize('content,message', [
    ('总是会成功。', '频率限定'), ('技術が変わる。', '日文假名'),
    ('Success', '未返回中文'),  # Seven units, or nine with 通常: both fit the unchanged 8 +/- 2 budget.
])
def test_new_duration_guards_keep_received_request_nonreplayable(tmp_path, fake_omlx, content, message):
    url, server = fake_omlx
    respond_with(server, content)
    backend = observed_backend(tmp_path, url)
    scope = SimpleNamespace(request_stage='align')
    with request_scope(scope, 'window:2:rewrite:1', 'align'):
        with pytest.raises(OmlxError, match=message) as failure:
            backend.rewrite_for_duration('Source.', '通常会取得成功。', 8, {})
    assert failure.value.execution_state == 'invalid_response'
    rows = json.loads((tmp_path/'request_attempts.json').read_text())['attempts']
    assert len(rows) == 1 and rows[0]['state'] == 'received'
    with request_scope(scope, 'window:2:rewrite:1', 'align'):
        with pytest.raises(RequestReplayBlocked):
            observed_backend(tmp_path, url).rewrite_for_duration('Source.', '通常会取得成功。', 8, {})
    assert len(server.requests) == 1


def observed_backend(tmp_path, url):
    client = LMStudioClient(base_url=url, api_key='', timeout=2)
    client.request_role = 'rewrite'
    client.set_request_observer(RequestJournal(tmp_path))
    return OmlxTranslate(model='synthetic-rewrite', rewrite_model='synthetic-rewrite', client=client, temperature=0.3)


@pytest.mark.parametrize('en,alias,zh', [
    ('LLMs','LLM','大型语言模型'), ('GPUs','GPU','图形处理器'),
    ('LLMs','LLMs','大型语言模型'), ('RLHF','RLHF','人类反馈强化学习'),
    ('GPT-4','GPT-4','生成式预训练模型四'),
    ('US','US','美国'),
    ('neural network','Neural Network','神经网络'),
])
def test_duration_normalizes_only_explicit_term_spellings_and_acronym_plural(en,alias,zh):
    from yt2zh.backends.base import AuditedDurationText
    raw=f'采用{alias}处理任务。'
    final=f'采用{zh}处理任务。'
    backend=local_reply_backend(raw)
    result=backend.rewrite_for_duration(f'The source uses {en}.',f'当前采用{zh}处理这些任务。',
        estimate_zh_syllables(final),{'terms':[{'en':en,'zh':zh}]})
    assert result==final and isinstance(result,AuditedDurationText)
    assert result.audit.raw_text==raw and result.audit.adopted_text==final
    assert result.audit.as_dict()['restored_terms']==[{'en':en,'alias':alias,'zh':zh}]
    assert result.audit.restored_qualifier is None and backend.client.calls==1


@pytest.mark.parametrize('en,alias', [
    ('LLMs','MLLM'), ('LLMs','LLM2'), ('LLMs','LLM_model'), ('LLMs','prefix_LLM'),
    ('GPT-4','GPT-40'), ('GPT-4','AGPT-4'), ('GPUs','gpu'), ('GPUs','GPUS'),
    ('US','us'), ('US','Us'), ('RLHF','rlhf'),
])
def test_duration_does_not_normalize_substrings_or_lowercase_capital_acronyms(en,alias):
    raw=f'采用{alias}运行。'
    backend=local_reply_backend(raw)
    with pytest.raises(OmlxError,match='固定术语') as failure:
        backend.rewrite_for_duration(f'{en} operates.', '使用约定名称运行。',estimate_zh_syllables(raw),
                                     {'terms':[{'en':en,'zh':'约定名称'}]})
    assert failure.value.execution_state=='invalid_response' and backend.client.calls==1


@pytest.mark.parametrize('source,en,raw,error', [
    ('It helps us operate.','US','帮助us运行。',None),
    ('GPT-40 operates.','GPT-4','GPT-4能够运行。','数字'),
    ('MLLMs operate.','LLMs','LLM能够运行。','MLLMs'),
    ('An unrelated source sentence.','LLMs','LLM能够运行。',None),
])
def test_duration_source_matching_uses_complete_terms_and_never_global_glossary(source,en,raw,error):
    if error:
        with pytest.raises(OmlxError,match=error):
            local_reply_backend(raw).rewrite_for_duration(source,'保存的完整中文句子。',estimate_zh_syllables(raw),
                {'terms':[{'en':en,'zh':'无关名称'}]})
        return
    result=local_reply_backend(raw).rewrite_for_duration(source,'保存的完整中文句子。',estimate_zh_syllables(raw),
        {'terms':[{'en':en,'zh':'无关名称'}]})
    assert result==raw and type(result) is str


def test_duration_never_guesses_chinese_synonyms_for_fixed_glossary():
    backend=local_reply_backend('大语言模型能够运行。')
    with pytest.raises(OmlxError,match='固定术语'):
        backend.rewrite_for_duration('LLMs operate.','大型语言模型能够正常运行。',9,
                                    {'terms':[{'en':'LLMs','zh':'大型语言模型'}]})
    assert backend.client.calls==1


def test_duration_observed_fixed_term_reply_only_changes_declared_spelling():
    raw='即使最终结果看似良好，也是如此——优化模型的核心目标是“符合人类偏好”，这正是LLM的本质。'
    final=raw.replace('LLM','大型语言模型')
    backend=local_reply_backend(raw)
    result=backend.rewrite_for_duration(
        "Even if the results are good, because the main objective you're optimizing for is for human preference. This is just like natural to how LLMs work.",
        '即便结果不错也如此，因为主要优化目标是人类偏好。这就是大型语言模型的自然运作方式。',40,
        {'terms':[{'en':'LLMs','zh':'大型语言模型'}]})
    assert result==final and result.audit.raw_text==raw
    assert result.audit.as_dict()['restored_terms']==[{'en':'LLMs','alias':'LLM','zh':'大型语言模型'}]
    assert backend.client.calls==1


def test_duration_term_shortening_still_rejects_below_unchanged_lower_budget():
    raw='采用reinforcement。'  # 15 units before, six after the explicit glossary.
    assert estimate_zh_syllables(raw)==15
    with pytest.raises(OmlxError,match='音节预算') as failure:
        local_reply_backend(raw).rewrite_for_duration('Use reinforcement.','采用强化学习。',15,
            {'terms':[{'en':'reinforcement','zh':'强化学习'}]})
    assert failure.value.execution_state=='invalid_response'


def test_duration_does_not_rewrite_when_fixed_chinese_spelling_already_present():
    raw='大型语言模型也称LLM。'
    result=local_reply_backend(raw).rewrite_for_duration('LLMs operate.','大型语言模型能够运行。',11,
        {'terms':[{'en':'LLMs','zh':'大型语言模型'}]})
    assert result==raw and type(result) is str


@pytest.mark.parametrize('raw,budget,message', [
    ('LLM',6,'未返回中文'),
    ('LLMが运行。',8,'日文假名'),
    ('采用LLM。',5,'音节预算'),  # raw=5, final=8: unchanged upper bound is seven.
])
def test_duration_raw_language_and_final_budget_cannot_be_bypassed_by_term_restoration(raw,budget,message):
    backend=local_reply_backend(raw)
    with pytest.raises(OmlxError,match=message) as failure:
        backend.rewrite_for_duration('LLMs operate.','采用大型语言模型。',budget,
            {'terms':[{'en':'LLMs','zh':'大型语言模型'}]})
    assert failure.value.execution_state=='invalid_response' and backend.client.calls==1


def test_duration_term_and_frequency_audit_is_per_call_deeply_immutable():
    from dataclasses import FrozenInstanceError
    raw='LLM能够学习。'
    backend=local_reply_backend(raw)
    result=backend.rewrite_for_duration('LLMs can learn.','通常会采用大型语言模型学习。',12,
        {'terms':[{'en':'LLMs','zh':'大型语言模型'}]})
    assert result=='通常，大型语言模型能够学习。'
    assert result.audit.restored_qualifier=='通常'
    assert result.audit.reason=='restored_fixed_term_spellings_and_leading_frequency'
    assert result.audit.raw_text==raw
    with pytest.raises(FrozenInstanceError):result.audit.restored_terms[0].alias='changed'
    copied=result.audit.as_dict();copied['restored_terms'][0]['zh']='changed'
    assert result.audit.restored_terms[0].zh=='大型语言模型'
    other=backend.rewrite_for_duration('A source.','保存的普通中文。',7,{})
    assert type(other) is str and not hasattr(other,'audit')
    assert result.audit.restored_terms[0].alias=='LLM'


def test_duration_term_normalization_does_not_cascade_into_inserted_text():
    from yt2zh.backends.omlx_translate import _restore_fixed_term_spellings
    raw='甲 Foo，乙 Bar。'
    final,audit=_restore_fixed_term_spellings(raw,[{'en':'Foo','zh':'Bar甲'}, {'en':'Bar','zh':'乙名'}])
    assert final=='甲 Bar甲，乙 乙名。'
    assert [item.alias for item in audit]==['Foo','Bar']
    # A conflicting same-span mapping is not resolved by arbitrary list order.
    final,audit=_restore_fixed_term_spellings('前 Foo，中 Bar，后。',[
        {'en':'Foo','zh':'前名'},{'en':'Bar','zh':'甲名'},{'en':'Bar','zh':'乙名'}])
    assert final=='前 前名，中 Bar，后。' and len(audit)==1


def test_duration_final_format_is_checked_after_explicit_term_replacement():
    backend=local_reply_backend('GPU运行。')
    with pytest.raises(OmlxError,match='编号'):
        backend.rewrite_for_duration('GPU operates.','保存的中文句子。',8,
                                    {'glossary_origin':'manual','terms':[{'en':'GPU','zh':'1. 模型'}]})


@pytest.mark.parametrize('raw,budget,accepted', [
    ('采用LLM运行。',10,True), ('采用MLLM运行。',8,False), ('采用LLM。',5,False),
])
def test_term_restoration_over_real_http_is_one_received_post_without_retry(tmp_path,fake_omlx,raw,budget,accepted):
    url,server=fake_omlx
    respond_with(server,raw)
    backend=observed_backend(tmp_path,url)
    scope=SimpleNamespace(request_stage='align')
    terms={'terms':[{'en':'LLMs','zh':'大型语言模型'}]}
    with request_scope(scope,'window:56:rewrite:1','align'):
        if accepted:
            result=backend.rewrite_for_duration('LLMs operate.','采用大型语言模型运行。',budget,terms)
            assert result=='采用大型语言模型运行。'
            assert result.audit.as_dict()['restored_terms'][0]['alias']=='LLM'
        else:
            with pytest.raises(OmlxError) as failure:
                backend.rewrite_for_duration('LLMs operate.','采用大型语言模型运行。',budget,terms)
            assert failure.value.execution_state=='invalid_response'
    assert len(server.requests)==1
    rows=json.loads((tmp_path/'request_attempts.json').read_text())['attempts']
    assert len(rows)==1 and rows[0]['state']=='received'
    with request_scope(scope,'window:56:rewrite:1','align'):
        with pytest.raises(RequestReplayBlocked):
            observed_backend(tmp_path,url).rewrite_for_duration('LLMs operate.','采用大型语言模型运行。',budget,terms)
    assert len(server.requests)==1


def respond_with(server, content):
    server.override = lambda handler, body: handler._json({
        'choices': [{'message': {'content': content}, 'finish_reason': 'stop'}]})


@pytest.mark.parametrize('content,budget,terms,message', [
    ('完整译文\n另一行', 6, {}, '纯译文'),
    ('1. 完整译文', 6, {}, '带有编号'),
    ('这是一条明显超过目标音节预算的完整译文', 6, {}, '音节预算'),
    ('abcde', 5, {}, '未返回中文'),
    ('采用另外一种表达', 8, {'glossary_origin': 'manual', 'terms': [{'en': 'RLHF', 'zh': '人类反馈强化学习'}]}, '遗漏固定术语'),
    ('译文：完整译文', 6, {}, '纯译文'),
])
def test_postprocessing_failure_is_received_invalid_response_and_ordinary_resume_sends_no_second_post(
        tmp_path, fake_omlx, content, budget, terms, message):
    url, server = fake_omlx
    respond_with(server, content)
    backend = observed_backend(tmp_path, url)
    scope = SimpleNamespace(request_stage='align')
    with request_scope(scope, 'segment:7:rewrite:0', 'align'):
        with pytest.raises(OmlxError, match=message) as failure:
            backend.rewrite_for_duration('A source sentence with RLHF', '当前中文译文', budget, terms)
    assert failure.value.execution_state == 'invalid_response'
    rows = json.loads((tmp_path/'request_attempts.json').read_text())['attempts']
    assert len(rows) == 1 and rows[0]['state'] == 'received'
    assert len(server.requests) == 1
    restored = observed_backend(tmp_path, url)
    with request_scope(scope, 'segment:7:rewrite:0', 'align'):
        with pytest.raises(RequestReplayBlocked):
            restored.rewrite_for_duration('A source sentence with RLHF', '当前中文译文', budget, terms)
    assert len(server.requests) == 1
    assert json.loads((tmp_path/'request_attempts.json').read_text())['attempts'] == rows


@pytest.mark.parametrize('state,status', [('not_sent', None), ('rejected', 400), ('unknown', None)])
def test_chat_failure_keeps_transport_execution_state(state, status):
    error = OmlxError('synthetic transport outcome', status=status, execution_state=state)
    class Client:
        provider, service_name = 'lmstudio', 'LM Studio'
        calls = 0
        def chat_completions(self, *args, **kwargs):
            self.calls += 1
            raise error
    client = Client()
    backend = OmlxTranslate(client=client, rewrite_model='synthetic-rewrite')
    with pytest.raises(OmlxError) as failure:
        backend.rewrite_for_duration('A source sentence', '当前中文译文', 6, {})
    assert failure.value is error and failure.value.execution_state == state and client.calls == 1


def test_real_style_expanded_rewrite_still_exceeds_unchanged_budget_and_is_not_replayed(tmp_path, fake_omlx):
    url, server = fake_omlx
    # The completed real response expanded AI and RLHF: 60 units, above the
    # unchanged 47 +/- ceil(47 * .2) acceptance interval of 37..57.
    content = ("这是个糟糕的模式，但这就是当前人工智能的真实状态。关于强化学习结合人类反馈是什么，"
               "我可以快速带过，因为大家似乎都了解它的基本概念。")
    assert estimate_zh_syllables(content) == 60
    respond_with(server, content)
    backend = observed_backend(tmp_path, url)
    source = "Horrible pattern, but that is the state of AI right now. I can blitz through the what is RHF part."
    saved = "这是个糟糕的模式，但这就是目前 AI 的真实状态。关于 RLHF 是什么，我可以快速带过。"
    terms = {'terms': [{'en': 'RLHF', 'zh': '强化学习结合人类反馈'}]}
    scope = SimpleNamespace(request_stage='align')
    with request_scope(scope, 'window:45:rewrite:47', 'align'):
        with pytest.raises(OmlxError, match='音节预算') as failure:
            backend.rewrite_for_duration(source, saved, 47, terms)
    assert failure.value.execution_state == 'invalid_response'
    rows = json.loads((tmp_path/'request_attempts.json').read_text())['attempts']
    assert [row['state'] for row in rows] == ['received'] and len(server.requests) == 1
    prompt = json.loads(server.requests[0][2])['messages'][0]['content']
    assert '译文严格控制在 47 个音节' in prompt and '- RLHF ->' not in prompt
    assert prompt.endswith('\n\n' + saved) and source not in prompt
    with request_scope(scope, 'window:45:rewrite:47', 'align'):
        with pytest.raises(RequestReplayBlocked):
            observed_backend(tmp_path, url).rewrite_for_duration(source, saved, 47, terms)
    assert len(server.requests) == 1
    assert json.loads((tmp_path/'request_attempts.json').read_text())['attempts'] == rows


def test_duration_rewrite_unknown_transport_is_one_post_and_cannot_resume(tmp_path, fake_omlx):
    url, server = fake_omlx
    def disconnect(handler, body):
        handler.connection.shutdown(socket.SHUT_RDWR)
        handler.connection.close()
    server.override = disconnect
    backend = observed_backend(tmp_path, url)
    scope = SimpleNamespace(request_stage='align')
    with request_scope(scope, 'window:7:rewrite:0', 'align'):
        with pytest.raises(OmlxError) as failure:
            backend.rewrite_for_duration('A source sentence with AI', '当前保存的完整中文译文。', 6, {})
    assert failure.value.execution_state == 'unknown'
    rows = json.loads((tmp_path/'request_attempts.json').read_text())['attempts']
    assert [row['state'] for row in rows] == ['unknown'] and len(server.requests) == 1
    with request_scope(scope, 'window:7:rewrite:0', 'align'):
        with pytest.raises(RequestReplayBlocked):
            observed_backend(tmp_path, url).rewrite_for_duration(
                'A source sentence with AI', '当前保存的完整中文译文。', 6, {})
    assert len(server.requests) == 1
    assert json.loads((tmp_path/'request_attempts.json').read_text())['attempts'] == rows


def test_alignment_does_not_retry_received_rewrite_validation_failure_or_start_tts(
        ctx_factory, tmp_path, fake_omlx):
    url, server = fake_omlx
    respond_with(server, '这仍然是一条非常长的未压缩完整译文')
    backend = observed_backend(tmp_path, url)
    class NoTTS:
        calls = 0
        def synthesize(self, *args):
            self.calls += 1
            raise AssertionError('Invalid rewrite must never be synthesized')
    tts = NoTTS()
    ctx = ctx_factory(backends=Backends(MockASRBackend(), MockTranslateBackend(), tts, rewriter=backend))
    ctx._stretch_engine = 'wave'
    segment = Segment(id=7, start=0, end=2, text='A complete synthetic source', text_zh='这是较长的完整译文', tts_duration=4)
    align.align_segment(ctx, segment, wavutil.sine(4, sr=1000), 1000, None, terms={})
    assert len(server.requests) == 1 and tts.calls == 0
    assert 'ALIGN_REWRITE_FAILED' in segment.quality_flags
    assert segment.text_zh == '这是较长的完整译文'
    assert json.loads((tmp_path/'request_attempts.json').read_text())['attempts'][0]['state'] == 'received'
    ctx.backends.rewriter = observed_backend(tmp_path, url)
    with pytest.raises(RequestReplayBlocked):
        align.align_segment(ctx, segment, wavutil.sine(4, sr=1000), 1000, None, terms={})
    assert len(server.requests) == 1 and tts.calls == 0
