"""Pre-dubbing review through the saved revision and operator entry point."""
import json

import pytest

from yt2zh import duration_review, review
from yt2zh.backends.omlx_client import OmlxError
from yt2zh.backends.omlx_translate import OmlxTranslate
from yt2zh.job import JobContext
from yt2zh.request_state import RequestReplayBlocked, digest
from yt2zh.schemas import JobOptions
from yt2zh.stages import synthesize
from yt2zh.task_core import TaskManager


class RecordingClient:
    provider = 'lmstudio'
    service_name = 'fixture'
    def __init__(self):
        self.requests = []
        self.proposals = []
        self.response = 'ChatGPT 4不能替代人工。'
        self.failure = None

    def set_request_observer(self, observer):
        self.request_observer = observer

    def chat_completions(self, messages, model, **kwargs):
        key = digest([model, messages, kwargs])
        attempt = self.request_observer(dict(phase='prepared', request_key=key, role='translate',
                                             input_hash=digest(messages), config_hash=digest(model)))
        def event(phase):
            self.request_observer(dict(phase=phase, request_key=key, attempt_id=attempt))
        event('sent')
        self.requests.append((model, messages))
        if self.failure:
            event(self.failure)
            raise OmlxError('fixture', execution_state=self.failure)
        event('received')
        return {'choices': [{'finish_reason': 'stop', 'message': {'content': self.response}}]}


class RecordingTranslator(OmlxTranslate):
    def suggest_duration(self, **inputs):
        self.client.proposals.append(inputs)
        return super().suggest_duration(**inputs)


@pytest.fixture
def task(tmp_path):
    with TaskManager(tmp_path/'jobs') as manager:
        runner = manager.create('https://example.invalid/unused', JobOptions(mock=True, clone_voice=False))
        runner.status.state = 'awaiting_review'
        runner._save()
        review.new_translation(runner.job_dir/review.TRANSLATION, {'terms': {'manual_terms': [
            {'en':'human', 'zh':'人工'}]}, 'segments': [
            {'id':1, 'start':0., 'end':.8, 'text':'ChatGPT 4 cannot replace a human.',
             'text_zh':'也就是说，ChatGPT 4不能替代人工。'},
            {'id':2, 'start':1., 'end':3., 'text':'I am Diego Almeida.', 'text_zh':'我是迭戈·阿尔梅达。'},
            {'id':3, 'start':3., 'end':12., 'text':'Good.', 'text_zh':'好。'}]})
        client = RecordingClient()
        runner.backends.translator = RecordingTranslator('main-translation-test', client=client)
        runner.backends.rewriter = None  # Exercise the explicit no-rewriter fallback.
        runner._bind_backend_cancellation()
        yield manager, runner, client


def test_saved_review_estimate_is_pure_and_reserves_startup_and_spoken_identifiers(task, monkeypatch):
    manager, runner, client = task
    root = runner.job_dir
    before = {p:p.read_bytes() for p in root.rglob('*') if p.is_file()}
    monkeypatch.setattr(manager, 'get', lambda *a: pytest.fail('GET must not create or access a runner'))
    rows = manager.get_review(runner.job_id)['segments']
    assert {r['id']:r['duration_review']['risk'] for r in rows} == {1:'over', 2:'tight', 3:'low'}
    one = rows[0]['duration_review']
    assert one['available_seconds'] == .8 and one['basis'] == 'estimated' and one['schema'] == 1
    assert '极短' in one['suggestion']
    assert duration_review.assessment(rows[0], 'GPT-4')['estimated_seconds'] > duration_review.assessment(rows[0], '智')['estimated_seconds'] > 1
    assert duration_review.assessment(rows[0], '？')['estimated_seconds'] is None
    assert {p:p.read_bytes() for p in root.rglob('*') if p.is_file()} == before and not client.requests


def test_measure_requires_same_revision_and_generation_and_complete_pcm_receipt(task):
    manager, runner, _ = task
    ctx = JobContext(runner.job_dir, runner.options, runner.backends, lambda _: None, lambda: False, runner.requests)
    synthesize.run(ctx)
    review.record_stage(runner.job_dir, 'synthesize', runner.options)
    rows = manager.get_review(runner.job_id)['segments']
    assert all(row['duration_review']['basis'] == 'measured' for row in rows)
    assert rows[2]['duration_review']['estimated_seconds'] == pytest.approx(.62)
    runner.options.services.roles['tts'].model_id = 'changed-voice-model'
    runner._save()
    assert manager.get_review(runner.job_id)['segments'][2]['duration_review']['basis'] == 'estimated'


