"""Actual threaded provider quota admission and cleanup, with no live HTTP."""
from __future__ import annotations

import os
from pathlib import Path
import threading

import pytest

from yt2zh.backends.mock import mock_backends
from yt2zh.errors import JobCanceledError
from yt2zh.job import JobRunner
from yt2zh.providers import Capabilities, ProviderProfile, ServiceConfig, local_service_config
from yt2zh.runtime import MemorySnapshot, ResourceScheduler, stage_admission, stage_model_bindings
from yt2zh.schemas import JobOptions
from yt2zh import wavutil


def binding(model="one", *, origin="https://quota.example.invalid", cap=1, profile="profile-one", role="translate"):
    return {"model": model, "provider": "openai_compatible", "origin": origin,
            "provider_id": profile, "role": role, "estimated_gb": 0.0, "provider_concurrency": cap}


@pytest.fixture
def scheduler():
    return ResourceScheduler({"inference": 4}, memory_provider=lambda: MemorySnapshot(64, 60, "synthetic"))


class Worker:
    def __init__(self, scheduler, name, bindings, *, on_acquired=None, on_wait=None, memory_gb=0.0):
        self.acquired = threading.Event()
        self.waiting = threading.Event()
        self.finish = threading.Event()
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.errors = []
        self.requests = []
        self.waits = []

        def waiting(info):
            self.waits.append(info)
            self.waiting.set()
            if on_wait: on_wait(info)

        def run():
            try:
                with scheduler.acquire(job_id=name, resource="inference", is_canceled=self.cancel.is_set,
                                       model_bindings=bindings, memory_gb=memory_gb,
                                       on_wait=waiting, on_acquired=on_acquired):
                    self.acquired.set()
                    self.requests.append(name)  # Synthetic request boundary after admission.
                    if not self.finish.wait(30):
                        raise AssertionError("test did not release admitted worker")
            except BaseException as error:
                self.errors.append(error)
            finally:
                self.done.set()

        self.thread = threading.Thread(target=run, name="quota-test-" + name)
        self.thread.start()


@pytest.fixture
def start_worker():
    workers = []
    def start(scheduler, name, bindings, **kwargs):
        worker = Worker(scheduler, name, bindings, **kwargs)
        workers.append(worker)
        return worker
    try:
        yield start
    finally:
        for worker in workers:
            worker.cancel.set()
            worker.finish.set()
        for worker in workers:
            worker.thread.join(5)
        assert not any(worker.thread.is_alive() for worker in workers), "test left a live quota worker"


def finish(worker):
    worker.finish.set()
    assert worker.done.wait(5)
    assert worker.errors == []


def test_different_models_and_profile_ids_share_same_origin_quota(scheduler, start_worker):
    first = start_worker(scheduler, "one", [binding("model-a", profile="first")])
    assert first.acquired.wait(5)
    second = start_worker(scheduler, "two", [binding("model-b", profile="second")])
    assert second.waiting.wait(5)
    assert not second.acquired.is_set() and second.requests == []
    assert scheduler.snapshot()["resources"]["inference"] == {"limit": 4, "active": 1, "waiting": 1}
    finish(first)
    assert second.acquired.wait(5)
    finish(second)
    assert scheduler.snapshot()["resources"]["inference"]["active"] == 0


def test_independent_origins_are_admitted_concurrently(scheduler, start_worker):
    first = start_worker(scheduler, "one", [binding(origin="https://one.example.invalid")])
    assert first.acquired.wait(5)
    second = start_worker(scheduler, "two", [binding(origin="https://two.example.invalid")])
    assert second.acquired.wait(5)
    assert scheduler.snapshot()["resources"]["inference"]["active"] == 2
    finish(first)
    finish(second)


