"""Validate external timing evidence without inventing unobserved word times.

Text coverage matters as much as numeric bounds: a partial ``words`` array must
never become the input to a splitter that drops the remaining transcript.
These checks establish response consistency, not phonetic accuracy.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
from typing import Literal
import unicodedata

from yt2zh import quality
from yt2zh.errors import StageError

TimingSource = Literal["service_word", "service_segment", "pcm_duration_estimate"]


def normalized_text(text: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKC", text).casefold()
                   if char.isalnum())


class TimingEvidenceUnavailable(StageError):
    execution_state = "invalid_response"
    response_received = True

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__("ASR_TIMING_UNAVAILABLE",
                         "已请求完整词级时间，但服务未返回覆盖全文且顺序、边界有效的词时；"
                         "请使用支持词时或声学对齐的外部服务，或明确选择段级估算。未将估算视为词级对齐。",
                         "transcribe")


@dataclass(frozen=True)
class TimingEvidence:
    source_kind: TimingSource
    complete_text_coverage: bool
    segment_count: int
    word_count: int
    text_sha256: str
    reason: str | None = None

    def as_dict(self) -> dict:
        return {"schema_version": 1, "source_kind": self.source_kind,
                "complete_text_coverage": self.complete_text_coverage,
                "segment_count": self.segment_count, "word_count": self.word_count,
                "text_sha256": self.text_sha256, "reason": self.reason,
                "scope": "external_response_consistency_not_phonetic_accuracy"}


def word_timing_issue(segments, duration: float | None) -> str | None:
    """Return a fixed diagnostic, never text or a service response excerpt."""
    if (isinstance(duration, bool) or not isinstance(duration, (int, float))
            or not math.isfinite(duration) or duration <= 0):
        return "duration_unavailable"
    if not segments:
        return "words_unavailable"
    previous_segment_end, previous_word_end = 0.0, 0.0
    found = False
    for segment in segments:
        if (not math.isfinite(segment.start) or not math.isfinite(segment.end)
                or segment.start < previous_segment_end or segment.start < 0
                or segment.end <= segment.start or segment.end > duration + 1e-6):
            return "segment_bounds_or_order"
        expected = normalized_text(segment.text)
        if not expected or not segment.words:
            return "words_unavailable"
        if normalized_text("".join(word.text for word in segment.words)) != expected:
            return "partial_or_different_text"
        for word in segment.words:
            if (not math.isfinite(word.start) or not math.isfinite(word.end)
                    or word.start < segment.start or word.end > segment.end
                    or word.start < previous_word_end or word.end < word.start
                    or (normalized_text(word.text) and word.end <= word.start)):
                return "word_bounds_or_order"
            if normalized_text(word.text):
                found = True
            previous_word_end = word.end
        previous_segment_end = segment.end
    return None if found else "words_unavailable"


def require_word_timing(segments, duration: float | None):
    issue = word_timing_issue(segments, duration)
    if issue is not None:
        raise TimingEvidenceUnavailable(issue)


def sanitize_partial_words(segments, duration: float | None):
    """Return working copies; leave raw responses/cache evidence unchanged."""
    result = [segment.model_copy(deep=True) for segment in segments]
    # Validate each cue separately; one incomplete cue must not erase reliable
    # words in an unrelated cue. Global order is still checked by the producer.
    for segment in result:
        if segment.words and word_timing_issue([segment], duration) is not None:
            segment.words = []
            quality.flag(segment, "ASR_TIMING_ESTIMATED")
    return result


def describe_timing(segments, duration: float | None, *, segment_source: TimingSource) -> TimingEvidence:
    issue = word_timing_issue(segments, duration)
    return TimingEvidence("service_word" if issue is None else segment_source,
                          issue is None, len(segments), sum(len(s.words) for s in segments),
                          hashlib.sha256("\n".join(s.text for s in segments).encode()).hexdigest(), issue)
