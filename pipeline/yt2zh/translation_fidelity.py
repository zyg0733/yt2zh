"""Finite logical qualifiers shared by faithful translation and compression.

These checks expose specific source-backed differences, not semantic approval.
No sentence from a benchmark is substituted for a provider response.
"""
from __future__ import annotations

import re
import math

_NOT_ONLY = re.compile(r"\bnot\s+(?:just|only|merely|simply)\b|n['’]t\s+(?:just|only)\b", re.I)
_NEGATIVE = re.compile(r"\bnot\b|n['’]t\b|\bnever\b|\bcannot\b", re.I)
_COPULAR_NEGATIVE = re.compile(r"\b(?:is|are|was|were)\s+not\b|\b(?:isn|aren|wasn|weren)['’]t\b|\bit['’]s\s+not\b", re.I)
_WHY = re.compile(r'^\s*(?:(?:like|well|so|then|but|and|um|uh)[,\s]+)*why\b', re.I)
_CONTINUING = re.compile(
    r"\b(?:keep|keeps|kept)\s+(?:on\s+)?[a-z]+ing\b|"
    r"\bcontinu(?:e|es|ed|ing)\s+(?:to\s+)?(?:us(?:e|ing)|work(?:ing)?|"
    r"run(?:ning)?|read(?:ing)?|writ(?:e|ing)|monitor(?:ing)?|wait(?:ing)?)\b", re.I)
_DEGREE = re.compile(r'\b(?:extremely|highly|exceptionally|incredibly)\s+[a-z]+\b', re.I)
_NEAR_FREE = re.compile(r'\b(?:almost|nearly|basically|practically|virtually)\s+free\b', re.I)
_REPEATED = re.compile(r'\brepeat(?:ed(?:ly)?|ing)?\b', re.I)
_UNBOUNDED = re.compile(r'\binfinit\w*|\bunlimited\b|\bindefinit\w*|\bforever\b|\bwithout\s+limit', re.I)
_ROTE_WORK = re.compile(r'\brote\s+(?:work|tasks?|jobs?|labou?r)\b', re.I)
_TEMPORAL = re.compile(r'\b(?:every\s+time|whenever)\b', re.I)
_LISTEN_TO_ME = re.compile(r'\blisten(?:s|ed|ing)?\s+to\s+me\b', re.I)
_LISTEN_TO_SPEAKER_ZH = re.compile(r'听(?:从|取|了|过|一下)?\s*我(?![们俩])')
_LOVE = re.compile(r'\b(?:i|we|you|they)\s+(?:really\s+)?love\b', re.I)
_TOPIC_EXISTENTIAL = re.compile(r"^\s*(?:it['’]s|it\s+is|this\s+is)\s+about\s+(?:(?:like|hey|well)[,\s]+)*(?:there['’]s|there\s+is)\b",re.I)
_OPEN_TIME_ZH = re.compile(r'^\s*(?:基本上[，,]?\s*)?(?:而[，,]?\s*)?(?:每当|每次|每逢|无论何时)[^。！？!?；;\n]*(?:时|时候|期间)[…\.。\s]*$')
_MODAL_FRAGMENT = re.compile(
    r"^\s*(?i:why\s+(?:can['’]t|cannot|couldn['’]t)\s+(?:(?:like|uh|um)\s+)*)"
    r'([A-Z][A-Za-z0-9-]*(?:\s+[A-Z][A-Za-z0-9-]*)*)[?.!\s]*$')

FAITHFULNESS_RULES = (
    '先忠实翻译每个片段，再删口头填充词；主语、动作、对象、比较、程度和逻辑限定都须对应源文。'
    '上下文只帮助理解术语和指代，不能给本句增加事实、解释、动作或结论。'
    '口语片段不必成为完整句；悬空的时间/条件从句用省略号衔接，不猜补主句或省略对象。'
    '准确保留本句否定的作用范围；继续、可能、几乎等限定有实义，不能丢。'
    '重复执行不等于无限执行，近似数量/成本不改成绝对值。'
)


def modal_question_subject(source: str, fixed_terms=()) -> str | None:
    match = _MODAL_FRAGMENT.fullmatch(source)
    if match is None:
        return None
    subject = match[1]
    return next((term['zh'] for term in fixed_terms if term['en'].casefold() == subject.casefold()), subject)


