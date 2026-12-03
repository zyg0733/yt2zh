"""Runner-free media reads retain the owner's mutation and session gates."""
from __future__ import annotations

import json
import threading
import uuid

import pytest

from yt2zh import review, wavutil
from yt2zh.backends.mock import mock_backends
from yt2zh.job import JobRunner
from yt2zh.schemas import JobOptions
from yt2zh.storage import RECORD_MARKER, StorageError
from yt2zh.task_core import TaskManager


@pytest.fixture
def media_task(tmp_path):
    source = tmp_path / "source.wav"
    wavutil.write_wav(source, wavutil.sine(2))
    manager = TaskManager(tmp_path / "jobs", backend_factory=lambda options: mock_backends())
    runner = manager.create(str(source), JobOptions(mock=True, clone_voice=False, output="wav"))
    runner.status.state = "failed"
    runner._save()
    wavutil.write_wav(runner.job_dir / "01_source.wav", wavutil.sine(2))
    try:
        yield manager, runner
    finally:
        for lease_id in tuple(manager._read_leases.get(runner.job_id, set())):
            manager.release_read_lease(runner.job_id, lease_id)
        manager.close()


def task_bytes(folder):
    return {path.relative_to(folder): path.read_bytes()
            for path in folder.rglob("*") if path.is_file()}


@pytest.mark.parametrize("loaded", [False, True])
def test_media_and_read_lease_do_not_get_restore_or_build_backends(media_task, monkeypatch, loaded):
    manager, runner = media_task
    if not loaded:
        manager.jobs.pop(runner.job_id)
    def forbidden(*args, **kwargs):
        pytest.fail("a media read constructed or requested an execution runner")
    monkeypatch.setattr(manager, "get", forbidden)
    monkeypatch.setattr(manager, "backend_factory", forbidden)
    monkeypatch.setattr(JobRunner, "from_existing", forbidden)
    before = task_bytes(runner.job_dir)
    lease = manager.acquire_read_lease(runner.job_id)
    manager.release_read_lease(runner.job_id, lease["lease_id"])
    request = str(uuid.uuid4())
    opened = manager.open_media(runner.job_id, request)
    assert opened["source_audio"]["path"] == str(runner.job_dir / "01_source.wav")
    assert opened["revision"] is None and not opened["segments"]
    assert manager.open_media(runner.job_id, request) == opened
    assert manager.close_media_session(runner.job_id, request) == {"ok": True}
    assert not manager._read_leases and task_bytes(runner.job_dir) == before


@pytest.mark.parametrize("entry", ["lease", "media"])
@pytest.mark.parametrize("busy", ["disk_running", "disk_queued", "runner_running", "runner_queued",
                                  "runner_lock", "maintenance", "worker"])
def test_media_reads_check_both_disk_and_loaded_execution_state(media_task, entry, busy):
    manager, runner = media_task
    if busy.startswith("disk_"):
        record = json.loads((runner.job_dir / "job.json").read_text())
        record["state"] = busy.removeprefix("disk_")
        review.atomic_json(runner.job_dir / "job.json", record)
    elif busy.startswith("runner_") and busy != "runner_lock":
        runner.status.state = busy.removeprefix("runner_")
    elif busy == "runner_lock":
        runner._lock.acquire()
    elif busy == "maintenance":
        manager._maintenance.add(runner.job_id)
    else:
        class ActiveWorker:
            def is_alive(self):
                return True
        manager.threads[runner.job_id] = ActiveWorker()
    before = task_bytes(runner.job_dir)
    try:
        with pytest.raises(StorageError) as blocked:
            if entry == "lease":
                manager.acquire_read_lease(runner.job_id)
            else:
                manager.open_media(runner.job_id, str(uuid.uuid4()))
        assert blocked.value.code == "JOB_BUSY"
        assert not manager._read_leases and not manager._media_sessions
        assert task_bytes(runner.job_dir) == before
    finally:
        if busy == "runner_lock":
            runner._lock.release()
        manager._maintenance.discard(runner.job_id)
        manager.threads.pop(runner.job_id, None)


@pytest.mark.parametrize("entry", ["lease", "media"])
@pytest.mark.parametrize("guard", ["maintenance", "worker", "disk_running"])
def test_unloaded_tasks_keep_mutation_guards(media_task, entry, guard):
    manager, runner = media_task
    manager.jobs.pop(runner.job_id)
    if guard == "maintenance":
        manager._maintenance.add(runner.job_id)
    elif guard == "worker":
        class ActiveWorker:
            def is_alive(self):
                return True
        manager.threads[runner.job_id] = ActiveWorker()
    else:
        record = json.loads((runner.job_dir / "job.json").read_text())
        record["state"] = "running"
        review.atomic_json(runner.job_dir / "job.json", record)
    try:
        with pytest.raises(StorageError) as blocked:
            if entry == "lease":
                manager.acquire_read_lease(runner.job_id)
            else:
                manager.open_media(runner.job_id, str(uuid.uuid4()))
        assert blocked.value.code == "JOB_BUSY" and not manager._read_leases
    finally:
        manager._maintenance.discard(runner.job_id)
        manager.threads.pop(runner.job_id, None)


