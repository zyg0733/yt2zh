"""Persistent pre-dubbing consent; synthetic local media, no provider traffic."""
from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from yt2zh import review
from yt2zh.backends.base import Backends
from yt2zh.backends.mock import MockASRBackend, MockTranslateBackend, MockTTSBackend
from yt2zh.job import JobRunner
from yt2zh.schemas import JobOptions, PreDubbingReviewCheckpoint
from yt2zh.server import create_app
from yt2zh.storage import StorageError
from yt2zh.task_core import TaskManager
from yt2zh.task_repository import TaskRepository

from conftest import make_test_wav


class CountTTS(MockTTSBackend):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def synthesize(self, *args, **kwargs):
        self.calls += 1
        return super().synthesize(*args, **kwargs)


def setup_waiting(tmp_path):
    source = make_test_wav(tmp_path / "source.wav", seconds=8)
    tts = CountTTS()
    backends = Backends(asr=MockASRBackend(), translator=MockTranslateBackend(), tts=tts)
    manager = TaskManager(tmp_path / "jobs", backend_factory=lambda _: backends)
    runner = manager.create(str(source), JobOptions(mock=True, output="m4a", review_before_tts=True))
    assert manager.run_sync(runner, str(source)).state == "awaiting_review"
    return manager, runner, tts


def test_translation_checkpoint_persists_before_any_tts_and_ordinary_resume_stays_waiting(tmp_path):
    manager, runner, tts = setup_waiting(tmp_path)
    try:
        assert tts.calls == 0
        record = json.loads(runner.status_path.read_text())
        assert record["current_stage"] is None
        assert record["stages"]["translate"] == "done"
        assert record["stages"]["synthesize"] == "pending"
        assert record["review_checkpoint"]["approved"] is False
        assert not (runner.job_dir / "05_synthesis.json").exists()
        manager.run_sync(runner, runner.status.url)
        assert tts.calls == 0
        assert runner.status.state == "awaiting_review"
        assert manager.snapshot_events(runner.job_id)[0]["state"] == "awaiting_review"
    finally:
        manager.close()


