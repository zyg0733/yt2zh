"""S6 explicit re-registration, no-clobber moves, and preserved request evidence."""
from pathlib import Path
import json
import os
import shutil

import pytest

from yt2zh.schemas import JobOptions
from yt2zh.storage import StorageError, TaskRecoveryStore, RECORD_MARKER
from yt2zh.task_core import TaskManager
from yt2zh.task_repository import TaskRepository, TaskRootOwner


@pytest.fixture
def retired(tmp_path):
    source = tmp_path / "external.wav"
    source.write_bytes(b"original external input")
    core = TaskManager(tmp_path / "jobs")
    runner = core.create(str(source), JobOptions(mock=True))
    runner.status.state = "done"
    runner._save()
    files = {"01_source.wav": b"original source PCM", "03_transcript.json": b"original ASR",
             "04_translation.json": b"saved translation", "unknown/private.bin": b"private unknown"}
    for name, raw in files.items():
        path = runner.job_dir / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(raw)
    event = {"request_key": "1" * 64, "role": "asr", "input_hash": "2" * 64, "config_hash": "3" * 64}
    runner.requests({"phase": "prepared", **event})
    runner.requests({"phase": "sent", "request_key": event["request_key"]})
    runner.requests({"phase": "unknown", "request_key": event["request_key"]})
    files["request_attempts.json"] = (runner.job_dir / "request_attempts.json").read_bytes()
    yield core, runner, source, files
    core.close()


def retire(core, runner, keep_files=False):
    core.delete_record(runner.job_id, keep_files=keep_files)
    return next(row for row in core.repository.recovery_catalog()["records"]
                if row["job_id"] == runner.job_id and row["state"] != "restored")


def assert_files(runner, source, files):
    assert source.read_bytes() == b"original external input"
    assert {name: (runner.job_dir / name).read_bytes() for name in files} == files


@pytest.mark.parametrize("keep_files", [False, True])
def test_restore_explicitly_registers_original_id_and_preserves_all_payload(retired, monkeypatch, keep_files):
    core, runner, source, files = retired
    record = retire(core, runner, keep_files)
    assert record["can_restore"] and record["state"] == "available"
    assert len(record["token"]) == len(record["recovery_id"]) == 64
    monkeypatch.setattr(core, "start", lambda *a, **k: pytest.fail("restore started inference"))
    result = core.restore_record(record["recovery_id"], record["token"])
    assert result == {"schema_version": 1, "recovery_id": record["recovery_id"], "job_id": runner.job_id,
                      "request_token": record["token"], "restored": True, "job_dir": str(runner.job_dir)}
    assert core.jobs[runner.job_id].status.state == "done"
    assert not (runner.job_dir / RECORD_MARKER).exists()
    assert_files(runner, source, files)
    detail = core.repository.recovery_detail(record["recovery_id"])
    assert detail["state"] == "restored" and not detail["can_restore"] and detail["restoration"] == result
    monkeypatch.setattr(core, "backend_factory", lambda *a: pytest.fail("repeat rebuilt adapter"))
    assert core.restore_record(record["recovery_id"], record["token"]) == result


@pytest.mark.parametrize("keep_files", [False, True])
def test_recovery_queries_are_owner_free_and_do_not_create_or_rewrite_files(retired, monkeypatch, keep_files):
    core, runner, _, _ = retired
    row = retire(core, runner, keep_files)
    before = {str(p): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ctime_ns)
              for p in core.jobs_root.parent.rglob("*") if p.is_file() and not p.is_symlink()}
    monkeypatch.setattr(TaskRootOwner, "__init__", lambda *a: pytest.fail("query acquired writer"))
    monkeypatch.setattr(TaskManager, "__init__", lambda *a: pytest.fail("query constructed manager"))
    repository = TaskRepository(core.jobs_root)
    assert repository.recovery_detail(row["recovery_id"])["token"] == row["token"]
    assert repository.recovery_catalog()["space_released_bytes"] == 0
    after = {str(p): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ctime_ns)
             for p in core.jobs_root.parent.rglob("*") if p.is_file() and not p.is_symlink()}
    assert before == after


def test_recovery_query_missing_root_is_empty_and_never_creates_root(tmp_path):
    root = tmp_path / "absent"
    assert TaskRepository(root).recovery_catalog() == {
        "schema_version": 1, "records": [], "size_kind": "logical_bytes", "space_released_bytes": 0}
    assert not root.exists()