def test_candidate_uses_main_provider_caches_each_response_and_applies_only_on_normal_save(task):
    manager, runner, client = task
    base = manager.get_review(runner.job_id)
    before = (runner.job_dir/review.TRANSLATION).read_bytes()
    value = manager.suggest_duration(runner.job_id, base['revision'], [1])
    assert value['revision'] == base['revision'] and len(value['candidates']) == 1
    row = value['candidates'][0]
    assert row['original_text'] == base['segments'][0]['text_zh'] and row['text_zh'] == client.response
    assert row['issues'] == [] and row['assessment']['risk'] == 'over'
    [(model, messages)] = client.requests
    [prompt] = client.proposals
    assert model == 'main-translation-test' and prompt['available_seconds'] == .8
    assert prompt['fixed_terms'] == [{'en':'human','zh':'人工'}] and prompt['context']['下句']['原文']
    assert prompt['source_text'] == base['segments'][0]['text'] and prompt['text_zh'] == row['original_text']
    assert prompt['source_text'] in messages[-1]['content']
    assert manager.suggest_duration(runner.job_id, base['revision'], [1]) == value and len(client.requests) == 1
    assert (runner.job_dir/review.TRANSLATION).read_bytes() == before
    assert [r['state'] for r in runner.requests._data['attempts']] == ['completed']
    revised = manager.save_review(runner.job_id, base['revision'], [dict(id=r['id'],text_zh=row['text_zh'] if r['id']==1 else r['text_zh']) for r in base['segments']])
    assert revised['revision'] != base['revision'] and revised['segments'][0]['text_zh'] == row['text_zh']
    assert revised['segments'][0]['duration_review']['estimated_seconds'] < base['segments'][0]['duration_review']['estimated_seconds']
    with pytest.raises(review.ReviewError, match='保存版本'):
        manager.suggest_duration(runner.job_id, base['revision'], [1])


@pytest.mark.parametrize('failure', ['unknown', 'received'])
@pytest.mark.parametrize('change', ['revision', 'configuration'])
def test_uncommitted_candidate_blocks_same_segment_after_change_but_other_segment_can_proceed(task, change, failure):
    manager, runner, client = task
    base = manager.get_review(runner.job_id)
    if failure == 'received':
        client.response = '解释：无效候选'
        error = review.ReviewError
    else:
        client.failure = 'unknown'
        error = RequestReplayBlocked
    with pytest.raises(error):
        manager.suggest_duration(runner.job_id, base['revision'], [1])
    if change == 'revision':
        base = manager.save_review(runner.job_id, base['revision'], [dict(id=row['id'], text_zh=row['text_zh']+'啊') for row in base['segments']])
    else:
        runner.options.services.roles['tts'].model_id = 'other-model'
        runner._save()
    client.failure = None
    client.response = '好。'
    with pytest.raises(RequestReplayBlocked):
        manager.suggest_duration(runner.job_id, base['revision'], [1])
    assert len(client.requests) == 1
    assert manager.suggest_duration(runner.job_id, base['revision'], [3])['candidates'][0]['segment_id'] == 3
    assert len(client.requests) == 2


@pytest.mark.parametrize('ids', [[], [1,1], [4], [True], list(range(1,22))])
def test_invalid_selection_and_subtitle_only_make_no_request(task, ids):
    manager, runner, client = task
    base = manager.get_review(runner.job_id)
    with pytest.raises(review.ReviewError) as rejected:
        manager.suggest_duration(runner.job_id, base['revision'], ids)
    assert rejected.value.http == 422 and not client.requests
    runner.options.output = 'srt'
    runner._save()
    assert all(row['duration_review'] is None for row in manager.get_review(runner.job_id)['segments'])
    with pytest.raises(review.ReviewError, match='仅字幕'):
        manager.suggest_duration(runner.job_id, base['revision'], [1])


@pytest.mark.parametrize('segment_id,response,issue', [(1,'它可以。','术语'),(2,'我是迭戈。','完整人名')])
def test_protected_information_retains_saved_sentence_for_human_review(task,segment_id,response,issue):
    manager, runner, client = task
    client.response = response
    value = manager.suggest_duration(runner.job_id, review.revision(runner.job_dir), [segment_id])['candidates'][0]
    assert value['text_zh'] == value['original_text'] and any(issue in note for note in value['issues'])


def test_rejected_after_partial_batch_reuses_completed_sentence_and_allows_explicit_retry(task):
    manager, runner, client = task
    base = review.revision(runner.job_dir)
    original_call = client.chat_completions
    def fail_second(messages, model, **kwargs):
        client.failure = 'rejected' if len(client.requests) == 1 else None
        return original_call(messages, model, **kwargs)
    client.chat_completions = fail_second
    with pytest.raises(review.ReviewError):
        manager.suggest_duration(runner.job_id, base, [1,3])
    recovered = manager.suggest_duration(runner.job_id, base, [1,3])
    assert [item['segment_id'] for item in recovered['candidates']] == [1,3]
    assert [r['state'] for r in runner.requests._data['attempts']] == ['completed','rejected','completed']
    assert len(client.requests) == 3


