"""Source scopes, content retention and bounded durable correction failures."""
import json
from types import SimpleNamespace

import pytest

from yt2zh import duration_review, review
from yt2zh.backends.omlx_client import OmlxError
from yt2zh.backends.omlx_translate import OmlxTranslate
from yt2zh.job import JobContext
from yt2zh.layered_context import ContextObjects
from yt2zh.request_state import RequestReplayBlocked
from yt2zh.schemas import Segment
from yt2zh.stages.translate import translate_segments
from yt2zh.stages.translate import _context_terms
from yt2zh.translation_fidelity import fidelity_issues, saved_content_phrases, source_content_mappings
from yt2zh.duration_prompt import build_duration_prompt
from yt2zh.backends.base import AuditedDurationText
from yt2zh.errors import StageError
from yt2zh.translation_responses import TranslationResponses, DIRECTORY
from test_duration_review import task, RecordingClient
from test_homura_duration import RewriteClient


@pytest.mark.parametrize('source,candidate,valid', [
    ('It is not a receipt.', '这不仅是收据。', False),
    ('It is not a receipt.', '这不是收据。', True),
    ('It is not only a receipt.', '这不仅是收据。', True),
    ('We would keep checking the valve.', '我们会查阀门。', False),
    ('We would keep checking the valve.', '仍会检查阀门。', True),
    ('They keep a painting.', '他们留着一幅画。', True),
    ('Please continue reading.', '请阅读。', False),
    ('Please continue reading.', '请接着读。', True),
    ('It is exceptionally precise.', '它很精确。', True),
    ('It is exceptionally precise.', '它精确。', False),
    ('This costs nearly free.', '这免费。', False),
    ('This costs nearly free.', '成本几乎为零。', True),
    ('This costs nearly free.', '这基本不花成本。', True),
    ('It can be repeated for free.', '它可无限次免费执行。', False),
    ('It can be repeated indefinitely for free.', '它可无限次免费执行。', True),
    ('Whenever you consider changing the plan.', '每次考虑改计划时都是这样。', False),
    ('Whenever you consider changing the plan.', '每当你考虑改计划时……', True),
    ('Every time the same thing happens.', '每次都是这样。', True),
    ('We can communicate that it should be done.', '我们可以告诉他该怎么做。', False),
    ('We can communicate how it should be done.', '我们可以告诉他该怎么做。', True),
    ('We can communicate that it should be done.', '简单到能教人做。', False),
    ('We can communicate that it should be done.', '可告诉别人这事该做。', True),
    ("Why can't T5?", 'T5为何不行？', True),
    ("Why can't T5?", 'T5为什么就不行呢？', True),
    ("Why can't T5?", 'T5不行在哪呢？', True),
    ("Why can't T5?", 'T5软件为什么不能这样？', False),
    ("Why can't T5 work?", 'T5为何不能工作？', True),
])
def test_finite_source_backed_scope_and_qualifier_checks(source, candidate, valid):
    assert bool(fidelity_issues(source, candidate)) is not valid


def test_explicit_fixed_subject_can_translate_a_fragment_without_forcing_english():
    assert not fidelity_issues("Why can't T5?", '五号为何不行？', [{'en': 'T5', 'zh': '五号'}])


def test_saved_content_phrases_preserve_concrete_nouns_but_do_not_expand_acronyms():
    phrases = saved_content_phrases('Why is Cloud Tool more reliable?', '云工具为何更有可靠性？', [
        {'en': 'Cloud Tool', 'zh': '云工具'}, {'en': 'API', 'zh': '应用编程接口'}])
    assert '云工具' in phrases and '可靠性' in phrases and '应用编程接口' not in phrases
    assert saved_content_phrases('Use API.', '用应用编程接口。', [{'en': 'API', 'zh': '应用编程接口'}]) == []


