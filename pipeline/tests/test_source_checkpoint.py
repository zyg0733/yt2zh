"""Source consent through real core/adapters with explicit local mock providers."""
from __future__ import annotations

import json
import threading
import uuid

import pytest
from fastapi.testclient import TestClient

from conftest import make_test_wav
from yt2zh import review
from yt2zh.backends.base import Backends
from yt2zh.backends.mock import MockASRBackend, MockTranslateBackend, MockTTSBackend
from yt2zh.job import JobRunner
from yt2zh.schemas import JobOptions
from yt2zh.storage import StorageError
from yt2zh.task_core import TaskManager
from yt2zh.task_repository import TaskRepository


class CountingTranslator(MockTranslateBackend):
    def __init__(self):
        self.calls = 0

    def translate(self, *args, **kwargs):
        self.calls += 1
        return super().translate(*args, **kwargs)


class CountingTTS(MockTTSBackend):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def synthesize(self, *args, **kwargs):
        self.calls += 1
        return super().synthesize(*args, **kwargs)


def setup_waiting(tmp_path, *, imported=False, subtitle_only=False, target=False, manager=None):
    source = make_test_wav(tmp_path / "source.wav", seconds=8)
    subtitle = tmp_path / "source.srt"
    if imported or subtitle_only:
        subtitle.write_text("1\n00:00:00,000 --> 00:00:03,000\nHello world.\n\n2\n00:00:03,000 --> 00:00:08,000\nPlease check the source.\n")
    translator, tts = CountingTranslator(), CountingTTS()
    backends = Backends(asr=MockASRBackend(), translator=translator, tts=tts)
    manager = manager or TaskManager(tmp_path / "jobs", backend_factory=lambda _: backends)
    manager.backend_factory = lambda _: backends
    options = JobOptions(mock=True, output="srt" if subtitle_only else "m4a",
                         subtitle_input_path=str(subtitle) if imported or subtitle_only else None,
                         review_before_translate=True, review_before_tts=target)
    runner = manager.create(str(subtitle if subtitle_only else source), options)
    assert manager.run_sync(runner, runner.status.url).state == "awaiting_review", runner.status.error
    return manager, runner, translator, tts


def assert_waiting(manager, runner, translator, tts):
    assert runner.status.state == "awaiting_review"
    assert runner.status.review_checkpoint_kind == "source"
    assert translator.calls == tts.calls == 0
    assert runner.status.stages["transcribe"] == "done"
    assert runner.status.stages["translate"] == "pending"
    assert not (runner.job_dir / "04_translation.json").exists()
    report = manager.source_review_checkpoint(runner.job_id)
    assert report["available"] and report["can_continue"] and not report["approved"]
    assert report["source_revision_number"] == 0
    return report


@pytest.mark.parametrize("imported,subtitle_only", [(False, False), (True, False), (True, True)])
def test_source_checkpoint_stops_before_translation_and_speech(tmp_path, imported, subtitle_only):
    manager, runner, translator, tts = setup_waiting(tmp_path, imported=imported, subtitle_only=subtitle_only)
    try:
        report = assert_waiting(manager, runner, translator, tts)
        assert manager.snapshot_events(runner.job_id)[0]["review_checkpoint_kind"] == "source"
        manager.confirm_source_review_checkpoint(runner.job_id, report["token"], True, synchronous=True)
        assert runner.status.state == "done", runner.status.error
        assert translator.calls > 0
        assert tts.calls == 0 if subtitle_only else tts.calls > 0
        assert manager.source_review_checkpoint(runner.job_id)["approved"]
        calls = (translator.calls, tts.calls)
        manager.confirm_source_review_checkpoint(runner.job_id, report["token"], True, synchronous=True)
        assert calls == (translator.calls, tts.calls)
    finally:
        manager.close()


