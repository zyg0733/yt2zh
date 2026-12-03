"""Role routing, protected facts and auditable interrupted-clause composition."""
import json
from pathlib import Path

import pytest

from test_duration_review import task, RecordingClient, RecordingTranslator
from yt2zh import duration_review, review
from yt2zh.backends.base import AuditedDurationText
from yt2zh.backends.omlx_client import OmlxError
from yt2zh.backends.omlx_translate import OmlxTranslate
from yt2zh.duration_prompt import build_duration_prompt
from yt2zh.request_state import RequestReplayBlocked, digest
from yt2zh.runtime import stage_admission, stage_model_bindings
from yt2zh.schemas import JobOptions


class RewriteClient(RecordingClient):
    def chat_completions(self, messages, model, **kwargs):
        key = digest([model, messages, kwargs])
        attempt = self.request_observer(dict(phase='prepared', request_key=key, role='rewrite',
            input_hash=digest(messages), config_hash=digest(model)))
        def event(phase): self.request_observer(dict(phase=phase,request_key=key,attempt_id=attempt))
        event('sent'); self.requests.append((model,messages))
        if self.failure:
            event(self.failure)
            raise OmlxError('fixture',execution_state=self.failure)
        event('received')
        return {'choices':[{'finish_reason':'stop','message':{'content':self.response}}]}


def attach(runner):
    runner.options.services.roles['rewrite'] = runner.options.services.roles['translate'].model_copy(
        update={'model_id':'rewrite-only-model','temperature':.3,'context_output':None})
    runner._save()
    client = RewriteClient()
    runner.backends.rewriter = OmlxTranslate('rewrite-only-model',client=client,rewrite_model='rewrite-only-model',temperature=.3)
    runner._bind_backend_cancellation()
    return client


def test_explicit_candidate_uses_configured_rewrite_role_and_reuses_durable_response(task):
    manager, runner, main = task; rewrite = attach(runner)
    value = manager.suggest_duration(runner.job_id,review.revision(runner.job_dir),[1])
    assert len(rewrite.requests)==1 and not main.requests
    assert rewrite.requests[0][0]=='rewrite-only-model'
    assert value['candidates'][0]['text_zh']==rewrite.response
    assert manager.suggest_duration(runner.job_id,value['revision'],[1])==value
    assert len(rewrite.requests)==1
    assert [(x['stage'],x['role'],x['state']) for x in runner.requests._data['attempts']]==[('translate','rewrite','completed')]
    [p]=(runner.job_dir/duration_review.DIRECTORY).glob('*.json')
    assert json.loads(p.read_bytes())['identity']['role']=='rewrite'


def test_explicit_new_revision_can_reexecute_known_saved_response_even_when_wire_is_identical(task):
    manager,runner,_=task;client=attach(runner);first=manager.get_review(runner.job_id)
    manager.suggest_duration(runner.job_id,first['revision'],[1])
    edits=[dict(id=r['id'],text_zh=r['text_zh']+'新说明' if r['id']==2 else r['text_zh']) for r in first['segments']]
    second=manager.save_review(runner.job_id,first['revision'],edits)
    manager.suggest_duration(runner.job_id,second['revision'],[1])
    assert len(client.requests)==2 and client.requests[0]==client.requests[1]
    manager.suggest_duration(runner.job_id,second['revision'],[1])
    assert len(client.requests)==2


@pytest.mark.parametrize('outcome',['unknown','received','rejected'])
def test_rewrite_failure_never_silently_calls_main_provider(task,outcome):
    manager,runner,main=task; rewrite=attach(runner)
    revision=review.revision(runner.job_dir)
    if outcome=='received':rewrite.response='解释：不是译文'
    else:rewrite.failure=outcome
    with pytest.raises((review.ReviewError,RequestReplayBlocked)):
        manager.suggest_duration(runner.job_id,revision,[1])
    assert len(rewrite.requests)==1 and not main.requests
    if outcome!='rejected':
        # Switching roles/configuration cannot circumvent a sent/unknown or lost
        # received response. This tests the stable operation, not just wire hashes.
        runner.backends.rewriter=None
        with pytest.raises(RequestReplayBlocked):manager.suggest_duration(runner.job_id,revision,[1])
        assert not main.requests


