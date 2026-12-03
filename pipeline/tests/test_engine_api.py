"""契约 v2 测试：引擎管理端点、job.log 落盘/tail、YTDLP_OUTDATED、omlx_base_url。

全程 mock/monkeypatch：不真实联网、不真实跑 pip install -U。
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from yt2zh import engine as engine_mod  # noqa: E402
from yt2zh.backends.factory import build_backends  # noqa: E402
from yt2zh.backends.mock import mock_backends  # noqa: E402
from yt2zh.errors import StageError  # noqa: E402
from yt2zh.job import JobRunner  # noqa: E402
from yt2zh.schemas import JobOptions  # noqa: E402
from yt2zh.server import create_app  # noqa: E402
from yt2zh.stages import download as download_mod  # noqa: E402

from conftest import make_test_wav  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    app = create_app(jobs_root=tmp_path / "jobs", token="test-token")
    c = TestClient(app)
    c.headers["X-YT2ZH-Token"] = "test-token"
    c.app_state = app.state  # type: ignore[attr-defined]
    try:
        yield c
    finally:
        c.close()


def _fake_run(outputs: dict[str, tuple[str, int]], default=("", 1)):
    """构造 subprocess.run 替身：outputs 映射 cmd[0] → (stdout, returncode)。"""

    def fake_run(cmd, **kwargs):
        stdout, code = outputs.get(cmd[0], default)
        return SimpleNamespace(returncode=code, stdout=stdout, stderr="")

    return fake_run


def _patch_engine_probes(
    monkeypatch,
    ytdlp_path="/venv/bin/yt-dlp",
    ffmpeg_path="/usr/bin/ffmpeg",
    prefix="/venv",
    latest="2026.09.22",
):
    """统一替换 engine 模块的外部依赖：which / subprocess / PyPI / sys.prefix。"""
    paths = {"yt-dlp": ytdlp_path, "ffmpeg": ffmpeg_path}
    monkeypatch.setattr(
        engine_mod.shutil, "which", lambda name: paths.get(name)
    )
    monkeypatch.setattr(
        engine_mod.subprocess,
        "run",
        _fake_run(
            {
                ytdlp_path: ("2026.09.15\n", 0),
                ffmpeg_path: ("ffmpeg version 7.1 Copyright (c)\n", 0),
                # pip 更新命令（sys.executable -m pip ...）默认成功
                engine_mod.sys.executable: ("Successfully installed yt-dlp\n", 0),
            }
        ),
    )
    monkeypatch.setattr(engine_mod.sys, "prefix", prefix)
    # These cases exercise the mocked venv/pip update branch. A uv-created
    # development venv may omit pip; do not let host inventory select another
    # branch that writes/downloads a standalone engine outside the fixture.
    monkeypatch.setattr(engine_mod, "_pip_available", lambda: True)

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"info": {"version": latest}}).encode("utf-8")

    monkeypatch.setattr(
        engine_mod.urllib.request, "urlopen", lambda *a, **k: _FakeResp()
    )


# ---------------------------------------------------------------------------
# GET /engine/status
# ---------------------------------------------------------------------------


def test_engine_status_ok(client, monkeypatch):
    _patch_engine_probes(monkeypatch)
    resp = client.get("/engine/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ytdlp"] == {
        "version": "2026.09.15",
        "path": "/venv/bin/yt-dlp",
        "managed": True,
    }
    assert body["ffmpeg"] == {"version": "7.1", "path": "/usr/bin/ffmpeg"}
    assert body["update"]["available"] is True
    assert body["update"]["latest"] == "2026.09.22"
    assert body["update"]["checked_at"]


def test_engine_status_unmanaged_path(client, monkeypatch):
    """yt-dlp 来自用户 PATH（venv 外）→ managed=false。"""
    _patch_engine_probes(monkeypatch, ytdlp_path="/usr/local/bin/yt-dlp")
    body = client.get("/engine/status").json()
    assert body["ytdlp"]["managed"] is False
    assert body["ytdlp"]["version"] == "2026.09.15"


def test_engine_status_degrades_when_ffmpeg_missing(client, monkeypatch):
    """ffmpeg 缺失：字段为 null，端点仍 200（不得 500）。"""
    _patch_engine_probes(monkeypatch, ffmpeg_path=None)
    resp = client.get("/engine/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ffmpeg"] == {"version": None, "path": None}
    assert body["ytdlp"]["version"] == "2026.09.15"


def test_engine_status_degrades_when_latest_check_fails(client, monkeypatch):
    """PyPI 检查失败：update.available/latest 为 null，端点仍 200。"""
    _patch_engine_probes(monkeypatch)

    def _boom(*a, **k):
        raise OSError("offline")

    monkeypatch.setattr(engine_mod.urllib.request, "urlopen", _boom)
    resp = client.get("/engine/status")
    assert resp.status_code == 200
    update = resp.json()["update"]
    assert update["available"] is None
    assert update["latest"] is None
    assert update["checked_at"]


def test_engine_status_degrades_when_ytdlp_missing(client, monkeypatch):
    _patch_engine_probes(monkeypatch, ytdlp_path=None)
    body = client.get("/engine/status").json()
    assert body["ytdlp"] == {"version": None, "path": None, "managed": False}
    assert body["update"]["available"] is None
    assert body["update"]["latest"] == "2026.09.22"


# ---------------------------------------------------------------------------
# POST /engine/update
# ---------------------------------------------------------------------------


def test_engine_update_unmanaged_409(client, monkeypatch):
    _patch_engine_probes(monkeypatch, ytdlp_path="/usr/local/bin/yt-dlp")
    resp = client.post("/engine/update")
    assert resp.status_code == 409
    err = resp.json()["error"]
    assert err["code"] == "ENGINE_UNMANAGED"
    assert "message" in err and "stage" in err


def test_engine_update_busy_409(client, monkeypatch):
    _patch_engine_probes(monkeypatch)
    updater = client.app_state.engine
    with updater._lock:
        updater._busy = True  # 模拟更新进行中
    resp = client.post("/engine/update")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "ENGINE_UPDATE_BUSY"


def test_engine_update_async_broadcasts_terminal_event(client, monkeypatch):
    """托管更新：异步线程跑假 pip，终态 engine 事件广播给监听器。"""
    _patch_engine_probes(monkeypatch)
    updater = client.app_state.engine
    events: list[dict] = []
    updater.add_listener(events.append)

    resp = client.post("/engine/update")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

    updater.thread.join(timeout=10)
    terminal = [e for e in events if e["type"] == "engine"]
    assert len(terminal) == 1
    assert terminal[0]["ok"] is True
    assert terminal[0]["from"] == "2026.09.15"
    assert terminal[0]["to"] == "2026.09.15"  # 假 pip 后版本探测不变
    assert any(e["type"] == "log" for e in events)  # 进度日志事件
    assert updater.busy is False  # 忙标志复位


def test_engine_update_pip_failure_broadcasts_not_ok(client, monkeypatch):
    _patch_engine_probes(monkeypatch)
    updater = client.app_state.engine
    events: list[dict] = []
    updater.add_listener(events.append)

    real_run = engine_mod.subprocess.run

    def fake_run(cmd, **kwargs):
        if cmd[:3] == [engine_mod.sys.executable, "-m", "pip"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(engine_mod.subprocess, "run", fake_run)
    assert client.post("/engine/update").status_code == 200
    updater.thread.join(timeout=10)
    terminal = [e for e in events if e["type"] == "engine"]
    assert terminal[0]["ok"] is False
    assert "boom" in terminal[0]["message"]


# ---------------------------------------------------------------------------
# GET /engine/events（SSE 逻辑层验证，避免 TestClient 阻塞长流）
# ---------------------------------------------------------------------------


def test_engine_events_broadcast_to_subscribers(client, monkeypatch):
    _patch_engine_probes(monkeypatch)
    manager = client.app_state.manager
    q = manager.engine_subscribe()
    try:
        manager.engine_broadcast(
            {"type": "engine", "ok": True, "from": "a", "to": "b", "message": "m"}
        )
        # loop 未绑定（TestClient 未真正发起 SSE 请求）时 bridge 直接返回；
        # 这里验证订阅/退订与 updater → manager 的监听链路
        assert q in manager.engine_subscribers
    finally:
        manager.engine_unsubscribe(q)
    assert q not in manager.engine_subscribers


def test_engine_events_sse_stream_receives_terminal_event(client, monkeypatch):
    """端到端 SSE：订阅 /engine/events 后触发更新，流收到 engine 终态事件。"""
    _patch_engine_probes(monkeypatch)
    bodies: list[str] = []

    def consume():
        with client.stream("GET", "/engine/events") as resp:
            assert resp.status_code == 200
            bodies.append(resp.read().decode("utf-8"))

    import threading

    t = threading.Thread(target=consume, daemon=True)
    t.start()
    # 等 SSE 端点挂上 loop 与订阅队列
    deadline = time.time() + 10
    while not client.app_state.manager.engine_subscribers:
        assert time.time() < deadline, "SSE 订阅未及时建立"
        time.sleep(0.05)
    assert client.post("/engine/update").status_code == 200
    t.join(timeout=10)
    assert not t.is_alive(), "SSE 流应在 engine 终态事件后结束"
    events = [
        json.loads(line[len("data: "):])
        for line in bodies[0].splitlines()
        if line.startswith("data: ")
    ]
    terminal = [e for e in events if e["type"] == "engine"]
    assert terminal and terminal[0]["ok"] is True
    assert set(terminal[0]) >= {"type", "ok", "from", "to", "message"}
    assert any(e["type"] == "log" for e in events)


# ---------------------------------------------------------------------------
# job.log 落盘 + GET /jobs/{job_id}/logs
# ---------------------------------------------------------------------------


def _run_mock_job(tmp_path, jobs_root=None):
    src = make_test_wav(tmp_path / "in.wav", seconds=6.0)
    runner = JobRunner(
        str(src), JobOptions(mock=True, output="m4a"), mock_backends(), jobs_root or tmp_path / "j"
    )
    runner.run(str(src))
    assert runner.status.state == "done"
    return runner


def test_job_log_persisted_to_disk(tmp_path):
    runner = _run_mock_job(tmp_path)
    log_path = runner.job_dir / "job.log"
    assert log_path.exists()
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert lines, "job.log 不应为空"
    for line in lines:
        # 格式："ISO时间 [level] stage message"
        assert " [" in line and "] " in line
    assert any("[info]" in line for line in lines)


def test_job_logs_endpoint_tail(client, tmp_path):
    runner = _run_mock_job(tmp_path, client.app_state.manager.jobs_root)
    client.app_state.manager.jobs[runner.job_id] = runner

    resp = client.get(f"/jobs/{runner.job_id}/logs")
    assert resp.status_code == 200
    all_lines = resp.json()["lines"]
    assert len(all_lines) > 1

    tail1 = client.get(f"/jobs/{runner.job_id}/logs", params={"tail": 1}).json()
    assert tail1["lines"] == all_lines[-1:]

    # tail 超过上限/总数时静默收敛，不报错
    huge = client.get(f"/jobs/{runner.job_id}/logs", params={"tail": 9999}).json()
    assert huge["lines"] == all_lines


def test_job_logs_endpoint_no_log_file_yet(client, tmp_path):
    runner = JobRunner("x", JobOptions(mock=True), mock_backends(), client.app_state.manager.jobs_root)
    client.app_state.manager.jobs[runner.job_id] = runner
    resp = client.get(f"/jobs/{runner.job_id}/logs")
    assert resp.status_code == 200
    assert resp.json() == {"lines": []}


def test_job_logs_endpoint_404_envelope(client):
    resp = client.get("/jobs/nonexistent/logs")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "NOT_FOUND"


# ---------------------------------------------------------------------------
# YTDLP_OUTDATED 分类（契约 v2 §3）
# ---------------------------------------------------------------------------


def _patch_ytdlp_popen_failure(monkeypatch, stderr: str, returncode: int = 1):
    """download 子进程已改 Popen + 轮询取消（P7）：补丁 FakePopen。"""

    class FakePopen:
        def __init__(self, cmd, **kwargs):
            self.returncode: int | None = None

        def communicate(self, timeout=None):
            self.returncode = returncode
            return ("", stderr)

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            pass

    monkeypatch.setattr(
        download_mod.shutil, "which", lambda name: "/usr/bin/yt-dlp"
    )
    monkeypatch.setattr(download_mod.subprocess, "Popen", FakePopen)


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR: HTTP Error 403: Forbidden",
        "ERROR: [youtube] abc: Sign in to confirm you're not a bot",
        "ERROR: Failed to extract player response",
        "ERROR: [youtube] abc: nsig extraction failed",
        "ERROR: [youtube] abc: Unable to extract nsig function",
    ],
)
def test_ytdlp_outdated_classification(ctx_factory, monkeypatch, stderr):
    _patch_ytdlp_popen_failure(monkeypatch, stderr)
    ctx = ctx_factory()
    with pytest.raises(StageError) as exc_info:
        download_mod.run(ctx, "https://www.youtube.com/watch?v=12345678901")
    assert exc_info.value.code == "YTDLP_OUTDATED"
    assert exc_info.value.stage == "download"


def test_ytdlp_other_errors_keep_download_failed(ctx_factory, monkeypatch):
    _patch_ytdlp_popen_failure(monkeypatch, "ERROR: Video unavailable")
    ctx = ctx_factory()
    with pytest.raises(StageError) as exc_info:
        download_mod.run(ctx, "https://www.youtube.com/watch?v=12345678901")
    assert exc_info.value.code == "DOWNLOAD_FAILED"


def test_ytdlp_outdated_surfaces_in_job_status_error(tmp_path, monkeypatch):
    """端到端：JobStatus.error.code 为 YTDLP_OUTDATED（而非 DOWNLOAD_FAILED）。"""
    _patch_ytdlp_popen_failure(monkeypatch, "ERROR: HTTP Error 403: Forbidden")
    runner = JobRunner(
        "https://www.youtube.com/watch?v=12345678901",
        JobOptions(mock=True),
        mock_backends(),
        tmp_path / "j",
    )
    status = runner.run("https://www.youtube.com/watch?v=12345678901")
    assert status.state == "failed"
    assert status.error is not None
    assert status.error.code == "YTDLP_OUTDATED"
    assert status.error.stage == "download"


# ---------------------------------------------------------------------------
# JobOptions.omlx_base_url 透传（契约 v2 §1）
# ---------------------------------------------------------------------------


def test_explicit_provider_base_urls_passthrough(monkeypatch):
    from yt2zh.providers import local_service_config
    monkeypatch.delenv("YT2ZH_MOCK", raising=False)
    services = local_service_config(audio_url="http://localhost:18001/audio/api", text_url="http://localhost:18002/text/api")
    backends = build_backends(JobOptions(services=services))
    assert backends.asr.client.base_url == "http://localhost:18001/audio/api"
    assert backends.tts.client.base_url == "http://localhost:18001/audio/api"
    assert backends.translator.client.base_url == "http://localhost:18002/text/api"
    assert backends.rewriter.client.base_url == "http://localhost:18002/text/api"


def test_saved_provider_endpoints_are_not_overridden_by_environment(monkeypatch):
    from yt2zh.providers import local_service_config
    monkeypatch.delenv("YT2ZH_MOCK", raising=False)
    monkeypatch.setenv("OMLX_BASE_URL", "http://localhost:18003/v1")
    monkeypatch.setenv("LMSTUDIO_BASE_URL", "http://localhost:18004/v1")
    services = local_service_config(audio_url="http://localhost:18001/v1", text_url="http://localhost:18002/v1")
    backends = build_backends(JobOptions(services=services))
    assert backends.asr.client.base_url == "http://localhost:18001/v1"
    assert backends.translator.client.base_url == "http://localhost:18002/v1"


def test_omlx_base_url_ignored_in_mock_mode():
    backends = build_backends(
        JobOptions(backend_mode="omlx", omlx_base_url="http://x:1/v1", mock=True)
    )
    assert not hasattr(backends.asr, "client")  # mock 后端无 omlx client


def test_engine_updater_start_twice_raises_busy():
    updater = engine_mod.EngineUpdater()
    with updater._lock:
        updater._busy = True
    with pytest.raises(StageError) as exc_info:
        updater.start()
    assert exc_info.value.code == "ENGINE_UPDATE_BUSY"


def test_engine_update_thread_safety_smoke(client, monkeypatch):
    """重复触发更新：第二次在第一次完成前返回 409（竞态冒烟）。"""
    _patch_engine_probes(monkeypatch)
    updater = client.app_state.engine

    entered = []

    def slow_run(cmd, **kwargs):
        entered.append(1)
        time.sleep(0.5)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(engine_mod.subprocess, "run", slow_run)
    assert client.post("/engine/update").status_code == 200
    resp2 = client.post("/engine/update")
    updater.thread.join(timeout=10)
    assert resp2.status_code == 409
    assert resp2.json()["error"]["code"] == "ENGINE_UPDATE_BUSY"