def test_read_only_repository_source_and_checkpoint_do_not_recover_write_or_acquire_owner(tmp_path, monkeypatch):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    root, folder, job_id = manager.jobs_root, runner.job_dir, runner.job_id
    manager.close()
    before = {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    monkeypatch.setattr(JobRunner, "from_existing", lambda *a, **k: pytest.fail("query constructed runner"))
    from yt2zh import task_core
    monkeypatch.setattr(task_core, "TaskRootOwner", lambda *a: pytest.fail("query acquired owner"))
    monkeypatch.setattr(task_core, "build_backends", lambda *a: pytest.fail("query constructed backend"))
    assert TaskRepository(root).source_review_checkpoint(job_id)["can_continue"]
    assert before == {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    assert translator.calls == tts.calls == 0


def test_restart_and_resume_remain_at_source_checkpoint(tmp_path):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    root, job_id, backends = manager.jobs_root, runner.job_id, runner.backends
    before = runner.status_path.read_bytes()
    manager.close()
    with TaskManager(root, backend_factory=lambda _: backends) as restored:
        recovered = restored.get(job_id)
        assert recovered.status_path.read_bytes() == before
        restored.run_sync(recovered, recovered.status.url)
        assert_waiting(restored, recovered, translator, tts)


@pytest.mark.parametrize("stage", [None, "translate", "synthesize", "align", "mux"])
def test_resume_and_later_rerun_cannot_approve_source(tmp_path, stage):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    try:
        manager.run_sync(runner, runner.status.url, stage)
        assert_waiting(manager, runner, translator, tts)
    finally:
        manager.close()


def test_existing_current_translation_cannot_skip_new_source_consent(tmp_path):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    try:
        report = manager.source_review_checkpoint(runner.job_id)
        manager.confirm_source_review_checkpoint(runner.job_id, report["token"], True, synchronous=True)
        counts = (translator.calls, tts.calls)
        runner.status.source_review_checkpoint = None
        runner._save()
        manager.run_sync(runner, runner.status.url)
        assert runner.status.state == "awaiting_review" and runner.status.review_checkpoint_kind == "source"
        assert counts == (translator.calls, tts.calls)
    finally:
        manager.close()


def test_source_edit_invalidates_old_token_without_translating(tmp_path):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    try:
        old = manager.source_review_checkpoint(runner.job_id)
        source = manager.get_source_review(runner.job_id)
        saved = manager.save_source_review(runner.job_id, source["revision"], None,
                   [{"id": row["id"], "text": row["text"] + " corrected"} for row in source["segments"]])
        report = manager.source_review_checkpoint(runner.job_id)
        assert report["token"] != old["token"] and report["source_revision"] == saved["revision"]
        assert runner.status.source_review_checkpoint.token == report["token"]
        with pytest.raises(review.ReviewError, match="变化"):
            manager.confirm_source_review_checkpoint(runner.job_id, old["token"], True)
        assert translator.calls == tts.calls == 0
    finally:
        manager.close()


def test_noop_source_save_does_not_write_or_reset_pending_consent(tmp_path, monkeypatch):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    try:
        source = manager.get_source_review(runner.job_id)
        before = {str(p.relative_to(runner.job_dir)): p.read_bytes() for p in runner.job_dir.rglob("*") if p.is_file()}
        monkeypatch.setattr(runner, "_save", lambda: pytest.fail("noop source save wrote status"))
        manager.save_source_review(runner.job_id, source["revision"], None,
                                   [{"id": row["id"], "text": row["text"]} for row in source["segments"]])
        assert before == {str(p.relative_to(runner.job_dir)): p.read_bytes() for p in runner.job_dir.rglob("*") if p.is_file()}
        assert translator.calls == tts.calls == 0
    finally:
        manager.close()


@pytest.mark.parametrize("field,value,changed", [("manual_glossary", [{"en": "world", "zh": "世界"}], True),
                                                ("translation_max_chars", 30, True),
                                                ("review_before_tts", True, False),
                                                ("review_before_translate", True, False)])
def test_token_binds_terms_and_translation_config_not_schedule(tmp_path, field, value, changed):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    try:
        old = manager.source_review_checkpoint(runner.job_id)
        options = JobOptions.model_validate({**runner.options.model_dump(), field: value})
        manager._commit_options(runner, options, runner.backends)
        current = manager.source_review_checkpoint(runner.job_id)
        assert (old["token"] != current["token"]) == changed
        if changed:
            with pytest.raises(review.ReviewError):
                manager.confirm_source_review_checkpoint(runner.job_id, old["token"], True)
        assert translator.calls == tts.calls == 0
    finally:
        manager.close()


def test_glossary_edit_uses_existing_cas_without_translation_and_invalidates_consent(tmp_path):
    from yt2zh.glossary_library import GlossaryLibrary
    manager, runner, translator, tts = setup_waiting(tmp_path)
    try:
        old = manager.source_review_checkpoint(runner.job_id)
        library = GlossaryLibrary(manager.jobs_root)
        snapshot = library.get()
        snapshot = library.save(snapshot["revision"], [{"en": "world", "zh": "世界"}], [])
        task = manager.get_task_glossary(runner.job_id)
        manager.apply_task_glossary(runner.job_id, expected_token=task["token"],
                                   library_revision=snapshot["revision"], entries=[{"en": "world", "zh": "世界"}])
        assert manager.source_review_checkpoint(runner.job_id)["token"] != old["token"]
        assert translator.calls == tts.calls == 0
    finally:
        manager.close()


@pytest.mark.parametrize("field,value,changed", [("name", "Renamed local text", False),
                                                ("credential_env", "S2_TEST_UNUSED_KEY", False),
                                                ("model_id", "changed-translation-model", True)])
def test_token_role_configuration_excludes_credentials_and_labels(tmp_path, field, value, changed):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    try:
        before = manager.source_review_checkpoint(runner.job_id)
        if field == "model_id": setattr(runner.options.services.roles["translate"], field, value)
        else: setattr(runner.options.services.profile("translate"), field, value)
        runner._save()
        assert (before["token"] != manager.source_review_checkpoint(runner.job_id)["token"]) == changed
        assert translator.calls == tts.calls == 0
    finally:
        manager.close()


def test_source_schedule_flag_does_not_change_any_generation_fingerprint(tmp_path):
    from yt2zh.generation_identity import GENERATION_STAGES, generation_fingerprint
    options = JobOptions(mock=True)
    changed = options.model_copy(update={"review_before_translate": True})
    for stage in GENERATION_STAGES:
        assert generation_fingerprint(tmp_path, stage, options) == generation_fingerprint(tmp_path, stage, changed)


@pytest.mark.parametrize("confirmation", [False, None, 0, 1, "true"])
def test_confirmation_requires_exact_true(tmp_path, confirmation):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    try:
        with pytest.raises(review.ReviewError):
            manager.confirm_source_review_checkpoint(runner.job_id, manager.source_review_checkpoint(runner.job_id)["token"], confirmation)
        assert translator.calls == tts.calls == 0
    finally:
        manager.close()


def test_media_lease_blocks_confirm_and_source_save_then_release_allows_confirm(tmp_path):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    try:
        token = manager.source_review_checkpoint(runner.job_id)["token"]
        request = str(uuid.uuid4())
        media = manager.open_media(runner.job_id, request)
        assert media["revision"] is None and media["source_audio"]
        source = manager.get_source_review(runner.job_id)
        with pytest.raises(StorageError):
            manager.confirm_source_review_checkpoint(runner.job_id, token, True)
        with pytest.raises(StorageError):
            manager.save_source_review(runner.job_id, source["revision"], None,
                                       [{"id": row["id"], "text": row["text"]} for row in source["segments"]])
        assert translator.calls == tts.calls == 0
        manager.close_media_session(runner.job_id, request)
        manager.confirm_source_review_checkpoint(runner.job_id, token, True, synchronous=True)
        assert runner.status.state == "done"
    finally:
        manager.close()


def test_source_and_target_checkpoints_are_sequential_and_source_consent_survives_restart(tmp_path):
    manager, runner, translator, tts = setup_waiting(tmp_path, target=True)
    token = manager.source_review_checkpoint(runner.job_id)["token"]
    manager.confirm_source_review_checkpoint(runner.job_id, token, True, synchronous=True)
    assert runner.status.state == "awaiting_review" and runner.status.review_checkpoint_kind == "translation"
    assert translator.calls > 0 and tts.calls == 0
    assert manager.source_review_checkpoint(runner.job_id)["approved"]
    assert not manager.source_review_checkpoint(runner.job_id)["can_continue"]
    root, job_id, backends = manager.jobs_root, runner.job_id, runner.backends
    manager.close()
    with TaskManager(root, backend_factory=lambda _: backends) as restored:
        assert restored.source_review_checkpoint(job_id)["approved"]
        checkpoint = restored.review_checkpoint(job_id)
        assert checkpoint["can_continue"] and not checkpoint["approved"]
        restored.confirm_review_checkpoint(job_id, checkpoint["revision"], True, synchronous=True)
        assert restored.get(job_id).status.state == "done" and tts.calls > 0


def test_approved_before_dispatch_gap_is_reset_only_at_source_pause(tmp_path, monkeypatch):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    token = manager.source_review_checkpoint(runner.job_id)["token"]
    starts = []
    monkeypatch.setattr(manager, "start", lambda *a: starts.append(a))
    manager.confirm_source_review_checkpoint(runner.job_id, token, True)
    manager.confirm_source_review_checkpoint(runner.job_id, token, True)
    assert len(starts) == 1
    root, job_id, backends = manager.jobs_root, runner.job_id, runner.backends
    manager.close()
    with TaskManager(root, backend_factory=lambda _: backends) as restored:
        assert not restored.source_review_checkpoint(job_id)["approved"]
        restored.run_sync(restored.get(job_id), runner.status.url)
        assert translator.calls == tts.calls == 0


def test_failed_dispatch_reverts_approval_for_explicit_retry(tmp_path, monkeypatch):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    try:
        token = manager.source_review_checkpoint(runner.job_id)["token"]
        monkeypatch.setattr(manager, "start", lambda *a: (_ for _ in ()).throw(RuntimeError("owned dispatch failed")))
        with pytest.raises(RuntimeError):
            manager.confirm_source_review_checkpoint(runner.job_id, token, True)
        assert not manager.source_review_checkpoint(runner.job_id)["approved"]
        assert translator.calls == tts.calls == 0
    finally:
        manager.close()


def test_synchronous_confirmation_reserves_against_new_media_before_dispatch(tmp_path, monkeypatch):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    entered, release = threading.Event(), threading.Event()
    original = manager._execute_sync
    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)
    monkeypatch.setattr(manager, "_execute_sync", delayed)
    errors = []
    def confirm():
        try:
            manager.confirm_source_review_checkpoint(runner.job_id, token, True, synchronous=True)
        except BaseException as exc:
            errors.append(exc)
    token = manager.source_review_checkpoint(runner.job_id)["token"]
    worker = threading.Thread(target=confirm)
    try:
        worker.start()
        assert entered.wait(3)
        with pytest.raises(StorageError): manager.acquire_read_lease(runner.job_id)
        with pytest.raises(StorageError):
            with manager.operation(runner.job_id): pytest.fail("consent dispatch allowed a writer")
        assert translator.calls == tts.calls == 0
        release.set(); worker.join(10)
        assert not worker.is_alive() and not errors
        assert runner.status.state == "done"
    finally:
        release.set(); worker.join(10); manager.close()


def test_duplicate_confirmation_while_translating_is_read_only(tmp_path):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    entered, release = threading.Event(), threading.Event()
    original = translator.translate
    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)
    translator.translate = delayed
    token = manager.source_review_checkpoint(runner.job_id)["token"]
    try:
        manager.confirm_source_review_checkpoint(runner.job_id, token, True)
        assert entered.wait(3)
        worker = manager.threads[runner.job_id]
        assert manager.source_review_checkpoint(runner.job_id)["approved"]
        manager.confirm_source_review_checkpoint(runner.job_id, token, True)
        assert manager.threads[runner.job_id] is worker
        release.set(); worker.join(10)
        assert not worker.is_alive() and runner.status.state == "done"
    finally:
        release.set()
        for worker in manager.threads.values(): worker.join(10)
        manager.close()