def fidelity_prompt_lines(source: str, fixed_terms=()) -> str:
    lines = []
    if re.search(r'\blog\s+(?:error|odds|probability|likelihood)\b', source, re.I):
        lines.append('区分数学对数修饰与记录动作；log修饰率或概率时保留对数限定，作动词时保留记录动作，不泛化。')
    if _NOT_ONLY.search(source):
        lines.append('本句是部分或递进否定，保留“不仅/不只”的作用范围。')
    elif _COPULAR_NEGATIVE.search(source):
        if re.search(r"\b(?:is\s+not|isn['’]t)\s+about\b|\bit['’]s\s+not\s+about\b", source, re.I):
            lines.append('本句否定所讨论的话题或目的，用“不在于”保留这一否定框架，再译出被否定的具体内容。')
        else:
            lines.append('本句是普通否定，用“不是/并非”等形式表达，保留被否定的动作或对象。')
    elif _NEGATIVE.search(source):
        lines.append('保留原文被否定的动作或能力，以及对应的否定范围。')
    if _WHY.search(source):
        lines.append('本句询问原因，保留“为何/为什么”等原因提问，不能只剩是否问题。')
    if (subject := modal_question_subject(source, fixed_terms)) is not None:
        lines.append(f'本句只有主体与原因提问，缺省具体动作；保留缺省结构，可写“{subject}为何不行？”，不补出动作、其他对象或“这样”的结论。')
    if _CONTINUING.search(source):
        lines.append('本句包含继续进行的动作，保留“继续/仍然”等持续含义，不能只剩会做或能做。')
    if _DEGREE.search(source):
        lines.append('本句有明确的高程度修饰，精简时仍须表达程度，不能只剩无修饰的普通属性。')
    if _ROTE_WORK.search(source):
        lines.append('rote修饰工作或任务，指重复、例行的劳动性质，保留工作对象与重复性质；不是生产机械化，也不表示按部就班就行。')
    if _TOPIC_EXISTENTIAL.search(source):
        lines.append('这是说明话题重点的存在陈述，不是相似性比喻，保留存在的事物及其属性。')
    if _NEAR_FREE.search(source):
        lines.append('本句成本接近零，保留“几乎/基本”等近似范围。')
    if _REPEATED.search(source) and not _UNBOUNDED.search(source):
        lines.append('本句只说可重复，未保证无限次数。')
    if (re.search(r'\bcommunicat\w*\b|\btell\b|\btold\b', source, re.I)
            and re.search(r'\bshould\s+be\s+done\b', source, re.I)
            and not re.search(r'\bhow\b', source, re.I)):
        lines.append('本句传达的内容是应执行的事项，动作是把这项要求交代给别人，保留这两个语义角色。')
    return '\n'.join(lines)


def temporal_fragment(source: str, saved: str) -> bool:
    """Require both a source time conjunction and a saved open clause."""
    return bool(_TEMPORAL.search(source) and _OPEN_TIME_ZH.fullmatch(saved))


def _saved_listener_object(source: str, saved: str) -> bool:
    return bool(_LISTEN_TO_ME.search(source) and _LISTEN_TO_SPEAKER_ZH.search(saved))


def compression_structure_lines(source: str, saved: str) -> str:
    lines = []
    if temporal_fragment(source, saved):
        lines.append('已有中文是未完的时间前件；保留每次/每当的范围、考虑等动作和句末“时……”结构，只精简前件，不能续写发生了什么或都会如何。')
    if _saved_listener_object(source, saved):
        lines.append('保留听的对象“我”。可精简语气词，但说话人仍是被听的一方。')
    return '\n'.join(lines)


def compression_structure_issues(source: str, saved: str, candidate: str) -> list[str]:
    issues = []
    if temporal_fragment(source, saved) and not _OPEN_TIME_ZH.fullmatch(candidate):
        issues.append('候选改变了已保存的未完时间前件或每次范围，不能补出主句结论')
    if _saved_listener_object(source, saved) and not _LISTEN_TO_SPEAKER_ZH.search(candidate):
        issues.append('候选遗漏或改变了听的对象“我”')
    return issues


