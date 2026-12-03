"""Known-text alignment over an explicit external HTTP protocol.

Both declarations use multipart /audio/transcriptions. ``omlx_known_text``
declares a server extension; stock oMLX 0.7.0 has not implemented text forwarding.
This adapter never installs, imports or manages a model runtime.
"""
from __future__ import annotations

import io
from pathlib import Path
import wave

from yt2zh.alignment_contracts import (AlignmentEvidenceError, AlignmentResult,
    MAX_ALIGNMENT_TEXT_CHARS, validate_alignment_words)
from yt2zh.backends.omlx_client import OmlxError, bounded_file_bytes
from yt2zh.timing_evidence import normalized_text

_LANGUAGES = {"en": "English", "zh": "Chinese", "yue": "Cantonese", "fr": "French",
              "de": "German", "it": "Italian", "ja": "Japanese", "ko": "Korean",
              "pt": "Portuguese", "ru": "Russian", "es": "Spanish"}
_LANGUAGES.update({value.casefold(): value for value in tuple(_LANGUAGES.values())})


def canonical_alignment_language(language: str) -> str:
    if (not isinstance(language, str) or not 0 < len(language.strip()) <= 32
            or any(ord(c) < 32 or ord(c) == 127 for c in language)):
        raise OmlxError("已知文本对齐需要明确的原音或实际配音语言")
    resolved = _LANGUAGES.get(language.strip().casefold())
    if resolved is None:
        raise OmlxError("当前已知文本对齐协议未声明该语言，请选择服务支持的语言")
    return resolved


def _response_words(payload):
    if not isinstance(payload, dict):
        raise AlignmentEvidenceError("invalid_response_shape")
    if "words" in payload:
        return payload["words"]
    if "items" in payload:
        return payload["items"]
    segments = payload.get("segments")
    if isinstance(segments, list) and segments and all(
            isinstance(segment, dict) and isinstance(segment.get("words"), list)
            for segment in segments):
        return [word for segment in segments for word in segment["words"]]
    raise AlignmentEvidenceError("words_unavailable")


class KnownTextAligner:
    language_policy_version = 1
    wire_language = staticmethod(canonical_alignment_language)
    def __init__(self, model: str, *, client, protocol: str = "mlx_audio", resolution_policy=None):
        if protocol not in {"mlx_audio", "omlx_known_text", "managed_mlx"}:
            raise ValueError("未知的已知文本对齐协议")
        if not isinstance(model, str) or not model.strip() or any(ord(c) < 32 or ord(c) == 127 for c in model):
            raise ValueError("对齐模型ID无效")
        self.model, self.client, self.protocol = model, client, protocol
        if resolution_policy not in {None, "strict_words", "word_groups", "word_or_phrase"}:
            raise ValueError("未知的对齐精度策略")
        self.resolution_policy = resolution_policy or "word_groups"

    def align(self, audio: Path, text: str, language: str) -> AlignmentResult:
        if (not isinstance(text, str) or not 0 < len(text) <= MAX_ALIGNMENT_TEXT_CHARS
                or "\0" in text or not normalized_text(text)):
            raise OmlxError("已知文本对齐需要非空完整正文")
        language = self.wire_language(language)
        self.client._check_cancel()
        data = bounded_file_bytes(Path(audio), self.client.max_upload_bytes, self.client._check_cancel)
        try:
            with wave.open(io.BytesIO(data), "rb") as stream:
                rate, frames = stream.getframerate(), stream.getnframes()
                if (stream.getnchannels() != 1 or stream.getsampwidth() != 2
                        or stream.getcomptype() != "NONE" or rate <= 0 or frames <= 0
                        or len(stream.readframes(frames)) != frames * 2):
                    raise ValueError("invalid_pcm")
                duration = frames / rate
        except (wave.Error, EOFError, ValueError, OSError):
            raise OmlxError("已知文本对齐需要完整单声道PCM16 WAV；请检查输入，未上传") from None
        fields = [("model", self.model), ("text", text), ("language", language),
                  ("response_format", "verbose_json")]
        self.client._check_cancel()
        payload = self.client._post_multipart("/audio/transcriptions", fields,
            [("file", "alignment.wav", data, "audio/wav")], read_timeout=self.client.audio_timeout)
        return self.decode_response(payload, text, duration)

    def decode_response(self, payload, text, duration):
        """Pure response interpretation; may recover a retained complete reply."""
        try:
            resolution = None
            if self.protocol == "managed_mlx":
                from yt2zh.alignment_resolution import resolve_native_words, AlignmentResolutionError, spelled_acronym_text, describe_resolution, project_native_bounds
                try:
                    native, projections = project_native_bounds(_response_words(payload), duration,
                        quantum_ms=getattr(self.client, "timestamp_quantum_ms", 80))
                    policy = getattr(self, "resolution_policy", "word_groups")
                    try:
                        words, grouped = resolve_native_words(native, text, duration, strict_words=policy == "strict_words")
                    except AlignmentResolutionError:
                        # Prefer a bounded, reversible spelling request to a
                        # coarse phrase when an acronym actually has evidence.
                        if policy != "word_or_phrase" or spelled_acronym_text(text, payload.get("language", "")) != text:
                            raise
                        words, grouped = resolve_native_words(native, text, duration, allow_phrase_groups=True)
                    resolution = describe_resolution(native, words)
                    if projections:
                        original = _response_words(payload)
                        for group in resolution["groups"]:
                            for token in group["raw_tokens"]:
                                item = original[token["index"]]
                                token.update(start=item.get("start", item.get("start_time")), end=item.get("end", item.get("end_time")))
                        resolution["boundary_projections"] = projections
                except AlignmentResolutionError as error:
                    raise AlignmentEvidenceError(error.reason, raw_response=payload) from None
            else:
                words, grouped = validate_alignment_words(_response_words(payload), text, duration), 0
        except AlignmentEvidenceError as error:
            error.raw_response = payload
            raise
        except (OSError, ValueError):
            raise AlignmentEvidenceError("native_model_metadata_changed", raw_response=payload) from None
        return AlignmentResult(words=words, raw_response=payload, grouped_tokens=grouped, resolution=resolution)
