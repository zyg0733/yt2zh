"""mlx-audio Qwen3-TTS 后端（中文配音，支持 3 秒参考音频克隆音色）。

依赖：pip install mlx-audio（仅 macOS Apple Silicon）。import 在函数内部。
模型默认 Qwen/Qwen3-TTS-1.7B-Base（Apache-2.0）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import numpy as np

from yt2zh import wavutil

_MODEL_HINT = (
    "mlx-audio 未安装。请在真机 venv 中执行：\n"
    "  uv pip install mlx-audio\n"
    "模型会在首次运行时自动下载（默认 mlx-community/Qwen3-TTS-1.7B-Base-4bit）。"
)


class Qwen3TTS:
    def __init__(
        self,
        model: str = "mlx-community/Qwen3-TTS-1.7B-Base-4bit",
        voice: str = "Cherry",
        sample_rate: int = 24000,
    ):
        self.model = model
        self.voice = voice
        self.sample_rate = sample_rate
        self._tts = None

    def _load(self):
        if self._tts is not None:
            return
        try:
            from mlx_audio.tts.utils import load_model  # noqa: PLC0415
        except ImportError as e:  # pragma: no cover - 沙箱无 mlx
            raise RuntimeError(_MODEL_HINT) from e
        self._tts = load_model(self.model)

    def synthesize(
        self,
        text: str,
        out_path: Path,
        ref_audio: Optional[Path],
        ref_text: Optional[str],
    ) -> float:
        self._load()
        kwargs: dict = {"text": text, "voice": self.voice, "verbose": False}
        if ref_audio is not None:
            # 克隆模式：3 秒参考音频 + 对应文本（ARCHITECTURE §5 音色克隆）
            kwargs.pop("voice")
            kwargs["ref_audio"] = str(ref_audio)
            if ref_text:
                kwargs["ref_text"] = ref_text
        results = self._tts.generate(**kwargs)

        chunks = []
        sr = self.sample_rate
        for item in results:
            audio = np.asarray(item.audio, dtype=np.float32)
            chunks.append(audio)
            sr = int(getattr(item, "sample_rate", sr))
        if not chunks:
            raise RuntimeError("Qwen3-TTS 未返回音频")
        pcm = np.concatenate(chunks)
        pcm = np.clip(pcm, -1.0, 1.0)
        samples = (pcm * 32767.0).astype(np.int16)

        # 统一转成 16-bit PCM wav（若采样率不同，先线性重采样到 DEFAULT_SR）
        from array import array

        arr = array("h", samples.tobytes())
        if sr != wavutil.DEFAULT_SR:
            arr = wavutil.resample_speed(arr, sr / wavutil.DEFAULT_SR)
            sr = wavutil.DEFAULT_SR
        wavutil.write_wav(out_path, arr, sr=sr)
        return wavutil.clip_seconds(arr, sr)