def test_multiple_roles_in_one_stage_charge_provider_once(scheduler, start_worker):
    first = start_worker(scheduler, "align", [binding("rewrite", cap=2, role="rewrite"),
                                              binding("speech", cap=2, role="tts")])
    assert first.acquired.wait(5)
    second = start_worker(scheduler, "translate", [binding("translation", cap=2)])
    assert second.acquired.wait(5), "two roles charged two provider slots for one stage"
    third = start_worker(scheduler, "next", [binding("next-model", cap=2)])
    assert third.waiting.wait(5) and not third.acquired.is_set()
    finish(first)
    assert third.acquired.wait(5)
    finish(second)
    finish(third)


@pytest.mark.parametrize("active_cap,requested_cap", [(1, 3), (3, 1)])
def test_requested_and_active_profiles_use_conservative_minimum(scheduler, start_worker, active_cap, requested_cap):
    first = start_worker(scheduler, "first", [binding("first-model", cap=active_cap, profile="first-profile")])
    assert first.acquired.wait(5)
    second = start_worker(scheduler, "second", [binding("second-model", cap=requested_cap, profile="second-profile")])
    assert second.waiting.wait(5)
    assert second.requests == [] and not second.acquired.is_set()
    finish(first)
    assert second.acquired.wait(5)
    finish(second)


def test_global_slots_and_provider_slots_must_both_allow_admission(start_worker):
    scheduler = ResourceScheduler({"inference": 1}, memory_provider=lambda: MemorySnapshot(64, 60, "synthetic"))
    first = start_worker(scheduler, "one", [binding(origin="https://one.example.invalid", cap=3)])
    assert first.acquired.wait(5)
    second = start_worker(scheduler, "two", [binding(origin="https://two.example.invalid", cap=3)])
    assert second.waiting.wait(5) and not second.acquired.is_set()
    finish(first)
    assert second.acquired.wait(5)
    finish(second)


def test_waiting_cancellation_removes_queue_without_request(scheduler, start_worker):
    first = start_worker(scheduler, "holder", [binding()])
    assert first.acquired.wait(5)
    second = start_worker(scheduler, "canceled", [binding("different")])
    assert second.waiting.wait(5)
    second.cancel.set()
    assert second.done.wait(5)
    assert len(second.errors) == 1 and isinstance(second.errors[0], JobCanceledError)
    assert second.requests == [] and not second.acquired.is_set()
    assert scheduler.snapshot()["resources"]["inference"]["waiting"] == 0
    finish(first)
    third = start_worker(scheduler, "after-cancel", [binding()])
    assert third.acquired.wait(5)
    finish(third)


def test_acquired_callback_failure_releases_provider_and_global_slot(scheduler, start_worker):
    def failed():
        assert scheduler.snapshot()["memory"]["reserved_active_gb"] == 3
        raise RuntimeError("synthetic acquired callback failure")
    first = start_worker(scheduler, "broken", [binding()], on_acquired=failed, memory_gb=3)
    assert first.done.wait(5)
    assert len(first.errors) == 1 and isinstance(first.errors[0], RuntimeError)
    assert first.requests == []
    assert scheduler.snapshot()["resources"]["inference"]["active"] == 0
    assert scheduler.snapshot()["memory"]["reserved_active_gb"] == 0
    second = start_worker(scheduler, "recovered", [binding()])
    assert second.acquired.wait(5)
    finish(second)


def test_wait_callback_failure_removes_waiter_without_charging_quota(scheduler, start_worker):
    first = start_worker(scheduler, "holder", [binding()])
    assert first.acquired.wait(5)
    def failed(info):
        raise RuntimeError("synthetic wait callback failure")
    second = start_worker(scheduler, "broken", [binding()], on_wait=failed)
    assert second.done.wait(5)
    assert len(second.errors) == 1 and isinstance(second.errors[0], RuntimeError)
    assert second.requests == []
    assert scheduler.snapshot()["resources"]["inference"] == {"limit": 4, "active": 1, "waiting": 0}
    finish(first)
    third = start_worker(scheduler, "recovered", [binding()])
    assert third.acquired.wait(5)
    finish(third)


