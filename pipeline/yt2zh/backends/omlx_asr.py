"""oMLX ASR：保留服务端真实时间戳，无时间戳时只提供有证据的段级退化。

Qwen3-ASR 不承诺词级对齐。只有完整本地 PCM WAV 的实际时长或服务端
有效 duration 能支撑全文单段；该退化会保留质量提示，不生成任何 Word。
"""

from __future__ import annotations

from pathlib import Path
import math
import logging
import wave

from yt2zh import quality
from yt2zh.backends.omlx_client import OmlxClient, OmlxError
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.schemas import Segment, Word
from yt2zh.timing_evidence import (TimingEvidenceUnavailable, describe_timing,
                                  normalized_text, require_word_timing)


class OmlxASR:
    def __init__(
        self,
        model: str = "Qwen3-ASR-1.7B-8bit",
        client: OmlxClient | None = None,
        language: str | None = None,
        prompt: str | None = None,
        max_tokens: int | None = None,
        timestamp_mode: str | None = None,
    ):
        if max_tokens is not None and (type(max_tokens) is not int or not 1 <= max_tokens <= 65536):
            raise ValueError('ASR输出上限必须是1–65536的整数')
        self.model = model
        self.language, self.prompt = language, prompt
        self.max_tokens = max_tokens
        if timestamp_mode not in (None, "word", "segment"):
            raise ValueError("ASR时间定位模式须为word或segment")
        self.timestamp_mode = timestamp_mode
        self.client = client or OmlxClient()
        self.last_quality_flags: list[str] = []
        self.last_timing_evidence: dict | None = None

    def transcribe(self, audio: Path) -> list[Segment]:
        return self._transcribe(audio, language=self.language, prompt=self.prompt,
                                timestamp_mode=self.timestamp_mode)

    def transcribe_reference(self, audio: Path) -> list[Segment]:
        """Recognize the final clone reference without source-language or term bias.

        A hand-picked reference can use a different language from the video.
        Its transcript is audio evidence, never the main-ASR vocabulary prompt.
        """
        return self._transcribe(audio, language=None, prompt=None)

    def transcribe_subtitles(self, audio: Path) -> list[Segment]:
        """Independent target-audio recognition, requiring real complete words.

        The source-language hint and source vocabulary never bias recognition
        of translated narration. This is not voice-reference preparation.
        """
        return self._transcribe(audio, language=None, prompt=None, timestamp_mode="word")

    def _transcribe(self, audio: Path, *, language: str | None,
                    prompt: str | None, timestamp_mode: str | None = None) -> list[Segment]:
        self.last_quality_flags = []
        self.last_timing_evidence = None
        # 只信已完整扫描的本地 PCM；压缩音频/无效 WAV 仍要求服务端时长。
        local_duration = None
        try:
            local_duration = quality.audio_stats(
                audio, getattr(self.client, "is_canceled", None)
            )["duration"]
        except JobCanceledError:
            raise
        except (OSError, ValueError, EOFError, wave.Error):
            pass
        qwen_asr = "qwen3-asr" in self.model.lower()
        params = {}
        if language: params["language"] = language
        if prompt: params["prompt"] = prompt
        # This is an oMLX form extension, not a field supported by every cloud
        # ASR dialect that shares this high-level adapter. It limits generation
        # cost only: the non-streaming service does not report truncation/EOS.
        if getattr(self.client, 'provider', 'omlx') in {'omlx', 'native_mlx_audio'}:
            output_limit = self.max_tokens
            if local_duration is not None and local_duration <= 12:
                output_limit = min(self.max_tokens if self.max_tokens is not None else 4096,
                                   max(128, math.ceil(local_duration * 24) + 32))
            if output_limit is not None:
                params['max_tokens'] = output_limit
        want_words = timestamp_mode == "word" or (timestamp_mode is None and not qwen_asr)
        granularities = (("word", "segment") if want_words else
                         ("segment",) if timestamp_mode == "segment" else ())
        result = self.client.audio_transcriptions(
            audio,
            self.model,
            response_format="verbose_json",
            timestamp_granularities=granularities,
            word_timestamps=want_words,
            **params,
        )
        if getattr(self.client, "provider", None) == "native_mlx_audio":
            finish = result.get("finish_reason") if isinstance(result, dict) else None
            if finish == "incomplete":
                error = StageError("ASR_OUTPUT_INCOMPLETE", "本机转写未覆盖完整输入音轨；原始响应保留，未自动重发", "transcribe")
            elif finish not in {"stop", "length"}:
                error = StageError("ASR_OUTPUT_INCOMPLETE", "本机转写未提供完整输出状态；原始响应保留，未自动重发", "transcribe")
            elif finish == "length":
                error = StageError("ASR_OUTPUT_INCOMPLETE", "本机转写达到输出预算，不能将半篇结果视为完整转写；原始响应保留，未自动重发", "transcribe")
            elif (not isinstance(result.get("completion"), dict)
                  or result["completion"].get("input_coverage") != "complete"
                  or type(result["completion"].get("chunk_count")) is not int
                  or result["completion"]["chunk_count"] < 1):
                error = StageError("ASR_OUTPUT_INCOMPLETE", "本机转写缺少完整输入覆盖证据；原始响应保留，未自动重发", "transcribe")
            else:
                error = None
            if error is not None:
                error.execution_state = "invalid_response"
                error.response_received = True
                error.raw_response = result
                raise error
        try:
            segments = verbose_json_to_segments(result, local_duration=local_duration,
                                               timestamp_mode=timestamp_mode)
        except OmlxError as error:
            if timestamp_mode == "word":
                raise TimingEvidenceUnavailable("invalid_service_response") from error
            raise
        duration = local_duration if local_duration is not None else result.get("duration")
        self.last_timing_evidence = describe_timing(
            segments, duration, segment_source="service_segment" if result.get("segments")
            else "pcm_duration_estimate").as_dict()
        if any("ASR_TIMING_ESTIMATED" in seg.quality_flags for seg in segments):
            self.last_quality_flags = ["ASR_TIMING_ESTIMATED"]
            logging.getLogger(__name__).warning(
                "ASR 未提供词级或字幕段时间，已按实际音轨时长保留全文单段；字幕时间需要校对"
            )
        return segments


