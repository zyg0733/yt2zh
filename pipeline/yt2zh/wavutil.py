"""纯 stdlib WAV 工具（16-bit PCM），供 mock 后端、对齐与测试使用。

不变调变速优先走外部引擎：rubberband（有则最佳）→ ffmpeg atempo 滤镜链
（0.5–2.0 分级串联）；都不可用时回退 resample_speed 线性插值重采样
（会变调，调用方负责 warn）。
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
import wave
from array import array
from pathlib import Path

DEFAULT_SR = 16000


def read_wav(path: str | Path) -> tuple[int, array]:
    """读取 16-bit PCM wav，返回 (sample_rate, 单声道 samples array('h'))。"""
    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        n = wf.getnframes()
        raw = wf.readframes(n)
    if width != 2:
        raise ValueError(f"仅支持 16-bit PCM wav，{path} sampwidth={width}")
    samples = array("h")
    samples.frombytes(raw)
    if channels > 1:
        # 隔行切片 + zip 求和（C 层循环），比双重 Python 循环快一个量级
        chans = [samples[c::channels] for c in range(channels)]
        samples = array(
            "h", (int(sum(vals) / channels) for vals in zip(*chans))
        )
    return sr, samples


def write_wav(path: str | Path, samples: array, sr: int = DEFAULT_SR) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(samples.tobytes())


def wav_duration(path: str | Path) -> float:
    with wave.open(str(path), "rb") as wf:
        return wf.getnframes() / wf.getframerate()


def silence(seconds: float, sr: int = DEFAULT_SR) -> array:
    return array("h", bytes(max(0, int(round(seconds * sr))) * 2))


def sine(
    seconds: float, freq: float = 220.0, amp: float = 0.3, sr: int = DEFAULT_SR
) -> array:
    n = max(0, int(round(seconds * sr)))
    out = array("h", bytes(n * 2))
    scale = int(amp * 32767)
    w = 2.0 * math.pi * freq / sr
    for i in range(n):
        out[i] = int(scale * math.sin(w * i))
    return out


def resample_speed(samples: array, factor: float, engine: str = "wave") -> array:
    """变速（factor > 1 加速变短）。engine='wave' 为线性插值近似；
    engine='ffmpeg' 预留（真实环境改用 ffmpeg atempo/rubberband 滤镜链）。"""
    if engine not in ("wave", "ffmpeg"):
        raise ValueError(f"未知变速引擎: {engine}")
    # ffmpeg 引擎在真实环境中由 stages/align.py 的子进程封装接管；
    # 此处统一走 wave 近似，保证接口可注入替换。
    if factor <= 0:
        raise ValueError("factor 必须 > 0")
    n = len(samples)
    if n == 0 or abs(factor - 1.0) < 1e-6:
        return array("h", samples)
    out_len = max(1, int(round(n / factor)))
    out = array("h", bytes(out_len * 2))
    step = (n - 1) / out_len if out_len > 1 else 0.0
    for i in range(out_len):
        pos = i * step
        j = int(pos)
        frac = pos - j
        if j + 1 < n:
            v = samples[j] * (1.0 - frac) + samples[j + 1] * frac
        else:
            v = samples[j]
        out[i] = max(-32768, min(32767, int(v)))
    return out


def overlay(base: array, clip: array, offset_samples: int) -> None:
    """将 clip 叠加（混音）到 base 的 offset 处，饱和截断防溢出。"""
    start = max(0, offset_samples)
    end = min(len(base), offset_samples + len(clip))
    if start >= end:
        return
    clip_start = start - offset_samples
    for i in range(start, end):
        v = base[i] + clip[clip_start + (i - start)]
        base[i] = max(-32768, min(32767, v))


def clip_seconds(samples: array, sr: int) -> float:
    return len(samples) / sr if sr else 0.0


# ---------------------------------------------------------------------------
# 时间窗切片（音色克隆参考截取等）
# ---------------------------------------------------------------------------


def extract_slice(
    src_path: str | Path, start_s: float, end_s: float, out_path: str | Path
) -> None:
    """从 wav 按时间窗截取片段写入 out_path（保留原采样率）。"""
    sr, samples = read_wav(src_path)
    i0 = max(0, min(len(samples), int(round(start_s * sr))))
    i1 = max(0, min(len(samples), int(round(end_s * sr))))
    if i1 <= i0:
        raise ValueError(f"切片窗口为空：[{start_s}, {end_s}]（{src_path}）")
    write_wav(out_path, samples[i0:i1], sr)


def rms(samples: array) -> float:
    """采样均方根（静音判定用）。"""
    n = len(samples)
    if n == 0:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / n)


# ---------------------------------------------------------------------------
# 不变调变速（rubberband / ffmpeg atempo 滤镜链）
# ---------------------------------------------------------------------------

# atempo 滤镜单级合法范围；超出时分级串联
_ATEMPO_MIN = 0.5
_ATEMPO_MAX = 2.0

_STRETCH_TIMEOUT = 300.0


def atempo_chain(factor: float) -> list[float]:
    """把变速倍率分解为若干 [0.5, 2.0] 内的 atempo 级联（ffmpeg 滤镜链）。"""
    if factor <= 0:
        raise ValueError("factor 必须 > 0")
    chain: list[float] = []
    f = factor
    while f > _ATEMPO_MAX:
        chain.append(_ATEMPO_MAX)
        f /= _ATEMPO_MAX
    while f < _ATEMPO_MIN:
        chain.append(_ATEMPO_MIN)
        f /= _ATEMPO_MIN
    chain.append(f)
    return chain


def preferred_stretch_engine() -> str:
    """探测可用的不变调变速引擎：rubberband > ffmpeg > wave（变调回退）。"""
    if shutil.which("rubberband"):
        return "rubberband"
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    return "wave"


def time_stretch(
    samples: array,
    factor: float,
    sr: int = DEFAULT_SR,
    engine: str | None = None,
) -> array:
    """不变调变速（factor > 1 加速变短）。

    engine='rubberband'/'ffmpeg' 走外部子进程（写临时 wav → 滤镜 → 读回）；
    engine=None 自动探测；外部引擎不可用时调用方应自行回退
    resample_speed（此处 engine='wave' 显式请求变调重采样）。
    """
    if factor <= 0:
        raise ValueError("factor 必须 > 0")
    if len(samples) == 0 or abs(factor - 1.0) < 1e-6:
        return array("h", samples)
    if engine is None:
        engine = preferred_stretch_engine()
    if engine == "wave":
        return resample_speed(samples, factor)
    if engine not in ("rubberband", "ffmpeg"):
        raise ValueError(f"未知变速引擎: {engine}")

    exe = shutil.which(engine)
    if exe is None:
        raise FileNotFoundError(f"{engine} 不可用")

    fd_in, in_name = tempfile.mkstemp(suffix=".wav", prefix="yt2zh_stretch_in_")
    fd_out, out_name = tempfile.mkstemp(suffix=".wav", prefix="yt2zh_stretch_out_")
    os.close(fd_in)
    os.close(fd_out)
    tmp_in, tmp_out = Path(in_name), Path(out_name)
    try:
        write_wav(tmp_in, samples, sr)
        if engine == "rubberband":
            # rubberband CLI 默认保调；--time 为时长倍率（factor 的倒数）
            cmd = [exe, "--time", f"{1.0 / factor:.6f}", str(tmp_in), str(tmp_out)]
        else:
            chain = ",".join(f"atempo={c:.6f}" for c in atempo_chain(factor))
            cmd = [
                exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(tmp_in),
                "-af",
                chain,
                "-ac",
                "1",
                "-ar",
                str(sr),
                str(tmp_out),
            ]
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=_STRETCH_TIMEOUT
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"{engine} 变速失败（code={proc.returncode}）："
                f"{proc.stderr.strip()[:300]}"
            )
        out_sr, out = read_wav(tmp_out)
        if len(out) == 0:
            raise RuntimeError(f"{engine} 变速产出为空")
        if out_sr != sr:
            out = resample_speed(out, out_sr / sr)
        return out
    finally:
        tmp_in.unlink(missing_ok=True)
        tmp_out.unlink(missing_ok=True)