def test_source_content_mappings_keep_only_unambiguous_current_spellings():
    pairs = source_content_mappings('Why is Cloud Tool more reliable?', '云工具为何更有可靠性？', [
        {'en': 'Cloud Tool', 'zh': '云工具'}])
    assert {'en': 'Cloud Tool', 'zh': '云工具'} in pairs
    assert {'en': 'more reliable', 'zh': '更有可靠性'} in pairs
    assert source_content_mappings('Cloud Toolset works.', '云工具启动。', [{'en': 'Cloud Tool', 'zh': '云工具'}]) == []
    assert not source_content_mappings('More reliable and more flexible.', '更有可靠性。')


def test_unrestored_content_marker_is_visible_as_unusable_candidate():
    segment = dict(id=1, start=0., end=3., text='A useful result.', text_zh='这是一项有用的结果。')
    result = duration_review._present(segment, '{v99}结果。', [], None)
    assert result['text_zh'] == segment['text_zh'] and any('占位符' in message for message in result['issues'])


def test_primary_duration_repair_has_one_source_and_audits_known_spelling_restoration():
    class Client:
        provider = 'lmstudio'; service_name = 'fixture'
        def chat_completions(self, messages, model, **kwargs):
            self.messages = messages
            return {'choices': [{'finish_reason': 'stop', 'message': {'content': '爱Cloud Tool。'}}]}
    client = Client()
    backend = OmlxTranslate('index-translate-9b', client=client)
    result = backend.repair_duration(source_text='I love Cloud Tool.', text_zh='比如，我特别喜欢云工具。',
        available_seconds=1.5, target_units=6, fixed_terms=[],
        context={'source_pairs': [{'en': 'Cloud Tool', 'zh': '云工具'}]}, feedback='去掉铺垫。')
    assert result == '爱云工具。' and isinstance(result, AuditedDurationText)
    assert result.audit.raw_text == '爱Cloud Tool。' and result.audit.restored_terms
    prompt = client.messages[0]['content']
    assert prompt.split('【源文】\n')[1].split('\n\n')[0] == 'I love Cloud Tool.'
    assert '比如，我特别喜欢云工具。' not in prompt and 'Cloud Tool:云工具' in prompt


def test_duration_repair_keeps_explicitly_corrected_identifier_without_reviving_asr_spelling():
    class Client:
        provider = 'lmstudio'; service_name = 'fixture'
        def chat_completions(self, messages, model, **kwargs):
            self.messages = messages
            return {'choices': [{'finish_reason': 'stop', 'message': {'content': '用RLHF。'}}]}
    client = Client()
    backend = OmlxTranslate('index-translate-9b', client=client)
    result = backend.repair_duration(source_text='We use RHF.', text_zh='使用校对过的RLHF。',
        available_seconds=2., target_units=8, fixed_terms=[], context={}, feedback='最短完整表达。')
    assert result == '用RLHF。' and 'RHF' not in client.messages[0]['content']


class PlainClient:
    provider = 'lmstudio'
    service_name = 'fixture'
    def __init__(self):
        self.requests = []
    def chat_completions(self, messages, model, **kwargs):
        self.requests.append(messages)
        return {'choices': [{'finish_reason': 'stop', 'message': {'content': '用PCM。'}}]}


@pytest.mark.parametrize('origin,expected', [('automatic', '用PCM。'), ('unknown', '用PCM。'), ('manual', '用脉冲码调制。')])
def test_short_context_automatic_terms_do_not_become_user_fixed_terms(origin, expected):
    client = PlainClient()
    backend = OmlxTranslate('index-translate-9b', client=client)
    terms = {'terms': [{'en': 'PCM', 'zh': '脉冲码调制'}], 'glossary_origin': origin,
             'context_coverage': {'schema_version': 1}}
    result = backend.translate([Segment(id=1, start=0., end=2., text='Use PCM.')], terms, 20)
    assert result[0].text_zh == expected
    assert len(client.requests[0]) == 1 and client.requests[0][0]['role'] == 'user'


