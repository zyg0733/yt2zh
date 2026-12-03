"""Pure, bounded duration prompts with protected spellings and cut-off clauses."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import math
import re
import unicodedata
from collections import Counter

from yt2zh.backends.base import estimate_zh_syllables
from yt2zh.text_review import reviewed_person_names
from yt2zh.translation_glossary import term_in_text
from yt2zh.duration_semantics import authorship_objects, required_actions, semantic_prompt_lines
from yt2zh.translation_fidelity import FAITHFULNESS_RULES, fidelity_prompt_lines, compression_structure_lines, compression_lexicon

_TOKEN = re.compile(r'[A-Za-z][A-Za-z0-9]*(?:[-.][A-Za-z0-9]+)*')
_PERSON = re.compile(r"\b[A-Z][a-z]+(?:[-'][A-Z]?[a-z]+)*(?:\s+[A-Z][a-z]+(?:[-'][A-Z]?[a-z]+)*)+\b")
_NUMBER_LITERAL = re.compile(r'[+\-−]?\d+(?:,\d{3})*(?:\.\d+)?(?:\s*%)?')
_PURE_CUTOFF = re.compile(
    r"\bif\s+(?:(?:it|this|that|they|we|you|i)\s+(?:is|are|am|was|were|would\s+be)\s+)?"
    r'(?:purely|solely|only|entirely)\s*[.!?…—\-]*\s*$', re.I)
_INTERRUPTED_IF = re.compile(r'\bif\b[^.!?]*?(?:—|…|\.{3}|-)\s*$', re.I)
_SAVED_CUTOFF = re.compile(r'(?:如果|假如|要是|倘若|若|前提是)[^。！？!?]*(?:…|\.{3}|—)\s*[。.]?\s*$')
_QUANTITY = re.compile(
    r'(?<![A-Za-z0-9_.])([+\-]?\d+(?:,\d{3})*(?:\.\d+)?)\s*(?:个\s*)?'
    r'(°\s*[CF]|摄氏度|华氏度|seconds?\b|秒钟?|minutes?\b|分钟|hours?\b|小时|'
    r'percent\b|%|kilograms?\b|kg\b|公斤|千克)', re.I)


def numeric_units(text: str) -> Counter:
    """Known literal unit families only; conversions remain manual review."""
    result = Counter()
    normalized = unicodedata.normalize('NFKC', text).replace('−', '-')
    normalized = re.sub(r'(?:零下|负)\s*(?=\d)', '-', normalized)
    for value, unit in _QUANTITY.findall(normalized):
        key = re.sub(r'\s+', '', unit).casefold()
        if key in ('°c', '摄氏度'): family = 'celsius'
        elif key in ('°f', '华氏度'): family = 'fahrenheit'
        elif key.startswith('second') or key.startswith('秒'): family = 'seconds'
        elif key.startswith('minute') or key == '分钟': family = 'minutes'
        elif key.startswith('hour') or key == '小时': family = 'hours'
        elif key in ('percent', '%'): family = 'percent'
        else: family = 'kilograms'
        result[(str(Decimal(value.replace(',', '')).normalize()), family)] += 1
    return result


@dataclass(frozen=True)
class DurationPrompt:
    text: str
    budget: int
    input_mode: str
    protected_tail: str = ''

    def compose(self, received: str) -> str:
        if not self.protected_tail:
            return received
        # Keep the interruption at its source position. The model only sees and
        # translates the complete preceding clause; it cannot invent the missing
        # condition action/object. The raw prefix remains in the response audit.
        prefix = received.rstrip().rstrip('。.,，;；:：—- ')
        return prefix + '，' + self.protected_tail


def identifier_sets(source: str, saved: str) -> tuple[set[str], set[str]]:
    reviewed = {token for token in _TOKEN.findall(saved) if len(token) > 1 and term_in_text(token, saved)}
    original = {token for token in _TOKEN.findall(source) if len(token) > 1 and term_in_text(token, source)
                and (token.isupper() or any(c.isupper() for c in token[1:]) or token in reviewed)}
    return original, reviewed


def retained_identifiers(source: str, saved: str) -> set[str]:
    original, reviewed = identifier_sets(source, saved)
    # Do not infer an alias pair. When saved text actually has different spellings,
    # freeze its literal identifiers rather than resurrecting raw ASR spellings.
    # Merely expanding a source abbreviation to Chinese is not a spelling change.
    if original - reviewed and reviewed - original:
        return reviewed
    return original | reviewed


def protected_spellings(source: str, saved: str, fixed_terms: list[dict]) -> tuple[dict[str, str], tuple[str, ...], bool]:
    spellings = {term['en']: term['zh'] for term in fixed_terms}
    for token in sorted(retained_identifiers(source, saved), key=str.casefold):
        if not any(key.casefold() == token.casefold() for key in spellings):
            spellings[token] = token
    people = reviewed_person_names(source, saved)
    names_en = _PERSON.findall(source)
    if len(names_en) == len(people.names):
        for en, zh in zip(names_en, people.names):
            if not any(key.casefold() == en.casefold() for key in spellings):
                spellings[en] = zh
    covered = []
    for en in spellings:
        if term_in_text(en, source):
            covered.extend(match.span() for match in re.finditer(re.escape(en), source))
    for match in _NUMBER_LITERAL.finditer(source):
        if any(start <= match.start() and match.end() <= end for start, end in covered):
            continue
        literal = match.group().strip()
        if (literal.startswith(('-', '−')) and match.start() and
                re.fullmatch('[A-Za-z0-9_]', source[match.start()-1])):
            literal = literal[1:]
        spellings.setdefault(literal, literal)
    return spellings, people.names, people.uncertain


def build_duration_prompt(*, source_text: str, text_zh: str, available_seconds: float,
                          target_units: int, fixed_terms: list[dict], context: dict) -> DurationPrompt:
    spellings, names, uncertain = protected_spellings(source_text, text_zh, fixed_terms)
    fixed_units = sum(estimate_zh_syllables(text) for text in set(spellings.values()) | set(names))
    current_units = estimate_zh_syllables(text_zh)
    # One advisory compression target, bounded by the unchanged safe-speed
    # projection. The former .7 then .8 reductions could force a short clause to
    # roughly half its units even when the original window allowed more speech.
    # Fact/grammar floors are not a promise that the final audio will fit.
    budget = max(1, min(target_units, math.ceil(current_units * .8)))
    budget = max(budget, fixed_units + 2 if fixed_units else 1)
    content_floor = sum(estimate_zh_syllables(phrase) for phrase in context.get('saved_phrases', []))
    if content_floor:
        budget = max(budget, content_floor + 1)
    if len(_TOKEN.findall(source_text)) >= 4:
        budget = max(3, budget)
    elif re.search(r"\bnot\b|n['’]t\b|\bnever\b", source_text, re.I):
        budget = max(3, budget)

    source = source_text
    tail = ''
    cutoff = _PURE_CUTOFF.search(source_text)
    if cutoff and source_text[:cutoff.start()].strip(' ,;:.'):
        source = source_text[:cutoff.start()].rstrip(' ,;:.')
        adverb = re.findall(r'purely|solely|only|entirely', cutoff.group(), re.I)[-1].casefold()
        tail = {'purely':'若纯粹……', 'solely':'若仅……', 'only':'若只是……', 'entirely':'若完全……'}[adverb]
    else:
        interrupted = _INTERRUPTED_IF.search(source_text)
        saved_tail = _SAVED_CUTOFF.search(text_zh)
        if (interrupted and interrupted.start() > 0 and saved_tail
                and not re.search(r'同意|愿意|答应|允许|批准|付款', saved_tail.group())):
            source = source_text[:interrupted.start()].rstrip(' ,;:.')
            tail = saved_tail.group().strip().rstrip('。.')

    # Compress the existing Chinese against source facts, rather than asking for
    # a fresh translation that can replace precise predicates with vague words.
    # Explicitly interrupted conditions still use the protected prefix path.
    original_ids, saved_ids = identifier_sets(source_text, text_zh)
    corrected_spelling = bool(original_ids - saved_ids and saved_ids - original_ids)
    lexical = compression_lexicon(source_text)
    use_saved = not tail and (corrected_spelling or not lexical)
    input_mode = 'saved' if use_saved else 'source'
    if use_saved:
        source = text_zh

    active = {en: zh for en, zh in spellings.items() if not tail or term_in_text(en, source) or zh not in tail}
    active_names = tuple(name for name in names if name not in tail)
    if lexical and not corrected_spelling and not tail:
        # Use the syllable model's trained source/term slots. One short source
        # input avoids long Chinese edit instructions and a competing draft.
        for pair in context.get('source_pairs', []):
            if term_in_text(pair['en'], source_text) and pair['zh'] in text_zh:
                active.setdefault(pair['en'],pair['zh'])
        for en, zh in lexical.items():
            if not any(term_in_text(en, key) or term_in_text(key, en) for key in active):
                active[en] = zh
        brief = f'请将以下文本翻译为中文，译文严格控制在 {budget} 个音节以内，无需凑满目标。'
        brief += '\n请严格遵循以下术语对应关系进行翻译：\n' + '\n'.join(f'{en}:{zh}' for en,zh in active.items())
        brief += ('\n保义优先；保留动作、否定、程度、数字单位及姓名。删去口吃、铺垫、重复主语和语气尾词，直接从主要内容开始。'
                  '\n所有普通文字用中文，专名依词表；只输出本句完整译文。')
        brief += '\n' + fidelity_prompt_lines(source_text, fixed_terms)
        brief += '\n' + compression_structure_lines(source_text, text_zh)
        brief += '\n' + semantic_prompt_lines(source_text, fixed_terms)
        brief += '\n\n' + source_text
        return DurationPrompt(brief,budget,'source')
    prefix_budget = max(1, budget - estimate_zh_syllables(tail))
    prefix_floor = 3 if len(_TOKEN.findall(source)) >= 4 else 1
    prefix_fixed = sum(estimate_zh_syllables(v) for v in set(active.values()) | set(active_names))
    prefix_floor = max(prefix_floor, prefix_fixed + 2 if prefix_fixed else 1)
    if required_actions(source_text):
        prefix_floor = max(prefix_floor, 5)  # predicate + modal + object, before any condition tail
    if re.search(r'\blisten(?:ing)?\s+to\b', source_text, re.I):
        prefix_floor = max(prefix_floor, 5)
    prefix_budget = max(prefix_budget, prefix_floor)
    budget = max(budget, prefix_budget + estimate_zh_syllables(tail))
    phrases = context.get('saved_phrases', [])
    prompt = f'请将以下文本翻译为中文，译文严格控制在 {prefix_budget} 个音节以内，无需凑满目标。'
    prompt += f'\n原句窗{available_seconds:.3f}秒；已有中文约{current_units}个发音单位。目标只用于精简，不授权删除事实。'
    if active:
        prompt += '\n请严格遵循以下术语对应关系进行翻译：\n' + '\n'.join(f'{en}:{zh}' for en, zh in active.items())
        prompt += '\n输出必须完整包含固定拼写：' + '、'.join(dict.fromkeys(active.values()))
    if active_names:
        prompt += '\n完整姓名必须保留：' + '、'.join(active_names)
    prompt += (
        '\n保义约束优先于音节目标；放不下完整事实时，可超目标，输出最短忠实译文。'
        '\n保留数量及对应单位、版本号、否定范围、条件、因果和作者关系。不把本句信息移到别句。'
        '\n阿拉伯数字保留原写法和正负号，百分比保留%符号，不改成“全部”“大半”等泛称。'
        '\n只翻译原文，不展开缩写、不补充解释或猜省略的对象，不为凑字扩写。'
        '\n否定当前情况不新增“还未”“不再”等时间变化，保留源文否定的具体范围。'
        '\n保留实际动作，不把听说改成信任等泛化意思。不把“是”弱化为“像”。'
        '\n保持中性原语气，不添加质问或评价。删除口头衔接和重复修饰，用自然简短口语。'
        '\n同一事实只表达一次，重复程度副词或同义重述只留一处；例如“很、很重要”可写“很重要”。'
    )
    prompt += '\n' + semantic_prompt_lines(source_text, fixed_terms)
    prompt += '\n' + FAITHFULNESS_RULES + '\n' + fidelity_prompt_lines(source_text, fixed_terms)
    prompt += '\n' + compression_structure_lines(source_text, text_zh)
    if phrases:
        prompt += '\n已有中文中的具体名词/属性请保留原词，精简周边赘词：' + '、'.join(phrases)
    prompt += ('\n只删已有中文里的铺垫、插话和赘词，保留实义名词、谓语、属性及限定，不用泛称或近义词改换原意。'
               '\n直接从核心内容开始，省去解释目的的开头和无实义语气尾词。'
               '\n精简示例：“我们依然需要把所有测量结果都保存起来”可写“仍须保存所有测量结果”，持续、义务、全部范围和保存动作均保留。')
    if re.search(r'\bco[-\s]?author', source_text, re.I):
        prompt += '\n作品是被创作的对象，不把作品当作合作者。原文未写主语的片段不补“我是”，联合作者不必重复说“之一”。'
    if use_saved:
        prompt += '\n本次只精简下方已有中文；上面的逐句逻辑限定已从源文核对，不能改变。'
        if corrected_spelling:
            prompt += '\n标识使用已保存的校对拼写，不能从原始ASR恢复不同拼写。'
    if uncertain:
        prompt += '\n姓名边界尚待人工确认，请参照已保存中文完整保留姓名：' + text_zh
    prompt += '\n直接输出本句完整译文，不要编号、引号或任何解释。\n\n' + source
    return DurationPrompt(prompt, budget, input_mode, tail)
