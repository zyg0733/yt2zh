"""Shared core ownership, pure queries and atomic playback-session behavior."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

import pytest

from yt2zh import review, wavutil
from yt2zh.backends.mock import mock_backends
from yt2zh.schemas import JobOptions
from yt2zh.storage import RECORD_MARKER, StorageError
from yt2zh.task_core import TaskManager
from yt2zh.task_repository import TaskRepository, TaskRootOwner


def saved_job(root, *, state="running", job_id="job-one"):
    folder = root / job_id
    folder.mkdir(parents=True)
    record = {"job_id": job_id, "state": state, "url": "/synthetic.wav", "job_dir": str(folder),
              "options": JobOptions(mock=True).model_dump(), "stages": {}}
    (folder / "job.json").write_text(json.dumps(record))
    return folder, record


def test_read_only_running_query_does_not_construct_backends_or_runner(tmp_path, monkeypatch):
    root = tmp_path / "jobs"
    folder, record = saved_job(root)
    before = (folder / "job.json").read_bytes()
    from yt2zh.job import JobRunner
    monkeypatch.setattr(JobRunner, "from_existing", lambda *args, **kwargs: pytest.fail("query constructed a runner"))
    import yt2zh.backends.factory as factory
    monkeypatch.setattr(factory, "build_backends", lambda *args, **kwargs: pytest.fail("query constructed inference backends"))
    repository = TaskRepository(root)
    assert repository.read(record["job_id"])["state"] == "running"
    assert repository.list()[0]["state"] == "running"
    assert (folder / "job.json").read_bytes() == before
    assert not (root / ".task-owner.lock").exists()


def test_query_missing_root_does_not_create_it(tmp_path):
    root = tmp_path / "missing-jobs"
    assert TaskRepository(root).list() == []
    assert not root.exists()


def test_missing_valid_job_is_not_found(tmp_path):
    with pytest.raises(KeyError):
        TaskRepository(tmp_path / "jobs").read("missing-valid")


@pytest.mark.parametrize("job_id", ["../outside", "/absolute", "..", "", "a/b", "a\\b"])
def test_read_only_job_ids_reject_paths(tmp_path, job_id):
    root = tmp_path / "jobs"
    root.mkdir()
    with pytest.raises((StorageError, ValueError)):
        TaskRepository(root).read(job_id)


def test_tombstones_are_hidden_from_list_and_read(tmp_path):
    root = tmp_path / "jobs"
    folder, record = saved_job(root, state="done")
    (folder / RECORD_MARKER).write_text('{"record_deleted":true}')
    repository = TaskRepository(root)
    assert repository.list() == []
    with pytest.raises(KeyError):
        repository.read(record["job_id"])
    assert (folder / "job.json").exists()


def test_corrupt_record_list_skips_it_without_rewriting(tmp_path):
    root = tmp_path / "jobs"
    folder, _ = saved_job(root)
    (folder / "job.json").write_text("{malformed")
    assert TaskRepository(root).list() == []
    assert (folder / "job.json").read_text() == "{malformed"


def test_same_process_second_writer_refused_without_job_mutation(tmp_path):
    root = tmp_path / "jobs"
    folder, _ = saved_job(root)
    before = (folder / "job.json").read_bytes()
    first = TaskRootOwner(root)
    try:
        with pytest.raises(StorageError) as error:
            TaskRootOwner(root)
        assert error.value.code == "JOB_BUSY"
        assert (folder / "job.json").read_bytes() == before
        assert TaskRepository(root).read("job-one")["state"] == "running"
    finally:
        first.close()
    second = TaskRootOwner(root)
    second.close()


def test_other_process_writer_is_busy_but_query_remains_allowed(tmp_path):
    root = tmp_path / "jobs"
    folder, _ = saved_job(root)
    before = (folder / "job.json").read_bytes()
    owner = TaskRootOwner(root)
    script = """from pathlib import Path
import sys
from yt2zh.task_repository import TaskRootOwner,TaskRepository
from yt2zh.storage import StorageError
root=Path(sys.argv[1])
assert TaskRepository(root).read('job-one')['state']=='running'
try:
 TaskRootOwner(root)
except StorageError as error:
 assert error.code=='JOB_BUSY'
 sys.exit(0)
