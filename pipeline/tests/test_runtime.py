"""Runtime/Scheduler v3: resource queues, preflight and HTTP contract."""

from __future__ import annotations

import threading
import time

import pytest

from yt2zh.backends.mock import mock_backends
from yt2zh.errors import JobCanceledError
from yt2zh.job import JobRunner
from yt2zh.runtime import ResourceScheduler, preflight
from yt2zh.schemas import JobOptions, RuntimeWaitInfo
from yt2zh.providers import local_service_config

from conftest import make_test_wav


def _wait_until(fn, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(0.01)
    return False


def test_scheduler_immediate_acquire_release_snapshot():
    scheduler = ResourceScheduler({"inference": 1, "media_cpu": 1, "download": 1})
    lease = scheduler.acquire(
        job_id="a", resource="inference", is_canceled=lambda: False
    )
    assert scheduler.snapshot()["resources"]["inference"] == {
        "limit": 1,
        "active": 1,
        "waiting": 0,
    }
    lease.release()
    assert scheduler.snapshot()["resources"]["inference"]["active"] == 0


def test_scheduler_waits_fifo_and_reports_position():
    scheduler = ResourceScheduler({"inference": 1})
    hold = scheduler.acquire(job_id="holder", resource="inference", is_canceled=lambda: False)
    waits: list[RuntimeWaitInfo] = []
    acquired = threading.Event()

    def worker():
        lease = scheduler.acquire(
            job_id="waiter",
            resource="inference",
            is_canceled=lambda: False,
            on_wait=waits.append,
            on_acquired=acquired.set,
        )
        lease.release()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    assert _wait_until(lambda: bool(waits))
    assert waits[-1].resource == "inference"
    assert waits[-1].position == 1
    assert scheduler.snapshot()["resources"]["inference"]["waiting"] == 1
    hold.release()
    t.join(timeout=2)
    assert not t.is_alive()
    assert acquired.is_set()


def test_scheduler_cancel_while_waiting_removes_queue_entry():
    scheduler = ResourceScheduler({"inference": 1})
    hold = scheduler.acquire(job_id="holder", resource="inference", is_canceled=lambda: False)
    cancel = threading.Event()
    result: list[type[BaseException]] = []

    def worker():
        try:
            scheduler.acquire(
                job_id="waiter", resource="inference", is_canceled=cancel.is_set
            )
        except BaseException as exc:  # test records exact cancellation type
            result.append(type(exc))

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    assert _wait_until(lambda: scheduler.snapshot()["resources"]["inference"]["waiting"] == 1)
    cancel.set()
    t.join(timeout=2)
    hold.release()
    assert result == [JobCanceledError]
    assert scheduler.snapshot()["resources"]["inference"]["waiting"] == 0


def test_job_wait_state_is_persisted_and_cancelable(tmp_path):
    src = make_test_wav(tmp_path / "in.wav", seconds=6.0)
    scheduler = ResourceScheduler({"download": 1})
    hold = scheduler.acquire(job_id="holder", resource="download", is_canceled=lambda: False)
    runner = JobRunner(
        str(src), JobOptions(mock=True, output="m4a"), mock_backends(),
        tmp_path / "jobs", scheduler=scheduler,
    )
    events: list[dict] = []
    runner.add_listener(events.append)
    t = threading.Thread(target=lambda: runner.run(str(src)), daemon=True)
    t.start()
    assert _wait_until(lambda: runner.status.runtime_wait is not None)
    assert runner.status.current_stage == "download"
    assert runner.status.stages["download"] == "pending"  # not pretending to execute
    assert runner.status.runtime_wait.resource == "download"
    assert any(e.get("type") == "queue" and e.get("status") == "waiting" for e in events)
    runner.cancel()
    t.join(timeout=2)
    hold.release()
    assert runner.status.state == "canceled"
    assert runner.status.runtime_wait is None


def test_preflight_mock_never_needs_models():
    result = preflight(JobOptions(mock=True))
    assert result["ok"] is True
    assert result["required_models"] == []
    assert result["inventory_complete"] is True


def test_preflight_omlx_detects_missing_models(monkeypatch):
    from yt2zh import runtime

    monkeypatch.setattr(
        runtime.OmlxClient,
        "list_models",
        lambda self: {"data": [{"id": "Qwen3-ASR-1.7B-8bit"}]},
    )
    result = preflight(JobOptions(backend_mode="omlx"), probe=True)
    assert result["ok"] is False
    assert "index-translate-9b" in result["missing_models"]
    assert "Qwen3-TTS-12Hz-1.7B-Base-8bit" in result["missing_models"]
    assert "index-homura-9b" in result["missing_models"]


def test_preflight_omlx_passes_when_inventory_complete(monkeypatch):
    from yt2zh import runtime

    options = JobOptions(backend_mode="omlx")
    required = [binding.model_id for binding in options.services.roles.values()]
    monkeypatch.setattr(
        runtime.OmlxClient,
        "list_models",
        lambda self: {"data": [{"id": model} for model in required]},
    )
    result = preflight(options, probe=True)
    assert result["ok"] is True
    assert result["missing_models"] == []


@pytest.mark.parametrize("invalid", ["mapping", "list", "bad_row"])
def test_preflight_invalid_inventory_is_unknown_not_green(monkeypatch, invalid):
    from yt2zh import runtime
    options = JobOptions(backend_mode="omlx")
    required = runtime.required_models(options)
    payload = {"data": {model: {} for model in required}} if invalid == "mapping" else [] if invalid == "list" else {"data": [{"id": model} for model in required] + [None]}
    monkeypatch.setattr(runtime.OmlxClient, "list_models", lambda self: payload)
    report = runtime.preflight(options, probe=True)
    assert report["ok"] is False and report["inventory_complete"] is False


def test_preflight_invalid_endpoint_is_stable_and_redacted(monkeypatch):
    monkeypatch.delenv("YT2ZH_MOCK", raising=False)
    report = preflight(JobOptions(omlx_base_url="file:///private/fake-secret"))
    assert not report["ok"] and not report["inventory_complete"] and "fake-secret" not in report["message"]


@pytest.mark.parametrize("mode", ["mock", "embedded"])
def test_unused_explicit_endpoint_with_credentials_is_rejected_before_persistence(mode):
    from yt2zh.runtime import option_issue
    issue = option_issue(JobOptions(backend_mode=mode, omlx_base_url="http://user:fake-secret@localhost/v1"))
    assert issue is not None and issue[0] == "CONFIG_UNSUPPORTED" and "fake-secret" not in issue[1]


def test_runtime_status_endpoint_reports_configured_limits(tmp_path):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from yt2zh.server import create_app

    app = create_app(
        jobs_root=tmp_path / "jobs", token="t",
        runtime_limits={"inference": 2, "media_cpu": 3, "download": 4},
    )
    with TestClient(app) as client:
        resp = client.get("/runtime/status", headers={"X-YT2ZH-Token": "t"})
    assert resp.status_code == 200
    resources = resp.json()["resources"]
    assert resources["inference"]["limit"] == 2
    assert resources["media_cpu"]["limit"] == 3
    assert resources["download"]["limit"] == 4


def test_runtime_preflight_high_quality_keeps_explicit_role_models(tmp_path, monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from yt2zh import server

    captured = {}

    def fake_preflight(options):
        captured["asr"] = options.asr_model
        captured["translate"] = options.translate_model
        return {
            "ok": True, "backend_mode": options.backend_mode,
            "required_models": [], "missing_models": [],
            "inventory_complete": True, "message": "ok",
        }

    monkeypatch.setattr(server, "runtime_preflight", fake_preflight)
    app = server.create_app(jobs_root=tmp_path / "jobs", token="t")
    with TestClient(app) as client:
        resp = client.post(
            "/runtime/preflight",
            headers={"X-YT2ZH-Token": "t"},
            json={"options": JobOptions(quality="high", mock=True).model_dump()},
        )
    assert resp.status_code == 200
    assert captured == {
        "asr": "Qwen3-ASR-1.7B-8bit",
        "translate": "index-translate-9b",
    }


def test_create_job_rejects_failed_preflight_before_job_creation(tmp_path, monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from yt2zh import server
    from yt2zh import task_core

    monkeypatch.setattr(
        task_core,
        "preflight",
        lambda options: {
            "ok": False, "backend_mode": "omlx",
            "required_models": [options.asr_model],
            "missing_models": [options.asr_model],
            "inventory_complete": True, "message": "missing model",
        },
    )
    app = server.create_app(jobs_root=tmp_path / "jobs", token="t")
    source = make_test_wav(tmp_path / "source.wav", seconds=1)
    with TestClient(app) as client:
        resp = client.post(
            "/jobs", headers={"X-YT2ZH-Token": "t"},
            json={"url": str(source), "options": JobOptions(backend_mode="omlx").model_dump()},
        )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "RUNTIME_PREFLIGHT_FAILED"
    assert app.state.manager.jobs == {}


def test_snapshot_replays_runtime_wait_for_late_sse_subscriber(tmp_path):
    from yt2zh.server import JobManager

    manager = JobManager(tmp_path / "jobs", token="t")
    runner = manager.create("x", JobOptions(mock=True))
    runner.status.state = "running"
    runner.status.current_stage = "translate"
    runner.status.runtime_wait = RuntimeWaitInfo(
        resource="inference", reason="等待本地模型推理资源", position=2
    )
    events = manager.snapshot_events(runner.job_id)
    queue = [e for e in events if e["type"] == "queue"]
    assert queue == [{
        "type": "queue", "status": "waiting", "resource": "inference",
        "reason": "等待本地模型推理资源", "position": 2,
    }]


def test_rerun_rejects_active_thread_even_before_status_flips(tmp_path, monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from yt2zh.server import create_app

    app = create_app(jobs_root=tmp_path / "jobs", token="t")
    runner = app.state.manager.create("x", JobOptions(mock=True))
    runner.status.state = "done"
    monkeypatch.setattr(app.state.manager, "is_active", lambda job_id: True)
    with TestClient(app) as client:
        resp = client.post(
            f"/jobs/{runner.job_id}/rerun",
            headers={"X-YT2ZH-Token": "t"},
            json={"from_stage": "mux"},
        )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "CONFLICT"


def test_wait_callback_failure_does_not_leave_ghost_waiter():
    scheduler = ResourceScheduler({"inference": 1})
    hold = scheduler.acquire(job_id="holder", resource="inference", is_canceled=lambda: False)
    errors: list[str] = []

    def worker():
        try:
            scheduler.acquire(
                job_id="waiter", resource="inference", is_canceled=lambda: False,
                on_wait=lambda info: (_ for _ in ()).throw(RuntimeError("persist failed")),
            )
        except RuntimeError as exc:
            errors.append(str(exc))

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(timeout=2)
    hold.release()
    assert errors == ["persist failed"]
    assert scheduler.snapshot()["resources"]["inference"]["waiting"] == 0


def test_acquired_callback_failure_returns_capacity():
    scheduler = ResourceScheduler({"inference": 1})
    with pytest.raises(RuntimeError, match="emit failed"):
        scheduler.acquire(
            job_id="a", resource="inference", is_canceled=lambda: False,
            on_acquired=lambda: (_ for _ in ()).throw(RuntimeError("emit failed")),
        )
    assert scheduler.snapshot()["resources"]["inference"]["active"] == 0


def test_model_footprint_estimation_and_stage_admission():
    from yt2zh.runtime import estimate_model_gb, stage_admission

    assert estimate_model_gb("mlx-community/whisper-large-v3-turbo") == 2.5
    assert estimate_model_gb("mlx-community/Qwen3-14B-4bit") > 8.0
    options = JobOptions(backend_mode="omlx")
    required, models = stage_admission("translate", options)
    binding = options.services.roles["translate"]
    assert models == [binding.model_id]
    assert required == 0  # Loopback HTTP does not transfer model ownership.
    report = preflight(options)
    assert report["model_footprints_gb"][binding.model_id] == estimate_model_gb(binding.model_id, binding.quantization)
    assert report["model_footprints_basis"] == "advisory_not_measured_residency"
    assert report["estimated_peak_gb"] == 0 and report["client_working_set_gb"] is None
    assert stage_admission("mux", options) == (0.0, [])


def test_four_model_factory_inventory_and_admission_share_ids(monkeypatch):
    from yt2zh.backends.factory import build_backends
    from yt2zh.runtime import required_models, stage_admission, estimate_model_gb
    monkeypatch.delenv("YT2ZH_MOCK", raising=False)
    options = JobOptions(services=local_service_config())
    bindings = options.services.roles
    backends = build_backends(options)
    assert backends.asr.model == bindings["asr"].model_id
    assert backends.translator.model == bindings["translate"].model_id
    assert backends.translator.rewrite_model is None
    assert backends.rewriter.rewrite_model == bindings["rewrite"].model_id
    assert backends.tts.model == bindings["tts"].model_id
    assert set(required_models(options)) == {binding.model_id for binding in bindings.values()}
    required, models = stage_admission("align", options)
    assert models == [bindings["rewrite"].model_id, bindings["tts"].model_id]
    assert required == 0
    assert all(preflight(options)["model_footprints_gb"][bindings[role].model_id] > 0
               for role in ("rewrite", "tts"))
    assert bindings["translate"].model_id not in models


def test_clone_reference_transcription_has_asr_admission():
    from yt2zh.runtime import stage_admission
    options = JobOptions(voice_ref_path="/synthetic/long.wav", voice_ref_text="Long reference.")
    assert stage_admission("synthesize", options)[1] == [options.services.roles["tts"].model_id,
                                                       options.services.roles["asr"].model_id]
    options.clone_voice = False
    assert stage_admission("synthesize", options)[1] == [options.services.roles["tts"].model_id]


@pytest.mark.parametrize("model,expected", [
    ("Index-Translate-9B-oQ4", 7.4),
    ("Index-Homura-9B-oQ4", 7.4),
    ("Index-Translate-35B-A3B-preview-oQ4", 24.2),
    ("Qwen3-ASR-1.7B-8bit", 3.7),
    ("Index-Translate-9B-oQ40", 24.9),
])
def test_quantized_model_hint_does_not_use_moe_active_parameters(model, expected):
    from yt2zh.runtime import estimate_model_gb
    assert estimate_model_gb(model) == expected


def test_old_http_configuration_is_rejected_without_migration(tmp_path):
    from fastapi.testclient import TestClient
    from yt2zh.server import create_app
    with TestClient(create_app(tmp_path / "jobs", token="t")) as client:
        response = client.post("/runtime/preflight", headers={"X-YT2ZH-Token": "t"},
                               json={"options": {"asr_model": "old-asr", "translate_model": "old-translate"}})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "CONFIG_INVALID"
    assert not list((tmp_path / "jobs").glob("*/job.json"))


def test_four_model_preflight_reports_missing_homura_without_requests(monkeypatch):
    from yt2zh import runtime
    options = JobOptions(services=local_service_config())
    monkeypatch.setattr(runtime.OmlxClient, "list_models", lambda self: {"data": [
        {"id": binding.model_id} for role, binding in options.services.roles.items() if role != "rewrite"]})
    report = runtime.preflight(options, probe=True)
    assert report["missing_models"] == [options.services.roles["rewrite"].model_id]
    assert report["inventory_complete"] is True and report["ok"] is False


def test_embedded_rejects_omlx_only_model_overrides():
    from yt2zh.runtime import option_issue
    from yt2zh.backends.factory import build_backends
    assert option_issue(JobOptions(backend_mode="embedded", tts_model="custom"))[0] == "CONFIG_UNSUPPORTED"
    assert option_issue(JobOptions(backend_mode="embedded", rewrite_model="custom"))[0] == "CONFIG_UNSUPPORTED"
    for field in ("tts_model", "rewrite_model"):
        with pytest.raises(ValueError, match="旧embedded后端已停用"):
            build_backends(JobOptions(backend_mode="embedded", **{field: "custom"}))


def test_scheduler_memory_budget_waits_until_reservation_released():
    from yt2zh.runtime import MemorySnapshot

    scheduler = ResourceScheduler(
        {"inference": 2},
        memory_provider=lambda: MemorySnapshot(16.0, 12.0, "test"),
        max_memory_fraction=0.80,
        reserve_gb=2.0,
    )
    hold = scheduler.acquire(
        job_id="a", resource="inference", is_canceled=lambda: False,
        memory_gb=6.0, models=["model-a"],
    )
    waits: list[RuntimeWaitInfo] = []
    acquired = threading.Event()

    def worker():
        lease = scheduler.acquire(
            job_id="b", resource="inference", is_canceled=lambda: False,
            memory_gb=6.0, models=["model-b"], on_wait=waits.append,
            on_acquired=acquired.set,
        )
        lease.release()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    assert _wait_until(lambda: bool(waits))
    assert waits[-1].reason == "等待统一内存预算"
    assert waits[-1].required_memory_gb == 6.0
    assert waits[-1].available_memory_gb < 6.0
    hold.release()
    t.join(timeout=2)
    assert acquired.is_set()


def test_runtime_snapshot_reports_memory_and_residency_hints():
    from yt2zh.runtime import MemorySnapshot

    scheduler = ResourceScheduler(
        {"inference": 1},
        memory_provider=lambda: MemorySnapshot(64.0, 48.0, "test"),
        max_memory_fraction=0.80,
        reserve_gb=4.0,
    )
    lease = scheduler.acquire(
        job_id="a", resource="inference", is_canceled=lambda: False,
        memory_gb=9.0, models=["mlx-community/Qwen3-14B-4bit"],
    )
    snap = scheduler.snapshot()
    assert snap["memory"]["total_gb"] == 64.0
    assert snap["memory"]["reserved_active_gb"] == 9.0
    assert snap["memory"]["pressure"] == "normal"
    assert snap["residency"]["managed_by"] == "omlx"
    assert snap["residency"]["truth"] == "usage_hint"
    assert snap["residency"]["recent_models"][0]["active"] == 1
    lease.release()
    assert scheduler.snapshot()["residency"]["recent_models"][0]["active"] == 0


def test_scheduler_rejects_impossible_footprint_in_assessment():
    from yt2zh.runtime import MemorySnapshot

    scheduler = ResourceScheduler(
        memory_provider=lambda: MemorySnapshot(16.0, 15.0, "test"),
        max_memory_fraction=0.75,
        reserve_gb=4.0,
    )
    assessment = scheduler.assess_memory(10.0)
    assert assessment == {
        "possible": False,
        "required_gb": 10.0,
        "capacity_gb": 8.0,
        "source": "test",
    }


def test_create_job_rejects_impossible_memory_budget(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from yt2zh import server, task_core
    from yt2zh.runtime import MemorySnapshot

    monkeypatch.setattr(task_core, "preflight", lambda options: {
        "ok": True, "backend_mode": "omlx", "required_models": [],
        "missing_models": [], "inventory_complete": True, "message": "ok",
        "estimated_peak_gb": 12.0, "model_footprints_gb": {},
    })
    app = server.create_app(jobs_root=tmp_path / "jobs", token="t")
    app.state.manager.scheduler._memory_provider = lambda: MemorySnapshot(16.0, 15.0, "test")
    app.state.manager.scheduler.max_memory_fraction = 0.75
    app.state.manager.scheduler.reserve_gb = 4.0
    with TestClient(app) as client:
        resp = client.post(
            "/jobs", headers={"X-YT2ZH-Token": "t"},
            json={"url": "x", "options": JobOptions(backend_mode="omlx").model_dump()},
        )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "RUNTIME_MEMORY_BUDGET_EXCEEDED"
    assert app.state.manager.jobs == {}


def test_create_local_http_job_does_not_reject_external_weight_estimates(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from yt2zh import server
    from yt2zh.backends.omlx_client import OmlxClient
    from yt2zh.runtime import MemorySnapshot

    monkeypatch.delenv("YT2ZH_MOCK", raising=False)
    monkeypatch.setattr(OmlxClient, "_open", lambda *args, **kwargs: pytest.fail("creation attempted HTTP"))
    options = JobOptions(services=local_service_config())
    options.services.roles["translate"].model_id = "service-owned-1000B-F16"
    readiness = preflight(options)
    assert readiness["model_footprints_gb"]["service-owned-1000B-F16"] > 1000
    assert readiness["estimated_peak_gb"] == 0
    app = server.create_app(jobs_root=tmp_path / "jobs", token="t")
    app.state.manager.scheduler._memory_provider = lambda: MemorySnapshot(16, 15, "test")
    monkeypatch.setattr(app.state.manager, "start", lambda *args, **kwargs: None)
    with TestClient(app) as client:
        response = client.post("/jobs", headers={"X-YT2ZH-Token": "t"},
            json={"url": "https://www.youtube.com/watch?v=mockSrc0--A", "options": options.model_dump()})
    assert response.status_code == 200
    assert len(app.state.manager.jobs) == 1


@pytest.mark.parametrize("mode", ["omlx", "embedded"])
def test_owned_separator_keeps_memory_budget_for_any_transport_mode(mode):
    from yt2zh.runtime import MemorySnapshot, estimate_model_gb, stage_admission
    options = JobOptions(backend_mode=mode, separate_vocals=True)
    required, models = stage_admission("separate", options)
    assert required == estimate_model_gb("local:htdemucs") and models == ["local:htdemucs"]
    scheduler = ResourceScheduler(memory_provider=lambda: MemorySnapshot(8, 7, "test"),
                                  reserve_gb=4, max_memory_fraction=.75)
    assert not scheduler.assess_memory(required)["possible"]
