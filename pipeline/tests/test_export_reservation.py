"""Export target reservations share core/HTTP input and reference protections."""
from __future__ import annotations
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from yt2zh import quality, wavutil
from yt2zh.schemas import JobOptions
from yt2zh.server import create_app
from yt2zh.storage import StorageError
from yt2zh.task_repository import TaskRootOwner


@pytest.fixture
def finished(tmp_path, monkeypatch):
    runtime = Path(__file__).resolve().parents[2] / "app/yt2zh/Resources/python-runtime/bin"
    monkeypatch.setenv("PATH", str(runtime) + os.pathsep + os.environ.get("PATH", ""))
    source = tmp_path / "original.wav"
    wavutil.write_wav(source, wavutil.sine(60))
    app = create_app(tmp_path / "jobs", token="reservation-tests")
    manager = app.state.manager
    runner = manager.create(str(source), JobOptions(mock=True, clone_voice=False, output="wav",
                                                  asr_max_chars=120, translation_max_chars=120))
    manager.run_sync(runner, str(source))
    assert runner.status.state == "done"
    assert quality.get_quality(runner.job_dir, "done")["status"] == "pass"
    with TestClient(app, headers={"X-YT2ZH-Token": "reservation-tests"}) as client:
        try:
            yield manager, runner, source, client
        finally:
            for job_id, leases in tuple(manager._read_leases.items()):
                for lease_id in tuple(leases):
                    manager.release_read_lease(job_id, lease_id)


def export_payload(manager, runner, destination):
    current = manager.get_review(runner.job_id)
    return {"revision": current["revision"], "result_token": current["result"]["token"],
            "destination": str(destination)}


@pytest.mark.parametrize("binding", ["source", "reference"])
def test_target_reservation_blocks_new_input_or_reference_until_release(finished, tmp_path, binding):
    manager, runner, source, _ = finished
    destination = tmp_path / "previous-export.wav"
    wavutil.write_wav(destination, wavutil.sine(6))
    before = destination.read_bytes()
    known_jobs = set(manager.jobs)
    request = export_payload(manager, runner, destination)
    lease = manager.export_review(runner.job_id, **request)
    options = JobOptions(mock=True, clone_voice=False, output="wav")
    source_to_import = str(destination)
    if binding == "reference":
        options.voice_ref_path = str(destination)
        options.voice_ref_text = "这是原始参考音频。"
        source_to_import = str(source)
    with pytest.raises(StorageError) as error:
        manager.create(source_to_import, options)
    assert error.value.code == "JOB_BUSY"
    assert set(manager.jobs) == known_jobs and destination.read_bytes() == before
    assert manager._export_destinations[(runner.job_id, lease["lease_id"])] == destination.resolve()
    manager.release_read_lease(runner.job_id, lease["lease_id"])
    assert not manager._export_destinations
    imported = manager.create(source_to_import, options)
    assert imported.job_id in manager.jobs and set(manager.jobs) == known_jobs | {imported.job_id}


def test_target_reservation_blocks_existing_job_reference_configuration_until_release(finished, tmp_path):
    manager, runner, source, _ = finished
    other = manager.create(str(source), JobOptions(mock=True, clone_voice=False, output="wav"))
    other.status.state = "failed"
    other._save()
    destination = tmp_path / "voice-reference.wav"
    wavutil.write_wav(destination, wavutil.sine(6))
    proposed = other.options.model_copy(deep=True)
    proposed.voice_ref_path = str(destination)
    proposed.voice_ref_text = "这是原始参考音频。"
    before = (other.job_dir / "job.json").read_bytes()
    previous_backends = other.backends
    lease = manager.export_review(runner.job_id, **export_payload(manager, runner, destination))
    with pytest.raises(StorageError) as error:
        manager.update_options(other.job_id, proposed)
    assert error.value.code == "JOB_BUSY"
    assert (other.job_dir / "job.json").read_bytes() == before and other.backends is previous_backends
    assert other.job_id not in manager._maintenance and not other._lock.locked()
    manager.release_read_lease(runner.job_id, lease["lease_id"])
    manager.update_options(other.job_id, proposed)
    assert other.options.voice_ref_path == str(destination)