@pytest.mark.parametrize("kind", ["empty_directory", "file", "symlink"])
def test_restore_conflict_preserves_both_even_an_empty_directory(retired, kind):
    core, runner, _, files = retired
    row = retire(core, runner)
    recycled = Path(row["recovery_path"])
    if kind == "empty_directory": runner.job_dir.mkdir()
    elif kind == "file": runner.job_dir.write_bytes(b"new owner")
    else: runner.job_dir.symlink_to(recycled, target_is_directory=True)
    with pytest.raises(StorageError) as error:
        core.restore_record(row["recovery_id"], row["token"])
    assert error.value.code == "STORAGE_RESTORE_CONFLICT"
    assert {name: (recycled / name).read_bytes() for name in files} == files
    assert os.path.lexists(runner.job_dir)


def test_native_no_clobber_also_rejects_a_target_created_after_preview(retired, monkeypatch):
    from yt2zh import storage
    core, runner, _, _ = retired
    row = retire(core, runner)
    original = storage._rename_directory_exclusive
    def raced(*args):
        runner.job_dir.mkdir()
        return original(*args)
    monkeypatch.setattr(storage, "_rename_directory_exclusive", raced)
    with pytest.raises(StorageError) as error:
        core.restore_record(row["recovery_id"], row["token"])
    assert error.value.code == "STORAGE_RESTORE_CONFLICT"
    assert runner.job_dir.is_dir() and list(runner.job_dir.iterdir()) == []
    assert Path(row["recovery_path"]).is_dir()


@pytest.mark.parametrize("keep_files", [False, True])
def test_registration_failure_retains_intent_and_explicit_retry_never_moves_twice(retired, monkeypatch, keep_files):
    from yt2zh import storage
    core, runner, source, files = retired
    row = retire(core, runner, keep_files)
    original = core.backend_factory
    moves = []
    rename = storage._rename_directory_exclusive
    def track(*args):
        moves.append(args)
        return rename(*args)
    monkeypatch.setattr(storage, "_rename_directory_exclusive", track)
    monkeypatch.setattr(core, "backend_factory", lambda *a: (_ for _ in ()).throw(RuntimeError("registration failed")))
    with pytest.raises(StorageError) as error:
        core.restore_record(row["recovery_id"], row["token"])
    assert error.value.code == "STORAGE_RECOVERY_UNAVAILABLE"
    assert isinstance(error.value.__cause__, RuntimeError)
    assert "registration failed" not in error.value.message
    pending = core.repository.recovery_detail(row["recovery_id"])
    assert pending["state"] == "available" and pending["can_restore"]
    assert pending["reason"] == "RESTORE_REGISTRATION_PENDING" and pending["restoration"] is None
    assert runner.job_id not in core.jobs
    assert_files(runner, source, files)
    monkeypatch.setattr(core, "backend_factory", original)
    assert core.restore_record(row["recovery_id"], row["token"])["restored"]
    assert len(moves) == (0 if keep_files else 1)


def test_receipt_failure_does_not_confirm_until_explicit_read_reconciled_retry(retired, monkeypatch):
    core, runner, _, _ = retired
    row = retire(core, runner)
    original = TaskRecoveryStore._write_intent
    def fail_receipt(self, record, context, intent):
        if intent.get("receipt"):
            raise OSError("receipt write failed")
        return original(self, record, context, intent)
    monkeypatch.setattr(TaskRecoveryStore, "_write_intent", fail_receipt)
    with pytest.raises(OSError, match="receipt write failed"):
        core.restore_record(row["recovery_id"], row["token"])
    assert runner.job_id in core.jobs
    assert core.repository.recovery_detail(row["recovery_id"])["restoration"] is None
    monkeypatch.setattr(TaskRecoveryStore, "_write_intent", original)
    assert core.restore_record(row["recovery_id"], row["token"])["restored"]


