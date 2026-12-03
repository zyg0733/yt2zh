"""Actual regression responses plus independent predicate and relation counterexamples."""
import pytest

from yt2zh import duration_review
from yt2zh.duration_constraints import candidate_issues
from yt2zh.duration_prompt import build_duration_prompt
from yt2zh.duration_semantics import authorship_objects, required_actions
from yt2zh.backends.omlx_translate import OmlxTranslate
from yt2zh.backends.omlx_client import OmlxError
from test_homura_duration import attach
from test_duration_review import task
from test_duration_rewrite_response import local_reply_backend


@pytest.mark.parametrize('source,saved,candidate,valid',[
    ('Co-author to GPT-4, ChatGPT.','我是GPT-4和ChatGPT的联合作者。','共同作者はGPT-4とChatGPT。',False),
    ('Co-author to GPT-4, ChatGPT.','我是GPT-4和ChatGPT的联合作者。','共同作者：GPT-4、ChatGPT。',False),
    ('Co-author to GPT-4, ChatGPT.','我是GPT-4和ChatGPT的联合作者。','GPT-4和ChatGPT是合著者。',False),
    ('Co-author to GPT-4, ChatGPT.','我是GPT-4和ChatGPT的联合作者。','联合作者GPT-4、ChatGPT。',False),
    ('Co-author to GPT-4, ChatGPT.','我是GPT-4和ChatGPT的联合作者。','合著GPT-4、ChatGPT。',True),
    ('Co-author to GPT-4, ChatGPT.','我是GPT-4和ChatGPT的联合作者。','GPT-4、ChatGPT的联合作者。',True),
    ('We can publish the chart if the sponsor—','我们可以发布这张图表，前提是赞助方……','图表，前提是赞助方……',False),
    ('We can publish the chart if the sponsor—','我们可以发布这张图表，前提是赞助方……','图表，前提是赞助方发布……',False),
    ('We can publish the chart if the sponsor—','我们可以发布这张图表，前提是赞助方……','可发布图表，前提是赞助方……',True),
    ('We can publish the chart.','我们是可以发布这张图表的。','发布图表。',False),
    ('We can send the report.','我们是可以发送这份报告的。','报告。',False),
    ('We can send the report.','我们是可以发送这份报告的。','可发给他报告。',True),
    ('They delete old files.','他们会删除已经过时的旧文件。','他们处理旧文件。',False),
    ('They delete old files.','他们会删除已经过时的旧文件。','他们删掉旧文件。',True),
    ('We will save the result.','我们会把这份结果保存起来。','结果。',False),
    ('We will save the result.','我们会把这份结果保存起来。','保存结果。',True),
    ('A source.','保存的中文句子。','技術が変わる。',False),
    ('ソニー develops technology.','索尼开发技术。','ソニー开发技术。',True),
    ('ソニー develops technology.','索尼开发技术。','ソニーが开发技术。',False),
    ('A source.','保存的中文句子。','甲・乙开发技术。',True),
    ('We can publish the chart.','我们可以发布图表。','可发布图表할 수 있다。',False),
])
def test_shared_before_and_after_dubbing_constraints(source,saved,candidate,valid):
    assert bool(candidate_issues(source,saved,candidate,[])) is not valid


@pytest.mark.parametrize('source',[
    'The test is complete.', 'A record is missing.', 'Open the "Save" menu.',
    'The report has a log.', 'We like the "Publish" button.',
])
def test_titles_and_nouns_are_not_inferred_as_actions(source):
    assert required_actions(source)==()


def test_authorship_with_person_is_not_misread_as_work_list():
    assert authorship_objects('Co-author with Lena Ortiz.',[])==()
    assert authorship_objects('Co-author of the report.',[])==()
    assert authorship_objects('Co-author of BERT and T5.',[])==('BERT','T5')
    assert not candidate_issues('Co-author of BERT and T5.','我是BERT与T5的联合作者。','合著BERT、T5。',[])


def test_prompt_reserves_predicate_before_interrupted_condition_and_gives_relation():
    p=build_duration_prompt(source_text='We can publish the chart if the sponsor—',text_zh='我们可以发布这张图表，前提是赞助方……',
        available_seconds=3.8,target_units=26,fixed_terms=[],context={})
    assert p.protected_tail=='前提是赞助方……'
    assert '主句必须保留动作：发布' in p.text and '不能只剩名词' in p.text
    assert int(p.text.split('严格控制在 ')[1].split(' 个音节')[0])>=5
    p=build_duration_prompt(source_text='Co-author to GPT-4, ChatGPT.',text_zh='我是GPT-4和ChatGPT的联合作者。',
        available_seconds=2.32,target_units=13,fixed_terms=[],context={})
    assert p.input_mode=='saved' and '合著GPT-4、ChatGPT。' in p.text and '不是作者' in p.text


def test_rejected_pre_dubbing_response_is_durable_and_does_not_resend(task):
    manager,runner,_=task;client=attach(runner);client.response='这个結果は短い。'
    first=manager.get_review(runner.job_id)
    result=manager.suggest_duration(runner.job_id,first['revision'],[1])
    assert result['candidates'][0]['text_zh']==first['segments'][0]['text_zh']
    assert any('日文假名' in x for x in result['candidates'][0]['issues'])
    assert manager.suggest_duration(runner.job_id,first['revision'],[1])==result and len(client.requests)==1


@pytest.mark.parametrize('source,saved,reply,budget',[
    ('We can publish the chart if the sponsor—','我们可以发布图表，前提是赞助方……','图表，前提是赞助方……',8),
    ('Co-author to GPT-4, ChatGPT.','我是GPT-4和ChatGPT的联合作者。','GPT-4和ChatGPT是合著者。',12),
])
def test_measured_rewrite_rejects_same_failures_before_tts(source,saved,reply,budget):
    backend=local_reply_backend(reply)
    with pytest.raises(OmlxError) as error:backend.rewrite_for_duration(source,saved,budget,{})
    assert error.value.execution_state=='invalid_response' and backend.client.calls==1