def test_checkpoint_get_does_not_acquire_owner_create_backend_or_write(tmp_path, monkeypatch):
    manager, runner, tts = setup_waiting(tmp_path)
    job_id, folder = runner.job_id, runner.job_dir
    manager.close()
    before = {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    monkeypatch.setattr(JobRunner, "from_existing", lambda *a, **k: pytest.fail("query made runner"))
    from yt2zh import task_core
    monkeypatch.setattr(task_core, "build_backends", lambda *a, **k: pytest.fail("query made backend"))
    report = TaskRepository(folder.parent).review_checkpoint(job_id)
    assert report["can_continue"] and not report["approved"]
    assert report["revision"] == review.revision(folder)
    assert before == {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    assert tts.calls == 0


def test_restart_preserves_checkpoint_without_starting_any_tts(tmp_path):
    manager, runner, tts = setup_waiting(tmp_path)
    job_id, root = runner.job_id, manager.jobs_root
    before = runner.status_path.read_bytes()
    manager.close()
    with TaskManager(root, backend_factory=lambda _: runner.backends) as restored:
        assert restored.get(job_id).status.state == "awaiting_review"
        assert restored.get(job_id).status_path.read_bytes() == before
        assert restored.review_checkpoint(job_id)["approved"] is False
        assert tts.calls == 0


def test_restart_after_approval_before_dispatch_requires_new_explicit_confirmation(tmp_path, monkeypatch):
    manager, runner, tts = setup_waiting(tmp_path)
    job_id, root = runner.job_id, manager.jobs_root
    revision = manager.review_checkpoint(job_id)["revision"]
    starts = []
    # Precisely reproduce a crash after approved job.json was saved but before
    # start() durably reserves queued or creates a worker.
    monkeypatch.setattr(manager, "start", lambda *a, **k: starts.append(a))
    assert manager.confirm_review_checkpoint(job_id, revision, True)["approved"]
    assert manager.confirm_review_checkpoint(job_id, revision, True)["approved"]
    assert len(starts) == 1
    assert runner.status.state == "awaiting_review"
    assert json.loads(runner.status_path.read_text())["review_checkpoint"]["approved"]
    manager.close()

    with TaskManager(root, backend_factory=lambda _: runner.backends) as restored:
        recovered = restored.get(job_id)
        checkpoint = restored.review_checkpoint(job_id)
        assert checkpoint["revision"] == revision
        assert checkpoint["can_continue"] and not checkpoint["approved"]
        assert recovered.status.state == "awaiting_review" and not restored.is_active(job_id)
        assert not json.loads(recovered.status_path.read_text())["review_checkpoint"]["approved"]
        assert tts.calls == 0
        # Restoration and ordinary resume cannot act as approval.
        assert restored.run_sync(recovered, recovered.status.url).state == "awaiting_review"
        assert tts.calls == 0
        assert not restored.review_checkpoint(job_id)["approved"]
        # The same revision can now be explicitly confirmed and dispatched.
        restored.confirm_review_checkpoint(job_id, revision, True, synchronous=True)
        assert recovered.status.state == "done" and tts.calls > 0
        completed_calls = tts.calls
        restored.confirm_review_checkpoint(job_id, revision, True, synchronous=True)
        assert tts.calls == completed_calls


def test_save_updates_pending_revision_and_old_confirmation_fails_without_tts(tmp_path):
    manager, runner, tts = setup_waiting(tmp_path)
    try:
        old = manager.get_review(runner.job_id)
        edits = [{"id": s["id"], "text_zh": s["text_zh"] + "。"} for s in old["segments"]]
        saved = manager.save_review(runner.job_id, old["revision"], edits)
        assert runner.status.review_checkpoint.revision == saved["revision"]
        assert runner.status.review_checkpoint.approved is False
        assert tts.calls == 0
        with pytest.raises(review.ReviewError) as error:
            manager.confirm_review_checkpoint(runner.job_id, old["revision"], True, synchronous=True)
        assert error.value.code == "REVIEW_CONFLICT"
        assert tts.calls == 0
        assert runner.status.state == "awaiting_review"
    finally:
        manager.close()


@pytest.mark.parametrize("confirmation", [False, None, 0, 1, "true"])
def test_core_requires_exact_true_before_approval(tmp_path, confirmation):
    manager, runner, tts = setup_waiting(tmp_path)
    try:
        rev = manager.review_checkpoint(runner.job_id)["revision"]
        with pytest.raises(review.ReviewError):
            manager.confirm_review_checkpoint(runner.job_id, rev, confirmation)
        assert tts.calls == 0
        assert manager.review_checkpoint(runner.job_id)["approved"] is False
    finally:
        manager.close()


def test_playback_lease_blocks_confirm_but_waiting_task_can_cancel(tmp_path):
    manager, runner, tts = setup_waiting(tmp_path)
    try:
        lease = manager.acquire_read_lease(runner.job_id)
        rev = manager.review_checkpoint(runner.job_id)["revision"]
        with pytest.raises(StorageError) as error:
            manager.confirm_review_checkpoint(runner.job_id, rev, True)
        assert error.value.code == "JOB_BUSY"
        assert tts.calls == 0
        assert manager.cancel(runner.job_id).state == "canceled"
        manager.release_read_lease(runner.job_id, lease["lease_id"])
    finally:
        manager.close()


def test_waiting_checkpoint_can_read_review_and_play_source_but_never_export(tmp_path):
    manager, runner, tts = setup_waiting(tmp_path)
    try:
        document = manager.get_review(runner.job_id)
        assert document["segments"]
        assert document["result"]["latest_exportable"] is False
        request_id = str(uuid.uuid4())
        media = manager.open_media(runner.job_id, request_id)
        assert media["source_audio"] is not None
        assert media["result_current"] is False
        manager.close_media_session(runner.job_id, request_id)
        with pytest.raises(review.ReviewError) as error:
            manager.export_review(runner.job_id, document["revision"], "0" * 64)
        assert error.value.code == "REVIEW_RESULT_NOT_CURRENT"
        assert not manager._read_leases.get(runner.job_id)
        assert tts.calls == 0
    finally:
        manager.close()


def test_waiting_job_can_be_recycled_without_inference(tmp_path):
    manager, runner, tts = setup_waiting(tmp_path)
    try:
        response = manager.delete_record(runner.job_id, keep_files=False)
        assert response["disposition"] == "recycled"
        assert tts.calls == 0
    finally:
        manager.close()


def test_approval_is_bound_to_revision_and_duplicate_does_not_start_again(tmp_path, monkeypatch):
    manager, runner, tts = setup_waiting(tmp_path)
    starts = []
    monkeypatch.setattr(manager, "start", lambda *a, **k: starts.append(a))
    try:
        revision = manager.review_checkpoint(runner.job_id)["revision"]
        assert manager.confirm_review_checkpoint(runner.job_id, revision, True)["approved"]
        assert manager.confirm_review_checkpoint(runner.job_id, revision, True)["approved"]
        assert len(starts) == 1
        assert tts.calls == 0
        old = manager.get_review(runner.job_id)
        edits = [{"id": s["id"], "text_zh": s["text_zh"] + "。"} for s in old["segments"]]
        manager.save_review(runner.job_id, old["revision"], edits)
        assert not manager.review_checkpoint(runner.job_id)["approved"]
    finally:
        manager.close()


def test_definitely_failed_worker_start_leaves_checkpoint_unapproved_for_explicit_retry(tmp_path, monkeypatch):
    manager, runner, tts = setup_waiting(tmp_path)
    try:
        revision = manager.review_checkpoint(runner.job_id)["revision"]
        monkeypatch.setattr(manager, "start", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no owned worker started")))
        with pytest.raises(RuntimeError, match="no owned worker"):
            manager.confirm_review_checkpoint(runner.job_id, revision, True)
        assert runner.status.state == "awaiting_review"
        assert manager.review_checkpoint(runner.job_id)["approved"] is False
        assert tts.calls == 0
    finally:
        manager.close()


def test_checkpoint_schedule_flag_does_not_invalidate_generation(tmp_path):
    from yt2zh.generation_identity import generation_fingerprint, GENERATION_STAGES
    job = tmp_path / "job"
    job.mkdir()
    before = JobOptions(mock=True)
    after = before.model_copy(update={"review_before_tts": True})
    for stage in GENERATION_STAGES:
        assert generation_fingerprint(job, stage, before) == generation_fingerprint(job, stage, after)


def test_http_checkpoint_strict_body_read_only_get_and_stale_revision(tmp_path):
    make_test_wav(tmp_path / "source.wav", seconds=8)
    tts = CountTTS()
    app = create_app(jobs_root=tmp_path / "http-jobs", token="test-token")
    core = app.state.manager
    core.backend_factory = lambda _: Backends(asr=MockASRBackend(), translator=MockTranslateBackend(), tts=tts)
    owner = core.create(str(tmp_path / "source.wav"), JobOptions(mock=True, output="m4a", review_before_tts=True))
    core.run_sync(owner, owner.status.url)
    try:
        with TestClient(app) as client:
            client.headers["X-YT2ZH-Token"] = "test-token"
            before = owner.status_path.read_bytes()
            response = client.get(f"/jobs/{owner.job_id}/review-checkpoint")
            assert response.status_code == 200
            assert response.json()["can_continue"] is True
            assert client.get(f"/jobs/{owner.job_id}/review").status_code == 200
            assert client.get(f"/jobs/{owner.job_id}/artifacts/translate").status_code == 200
            assert client.get(f"/jobs/{owner.job_id}/storage").status_code == 200
            assert owner.status_path.read_bytes() == before
            revision = response.json()["revision"]
            for body in ({"base_revision": revision, "confirmed": False},
                         {"base_revision": revision, "confirmed": "true"},
                         {"base_revision": revision, "confirmed": True, "extra": 1}):
                assert client.post(f"/jobs/{owner.job_id}/review-checkpoint", json=body).status_code == 422
            conflict = client.post(f"/jobs/{owner.job_id}/review-checkpoint", json={"base_revision": "0" * 64, "confirmed": True})
            assert conflict.status_code == 409
            assert conflict.json()["error"]["code"] == "REVIEW_CONFLICT"
            events = client.get(f"/jobs/{owner.job_id}/events")
            assert events.status_code == 200 and "awaiting_review" in events.text
            assert tts.calls == 0
    finally:
        core.close()


def test_http_continue_repeated_while_worker_active_never_submits_second_synthesis(tmp_path):
    source = make_test_wav(tmp_path / "source.wav", seconds=8)
    entered, release = threading.Event(), threading.Event()
    class BlockingTTS(CountTTS):
        def synthesize(self, *args, **kwargs):
            entered.set()
            assert release.wait(5), "test did not release owned TTS worker"
            return super().synthesize(*args, **kwargs)
    tts = BlockingTTS()
    app = create_app(jobs_root=tmp_path / "jobs", token="test-token")
    core = app.state.manager
    core.backend_factory = lambda _: Backends(asr=MockASRBackend(), translator=MockTranslateBackend(), tts=tts)
    owner = core.create(str(source), JobOptions(mock=True, output="m4a", review_before_tts=True))
    core.run_sync(owner, str(source))
    try:
        with TestClient(app) as client:
            client.headers["X-YT2ZH-Token"] = "test-token"
            revision = client.get(f"/jobs/{owner.job_id}/review-checkpoint").json()["revision"]
            body = {"base_revision": revision, "confirmed": True}
            accepted = client.post(f"/jobs/{owner.job_id}/review-checkpoint", json=body)
            assert accepted.status_code == 200
            assert accepted.json()["job_id"] == owner.job_id
            assert accepted.json()["stages"]["translate"] == "done"
            assert accepted.json()["review_checkpoint"]["approved"] is True
            assert entered.wait(3)
            first_worker = core.threads[owner.job_id]
            repeated = client.post(f"/jobs/{owner.job_id}/review-checkpoint", json=body)
            assert repeated.status_code == 200
            assert repeated.json()["job_id"] == owner.job_id
            assert repeated.json()["stages"]["translate"] == "done"
            assert repeated.json()["review_checkpoint"]["approved"] is True
            assert core.threads[owner.job_id] is first_worker
            release.set()
            first_worker.join(5)
            assert not first_worker.is_alive()
            assert owner.status.state == "done", owner.status.error
    finally:
        release.set()
        if owner.job_id in core.threads:
            core.threads[owner.job_id].join(5)
        core.close()


def test_approved_current_revision_continues_normal_pipeline(tmp_path):
    manager, runner, tts = setup_waiting(tmp_path)
    try:
        revision = manager.review_checkpoint(runner.job_id)["revision"]
        manager.confirm_review_checkpoint(runner.job_id, revision, True, synchronous=True)
        assert tts.calls > 0
        assert runner.status.state == "done", runner.status.error
        assert manager.review_checkpoint(runner.job_id)["approved"] is True
        assert manager.review_checkpoint(runner.job_id)["can_continue"] is False
    finally:
        manager.close()


def make_old_synthesis(runner):
    (runner.job_dir / "05_audio").mkdir()
    values = {"05_synthesis.json": b'{"original":"old05"}',
              "05_audio/seg_0001.wav": b"original complete audio bytes",
              "05_audio/seg_0001.quality.json": b'{"quality":"old"}',
              "05_voice_ref.json": b'{"reference":"old"}',
              "05_ref.wav": b"original reference bytes",
              "04_translation.json": b'{"current":"new saved revision"}',
              review.RECEIPTS: b'{"schema":1,"stages":{}}'}
    for name, data in values.items():
        (runner.job_dir / name).write_bytes(data)
    return values


def test_old05_bytes_backed_up_once_before_invalidation_without_touching_new_objects(tmp_path):
    runner = JobRunner("synthetic", JobOptions(mock=True),
                       Backends(asr=MockASRBackend(), translator=MockTranslateBackend(), tts=CountTTS()),
                       tmp_path / "jobs")
    values = make_old_synthesis(runner)
    objects = runner.job_dir / "05_tts_objects"
    objects.mkdir()
    (objects / "immutable-object.wav").write_bytes(b"new rule object")
    runner._snapshot_synthesis_previous()
    runner._snapshot_synthesis_previous()
    backups = list((runner.job_dir / "05_previous").iterdir())
    assert len(backups) == 1
    manifest = json.loads((backups[0] / "manifest.json").read_text())
    assert manifest["translation_scope"] == "current_at_invalidation_not_certified_old_tts_source"
    runner._invalidate_from("synthesize")
    assert (objects / "immutable-object.wav").read_bytes() == b"new rule object"
    for name, data in values.items():
        assert (backups[0] / name).read_bytes() == data
    assert not (runner.job_dir / "05_audio/seg_0001.wav").exists()
    assert not (runner.job_dir / "05_synthesis.json").exists()


def test_backup_copy_failure_leaves_old_synthesis_and_receipt_untouched(tmp_path, monkeypatch):
    runner = JobRunner("synthetic", JobOptions(mock=True),
                       Backends(asr=MockASRBackend(), translator=MockTranslateBackend(), tts=CountTTS()),
                       tmp_path / "jobs")
    values = make_old_synthesis(runner)
    from yt2zh import job
    monkeypatch.setattr(job.shutil, "copyfile", lambda *a, **k: (_ for _ in ()).throw(OSError("synthetic backup failure")))
    with pytest.raises(OSError):
        runner._invalidate_from("synthesize")
    for name, data in values.items():
        assert (runner.job_dir / name).read_bytes() == data


def test_invalid_existing_backup_blocks_before_old_audio_is_deleted(tmp_path):
    runner = JobRunner("synthetic", JobOptions(mock=True),
                       Backends(asr=MockASRBackend(), translator=MockTranslateBackend(), tts=CountTTS()),
                       tmp_path / "jobs")
    values = make_old_synthesis(runner)
    runner._snapshot_synthesis_previous()
    backup = next((runner.job_dir / "05_previous").iterdir())
    (backup / "05_audio/seg_0001.wav").write_bytes(b"corruption")
    with pytest.raises(review.ReviewError) as error:
        runner._invalidate_from("synthesize")
    assert error.value.code == "REVIEW_BACKUP_INVALID"
    for name, data in values.items():
        assert (runner.job_dir / name).read_bytes() == data


def test_cli_run_waits_query_is_pure_and_explicit_revision_continue_finishes(tmp_path, capsys):
    from yt2zh.cli import main
    source = make_test_wav(tmp_path / "source.wav", seconds=8)
    root = tmp_path / "jobs"
    code = main(["run", str(source), "--mock", "--output", "m4a", "--review-before-tts", "--out", str(root)])
    assert code == 4
    waiting = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert waiting["job_state"] == "awaiting_review"
    job_id = waiting["job"]["job_id"]
    before = (root / job_id / "job.json").read_bytes()
    assert main(["review", "checkpoint", job_id, "--out", str(root)]) == 0
    report = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert report["can_continue"] and not report["approved"]
    assert (root / job_id / "job.json").read_bytes() == before
    assert main(["review", "continue", job_id, "--revision", report["revision"], "--confirm", "--out", str(root)]) in (0, 4)
    done = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert done["job_state"] == "done"


def test_cli_missing_confirmation_never_acquires_manager_or_changes_waiting_record(tmp_path, monkeypatch, capsys):
    manager, runner, _ = setup_waiting(tmp_path)
    folder, job_id = runner.job_dir, runner.job_id
    manager.close()
    from yt2zh.cli import main
    from yt2zh import cli_commands
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a, **k: pytest.fail("invalid CLI constructed manager"))
    before = (folder / "job.json").read_bytes()
    assert main(["review", "continue", job_id, "--revision", review.revision(folder), "--out", str(folder.parent)]) == 2
    assert (folder / "job.json").read_bytes() == before
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["error"]["code"] == "CONFIG_INVALID"


def test_source_tail_cas_binds_raw_snapshot_not_unserialized_schedule_defaults(tmp_path, monkeypatch):
    from test_transcription_recovery import setup_job
    from yt2zh.backends.mock import mock_backends
    with TaskManager(tmp_path / "jobs", backend_factory=lambda _: mock_backends()) as core:
        runner, _, _ = setup_job(core)
        record = json.loads(runner.status_path.read_text())
        record["options"].pop("review_before_tts")
        runner.status_path.write_text(json.dumps(record))
        before = {p.name: p.read_bytes() for p in (runner.job_dir / "03_asr_cache").iterdir()}
        diagnostic = core.transcription_diagnostic(runner.job_id)
        assert diagnostic["recoverable_tail"]
        starts = []
        monkeypatch.setattr(core, "start", lambda *a, **k: starts.append((a, k)))
        core.confirm_source_audio_tail(runner.job_id, diagnostic["diagnostic_token"], True)
        assert len(starts) == 1
        assert starts[0][1]["retry_unknown_requests"] is False
        assert before == {p.name: p.read_bytes() for p in (runner.job_dir / "03_asr_cache").iterdir()}