@pytest.mark.parametrize("replay", [False, True])
def test_media_requires_current_root_owner_even_for_idempotent_replay(media_task, replay):
    manager, runner = media_task
    request = str(uuid.uuid4())
    if replay:
        manager.open_media(runner.job_id, request)
    lock = manager.jobs_root / ".task-owner.lock"
    lock.rename(manager.jobs_root / ".retained-old-owner.lock")
    lock.write_bytes(b"a new lock inode")
    with pytest.raises(StorageError) as blocked:
        manager.open_media(runner.job_id, request)
    assert blocked.value.code == "STORAGE_UNSAFE_PATH"
    with pytest.raises(StorageError) as blocked_lease:
        manager.acquire_read_lease(runner.job_id)
    assert blocked_lease.value.code == "STORAGE_UNSAFE_PATH"
    # Closing an already issued request must still release it if the directory
    # or writer identity was lost; cleanup cannot require constructing a runner.
    manager.close_media_session(runner.job_id, request)
    assert not manager._read_leases


def test_unloaded_late_close_tombstone_cannot_resurrect_or_release_another_session(media_task):
    manager, runner = media_task
    manager.jobs.pop(runner.job_id)
    late, current = str(uuid.uuid4()), str(uuid.uuid4())
    manager.close_media_session(runner.job_id, late)
    opened = manager.open_media(runner.job_id, current)
    manager.close_media_session(runner.job_id, late)
    with pytest.raises(review.ReviewError) as closed:
        manager.open_media(runner.job_id, late)
    assert closed.value.code == "MEDIA_SESSION_CLOSED"
    assert manager._read_leases[runner.job_id] == {opened["lease_id"]}
    manager.close_media_session(runner.job_id, current)
    manager.close_media_session(runner.job_id, current)
    assert not manager._read_leases


@pytest.mark.parametrize("failure", ["manifest", "post_manifest_state"])
def test_media_failure_before_lease_publication_is_byte_preserving(media_task, monkeypatch, failure):
    manager, runner = media_task
    manager.jobs.pop(runner.job_id)
    import yt2zh.media_manifest as media
    build = media.build_media_manifest
    before = task_bytes(runner.job_dir)
    def fail_or_change(*args):
        if failure == "manifest":
            raise review.ReviewError("MEDIA_CHANGED", "synthetic manifest failure")
        result = build(*args)
        manager._maintenance.add(runner.job_id)
        return result
    monkeypatch.setattr(media, "build_media_manifest", fail_or_change)
    try:
        with pytest.raises((review.ReviewError, StorageError)):
            manager.open_media(runner.job_id, str(uuid.uuid4()))
        assert not manager._read_leases and not manager._media_sessions
        assert task_bytes(runner.job_dir) == before
    finally:
        manager._maintenance.discard(runner.job_id)


def test_media_build_and_lease_publication_share_writer_gate(media_task, monkeypatch):
    manager, runner = media_task
    import yt2zh.media_manifest as media
    build = media.build_media_manifest
    entered, finish, writer_started, writer_finished = (threading.Event() for _ in range(4))
    opened, errors = [], []
    def controlled_build(*args):
        entered.set()
        assert finish.wait(3), "media test was not released"
        return build(*args)
    def open_request():
        try:
            opened.append(manager.open_media(runner.job_id, str(uuid.uuid4())))
        except BaseException as error:
            errors.append(error)
    def mutate():
        writer_started.set()
        try:
            with manager.operation(runner.job_id):
                errors.append(AssertionError("writer crossed media publication"))
        except StorageError as error:
            if error.code != "JOB_BUSY":
                errors.append(error)
        finally:
            writer_finished.set()
    monkeypatch.setattr(media, "build_media_manifest", controlled_build)
    opener = threading.Thread(target=open_request)
    writer = threading.Thread(target=mutate)
    opener.start()
    try:
        assert entered.wait(3)
        writer.start()
        assert writer_started.wait(3)
        assert not writer_finished.is_set()
    finally:
        finish.set()
        opener.join(3)
        if writer.ident is not None:
            writer.join(3)
    assert not opener.is_alive() and not writer.is_alive()
    assert not errors and len(opened) == 1 and writer_finished.is_set()
    manager.release_read_lease(runner.job_id, opened[0]["lease_id"])
    with manager.operation(runner.job_id):
        pass


def test_unloaded_tombstone_is_never_opened_as_a_live_task(media_task):
    manager, runner = media_task
    manager.jobs.pop(runner.job_id)
    (runner.job_dir / RECORD_MARKER).write_text('{"record_deleted":true}')
    with pytest.raises(KeyError):
        manager.open_media(runner.job_id, str(uuid.uuid4()))
    assert not manager._read_leases and not manager._media_sessions