@pytest.mark.parametrize('outcome',['unknown','received'])
def test_adding_rewriter_does_not_resend_uncommitted_main_candidate(task,outcome):
    manager,runner,main=task;revision=review.revision(runner.job_dir)
    if outcome=='received':main.response='解释：无效响应'
    else:main.failure=outcome
    with pytest.raises((review.ReviewError,RequestReplayBlocked)):
        manager.suggest_duration(runner.job_id,revision,[1])
    rewrite=attach(runner)
    with pytest.raises(RequestReplayBlocked):manager.suggest_duration(runner.job_id,revision,[1])
    assert len(main.requests)==1 and not rewrite.requests


def make_prompt(source,saved,units=2,terms=()):
    return build_duration_prompt(source_text=source,text_zh=saved,available_seconds=1,
                                 target_units=units,fixed_terms=list(terms),context={})


def test_impossible_budget_does_not_delete_name_identifier_or_question_action():
    p=make_prompt('Why should they listen to us?','为什么他们要认真听我们讲这些内容呢？')
    assert p.budget>=5 and p.input_mode=='saved'
    p=make_prompt('I am Nadia Petrov.','我是娜迪娅·彼得罗夫。',1)
    assert p.budget>=9 and 'Nadia Petrov:娜迪娅·彼得罗夫' in p.text
    p=make_prompt('After RLHF, use API.','在RLHF之后，我们将会使用这个接口。',1,[{'en':'api','zh':'接口'}])
    assert 'RLHF:RLHF' in p.text and 'api:接口' in p.text and 'API:API' not in p.text


def test_numeric_spellings_are_locked_without_duplicating_identifier_digits():
    p=make_prompt('Use GPT-4 for 100% of 15 readings.','使用GPT-4来处理100%的15条读数。',20)
    assert '100%:100%' in p.text and '15:15' in p.text
    assert '\n4:4' not in p.text and 'GPT-4:GPT-4' in p.text


def test_prompt_uses_one_reduction_within_unchanged_estimated_ceiling():
    p=make_prompt('The complete result needs a brief explanation.', '这是需要非常详细地解释清楚的一项完整结果。'*3,30)
    assert p.budget == 30  # Do not impose a second reduction below the provided timing ceiling.


@pytest.mark.parametrize('response,valid',[('用RLHF。',True),('用RHF。',False)])
def test_saved_corrected_identifier_is_not_replaced_by_raw_asr_spelling(response,valid):
    source='We use RHF.';saved='我们正在使用校订过的RLHF。'
    p=make_prompt(source,saved,10)
    assert p.input_mode=='saved' and 'RLHF:RLHF' in p.text and 'RHF:RHF' not in p.text
    result=duration_review._present(dict(id=1,start=0,end=2,text=source,text_zh=saved),response,[],None)
    assert result['text_zh']==(response if valid else saved)


def test_source_abbreviation_expanded_to_chinese_still_cannot_lose_its_identity():
    source='Use AI and RLHF.';saved='使用AI和人类反馈强化学习。'
    result=duration_review._present(dict(id=1,start=0,end=2,text=source,text_zh=saved),'只用AI。',[],None)
    assert result['text_zh']==saved and any('RLHF' in note for note in result['issues'])


@pytest.mark.parametrize('adverb,tail',[('purely','若纯粹……'),('solely','若仅……'),('only','若只是……'),('entirely','若完全……')])
def test_missing_condition_is_kept_after_generated_prefix_without_inventing_object(adverb,tail):
    source=f'The result would change if it were {adverb}.'
    p=make_prompt(source,'若是完全依赖电力的话，结果将会发生变化。',30)
    assert p.protected_tail==tail and f'if it were {adverb}' not in p.text.split('\n\n')[-1]
    assert p.compose('结果会变。')=='结果会变，'+tail


