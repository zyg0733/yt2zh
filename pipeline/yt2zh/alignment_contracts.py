"""Complete known-text timing evidence, independent from ASR transcription.

Validation establishes text coverage and numeric consistency. It does not
certify phonetic precision, translation quality or the correctness of the text.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

from yt2zh.errors import StageError
from yt2zh.schemas import Word
from yt2zh.timing_evidence import normalized_text

MAX_ALIGNMENT_WORDS = 100_000
MAX_ALIGNMENT_TEXT_CHARS = 100_000


class AlignmentEvidenceError(StageError):
    execution_state = "invalid_response"
    response_received = True

    def __init__(self, reason: str, *, raw_response: dict | None = None):
        self.reason = reason
        self.raw_response = raw_response
        hint = ("部分字词未获得可用的独立时间，请检查原文、缩写或调整对齐精度策略。"
                if reason in {"isolated_zero_duration_token", "different_zero_timestamps", "invalid_word_text_or_duration", "phrase_resolution_limit"}
                else "已知文本对齐未返回覆盖正文且时间有效的完整词表；请检查服务的正文透传与对齐能力。")
        super().__init__("ALIGNMENT_EVIDENCE_INVALID", hint +
                         "原响应保留，未自动重发或改为估算。")


@dataclass(frozen=True)
class AlignmentResult:
    words: tuple[Word, ...]
    raw_response: dict
    grouped_tokens: int = 0
    resolution: dict | None = None


def validate_alignment_words(words, text: str, duration: float) -> tuple[Word, ...]:
    """Normalize complete service/cache words; preserve their actual units."""
    if (not isinstance(text, str) or not 0 < len(text) <= MAX_ALIGNMENT_TEXT_CHARS
            or "\0" in text or not normalized_text(text)):
        raise AlignmentEvidenceError("invalid_known_text")
    if (type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0):
        raise AlignmentEvidenceError("invalid_audio_duration")
    if not isinstance(words, (list, tuple)) or not 0 < len(words) <= MAX_ALIGNMENT_WORDS:
        raise AlignmentEvidenceError("words_unavailable")
    result, previous = [], 0.0
    for item in words:
        if isinstance(item, Word):
            start, end, token = item.start, item.end, item.text
        elif isinstance(item, dict):
            start = item.get("start", item.get("start_time"))
            end = item.get("end", item.get("end_time"))
            token = item.get("text", item.get("word"))
            if ("text" in item and "word" in item and item["text"] != item["word"]
                    or "start" in item and "start_time" in item and item["start"] != item["start_time"]
                    or "end" in item and "end_time" in item and item["end"] != item["end_time"]):
                raise AlignmentEvidenceError("ambiguous_word_fields")
        else:
            raise AlignmentEvidenceError("invalid_word_shape")
        if (type(start) not in (int, float) or type(end) not in (int, float)
                or not math.isfinite(start) or not math.isfinite(end)
                or start < previous or start < 0 or end < start or end > duration + 1e-6):
            raise AlignmentEvidenceError("word_bounds_or_order")
        if (not isinstance(token, str) or not token or len(token) > MAX_ALIGNMENT_TEXT_CHARS
                or "\0" in token or normalized_text(token) and end <= start):
            raise AlignmentEvidenceError("invalid_word_text_or_duration")
        result.append(Word(start=start, end=end, text=token))
        previous = end
    if normalized_text("".join(word.text for word in result)) != normalized_text(text):
        raise AlignmentEvidenceError("partial_or_different_text")
    return tuple(result)
