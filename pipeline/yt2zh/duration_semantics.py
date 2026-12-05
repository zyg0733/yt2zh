"""Bounded source-backed predicate and authorship constraints, not a semantic judge."""
from __future__ import annotations

from dataclasses import dataclass
import re

KANA_RUN = re.compile(r'[\u3041-\u3096\u3099-\u309f\u30a1-\u30fa\u30fc-\u30ff\u31f0-\u31ff\uff66-\uff9f]+')
_HANGUL_RUN = re.compile(r'[\u1100-\u11ff\u3130-\u318f\ua960-\ua97f\uac00-\ud7ff]+')


def introduced_kana(source: str, saved: str, candidate: str) -> bool:
    allowed = set(KANA_RUN.findall(source)) | set(KANA_RUN.findall(saved))
    return bool(set(KANA_RUN.findall(candidate)) - allowed)


def introduced_hangul(source: str, saved: str, candidate: str) -> bool:
    allowed = set(_HANGUL_RUN.findall(source)) | set(_HANGUL_RUN.findall(saved))
    return bool(set(_HANGUL_RUN.findall(candidate)) - allowed)


@dataclass(frozen=True)
class Action:
    label: str
    forms: str
    chinese: str


_ACTIONS = (
    Action('发布', r'publish(?:es|ed|ing)?', r'发布|发表|公布|刊发|刊登|出版|发行|公开'),
    Action('发送', r'send(?:s|ing)?|sent', r'发送|发给|寄送|传送|传给|送出|寄给'),
    Action('删除', r'delet(?:e|es|ed|ing)', r'删除|删去|删掉|移除|清除|抹去'),
    Action('保存', r'sav(?:e|es|ed|ing)', r'保存|存储|存下|存入|储存|存档'),
    Action('记录', r'record(?:s|ed|ing)?|log(?:s|ged|ging)?', r'记录|录下|录制|记下|记载|录入'),
    Action('展示', r'show(?:s|ed|ing|n)?|display(?:s|ed|ing)?|exhibit(?:s|ed|ing)?', r'展示|展出|显示|呈现|出示|展览'),
    Action('测试', r'test(?:s|ed|ing)?', r'测试|检验|测验|试验|试了|测了'),
    Action('测量', r'measur(?:e|es|ed|ing)', r'测量|测定|量了|量出|测出'),
    Action('替换', r'replac(?:e|es|ed|ing)', r'替换|换成|换作|取代|换为|换掉'),
)
_PREDICATE = r'(?:\b(?:can|could|may|might|must|should|will|would|we|they|you|i|he|she|it|to|do|does|did)\s+(?:not\s+)?(?:[a-z]+ly\s+){0,2})'
_OPEN_IF = re.compile(r'\bif\b[^.!?]*?(?:—|…|\.{3}|-)\s*$', re.I)
_CONDITION_ZH = re.compile(r'前提是|如果|假如|要是|倘若|若')

# Source- and draft-grounded constraints for short translation. A trailing
# "because it is..." cannot be rounded off into a complete statement when the
# next spoken cue contains the reason. Economic feasibility is a comparison
# dimension, not just emphasis ("more than ever").
_OPEN_CAUSE = re.compile(r"\bbecause(?:\s+(?:it|that|this|they|we|you|he|she)(?:['’](?:s|re)|\s+(?:is|are|was|were))?)?[\s.?!…—-]*$", re.I)
_SAVED_CAUSE = re.compile(r"(?:因为|由于)[^，。！？；,!?;]{0,8}[。.…—-]*$")
_ECONOMIC = re.compile(r"\b(?:economical(?:ly)?|afford(?:able|ably|ability|ed)?|cost[- ]effective(?:ness)?|too expensive)\b", re.I)
_COST_ZH = re.compile(r"成本|负担|划算|经济|便宜|昂贵|费用|价格|开销|出得起|付得起|付不起|太贵|省钱")


def compact_fact_constraints(source, saved):
    """Return only facts evidenced in both original and existing translation."""
    tail = _SAVED_CAUSE.search(saved) if _OPEN_CAUSE.search(source) else None
    has_cost = bool(_ECONOMIC.search(source) and _COST_ZH.search(saved))
    return (tail.group().rstrip("。.…—-") if tail else "", has_cost)


_PAST_COST_COMPARISON = re.compile(
    r"\s+to (?:a |an )?(?:(?:much|far|substantially) )?(?:greater|larger|wider|higher) "
    r"(?:degree|extent|scale|level) than (?:used to be|(?:was|were)(?: previously| once| formerly)?) "
    r"(?:economical|affordable|cost[- ]effective)[.!]?$", re.I)


def comparison_for_dubbing(source: str, saved: str) -> str:
    """Express an explicit historical cost ceiling as two short predicates.

    Short source windows can start with the bare causative left by the prior
    subject. Only resolve its modality when the saved translation independently
    supports it. User-edited Chinese never goes through this normalization.
    """
    if not _COST_ZH.search(saved):
        return source
    return _separate_past_limit(source, re.search(r"我们(?:得以|能够|可以|能)", saved) is not None)