def test_saved_interrupted_condition_can_be_preserved_without_guessing_consent():
    p=make_prompt('We can show the drawing if the owner—','我们还是可以展出这张画，前提是画主……',20)
    assert p.protected_tail=='前提是画主……'
    assert p.compose('画仍可展出。')=='画仍可展出，前提是画主……'
    unsafe=make_prompt('We can show the drawing if the owner—','我们可以展画，只要主人同意……',20)
    assert not unsafe.protected_tail


@pytest.mark.parametrize('source,saved,name',[
    ('Lena Ortiz tested it at -2 °C.','莉娜·奥尔蒂斯在-2摄氏度测试。','莉娜·奥尔蒂斯'),
    ('Min Jae tested it at 2 °C.','敏·在在2摄氏度测试。','敏·在'),
    ('Min Jae likes heat.','敏·在。','敏·在'),
])
def test_numeric_locative_is_not_part_of_a_full_name(source,saved,name):
    from yt2zh.text_review import reviewed_person_names
    assert reviewed_person_names(source,saved).names==(name,)


def test_raw_prefix_and_assembled_sentence_are_saved_and_cache_audit_is_validated(task):
    manager,runner,_=task;client=attach(runner)
    review.new_translation(runner.job_dir/review.TRANSLATION,{'terms':{},'segments':[
        {'id':1,'start':0.,'end':4.,'text':'It changes if it were purely.',
         'text_zh':'如果它完全依靠电力的话，整个过程就会发生很大的变化。'}]})
    client.response='结果会变。';revision=review.revision(runner.job_dir)
    value=manager.suggest_duration(runner.job_id,revision,[1])
    assert value['candidates'][0]['text_zh']=='结果会变，若纯粹……'
    [path]=(runner.job_dir/duration_review.DIRECTORY).glob('*.json')
    receipt=json.loads(path.read_bytes())
    assert receipt['response_audit']['raw_text']=='结果会变。'
    assert receipt['response_audit']['adopted_text']=='结果会变，若纯粹……'
    receipt['response_audit']['raw_text']='改动过的响应'
    review.atomic_json(path,receipt)
    with pytest.raises(review.ReviewError,match='处理记录'):
        manager.suggest_duration(runner.job_id,revision,[1])
    assert len(client.requests)==1


@pytest.mark.parametrize('source,saved,candidate,valid',[
    ('Try RLHF now.','我们现在来尝试一下RLHF这个方法。','试试RL。',False),
    ('Use 4 °C for 12 hours.','请放在4摄氏度的环境里保持整整12个小时。','4摄氏度放12小时。',True),
    ('Use 4 °C for 12 hours.','请放在4摄氏度的环境里保持整整12个小时。','12摄氏度放4小时。',False),
    ('Keep it at -2 °C.','我们需要将它保存在-2摄氏度的环境里。','存于2摄氏度。',False),
    ('Keep it at -2 °C.','我们需要将它保存在-2摄氏度的环境里。','存于零下2摄氏度。',True),
    ('Use 8 minutes, not 4.','请使用8分钟时间而不是使用4分钟的时间。','8分钟，不用4分钟。',True),
    ('Not only A, but also B.','我们不仅需要A，还需要另外的B。','不愿A，要B。',False),
    ('Not only A, but also B.','我们不仅需要A，还需要另外的B。','不只A，还有B。',True),
    ('Not all students agree.','并不是所有的学生都会表示同意。','学生都不同意。',False),
    ('Not all students agree.','并不是所有的学生都会表示同意。','并非所有学生同意。',True),
    ('It is not a clinic.','这个地方其实不是一家诊所。','还不是诊所。',False),
    ('It is not a clinic yet.','这个地方目前还不是一家诊所。','还不是诊所。',True),
    ('Co-author of the manual.','我是这部手册的联合创作作者。','与手册的合著者。',False),
    ('Co-author of the manual.','我是这部手册的联合创作作者。','手册合著者。',True),
    ('Co-author to GPT-4, ChatGPT.','我是GPT-4和ChatGPT的联合作者。','共同作者：GPT-4、ChatGPT。',False),
    ('Why should you listen to me?','为什么你们要听我的呢？','信我？',False),
    ('Why should you listen to me?','为什么你们要听我的呢？','为何信我？',False),
    ('Why should you listen to me?','为什么你们要听我的呢？','为何听我？',True),
    ('Why should you listen to me?','为何听我的？','为何听？',False),
    ('Why should you listen to me?','为什么要听我的话？','我为何听？',False),
    ('Why should you listen to me?','为什么要听我说？','为何听我们？',False),
    ('Please listen to me.','请认真听听我说的话。','听我说。',True),
    ('Why should you listen to me?','为什么要认真听呢？','为何听？',True),
    ('Why should you listen to music?','为什么要听我推荐的音乐呢？','为何听音乐？',True),
    ('It changes if it were purely.','如果它完全依靠太阳能，整个过程就会发生变化。','若纯粹……结果会变。',False),
    ('We can exhibit it if the owner—','我们还是可以展示它，前提是主人……','能展出，前提是主人同意……',False),
    ('The sign is also a map.','这个标志本身同时也是一张地图。','也是地图的图案。',False),
])
def test_protected_facts_and_scopes_are_rejected_before_adoption(source,saved,candidate,valid):
    seg={'id':1,'start':0.,'end':2.,'text':source,'text_zh':saved}
    shown=duration_review._present(seg,candidate,[],None)
    assert shown['text_zh']==(candidate if valid else saved)
    assert bool(shown['issues']) is not valid