class PrimarySequence(RecordingClient):
    def __init__(self, runner, answers):
        super().__init__()
        self.runner, self.answers = runner, iter(answers)
    def chat_completions(self, messages, model, **kwargs):
        if self.requests:
            assert len(list((self.runner.job_dir / DIRECTORY).glob('*.json'))) == 1
            assert self.runner.requests._data['attempts'][0]['state'] == 'completed'
        answer = next(self.answers)
        if answer is None:
            self.failure = 'unknown'
        else:
            self.response = answer
        return super().chat_completions(messages, model, **kwargs)


def primary_context(task, answers):
    _, runner, _ = task
    client = PrimarySequence(runner, answers)
    runner.backends.translator = OmlxTranslate('index-translate-9b', client=client)
    runner.options.services.roles['translate'].model_id = 'index-translate-9b'
    runner._bind_backend_cancellation()
    ctx = JobContext(runner.job_dir, runner.options, runner.backends, lambda _: None, lambda: False, runner.requests)
    source = [Segment(id=1, start=0., end=2., text='It is not a receipt.')]
    return runner, client, ctx, source


def test_primary_initial_draft_is_durable_before_one_source_only_correction_and_reused(task):
    runner, client, ctx, source = primary_context(task, ['这不仅是收据。', '这不是收据。'])
    terms = {'summary': '这不仅是文件。', 'terms': [], 'glossary_origin': 'automatic'}
    result = translate_segments(ctx, source, terms, 20)
    assert result[0].text_zh == '这不是收据。' and len(client.requests) == 2
    assert '这不仅是文件。' not in client.requests[1][1][0]['content']
    records = [json.loads(p.read_text()) for p in (runner.job_dir / DIRECTORY).glob('*.json')]
    assert {r['identity']['kind'] for r in records} == {'batch', 'fidelity'}
    assert {r['output'][0]['text_zh'] for r in records} == {'这不仅是收据。', '这不是收据。'}
    assert translate_segments(ctx, source, terms, 20)[0].text_zh == '这不是收据。'
    assert len(client.requests) == 2


def test_unknown_primary_correction_never_replays_initial_or_correction(task):
    runner, client, ctx, source = primary_context(task, ['这不仅是收据。', None])
    with pytest.raises(RequestReplayBlocked):
        translate_segments(ctx, source, {'terms': []}, 20)
    with pytest.raises(RequestReplayBlocked):
        translate_segments(ctx, source, {'terms': []}, 20)
    assert len(client.requests) == 2
    assert [r['state'] for r in runner.requests._data['attempts']] == ['completed', 'unknown']


def test_conflicting_token_senses_in_one_batch_and_nontechnical_abstention():
    from yt2zh.contextual_terminology import cue_senses
    sentences = ["The language model counts input tokens.", "The blockchain mints tokens.",
                 "Rotate the bearer token.", "Pay the subway fare with a token."]
    cues = [Segment(id=i+1, start=i, end=i+1, text=text) for i, text in enumerate(sentences)]
    terms = _context_terms({"terms": []}, cues, 0, len(cues))
    assert terms["cue_senses"] == {"1": ["model_tokens"], "2": ["currency_tokens"], "3": ["access_tokens"]}
    assert not cue_senses("Tokens pay for the arcade.", [sentences[0]], [], ["language model"])
    assert not cue_senses("Pour the slop into the pig trough.", ["This is software."], [], ["code"])
    assert not cue_senses("Compare the blockchain token with this LLM token.", [], [], [])
    assert not cue_senses("I found a token.", [sentences[0], sentences[1]], [], [])


def test_model_sense_never_overrides_explicit_plural_or_multiword_terminology():
    cues = [Segment(id=8, start=0, end=1, text="We used model tokens for inference.")]
    for en in ("token", "tokens", "model tokens"):
        term = {"en": en, "zh": "自定单位"}
        terms = _context_terms({"terms": [], "manual_terms": [term]}, cues, 0, 1)
        assert terms["manual_terms"] == [term]
        assert "cue_senses" not in terms