@pytest.mark.parametrize("with_destination", [True, False])
def test_close_keeps_root_owner_until_export_read_lease_is_released(finished, tmp_path, with_destination):
    manager, runner, _, client = finished
    request = export_payload(manager, runner, tmp_path / "copy-in-progress.wav")
    if not with_destination:
        request.pop("destination")
    lease = manager.export_review(runner.job_id, **request)
    with pytest.raises(StorageError) as error:
        manager.close()
    assert error.value.code == "JOB_BUSY"
    with pytest.raises(StorageError) as owned:
        TaskRootOwner(manager.jobs_root)
    assert owned.value.code == "JOB_BUSY"
    assert lease["lease_id"] in manager._read_leases[runner.job_id]
    released = client.delete(f"/jobs/{runner.job_id}/storage/lease/{lease['lease_id']}")
    assert released.status_code == 200 and not manager._read_leases and not manager._export_destinations
    manager.close()
    acquired = TaskRootOwner(manager.jobs_root)
    acquired.close()


def test_http_export_destination_is_reserved_and_delete_releases_it(finished, tmp_path):
    manager, runner, source, client = finished
    destination = tmp_path / "export.wav"
    wavutil.write_wav(destination, wavutil.sine(6))
    response = client.post(f"/jobs/{runner.job_id}/review/export-lease",
                           json=export_payload(manager, runner, destination))
    assert response.status_code == 200, response.text
    lease_id = response.json()["lease_id"]
    assert manager._export_destinations[(runner.job_id, lease_id)] == destination.resolve()
    options = JobOptions(mock=True, clone_voice=False, voice_ref_path=str(destination)).model_dump()
    consumer = manager.create(str(source), JobOptions(mock=True, clone_voice=False, output="wav"))
    consumer.status.state = "failed"
    consumer._save()
    old = (consumer.job_dir / "job.json").read_bytes()
    rejected = client.put(f"/jobs/{consumer.job_id}/options", json={"options": options})
    assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "JOB_BUSY"
    assert (consumer.job_dir / "job.json").read_bytes() == old
    closed = client.delete(f"/jobs/{runner.job_id}/storage/lease/{lease_id}")
    assert closed.status_code == 200 and not manager._export_destinations
    allowed = client.put(f"/jobs/{consumer.job_id}/options", json={"options": options})
    assert allowed.status_code == 200, allowed.text


@pytest.mark.parametrize("target_kind", ["input", "input_alias", "task", "configured_source_store", "job_source_store"])
def test_unsafe_http_destination_is_409_with_no_lease_or_reservation_leak(finished, tmp_path, target_kind):
    manager, runner, source, client = finished
    if target_kind == "input":
        destination = source
    elif target_kind == "input_alias":
        destination = tmp_path / "source-alias.wav"
        destination.symlink_to(source)
    elif target_kind == "task":
        destination = runner.job_dir / "07_output.wav"
    elif target_kind == "configured_source_store":
        destination = Path(os.environ["YT2ZH_SOURCES_ROOT"]) / "protected-source.wav"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"original cached bytes")
    else:
        destination = tmp_path / "separate-persistent-store/protected-source.wav"
        destination.parent.mkdir()
        destination.write_bytes(b"original separately configured cached bytes")
        (runner.job_dir / "01_source_store.json").write_text(json.dumps({"source_store": str(destination.parent)}))
    before = destination.read_bytes()
    response = client.post(f"/jobs/{runner.job_id}/review/export-lease",
                           json=export_payload(manager, runner, destination))
    assert response.status_code == 409 and response.json()["error"]["code"] == "STORAGE_SOURCE_IN_USE"
    assert response.headers["cache-control"] == "no-store"
    assert destination.read_bytes() == before
    assert not manager._read_leases and not manager._export_destinations
    good = client.post(f"/jobs/{runner.job_id}/review/export-lease",
                      json=export_payload(manager, runner, tmp_path / "safe-export.wav"))
    assert good.status_code == 200, good.text
    client.delete(f"/jobs/{runner.job_id}/storage/lease/{good.json()['lease_id']}")
    assert not manager._read_leases and not manager._export_destinations
