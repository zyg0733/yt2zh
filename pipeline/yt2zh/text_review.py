"""Bounded lexical review hints for saved translations, never correctness scores.

No model, I/O, mutation or automatic adoption. Arabic digits and a small
English/Chinese negation vocabulary are deliberately incomplete. Chinese
numerals, unit conversion, idioms and double negation may need human judgment.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import re
import unicodedata

from yt2zh.translation_glossary import term_in_text
from yt2zh.translation_fidelity import fidelity_issues

POLICY_VERSION = 2
_NUMBER = re.compile(r'[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?')
_PERCENT_SUFFIX = re.compile(r'\s*(?:%|percent\b|per cent\b)')
_NEGATION = re.compile(r"\b(?:not|no|never|neither|nor|without|cannot|nothing|nobody|nowhere|none)\b|\b[A-Za-z]+n['’]t\b", re.I)
_ZH_NEGATION = re.compile(r'不|没|无|未|非(?!常|凡)|别|勿|禁止|缺乏|避免|难以|拒绝|否')

_HAN = r'\u3400-\u9fff'
_NAME_RUN = re.compile(f'[{_HAN}·・]+')
_DOTTED_NAME = re.compile(f'[{_HAN}][·・][{_HAN}]')
_EN_NAME_INTRO = re.compile(r"\b(?:[Ii] am|[Ii]['’]m|[Mm]y name is)\s+[A-Z][a-z]")
_ZH_NAME_INTRO = re.compile('我的名字是|我的姓名是|我名叫|我叫|我是|名叫|叫作|叫做')
# These multi-character constructions can separate a transliterated name from
# the next action or an earlier introduction in an unpunctuated subtitle.
# Single characters such as 德、从、来、先 can belong inside a name.
_NAME_BOUNDARY = re.compile(
    '亲手|亲自|随后|接着|立即|立刻|已经|终于|曾经|正在|一起|以及|'
    '打开|关上|走进|走向|走出|拿起|放下|推开|接过|转身|登上|抬起|'
    '提出|担任|带领|负责|主持|参与|宣布|表示|指出|回答|建议|解释|'
    '完成|写下|创作|设计|说过|说了|走了|来了|告诉|发现|来到|离开|见到|遇见|邀请|介绍了')
_MAX_NAME_PART = 10


@dataclass(frozen=True)
class ReviewedPersonNames:
    names: tuple[str, ...]
    uncertain: bool


def reviewed_person_names(source: str, saved: str) -> ReviewedPersonNames:
    """Extract bounded name hints from reviewed Chinese. Unknown extents need a human."""
    names = []
    uncertain = False
    self_intro = _EN_NAME_INTRO.search(source) is not None
    for match in _NAME_RUN.finditer(saved):
        run = match.group()
        # A trailing 在 immediately before a numeric condition is a locative
        # marker when the source explicitly says "at <number>". Strip that one
        # grammatical marker, preserving a real name component ending in 在.
        if (run.endswith('在') and re.match(r'\s*[+\-−]?\d', saved[match.end():])
                and re.search(r'\bat\s+[+\-−]?\d', source, re.I)):
            run = run[:-1]
        if not _DOTTED_NAME.search(run) and not (self_intro and _ZH_NAME_INTRO.search(run)):
            continue
        for part in _NAME_BOUNDARY.split(run):
            intro = _ZH_NAME_INTRO.split(part)
            name = intro[-1]
            dotted = _DOTTED_NAME.search(name)
            if not dotted and not (self_intro and len(intro) > 1 and name):
                continue
            parts = re.split('[·・]', name)
            # Several short components may form one long full name. Never guess a
            # prefix of an oversized component, or promote an entire clause to a name.
            if (not dotted and len(name) < 2 or not all(1 <= len(p) <= _MAX_NAME_PART for p in parts)
                    or len(parts) > 6 or name.endswith(('了', '着', '的是'))):
                uncertain = True
            elif name not in names:
                names.append(name)
    return ReviewedPersonNames(tuple(names), uncertain)


def _normalized(text: str) -> str:
    return unicodedata.normalize('NFKC', text).casefold()


def _numbers(text: str) -> list[tuple[str, str]]:
    normalized = _normalized(text)
    values = []
    for match in _NUMBER.finditer(normalized):
        first, last = match.span()
        value = match.group().replace(',', '')
        whole, dot, fraction = value.partition('.')
        value = (whole.lstrip('0') or '0') + ('.' + fraction.rstrip('0') if dot and fraction.rstrip('0') else '')
        # Hyphens inside identifiers (GPT-4) are not numeric minus signs.
        if first and normalized[first-1] in '-−' and (first == 1 or not re.fullmatch(r'[a-z0-9_]', normalized[first-2])):
            value = '-' + value
            first -= 1
        suffix = _PERCENT_SUFFIX.match(normalized, last)
        if suffix:
            value += '%'; last = suffix.end()
        elif normalized[max(0, first-3):first] == '百分之':
            value += '%'; first -= 3
        # Evidence is a normalized display fragment, never an original offset.
        # NFKC can expand a preceding glyph; indexing the original is unsafe.
        values.append((value, normalized[first:last]))
    return values


def _evidence(values) -> list[str]:
    return list(dict.fromkeys(str(value)[:128] for value in values))[:8]


def _issue(code: str, title: str, detail: str, source, target) -> dict:
    return dict(code=code, title=title, detail=detail,
                source_evidence=_evidence(source), target_evidence=_evidence(target))


def _term_present(term: str, normalized_text: str) -> bool:
    term = ' '.join(_normalized(term).split())
    if not term:
        return False
    # English identifiers must not accidentally match inside another name.
    if term.isascii() and any(c.isalpha() for c in term):
        return bool(re.search(r'(?<![a-z0-9_])' + re.escape(term) + r'(?![a-z0-9_])', normalized_text))
    return term in normalized_text


def analyze_segment(source: str, translated: str, terms: dict | None = None) -> dict:
    """Input is the already validated saved Segment, not a live editor draft."""
    if any(not isinstance(text, str) or len(text) > 20000 or '\0' in text for text in (source, translated)):
        # Older, otherwise readable documents may exceed an advisory check's
        # bounds. Do not break GET/CLI or pretend an unexamined sentence passed.
        return {'schema_version': 1, 'scope': 'saved_translation', 'policy_version': POLICY_VERSION,
                'issues': [], 'unavailable_reason': '本句原文或译文超出本地文字检查的长度或字符范围，未分析。原文与译文保留，请人工核对。'}
    issues = []
    source_numbers, target_numbers = _numbers(source), _numbers(translated)
    if Counter(x[0] for x in source_numbers) != Counter(x[0] for x in target_numbers):
        issues.append(_issue('NUMBER_DIFFERENCE', '数字写法或数值有差异',
            '原文与译文中的阿拉伯数字、重复次数或百分比写法不同。文字数字、单位换算和自然表达可能产生提示，请对照原文核对；此项不自动判定错译。',
            [x[1] for x in source_numbers], [x[1] for x in target_numbers]))
    negations = _NEGATION.findall(source)
    if negations and not _ZH_NEGATION.search(translated):
        issues.append(_issue('NEGATION_CHECK', '否定表达需核对',
            '原文包含常见英文否定表达，译文中未发现常见中文否定标记。双重否定、词义变化或自然表达可能产生提示，请试听原声核对含义和范围。',
            negations, []))
    fixed = []
    if isinstance(terms, dict):
        fixed = terms.get('manual_terms', terms.get('terms', []) if terms.get('glossary_origin') == 'manual' else [])
        if not isinstance(fixed, list) or any(not isinstance(t, dict) or not all(isinstance(t.get(k), str) for k in ('en', 'zh')) for t in fixed):
            fixed = []
    differences = fidelity_issues(source, translated, fixed)
    if differences:
        issues.append(_issue('LOGIC_CHECK', '逻辑范围或限定需核对',
            '；'.join(d.replace('候选', '译文') for d in differences)[:480] +
            '。这是有限检查，请对照原文核对，不自动判定整句错译。', [source], [translated]))
    # Only an explicit user-fixed glossary is a requirement. Automatic guesses
    # and unknown provenance must never masquerade as user decisions.
    if isinstance(terms, dict) and ('manual_terms' in terms or terms.get('glossary_origin') == 'manual'):
        explicit_snapshot = 'manual_terms' in terms
        glossary = terms.get('manual_terms') if explicit_snapshot else terms.get('terms', [])
        if isinstance(glossary, list) and len(glossary) <= 200:
            source_terms = ' '.join(_normalized(source).split())
            target_terms = ' '.join(_normalized(translated).split())
            missing = []
            for item in glossary:
                if (not isinstance(item, dict) or any(not isinstance(item.get(k), str)
                        or not item[k].strip() or len(item[k]) > 256 or '\0' in item[k] for k in ('en', 'zh'))):
                    continue
                present = (term_in_text(item['en'], source) if explicit_snapshot
                           else _term_present(item['en'], source_terms))
                if present and not _term_present(item['zh'], target_terms):
                    missing.append(item)
            if missing:
                issues.append(_issue('FIXED_TERM_MISSING', '固定术语译法需核对',
                    '原文出现了显式固定术语，但已保存译文未包含对应译法。请核对术语、字面变化和上下文；此提示不会替换译文。约定译法：'
                    + '；'.join(x['en'][:40]+' → '+x['zh'][:40] for x in missing[:4]),
                    [x['en'] for x in missing], []))
    return {'schema_version': 1, 'scope': 'saved_translation', 'policy_version': POLICY_VERSION, 'issues': issues}
