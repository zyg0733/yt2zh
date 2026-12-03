import json
import math
import threading
from pathlib import Path

import pytest

from yt2zh.schemas import JobOptions, STAGE_ORDER
from yt2zh.telemetry import CostHistory, JobTelemetry, profile_key


def test_reference_content_never_partitions_cost_history():
    options = JobOptions(voice_ref_path="/synthetic/voice.wav", voice_ref_text="Private sample A.")
    assert profile_key("synthesize", options) == profile_key(
        "synthesize", options.model_copy(update={"voice_ref_text": "Different private sample B."}))
    assert profile_key("align", options) != profile_key(
        "align", options.model_copy(update={"rewrite_model": "Index-Homura-9B-oQ4"}))
from conftest import make_test_wav


@pytest.fixture
def clock():
    class Clock:
        value = 0.0
        def __call__(self): return self.value
    return Clock()


@pytest.fixture
def history(tmp_path):
    return CostHistory(tmp_path / "private" / "history.sqlite3")


def sample(history, i, execution=20, profile="p", duration=10):
    return history.record(sample_id=str(i), profile=profile, stage="translate", duration=duration, execution=execution)


def test_history_requires_three_success_samples(history):
    sample(history, 1); sample(history, 2)
    assert history.estimate("p", 20)["median_seconds"] is None
    sample(history, 3)
    result = history.estimate("p", 20)
    assert result["sample_count"] == 3
    assert result["median_seconds"] == 40
    assert result["confidence"] == "limited"
    assert result["lower_seconds"] == 32
    assert result["upper_seconds"] == 48


def test_idempotent_bounded_and_similar_lengths(tmp_path):
    h = CostHistory(tmp_path / "h.sqlite3", max_samples=3)
    for i in range(10): sample(h, i)
    sample(h, 9)
    assert h.summary()["sample_count"] == 3
    assert h.estimate("p", 1000)["sample_count"] == 0
    assert h.estimate("other", 10)["sample_count"] == 0


@pytest.mark.parametrize("duration,execution", [(None, 1), (0, 1), (1, 0), (-1, 1), (math.nan, 1), (1, math.inf)])
def test_invalid_cost_not_recorded(history, duration, execution):
    assert not sample(history, "invalid", execution=execution, duration=duration)
    assert history.summary()["sample_count"] == 0


def test_profile_privacy_and_mock_isolation(monkeypatch):
    monkeypatch.delenv("YT2ZH_MOCK", raising=False)
    opts = JobOptions(voice_ref_path="/private/voice.wav", omlx_base_url="http://private-model-server/v1")
    key = profile_key("translate", opts)
    assert len(key) == 64 and "private" not in key
    assert key == profile_key("translate", opts.model_copy(update={"priority": "high"}))
    assert key != profile_key("translate", opts.model_copy(update={"mock": True}))
    monkeypatch.setenv("YT2ZH_MOCK", "1")
    assert key != profile_key("translate", opts)


def test_queue_and_execution_monotonic_separate(history, tmp_path, clock):
    make_test_wav(tmp_path / "01_source.wav", seconds=6)
    t = JobTelemetry(tmp_path, JobOptions(mock=True), history, clock=clock)
    t.new_attempt(); t.queued("translate")
    clock.value = 7; t.started("translate")
    clock.value = 12; t.finish_current("done")
    snapshot = t.snapshot({"translate": "done"}, "running")
    assert snapshot["queue_seconds"] == 7
    assert snapshot["execution_seconds"] == 5
    assert history.summary()["sample_count"] == 1
    t.finish_current("done")
    assert history.summary()["sample_count"] == 1
    assert json.loads((tmp_path / "metrics.json").read_text())["stages"]["translate"]["state"] == "done"


