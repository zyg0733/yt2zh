"""Source changes retain ASR/media while the normal pipeline rebuilds downstream."""
import pytest

from yt2zh import review
from yt2zh.generation_identity import asr_cache_fingerprint, generation_fingerprint
from yt2zh.source_review import (
    HISTORY, NAME, current_source_identity, get_source_review,
    load_effective_transcript, save_source_review,
)
from yt2zh.storage import StorageError
from yt2zh.task_core import TaskManager
from test_generation_identity import _job


def _edits(value, suffix=" Corrected."):
    result = [{"id": row["id"], "text": row["text"]} for row in value["segments"]]
    result[0]["text"] += suffix
    return result


def _save(folder, value=None, edits=None):
    value = value or get_source_review(folder)
    return save_source_review(folder, value["revision"], value["translation_revision"],
                              edits if edits is not None else _edits(value))


def _files(folder):
    return {str(path.relative_to(folder)): path.read_bytes()
            for path in folder.rglob("*") if path.is_file()}


def test_source_query_and_no_op_are_byte_for_byte_read_only(tmp_path):
    runner, _, calls = _job(tmp_path)
    before, previous = _files(runner.job_dir), dict(calls)
    value = get_source_review(runner.job_dir)
    assert value["revision_number"] == 0 and value["translation_state"] == "current"
    assert value["can_retranslate"] and current_source_identity(runner.job_dir) is None
    assert not any(row["changed"] for row in value["segments"])
    assert _save(runner.job_dir, value, _edits(value, "")) == value
    assert _files(runner.job_dir) == before and calls == previous


def test_source_save_preserves_old_bytes_and_invalidates_only_downstream(tmp_path):
    runner, _, calls = _job(tmp_path)
    folder = runner.job_dir
    before = _files(folder)
    fingerprints = {stage: generation_fingerprint(folder, stage) for stage in
                    ("transcribe", "translate", "synthesize", "align", "mux")}
    raw_identity, old_calls = asr_cache_fingerprint(folder), dict(calls)
    value = _save(folder)
    assert value["revision_number"] == 1 and value["translation_state"] == "stale"
    assert all((folder / name).read_bytes() == data for name, data in before.items())
    assert calls == old_calls
    assert asr_cache_fingerprint(folder) == raw_identity
    for stage, previous in fingerprints.items():
        assert (generation_fingerprint(folder, stage) == previous) == (stage == "transcribe")
    assert runner._stage_done("download") and runner._stage_done("transcribe")
    assert not any(runner._stage_done(stage) for stage in ("translate", "synthesize", "align", "mux"))
    assert review.result_state(folder)["state"] == "stale"
    old_review = review.get_review(folder)
    assert not old_review["source_current"]
    assert old_review["segments"][0]["text"] == value["segments"][0]["original_text"]
    with pytest.raises(review.ReviewError, match="原文已修订") as error:
        review.save_review(folder, old_review["revision"],
                           [{"id": row["id"], "text_zh": row["text_zh"]} for row in old_review["segments"]])
    assert error.value.code == "SOURCE_TRANSLATION_STALE"


@pytest.mark.parametrize("from_stage", [None, "translate", "synthesize", "align", "mux"])
def test_normal_pipeline_rebuilds_effective_source_without_recognizing_again(tmp_path, from_stage):
    runner, source, calls = _job(tmp_path)
    folder, before_calls = runner.job_dir, dict(calls)
    originals = {name: (folder / name).read_bytes() for name in ("01_source.wav", "03_transcript.json")}
    old_output = (folder / "07_output.wav").read_bytes()
    saved = _save(folder)
    result = runner.run(str(source)) if from_stage is None else runner.rerun(str(source), from_stage)
    assert result.state == "done", result.error
    assert calls["asr"] == before_calls["asr"] and calls["translate"] > before_calls["translate"]
    assert all((folder / name).read_bytes() == value for name, value in originals.items())
    assert all(runner._stage_done(stage) for stage in ("transcribe", "translate", "synthesize", "align", "mux"))
    current = review.get_review(folder)
    assert current["source_current"] and current["source_revision"] == saved["revision"]
    assert current["translation_source_revision"] == saved["revision"]
    assert current["segments"][0]["text"] == saved["segments"][0]["text"]
    assert review.result_state(folder)["state"] == "current"
    backups = list((folder / HISTORY).glob("outputs-*/07_output.wav"))
    assert backups and any(path.read_bytes() == old_output for path in backups)
    after_calls = dict(calls)
    assert runner.run(str(source)).state == "done" and calls == after_calls