def test_local_contextual_terminology_reaches_one_independent_durable_correction(task):
    _, client, ctx, _ = primary_context(task, ["1. 使用语言模型。\n2. 代币快用光了。", "词元快用光了。"])
    cues = [Segment(id=11, start=0, end=1, text="We use a language model."),
            Segment(id=19, start=1, end=2, text="We are running out of tokens.")]
    terms = {"summary": "这里的摘要不会给纠正请求。", "terms": []}
    results = translate_segments(ctx, cues, terms, 20)
    assert [s.text_zh for s in results] == ["使用语言模型。", "词元快用光了。"]
    initial, corrective = [request[1][0]["content"] for request in client.requests]
    assert "2: token(s)" in initial and "1: token(s)" in corrective
    assert terms["summary"] not in corrective
    assert translate_segments(ctx, cues, terms, 20) == results
    assert len(client.requests) == 2


def test_contextual_api_spelling_preserves_raw_response_and_manual_precedence(task):
    from yt2zh.contextual_terminology import canonical_spelling
    runner, client, ctx, _ = primary_context(task, ["卸载时清理use effect和useEffectHelper。"])
    cues = [Segment(id=1, start=0, end=1, text="Clean up use effect on unmount in React.")]
    result = translate_segments(ctx, cues, {"terms": []}, 20)
    assert result[0].text_zh == "卸载时清理useEffect和useEffectHelper。"
    records = [json.loads(p.read_bytes()) for p in (runner.job_dir / DIRECTORY).glob("*.json")]
    assert [r["output"][0]["text_zh"] for r in records] == ["卸载时清理use effect和useEffectHelper。"]
    assert translate_segments(ctx, cues, {"terms": []}, 20) == result and len(client.requests) == 1
    fixed = {"en": "use effect", "zh": "自订名称"}
    manual = _context_terms({"terms": [fixed], "glossary_origin": "manual"}, cues, 0, 1)
    assert not manual.get("cue_senses")
    assert canonical_spelling([], "use effect") == "use effect"
    assert canonical_spelling(["react_effect"], "使用副作用。") == "使用副作用。"


def test_unusable_known_primary_correction_is_not_repeated_or_marked_semantically_approved(task):
    _, client, ctx, source = primary_context(task, ['这不仅是收据。', '这不只是收据。'])
    result = translate_segments(ctx, source, {'terms': []}, 20)
    assert result[0].text_zh == '这不仅是收据。'
    assert fidelity_issues(source[0].text, result[0].text_zh)
    assert len(client.requests) == 2


def test_received_primary_durable_object_can_finish_commit_before_context_guard(task, monkeypatch):
    runner, _, ctx, source = primary_context(task, ['这不是收据。'])
    original = runner.requests.mark_attempt_completed
    monkeypatch.setattr(runner.requests, 'mark_attempt_completed', lambda _: (_ for _ in ()).throw(OSError('interrupted')))
    with pytest.raises(StageError):
        translate_segments(ctx, source, {'terms': []}, 20)
    assert runner.requests._data['attempts'][0]['state'] == 'received'
    monkeypatch.setattr(runner.requests, 'mark_attempt_completed', original)
    TranslationResponses(ctx).complete_durable()
    ContextObjects(ctx).guard_uncommitted()
    assert runner.requests._data['attempts'][0]['state'] == 'completed'


class FeedbackSequence(RewriteClient):
    def __init__(self, answers):
        super().__init__()
        self.answers = iter(answers)
    def chat_completions(self, messages, model, **kwargs):
        answer = next(self.answers)
        if answer is None:
            self.failure = 'unknown'
        else:
            self.response = answer
        return super().chat_completions(messages, model, **kwargs)


class PrimaryFeedbackSequence(RecordingClient):
    def __init__(self, answers):
        super().__init__()
        self.answers = answers
    def chat_completions(self, messages, model, **kwargs):
        answer = next(self.answers)
        if answer is None:
            self.failure = 'unknown'
        else:
            self.response = answer
        return super().chat_completions(messages, model, **kwargs)


