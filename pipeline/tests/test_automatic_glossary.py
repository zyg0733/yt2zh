"""Automatic sentence candidates cannot freeze whole translations as terms."""
import copy
import json

import pytest

from yt2zh.backends.omlx_client import OmlxError
from yt2zh.backends.omlx_translate import OmlxTranslate
from yt2zh.schemas import Segment


class Client:
    provider, service_name = 'lmstudio', 'LM Studio'

    def __init__(self, content):
        self.content, self.calls = content, []

    def chat_completions(self, messages, model, **kwargs):
        self.calls.append((messages, model, kwargs))
        return {'choices': [{'message': {'content': self.content}, 'finish_reason': 'stop'}]}


def summarize(candidates, source):
    data = {'summary': '上下文摘要。', 'terms': candidates}
    client = Client(json.dumps(data, ensure_ascii=False))
    result = OmlxTranslate(client=client).summarize_terms([Segment(id=1, start=0, end=1, text=source)])
    assert len(client.calls) == 1
    assert result['glossary_origin'] == 'automatic'
    return result


SHORT_SENTENCE_CANDIDATES = [
    "I'm not afraid of the dark.",
    'Excellent.',
    'I will say that.',
    'I might speed run through this.',
    "Feel free if you don't disagree with something to yell out.",
    "It's way more fun for me if things get interactive.",
    'Otherwise, I will go through this first.',
    'Can I have like a vague show of hands of who knows what RLHF is?',
    'Oh, excellent!',
    'I might be able to skip through that part quickly and get into the interactive stuff.',
    'So.',
    'My name is Diego Almeida.',
    "I'm talking about what's next after RLHF.",
    "More accurately, I think this should be called what's next after",
]


def test_all_observed_fourteen_whole_utterances_are_optional_not_fixed_terms():
    candidates = [{'en': text, 'zh': '原候选完整译文'} for text in SHORT_SENTENCE_CANDIDATES]
    result = summarize(candidates, '\n'.join(SHORT_SENTENCE_CANDIDATES))
    assert result['terms'] == []
    report = result['glossary_validation']
    assert report['candidates'] == candidates and report['candidate_count'] == 14 and report['accepted_count'] == 0
    assert report['adjustments'] == [
        {'candidate_index': index, 'action': 'omitted', 'reason': 'sentence_like_auto_candidate'}
        for index in range(14)]


@pytest.mark.parametrize('candidate', [
    'A different complete statement.', 'Do these units match?', 'Proceed!',
    '“A complete quoted statement.”', 'An utterance!)', '这是完整陈述。',
    'More generally, we use these components', 'That is your next component',
])
def test_generic_automatic_utterances_are_omitted_without_a_video_word_blacklist(candidate):
    result = summarize([{'en': candidate, 'zh': '完整话语'}], candidate)
    assert result['terms'] == []
    assert result['glossary_validation']['adjustments'][0]['reason'] == 'sentence_like_auto_candidate'


@pytest.mark.parametrize('candidate,translation', [
    ('Reinforcement Learning from Human Feedback', '人类反馈强化学习'),
    ('human-in-the-loop tasks', '人在回路任务'),
    ('RLHF', '人类反馈强化学习'), ('ChatGPT', 'ChatGPT'),
    ('OpenAI', 'OpenAI'), ('New York', '纽约'),
    ('U.S.', '美国'), ('D.C.', '哥伦比亚特区'), ('U.S.A.', '美国'),
    ('I/O subsystem architecture', '输入输出子系统架构'),
])
def test_true_grounded_technical_phrases_names_brands_and_dotted_abbreviations_survive(candidate, translation):
    term = {'en': candidate, 'zh': translation}
    result = summarize([term], f'This source includes {candidate} and other topics.')
    assert result['terms'] == [term] and 'glossary_validation' not in result


def test_sentence_filter_does_not_make_an_ungrounded_technical_phrase_valid():
    result = summarize([{'en': 'Reinforcement Learning from Human Feedback', 'zh': '人类反馈强化学习'}], 'Only RLHF occurs here.')
    assert result['terms'] == []
    assert result['glossary_validation']['adjustments'][0]['reason'] == 'not_in_source'


@pytest.mark.parametrize('present', [True, False])
def test_manually_supplied_sentence_term_is_still_sent_and_duration_validated(present):
    term = {'en': 'I think this should be called', 'zh': '用户固定完整话语'}
    terms = {'glossary_origin': 'manual', 'terms': [term]}
    original = copy.deepcopy(terms)
    client = Client(term['zh'] if present else '采用另一种表达')
    backend = OmlxTranslate(client=client, rewrite_model='explicit-rewrite-role')
    if present:
        assert backend.rewrite_for_duration(term['en'], term['zh'], 8, terms) == term['zh']
    else:
        with pytest.raises(OmlxError, match='遗漏固定术语'):
            backend.rewrite_for_duration(term['en'], term['zh'], 8, terms)
    assert terms == original and len(client.calls) == 1
    assert f"{term['en']} -> {term['zh']}" in client.calls[0][0][0]['content']
