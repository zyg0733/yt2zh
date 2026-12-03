"""阶段 2：separate — demucs-mlx 人声/背景分离（可选，默认关）。

产物：02_vocals.wav、02_accompaniment.wav。
"""

from __future__ import annotations

from yt2zh.errors import StageError
from yt2zh.schemas import StageResult


def run(ctx) -> StageResult:
    if ctx.backends.separator is None:
        raise StageError(
            "SEPARATE_FAILED", "未配置 separator backend", "separate"
        )
    source = ctx.job_dir / "01_source.wav"
    if not source.exists():
        raise StageError("SEPARATE_FAILED", "缺少 01_source.wav", "separate")
    ctx.emit({"type": "log", "level": "info", "message": "人声/背景分离中…"})
    vocals, accompaniment = ctx.backends.separator.separate(source, ctx.job_dir)
    return StageResult(
        artifacts=[vocals.name, accompaniment.name],
        summary="人声/背景分离完成",
    )