def comparison_after_subject(source: str, previous: str) -> str:
    # A bare opening after a subordinate subject is a causative continuation.
    # A freestanding invitation or quotation retains its own mood.
    if not (re.match(r"^Let us ", source, re.I) and re.search(
            r"\b(?:because|since)\s+(?:(?:the|these|those|our|their)\s+)?[a-z]+s[.,… ]*$", previous, re.I)):
        return source
    return _separate_past_limit(source, True)


def _separate_past_limit(source: str, declarative: bool) -> str:
    match = _PAST_COST_COMPARISON.search(source.strip())
    if not match:
        return source
    clause = source.strip()[:match.start()]
    if re.search(r"\b(?:not|never|if|unless|whether|might|couldn't|cannot)\b", clause, re.I):
        return source
    if declarative and re.match(r"^Let us ", clause, re.I):
        clause = "We can " + clause[7:]
    return clause + " on a larger scale. Previously, doing that much cost too much."


def retains_compact_cost(candidate):
    return bool(_COST_ZH.search(candidate))


def required_actions(source: str) -> tuple[Action, ...]:
    # Protect only explicit predicates in the complete main clause. Quoted
    # titles and bare noun forms ("the test", "a record") are not predicates.
    text = re.split(r'\bif\b', source, maxsplit=1, flags=re.I)[0]
    text = re.sub(r'"[^"\n]*"|“[^”\n]*”', '', text)
    return tuple(action for action in _ACTIONS
                 if re.search(_PREDICATE + '(?:' + action.forms + r')\b', text, re.I))


def action_issues(source: str, candidate: str) -> list[str]:
    prefix = _CONDITION_ZH.split(candidate, maxsplit=1)[0] if _OPEN_IF.search(source) else candidate
    actions = required_actions(source)
    issues = ['候选遗漏了主句动作：' + a.label for a in actions if not re.search(a.chinese, prefix)]
    main = re.split(r'\bif\b', source, maxsplit=1, flags=re.I)[0]
    capability = any(re.search(r'\b(?:can|could|may|might)\s+(?:not\s+)?(?:[a-z]+ly\s+){0,2}(?:' + a.forms + r')\b', main, re.I) for a in actions)
    if (capability
            and not re.search(r'可|能|也许|或许|有望|得以', prefix)):
        issues.append('候选遗漏了动作的能力或可能性限定')
    return issues


def authorship_objects(source: str, fixed_terms: list[dict]) -> tuple[str, ...]:
    """Only unambiguous, subjectless co-author of/to identifier lists."""
    match = re.fullmatch(r'\s*(?:a\s+)?co[-\s]?authors?\s+(?:of|to)\s+(.+?)\s*[.!?]?\s*', source, re.I)
    if not match:
        return ()
    parts = re.split(r'\s*(?:[,;、&]|\band\b)\s*', match[1].rstrip('.!?'), flags=re.I)
    if not 1 <= len(parts) <= 8 or any(not re.fullmatch(r'[A-Za-z][A-Za-z0-9]*(?:[-.][A-Za-z0-9]+)*', p)
            or not (p.isupper() or any(c.isupper() or c.isdigit() for c in p[1:])) for p in parts):
        return ()
    return tuple(next((t['zh'] for t in fixed_terms if t['en'].casefold() == p.casefold()), p) for p in parts)


def authorship_issues(source: str, candidate: str, fixed_terms: list[dict]) -> list[str]:
    objects = authorship_objects(source, fixed_terms)
    if not objects:
        return []
    works = r'\s*(?:、|,|，|和|与|及|以及|&)\s*'.join(map(re.escape, objects))
    verb_object = re.search(r'(?:合著|合写|共同创作|共同开发|联合开发)(?:了|过)?\s*' + works, candidate)
    owner_role = re.search(works + r'\s*(?:的)?(?:合著者|共同作者|联合作者|共同开发者|作者之一)', candidate)
    if not verb_object and not owner_role:
        return ['候选没有明确表达作者创作这些作品的关系，不能把作品列为作者或合作者']
    return []


def semantic_prompt_lines(source: str, fixed_terms: list[dict]) -> str:
    # This translation model can treat another language name, even in a
    # prohibition, as a target-language cue. Keep the generation instruction
    # positive; script rejection is enforced locally on the actual response.
    lines = ['所有普通文字均译为中文，专名使用固定拼写。']
    actions = required_actions(source)
    if actions:
        lines.append('主句必须保留动作：' + '、'.join(a.label for a in actions) + '；连同动作对象和可/能等限定保留，不能只剩名词。')
        lines.append('条件尾句不能代替主句动作，不把主句动作移到条件中。')
    objects = authorship_objects(source, fixed_terms)
    if objects:
        lines.append('以下是被创作的作品，不是作者：' + '、'.join(objects) + '。')
        lines.append('使用清楚的动宾结构，可写：合著' + '、'.join(objects) + '。不要写成作者是这些作品，或与这些作品合作。')
    return '\n'.join(lines)