def test_unknown_request_or_other_payload_change_after_failed_registration_blocks_retry(retired, monkeypatch):
    core, runner, _, _ = retired
    row = retire(core, runner)
    original = core.backend_factory
    monkeypatch.setattr(core, "backend_factory", lambda *a: (_ for _ in ()).throw(RuntimeError("registration")))
    with pytest.raises(StorageError) as error: core.restore_record(row["recovery_id"], row["token"])
    assert error.value.code == "STORAGE_RECOVERY_UNAVAILABLE"
    (runner.job_dir / "request_attempts.json").write_text("{}")
    monkeypatch.setattr(core, "backend_factory", original)
    current = core.repository.recovery_detail(row["recovery_id"])
    assert current["state"] == "unavailable" and not current["can_restore"]
    with pytest.raises(StorageError): core.restore_record(row["recovery_id"], row["token"])
    assert runner.job_id not in core.jobs


@pytest.mark.parametrize("busy", ["maintenance", "lease", "pending_reference", "export"])
def test_restore_respects_mutation_and_reference_reservations(retired, busy):
    core, runner, _, _ = retired
    row = retire(core, runner)
    if busy == "maintenance": core._maintenance.add(runner.job_id)
    elif busy == "lease": core._read_leases[runner.job_id] = {"lease"}
    elif busy == "pending_reference": core._pending_references["pending"] = runner.job_dir / "source.wav"
    else: core._export_destinations[("other", "export")] = runner.job_dir / "export.mp4"
    try:
        with pytest.raises(StorageError) as error:
            core.restore_record(row["recovery_id"], row["token"])
        assert error.value.code in {"JOB_BUSY", "STORAGE_SOURCE_IN_USE"}
        assert Path(row["recovery_path"]).is_dir() and not runner.job_dir.exists()
    finally:
        core._maintenance.clear(); core._read_leases.clear(); core._pending_references.clear(); core._export_destinations.clear()


def test_second_writer_restore_cannot_bypass_root_ownership(retired):
    core, _, _, _ = retired
    with pytest.raises(StorageError) as error:
        TaskManager(core.jobs_root)
    assert error.value.code == "JOB_BUSY"


def test_missing_task_is_listed_but_cannot_be_restored(retired):
    core, runner, _, _ = retired
    shutil.rmtree(runner.job_dir)
    core.delete_record(runner.job_id, keep_files=False)
    row = core.repository.recovery_catalog()["records"][0]
    assert row["disposition"] == "already_missing" and not row["can_restore"]
    with pytest.raises(StorageError): core.restore_record(row["recovery_id"], row["token"])


def test_changed_raw_record_invalidates_preview_without_moving(retired):
    core, runner, _, _ = retired
    row = retire(core, runner)
    path = Path(row["recovery_path"]) / "job.json"
    value = json.loads(path.read_text()); value["url"] = "https://example.test/changed"
    path.write_text(json.dumps(value))
    with pytest.raises(StorageError) as error: core.restore_record(row["recovery_id"], row["token"])
    assert error.value.code == "STORAGE_PLAN_CHANGED"
    assert Path(row["recovery_path"]).is_dir() and not runner.job_dir.exists()


def test_prepared_retire_without_moved_task_is_not_a_restore_record(retired, monkeypatch):
    from yt2zh import storage
    core, runner, _, _ = retired
    original = storage.os.rename
    def refuse(*args, **kwargs):
        if args[:2] == (runner.job_id, "task"): raise OSError("move failed")
        return original(*args, **kwargs)
    monkeypatch.setattr(storage.os, "rename", refuse)
    with pytest.raises(StorageError): core.delete_record(runner.job_id, keep_files=False)
    assert core.repository.recovery_catalog()["records"] == []
    assert runner.job_id in core.jobs and runner.job_dir.is_dir()


@pytest.mark.parametrize("target", ["job.json", "metrics.json", "request_attempts.json"])
def test_unsafe_metadata_links_are_never_read_for_restoration(retired, tmp_path, target):
    core, runner, _, _ = retired
    row = retire(core, runner)
    path = Path(row["recovery_path"]) / target
    path.unlink(missing_ok=True)
    outside = tmp_path / "outside.json"; outside.write_bytes(b"do not read")
    path.symlink_to(outside)
    current = core.repository.recovery_detail(row["recovery_id"])
    assert not current["can_restore"]
    with pytest.raises(StorageError): core.restore_record(row["recovery_id"], row["token"])
    assert outside.read_bytes() == b"do not read"