def test_cancel_source_pause_is_canceled_and_resume_requires_new_confirmation(tmp_path):
    manager, runner, translator, tts = setup_waiting(tmp_path)
    try:
        manager.cancel(runner.job_id)
        assert runner.status.state == "canceled" and runner.status.review_checkpoint_kind is None
        report = manager.source_review_checkpoint(runner.job_id)
        assert not report["can_continue"] and not report["approved"]
        manager.run_sync(runner, runner.status.url, "translate")
        assert_waiting(manager, runner, translator, tts)
    finally:
        manager.close()


@pytest.mark.parametrize("state", ["sent", "unknown", "received"])
def test_confirmation_never_authorizes_unknown_translation_replay(tmp_path, state, monkeypatch):
    from yt2zh.backends import omlx_client
    from yt2zh.request_state import JOURNAL_NAME, RequestJournal, request_scope
    from yt2zh.source_review import load_effective_transcript

    manager, runner, translator, tts = setup_waiting(tmp_path)
    try:
        connections = []

        def unexpected_connection(*args, **kwargs):
            connections.append((args, kwargs))
            pytest.fail("uncommitted translation reached provider transport")

        monkeypatch.setattr(omlx_client.http.client, "HTTPConnection", unexpected_connection)

        class WireSummary(CountingTranslator):
            def __init__(self):
                super().__init__()
                self.client = omlx_client.OmlxClient(base_url="http://127.0.0.1:9/v1", timeout=1)
                self.client.request_config_hash = runner.options.services.role_fingerprint("translate")

            def summarize_terms(self, segments):
                self.client._post_json("/chat/completions", {
                    "model": "checkpoint-wire-fixture",
                    "messages": [{"role": "user", "content": "\n".join(segment.text for segment in segments)}],
                    "max_tokens": 128,
                })
                return super().summarize_terms(segments)

        translator = WireSummary()
        runner.backends.translator = translator
        runner._bind_backend_cancellation()
        prepared = []

        class PreparedCaptured(Exception):
            pass

        def capture_prepared(event):
            # Capture the production client's serialized endpoint/payload
            # identity, stopping before HTTPConnection is even constructed.
            assert event["phase"] == "prepared"
            prepared.append(dict(event))
            raise PreparedCaptured()

        translator.client.set_request_observer(capture_prepared)
        with request_scope(None, "terms", "translate"), pytest.raises(PreparedCaptured):
            translator.summarize_terms(load_effective_transcript(runner.job_dir).segments)
        assert len(prepared) == 1 and not connections
        with request_scope(None, "terms", "translate"):
            attempt = runner.requests(prepared[0])
        runner.requests({**prepared[0], "phase": "sent", "attempt_id": attempt})
        if state != "sent":
            runner.requests({**prepared[0], "phase": state, "attempt_id": attempt})
        journal_path = runner.job_dir / JOURNAL_NAME
        before = journal_path.read_bytes()
        rows = json.loads(before)["attempts"]
        assert len(rows) == 1 and rows[0]["state"] == state
        assert not (runner.job_dir / "04_translation.json").exists()

        # Reload the durable evidence: the real client's prepared event must
        # be refused by RequestJournal, rather than by a translator stub.
        runner.requests = RequestJournal(runner.job_dir)
        runner._bind_backend_cancellation()
        monkeypatch.setattr(runner.requests, "authorize_reexecution",
                            lambda *a, **k: pytest.fail("source consent authorized replay"))
        token = manager.source_review_checkpoint(runner.job_id)["token"]
        manager.confirm_source_review_checkpoint(runner.job_id, token, True, synchronous=True)
        assert runner.status.state == "failed" and runner.status.error.code == "REQUEST_RESULT_UNKNOWN"
        assert translator.calls == tts.calls == 0
        assert not connections and journal_path.read_bytes() == before
        assert not (runner.job_dir / "04_translation.json").exists()

        # A lost confirmation response and ordinary resume cannot authorize
        # or replace the original sent/unknown/uncommitted received attempt.
        manager.confirm_source_review_checkpoint(runner.job_id, token, True, synchronous=True)
        manager.run_sync(runner, runner.status.url)
        assert runner.status.state == "failed" and runner.status.error.code == "REQUEST_RESULT_UNKNOWN"
        assert translator.calls == tts.calls == 0 and not connections
        assert journal_path.read_bytes() == before
    finally:
        manager.close()