sys.exit(99)
"""
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "home"), "PYTHONPATH": str(Path(__file__).resolve().parents[1]), "PYTHONDONTWRITEBYTECODE": "1", "YT2ZH_SOURCES_ROOT": str(tmp_path / "sources")}
    try:
        result = subprocess.run([sys.executable, "-c", script, str(root)], env=env, capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        assert (folder / "job.json").read_bytes() == before
    finally:
        owner.close()


def test_writer_rejects_linked_ancestor_and_lock_file(tmp_path):
    actual = tmp_path / "actual"
    actual.mkdir()
    link = tmp_path / "link"
    link.symlink_to(actual, target_is_directory=True)
    with pytest.raises(StorageError):
        TaskRootOwner(link / "jobs")
    root = tmp_path / "safe"
    root.mkdir()
    outside = tmp_path / "outside-lock"
    outside.write_bytes(b"private")
    (root / ".task-owner.lock").symlink_to(outside)
    with pytest.raises((StorageError, OSError)):
        TaskRootOwner(root)
    assert outside.read_bytes() == b"private"


@pytest.mark.parametrize("damage", ["unlinked", "replaced", "symlink", "hardlink"])
def test_active_writer_rejects_changed_lock_identity_before_new_mutation(tmp_path, monkeypatch, damage):
    manager = TaskManager(tmp_path / "jobs", backend_factory=lambda options: mock_backends())
    runner = manager.create(str(tmp_path / "synthetic.wav"), JobOptions(mock=True))
    record = runner.job_dir / "job.json"
    before = record.read_bytes()
    lock = manager.jobs_root / ".task-owner.lock"
    outside = tmp_path / "outside-private.lock"
    outside.write_bytes(b"private outside resource")
    if damage == "unlinked":
        lock.unlink()
    elif damage == "replaced":
        lock.rename(tmp_path / "retained-old-owner.lock")
        lock.write_bytes(b"a different lock inode")
    elif damage == "symlink":
        lock.unlink()
        lock.symlink_to(outside)
    else:
        os.link(lock, tmp_path / "extra-owner-alias.lock")
    known_jobs = set(manager.jobs)
    monkeypatch.setattr(manager, "backend_factory", lambda options: pytest.fail("stale owner created new backends"))
    try:
        with pytest.raises(StorageError) as error:
            manager._owner.assert_current()
        assert error.value.code == "STORAGE_UNSAFE_PATH"
        with pytest.raises(StorageError) as failed_mutation:
            manager.create(str(tmp_path / "another-synthetic.wav"), JobOptions(mock=True))
        assert failed_mutation.value.code == "STORAGE_UNSAFE_PATH"
        assert set(manager.jobs) == known_jobs and record.read_bytes() == before
        assert outside.read_bytes() == b"private outside resource"
        # A query uses no writer identity and remains a byte-preserving read.
        assert TaskRepository(manager.jobs_root).read(runner.job_id)["state"] == "queued"
        assert record.read_bytes() == before
    finally:
        manager.close()


@pytest.fixture
def core(tmp_path):
    source = tmp_path / "original.wav"
    wavutil.write_wav(source, wavutil.sine(2))
    manager = TaskManager(tmp_path / "tasks", backend_factory=lambda options: mock_backends())
    runner = manager.create(str(source), JobOptions(mock=True, clone_voice=False, output="wav"))
    runner.status.state = "failed"
    runner._save()
    wavutil.write_wav(runner.job_dir / "01_source.wav", wavutil.sine(2))
    try:
        yield manager, runner, source
    finally:
        for lease_id in tuple(manager._read_leases.get(runner.job_id, set())):
            manager.release_read_lease(runner.job_id, lease_id)
        manager.close()


def test_core_missing_get_is_key_error(core):
    with pytest.raises(KeyError):
        core[0].get("missing-valid")


def test_media_open_idempotence_and_release_are_atomic(core):
    manager, runner, _ = core
    request_id = str(uuid.uuid4())
    first = manager.open_media(runner.job_id, request_id)
    second = manager.open_media(runner.job_id, request_id)
    assert first == second and first["lease_id"]
    assert manager._read_leases[runner.job_id] == {first["lease_id"]}
    manager.release_read_lease(runner.job_id, first["lease_id"])
    assert not manager._read_leases.get(runner.job_id)
    with pytest.raises(review.ReviewError) as error:
        manager.open_media(runner.job_id, request_id)
    assert error.value.code == "MEDIA_SESSION_CLOSED"


def test_open_response_changes_cannot_poison_idempotent_replay(core):
    manager, runner, _ = core
    request_id = str(uuid.uuid4())
    first = manager.open_media(runner.job_id, request_id)
    first["source_audio"]["path"] = "/uncontrolled/user-file.wav"
    replay = manager.open_media(runner.job_id, request_id)
    assert replay["source_audio"]["path"] == str(runner.job_dir / "01_source.wav")


def test_close_before_lost_open_response_tombstones_session(core):
    manager, runner, _ = core
    request_id = str(uuid.uuid4())
    assert manager.close_media_session(runner.job_id, request_id)["ok"]
    with pytest.raises(review.ReviewError) as error:
        manager.open_media(runner.job_id, request_id)
    assert error.value.code == "MEDIA_SESSION_CLOSED"
    assert not manager._read_leases.get(runner.job_id)


def test_playback_read_lease_blocks_edits_and_synchronous_generation(core, monkeypatch):
    manager, runner, source = core
    opened = manager.open_media(runner.job_id, str(uuid.uuid4()))
    before = (runner.job_dir / "job.json").read_bytes()
    monkeypatch.setattr(runner, "run", lambda *args: pytest.fail("playback lease allowed generation"))
    with pytest.raises(StorageError) as error:
        with manager.operation(runner.job_id):
            pytest.fail("playback lease allowed mutation")
    assert error.value.code == "JOB_BUSY"
    with pytest.raises(StorageError) as execution_error:
        manager.run_sync(runner, str(source))
    assert execution_error.value.code == "JOB_BUSY"
    assert (runner.job_dir / "job.json").read_bytes() == before
    manager.release_read_lease(runner.job_id, opened["lease_id"])
    with manager.operation(runner.job_id):
        assert runner._lock.locked()


def test_failed_media_open_does_not_leak_read_lease(core, monkeypatch):
    manager, runner, _ = core
    import yt2zh.media_manifest as media
    monkeypatch.setattr(media, "build_media_manifest", lambda *args: (_ for _ in ()).throw(review.ReviewError("MEDIA_CHANGED", "synthetic change")))
    with pytest.raises(review.ReviewError):
        manager.open_media(runner.job_id, str(uuid.uuid4()))
    assert not manager._read_leases.get(runner.job_id)


def test_sync_runner_exception_releases_mutation_reservation(core, monkeypatch):
    manager, runner, source = core
    monkeypatch.setattr(runner, "run", lambda *args: (_ for _ in ()).throw(OSError("synthetic failure")))
    with pytest.raises(OSError):
        manager.run_sync(runner, str(source))
    assert runner.job_id not in manager._maintenance
    with manager.operation(runner.job_id):
        pass


def test_http_prepare_finishes_when_disconnect_probe_suppresses_cancel(core, monkeypatch):
    import asyncio
    import time
    manager, runner, source = core
    def synthetic_prepare(*args):
        time.sleep(0.03)
        return runner.options
    monkeypatch.setattr(manager, "prepare", synthetic_prepare)
    async def scenario():
        release_probe = asyncio.Event()
        async def disconnected():
            if release_probe.is_set():
                return True
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                return False
            return False
        task = asyncio.create_task(manager.prepare_async(str(source), runner.options, disconnected))
        try:
            done, pending = await asyncio.wait([task], timeout=1)
            assert not pending, "completed preparation hung in a cancellation-suppressing disconnect probe"
            assert await task is runner.options
            assert all(item is asyncio.current_task() or item.done() for item in asyncio.all_tasks())
        finally:
            release_probe.set()
            if not task.done():
                task.cancel()
                await asyncio.wait([task], timeout=1)
    asyncio.run(scenario())


def test_configuration_update_persists_new_role_but_reuses_source_bytes(core):
    manager, runner, source = core
    old_source = (runner.job_dir / "01_source.wav").read_bytes()
    outside_source = source.read_bytes()
    proposed = runner.options.model_copy(deep=True)
    proposed.services.roles["translate"].model_id = "different-text-service-model"
    old_backends = runner.backends
    manager.update_options(runner.job_id, proposed)
    record = json.loads((runner.job_dir / "job.json").read_text())
    assert record["options"]["services"]["roles"]["translate"]["model_id"] == "different-text-service-model"
    assert runner.backends is not old_backends
    assert (runner.job_dir / "01_source.wav").read_bytes() == old_source and source.read_bytes() == outside_source


def test_playback_lease_blocks_configuration_update_without_side_effects(core, monkeypatch):
    manager, runner, _ = core
    response = manager.open_media(runner.job_id, str(uuid.uuid4()))
    before = (runner.job_dir / "job.json").read_bytes()
    proposed = runner.options.model_copy(deep=True)
    proposed.services.roles["asr"].model_id = "different-asr"
    monkeypatch.setattr(manager, "backend_factory", lambda options: pytest.fail("busy configuration constructed new backends"))
    with pytest.raises(StorageError) as error:
        manager.update_options(runner.job_id, proposed)
    assert error.value.code == "JOB_BUSY" and (runner.job_dir / "job.json").read_bytes() == before
    manager.release_read_lease(runner.job_id, response["lease_id"])


def test_failed_configuration_commit_restores_old_options_and_backends(core, monkeypatch):
    manager, runner, _ = core
    old_options, old_backends = runner.options, runner.backends
    before = (runner.job_dir / "job.json").read_bytes()
    proposed = old_options.model_copy(deep=True)
    proposed.services.roles["translate"].model_id = "changed-text-model"
    monkeypatch.setattr(runner, "_save", lambda: (_ for _ in ()).throw(OSError("synthetic failed commit")))
    with pytest.raises(OSError):
        manager.update_options(runner.job_id, proposed)
    assert runner.options is old_options and runner.backends is old_backends
    assert (runner.job_dir / "job.json").read_bytes() == before
    assert not manager._maintenance and not runner._lock.locked()