def test_changed_configuration_with_same_prompt_requires_new_bound_candidate(task):
    manager, runner, client = task
    base = review.revision(runner.job_dir)
    manager.suggest_duration(runner.job_id, base, [1])
    runner.options.services.roles['tts'].model_id = 'different-tts'
    runner._save()
    manager.suggest_duration(runner.job_id, base, [1])
    assert len(client.requests) == 2 and client.requests[0] == client.requests[1]
    assert len(list((runner.job_dir/duration_review.DIRECTORY).glob('1-*.json'))) == 2
    assert [x['state'] for x in runner.requests._data['attempts']] == ['completed','completed']


def test_lost_response_marked_completed_by_unrelated_translation_does_not_allow_resend(task):
    manager, runner, client = task
    base = review.revision(runner.job_dir)
    client.response = '解释：不可用。'
    with pytest.raises(review.ReviewError):
        manager.suggest_duration(runner.job_id, base, [1])
    runner.requests.mark_stage_completed('translate')
    runner.options.services.roles['tts'].model_id = 'different-tts'
    runner._save()
    with pytest.raises(RequestReplayBlocked):
        manager.suggest_duration(runner.job_id, base, [1])
    assert len(client.requests) == 1


def test_candidate_budget_includes_available_safe_speedup_and_never_drops_protected_content(task):
    manager, runner, client = task
    doc = manager.get_review(runner.job_id)
    client.response = '迭戈·阿尔梅达。'
    item = manager.suggest_duration(runner.job_id, doc['revision'], [2])['candidates'][0]
    assert client.proposals[0]['target_units'] == 10  # floor((2.0 * 1.3 - 1.0) / .15)
    assert '10' in client.requests[0][1][-1]['content']
    assert item['text_zh'] == client.response
    seg = {'id':7, 'start':0, 'end':.5, 'text':'My name is Pedro Silva.', 'text_zh':'大家好，我叫佩德罗·席尔瓦。'}
    result = duration_review._present(seg, '佩德罗·席尔瓦。', [], None)
    assert result['text_zh'] == '佩德罗·席尔瓦。' and result['assessment']['risk'] == 'over'


@pytest.mark.parametrize('source,saved,shorter,terms,accept', [
    ('We use NFC for payments.', '我们目前使用近场通信技术来进行支付。', '用NFC支付。', [], True),
    ('We use NFC for payments.', '我们目前使用近场通信技术来进行支付。', '用近场通信支付。', [], False),
    ('We use NFC for payments.', '我们目前使用NFC技术来进行支付。', '用近场支付。', [{'en':'NFC','zh':'近场'}], True),
    ('Why did they choose this?', '他们为什么要选择这个呢？', '他们凭什么选？', [], False),
    ('Why did they choose this?', '他们为什么要选择这个呢？', '他们难道要选？', [], False),
    ('Why did they choose this?', '他们为什么要选择这个呢？', '他们为何选它？', [], True),
    ('Why on earth would he ask?', '说真的，他究竟有什么资格提出这种要求？', '他凭什么提？', [], True),
    ('It changes if it were solely ...', '如果它完全依靠自身动力的话，整体情况就会发生变化。', '情况会变，若只靠……', [], True),
    ('It changes if it were solely ...', '如果它完全依靠自身动力的话，整体情况就会发生变化。', '若只靠电力就会变。', [], False),
    ('It changes if purely.', '如果它依靠更多电力，整体情况就会发生变化。', '若靠电力……就会变。', [], False),
    ('It changes if it were solely wind.', '如果完全依赖风能的话，整体情况就会发生变化。', '若只靠风能就会变。', [], True),
    ('I co-authored the handbook.', '我是这部手册的合著者之一。', '我用过手册。', [], False),
    ('We are co-authors of the book.', '我们两人是这本书的联合创作作者。', '我们合著此书。', [], True),
    ('It is not a nursery.', '这里实际上并不是一家托儿所。', '现在不是托儿所了。', [], False),
    ("This isn't a museum anymore.", '这里如今已经不再是一家博物馆了。', '现在不是博物馆了。', [], True),
    ('It is not a hospital.', '实际上这个地方并不是一家医院。', '这里不是医院。', [], True),
])
def test_candidate_protects_source_identifiers_question_tone_and_open_conditions(source,saved,shorter,terms,accept):
    seg = {'id':1,'start':0,'end':2,'text':source,'text_zh':saved}
    result = duration_review._present(seg, shorter, terms, None)
    assert result['text_zh'] == (shorter if accept else saved)
    assert bool(result['issues']) == (not accept)


