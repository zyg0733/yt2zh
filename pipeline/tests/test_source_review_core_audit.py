"""Independent regressions for source edits crossing existing review boundaries."""
from __future__ import annotations

import json
import threading

import pytest

from yt2zh import review, source_review, wavutil
from yt2zh.generation_identity import generation_fingerprint
from yt2zh.schemas import JobOptions, Segment, TranscriptArtifact, TranslationArtifact
from yt2zh.task_core import TaskManager
from yt2zh.storage import StorageError


def seed(runner, *, translated=True):
    wavutil.write_wav(runner.job_dir / "01_source.wav", wavutil.sine(2))
    rows = [Segment(id=1, start=0, end=1, text="Original one."),
            Segment(id=2, start=1, end=2, text="Original two.")]
    review.atomic_json(runner.job_dir / "03_transcript.json", TranscriptArtifact(segments=rows).model_dump())
    runner.status.state = "done"
    runner.status.stages.update(download="done", transcribe="done")
    runner._save()
    review.record_stage(runner.job_dir, "transcribe", runner.options)
    if translated:
        for row in rows:
            row.text_zh = "原始中文。"
        review.new_translation(runner.job_dir / review.TRANSLATION, TranslationArtifact(segments=rows).model_dump(),
                               generation_fingerprint(runner.job_dir, "translate", runner.options))
        review.record_stage(runner.job_dir, "translate", runner.options)


@pytest.fixture
def core(tmp_path):
    source = tmp_path / "source.wav"
    wavutil.write_wav(source, wavutil.sine(2))
    with TaskManager(tmp_path / "jobs") as manager:
        runner = manager.create(str(source), JobOptions(mock=True, clone_voice=False, output="wav"))
        seed(runner)
        yield manager, runner


def revise_and_translate(manager, runner):
    original = manager.get_source_review(runner.job_id)
    manager.save_source_review(runner.job_id, original["revision"], original["translation_revision"],
        [{"id": row["id"], "text": "Corrected first." if row["id"] == 1 else row["text"]}
         for row in original["segments"]])
    effective = source_review.load_effective_transcript(runner.job_dir)
    for segment in effective.segments:
        segment.text_zh = "修正后的中文。"
    review.new_translation(runner.job_dir / review.TRANSLATION,
        TranslationArtifact(segments=effective.segments).model_dump(),
        generation_fingerprint(runner.job_dir, "translate", runner.options),
        source_revision=source_review.current_source_identity(runner.job_dir))
    review.record_stage(runner.job_dir, "translate", runner.options)


@pytest.mark.parametrize("legacy", [False, True])
def test_chinese_review_after_source_retranslation_preserves_source_binding(core, legacy):
    manager, runner = core
    revise_and_translate(manager, runner)
    source_id = source_review.current_source_identity(runner.job_dir)
    for text in ("第一次中文校正。", "第二次中文校正。"):
        document = review.get_review(runner.job_dir)
        assert document["source_current"] is True
        if legacy:
            artifact = TranslationArtifact.model_validate(review.load_document(runner.job_dir))
            artifact.segments[0].text_zh = text
            review.save_legacy(runner.job_dir, artifact.segments, document["revision"])
            updated = review.get_review(runner.job_dir)
        else:
            updated = manager.save_review(runner.job_id, document["revision"],
                [{"id": row["id"], "text_zh": text if row["id"] == 1 else row["text_zh"]}
                 for row in document["segments"]])
        assert updated["source_current"] is True
        assert updated["translation_source_revision"] == source_id
        assert review.load_document(runner.job_dir)["_review"]["source_revision"] == source_id
        assert review.stage_current(runner.job_dir, "translate", runner.options)


def test_sync_source_retranslate_keyboard_interrupt_persists_canceled(core, monkeypatch):
    manager, runner = core
    initial = manager.get_source_review(runner.job_id)
    def interrupt(*args, **kwargs):
        runner.status.state = "running"
        runner.status.current_stage = "translate"
        runner.status.stages["translate"] = "running"
        runner._save()
        raise KeyboardInterrupt()
    monkeypatch.setattr(runner, "rerun", interrupt)
    with pytest.raises(KeyboardInterrupt):
        manager.retranslate_source(runner.job_id, initial["revision"], initial["translation_revision"], synchronous=True)
    persisted = manager.repository.read(runner.job_id)
    assert persisted["state"] == "canceled"
    assert persisted["current_stage"] is None
    assert persisted["stages"]["translate"] == "pending"
    assert runner.job_id not in manager._maintenance


def test_retranslate_without_edit_preserves_unverified_outputs_before_invalidation(core, monkeypatch):
    manager, runner = core
    original = runner.job_dir / "07_output.wav"
    original.write_bytes(b"UNVERIFIED-OLD-FINISHED-AUDIO")
    review.atomic_json(runner.job_dir / "07_outputs.json", {"audio": original.name})
    initial = manager.get_source_review(runner.job_id)
    before = original.read_bytes()
    def fail_after_invalidation(*args, **kwargs):
        # Exercise the real deletion boundary, but never construct an inference
        # request or use a model. This is where a failed rerun must keep old bytes.
        runner._invalidate_from("translate")
        runner.status.state = "failed"
        return runner.status
    monkeypatch.setattr(runner, "rerun", fail_after_invalidation)
    manager.retranslate_source(runner.job_id, initial["revision"], initial["translation_revision"], synchronous=True)
    assert not original.exists()
    retained = list((runner.job_dir / source_review.HISTORY).glob("outputs-*/07_output.wav"))
    assert retained and any(path.read_bytes() == before for path in retained)
    for path in retained:
        manifest = json.loads((path.parent / "manifest.json").read_text())
        assert manifest["scope"] == "retention_snapshot_NOT_current_or_export_certification"


