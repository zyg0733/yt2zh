"""LM Studio text transport, sharing the bounded direct HTTP implementation.

Configuration and credentials are intentionally independent of oMLX, even if
both providers are configured with the same origin. No audio or admin routes.
"""
import json
import re

from yt2zh.backends.omlx_client import OmlxClient, OmlxError

DEFAULT_LMSTUDIO_BASE_URL = "http://localhost:1234/v1"
_LOAD_FAILURE_HINT = "LM Studio无法执行所选模型，请在服务端检查模型状态后重新生成"
_LOAD_FAILURE_CODES = frozenset({
    "model_load_failed", "model_loading_failed", "model_load_error",
    "model_loading_error", "failed_to_load_model", "load_failed",
})
_LOAD_FAILURE_CLUE = re.compile(
    r"\b(?:failed|unable)\s+to\s+load\s+(?:the\s+)?model\b"
    r"|\berror\s+(?:while\s+)?loading\s+(?:the\s+)?model\b"
    r"|\bmodel\s+(?:loading|load)\s+(?:has\s+)?failed\b"
    r"|\bmodel(?:\s+[\"'][^\"']{0,256}[\"'])?\s+(?:has\s+)?failed\s+to\s+load\b",
    re.IGNORECASE,
)


class LMStudioClient(OmlxClient):
    provider = "lmstudio"
    service_name = "LM Studio"
    default_base_url = DEFAULT_LMSTUDIO_BASE_URL
    base_url_environment = "LMSTUDIO_BASE_URL"
    api_key_environment = "LMSTUDIO_API_KEY"

    def _inspect_http_error(self, request, status):
        return (status == 400 and request.get_method() == "POST"
                and request.selector.endswith("/chat/completions"))

    def _http_error_hint(self, raw):
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            return None
        error = payload.get("error") if isinstance(payload, dict) else None
        if not isinstance(error, dict) or error.get("param") != "model":
            return None
        if any(isinstance(error.get(field), str) and error[field] in _LOAD_FAILURE_CODES
               for field in ("code", "type")):
            return _LOAD_FAILURE_HINT
        message = error.get("message")
        return _LOAD_FAILURE_HINT if isinstance(message, str) and _LOAD_FAILURE_CLUE.search(message) else None

    def _http_error_kind(self, hint):
        return "model_unavailable" if hint == _LOAD_FAILURE_HINT else None

    def audio_transcriptions(self, *args, **kwargs):
        raise OmlxError("LM Studio 文本服务不能执行语音识别，请使用 oMLX 音频服务")

    def audio_speech(self, *args, **kwargs):
        raise OmlxError("LM Studio 文本服务不能执行配音，请使用 oMLX 音频服务")

    def list_voices(self, *args, **kwargs):
        raise OmlxError("LM Studio 文本服务不提供 oMLX 音色清单")