@pytest.mark.parametrize("state", ["failed", "canceled"])
def test_failed_or_canceled_not_learned(history, tmp_path, clock, state):
    make_test_wav(tmp_path / "01_source.wav", seconds=6)
    t = JobTelemetry(tmp_path, JobOptions(), history, clock=clock)
    t.new_attempt(); t.queued("synthesize"); t.started("synthesize")
    clock.value = 4; t.finish_current(state)
    assert history.summary()["sample_count"] == 0
    assert t.snapshot({}, state)["eta"]["status"] == "terminal"


def test_cancel_queued_and_restore_interrupted(history, tmp_path, clock):
    t = JobTelemetry(tmp_path, JobOptions(), history, clock=clock)
    t.new_attempt(); t.queued("translate")
    clock.value = 11; t.finish_current("canceled")
    assert t.snapshot({}, "canceled")["queue_seconds"] == 11
    t.queued("synthesize"); t.started("synthesize")
    restored = JobTelemetry(tmp_path, JobOptions(), history, restore=True)
    assert restored.snapshot({}, "failed")["stages"]["synthesize"]["state"] == "interrupted"


def test_rerun_only_invalidates_downstream(history, tmp_path, clock):
    t = JobTelemetry(tmp_path, JobOptions(), history, clock=clock)
    for stage in ("download", "translate", "mux"):
        t.queued(stage); t.started(stage); t.finish_current("done")
    t.invalidate_from("translate")
    assert set(t.data["stages"]) == {"download"}


def test_eta_is_remaining_execution_not_queue(history, tmp_path, clock):
    options = JobOptions()
    make_test_wav(tmp_path / "01_source.wav", seconds=10)
    for i in range(3): sample(history, i, profile=profile_key("translate", options))
    t = JobTelemetry(tmp_path, options, history, clock=clock)
    t.new_attempt(); t.queued("translate")
    clock.value = 100; t.started("translate"); clock.value = 105
    states = {s: "done" for s in STAGE_ORDER}; states["translate"] = "running"
    eta = t.snapshot(states, "running")["eta"]
    assert eta["status"] == "estimated" and not eta["queue_included"]
    assert eta["remaining_seconds"] == 15
    clock.value = 130
    assert t.snapshot(states, "running")["eta"]["status"] == "overrun"
    assert t.snapshot(states, "running")["eta"]["remaining_seconds"] is None


def test_review_checkpoint_never_displays_execution_countdown(history, tmp_path, clock):
    options = JobOptions(review_before_tts=True)
    make_test_wav(tmp_path / "01_source.wav", seconds=10)
    for i in range(3):
        sample(history, i, profile=profile_key("synthesize", options))
    telemetry = JobTelemetry(tmp_path, options, history, clock=clock)
    states = {stage: "done" for stage in STAGE_ORDER}
    states["synthesize"] = "pending"
    eta = telemetry.snapshot(states, "awaiting_review")["eta"]
    assert eta["status"] == "awaiting_review"
    assert all(eta[field] is None for field in ("remaining_seconds", "lower_seconds", "upper_seconds"))
    assert telemetry.snapshot(states, "running")["eta"]["status"] == "estimated"


def test_corrupt_persistence_degrades_not_pipeline(tmp_path, clock):
    db = tmp_path / "bad.sqlite3"; db.write_bytes(b"not-a-database")
    history = CostHistory(db)
    assert not sample(history, 1)
    assert history.summary()["status"] == "unavailable"
    (tmp_path / "metrics.json").write_text('{"schema_version":1,"stages":{"translate":{"state":"running","execution_seconds":"bad","queue_seconds":null}}}')
    t = JobTelemetry(tmp_path, JobOptions(), history, restore=True, clock=clock)
    assert t.snapshot({}, "failed")["execution_seconds"] == 0
    t.job_dir = tmp_path / "no-such-directory"
    t.new_attempt()
    assert t.persistence_error


def test_concurrent_history_writes(history):
    threads = [threading.Thread(target=sample, args=(history, i)) for i in range(25)]
    for thread in threads: thread.start()
    for thread in threads: thread.join(5); assert not thread.is_alive()
    assert history.summary()["sample_count"] == 25
    assert history.path.stat().st_mode & 0o777 == 0o600