def remote_options(*, clone_voice=True):
    config = local_service_config()
    config.providers = [ProviderProfile(id="remote", dialect="omlx", deployment="remote",
                                       base_url="https://models.example.invalid/v1", concurrency=2,
                                       capabilities=Capabilities(asr="declared", chat="declared", tts="declared", voice_clone="declared"))]
    for role in config.roles.values():
        if role is not None: role.provider_id = "remote"
    return JobOptions(services=ServiceConfig.model_validate(config.model_dump()), clone_voice=clone_voice)


@pytest.mark.parametrize("stage", ["transcribe", "translate", "synthesize", "align"])
def test_remote_stage_bindings_include_quota_with_zero_local_ram(stage, monkeypatch):
    from yt2zh.backends.omlx_client import OmlxClient
    monkeypatch.setattr(OmlxClient, "_open", lambda *args, **kwargs: pytest.fail("binding inspection attempted HTTP"))
    options = remote_options()
    bindings = stage_model_bindings(stage, options)
    assert bindings and all(item["provider_concurrency"] == 2 for item in bindings)
    assert all(item["estimated_gb"] == 0 and item["estimate_basis"] == "remote_service_not_local_ram" for item in bindings)
    assert all(item["provider_id"] == "remote" for item in bindings)
    assert stage_admission(stage, options) == (0, [])


def test_local_http_alignment_does_not_reserve_resident_service_weights(start_worker, monkeypatch):
    from yt2zh.backends.omlx_client import OmlxClient
    monkeypatch.delenv("YT2ZH_MOCK", raising=False)
    monkeypatch.setattr(OmlxClient, "_open", lambda *args, **kwargs: pytest.fail("admission attempted HTTP"))
    options = JobOptions(services=local_service_config())
    owned, models = stage_admission("align", options)
    bindings = stage_model_bindings("align", options)
    scheduler = ResourceScheduler({"inference": 1},
        memory_provider=lambda: MemorySnapshot(64, 15, "synthetic"), reserve_gb=4)
    assert owned == 0 and len(models) == 2
    assert round(sum(item["estimated_gb"] for item in bindings), 1) == 11.8
    assert scheduler.snapshot()["memory"]["admissible_gb"] == 11.0
    worker = start_worker(scheduler, "warm-http-align", bindings, memory_gb=owned)
    assert worker.acquired.wait(5), "HTTP advisory weights were reserved a second time"
    snap = scheduler.snapshot()
    assert snap["memory"]["available_gb"] == 15 and snap["memory"]["reserved_active_gb"] == 0
    assert snap["residency"]["truth"] == "usage_hint"
    assert all("loaded" not in row and row["client_working_set_gb"] is None
               for row in snap["residency"]["recent_models"])
    assert worker.requests == ["warm-http-align"]
    finish(worker)


@pytest.mark.parametrize("sample,reserve,fraction,reason", [
    (MemorySnapshot(64, 5, "synthetic"), 0, .78, "等待内存压力下降"),
    (MemorySnapshot(16, 3, "synthetic"), 4, .78, "等待统一内存预算"),
    (MemorySnapshot(16, 4, "synthetic"), 4, .78, "等待统一内存预算"),
    (MemorySnapshot(16, 15, "synthetic"), 4, .25, "等待统一内存预算"),
], ids=["critical", "below-reserve", "at-reserve", "no-configured-headroom"])
@pytest.mark.parametrize("cancel_waiter", [False, True], ids=["recover", "cancel"])
def test_zero_owned_http_still_observes_pressure_reserve_and_cap(
        start_worker, sample, reserve, fraction, reason, cancel_waiter):
    memory = [sample]
    scheduler = ResourceScheduler({"inference": 1}, memory_provider=lambda: memory[0],
                                  reserve_gb=reserve, max_memory_fraction=fraction)
    worker = start_worker(scheduler, "protected-http", [binding()], memory_gb=0)
    assert worker.waiting.wait(5)
    assert worker.requests == [] and not worker.acquired.is_set()
    assert worker.waits[-1].reason == reason and worker.waits[-1].required_memory_gb is None
    assert scheduler.snapshot()["memory"]["available_gb"] == sample.available_gb
    if cancel_waiter:
        worker.cancel.set()
        assert worker.done.wait(5)
        assert len(worker.errors) == 1 and isinstance(worker.errors[0], JobCanceledError)
        assert worker.requests == []
    else:
        memory[0] = MemorySnapshot(64, 40, "synthetic-recovered")
        assert worker.acquired.wait(5)
        finish(worker)
    assert scheduler.snapshot()["resources"]["inference"] == {"limit": 1, "active": 0, "waiting": 0}


