"""Known TTS length history allows task edits without authorizing another request."""
import pytest

from test_reference_settings import selected, task, tree
from yt2zh.glossary_library import GlossaryLibrary
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, SpeechGenerationLimit, digest, request_scope


def request_event(text):
    return {"phase": "prepared", "request_key": digest(["speech", text]), "role": "tts",
            "input_hash": digest(text), "config_hash": digest("tts-config")}


def record_attempt(runner, text, stage, state, finish=None):
    journal = RequestJournal(runner.job_dir)
    event = request_event(text)
    with request_scope(runner, "segment:1", stage):
        ident = journal(event)
        step = {"request_key": event["request_key"], "attempt_id": ident}
        journal({**step, "phase": "sent"})
        if state == "sent":
            return
        if state == "unknown":
            journal({**step, "phase": "unknown"})
            return
        detail = {} if finish is None else {"tts_finish_reason": finish, "tts_finish_header_present": True}
        journal({**step, "phase": "received", **detail})
        if state == "completed":
            journal.mark_attempt_completed(ident)


@pytest.fixture(params=["glossary", "reference"])
def edit(task, request):
    manager, runner, _ = task
    if request.param == "reference":
        args = selected(task)
        return lambda: manager.replace_reference(runner.job_id, **args), args["expected_token"]
    library = GlossaryLibrary(manager.jobs_root)
    entries = [{"en": "Original speech", "zh": "原始讲话"}]
    revision = library.save(library.get()["revision"], entries, [])["revision"]
    token = manager.get_task_glossary(runner.job_id)["token"]
    return lambda: manager.apply_task_glossary(runner.job_id, expected_token=token,
                                                library_revision=revision, entries=entries), token


@pytest.mark.parametrize("stage", ["synthesize", "align"])
def test_edit_after_known_limit_does_not_authorize_identical_request(task, edit, stage):
    manager, runner, _ = task
    record_attempt(runner, "长译文", stage, "received", finish="length")
    record_attempt(runner, "短译文", stage, "completed", finish="stop")
    journal = RequestJournal(runner.job_dir)
    original = journal.path.read_bytes()
    apply, token = edit
    assert apply()["token"] != token
    with request_scope(runner, "segment:1", stage), pytest.raises(SpeechGenerationLimit):
        RequestJournal(runner.job_dir)(request_event("长译文"))
    assert journal.path.read_bytes() == original
    assert not manager._pending_references and not manager.threads


@pytest.mark.parametrize("state,finish", [
    ("sent", None), ("unknown", None), ("received", None),
    ("received", "unknown"), ("received", "stop"),
])
def test_edit_with_length_and_another_uncommitted_request_still_blocks(task, edit, state, finish):
    _, runner, _ = task
    record_attempt(runner, "已知超过上限", "synthesize", "received", finish="length")
    record_attempt(runner, "另一句配音", "align", state, finish=finish)
    before = tree(runner.job_dir)
    apply, _ = edit
    with pytest.raises(RequestReplayBlocked):
        apply()
    assert tree(runner.job_dir) == before
