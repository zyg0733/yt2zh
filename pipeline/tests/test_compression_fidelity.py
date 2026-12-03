"""Counterexamples for open clauses, work semantics, and bilingual task choice."""
import pytest
from yt2zh.translation_fidelity import fidelity_issues, compression_structure_issues
from yt2zh.duration_constraints import candidate_issues
from yt2zh.backends.omlx_translate import OmlxTranslate
from yt2zh.backends.omlx_client import OmlxError

@pytest.mark.parametrize('source,saved,candidate,blocked',[
 ('Whenever you consider replacing a filter.','每当考虑换滤芯时……','通常换滤芯都会这样想……',True),
 ('Whenever you consider replacing a filter.','每当考虑换滤芯时……','每当考虑换滤芯时……',False),
 ('Whenever you consider replacing a filter.','每当考虑换滤芯时……','考虑换滤芯时……',True),
 ('Every time we run the pump, the lamp turns on.','每次开泵时灯都会亮。','每次开泵，灯会亮。',False),
 ('We consider replacing a filter.','每当考虑换滤芯时……','考虑换滤芯。',False),
 ('Whenever you inspect it.','每次检查的时候……','每次检查时……',False),
])
def test_open_time_clause_requires_source_and_saved_boundary(source,saved,candidate,blocked):
 assert bool(compression_structure_issues(source,saved,candidate)) is blocked

@pytest.mark.parametrize('source,candidate,blocked',[
 ('There is extremely rote work.','这是高度重复的工作。',False),
 ('There is extremely rote work.','这是非常机械化的工作。',True),
 ('There are highly rote tasks.','这些任务极其重复。',False),
 ('There are rote tasks.','按部就班就行。',True),
 ('It uses rote learning.','采用死记硬背学习。',False),
 ('It automates mechanical work.','自动完成机械化工作。',False),
])
def test_rote_work_not_learning_or_mechanical_production(source,candidate,blocked):
 assert bool(fidelity_issues(source,candidate)) is blocked

class Client:
 provider='lmstudio';service_name='fixture'
 def __init__(self,reply):self.reply=reply;self.requests=[]
 def chat_completions(self,messages,model,**kwargs):
  self.requests.append(messages)
  return {'choices':[{'finish_reason':'stop','message':{'content':self.reply}}]}

@pytest.mark.parametrize('source,saved,body',[
 ('We would keep checking it.','说清楚点，我们仍会继续检查。','We would keep checking it.'),
 ('We should inspect it.','说清楚点，我们应该检查它。','We should inspect it.'),
 ('There is extremely rote work.','这事非常机械化。','There is extremely rote work.'),
 ('We would keep checking it.','我们会检查。','We would keep checking it.'),
])
def test_primary_uses_one_source_body_with_reviewed_spellings(source,saved,body):
 c=Client('仍会继续检查。');b=OmlxTranslate('index-translate-9b',client=c)
 b.repair_duration(source_text=source,text_zh=saved,available_seconds=2.,target_units=8,fixed_terms=[],context={},feedback='保留完整核心。')
 assert c.requests[0][0]['role']=='user'
 assert c.requests[0][0]['content'].split('【源文】\n')[1].split('\n\n')[0]==body

def test_measured_rewrite_rejects_open_clause_completion_before_audio():
 c=Client('通常想自动化都会这样想…');b=OmlxTranslate('index-homura-9b',client=c,rewrite_model='index-homura-9b')
 with pytest.raises(OmlxError,match='未完时间前件') as e:
  b.rewrite_for_duration('Whenever we consider automation.','每次考虑自动化的时候……',12,{})
 assert e.value.execution_state=='invalid_response' and len(c.requests)==1
 assert candidate_issues('Whenever we consider automation.','每次考虑自动化的时候……','通常想自动化都会这样想…',[])

