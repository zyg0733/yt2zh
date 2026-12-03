"""omlx TTS 后端：POST /v1/audio/speech（Qwen3-TTS，中文配音）。

音色克隆字段名已对照 omlx 源码核实（omlx/api/audio_models.py 的
AudioSpeechRequest + omlx/engine/tts.py）：请求体扩展字段为
``ref_audio``（base64 wav 字节）+ ``ref_text``（参考文本），
并非 OpenAI TTS 标准字段。已核实的服务端行为：

- ``ref_audio`` 提供而 ``ref_text`` 缺失 → HTTP 400（我们在本地前置拦截）；
- 参考音频必须在阶段内准备为 ≤8s，并与 ref_text 对应；后端拒绝长参考，
  不在持有完整参考文本时静默截断音频；
- 老版本 omlx（无 ref_audio 支持）的 pydantic 会**静默忽略**未知字段——
  克隆不生效但不报错。要求 omlx ≥ 0.3.12（ref_audio/ref_text 已合入）；
  Base 克隆模型拒绝参考时失败；只有真正支持预置音色的模型允许回退。

返回时长用 stdlib wave 读合成后的 wav 文件。
"""

from __future__ import annotations

import base64
import io
import logging
import re
import wave
from pathlib import Path
from typing import Optional

from yt2zh.backends.omlx_client import OmlxClient, OmlxError, wav_response_duration, bounded_file_bytes
from yt2zh.errors import JobCanceledError

logger = logging.getLogger(__name__)

# 克隆参考音频截断长度（秒）：整段 vocals（1 小时 ≈115MB）base64 每句重发
# 不可接受；TTS 克隆只需几秒钟干净参考。
REF_AUDIO_MAX_SECONDS = 8.0

# 服务端拒绝克隆扩展字段时的回退状态码（422 校验失败 / 400 参数错误）
_CLONE_FALLBACK_STATUSES = (400, 422)


def reference_wav_bytes(path: Path, max_seconds: float = REF_AUDIO_MAX_SECONDS) -> bytes:
    """完整读取有界参考，不截断已经与参考文本配对的音频。"""
    try:
        with wave.open(io.BytesIO(bounded_file_bytes(path, 14 * 1024 * 1024 + 4096)), "rb") as wf:
            params = wf.getparams()
            limit = wf.getnframes()
            if wf.getframerate() <= 0 or limit > int(max_seconds * wf.getframerate()):
                raise OmlxError("克隆参考超过 8 秒，请先截取短片段并重新取得对应参考文本")
            frame_bytes = wf.getnchannels() * wf.getsampwidth()
            if limit <= 0 or frame_bytes <= 0 or limit * frame_bytes > 14 * 1024 * 1024:
                raise ValueError("reference audio exceeds clone budget")
            frames = wf.readframes(limit)
            if len(frames) != limit * frame_bytes:
                raise ValueError("truncated reference audio")
    except (OSError, wave.Error, EOFError, ValueError, OverflowError):
        raise OmlxError("克隆参考音轨无效、已截断或超出安全大小限制") from None
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setparams(params)
        out.writeframes(frames)
    return buf.getvalue()


