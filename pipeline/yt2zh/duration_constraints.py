"""Pure conservative checks shared by pre-dubbing and measured duration rewrites."""
from __future__ import annotations
import re
import unicodedata
from yt2zh.duration_prompt import numeric_units, retained_identifiers
from yt2zh.duration_semantics import action_issues, authorship_issues, introduced_hangul, introduced_kana
from yt2zh.translation_fidelity import fidelity_issues, compression_structure_issues, saved_content_phrases
from yt2zh.text_review import analyze_segment, reviewed_person_names
from yt2zh.translation_glossary import term_in_text

_SOURCE_ACRONYM = re.compile(r'(?<![A-Za-z0-9_])(?:[A-Z]{2,}[A-Z0-9]*(?:-[A-Z0-9]+)*)(?![A-Za-z0-9_])')
_WHY_QUESTION = re.compile(r"^\s*(?:(?:so|then|and|but|well|like|uh|um)[,\s]+)*why\b", re.I)
_MARKED_WHY = re.compile(r"\b(?:on earth|the hell|the heck|the fuck|dare|not)\b|n['’]t\b", re.I)
_CONFRONTATIONAL = ('凭什么', '有什么资格', '有何资格', '怎么敢', '竟敢', '难道')
_COAUTHOR = re.compile(r'\bco[-\s]?author(?:s|ed|ing)?\b', re.I)
_COLLABORATIVE_AUTHORSHIP = re.compile(
    r'合著|合写|共著|合编|作者之一|(?:共同|联合|合作|参与|一起)(?:作者|著者|主创|创作|撰写|编写|执笔|编著|写作|写成|写了)')
_PRESENT_NEGATION = re.compile(r"^\s*(?:it|this|that)(?:\s+is\s+not|\s+isn['’]t|['’]s\s+not)\b", re.I)
_TIME_CHANGE = re.compile(r"\b(?:now|yet|already|still|formerly|previously|anymore|any\s+(?:more|longer)|no longer|used to)\b", re.I)
_ENDED_STATE = re.compile(
    r'不再是|(?:已经|早已|早就)不是|(?:现在|如今|目前)\s*(?:已经|已)?\s*'
    r'(?:不是|并非|不属于)[^，,。！？!?；;\n]{0,64}[了啦](?=[，,。！？!?；;\s]|$)')
_UNFINISHED_IF = re.compile(
    r"\bif\s+(?:(?:it|this|that|they|we|you|i)\s+(?:is|are|am|was|were|would\s+be)\s+"
    r"(?:purely|only|solely|entirely|just)|(?:purely|solely))\s*[.!?…—\-]*\s*$", re.I)
_OPEN_CONDITION = re.compile(
    r'(?:如果|若是?|假如|假若|要是|倘若|假使|假设)\s*(?:它们?|这|那|他们|我们|你们)?\s*'
    r'(?:(?:纯粹|完全|单纯|仅仅|只是|单靠|仅靠|使用|采用|依靠|依赖|基于|'
    r'是|只|仅|全|光|用|靠|凭|有|按|就)\s*){0,8}(?:…|\.{3}|[（(]?未完)')
_INTERRUPTED_CONDITION = re.compile(r'\bif\b[^.!?]*?(?:—|…|\.{3}|-)\s*$', re.I)
_NOT_ONLY = re.compile(r"\bnot\s+(?:just|only|merely|simply)\b|n['’]t\s+(?:just|only)\b", re.I)
_NOT_ALL = re.compile(r'\bnot\s+(?:all|every|everyone|everybody|everything)\b', re.I)