def test_cli_checkpoint_get_is_pure_and_continue_requires_explicit_token(tmp_path, capsys, monkeypatch):
    from yt2zh.cli import main
    source = make_test_wav(tmp_path / "source.wav", seconds=8)
    root = tmp_path / "cli-jobs"
    assert main(["run", str(source), "--mock", "--output", "m4a", "--review-before-translate", "--out", str(root)]) == 4
    waiting = json.loads(capsys.readouterr().out.splitlines()[-1])
    job_id = waiting["job"]["job_id"]
    before = (root / job_id / "job.json").read_bytes()
    assert main(["source-review", "checkpoint", job_id, "--out", str(root)]) == 0
    report = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert report["can_continue"] and report["kind"] == "source"
    assert (root / job_id / "job.json").read_bytes() == before
    from yt2zh import cli_commands
    original = cli_commands.TaskManager
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a: pytest.fail("missing confirmation acquired writer"))
    assert main(["source-review", "continue", job_id, "--token", report["token"], "--out", str(root)]) == 2
    capsys.readouterr()
    monkeypatch.setattr(cli_commands, "TaskManager", original)
    assert main(["source-review", "continue", job_id, "--token", "0"*64, "--confirm", "--out", str(root)]) == 3
    capsys.readouterr()
    assert main(["source-review", "continue", job_id, "--token", report["token"], "--confirm", "--out", str(root)]) in (0, 4)
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["job_state"] == "done"


