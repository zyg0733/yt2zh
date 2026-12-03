"""Lexical review hints must not masquerade as semantic judgments or edits."""
import copy

import pytest

from yt2zh.text_review import analyze_segment


def codes(source, target, terms=None):
    return [x['code'] for x in analyze_segment(source, target, terms)['issues']]


@pytest.mark.parametrize('source,target', [
    ('There are 100 items.', '有101个。'),
    ('It is 100 percent.', '是100。'),
    ('The values are 2 and 2.', '数值为2。'),
    ('Value -5.', '数值5。'),
    ('Version 3.5.', '版本3.6。'),
    ('One item.', '有2个。'),
])
def test_changed_number_surface_is_a_hint(source, target):
    assert 'NUMBER_DIFFERENCE' in codes(source, target)


@pytest.mark.parametrize('source,target', [
    ('There are 1,000 items.', '有1000个。'),
    ('It is 100 percent.', '是百分之100。'),
    ('It is 100 per cent.', '是100%。'),
    ('Model GPT-4.', '模型GPT4。'),
    ('Qwen3 uses 12 Hz.', 'Qwen3使用12Hz。'),
    ('Value 1.00.', '数值01.0。'),
    ('Value −5.', '数值-5。'),
    ('Numbers ２ and 3.', '数字3与2。'),
])
def test_equivalent_numeric_surfaces_do_not_flag(source, target):
    assert 'NUMBER_DIFFERENCE' not in codes(source, target)


@pytest.mark.parametrize('source', ["It isn't good.", "We don't agree.", "They can’t do this.",
                                    'It is not only scaling.', 'It never works.', 'Without pretraining.'])
def test_missing_common_negation_is_review_only(source):
    report = analyze_segment(source, '这个效果很好。')
    issue = next(x for x in report['issues'] if x['code'] == 'NEGATION_CHECK')
    assert issue['source_evidence'] and not issue['target_evidence']
    assert '可能' in issue['detail'] and '核对' in issue['detail']
    assert not any(k in report for k in ('passed', 'accuracy', 'score', 'approved'))


@pytest.mark.parametrize('target', ['不能只靠规模。', '这不是问题。', '从未出现。', '无需重复。', '没有办法。'])
def test_existing_negative_markers_do_not_flag(target):
    assert 'NEGATION_CHECK' not in codes('It is not a problem.', target)


def test_nonnegative_feichang_does_not_hide_a_missing_negation():
    assert 'NEGATION_CHECK' in codes('It is not good.', '它非常好。')
    assert 'NEGATION_CHECK' not in codes('The notation is clear.', '标记很清楚。')


@pytest.mark.parametrize('origin', ['automatic', 'unknown', None])
def test_model_guesses_and_unknown_terms_are_not_user_fixed(origin):
    terms = {'terms': [{'en': 'RLHF', 'zh': '旧猜名'}]}
    if origin is not None: terms['glossary_origin'] = origin
    before = copy.deepcopy(terms)
    assert 'FIXED_TERM_MISSING' not in codes('RLHF works.', '人类反馈强化学习有效。', terms)
    assert terms == before


def test_explicit_manual_term_matches_word_boundaries_and_saved_adoption():
    terms = {'glossary_origin': 'manual', 'terms': [{'en': 'AI', 'zh': '人工智能'}]}
    assert 'FIXED_TERM_MISSING' in codes('AI works.', '这种方法有效。', terms)
    assert 'FIXED_TERM_MISSING' not in codes('AI works.', '人工智能有效。', terms)
    assert 'FIXED_TERM_MISSING' not in codes('It fails.', '失败。', terms)
    issue = analyze_segment('AI works.', '这种方法有效。', terms)['issues'][0]
    assert 'AI → 人工智能' in issue['detail']
    assert issue['target_evidence'] == []  # a missing expected word is not a translated fragment


def test_bounded_hints_preserve_input_and_have_no_original_offset_claim():
    source = 'ﬃ ' + ' '.join(str(x) for x in range(100)) + ' not'
    translated = '非常好。'
    original = source, translated
    report = analyze_segment(source, translated)
    assert (source, translated) == original
    assert report['scope'] == 'saved_translation' and report['schema_version'] == 1 and report['policy_version'] == 2
    assert len(report['issues']) <= 8
    for issue in report['issues']:
        assert len(issue['source_evidence']) <= 8 and len(issue['target_evidence']) <= 8
        assert all(len(x) <= 128 for x in issue['source_evidence'] + issue['target_evidence'])
        assert 'offset' not in issue and len(issue['detail']) <= 600
    assert report['issues'][0]['source_evidence'][0] == '0'


@pytest.mark.parametrize('source,target', [(None, '译文'), ('source', None), ('x'*20001, '译文'), ('source', '\0')])
def test_out_of_scope_input_is_explicitly_unavailable_not_a_clean_result(source, target):
    result = analyze_segment(source, target)
    assert result['issues'] == [] and '未分析' in result['unavailable_reason']
    assert not any(key in result for key in ('passed', 'accuracy', 'score'))
