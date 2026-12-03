"""Backend 抽象（契约 §3 Backend 抽象签名，冻结项）。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Optional, Protocol, TYPE_CHECKING, runtime_checkable

from yt2zh.schemas import Segment
if TYPE_CHECKING:
    from yt2zh.alignment_contracts import AlignmentResult


@runtime_checkable
class ASRBackend(Protocol):
    def transcribe(self, audio: Path) -> list[Segment]:
        """Preserve actual timing evidence; mark estimates when timestamps are absent.

        Segment IDs start at one. Word timestamps are optional service evidence.
        """
        ...


@runtime_checkable
class ReferenceASRBackend(Protocol):
    def transcribe_reference(self, audio: Path) -> list[Segment]:
        """Recognize clone-reference audio with automatic language and no prompt."""
        ...


@runtime_checkable
class TranslateBackend(Protocol):
    def summarize_terms(self, segments: list[Segment]) -> dict:
        """一次调用：全文摘要 + 术语库。返回 dict（含 summary/terms）。"""
        ...

    def translate(
        self, segments: list[Segment], terms: dict, max_chars: int
    ) -> list[Segment]:
        """翻译一批 segments，返回填充了 text_zh 的列表。
        必须句数对齐：len(返回值) == len(segments)。"""
        ...

    def rewrite_shorter(self, text_zh: str, max_chars: int) -> str:
        """时长对齐回调：在不丢失关键信息前提下压缩译文至 max_chars 内。"""
        ...


@runtime_checkable
class DurationTranslateBackend(Protocol):
    """可选时长翻译能力；不改变通用 TranslateBackend 的冻结契约。"""

    @property
    def supports_duration_rewrite(self) -> bool:
        ...

    def rewrite_for_duration(
        self, source_text: str, text_zh: str, target_syllables: int, terms: dict
    ) -> str:
        """对照原文压缩当前译文并保留语义/术语，发音预算独立于 token 上限。"""
        ...


@dataclass(frozen=True, slots=True)
class DurationTermRestoration:
    en: str
    alias: str
    zh: str

    def as_dict(self) -> dict:
        return {'en': self.en, 'alias': self.alias, 'zh': self.zh}


@dataclass(frozen=True, slots=True)
class DurationRewriteAudit:
    """Immutable provenance for one deterministic adjustment, not shared state."""
    raw_text: str
    adopted_text: str
    restored_qualifier: Optional[str] = None
    reason: str = "restored_saved_leading_frequency"
    restored_terms: tuple[DurationTermRestoration, ...] = ()

    def __post_init__(self):
        if not isinstance(self.restored_terms, tuple) or any(
                not isinstance(term, DurationTermRestoration) for term in self.restored_terms):
            raise ValueError('Duration term provenance must be immutable')

    def as_dict(self) -> dict:
        result = {"raw_text": self.raw_text, "adopted_text": self.adopted_text, "reason": self.reason}
        if self.restored_qualifier is not None:
            result['restored_qualifier'] = self.restored_qualifier
        if self.restored_terms:
            result['restored_terms'] = [term.as_dict() for term in self.restored_terms]
        return result


class AuditedDurationText(str):
    """A normal string with read-only, per-return adjustment provenance."""
    __slots__ = ("_audit",)

    def __new__(cls, value: str, audit: DurationRewriteAudit):
        if not isinstance(audit, DurationRewriteAudit) or value != audit.adopted_text:
            raise ValueError("Duration rewrite audit does not match adopted text")
        instance = super().__new__(cls, value)
        object.__setattr__(instance, "_audit", audit)
        return instance

    @property
    def audit(self) -> DurationRewriteAudit:
        return self._audit

    def __setattr__(self, name, value):
        raise AttributeError("Duration rewrite provenance is read-only")

    def __delattr__(self, name):
        raise AttributeError("Duration rewrite provenance is read-only")


def estimate_zh_syllables(text: str) -> int:
    """中文配音的保守发音单位估计，不是词典/语音学精确计数。

    汉字按一个单位；数字按两个单位预留数量读法中的十/百等，拉丁字母
    按逐字母读法预留。预算仍需用已生成音频校准，再测量重合成的实际时长。
    标点和空白不贡献单位；不能把含数字/英文的 Python 字符数当成精确音节。
    """
    han = len(re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002ebef]", text))
    digits = len(re.findall(r"[0-9０-９]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    return han + 2 * digits + latin


@runtime_checkable
class TTSBackend(Protocol):
    def synthesize(
        self,
        text: str,
        out_path: Path,
        ref_audio: Optional[Path],
        ref_text: Optional[str],
    ) -> float:
        """合成中文语音写入 out_path（wav），返回时长秒。"""
        ...


@runtime_checkable
class SeparatorBackend(Protocol):
    def separate(self, audio: Path, out_dir: Path) -> tuple[Path, Path]:
        """人声/背景分离，返回 (vocals_path, accompaniment_path)。"""
        ...


@dataclass
class Backends:
    asr: ASRBackend | None
    translator: TranslateBackend
    tts: TTSBackend | None
    separator: Optional[SeparatorBackend] = None
    rewriter: Optional[DurationTranslateBackend] = None
    aligner: Optional["AlignmentBackend"] = None


@runtime_checkable
class AlignmentBackend(Protocol):
    def align(self, audio: Path, text: str, language: str) -> "AlignmentResult":
        """Return complete known-text words; provider manages model lifecycle."""
        ...