def test_restored_entries_do_not_hide_active_job_after_restart(retired):
    core, runner, _, _ = retired
    row = retire(core, runner)
    core.restore_record(row["recovery_id"], row["token"])
    core.close()
    with TaskManager(core.jobs_root) as restarted:
        assert runner.job_id in restarted.jobs
        assert restarted.repository.read(runner.job_id)["job_id"] == runner.job_id
        assert restarted.repository.recovery_detail(row["recovery_id"])["state"] == "restored"


@pytest.mark.parametrize("node", ["unknown", "request_attempts.json"])
def test_swapped_parent_or_journal_link_is_rejected_before_descriptor_read(retired, monkeypatch, tmp_path, node):
    from yt2zh import storage
    core, runner, _, _ = retired
    row = retire(core, runner)
    task = Path(row["recovery_path"])
    outside = tmp_path / "outside"
    outside.mkdir()
    external = outside / "request_attempts.json"
    external.write_bytes(b"private outside bytes")
    (outside / "private.bin").write_bytes(b"private outside media")
    original_open = storage.os.open
    swapped = []
    def raced(path, flags, *args, **kwargs):
        if path == node and kwargs.get("dir_fd") is not None and not swapped:
            assert flags & os.O_NOFOLLOW
            swapped.append(True)
            old = task / node
            old.rename(task / (node + ".saved"))
            old.symlink_to(outside if node == "unknown" else external, target_is_directory=node == "unknown")
        return original_open(path, flags, *args, **kwargs)
    monkeypatch.setattr(storage.os, "open", raced)
    current = core.repository.recovery_detail(row["recovery_id"])
    assert swapped and not current["can_restore"] and current["state"] == "unavailable"
    assert external.read_bytes() == b"private outside bytes"
    assert (outside / "private.bin").read_bytes() == b"private outside media"
    assert not runner.job_dir.exists()


def test_recycled_destination_descriptor_must_match_owned_root(retired, monkeypatch, tmp_path):
    from yt2zh import storage
    core, runner, _, files = retired
    row = retire(core, runner)
    wrong = tmp_path / "wrong-root"; wrong.mkdir()
    original = storage._recovery_directory
    def wrong_fd(path):
        return original(wrong if path == core.jobs_root else path)
    monkeypatch.setattr(storage, "_recovery_directory", wrong_fd)
    with pytest.raises(StorageError): core.restore_record(row["recovery_id"], row["token"])
    assert list(wrong.iterdir()) == [] and not runner.job_dir.exists()
    assert {name: (Path(row["recovery_path"]) / name).read_bytes() for name in files} == files


@pytest.mark.parametrize("race", ["directory", "marker"])
def test_retained_unlink_binds_the_directory_and_same_fd_marker(retired, monkeypatch, tmp_path, race):
    from yt2zh import storage
    core, runner, _, _ = retired
    row = retire(core, runner, True)
    marker = runner.job_dir / RECORD_MARKER
    original_marker = marker.read_bytes()
    wrong = tmp_path / "replacement-task"; wrong.mkdir()
    (wrong / RECORD_MARKER).write_bytes(b"replacement marker")
    original_lstat, original_directory = Path.lstat, storage._recovery_directory
    armed, triggered = [], []
    def arm(path, *args, **kwargs):
        result = original_lstat(path, *args, **kwargs)
        if path == marker: armed.append(True)
        return result
    def raced(path):
        if path == runner.job_dir and armed and not triggered:
            triggered.append(True)
            if race == "directory": return original_directory(wrong)
            marker.unlink(); marker.write_bytes(b"replacement marker")
        return original_directory(path)
    monkeypatch.setattr(Path, "lstat", arm)
    monkeypatch.setattr(storage, "_recovery_directory", raced)
    with pytest.raises(StorageError): core.restore_record(row["recovery_id"], row["token"])
    assert triggered and (wrong / RECORD_MARKER).read_bytes() == b"replacement marker"
    assert marker.read_bytes() == (b"replacement marker" if race == "marker" else original_marker)