def test_http_get_auth_strict_confirm_conflict_and_atomic_job_response(tmp_path):
    app = __import__("yt2zh.server", fromlist=["create_app"]).create_app(tmp_path / "http-jobs", token="test-token")
    core, runner, translator, tts = setup_waiting(tmp_path, manager=app.state.manager)
    try:
        with TestClient(app) as client:
            path = f"/jobs/{runner.job_id}/source-review-checkpoint"
            assert client.get(path).status_code == 401
            client.headers["X-YT2ZH-Token"] = "test-token"
            before = runner.status_path.read_bytes()
            response = client.get(path)
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            assert runner.status_path.read_bytes() == before
            token = response.json()["token"]
            for body in [{"base_token": token, "confirmed": False}, {"base_token": token, "confirmed": 1},
                         {"base_token": token, "confirmed": "true"}, {"base_token": token, "confirmed": True, "extra": 1}]:
                assert client.post(path, json=body).status_code == 422
            assert client.post(path, json={"base_token": "0"*64, "confirmed": True}).status_code == 409
            assert translator.calls == tts.calls == 0
            result = client.post(path, json={"base_token": token, "confirmed": True})
            assert result.status_code == 200 and result.json()["job_id"] == runner.job_id, result.text
            assert result.json()["source_review_checkpoint"]["approved"]
            worker = core.threads[runner.job_id]
            worker.join(10)
            assert not worker.is_alive() and runner.status.state == "done", runner.status.error
            counts = (translator.calls, tts.calls)
            assert client.post(path, json={"base_token": token, "confirmed": True}).status_code == 200
            assert counts == (translator.calls, tts.calls)
    finally:
        for worker in core.threads.values(): worker.join(10)
        core.close()