def compression_lexicon(source: str) -> dict[str, str]:
    """Small source-matched phrase senses for the model's native term slots.

    These are word/phrase senses, never complete subtitle replacements. Caller
    spellings override them; the result is still generated and checked normally.
    """
    pairs = {}
    senses = [(r'keep\s+(?:on\s+)?using', '继续用'),
              (r'keep\s+(?:on\s+)?checking', '继续检查'),
              (r'keep\s+(?:on\s+)?reading', '继续读'),
              (r'keep\s+(?:on\s+)?waiting', '继续等'),
              (r'rote\s+work', '重复劳动'),
              (r'rote\s+tasks?', '重复任务'),
              (r'rote\s+jobs?', '重复工作'),
              (r'not\s+about', '不在于'),
              (r'amalgamation', '拼合')]
    if _TEMPORAL.search(source):
        senses += [(r'every\s+time|whenever','每当'), (r'thinking\s+about|considering','考虑')]
    if _LOVE.search(source):
        senses += [(r'love','爱')]
    if _ROTE_WORK.search(source):
        senses += [(r'extremely','极其'),(r'highly','高度')]
    for pattern, zh in senses:
        for match in re.finditer(r'\b(?:' + pattern + r')\b',source,re.I):
            pairs[match.group()] = zh
    return pairs


def fidelity_issues(source: str, candidate: str, fixed_terms=()) -> list[str]:
    from yt2zh.translation_glossary import term_in_text
    def fixed_sense(pattern):
        return any(pattern.search(term['en']) and term_in_text(term['en'],source)
                   and term_in_text(term['zh'],candidate) for term in fixed_terms)
    issues = []
    if (_LOVE.search(source) and not re.search(r'爱|喜欢|喜爱|中意|乐于|钟情', candidate)
            and not fixed_sense(re.compile(r'\blove\b',re.I))):
        issues.append('候选遗漏了原文喜爱或喜欢的态度，不能只剩举例或对象名称')
    if _TOPIC_EXISTENTIAL.search(source) and re.match(r'\s*(?:就像|好像|仿佛|如同)',candidate):
        issues.append('候选把话题的存在陈述改成了相似性比喻')
    if (_NEGATIVE.search(source) and not _NOT_ONLY.search(source)
            and re.search(r'不仅|不只|不光|并非仅|并非只', candidate)):
        issues.append('原文是普通否定，候选增加了不仅或不只的递进范围')
    if (_CONTINUING.search(source)
            and not re.search(r'继续|仍|依然|接着|一直|持续|照样|照旧|还会|还在|还要|还用', candidate)):
        issues.append('候选遗漏了动作继续或持续进行的含义')
    if (_DEGREE.search(source)
            and not re.search(r'非常|极|高|很|特|十分|尤为|尤其|甚|超|相当|格外|远|巨大|剧烈', candidate)):
        issues.append('候选遗漏了原文明确的高程度限定，请核对后保留原译')
    if (_ROTE_WORK.search(source)
            and not fixed_sense(_ROTE_WORK)
            and not re.search(r'重复|反复|例行|程式|千篇一律|机械性(?:的)?(?:工作|劳动|任务)', candidate)):
        issues.append('候选遗漏了rote工作或任务的重复、例行性质，不能改成机械化或照步骤即可')
    if _NEAR_FREE.search(source) and not re.search(
            r'(?:几乎|近乎|基本|差不多|接近|趋近).{0,8}(?:免费|零|0|不花钱|不花成本|不花费用|无成本)|'
            r'(?:成本|费用|开销).{0,8}(?:几乎|近乎|基本|接近|趋近).{0,4}(?:零|0|没有)', candidate):
        issues.append('候选遗漏了接近零成本的近似限定')
    if (_REPEATED.search(source) and not _UNBOUNDED.search(source)
            and re.search(r'无限|无数次|永远|无穷', candidate)):
        issues.append('原文只说重复，候选增加了无限次数的保证')
    if (re.search(r'\b(?:every\s+time|whenever)\b', source, re.I)
            and not re.search(r'\b(?:so|same|likewise|such|case)\b', source, re.I)
            and re.search(r'都是(?:如此|这样)', candidate)):
        issues.append('候选为时间片段补出了原文没有的结论')
    if (re.search(r'\bcommunicat\w*\b|\btell\b|\btold\b', source, re.I)
            and re.search(r'\bshould\s+be\s+done\b', source, re.I)
            and not re.search(r'\bhow\b', source, re.I) and '怎么做' in candidate):
        issues.append('原文只说交代应当执行，候选增加了怎么做的方法')
    if (re.search(r'\bcommunicat\w*\b', source, re.I)
            and re.search(r'\bshould\s+be\s+done\b', source, re.I)
            and not re.search(r'告知|告诉|交代|通知|传达|沟通|转告', candidate)):
        issues.append('候选遗漏了向别人传达执行要求的动作，不能改成教学或操作')
    if (subject := modal_question_subject(source, fixed_terms)) is not None:
        name = re.escape(subject)
        why = r'(?:为何|为什么|为啥|怎么)'
        negative = r'(?:不行|不能|不可以)'
        particle = r'(?:就|也|还)?'
        if not re.fullmatch(r'\s*(?:' + name + r'\s*' + why + r'\s*' + particle + negative +
                            r'|' + why + r'\s*' + name + r'\s*' + particle + negative +
                            r'|' + name + r'\s*不行(?:在)?哪(?:里|儿|方面)?'
                            r'|' + name + r'\s*' + negative + r'(?:是)?' + why + r')[呢啊呀？?…\.\s]*', candidate):
            issues.append('原文的简短原因问句缺省动作，候选补出了内容或改变了主体')
    return issues