def test_effective_words_are_retained_only_for_unchanged_text(tmp_path):
    runner, _, _ = _job(tmp_path)
    folder = runner.job_dir
    raw = review.read_json(folder / "03_transcript.json")
    raw["segments"][0]["quality_flags"] = ["ASR_LOCAL_RECOVERED", "ALIGNMENT_PHRASE_TIMING",
                                           "ALIGNMENT_GROUPED_TOKENS", "ALIGNMENT_TIMESTAMP_PROJECTED"]
    review.atomic_json(folder / "03_transcript.json", raw)
    original = (folder / "03_transcript.json").read_bytes()
    baseline = get_source_review(folder)
    assert raw["segments"][0]["words"] and raw["segments"][1]["words"]
    first = _save(folder, baseline)
    effective = load_effective_transcript(folder)
    assert not effective.segments[0].words
    assert effective.segments[0].quality_flags == ["ASR_LOCAL_RECOVERED", "ASR_TIMING_ESTIMATED"]
    assert [word.model_dump() for word in effective.segments[1].words] == raw["segments"][1]["words"]
    assert first["segments"][0]["timing_status"] == "revised_segment_only"
    reverted = _save(folder, first, [{"id": row["id"], "text": row["original_text"]} for row in first["segments"]])
    assert reverted["revision_number"] == 2 and not any(row["changed"] for row in reverted["segments"])
    assert reverted["segments"][0]["timing_status"] == "asr_original"
    assert [word.model_dump() for word in load_effective_transcript(folder).segments[0].words] == raw["segments"][0]["words"]
    assert (folder / "03_transcript.json").read_bytes() == original


@pytest.mark.parametrize("change", ["empty", "missing", "reordered", "new_id", "bool_id", "extra_time", "nul", "long"])
def test_invalid_source_edits_never_commit_or_copy_outputs(tmp_path, change):
    runner, _, _ = _job(tmp_path)
    folder = runner.job_dir
    value = get_source_review(folder)
    edits = _edits(value)
    if change == "empty": edits[0]["text"] = "  "
    if change == "missing": edits.pop()
    if change == "reordered": edits.reverse()
    if change == "new_id": edits[0]["id"] = 999
    if change == "bool_id": edits[0]["id"] = True
    if change == "extra_time": edits[0]["start"] = 0
    if change == "nul": edits[0]["text"] = "a\0b"
    if change == "long": edits[0]["text"] = "x" * 20001
    before = _files(folder)
    with pytest.raises(review.ReviewError) as error:
        _save(folder, value, edits)
    assert error.value.code == "SOURCE_REVIEW_INVALID_EDIT" and error.value.http == 422
    assert _files(folder) == before


@pytest.mark.parametrize("token", ["source", "translation"])
def test_double_cas_rejects_stale_editor_before_backups(tmp_path, token):
    runner, _, _ = _job(tmp_path)
    folder = runner.job_dir
    value = get_source_review(folder)
    if token == "source": value["revision"] = "a" * 64
    else: value["translation_revision"] = None
    before = _files(folder)
    with pytest.raises(review.ReviewError) as error:
        _save(folder, value)
    assert error.value.code == "SOURCE_REVIEW_CONFLICT"
    assert _files(folder) == before


@pytest.mark.parametrize("input_name", ["03_transcript.json", "01_source.wav"])
def test_overlay_does_not_attach_to_a_changed_original(tmp_path, input_name):
    runner, _, _ = _job(tmp_path)
    folder = runner.job_dir
    _save(folder)
    original_revision = (folder / NAME).read_bytes()
    with (folder / input_name).open("ab") as handle: handle.write(b" ")
    with pytest.raises(review.ReviewError) as error:
        load_effective_transcript(folder)
    assert error.value.code == "SOURCE_REVISION_BASE_CHANGED"
    assert (folder / NAME).read_bytes() == original_revision


@pytest.mark.parametrize("damage", ["missing_history", "history_bytes", "symlink_overlay", "symlink_history"])
def test_invalid_revision_history_is_never_silently_repaired(tmp_path, damage):
    runner, _, _ = _job(tmp_path)
    folder = runner.job_dir
    value = _save(folder)
    target = folder / HISTORY / (value["revision"] + ".json")
    if damage == "missing_history": target.unlink()
    if damage == "history_bytes": target.write_text("{}")
    if damage == "symlink_overlay":
        (folder / NAME).unlink(); (folder / NAME).symlink_to(target)
    if damage == "symlink_history":
        target.unlink(); target.symlink_to(folder / NAME)
    with pytest.raises(review.ReviewError):
        current_source_identity(folder)


def test_unverified_old_outputs_are_kept_without_being_certified(tmp_path):
    runner, _, _ = _job(tmp_path)
    folder = runner.job_dir
    review.invalidate_receipts(folder, "mux")
    old = (folder / "07_output.wav").read_bytes()
    _save(folder)
    assert review.result_state(folder)["state"] != "current"
    retained = list((folder / HISTORY).glob("outputs-*/07_output.wav"))
    assert len(retained) == 1 and retained[0].read_bytes() == old
    manifest = review.read_json(retained[0].parent / "manifest.json")
    assert manifest["scope"] == "retention_snapshot_NOT_current_or_export_certification"