def feedback_backend(task, answers):
    manager, runner, _ = task
    runner.options.services.roles['rewrite'] = runner.options.services.roles['translate'].model_copy(
        update={'model_id': 'index-homura-9b', 'temperature': .3, 'context_output': None})
    runner._save()
    shared_answers = iter(answers)
    client = FeedbackSequence(shared_answers)
    primary_client = PrimaryFeedbackSequence(shared_answers)
    primary_client.requests = client.requests
    runner.options.services.roles['translate'].model_id = 'index-translate-9b'
    runner.backends.translator = OmlxTranslate('index-translate-9b', client=primary_client)
    runner.backends.rewriter = OmlxTranslate('index-homura-9b', client=client, rewrite_model='index-homura-9b', temperature=.3)
    runner._save()
    runner._bind_backend_cancellation()
    return manager, runner, client


def test_duration_feedback_is_bounded_durable_and_never_changes_saved_translation(task):
    manager, runner, client = feedback_backend(task, ['也就是说，ChatGPT 4不能替代人工。', 'ChatGPT 4不能替代人工。'])
    before = (runner.job_dir / review.TRANSLATION).read_bytes()
    revision = manager.get_review(runner.job_id)['revision']
    result = manager.suggest_duration(runner.job_id, revision, [1])
    assert len(client.requests) == 2 and result['candidates'][0]['text_zh'] == 'ChatGPT 4不能替代人工。'
    assert len(list((runner.job_dir / duration_review.DIRECTORY).glob('*.json'))) == 2
    assert manager.suggest_duration(runner.job_id, revision, [1]) == result and len(client.requests) == 2
    assert (runner.job_dir / review.TRANSLATION).read_bytes() == before


def test_unknown_second_duration_response_blocks_cached_first_across_revisions(task):
    manager, runner, client = feedback_backend(task, ['也就是说，ChatGPT 4不能替代人工。', None])
    revision = manager.get_review(runner.job_id)['revision']
    with pytest.raises(RequestReplayBlocked):
        manager.suggest_duration(runner.job_id, revision, [1])
    with pytest.raises(RequestReplayBlocked):
        manager.suggest_duration(runner.job_id, revision, [1])
    assert len(client.requests) == 2


def test_local_duration_suggestion_does_not_silently_add_cloud_primary_inference(task):
    manager, runner, client = feedback_backend(task, ['也就是说，ChatGPT 4不能替代人工。'])
    profile = runner.options.services.profile('translate').model_copy(update={
        'id': 'remote-primary', 'base_url': 'https://example.invalid/v1', 'deployment': 'cloud', 'credential_env': None})
    runner.options.services.providers.append(profile)
    runner.options.services.roles['translate'].provider_id = profile.id
    runner._save()
    revision = manager.get_review(runner.job_id)['revision']
    manager.suggest_duration(runner.job_id, revision, [1])
    assert len(client.requests) == 1
    assert all(row['role'] == 'rewrite' for row in runner.requests._data['attempts'])


def test_lost_received_duration_feedback_cannot_be_replayed(task, monkeypatch):
    manager, runner, client = feedback_backend(task, ['也就是说，ChatGPT 4不能替代人工。', 'ChatGPT 4不能替代人工。'])
    original = review.atomic_json
    def fail_second(path, data):
        if data.get('identity', {}).get('feedback_policy'):
            raise OSError('lost receipt')
        return original(path, data)
    monkeypatch.setattr(review, 'atomic_json', fail_second)
    revision = manager.get_review(runner.job_id)['revision']
    with pytest.raises(OSError):
        manager.suggest_duration(runner.job_id, revision, [1])
    monkeypatch.setattr(review, 'atomic_json', original)
    with pytest.raises(RequestReplayBlocked):
        manager.suggest_duration(runner.job_id, revision, [1])
    assert len(client.requests) == 2