def candidate_issues(source: str, saved: str, candidate: str, fixed_terms: list[dict]) -> list[str]:
    issues = []
    if any(marker not in source and marker not in saved for marker in re.findall(r'\{v\d+\}', candidate)):
        issues.append('候选包含未能回填的内容占位符，已保留原译')
    if introduced_kana(source, saved, candidate):
        issues.append('候选引入原文没有的日文假名，已保留原译')
    if introduced_hangul(source, saved, candidate):
        issues.append('候选引入原文没有的韩文字符，已保留原译')
    issues.extend(action_issues(source, candidate))
    issues.extend(authorship_issues(source, candidate, fixed_terms))
    issues.extend(fidelity_issues(source, candidate, fixed_terms))
    missing_phrases = [phrase for phrase in saved_content_phrases(source, saved, fixed_terms)
                       if phrase not in candidate]
    if missing_phrases:
        issues.append('候选改换了已保存的具体名词或属性：' + '、'.join(missing_phrases))
    hints = analyze_segment(source, candidate, {'manual_terms': fixed_terms})
    # A declared complete spelling such as GPT-4 -> 生成式预训练模型四 may
    # change digit notation without changing the named entity/version. Mask only
    # fully matched, actually present term pairs for the numeric comparison.
    number_source = unicodedata.normalize('NFKC', source)
    number_candidate = unicodedata.normalize('NFKC', candidate)
    number_source = re.sub(r'(?:零下|负)\s*(?=\d)', '-', number_source)
    number_candidate = re.sub(r'(?:零下|负)\s*(?=\d)', '-', number_candidate)
    for term in fixed_terms:
        en, zh = (unicodedata.normalize('NFKC', term[key]) for key in ('en', 'zh'))
        if term_in_text(en, number_source) and term_in_text(zh, number_candidate):
            boundary = r'(?<![A-Za-z0-9_])' + re.escape(en) + r'(?![A-Za-z0-9_])' if en.isascii() else re.escape(en)
            flags = 0 if re.sub('[^A-Za-z]', '', en).isupper() else re.I
            number_source = re.sub(boundary, '固定词', number_source, flags=flags)
            number_candidate = number_candidate.replace(zh, '固定词')
    number_hints = analyze_segment(number_source, number_candidate)
    hints['issues'] = [hint for hint in hints['issues'] if hint['code'] != 'NUMBER_DIFFERENCE'] + [
        hint for hint in number_hints['issues'] if hint['code'] == 'NUMBER_DIFFERENCE']
    issues.extend(issue['title'] for issue in hints['issues'] if issue['code'] != 'LOGIC_CHECK')
    quantities = numeric_units(source)
    if quantities and any(numeric_units(candidate)[pair] < count for pair, count in quantities.items()):
        issues.append('候选的数值与单位对应关系需核对，已保留原译')
    if _NOT_ONLY.search(source) and not re.search(r'不(?:仅|只|光)|并非(?:仅|只)|非(?:仅|只)', candidate):
        issues.append('原文是不仅或不只是，候选没有保留这一否定范围')
    if _NOT_ALL.search(source) and not re.search(r'不全|不都是|不一定都|并非都|并非每|并非所有|不是所有|不是每|并不是每', candidate):
        issues.append('原文并非全部，不能改成全部否定或肯定')
    identifiers = retained_identifiers(source, saved)
    missing = [name for name in sorted(identifiers) if not term_in_text(name, candidate)
               and not any(term['en'].casefold() == name.casefold() and term_in_text(term['zh'], candidate) for term in fixed_terms)]
    if missing:
        issues.append('候选遗漏了姓名、品牌或技术标识：' + '、'.join(missing[:8]))
    if (_WHY_QUESTION.search(source) and not re.search(
            r'为什么|为何|为啥|何以|缘何|何故|怎么|何必|干嘛|理由|原因|凭什么|有什么资格|有何资格|(?:不行|不能).{0,2}哪', candidate)):
        issues.append('原句询问原因，候选遗漏了原因提问')
    if re.search(r'\blisten(?:ing)?\s+to\b', source, re.I) and '听' not in candidate:
        issues.append('原句包含听的动作，不能改为信任或省略动作')
    issues.extend(compression_structure_issues(source, saved, candidate))
    if (_WHY_QUESTION.search(source) and not _MARKED_WHY.search(source)
            and any(word in candidate and word not in saved for word in _CONFRONTATIONAL)):
        issues.append('原句询问原因，候选增加了质问或反问语气')
    if _COAUTHOR.search(source) and not _COLLABORATIVE_AUTHORSHIP.search(candidate):
        issues.append('原文说明了共同创作或合著关系，请保留作者身份')
    if _COAUTHOR.search(source) and re.match(r'\s*与', candidate) and not re.search(r'\bwith\b', source, re.I):
        issues.append('作品应是合著的对象，候选将作品当作合作者或缺少关系表述')
    if (_COAUTHOR.search(source) and re.match(r'\s*(?:共同|联合|合作)?(?:作者|著者)\s*[:：]', candidate)
            and identifiers):
        issues.append('候选把作品列在作者名目之后，作者与作品的关系需人工核对')
    if (_PRESENT_NEGATION.search(source) and not _TIME_CHANGE.search(source)
            and _ENDED_STATE.search(candidate) and not _ENDED_STATE.search(saved)):
        issues.append('原文只否定当前情况，候选额外暗示过去曾经如此')
    if (_PRESENT_NEGATION.search(source) and not _TIME_CHANGE.search(source)
            and re.search(r'还不|尚未|尚非|未到|远未', candidate)):
        issues.append('原文仅否定当前情况，候选新增了尚未或未来状态')
    if _UNFINISHED_IF.search(source) and not _OPEN_CONDITION.search(candidate):
        issues.append('原文的条件说到一半，请保留未完的条件和停顿，勿补写条件对象')
    if (_UNFINISHED_IF.search(source) or _INTERRUPTED_CONDITION.search(source)):
        if not re.search(r'(?:…|\.{3}|—)[。.]?\s*$', candidate):
            issues.append('未完条件应保留在句末，并以停顿结束')
        if (not re.search(r'\bagree|\bconsent|\bpermit|\bapprov|\ballow|\bwilling', source, re.I)
                and re.search(r'同意|愿意|答应|允许|批准', candidate)):
            issues.append('原文未说完条件，候选猜补了同意或许可')
    if (re.search(r'\b(?:is|are|also)\s+(?:a|an)\b', source, re.I)
            and not re.search(r'\blike\b|\bpattern\b|\bimage\b|\bpicture\b|\brepresentation\b', source, re.I)
            and re.search(r'的(?:图案|图片|样子|影子|形象)', candidate)):
        issues.append('原文说明对象本身，候选弱化成了外观或图案')
    people = reviewed_person_names(source, saved)
    proposed = reviewed_person_names(source, candidate)
    if any(name not in candidate or (('·' in name or '・' in name)
           and not any(value.endswith(name) for value in proposed.names)) for name in people.names):
        issues.append('请保留已校对的完整人名')
    if people.uncertain:
        issues.append('原译里的人名边界不明确，请人工核对完整姓名后再缩译')
    if (candidate != saved and not re.search(r'[\u3400-\u9fff]', candidate)
            and not term_in_text(candidate, saved)):
        issues.append('候选缺少可核对的中文配音表述')
    return issues