def _parse_word(w: dict) -> Word | None:
    """解析一个词级时间戳；start/end 为 None（服务端未给出）时跳过该词。"""
    if not isinstance(w, dict):
        raise OmlxError("oMLX ASR 词级响应结构无效")
    if w.get("start") is None or w.get("end") is None:
        return None
    start, end = _timestamp(w["start"]), _timestamp(w["end"])
    text = w.get("word", w.get("text", ""))
    if end < start or not isinstance(text, str):
        raise OmlxError("oMLX ASR 词级文本或时间戳无效")
    return Word(
        start=start,
        end=end,
        text=text.strip(),
    )


def _timestamp(value) -> float:
    try:
        if isinstance(value, bool): raise ValueError("boolean")
        number = float(value)
        if not math.isfinite(number) or number < 0: raise ValueError("invalid timestamp")
        return number
    except (TypeError, ValueError, OverflowError):
        raise OmlxError("oMLX ASR 时间戳无效，无法生成可信字幕") from None


def _words(value) -> list[Word]:
    if value is None: return []
    if not isinstance(value, list): raise OmlxError("oMLX ASR 词级响应结构无效")
    return [word for word in (_parse_word(item) for item in value) if word is not None]


def verbose_json_to_segments(result: dict, *, local_duration: float | None = None,
                             timestamp_mode: str | None = None) -> list[Segment]:
    """OpenAI 兼容 verbose_json → 契约 Segment，兼容多种服务端形态：

    - words 在 segment 内（omlx/whisper.cpp 形态）；
    - words 在响应顶层（OpenAI 标准形态）：按时间归并进各 segment；
    - segments 缺失但有顶层 text：构造单段兜底；
    - word 的 start/end 为 None：跳过该词，回退段级时间戳。
    """
    if timestamp_mode not in (None, "word", "segment"):
        raise ValueError("ASR时间定位模式须为word或segment")
    if not isinstance(result, dict): raise OmlxError("oMLX ASR 响应结构无效")
    raw_segments = result.get("segments")
    if raw_segments is None: raw_segments = []
    if not isinstance(raw_segments, list): raise OmlxError("oMLX ASR 字幕段响应结构无效")
    top_words = _words(result.get("words"))

    segments: list[Segment] = []
    for i, seg in enumerate(raw_segments, start=1):
        if not isinstance(seg, dict): raise OmlxError("oMLX ASR 字幕段响应结构无效")
        start, end = _timestamp(seg.get("start")), _timestamp(seg.get("end"))
        text = seg.get("text", "")
        if end <= start or not isinstance(text, str): raise OmlxError("oMLX ASR 字幕文本或时间戳无效")
        # 词级时间戳：优先 segment 内 words，否则从顶层 words 按时间归并
        seg_words_raw = seg.get("words")
        if seg_words_raw is not None:
            words = _words(seg_words_raw)
            if any(word.start < start or word.end > end for word in words):
                raise OmlxError("oMLX ASR 词级时间戳超出所属字幕段")
        else:
            words = [w for w in top_words if start <= w.start and w.end <= end]
        segments.append(
            Segment(
                id=i,
                start=start,
                end=end,
                text=text.strip(),
                words=words,
            )
        )

    if not segments:
        text = result.get("text") or ""
        if not isinstance(text, str): raise OmlxError("oMLX ASR 字幕文本无效")
        text = text.strip()
        if text:
            # 兜底：无 segments 但有顶层 text → 构造覆盖全片的单段
            duration = result.get("duration")
            # 服务端若明确给出坏时长，不能用本地时长把协议错误藏起来。
            if duration is not None and _timestamp(duration) <= 0:
                raise OmlxError("oMLX ASR 缺少可信时长，无法生成字幕时间戳")
            end = _timestamp(local_duration if local_duration is not None else duration)
            if end <= 0 or any(word.end > end for word in top_words):
                raise OmlxError("oMLX ASR 缺少可信时长，无法生成字幕时间戳")
            segments.append(
                Segment(id=1, start=0.0, end=end, text=text, words=top_words,
                        quality_flags=[] if top_words else ["ASR_TIMING_ESTIMATED"])
            )
    # If the service's top-level transcript contains speech not represented by
    # its segment rows, keep all text as a coarse cue instead of dropping it.
    top_text = result.get("text")
    if top_text is not None and not isinstance(top_text, str):
        raise OmlxError("oMLX ASR 字幕文本无效")
    if (timestamp_mode is not None and top_text and normalized_text(top_text)
            != normalized_text("".join(segment.text for segment in segments))):
        if timestamp_mode == "word":
            raise TimingEvidenceUnavailable("segment_text_does_not_cover_response")
        duration = _timestamp(local_duration if local_duration is not None else result.get("duration"))
        if duration <= 0:
            raise OmlxError("oMLX ASR 全文与字幕段不匹配，且缺少可信完整时长")
        segments = [Segment(id=1, start=0, end=duration, text=top_text.strip(),
                            quality_flags=["ASR_TIMING_ESTIMATED"])]
    duration = local_duration if local_duration is not None else result.get("duration")
    if timestamp_mode == "word":
        require_word_timing(segments, duration)
    elif timestamp_mode == "segment":
        for segment in segments:
            segment.words = []
            quality.flag(segment, "ASR_TIMING_ESTIMATED")
    return segments