def test_scheduler_reserves_only_selected_rewriter_and_does_not_add_tts():
    options=JobOptions()
    options.services.roles['rewrite']=options.services.roles['translate'].model_copy(update={'model_id':'rewrite-only-model','context_output':None})
    assert stage_admission('translate',options,roles=['rewrite'])==(0.0,['rewrite-only-model'])
    bindings=stage_model_bindings('translate',options,roles=['rewrite'])
    assert len(bindings)==1 and bindings[0]['role']=='rewrite' and bindings[0]['model']=='rewrite-only-model'
    assert all(b['role']!='tts' for b in bindings)


@pytest.mark.parametrize('source,saved,reply,budget,issue',[
    ('What follows RLHF?','RLHF之后的发展方向是什么？','RL后续。',5,'技术标识'),
    ('I am Nadia Petrov.','我是娜迪娅·彼得罗夫。','我是娜迪娅。',6,'完整人名'),
    ('It is not only a tool.','这不仅仅是一种普通的工具。','我不要这个工具。',7,'否定范围'),
    ('Keep it at 4 °C for 12 hours.','请放4摄氏度的环境12小时。','12摄氏度4小时。',11,'单位'),
    ('Why should you listen to me?','为何听我的？','信我？',4,'原因提问'),
    ('Why should you listen to me?','为何听我的？','为何信我？',5,'动作'),
    ('Why should you listen to me?','为何听我的？','为何听？',3,'对象'),
    ('Why should you listen to me?','为何听我的？','我为何听？',4,'对象'),
    ('Why should you listen to me?','为何听我的？','为何听我？',4,None),
])
def test_measured_rewrite_uses_same_protected_facts_before_any_new_tts(source,saved,reply,budget,issue):
    class Client:
        provider,service_name='lmstudio','fixture'
        calls=0
        def chat_completions(self,*args,**kwargs):
            self.calls+=1
            return {'choices':[{'finish_reason':'stop','message':{'content':reply}}]}
    c=Client();backend=OmlxTranslate('fixture-rewrite',client=c,rewrite_model='fixture-rewrite',temperature=.3)
    if issue is None:
        assert backend.rewrite_for_duration(source,saved,budget,{}) == reply
    else:
        with pytest.raises(OmlxError,match=issue) as error:
            backend.rewrite_for_duration(source,saved,budget,{})
        assert error.value.execution_state=='invalid_response'
    assert c.calls==1
