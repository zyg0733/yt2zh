import asyncio
import io
import json
import threading
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from yt2zh.diagnostics import build_bundle
from yt2zh.runtime import ResourceScheduler, MemorySnapshot, stage_admission
from yt2zh.schemas import JobOptions
from yt2zh.server import create_app, JobManager


def wait_for(predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if predicate(): return
        time.sleep(.01)
    raise AssertionError("worker did not reach expected state")


def scheduler(**kwargs):
    return ResourceScheduler({"inference": 1}, memory_provider=lambda: MemorySnapshot(64, 50, "test"), **kwargs)


def acquire(s, job, **kwargs):
    return s.acquire(job_id=job, resource="inference", is_canceled=lambda: False, **kwargs)


@pytest.mark.parametrize("failure", ["wait", "acquired", "predicate"])
def test_callbacks_never_leak_queue_or_resource(failure):
    s = scheduler()
    def fail(*_): raise RuntimeError("callback")
    if failure == "wait":
        holder = acquire(s, "hold")
        with pytest.raises(RuntimeError): acquire(s, "bad", on_wait=fail)
        holder.release()
    elif failure == "predicate":
        with pytest.raises(RuntimeError): s.acquire(job_id="bad", resource="inference", is_canceled=fail)
    else:
        with pytest.raises(RuntimeError): acquire(s, "bad", on_acquired=fail)
    assert s.snapshot()["resources"]["inference"]["waiting"] == 0
    assert s.snapshot()["resources"]["inference"]["active"] == 0


@pytest.mark.parametrize("age,expected", [(0, ["high", "low"]), (240, ["low", "high"])])
def test_priority_and_aging_not_preemptive(age, expected):
    now = [0.]
    s = scheduler(aging_seconds=60, clock=lambda: now[0])
    holder = acquire(s, "holder")
    order = []
    def worker(name):
        with acquire(s, name, priority=name): order.append(name)
    low = threading.Thread(target=worker, args=("low",), daemon=True); low.start()
    wait_for(lambda: s.snapshot()["resources"]["inference"]["waiting"] == 1)
    now[0] = age
    high = threading.Thread(target=worker, args=("high",), daemon=True); high.start()
    wait_for(lambda: s.snapshot()["resources"]["inference"]["waiting"] == 2)
    assert not order  # neither can preempt the holder
    holder.release()
    low.join(3); high.join(3)
    assert order == expected


def test_critical_ratio_blocks_even_when_small_footprint_fits():
    mem = [MemorySnapshot(64, 5, "test")]
    s = ResourceScheduler({"inference": 1}, memory_provider=lambda: mem[0], reserve_gb=0)
    acquired = threading.Event(); waiting = threading.Event()
    def worker():
        with acquire(s, "one", memory_gb=1, on_wait=lambda _: waiting.set()): acquired.set()
    thread = threading.Thread(target=worker, daemon=True); thread.start()
    assert waiting.wait(2) and not acquired.is_set()
    mem[0] = MemorySnapshot(64, 30, "test")
    thread.join(3)
    assert acquired.is_set()


def test_release_is_thread_safe_and_idempotent():
    s = scheduler(); lease = acquire(s, "x")
    threads = [threading.Thread(target=lease.release) for _ in range(12)]
    for t in threads: t.start()
    for t in threads: t.join(2)
    assert s.snapshot()["resources"]["inference"]["active"] == 0


@pytest.mark.parametrize("kwargs", [{"max_memory_fraction": float("nan")}, {"reserve_gb": -1}, {"aging_seconds": 0}])
def test_invalid_policy_configuration(kwargs):
    with pytest.raises(ValueError): scheduler(**kwargs)


def test_env_mock_admission_does_not_reserve_real_models(monkeypatch):
    from yt2zh import runtime
    monkeypatch.setenv("YT2ZH_MOCK", "1")
    monkeypatch.setattr(runtime, "service_client", lambda *args: pytest.fail("mock admission built a real client"))
    assert stage_admission("translate", JobOptions()) == (0.0, [])
    assert runtime.stage_model_bindings("translate", JobOptions()) == []


def test_diagnostics_allowlist_excludes_injected_secrets_and_future_fields():
    secret = "NEVER_EXPORT_THIS_TOKEN"
    status = {"url": secret, "title": secret, "job_id": secret, "job_dir": secret,
              "state": "failed", "stages": {"translate": "failed"},
              "error": {"code": secret, "message": secret}, "future": secret}
    runtime = {"models": secret, "memory": {"available_gb": 5, "future": secret}, "future": secret}
    metrics = {"stages": {"translate": {"execution_seconds": 4, "profile": secret}}, "future": secret,
               "native_models": [{"model_id": secret, "weights_sha256": secret}]}
    blob = build_bundle(runtime, [(status, metrics)])
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        all_text = "\n".join(z.read(n).decode() for n in z.namelist())
        assert secret not in all_text
        assert json.loads(z.read("manifest.json"))["uploaded"] is False
        assert json.loads(z.read("jobs/job-001.json"))["error_code"] == "OTHER"
        assert set(z.namelist()) == {"runtime.json", "jobs/job-001.json", "manifest.json", "README.txt"}


@pytest.mark.parametrize("code", [
    "ASR_TIMING_EVIDENCE_INSUFFICIENT", "SOURCE_AUDIO_TAIL_INVALID",
    "TRANSCRIPTION_RECOVERY_UNAVAILABLE", "TRANSCRIPTION_DIAGNOSTIC_STALE", "ASR_RECOVERY_INVALID",
])
def test_diagnostics_preserve_transcription_recovery_code_without_response_content(code):
    private = "PRIVATE_ASR_RESPONSE_AND_PATH"
    blob = build_bundle({}, [({"state": "failed", "stages": {"transcribe": "failed"},
                              "error": {"code": code, "message": private},
                              "transcription_diagnostic": {"raw_text": private, "path": private}}, {})])
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        assert json.loads(archive.read("jobs/job-001.json"))["error_code"] == code
        assert all(private not in archive.read(name).decode() for name in archive.namelist())


def test_diagnostics_caps_jobs_and_nonfinite_numbers():
    blob = build_bundle({"memory": {"available_gb": float("nan")}}, [({}, {})] * 200)
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        assert json.loads(z.read("manifest.json"))["job_count"] == 100
        assert json.loads(z.read("runtime.json"))["memory"]["available_gb"] is None


def test_new_api_auth_notfound_mock_and_contract(tmp_path):
    app = create_app(tmp_path / "jobs", token="secret")
    with TestClient(app) as c:
        for method, path in [("get", "/runtime/diagnostics"), ("post", "/runtime/capabilities"), ("get", "/jobs/x/metrics"), ("get", "/jobs/x/diagnostics")]:
            assert getattr(c, method)(path, **({"json": {}} if method == "post" else {})).status_code == 401
        c.headers["X-YT2ZH-Token"] = "secret"
        assert c.get("/jobs/x/metrics").status_code == 404
        assert c.get("/jobs/x/diagnostics").status_code == 404
        assert c.post("/runtime/capabilities", json={"options": JobOptions(mock=True).model_dump()}).json()["schema_status"] == "not_applicable"
        runner = app.state.manager.create("PRIVATE_SOURCE", JobOptions(mock=True))
        response = c.get(f"/jobs/{runner.job_id}/metrics")
        assert response.status_code == 200
        assert response.json()["eta"]["status"] == "uncalibrated"
        response = c.get(f"/jobs/{runner.job_id}/diagnostics")
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        with zipfile.ZipFile(io.BytesIO(response.content)) as z:
            assert b"PRIVATE_SOURCE" not in b"".join(z.read(n) for n in z.namelist())
        assert c.get("/runtime/status").json()["scheduling"]["policy"] == "priority_aging"


def test_sse_backpressure_terminal_and_closed_loop(tmp_path):
    manager = JobManager(tmp_path)
    q = asyncio.Queue(maxsize=2)
    manager._enqueue(q, {"type": "log", "message": "old"})
    manager._enqueue(q, {"type": "progress"})
    manager._enqueue(q, {"type": "job", "state": "done"})
    assert manager.dropped_events == 1
    assert q.get_nowait()["type"] == "progress"
    assert q.get_nowait()["state"] == "done"
    manager.loop = asyncio.new_event_loop(); manager.loop.close()
    manager._post_event(q, {"type": "log"})  # shutdown races are benign


def test_http_alignment_weights_are_advisory_but_owned_demucs_keeps_full_budget():
    from yt2zh.runtime import stage_resource, required_models, preflight
    options = JobOptions(backend_mode="omlx", separate_vocals=True)
    assert stage_resource("align") == stage_resource("separate") == "inference"
    required, models = stage_admission("align", options)
    assert len(models) == 2
    assert required == stage_admission("translate", options)[0] == 0
    owned_memory = stage_admission("separate", options)[0]
    assert owned_memory > 0
    result = preflight(options)
    assert result["estimated_peak_gb"] == owned_memory
    assert result["stage_footprints_gb"]["align"] == required
    assert result["model_footprints_gb"][options.services.roles["rewrite"].model_id] > 0
    assert "local:htdemucs" not in required_models(options)


def test_invalid_memory_sample_falls_back_to_slots():
    s = ResourceScheduler(memory_provider=lambda: MemorySnapshot(float("nan"), 5, "bad"))
    with acquire(s, "x", memory_gb=3):
        snap = s.snapshot()
        assert snap["memory"]["source"] == "provider_error"
        assert snap["memory"]["admissible_gb"] is None


def test_mock_job_metrics_cached_run_and_rerun(tmp_path):
    from conftest import make_test_wav
    from yt2zh.job import JobRunner
    source = make_test_wav(tmp_path / "source.wav", seconds=6)
    app = create_app(tmp_path / "jobs", token="t")
    app.state.manager.scheduler = scheduler()
    runner = app.state.manager.create(str(source), JobOptions(mock=True, output="m4a"))
    runner.run(str(source))
    assert runner.status.state == "done"
    first_count = app.state.manager.history.summary()["sample_count"]
    assert first_count == 6  # separation skipped; uncached executed stages only
    assert runner.telemetry.snapshot(runner.status.stages, "done")["execution_seconds"] > 0
    runner.run(str(source))  # uses valid artifact cache
    cached = runner.telemetry.snapshot(runner.status.stages, "done")
    assert cached["execution_seconds"] == 0 and cached["retained_execution_seconds"] > 0
    assert app.state.manager.history.summary()["sample_count"] == first_count
    runner.rerun(str(source), "mux")
    assert runner.status.state == "done"
    assert app.state.manager.history.summary()["sample_count"] == first_count + 1
    recovered = JobRunner.from_existing(runner.job_dir, backends=runner.backends)
    assert recovered.telemetry.snapshot(recovered.status.stages, "done")["execution_seconds"] > 0


@pytest.mark.parametrize("options", [{"output": "wav", "burn_subtitles": True}, {"realign_subtitles": True}, {"backend_mode": "embedded", "tts_backend": "f5_tts"}, {"backend_mode": "omlx", "tts_backend": "mock"}])
def test_preflight_and_create_agree_on_unsupported_options(tmp_path, options, monkeypatch):
    from yt2zh.runtime import OmlxClient
    def no_network(*args): raise AssertionError("invalid configuration must not probe")
    monkeypatch.setattr(OmlxClient, "list_models", no_network)
    with TestClient(create_app(tmp_path / "jobs", token="t")) as c:
        c.headers["X-YT2ZH-Token"] = "t"
        snapshot = JobOptions(**options).model_dump()
        ready = c.post("/runtime/preflight", json={"options": snapshot}).json()
        create = c.post("/jobs", json={"url": "x", "options": snapshot})
        assert not ready["ok"]
        assert create.status_code == 422
        assert create.json()["error"]["code"] == ready["error_code"]
        assert not list((tmp_path / "jobs").glob("*/job.json"))


def test_sidecar_keeps_advertised_port_bound(tmp_path, monkeypatch, capsys):
    import socket
    from pathlib import Path
    from yt2zh import server
    seen = []
    class FakeServer:
        def __init__(self, config): pass
        def run(self, sockets):
            address = sockets[0].getsockname()
            assert sockets[0].fileno() >= 0
            with socket.socket() as rival:
                with pytest.raises(OSError): rival.bind(address)
            seen.append(address[1])
    monkeypatch.setattr(server.uvicorn, "Server", FakeServer)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    server.serve(jobs_root=tmp_path / "jobs")
    handshake = json.loads(capsys.readouterr().out.splitlines()[0])
    assert handshake["port"] == seen[0]
    assert (tmp_path / ".yt2zh/sidecar.port").read_text() == str(seen[0])
