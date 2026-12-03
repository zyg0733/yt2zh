"""Cloud protocol adapters; no credentials, discovery or inference at import.

The transport is shared with the bounded direct HTTP client. Only explicit
credentials are accepted, base paths are preserved, and POSTs are never retried.
Protocol support is not evidence that an account/model supports a capability.
"""
from __future__ import annotations

import base64
import binascii
import ipaddress
import os
from pathlib import Path
import tempfile
from contextlib import suppress
from typing import Callable
import urllib.parse
import wave

from yt2zh.backends.omlx_client import OmlxClient, OmlxError, wav_response_duration, _mime_for, bounded_file_bytes
from yt2zh.providers import loopback_host, mlx_serve_local_id


class OpenAICompatibleClient(OmlxClient):
    provider = "openai_compatible"
    service_name = "OpenAI compatible service"
    default_base_url = "https://api.openai.com/v1"
    default_upload_bytes = 25_000_000
    supports_reference_clone = False

    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 timeout: float = 300.0, connect_timeout: float = 10.0,
                 audio_timeout: float = 600.0, max_upload_bytes: int | None = None,
                 is_canceled: Callable[[], bool] | None = None,
                 allow_insecure_http: bool = False):
        configured = base_url or self.default_base_url
        limit = self.default_upload_bytes if max_upload_bytes is None else max_upload_bytes
        if type(limit) is not int or not 1 <= limit <= self.default_upload_bytes:
            raise OmlxError(f"{self.service_name} 上传限制必须为正整数且不超过协议安全上限")
        # Empty is intentional: this adapter must never inherit oMLX credentials.
        super().__init__(base_url=configured, api_key=api_key if api_key is not None else "",
                         timeout=timeout, connect_timeout=connect_timeout,
                         audio_timeout=audio_timeout, is_canceled=is_canceled,
                         normalize_base_url=False, max_upload_bytes=limit)
        parsed = urllib.parse.urlsplit(configured)
        try:
            loopback = parsed.hostname == "localhost" or ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            loopback = False
        if parsed.scheme == "http" and not loopback and not allow_insecure_http:
            raise OmlxError(f"{self.service_name} 远程服务需要 HTTPS；自建明文服务须显式启用")
        self.max_upload_bytes = limit

    def chat_completions(self, messages: list[dict], model: str, **kwargs) -> dict:
        if "chat_template_kwargs" in kwargs:
            raise OmlxError("云端聊天不能使用 oMLX 模板扩展字段")
        if kwargs.get("stream"):
            raise OmlxError("配音管线仅支持完整聊天响应")
        return super().chat_completions(messages, model, **kwargs)

    def _upload_bytes(self, path: str | Path) -> tuple[Path, bytes]:
        self._check_cancel()
        path = Path(path)
        raw = bounded_file_bytes(path, self.max_upload_bytes, self._check_cancel)
        self._check_cancel()
        return path, raw

    def audio_transcriptions(self, wav_path: str | Path, model: str,
                             response_format: str = "verbose_json",
                             timestamp_granularities=("word", "segment"),
                             word_timestamps: bool = True, language: str | None = None,
                             prompt: str | None = None) -> dict:
        if "diarize" in model.casefold():
            raise OmlxError("此版本未接入云端说话人识别与分块契约")
        # The existing ASR backend asks for verbose JSON. These documented
        # OpenAI models only return JSON; do not send unsupported timing fields.
        json_only = model == "gpt-transcribe" or model.startswith(("gpt-4o-transcribe", "gpt-4o-mini-transcribe"))
        selected_format = "json" if json_only else response_format
        if selected_format not in ("json", "verbose_json"):
            raise OmlxError("转写管线需要 JSON 响应")
        fields = [("model", model), ("response_format", selected_format)]
        if language:
            fields.append(("language", language))
        if prompt:
            fields.append(("prompt", prompt))
        if selected_format == "verbose_json" and word_timestamps:
            for value in timestamp_granularities:
                if value not in ("word", "segment"):
                    raise OmlxError("转写时间戳粒度无效")
                fields.append(("timestamp_granularities[]", value))
        path, raw = self._upload_bytes(wav_path)
        return self._post_multipart("/audio/transcriptions", fields,
                                    [("file", _upload_name(path), raw, _mime_for(path))],
                                    read_timeout=self.audio_timeout)

    def _speech_payload(self, text: str, model: str, voice: str | None, extra_fields: dict | None) -> dict:
        extras = dict(extra_fields or {})
        if any(field in extras for field in ("ref_audio", "ref_text", "references")):
            raise OmlxError("普通 OpenAI TTS 不支持直接参考音频克隆；自定义语音生命周期尚未接入")
        if set(extras) - {"speed", "instructions"}:
            raise OmlxError("普通 OpenAI TTS 包含未支持的生成参数")
        if not isinstance(voice, str) or not voice.strip():
            raise OmlxError("普通 TTS 需要显式预置音色")
        if not isinstance(text, str) or not text.strip() or len(text) > 4096:
            raise OmlxError("OpenAI TTS 文本必须为 1–4096 个字符")
        if "speed" in extras:
            _finite_range(extras["speed"], 0.25, 4.0, "speed")
        if "instructions" in extras and (not isinstance(extras["instructions"], str) or len(extras["instructions"]) > 4096):
            raise OmlxError("TTS instructions 参数无效")
        if "instructions" in extras and model in ("tts-1", "tts-1-hd"):
            raise OmlxError("所选 OpenAI TTS 模型不支持 instructions")
        return {"model": model, "input": text, "voice": voice, "response_format": "wav", **extras}

    def audio_speech(self, text: str, model: str, voice: str | None, out_path: str | Path,
                     extra_fields: dict | None = None) -> Path:
        self._check_cancel()
        payload = self._speech_payload(text, model, voice, extra_fields)
        out, temporary = Path(out_path), None
        if out.is_symlink():
            raise OmlxError("TTS 输出不能为符号链接")
        raw = self._post_json_bytes("/audio/speech", payload, read_timeout=self.audio_timeout)
        wav_response_duration(raw)
        self._check_cancel()
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            if out.is_symlink():
                raise OmlxError("TTS 输出不能为符号链接")
            with tempfile.NamedTemporaryFile(prefix=".yt2zh-cloud-speech-", suffix=".wav", dir=out.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(raw)
            self._check_cancel()
            os.replace(temporary, out)
        except OSError:
            raise OmlxError("无法保存配音产物，请检查权限和磁盘空间", execution_state="invalid_response") from None
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
        return out

    def list_voices(self, *args, **kwargs):
        raise OmlxError("云端音色发现尚未接入；请显式配置预置音色")


def _finite_range(value, minimum: float, maximum: float, field: str) -> None:
    import math
    if type(value) not in (int, float) or not math.isfinite(value) or not minimum <= value <= maximum:
        raise OmlxError(f"TTS {field} 参数无效")


def _upload_name(path: Path) -> str:
    # Never allow a local filename to inject multipart disposition headers.
    return "audio" + path.suffix.lower() if path.suffix.lower() in {".flac", ".mp3", ".mp4", ".mpeg", ".mpga", ".m4a", ".ogg", ".wav", ".webm"} else "audio.bin"


class MLXServeClient(OpenAICompatibleClient):
    """Use the user's local server; an unknown ID upstream may select its default."""
    provider = "mlx_serve"
    service_name = "MLX-Serve"
    default_base_url = "http://127.0.0.1:11234/v1"

    def list_models(self) -> dict:
        if not loopback_host(urllib.parse.urlsplit(self.base_url).hostname or ""):
            raise OmlxError("MLX-Serve 仅连接本机地址")
        payload = super().list_models()
        return {**payload, "data": [row for row in payload["data"] if mlx_serve_local_id(row["id"])]}

    def _require_local_model(self, model: str, *required: str) -> None:
        if not mlx_serve_local_id(model):
            raise OmlxError("请选择 MLX-Serve 清单中的本机模型 ID")
        try:
            rows = self.list_models()["data"]
        except OmlxError as error:
            # A failed read-only inventory call precedes the generation POST.
            raise OmlxError(f"读取 MLX-Serve 本机模型清单失败：{error}", status=error.status) from None
        row = next((entry for entry in rows if entry["id"] == model), None)
        if row is None:
            raise OmlxError("MLX-Serve 本机清单未找到所选模型，请核对服务中的确切 ID 或手动下载模型")
        capabilities = row.get("capabilities")
        for capability in required:
            if not isinstance(capabilities, list) or capability not in capabilities:
                raise OmlxError(f"MLX-Serve 清单未为所选模型声明 {capability} 能力，请核对模型与服务版本")

    def chat_completions(self, messages: list[dict], model: str, **kwargs) -> dict:
        output = kwargs.get("response_format") or {}
        if output.get("type") == "json_schema":
            self._require_local_model(model, "chat", "json_schema")
        else:
            self._require_local_model(model, "chat")
        return super().chat_completions(messages, model, **kwargs)

    def audio_transcriptions(self, wav_path: str | Path, model: str, **kwargs) -> dict:
        self._require_local_model(model, "transcription")
        return super().audio_transcriptions(wav_path, model, **kwargs)

    def audio_speech(self, *args, **kwargs):
        raise OmlxError("本项目的 MLX-Serve 接入支持转写、主翻译与时长改写；配音请选择独立服务")


class OpenAIClient(OpenAICompatibleClient):
    provider = "openai"
    service_name = "OpenAI"

    def chat_completions(self, messages: list[dict], model: str, **kwargs) -> dict:
        if "max_tokens" in kwargs:
            if "max_completion_tokens" in kwargs:
                raise OmlxError("OpenAI生成预算不能同时提供两种字段")
            kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
        return super().chat_completions(messages, model, **kwargs)


class SiliconFlowClient(OpenAICompatibleClient):
    provider = "siliconflow"
    service_name = "SiliconFlow"
    default_base_url = "https://api.siliconflow.cn/v1"
    default_upload_bytes = 50_000_000
    supports_reference_clone = True

    def audio_transcriptions(self, wav_path: str | Path, model: str,
                             response_format: str = "verbose_json",
                             timestamp_granularities=("word", "segment"),
                             word_timestamps: bool = True, language: str | None = None,
                             prompt: str | None = None) -> dict:
        if language or prompt:
            raise OmlxError("SiliconFlow 转写协议未声明 language/prompt，不能静默忽略")
        path, raw = self._upload_bytes(wav_path)
        # Pipeline uploads are WAV. Reject known overlong input locally rather
        # than sending a request that exceeds the documented one-hour limit.
        if path.suffix.casefold() == ".wav":
            import io
            try:
                with wave.open(io.BytesIO(raw), "rb") as handle:
                    if handle.getframerate() <= 0 or handle.getnframes() / handle.getframerate() > 3600:
                        raise OmlxError("SiliconFlow 转写音轨超过一小时限制")
            except (wave.Error, EOFError):
                raise OmlxError("转写 WAV 无效") from None
        return self._post_multipart("/audio/transcriptions", [("model", model)],
                                    [("file", _upload_name(path), raw, _mime_for(path))],
                                    read_timeout=self.audio_timeout)

    def _speech_payload(self, text: str, model: str, voice: str | None, extra_fields: dict | None) -> dict:
        extras = dict(extra_fields or {})
        if set(extras) - {"ref_audio", "ref_text", "references", "speed", "gain", "sample_rate", "max_tokens"}:
            raise OmlxError("SiliconFlow TTS 包含未支持的生成参数")
        if not isinstance(text, str) or not text.strip() or len(text) > 128000:
            raise OmlxError("SiliconFlow TTS 文本必须为 1–128000 个字符")
        raw_ref, ref_text = extras.pop("ref_audio", None), extras.pop("ref_text", None)
        references = extras.pop("references", None)
        if raw_ref is not None or ref_text is not None:
            if references is not None or not isinstance(raw_ref, str) or not isinstance(ref_text, str) or not ref_text.strip():
                raise OmlxError("克隆参考音频和原文必须成对提供")
            references = [{"audio": "data:audio/wav;base64," + raw_ref, "text": ref_text}]
        if references is not None:
            if voice is not None:
                raise OmlxError("SiliconFlow voice 与 references 互斥")
            if not isinstance(references, list) or len(references) != 1:
                raise OmlxError("当前配音管线只支持单说话人参考")
            reference = references[0]
            if (not isinstance(reference, dict) or set(reference) != {"audio", "text"}
                    or not isinstance(reference["text"], str) or not reference["text"].strip()
                    or not isinstance(reference["audio"], str) or not reference["audio"].startswith("data:audio/wav;base64,")):
                raise OmlxError("克隆参考需要有界 WAV data URL 和对应原文")
            encoded = reference["audio"].split(",", 1)[1]
            if len(encoded) > ((self.max_upload_bytes + 2) // 3) * 4:
                raise OmlxError("克隆参考音频超过上传限制")
            try:
                decoded = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError):
                raise OmlxError("克隆参考音频编码无效") from None
            if len(decoded) > self.max_upload_bytes:
                raise OmlxError("克隆参考音频超过上传限制")
            try:
                reference_duration = wav_response_duration(decoded)
            except OmlxError:
                raise OmlxError("克隆参考 WAV 无效") from None
            if reference_duration > 8.0:
                raise OmlxError("当前克隆参考必须为不超过 8 秒的对应短音频")
            selection = {"references": references}
        else:
            if not isinstance(voice, str) or not voice.strip():
                raise OmlxError("普通 TTS 需要显式预置音色")
            selection = {"voice": voice}
        if "speed" in extras:
            _finite_range(extras["speed"], 0.25, 4.0, "speed")
        if "gain" in extras:
            _finite_range(extras["gain"], -10.0, 10.0, "gain")
        if "sample_rate" in extras and (type(extras["sample_rate"]) is not int or extras["sample_rate"] not in (8000, 16000, 24000, 32000, 44100)):
            raise OmlxError("SiliconFlow WAV sample_rate 参数无效")
        if "max_tokens" in extras and (type(extras["max_tokens"]) is not int or not 1 <= extras["max_tokens"] <= 32000):
            raise OmlxError("SiliconFlow max_tokens 参数无效")
        return {"model": model, "input": text, "response_format": "wav", "stream": False, **selection, **extras}


class CloudTTS:
    """Explicit ordinary/clone selection, without model-name or Cherry fallback."""

    def __init__(self, model: str, client: OpenAICompatibleClient, voice: str | None = None,
                 parameters: dict | None = None, clone_supported: bool = False,
                 language: str | None = None):
        self.model, self.client, self.voice = model, client, voice
        self.parameters = dict(parameters or {})
        self.clone_supported = clone_supported
        if language is not None:
            raise OmlxError("所选云端 TTS 方言没有独立 language 字段；请通过输入文字表达语言")
        self.last_quality_flags: list[str] = []

    def synthesize(self, text: str, out_path: Path, ref_audio: Path | None,
                   ref_text: str | None) -> float:
        self.last_quality_flags = []
        extras = dict(self.parameters)
        voice = self.voice
        if ref_audio is not None or ref_text is not None:
            if not self.clone_supported or not self.client.supports_reference_clone:
                raise OmlxError("所选服务未接入直接参考音频克隆")
            if ref_audio is None or not isinstance(ref_text, str) or not ref_text.strip():
                raise OmlxError("克隆参考音频和原文必须成对提供")
            if voice is not None:
                raise OmlxError("克隆参考与预置音色不能同时选择")
            _, reference = self.client._upload_bytes(ref_audio)
            extras.update(ref_audio=base64.b64encode(reference).decode("ascii"), ref_text=ref_text)
        self.client.audio_speech(text, self.model, voice, out_path, extras)
        return wav_response_duration(out_path.read_bytes())
