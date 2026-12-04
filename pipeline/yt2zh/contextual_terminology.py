"""Source-backed, per-cue terminology hints for ambiguous spoken English."""
from __future__ import annotations

import re
from dataclasses import dataclass

from yt2zh.translation_glossary import term_in_text


@dataclass(frozen=True)
class Sense:
    instruction: str
    conflicting_chinese: re.Pattern


# Conflicts are deliberately narrow. Positive instructions allow natural
# paraphrases; a wording outside this vocabulary does not warrant a retry.
SENSES = {
    "model_tokens": Sense("token(s) 指语言模型处理或计费的单位。可保留 token，或译作“词元”；只表达原句已有的信息。", re.compile(r"代币|通证|筹码|硬币")),
    "access_tokens": Sense("token(s) 指认证凭据，可译作“令牌”或沿用英文。", re.compile(r"词元|代币|筹码")),
    "currency_tokens": Sense("token(s) 指可发行、交易的数字资产，可译作“代币”。", re.compile(r"词元")),
    "software_slop": Sense("slop 在这里评价产出粗制滥造；根据本句所指译成粗糙的代码、敷衍的注释或劣质内容。", re.compile(r"乱码|泔水|猪食|饲料")),
    "react_effect": Sense("use effect 是 React Hook 标识符，按正式拼写 useEffect 输出。", re.compile(r"\A(?!.*(?<![A-Za-z0-9_])useEffect(?![A-Za-z0-9_]))")),
}

_TOKEN = re.compile(r"\btokens?\b", re.I)
_SLOP = re.compile(r"\bslop\b", re.I)
_HOOK = re.compile(r"\buse\s*effect\b", re.I)
_HOOK_IN_CHINESE = re.compile(r"(?<![A-Za-z0-9_])use\s*effect(?![A-Za-z0-9_])", re.I)
_SOFTWARE = re.compile(r"\b(?:code(?:base|s)?|coding|programming|software|compilers?|lint|pull requests?|desktop apps?|desktop applications?|React|Next\.js)\b", re.I)
_MODEL = re.compile(r"\b(?:LLMs?|language models?|tokeniz(?:ers?|ation)|context windows?|prompts?|inference|chatbots?|coding agents?|AI agents?)\b", re.I)
_AGENT = re.compile(r"\bagents?\b", re.I)
_ENGINEERING = re.compile(r"\b(?:verification|tests?|testing|bugs?|debugging|automation|development)\b", re.I)
_USAGE = re.compile(r"\b(?:daily|us(?:e|age|ed)|budget|consum\w*|cost\w*|spend\w*|spent|expensive|limit|input|output)\b", re.I)
_AUTH = re.compile(r"\b(?:OAuth|bearer|JWT|authentication|authorization|access token|refresh token|session token)s?\b", re.I)
_CRYPTO = re.compile(r"\b(?:blockchains?|crypto(?:currenc(?:y|ies))?|ERC-?20|crypto wallets?|mint(?:ed|ing)?|on-chain)\b", re.I)
_OTHER_TOKEN = re.compile(r"\b(?:subway|arcade|casino|fare|gesture|appreciation|goodwill|lexers?|parsers?|syntactic|punctuation)\b", re.I)
_OTHER_SLOP = re.compile(r"\b(?:piglets?|pigs?|livestock|feeding|feed|trough|soup|mud|water|bucket|pigswill|floor|wobble|tolerance)\b", re.I)
_REACT = re.compile(r"\b(?:React|ReactJS|JSX|React Native)\b")


def _token_domains(text):
    model = _MODEL.search(text) or (_AGENT.search(text) and (_SOFTWARE.search(text) or _ENGINEERING.search(text)))
    return [name for name, matched in (
        ("model_tokens", model), ("access_tokens", _AUTH.search(text)),
        ("currency_tokens", _CRYPTO.search(text)), ("other", _OTHER_TOKEN.search(text)),
    ) if matched]


def _covered(pattern, fixed, text):
    return any(pattern.search(term["en"]) and
               (term_in_text(term["en"], text) or pattern.fullmatch(term["en"]))
               for term in fixed)


def cue_senses(text: str, neighbors: list[str], fixed: list[dict], topic_terms: list[str]) -> list[str]:
    """Use a cue's own evidence first. Competing senses are left to the model."""
    senses = []
    vicinity = " ".join(neighbors)
    if _TOKEN.search(text) and not _covered(_TOKEN, fixed, text):
        domains = _token_domains(text)
        if not domains:
            domains = _token_domains(vicinity)
        # "Usage" alone also describes credentials, coins and transit fares.
        # A document-level AI topic can support resource language in this cue.
        if not domains and _USAGE.search(text):
            topic = " ".join(topic_terms)
            if _MODEL.search(topic) or (_AGENT.search(topic) and _SOFTWARE.search(topic)):
                domains = ["model_tokens"]
        if len(domains) == 1 and domains[0] != "other":
            senses.append(domains[0])
    if _SLOP.search(text) and not _covered(_SLOP, fixed, text) and not _OTHER_SLOP.search(text):
        comment_context = re.search(r"\bcomments?\b", text, re.I) and _SOFTWARE.search(" ".join(topic_terms))
        if _SOFTWARE.search(text) or (not _OTHER_SLOP.search(vicinity) and (_SOFTWARE.search(vicinity) or comment_context)):
            senses.append("software_slop")
    if _HOOK.search(text) and not _covered(_HOOK, fixed, text) and _REACT.search(text + " " + vicinity):
        senses.append("react_effect")
    return senses


def conflicts(senses: list[str], chinese: str) -> list[str]:
    return [sense.instruction for name in senses if (sense := SENSES[name]).conflicting_chinese.search(chinese)]


def canonical_spelling(senses: list[str], chinese: str) -> str:
    """Restore an attested API spelling only when the response kept the English name."""
    if "react_effect" in senses:
        return _HOOK_IN_CHINESE.sub("useEffect", chinese)
    return chinese