def test_backup_failure_preserves_originals_and_does_not_commit(tmp_path, monkeypatch):
    from yt2zh import source_review
    runner, _, _ = _job(tmp_path)
    folder = runner.job_dir
    original = {name: (folder / name).read_bytes() for name in
                ("03_transcript.json", "04_translation.json", "07_output.wav")}
    monkeypatch.setattr(source_review.shutil, "copyfile", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        _save(folder)
    assert not (folder / NAME).exists()
    assert all((folder / name).read_bytes() == data for name, data in original.items())


def test_source_revision_prevents_accidental_asr_replacement(tmp_path):
    runner, source, calls = _job(tmp_path)
    _save(runner.job_dir)
    before = (runner.job_dir / "03_transcript.json").read_bytes(), dict(calls)
    result = runner.rerun(str(source), "transcribe")
    assert result.state == "failed" and result.error.code == "REVIEW_PREPARE_FAILED"
    assert "已有原文修订" in result.error.message
    assert (runner.job_dir / "03_transcript.json").read_bytes() == before[0] and calls == before[1]


def test_manager_save_and_retranslate_respect_playback_leases(tmp_path):
    runner, source, calls = _job(tmp_path)
    with TaskManager(runner.jobs_root, backend_factory=lambda unused: runner.backends) as manager:
        value = manager.get_source_review(runner.job_id)
        lease = manager.acquire_read_lease(runner.job_id)
        try:
            with pytest.raises(StorageError) as error:
                manager.save_source_review(runner.job_id, value["revision"], value["translation_revision"], _edits(value))
            assert error.value.code == "JOB_BUSY"
            with pytest.raises(StorageError):
                manager.retranslate_source(runner.job_id, value["revision"], value["translation_revision"], synchronous=True)
        finally:
            manager.release_read_lease(runner.job_id, lease["lease_id"])
        saved = manager.save_source_review(runner.job_id, value["revision"], value["translation_revision"], _edits(value))
        before = dict(calls)
        result = manager.retranslate_source(runner.job_id, saved["revision"], saved["translation_revision"], synchronous=True)
        assert result.state == "done", result.error
        assert calls["asr"] == before["asr"] and calls["translate"] > before["translate"]
        assert manager.get_source_review(runner.job_id)["translation_state"] == "current"


def test_stale_asr_blocks_retranslation_without_erasing_source_revision(tmp_path):
    runner, _, calls = _job(tmp_path)
    with TaskManager(runner.jobs_root, backend_factory=lambda unused: runner.backends) as manager:
        value = manager.get_source_review(runner.job_id)
        saved = manager.save_source_review(runner.job_id, value["revision"], value["translation_revision"], _edits(value))
        manager.get(runner.job_id).options.asr_max_chars += 1
        manager.get(runner.job_id)._save()
        before = _files(runner.job_dir), dict(calls)
        assert not manager.get_source_review(runner.job_id)["can_retranslate"]
        with pytest.raises(review.ReviewError) as error:
            manager.retranslate_source(runner.job_id, saved["revision"], saved["translation_revision"], synchronous=True)
        assert error.value.code == "SOURCE_ASR_STALE"
        assert _files(runner.job_dir) == before[0] and calls == before[1]


def test_source_edit_requires_a_new_pre_dubbing_approval_and_retains_history_on_cleanup(tmp_path):
    runner, _, calls = _job(tmp_path)
    with TaskManager(runner.jobs_root, backend_factory=lambda unused: runner.backends) as manager:
        active = manager.get(runner.job_id)
        active.options.review_before_tts = True
        active._save()
        saved = _save(runner.job_dir)
        first_calls = dict(calls)
        result = manager.retranslate_source(runner.job_id, saved["revision"], saved["translation_revision"], synchronous=True)
        assert result.state == "awaiting_review" and calls["tts"] == first_calls["tts"]
        first = manager.review_checkpoint(runner.job_id)
        assert first["available"] and not first["approved"]
        manager.confirm_review_checkpoint(runner.job_id, first["revision"], True, synchronous=True)
        assert active.status.state == "done"
        second = _save(runner.job_dir)
        before = dict(calls)
        result = manager.retranslate_source(runner.job_id, second["revision"], second["translation_revision"], synchronous=True)
        assert result.state == "awaiting_review" and calls["tts"] == before["tts"]
        checkpoint = manager.review_checkpoint(runner.job_id)
        assert checkpoint["revision"] != first["revision"] and not checkpoint["approved"]
        with pytest.raises(review.ReviewError):
            manager.confirm_review_checkpoint(runner.job_id, first["revision"], True, synchronous=True)
        manager.confirm_review_checkpoint(runner.job_id, checkpoint["revision"], True, synchronous=True)
        assert active.status.state == "done" and calls["asr"] == first_calls["asr"]
        protected = {path: path.read_bytes() for path in (runner.job_dir / HISTORY).rglob("*") if path.is_file()}
        assert protected
        plan = manager._storage(active).plan()
        manager._storage(active).cleanup(plan["plan_token"])
        assert all(path.read_bytes() == data for path, data in protected.items())