@pytest.mark.parametrize('source,candidate,blocked',[
 ("It's about like hey, there's highly rote work.",'就像有项高度重复劳动。',True),
 ("It's about like hey, there's highly rote work.",'有项高度重复劳动。',False),
 ("It's about like three miles.",'大概三英里。',False),
 ('I love the tool.','比如这个工具。',True),
 ('I love the tool.','爱这工具。',False),
])
def test_topic_relation_and_attitude_not_just_keyword_length(source,candidate,blocked):
 assert bool(fidelity_issues(source,candidate)) is blocked

@pytest.mark.parametrize('raw,adopted',[
 ('我……我爱工具。','我爱工具。'),
 ('我们，我们仍须检查。','我们仍须检查。'),
 ('我认为，我应检查。','我认为，我应检查。'),
 ('他们喜欢我们，我们也喜欢他们。','他们喜欢我们，我们也喜欢他们。'),
])
def test_leading_stutter_cleanup_is_limited_and_audited(raw,adopted):
 from yt2zh.backends.omlx_translate import _duration_disfluency
 from yt2zh.backends.base import AuditedDurationText
 result=_duration_disfluency(raw,raw)
 assert result==adopted
 if raw!=adopted:
  assert isinstance(result,AuditedDurationText) and result.audit.raw_text==raw
  assert result.audit.reason=='removed_leading_pronoun_stutter'
 else: assert not isinstance(result,AuditedDurationText)

@pytest.mark.parametrize('source,candidate,terms',[
 ('There is rote work.','属于模板作业。',[{'en':'rote work','zh':'模板作业'}]),
 ('I love this.','我倾心于此。',[{'en':'love','zh':'倾心'}]),
])
def test_explicit_phrase_rendering_overrides_advisory_lexical_sense(source,candidate,terms):
 assert not fidelity_issues(source,candidate,terms)

def test_primary_stutter_cleanup_preserves_term_restoration_audit():
 from yt2zh.backends.base import AuditedDurationText
 c=Client('我……我爱Cloud Tool。');b=OmlxTranslate('index-translate-9b',client=c)
 out=b.repair_duration(source_text='I love Cloud Tool.',text_zh='我很喜欢云工具。',available_seconds=1.5,target_units=6,fixed_terms=[],context={'source_pairs':[{'en':'Cloud Tool','zh':'云工具'}]},feedback='删铺垫。')
 assert out=='我爱云工具。' and isinstance(out,AuditedDurationText)
 assert out.audit.raw_text=='我……我爱Cloud Tool。' and out.audit.restored_terms
 assert out.audit.reason.endswith('removed_leading_pronoun_stutter')

@pytest.mark.parametrize('saved,candidate,adopted',[
 ('这能无限次免费重复。','这能重复执行，成本几乎为零。','这能重复执行，成本几乎为零。'),
 ('它可反复执行，成本几乎为零。','这套系统可以反复执行，成本几乎为零。','它可反复执行，成本几乎为零。'),
])
def test_valid_semantic_repair_is_not_discarded_only_for_length(saved,candidate,adopted):
 from yt2zh.duration_review import _present
 row=dict(id=1,text='It can be repeated for nearly free.',text_zh=saved,start=0.,end=8.)
 value=_present(row,candidate,[],None)
 assert value['text_zh']==adopted
 if adopted==candidate:assert not value['issues']
 else:assert value['issues']

@pytest.mark.parametrize('source,saved,candidate,blocked',[
 ('Why cannot software be more expressive?','软件为何不能更有表现力？','软件为何不能更生动？',True),
 ('Why cannot software be more expressive?','软件为何不能更有表现力？','为何软件不能更有表现力？',False),
 ('Why cannot it be more sensitive?','为什么不能有更高的灵敏度？','为什么不能反应更快？',True),
 ('Why cannot it be more sensitive?','为什么不能有更高的灵敏度？','为何不能有更高灵敏度？',False),
])
def test_saved_nominal_attribute_guard_is_shared_with_measured_rewrite(source,saved,candidate,blocked):
 assert bool(candidate_issues(source,saved,candidate,[])) is blocked
