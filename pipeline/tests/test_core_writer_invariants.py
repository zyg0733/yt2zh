"""Core ownership must guard synchronous and threaded execution equally."""
import threading

import pytest

from yt2zh.schemas import JobOptions
from yt2zh.storage import StorageError
from yt2zh.task_core import TaskManager


@pytest.mark.parametrize("value", ["true", "false", 1, None])
def test_threaded_unknown_retry_needs_actual_boolean_before_state_changes(tmp_path, value):
    with TaskManager(tmp_path / "jobs") as core:
        runner = core.create("synthetic.wav", JobOptions(mock=True))
        before = (runner.job_dir / "job.json").read_bytes()
        with pytest.raises(ValueError):
            core.start(runner, "synthetic.wav", "transcribe", retry_unknown_requests=value)
        assert core.threads == {}
        assert (runner.job_dir / "job.json").read_bytes() == before


@pytest.mark.parametrize("entry", ["run_sync", "start"])
def test_released_owner_cannot_start_an_existing_runner(tmp_path, monkeypatch, entry):
    core = TaskManager(tmp_path / "jobs")
    runner = core.create("synthetic.wav", JobOptions(mock=True))
    calls = []
    monkeypatch.setattr(runner, "run", lambda source: calls.append(source))
    core.close()
    with TaskManager(tmp_path / "jobs") as current:
        status_before = current.get(runner.job_id).status.model_dump()
        record_before = (runner.job_dir / "job.json").read_bytes()
        with pytest.raises(StorageError) as failure:
            getattr(core, entry)(runner, "synthetic.wav")
        assert failure.value.code == "JOB_BUSY"
        assert calls == []
        assert current.get(runner.job_id).status.model_dump() == status_before
        assert (runner.job_dir / "job.json").read_bytes() == record_before


def test_close_cannot_release_owner_during_synchronous_execution(tmp_path, monkeypatch):
    core = TaskManager(tmp_path / "jobs")
    runner = core.create("synthetic.wav", JobOptions(mock=True))
    entered, release = threading.Event(), threading.Event()
    errors = []
    def active_run(source):
        entered.set()
        release.wait(2)
        return runner.status
    monkeypatch.setattr(runner, "run", active_run)
    def run():
        try: core.run_sync(runner, "synthetic.wav")
        except BaseException as exc: errors.append(exc)
    thread = threading.Thread(target=run)
    thread.start()
    assert entered.wait(1)
    try:
        with pytest.raises(StorageError) as failure: core.close()
        assert failure.value.code == "JOB_BUSY"
        with pytest.raises(StorageError): TaskManager(tmp_path / "jobs")
    finally:
        release.set()
        thread.join(2)
        core.close()
    assert not thread.is_alive() and errors == []