@pytest.mark.parametrize("field", ["url", "options"])
def test_pending_registration_pins_source_and_generation_options(retired, monkeypatch, field):
    core, runner, _, _ = retired
    row = retire(core, runner)
    factory = core.backend_factory
    monkeypatch.setattr(core, "backend_factory", lambda *a: (_ for _ in ()).throw(RuntimeError("first registration")))
    with pytest.raises(StorageError): core.restore_record(row["recovery_id"], row["token"])
    path = runner.job_dir / "job.json"
    data = json.loads(path.read_bytes())
    if field == "url": data["url"] = "https://example.test/new-source"
    else: data["options"]["translation_max_chars"] += 1
    path.write_text(json.dumps(data))
    monkeypatch.setattr(core, "backend_factory", factory)
    detail = core.repository.recovery_detail(row["recovery_id"])
    assert not detail["can_restore"] and detail["restoration"] is None
    with pytest.raises(StorageError): core.restore_record(row["recovery_id"], row["token"])
    assert runner.job_id not in core.jobs


def test_registration_never_writes_a_replacement_public_directory(retired, monkeypatch, tmp_path):
    core, runner, _, files = retired
    row = retire(core, runner)
    original_factory = core.backend_factory
    saved = tmp_path / "original-task"
    replacement = {}
    def replace_while_building(options):
        runner.job_dir.rename(saved)
        runner.job_dir.mkdir()
        raw = (saved / "job.json").read_bytes()
        (runner.job_dir / "job.json").write_bytes(raw)
        (runner.job_dir / "metrics.json").write_bytes(b"replacement metadata must survive")
        replacement.update({name: (runner.job_dir / name).read_bytes() for name in ("job.json", "metrics.json")})
        return original_factory(options)
    monkeypatch.setattr(core, "backend_factory", replace_while_building)
    with pytest.raises(StorageError): core.restore_record(row["recovery_id"], row["token"])
    assert {name: (runner.job_dir / name).read_bytes() for name in replacement} == replacement
    assert {name: (saved / name).read_bytes() for name in files} == files
    assert runner.job_id not in core.jobs and runner.job_id in core._deleted


def test_final_identity_failure_drops_runner_and_keeps_deleted_bookkeeping(retired, monkeypatch, tmp_path):
    core, runner, _, _ = retired
    row = retire(core, runner)
    original = TaskRecoveryStore.finish_restore
    saved = tmp_path / "restored-original"
    def replace_after_receipt(self, *args):
        result = original(self, *args)
        runner.job_dir.rename(saved)
        runner.job_dir.mkdir()
        shutil.copyfile(saved / "job.json", runner.job_dir / "job.json")
        return result
    monkeypatch.setattr(TaskRecoveryStore, "finish_restore", replace_after_receipt)
    with pytest.raises(StorageError): core.restore_record(row["recovery_id"], row["token"])
    assert runner.job_id not in core.jobs and runner.job_id in core._deleted
    assert core.repository.recovery_detail(row["recovery_id"])["state"] == "unavailable"


def test_standard_interrupted_job_and_metrics_normalize_only_through_private_copies(retired):
    core, runner, source, files = retired
    row = retire(core, runner)
    folder = Path(row["recovery_path"])
    data = json.loads((folder / "job.json").read_bytes())
    data.update(state="queued", current_stage="transcribe")
    data["stages"]["transcribe"] = "running"
    (folder / "job.json").write_text(json.dumps(data))
    (folder / "metrics.json").write_text(json.dumps({"schema_version": 1, "attempt_id": "original",
        "stages": {"transcribe": {"state": "running", "queue_seconds": 1, "execution_seconds": 2}}}))
    row = core.repository.recovery_detail(row["recovery_id"])
    core.restore_record(row["recovery_id"], row["token"])
    restored = core.jobs[runner.job_id]
    assert restored.status.state == "failed" and restored.status.stages["transcribe"] == "pending"
    assert json.loads((runner.job_dir / "job.json").read_bytes())["state"] == "failed"
    assert json.loads((runner.job_dir / "metrics.json").read_bytes())["stages"]["transcribe"]["state"] == "interrupted"
    assert restored.job_dir == restored.telemetry.job_dir == runner.job_dir
    assert restored.requests.path == runner.job_dir / "request_attempts.json"
    assert_files(runner, source, files)


@pytest.mark.parametrize("title", ["bad\nline", "bad\x7f", "bad\x85", "x" * 2001])
def test_recovery_catalog_omits_unrenderable_title_without_editing_record(retired, title):
    core, runner, _, _ = retired
    runner.status.title = title
    runner._save()
    row = retire(core, runner)
    assert row["title"] is None and row["can_restore"]
    assert json.loads((Path(row["recovery_path"]) / "job.json").read_bytes())["title"] == title
