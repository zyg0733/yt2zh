"""mlx-whisper ASR 后端（词级时间戳）。

依赖：pip install mlx-whisper（仅 macOS Apple Silicon）。
沙箱/CI 无 mlx，import 置于函数内部并给出友好错误。
"""

from __future__ import annotations

from pathlib import Path

from yt2zh.schemas import Segment, Word

_MODEL_HINT = (
    "mlx-whisper 未安装。请在真机 venv 中执行：\n"
    "  uv pip install mlx-whisper\n"
    "模型会在首次运行时自动从 Hugging Face 下载（默认 "
    "mlx-community/whisper-large-v3-turbo）。"
)


class MlxWhisperASR:
    def __init__(self, model: str = "mlx-community/whisper-large-v3-turbo"):
        self.model = model

    def transcribe(self, audio: Path) -> list[Segment]:
        try:
            import mlx_whisper  # noqa: PLC0415
        except ImportError as e:  # pragma: no cover - 沙箱无 mlx
            raise RuntimeError(_MODEL_HINT) from e

        result = mlx_whisper.transcribe(
            str(audio),
            path_or_hf_repo=self.model,
            word_timestamps=True,
            condition_on_previous_text=False,
        )
        segments: list[Segment] = []
        for i, seg in enumerate(result.get("segments", []), start=1):
            words = [
                Word(
                    start=float(w["start"]),
                    end=float(w["end"]),
                    text=str(w["word"]).strip(),
                )
                for w in seg.get("words", [])
            ]
            segments.append(
                Segment(
                    id=i,
                    start=float(seg["start"]),
                    end=float(seg["end"]),
                    text=str(seg["text"]).strip(),
                    words=words,
                )
            )
        return segments
