from __future__ import annotations

from pathlib import Path
import json

import pytest

from yt2zh import reference_audio, reference_settings, review, wavutil
from yt2zh.generation_identity import generation_fingerprint
from yt2zh.schemas import JobOptions, Segment, TranscriptArtifact, TranslationArtifact
from yt2zh.storage import StorageError
from yt2zh.task_core import TaskManager


def tree(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.fixture
def task(tmp_path):
    source = tmp_path / "input.wav"
    wavutil.write_wav(source, wavutil.sine(10))
    with TaskManager(tmp_path / "jobs") as manager:
        runner = manager.create(str(source), JobOptions(mock=True, output="wav"))
        wavutil.write_wav(runner.job_dir / "01_source.wav", wavutil.sine(10))
        rows = [Segment(id=1, start=0, end=3, text="Original speech.", text_zh="原始译文。")]
        review.atomic_json(runner.job_dir / "03_transcript.json", TranscriptArtifact(segments=rows).model_dump())
        runner.status.state = "done"
        runner.status.stages.update(download="done", transcribe="done", translate="done")
        runner._save()
        review.record_stage(runner.job_dir, "transcribe", runner.options)
        review.new_translation(runner.job_dir / review.TRANSLATION, TranslationArtifact(segments=rows).model_dump(),
                               generation_fingerprint(runner.job_dir, "translate", runner.options))
        review.record_stage(runner.job_dir, "translate", runner.options)
        # An old, uncertified output still needs retention before replacement.
        (runner.job_dir / "07_output.wav").write_bytes(b"old exported audio")
        yield manager, runner, source


def selected(task, source=None):
    manager, runner, external = task
    source = source or external
    inspected = reference_audio.inspect_reference(str(source), start_frame=16000, end_frame=64000)
    return dict(expected_token=manager.get_reference_settings(runner.job_id)["token"], source=str(source),
                start_frame=16000, end_frame=64000, text="The chosen reference.",
                selection_token=inspected["selection"]["token"])


def test_preview_and_cancel_leave_complete_task_unchanged(task):
    manager, runner, source = task
    before = tree(runner.job_dir)
    assert manager.get_reference_settings(runner.job_id)["can_edit"]
    selected(task)
    assert tree(runner.job_dir) == before


def test_change_preserves_source_translation_and_old_outputs_without_models(task, monkeypatch):
    manager, runner, source = task
    arguments = selected(task)
    before = tree(runner.job_dir)
    identities = {stage: generation_fingerprint(runner.job_dir, stage, runner.options)
                  for stage in ("transcribe", "translate", "synthesize", "align", "mux")}
    monkeypatch.setattr(manager, "backend_factory", lambda *_: pytest.fail("reference save constructed backend"))
    result = manager.replace_reference(runner.job_id, **arguments)
    assert result["token"] != arguments["expected_token"]
    assert result["voice_ref_start_frame"] == 0 and result["voice_ref_end_frame"] == 48000
    assert reference_settings.owned_reference(runner.job_dir, result["voice_ref_path"])
    for name in ("01_source.wav", "03_transcript.json", review.TRANSLATION, "07_output.wav"):
        assert (runner.job_dir / name).read_bytes() == before[name]
    assert list((runner.job_dir / ".reference-history").glob("outputs-*/07_output.wav"))[0].read_bytes() == before["07_output.wav"]
    for stage in ("transcribe", "translate"):
        assert generation_fingerprint(runner.job_dir, stage, runner.options) == identities[stage]
        assert review.stage_current(runner.job_dir, stage, runner.options)
    for stage in ("synthesize", "align", "mux"):
        assert generation_fingerprint(runner.job_dir, stage, runner.options) != identities[stage]
    assert not manager.threads and not manager._pending_references
    # Replacement produces an independent PCM snapshot, never a dangling source.
    source.unlink()
    assert reference_audio.inspect_reference(result["voice_ref_path"])["usable"]
    manager._check_execution(runner, runner.status.url)


def test_committed_noop_is_zero_write(task):
    manager, runner, _ = task
    value = manager.replace_reference(runner.job_id, **selected(task))
    before = tree(runner.job_dir)
    result = manager.replace_reference(runner.job_id, expected_token=value["token"],
        source=value["voice_ref_path"], start_frame=value["voice_ref_start_frame"],
        end_frame=value["voice_ref_end_frame"], text=value["voice_ref_text"], selection_token=value["voice_ref_token"])
    assert result == value and tree(runner.job_dir) == before


@pytest.mark.parametrize("change", ["options", "translation", "source_revision"])
def test_stale_editor_cannot_replace_reference(task, change):
    manager, runner, _ = task
    arguments = selected(task)
    if change == "options":
        runner.options.voice_ref_text = "changed"; runner._save()
    elif change == "translation":
        doc = review.load_document(runner.job_dir)
        doc["segments"][0]["text_zh"] = "已修改"
        review.atomic_json(runner.job_dir / review.TRANSLATION, doc)
    else:
        review.atomic_json(runner.job_dir / "03_source_revision.json", {"changed": True})
    before = tree(runner.job_dir)
    with pytest.raises(review.ReviewError, match="已变化"):
        manager.replace_reference(runner.job_id, **arguments)
    assert tree(runner.job_dir) == before


def test_changed_external_file_requires_new_preview(task):
    manager, runner, source = task
    arguments = selected(task)
    wavutil.write_wav(source, wavutil.sine(10, freq=700))
    before = tree(runner.job_dir)
    with pytest.raises(review.ReviewError) as caught:
        manager.replace_reference(runner.job_id, **arguments)
    assert caught.value.code == "REFERENCE_SELECTION_CHANGED"
    assert tree(runner.job_dir) == before


def test_playback_lease_blocks_commit(task):
    manager, runner, _ = task
    arguments = selected(task)
    lease = manager.acquire_read_lease(runner.job_id)
    try:
        with pytest.raises(StorageError) as caught:
            manager.replace_reference(runner.job_id, **arguments)
        assert caught.value.code == "JOB_BUSY"
    finally:
        manager.release_read_lease(runner.job_id, lease["lease_id"])


def test_backup_failure_leaves_configuration_and_originals(task, monkeypatch):
    manager, runner, _ = task
    arguments = selected(task)
    before = tree(runner.job_dir)
    monkeypatch.setattr(reference_settings, "preserve_outputs", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError): manager.replace_reference(runner.job_id, **arguments)
    for name, data in before.items(): assert (runner.job_dir / name).read_bytes() == data
    assert not manager._pending_references


def test_configuration_write_failure_rolls_back_memory(task, monkeypatch):
    manager, runner, _ = task
    arguments = selected(task)
    previous = runner.options.model_dump()
    before = (runner.job_dir / "job.json").read_bytes()
    monkeypatch.setattr(runner, "_save", lambda: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError): manager.replace_reference(runner.job_id, **arguments)
    assert runner.options.model_dump() == previous
    assert (runner.job_dir / "job.json").read_bytes() == before


def test_task_source_can_be_selected_and_rerun_without_self_reference_block(task):
    manager, runner, _ = task
    source = runner.job_dir / "01_source.wav"
    original = source.read_bytes()
    result = manager.replace_reference(runner.job_id, **selected(task, source))
    assert source.read_bytes() == original and result["voice_ref_path"] != str(source)
    manager._check_execution(runner, runner.status.url)


def test_changed_owned_snapshot_is_not_exempt_from_execution_guard(task):
    manager, runner, _ = task
    result = manager.replace_reference(runner.job_id, **selected(task))
    Path(result["voice_ref_path"]).write_bytes(b"tampered")
    with pytest.raises(review.ReviewError) as caught:
        manager._check_execution(runner, runner.status.url)
    assert caught.value.code == "REFERENCE_SNAPSHOT_CHANGED"


def test_owned_reference_moves_with_task_recycle(task):
    manager, runner, _ = task
    manager.replace_reference(runner.job_id, **selected(task))
    result = manager.delete_record(runner.job_id, keep_files=False)
    assert result["disposition"] == "recycled"
    assert not runner.job_dir.exists()


def test_another_task_reference_still_blocks_recycling(task):
    manager, runner, source = task
    result = manager.replace_reference(runner.job_id, **selected(task))
    other = manager.create(str(source), JobOptions(mock=True, output="wav", voice_ref_path=result["voice_ref_path"]))
    other.status.state = "done"; other._save()
    with pytest.raises(StorageError) as caught:
        manager.delete_record(runner.job_id, keep_files=False)
    assert caught.value.code == "STORAGE_SOURCE_IN_USE"


def test_read_settings_does_not_need_backend_or_existing_reference(task, monkeypatch):
    manager, runner, _ = task
    runner.options.voice_ref_path = "/missing-reference.wav"; runner._save()
    before = tree(runner.job_dir)
    value = reference_settings.get_settings(runner.job_dir, manager.repository.read(runner.job_id))
    assert value["voice_ref_path"] == "/missing-reference.wav"
    assert tree(runner.job_dir) == before


@pytest.mark.parametrize("state", ["sent", "unknown", "received"])
def test_reference_change_cannot_bypass_unresolved_inference(task, state):
    from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest, request_scope
    manager, runner, _ = task
    arguments = selected(task)
    journal = RequestJournal(runner.job_dir)
    key = digest("reference-request")
    with request_scope(runner, "reference-test", "synthesize"):
        journal({"phase": "prepared", "request_key": key, "role": "tts",
                 "input_hash": digest("input"), "config_hash": digest("config")})
        journal({"phase": "sent", "request_key": key})
        if state != "sent": journal({"phase": state, "request_key": key})
    before = tree(runner.job_dir)
    with pytest.raises(RequestReplayBlocked): manager.replace_reference(runner.job_id, **arguments)
    assert tree(runner.job_dir) == before