class OmlxTTS:
    def __init__(
        self,
        model: str = "Qwen3-TTS-1.7B-Base-8bit",
        voice: str = "Cherry",
        client: OmlxClient | None = None,
        emit=None,
        language: str | None = None,
        temperature: float | None = None,
    ):
        self.model = model
        self.language = {"zh": "Chinese", "en": "English"}.get(language, language)
        # Omit None so the service retains its own default. Zero is a real
        # explicit sampling choice and must survive every synthesis path.
        self.temperature = temperature
        self.voice = voice
        # Base/F5/IndexTTS 克隆模型不可把任意 Cherry 当作有效预置音色。
        basename = model.rsplit("/", 1)[-1].lower()
        self.supports_preset_voice = bool(
            re.match(r"^qwen3-tts-(?:12hz-)?(?:1\.7b|0\.6b)-customvoice(?:-|$)", basename)
            or basename.startswith("kokoro-")
        )
        self.client = client or OmlxClient()
        # 可选 job 事件桥：克隆降级 warn 同时上 UI（synthesize 阶段会注入；
        # 后端脱离 job 上下文时为 None，只写 logger）
        self.emit = emit
        self.last_quality_flags: list[str] = []
        # 参考音频 base64 缓存：避免每句重复读盘+编码同一段参考
        self._ref_b64_cache: dict[str, tuple[tuple, str]] = {}

    def _warn(self, message: str) -> None:
        """warn 双通道：logger + job emit（若已注入）。"""
        logger.warning(message)
        if self.emit is not None:
            try:
                self.emit({"type": "log", "level": "warn", "message": message})
            except Exception:  # noqa: BLE001 - 事件桥异常不影响合成
                pass

    def _ref_audio_b64(self, ref_audio: Path) -> str:
        self._check_cancel()
        key = str(ref_audio)
        try:
            info = ref_audio.stat()
            stamp = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
            cached = self._ref_b64_cache.get(key)
            if cached is not None and cached[0] == stamp:
                return cached[1]
            encoded = base64.b64encode(reference_wav_bytes(ref_audio)).decode("ascii")
            self._check_cancel()
            after = ref_audio.stat()
            if stamp != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise OmlxError("克隆参考音轨发生变化，请重新生成参考音频")
        except OSError:
            raise OmlxError("克隆参考音轨无法读取，请检查文件权限") from None
        self._ref_b64_cache[key] = stamp, encoded
        return encoded

    def _check_cancel(self) -> None:
        canceled = getattr(self.client, "is_canceled", None)
        if canceled is not None and canceled():
            raise JobCanceledError()

    def synthesize(
        self,
        text: str,
        out_path: Path,
        ref_audio: Optional[Path],
        ref_text: Optional[str],
    ) -> float:
        self.last_quality_flags = []
        self._check_cancel()
        extra_fields: Optional[dict] = None
        if ref_text is not None:
            if not isinstance(ref_text, str):
                raise OmlxError("克隆参考文本无效")
            ref_text = ref_text.strip()
        if ref_audio is None or not ref_text:
            if not self.supports_preset_voice:
                self.last_quality_flags.append("VOICE_REFERENCE_UNAVAILABLE")
                raise OmlxError("该 TTS 克隆模型需要有效参考音频和对应参考文本，无法使用预置音色")
        if ref_audio is not None and not ref_text:
            # 有参考音频却无参考文本：克隆请求注定失败（服务端无法对齐），
            # 直接用预置音色，省一次注定失败的请求
            self._warn(
                "克隆参考缺少 ref_text，"
                f"跳过克隆直接使用预置音色 {self.voice}"
            )
            self.last_quality_flags.append("VOICE_REFERENCE_UNAVAILABLE")
            ref_audio = None
        if ref_audio is not None:
            # 音频已由阶段选为最终短片段，文本须来自同一片段。
            extra_fields = {
                "ref_audio": self._ref_audio_b64(ref_audio),
                "ref_text": ref_text,
            }

        generation_fields = {"language": self.language} if self.language else {}
        if self.temperature is not None:
            generation_fields["temperature"] = self.temperature
        if extra_fields is not None:
            extra_fields.update(generation_fields)
            try:
                self.client.audio_speech(
                    text, self.model, self.voice if self.supports_preset_voice else None, out_path,
                    extra_fields=extra_fields,
                )
            except OmlxError as e:
                if (self.supports_preset_voice and e.status in _CLONE_FALLBACK_STATUSES
                        and e.clone_rejected):
                    # 服务端不识别/拒绝克隆扩展字段 → 回退预置音色重试
                    self._warn(
                        f"omlx TTS 不接受 ref_audio 克隆字段（HTTP {e.status}），"
                        f"回退预置音色 {self.voice}"
                    )
                    self.last_quality_flags.append("VOICE_REFERENCE_UNAVAILABLE")
                    self.client.audio_speech(
                        text, self.model, self.voice, out_path, extra_fields=generation_fields or None
                    )
                else:
                    raise
        else:
            if generation_fields:
                self.client.audio_speech(text, self.model, self.voice, out_path, extra_fields=generation_fields)
            else:
                self.client.audio_speech(text, self.model, self.voice, out_path)

        return _wav_duration(out_path)


def _wav_duration(path: Path) -> float:
    """stdlib wave 读合成 wav 的时长（秒）。"""
    try:
        return wav_response_duration(path.read_bytes())
    except OSError:
        raise OmlxError("oMLX TTS 音轨无法读取，请检查产物权限与磁盘空间") from None
