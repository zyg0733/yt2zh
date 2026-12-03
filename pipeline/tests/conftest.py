"""pytest 公共 fixtures：全部使用 mock 后端，无网络、无 ffmpeg、无 mlx。"""

from __future__ import annotations

from pathlib import Path

import pytest

from yt2zh import wavutil
from yt2zh.backends.base import Backends
from yt2zh.backends.mock import (
    MockASRBackend,
    MockSeparatorBackend,
    MockTranslateBackend,
    MockTTSBackend,
)
from yt2zh.job import JobContext
from yt2zh.schemas import JobOptions


@pytest.fixture(autouse=True)
def _clear_engine_caches():
    """engine 模块的 PyPI latest TTL 缓存跨测试清理（避免缓存穿透污染）。"""
    from yt2zh import engine as engine_mod

    engine_mod._clear_latest_cache()
    yield
    engine_mod._clear_latest_cache()


@pytest.fixture()
def mock_backends_fixture() -> Backends:
    return Backends(
        asr=MockASRBackend(),
        translator=MockTranslateBackend(),
        tts=MockTTSBackend(),
        separator=MockSeparatorBackend(),
        rewriter=MockTranslateBackend(),
    )


@pytest.fixture()
def ctx_factory(tmp_path: Path, mock_backends_fixture: Backends):
    events: list[dict] = []

    def make(
        options: JobOptions | None = None,
        backends: Backends | None = None,
        canceled: bool = False,
        job_dir: Path | None = None,
    ) -> JobContext:
        return JobContext(
            job_dir=job_dir or tmp_path,
            options=options or JobOptions(mock=True),
            backends=backends or mock_backends_fixture,
            emit=events.append,
            is_canceled=lambda: canceled,
        )

    make.events = events  # type: ignore[attr-defined]
    return make


def make_test_wav(path: Path, seconds: float = 12.0) -> Path:
    """生成带“语音包络”的测试 wav：burst 正弦 + 间隔静音（模拟说话节奏）。

    优先用 numpy，未安装时退回纯 stdlib math/array。
    """
    sr = wavutil.DEFAULT_SR
    n = int(seconds * sr)
    try:
        import numpy as np

        t = np.arange(n) / sr
        # 语音包络：0.5s 有声 / 0.25s 静音交替
        envelope = ((t % 0.75) < 0.5).astype(np.float32)
        carrier = np.sin(2 * np.pi * 220 * t) + 0.5 * np.sin(2 * np.pi * 440 * t)
        pcm = (envelope * carrier * 0.4 * 32767).astype(np.int16)
        from array import array

        samples = array("h", pcm.tobytes())
    except ImportError:
        import math
        from array import array

        samples = array("h", bytes(n * 2))
        for i in range(n):
            tt = i / sr
            env = 1.0 if (tt % 0.75) < 0.5 else 0.0
            v = env * 0.4 * (math.sin(2 * math.pi * 220 * tt) + 0.5 * math.sin(2 * math.pi * 440 * tt))
            samples[i] = int(v * 32767)
    wavutil.write_wav(path, samples, sr)
    return path


@pytest.fixture(autouse=True)
def isolated_source_store(tmp_path, monkeypatch):
    """Unit tests never use the user persistent media store."""
    monkeypatch.setenv("YT2ZH_SOURCES_ROOT", str(tmp_path / "shared-sources"))


@pytest.fixture(autouse=True)
def isolated_network_and_credentials(monkeypatch):
    """Unit tests may use synthetic loopback servers, never live model services.

    Actual cloud execution requires the user's separate authorization. This
    guard also prevents a mistaken default client from reaching their local
    providers while exercising HTTP transport under an unsandboxed test run.
    """
    import socket
    for name in ("OMLX_API_KEY", "LMSTUDIO_API_KEY", "OPENAI_API_KEY", "SILICONFLOW_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def check(address):
        if isinstance(address, tuple) and len(address) >= 2:
            host, port = str(address[0]).lower(), address[1]
            if host not in {"localhost", "::1", "127.0.0.1"} or port in {8000, 1234, 1235}:
                raise PermissionError("unit tests cannot contact real model or cloud services")

    def connect(sock, address):
        check(address)
        return original_connect(sock, address)

    def connect_ex(sock, address):
        check(address)
        return original_connect_ex(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