def test_upgraded_candidate_policy_does_not_reuse_previous_response(task):
    manager, runner, client = task
    revision = review.revision(runner.job_dir)
    manager.suggest_duration(runner.job_id, revision, [1])
    folder = runner.job_dir/duration_review.DIRECTORY
    [record] = folder.glob('1-*.json')
    receipt = json.loads(record.read_bytes())
    assert receipt['identity'].pop('candidate_policy') == duration_review.CANDIDATE_POLICY_VERSION
    older = folder/f"1-{digest(receipt['identity'])}.json"
    record.rename(older)
    review.atomic_json(older, receipt)
    before = older.read_bytes()
    manager.suggest_duration(runner.job_id, revision, [1])
    assert len(client.requests) == 2 and older.read_bytes() == before
    manager.suggest_duration(runner.job_id, revision, [1])
    assert len(client.requests) == 2


@pytest.mark.parametrize('source,saved,name,shorter', [
    ('Nadia Petrov opened the gate.', '天刚亮，娜迪娅·彼得罗夫亲手把沉重的大门给打开了。',
     '娜迪娅·彼得罗夫', '娜迪娅·彼得罗夫打开门。'),
    ('Theo Schmidt proposed the change.', '当时，提奥·施密特提出了一个重要的改进方案。',
     '提奥·施密特', '提奥·施密特提出改进。'),
    ('Ana Gomez led the team.', '会议期间，安娜·戈麦斯带领整个小组完成了这次研究。',
     '安娜·戈麦斯', '安娜·戈麦斯带领研究。'),
    ('Marina left the building.', '玛丽娜·帕帕多普洛斯随后从大厅的门口慢慢离开了。',
     '玛丽娜·帕帕多普洛斯', '玛丽娜·帕帕多普洛斯走了。'),
    ('Fernando proposed a change.', '费尔南多·阿尔瓦雷斯·德·托莱多提出了一个性质相同的方案。',
     '费尔南多·阿尔瓦雷斯·德·托莱多', '费尔南多·阿尔瓦雷斯·德·托莱多提出方案。'),
    ('My name is Alice.', '大家好，我的名字是爱丽丝。', '爱丽丝', '爱丽丝。'),
    ('Peter is here.', '彼得·冯·德尔·莱恩。', '彼得·冯·德尔·莱恩', None),
])
def test_prompt_and_candidate_share_name_boundaries_without_absorbing_predicates(task,source,saved,name,shorter):
    from yt2zh.text_review import reviewed_person_names
    _, runner, client = task
    result = reviewed_person_names(source,saved)
    assert result.names == (name,) and not result.uncertain
    client.response = '好。'
    runner.backends.translator.suggest_duration(source_text=source,text_zh=saved,available_seconds=2,
                                                target_units=8,fixed_terms=[],context={})
    prompt = client.requests[-1][1][-1]['content']
    assert prompt.split('已校对的完整姓名保持：',1)[1].splitlines()[0] == name
    seg = {'id':1,'start':0,'end':2,'text':source,'text_zh':saved}
    if shorter:
        assert duration_review._present(seg,shorter,[],None)['text_zh'] == shorter
    altered = [name.split('·')[0][:2]+'。', '林娜·索尔。']
    if '·' in name:
        altered.append(name+'森。')  # An extended surname still contains the entire original substring.
    for changed in altered:
        rejected = duration_review._present(seg,changed,[],None)
        assert rejected['text_zh']==saved and any('完整人名' in message for message in rejected['issues'])


def test_unknown_name_extent_requires_manual_review_and_never_prompts_a_guessed_full_name(task):
    from yt2zh.text_review import reviewed_person_names
    _, runner, client = task
    source = 'Lara Novak prepared the package.'
    saved = '拉拉·诺瓦克把斑驳老木盒里的陈年信件分成了三整摞。'
    result = reviewed_person_names(source,saved)
    assert result.uncertain and result.names == ()
    client.response = '拉拉整理了信件。'
    runner.backends.translator.suggest_duration(source_text=source,text_zh=saved,available_seconds=2,
                                                target_units=8,fixed_terms=[],context={})
    prompt = client.requests[-1][1][-1]['content']
    assert '已校对的完整姓名保持：' not in prompt and '人名边界' in prompt
    seg = {'id':1,'start':0,'end':2,'text':source,'text_zh':saved}
    rejected = duration_review._present(seg,client.response,[],None)
    assert rejected['text_zh']==saved and any('人工核对完整姓名' in message for message in rejected['issues'])
