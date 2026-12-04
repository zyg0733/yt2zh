"""Validated user terms and their projection into a translation batch."""
from __future__ import annotations

import re
import unicodedata

from pydantic import BaseModel, ConfigDict, field_validator


class GlossaryTerm(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    en: str
    zh: str

    @field_validator("en", "zh")
    @classmethod
    def clean_text(cls, value: str) -> str:
        if any(unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in value):
            raise ValueError("术语不能包含换行或控制字符")
        text = " ".join(unicodedata.normalize("NFC", value).split())
        if not text or len(text) > 256:
            raise ValueError("术语原词及译法须分别为 1–256 个字符")
        return text


def source_key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def canonical_glossary(items, *, maximum: int = 200, unique_source: bool = True) -> list[GlossaryTerm]:
    if not isinstance(items, list) or len(items) > maximum:
        raise ValueError(f"术语列表最多允许 {maximum} 项")
    terms = [GlossaryTerm.model_validate(item) for item in items]
    keys = [source_key(term.en) if unique_source else (source_key(term.en), term.zh) for term in terms]
    if len(set(keys)) != len(keys):
        raise ValueError("术语列表包含重复原词或候选")
    return sorted(terms, key=lambda term: (source_key(term.en), term.en, term.zh))


def term_in_text(term: str, text: str) -> bool:
    literal = " ".join(unicodedata.normalize("NFKC", term).split())
    haystack = " ".join(unicodedata.normalize("NFKC", text).split())
    if not literal:
        return False
    if not literal.isascii():
        return literal.casefold() in haystack.casefold()
    letters = re.sub(r"[^A-Za-z]", "", literal)
    flags = 0 if letters.isupper() or re.fullmatch(r"[A-Z]{2,}s", literal) else re.I
    return re.search(r"(?<![a-zA-Z0-9_])" + re.escape(literal) + r"(?![a-zA-Z0-9_])", haystack, flags) is not None


def apply_manual_glossary(terms: dict, manual: list[GlossaryTerm] | None) -> dict:
    if not manual:
        return terms
    fixed_keys = {source_key(term.en) for term in manual}
    return {**terms,
            "terms": [item for item in terms.get("terms", []) if source_key(item["en"]) not in fixed_keys],
            "manual_terms": [term.model_dump() for term in manual]}


def for_batch(terms: dict, source_lines: list[str]) -> dict:
    batch = dict(terms)
    if "manual_terms" in batch:
        batch["manual_terms"] = [item for item in batch["manual_terms"]
                                 if any(term_in_text(item["en"], line)
                                        or (item["en"].casefold() in {"token", "tokens"}
                                            and re.search(r"\btokens?\b", line, re.I))
                                        for line in source_lines)]
    return batch