def saved_content_phrases(source: str, saved: str, terms=()) -> list[str]:
    """Advisory literal anchors, separate from user-fixed terminology."""
    phrases = []
    for term in terms:
        if (isinstance(term, dict) and isinstance(term.get('en'), str) and isinstance(term.get('zh'), str)
                and re.fullmatch(r'[A-Z][a-zA-Z0-9]+(?:\s+[A-Z][a-zA-Z0-9]+)+', term['en'])
                and re.search(r'(?<!\w)' + re.escape(term['en']) + r'(?!\w)', source)
                and term['zh'] in saved and 0 < len(term['zh']) <= 64):
            phrases.append(term['zh'])
    if re.search(r'\bmore\b|\bless\b', source, re.I):
        phrases.extend(match[1] for match in re.finditer(
            r'更(?:加|为)?(?:具有|具备|有|具|高的|强的|大的|高|强)?([\u3400-\u9fff]{2,6}[力性度])', saved))
    return list(dict.fromkeys(phrases))[:8]


def source_content_mappings(source: str, saved: str, terms=()) -> list[dict]:
    pairs = []
    for term in terms:
        if (isinstance(term, dict) and isinstance(term.get('en'), str) and isinstance(term.get('zh'), str)
                and re.fullmatch(r'[A-Z][a-zA-Z0-9]+(?:\s+[A-Z][a-zA-Z0-9]+)+', term['en'])
                and re.search(r'(?<!\w)' + re.escape(term['en']) + r'(?!\w)', source)
                and term['zh'] in saved and 0 < len(term['zh']) <= 64):
            pairs.append(dict(en=term['en'], zh=term['zh']))
    # Align only one explicit comparative with one nominal attribute. Never
    # guess a pairing when either side contains several competing attributes.
    english = [m.group() for m in re.finditer(r'\bmore\s+[a-z]+\b', source, re.I)
               if m.group().split()[-1].casefold() not in {'than', 'and', 'or', 'of', 'the', 'a', 'an', 'that', 'this'}]
    chinese = [m.group() for m in re.finditer(
        r'更(?:加|为)?(?:具有|具备|有|具|高的|强的|大的|高|强)?[\u3400-\u9fff]{2,6}[力性度]', saved)]
    if len(english) == len(chinese) == 1:
        pairs.append(dict(en=english[0], zh=chinese[0]))
    return pairs[:8]


def duration_feedback(raw_units: int, target_units: int, phrases: list[str]) -> str:
    feedback = ('所有普通文字用中文。请直接保留核心内容、删除铺垫插话与语气尾词。'
                f'前次响应约{raw_units}个发音单位，本句允许范围的参考上限为{target_units}。'
                '完整限定优先；保留原因提问、持续动作、具体属性和已保存专名。')
    if phrases:
        feedback += '必须保留原有词组：' + '、'.join(phrases) + '。'
    return feedback


def feedback_target(target: int, observed: int, estimated_over: bool) -> int:
    if estimated_over and observed > target:
        return max(1, math.floor(target * max(.5, min(.85, target / observed))))
    return target
