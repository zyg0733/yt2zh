"""demucs-mlx 人声/背景分离后端（htdemucs，默认关，ARCHITECTURE §2）。

依赖：pip install demucs-mlx（仅 macOS Apple Silicon）。import 在函数内部。
"""

from __future__ import annotations

from pathlib import Path

_MODEL_HINT = (
    "demucs-mlx 未安装。请在真机 venv 中执行：\n"
    "  uv pip install demucs-mlx\n"
    "模型（htdemucs）会在首次运行时自动下载。"
)


class DemucsSeparator:
    def __init__(self, model: str = "htdemucs", sample_rate: int = 44100):
        self.model = model
        self.sample_rate = sample_rate

    def separate(self, audio: Path, out_dir: Path) -> tuple[Path, Path]:
        try:
            import numpy as np  # noqa: PLC0415
            import soundfile as sf  # noqa: PLC0415
            from demucs_mlx import pretrained  # noqa: PLC0415
        except ImportError as e:  # pragma: no cover - 沙箱无 mlx
            raise RuntimeError(_MODEL_HINT) from e

        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        vocals_path = out_dir / "02_vocals.wav"
        accomp_path = out_dir / "02_accompaniment.wav"

        bag = pretrained.get_model(self.model)
        wav, sr = sf.read(str(audio), dtype="float32", always_2d=True)
        # demucs-mlx: (channels, samples) -> sources (n_sources, channels, samples)
        sources = bag.separate(wav.T)
        names = getattr(bag, "sources", ["drums", "bass", "other", "vocals"])
        idx = list(names).index("vocals")
        vocals = sources[idx]
        accompaniment = np.sum(
            [sources[i] for i in range(len(names)) if i != idx], axis=0
        )
        sf.write(str(vocals_path), vocals.T, sr)
        sf.write(str(accomp_path), accompaniment.T, sr)
        return vocals_path, accomp_path