def test_http_waits_when_owned_reservations_exhaust_configured_cap(start_worker):
    scheduler = ResourceScheduler({"inference": 2},
        memory_provider=lambda: MemorySnapshot(16, 15, "synthetic"), reserve_gb=4, max_memory_fraction=.75)
    owned = scheduler.acquire(job_id="owned-compute", resource="inference", is_canceled=lambda: False,
                              memory_gb=8, models=["local:htdemucs"])
    try:
        worker = start_worker(scheduler, "http", [binding()], memory_gb=0)
        assert worker.waiting.wait(5) and not worker.acquired.is_set()
        assert worker.requests == [] and worker.waits[-1].reason == "等待统一内存预算"
    finally:
        owned.release()
    assert worker.acquired.wait(5)
    finish(worker)


@pytest.mark.parametrize("sample", [MemorySnapshot(0, 0, "unavailable"),
                                    MemorySnapshot(float("nan"), 5, "invalid")])
def test_unknown_host_memory_keeps_http_slot_policy_without_fabrication(start_worker, sample):
    scheduler = ResourceScheduler({"inference": 1}, memory_provider=lambda: sample)
    worker = start_worker(scheduler, "unknown-memory-http", [binding()], memory_gb=0)
    assert worker.acquired.wait(5)
    snapshot = scheduler.snapshot()
    assert snapshot["memory"]["pressure"] == "unknown"
    assert snapshot["memory"]["admissible_gb"] is None
    assert snapshot["memory"]["reserved_active_gb"] == 0
    finish(worker)


def test_canceled_job_waiting_for_provider_never_enters_asr_http_boundary(tmp_path, monkeypatch, scheduler):
    from yt2zh.backends.omlx_client import OmlxClient
    monkeypatch.setattr(OmlxClient, "_open", lambda *args, **kwargs: pytest.fail("canceled waiter attempted live HTTP"))
    runtime_bin = Path(__file__).resolve().parents[2] / "app/yt2zh/Resources/python-runtime/bin"
    monkeypatch.setenv("PATH", str(runtime_bin) + os.pathsep + os.environ.get("PATH", ""))
    options = remote_options(clone_voice=False)
    options.output = "wav"
    options.services.providers[0].concurrency = 1
    source = tmp_path / "source.wav"
    wavutil.write_wav(source, wavutil.sine(2))
    backends = mock_backends()
    called = []
    monkeypatch.setattr(backends.asr, "transcribe", lambda *args: called.append("synthetic HTTP boundary"))
    runner = JobRunner(str(source), options, backends, tmp_path / "jobs", scheduler=scheduler)
    holder = scheduler.acquire(job_id="holder", resource="inference", is_canceled=lambda: False,
                               model_bindings=stage_model_bindings("transcribe", options))
    waiting = threading.Event()
    runner.add_listener(lambda event: waiting.set() if event.get("type") == "queue" and event.get("status") == "waiting" else None)
    thread = threading.Thread(target=runner.run, args=(str(source),))
    thread.start()
    try:
        assert waiting.wait(5)
        assert runner.status.current_stage == "transcribe" and called == []
        runner.cancel()
        thread.join(5)
        assert not thread.is_alive()
        assert runner.status.state == "canceled" and called == []
        assert scheduler.snapshot()["resources"]["inference"]["waiting"] == 0
    finally:
        runner.cancel()
        holder.release()
        thread.join(5)
        assert not thread.is_alive()