def test_transcribe_invalidation_cannot_erase_originals_with_dangling_revision_link(core):
    manager, runner = core
    original = {path: path.read_bytes() for path in runner.job_dir.iterdir() if path.is_file()}
    revision = runner.job_dir / source_review.NAME
    revision.symlink_to(runner.job_dir / "missing-source-revision.json")
    with pytest.raises(review.ReviewError):
        runner._invalidate_from("transcribe")
    assert revision.is_symlink()
    assert all(path.read_bytes() == data for path, data in original.items())


@pytest.mark.parametrize("synchronous", [False, True])
def test_source_retranslate_reserves_task_against_edit_and_lease_until_finished(core, monkeypatch, synchronous):
    manager, runner = core
    initial = manager.get_source_review(runner.job_id)
    started, release = threading.Event(), threading.Event()
    calls, errors = [], []
    def controlled(source, from_stage, **kwargs):
        calls.append((source, from_stage, kwargs))
        runner.status.state = "running"
        runner._save()
        started.set()
        assert release.wait(3), "test failed to release synthetic worker"
        runner.status.state = "awaiting_review"
        runner._save()
        return runner.status
    monkeypatch.setattr(runner, "rerun", controlled)
    def invoke():
        try:
            manager.retranslate_source(runner.job_id, initial["revision"], initial["translation_revision"], synchronous=synchronous)
        except BaseException as error:
            errors.append(error)
    caller = threading.Thread(target=invoke)
    caller.start()
    try:
        assert started.wait(3)
        with pytest.raises(StorageError) as blocked:
            manager.save_source_review(runner.job_id, initial["revision"], initial["translation_revision"],
                                       [{"id": row["id"], "text": row["text"]} for row in initial["segments"]])
        assert blocked.value.code == "JOB_BUSY"
        with pytest.raises(StorageError):
            manager.acquire_read_lease(runner.job_id)
        assert not manager.get_source_review(runner.job_id)["can_retranslate"]
    finally:
        release.set()
        caller.join(3)
        worker = manager.threads.get(runner.job_id)
        if worker is not None:
            worker.join(3)
    assert not caller.is_alive() and not errors
    assert len(calls) == 1 and calls[0][1] == "translate"
    assert calls[0][2].get("retry_unknown_requests", False) is False
    assert manager.repository.read(runner.job_id)["state"] == "awaiting_review"
    assert runner.job_id not in manager._maintenance


def test_async_source_retranslate_start_failure_restores_idle_and_originals(core, monkeypatch):
    manager, runner = core
    initial = manager.get_source_review(runner.job_id)
    before = {path: path.read_bytes() for path in runner.job_dir.iterdir() if path.is_file()}
    def unavailable(thread):
        raise RuntimeError("synthetic thread start failure")
    monkeypatch.setattr(threading.Thread, "start", unavailable)
    with pytest.raises(RuntimeError, match="synthetic thread start failure"):
        manager.retranslate_source(runner.job_id, initial["revision"], initial["translation_revision"], synchronous=False)
    assert runner.job_id not in manager.threads and runner.job_id not in manager._maintenance
    assert manager.repository.read(runner.job_id)["state"] == "done"
    assert all(path.read_bytes() == data for path, data in before.items())
    lease = manager.acquire_read_lease(runner.job_id)
    manager.release_read_lease(runner.job_id, lease["lease_id"])


def test_source_retranslation_requires_new_pre_dubbing_approval(tmp_path):
    from test_generation_identity import _job
    from yt2zh.schemas import PreDubbingReviewCheckpoint
    runner, source, calls = _job(tmp_path)
    with TaskManager(runner.jobs_root, backend_factory=lambda unused: runner.backends) as manager:
        active = manager.get(runner.job_id)
        active.options.review_before_tts = True
        old = review.get_review(active.job_dir)
        active.status.state = "awaiting_review"
        active.status.review_checkpoint = PreDubbingReviewCheckpoint(
            revision=old["revision"], revision_number=old["revision_number"], approved=True)
        active._save()
        initial = manager.get_source_review(active.job_id)
        saved = manager.save_source_review(active.job_id, initial["revision"], initial["translation_revision"],
            [{"id": row["id"], "text": row["text"] + (" Corrected." if row["id"] == 1 else "")}
             for row in initial["segments"]])
        before_calls = dict(calls)
        result = manager.retranslate_source(active.job_id, saved["revision"], saved["translation_revision"], synchronous=True)
        assert result.state == "awaiting_review", result.error
        assert result.review_checkpoint and not result.review_checkpoint.approved
        assert result.review_checkpoint.revision != old["revision"]
        assert calls["asr"] == before_calls["asr"] and calls["tts"] == before_calls["tts"]
        assert calls["translate"] > before_calls["translate"]
        with pytest.raises(review.ReviewError) as conflict:
            manager.confirm_review_checkpoint(active.job_id, old["revision"], True, synchronous=True)
        assert conflict.value.code == "REVIEW_CONFLICT"
        assert calls["tts"] == before_calls["tts"]
