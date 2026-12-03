"""Synthetic playback snapshots; no App, website, cloud API or models."""
from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from yt2zh import media_manifest, quality, review, subtitle_alignment, subtitles, wavutil
from yt2zh.schemas import AlignArtifact, JobOptions, MuxOutputsArtifact, Segment


@pytest.fixture
def job(tmp_path):
    directory = tmp_path / "job"
    directory.mkdir()
    options = JobOptions(mock=True, clone_voice=False, output="wav")
    review.atomic_json(directory / "job.json", {"job_id": "job", "state": "done", "options": options.model_dump()})
    source = [Segment(id=1, start=0.1, end=1.0, text="Source one", text_zh="保存译文一"),
              Segment(id=2, start=1.2, end=2.5, text="Source two", text_zh="保存译文二")]
    review.new_translation(directory / review.TRANSLATION, {"segments": [item.model_dump() for item in source]})
    rendered = [item.model_copy(update={"text_zh": "实际口播" + str(item.id), "rendered_start": item.start + .005,
                                        "rendered_end": item.end - .05, "tts_status": "generated", "tts_duration": item.end - item.start,
                                        "align_ratio": 1.0}) for item in source]
    review.atomic_json(directory / "05_synthesis.json", {"segments": [item.model_dump() for item in rendered]})
    review.atomic_json(directory / "05_synthesis_cache.json", {
        "schema": 1, "segments": [], "generated": 0, "cache_hits": 0,
        "scope": "synthetic_media_receipt_fixture_no_tts_execution",
    })
    wavutil.write_wav(directory / "01_source.wav", wavutil.sine(3))
    wavutil.write_wav(directory / "06_dubbed.wav", wavutil.sine(3))
    wavutil.write_wav(directory / "07_output.wav", wavutil.sine(3))
    aligned = AlignArtifact(segments=rendered, dubbed_path="06_dubbed.wav", duration=3)
    review.atomic_json(directory / "06_aligned.json", aligned.model_dump())
    outputs = MuxOutputsArtifact(audio="07_output.wav", srt_zh="07_subtitles.zh.srt", srt_bilingual="07_bilingual.srt")
    review.atomic_json(directory / "07_outputs.json", outputs.model_dump())
    cues, issues = subtitles.make_cues(rendered, 3)
    assert not issues
    for name, bilingual in ((outputs.srt_zh, False), (outputs.srt_bilingual, True)):
        (directory / name).write_text(subtitles.serialize(cues, bilingual=bilingual))
    report = quality.generate_report(directory, options, aligned, outputs)
    assert report["status"] == "pass"
    for stage in ("synthesize", "align", "mux"):
        review.record_stage(directory, stage)
    assert review.result_state(directory)["state"] == "current"
    return directory, options, source, rendered, aligned, outputs


def test_current_snapshot_separates_saved_and_spoken_text_and_time(job):
    directory, _, source, rendered, _, _ = job
    result = media_manifest.build_media_manifest(directory, "done")
    assert result["result_current"] is True
    assert result["result_token"] == review.result_state(directory)["token"]
    assert result["revision"] == review.revision(directory)
    assert result["quality"]["status"] == "pass"
    assert result["dubbed_audio"]["path"] == str(directory / "06_dubbed.wav")
    assert result["source_audio"]["path"] == str(directory / "01_source.wav")
    item = result["segments"][0]
    assert item["source_start"] == source[0].start and item["rendered_start"] == rendered[0].rendered_start
    assert item["saved_text_zh"] == "保存译文一"
    assert item["text_zh"] == item["rendered_text_zh"] == "实际口播1"
    assert result["scope"] == "playback_snapshot_not_export_permission"
    assert "export_allowed" not in result and "latest_exportable" not in result


def test_rendered_cues_equal_core_cues_exactly(job):
    directory, _, _, rendered, _, _ = job
    expected, issues = subtitles.make_cues(rendered, 3)
    assert not issues
    manifest = media_manifest.build_media_manifest(directory, "done")
    assert manifest["cues"]["rendered"] == [asdict(cue) for cue in expected]
    assert manifest["interval_semantics"] == "half_open"
    assert manifest["cues"]["rendered"][0]["start_ms"] == 105
    assert manifest["cues"]["source"][0]["start_ms"] == 100


def test_query_is_read_only_and_repeat_tokens_stable(job):
    directory = job[0]
    before = {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}
    first = media_manifest.build_media_manifest(directory, "done")
    second = media_manifest.build_media_manifest(directory, "done")
    assert first == second
    assert {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()} == before


def test_source_video_uses_original_video_audio_track(job):
    directory = job[0]
    (directory / "01_source.mp4").write_bytes(b"synthetic video container; not a decode claim")
    manifest = media_manifest.build_media_manifest(directory, "done")
    assert manifest["source_video"]["path"] == manifest["source_audio"]["path"] == str(directory / "01_source.mp4")
    assert manifest["source_audio"]["role"] == "source_audio"
    assert manifest["source_video"]["scope"] == "file_identity_not_decode_or_perceptual"


def test_sources_available_before_translation(tmp_path):
    directory = tmp_path / "job"
    directory.mkdir()
    wavutil.write_wav(directory / "01_source.wav", wavutil.sine(1))
    result = media_manifest.build_media_manifest(directory, "failed")
    assert result["revision"] is None and result["result_token"] is None
    assert result["result_state"] == "missing" and result["quality"]["status"] == "unknown"
    assert result["dubbed_audio"] is None and result["source_audio"] is not None
    assert result["segments"] == [] and result["cues"] == {"source": [], "rendered": [], "subtitles": None}


@pytest.mark.parametrize("state", ["failed", "canceled", "running", "queued"])
def test_completed_files_in_non_done_job_do_not_qualify_current_dubbing(job, state):
    result = media_manifest.build_media_manifest(job[0], state)
    assert result["result_current"] is False
    assert result["dubbed_audio"] is None
    assert result["source_audio"] is not None
    assert result["cues"]["rendered"] == []
    assert all(item["rendered_text_zh"] is None for item in result["segments"])


def test_edited_translation_cannot_become_spoken_text(job):
    directory = job[0]
    doc = review.get_review(directory)
    review.save_review(directory, doc["revision"], [{"id": segment["id"], "text_zh": "新草稿" + str(segment["id"])} for segment in doc["segments"]])
    result = media_manifest.build_media_manifest(directory, "done")
    assert result["result_state"] == "stale" and result["result_current"] is False
    assert result["dubbed_audio"] is None
    assert result["segments"][0]["saved_text_zh"] == "新草稿1"
    assert result["segments"][0]["rendered_text_zh"] is None and result["segments"][0]["text_zh"] is None
    assert result["cues"]["source"][0]["translated"] == ""
    assert result["cues"]["rendered"] == []


def test_quality_warning_can_preview_without_export_ack(job):
    directory, options, _, _, aligned, outputs = job
    quality.generate_report(directory, options, aligned, outputs, extra_issues=[{"code": "ASR_TIMING_ESTIMATED", "severity": "warning", "stage": "transcribe", "segment_id": None}])
    review.record_stage(directory, "mux")
    result = media_manifest.build_media_manifest(directory, "done")
    assert result["quality"]["status"] == "warning" and result["quality"]["requires_acknowledgement"] is True
    assert result["dubbed_audio"]["current"] is True
    with pytest.raises(review.ReviewError) as error:
        quality.guard_export(directory, "done", result["quality"]["report_token"], False)
    assert error.value.code == "OUTPUT_QUALITY_ACK_REQUIRED"


@pytest.mark.parametrize("issue", ["PCM_SILENT", "ALIGN_TRUNCATED", "MEDIA_PROBE_UNAVAILABLE"])
def test_blocked_or_unknown_quality_never_qualifies_dubbed_audio(job, issue):
    directory, options, _, _, aligned, outputs = job
    quality.generate_report(directory, options, aligned, outputs, extra_issues=[{"code": issue, "severity": quality.SEVERITIES[issue], "stage": "mux", "segment_id": None}])
    review.record_stage(directory, "mux")
    result = media_manifest.build_media_manifest(directory, "done")
    assert result["result_current"] is True
    assert result["quality"]["status"] in {"blocked", "unknown"}
    assert result["dubbed_audio"] is None and result["cues"]["rendered"] == []
    assert result["source_audio"] is not None


def test_missing_quality_report_does_not_make_audio_verified(job):
    directory = job[0]
    (directory / quality.REPORT).unlink()
    review.record_stage(directory, "mux")
    result = media_manifest.build_media_manifest(directory, "done")
    assert result["result_current"] is True and result["quality"]["status"] == "unknown"
    assert result["dubbed_audio"] is None


@pytest.mark.parametrize("issue", ["PCM_SILENT", "ALIGN_TRUNCATED", "MEDIA_PROBE_UNAVAILABLE", None])
def test_current_subtitle_receipt_does_not_block_source_preview_when_dubbed_quality_is_unavailable(job, issue):
    directory, options, _, _, aligned, outputs = job
    ctx = SimpleNamespace(job_dir=directory, options=options, backends=SimpleNamespace(),
                          is_canceled=lambda: False, emit=lambda event: None)
    subtitle_alignment.generate(ctx, aligned)
    if issue is None:
        (directory / quality.REPORT).unlink()
    else:
        quality.generate_report(directory, options, aligned, outputs, extra_issues=[
            {"code": issue, "severity": quality.SEVERITIES[issue], "stage": "mux", "segment_id": None}
        ])
    review.record_stage(directory, "mux")
    assert subtitle_alignment.current_report(directory, review.revision(directory)) is not None
    before = {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}

    result = media_manifest.build_media_manifest(directory, "done")

    assert result["result_current"] is True
    assert result["quality"]["status"] in {"blocked", "unknown"}
    assert result["dubbed_audio"] is None
    assert result["cues"]["rendered"] == [] and result["cues"]["subtitles"] is None
    assert result["source_audio"]["path"] == str(directory / "01_source.wav")
    assert [cue["segment_id"] for cue in result["cues"]["source"]] == [1, 2]
    assert before == {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}


@pytest.mark.parametrize("damage", ["aligned_json", "dubbed_audio", "align_receipt"])
def test_unverified_alignment_never_exposes_spoken_text(job, damage):
    directory = job[0]
    if damage == "aligned_json":
        data = review.read_json(directory / "06_aligned.json")
        data["segments"][0]["text_zh"] = "伪造口播"
        review.atomic_json(directory / "06_aligned.json", data)
    elif damage == "dubbed_audio":
        (directory / "06_dubbed.wav").write_bytes(b"bad audio")
    else:
        receipts = review.read_json(directory / review.RECEIPTS)
        receipts["stages"].pop("align")
        review.atomic_json(directory / review.RECEIPTS, receipts)
    result = media_manifest.build_media_manifest(directory, "done")
    assert result["dubbed_audio"] is None and result["cues"]["rendered"] == []
    assert all(segment["rendered_text_zh"] is None for segment in result["segments"])


@pytest.mark.parametrize("name", ["01_source.wav", "04_translation.json", "06_aligned.json", "06_dubbed.wav", "07_quality.json", review.RECEIPTS])
def test_symlinked_media_or_metadata_rejected(job, tmp_path, name):
    directory = job[0]
    external = tmp_path / "external"
    external.write_bytes((directory / name).read_bytes())
    (directory / name).unlink()
    (directory / name).symlink_to(external)
    with pytest.raises(review.ReviewError) as error:
        media_manifest.build_media_manifest(directory, "done")
    assert error.value.code in {"MEDIA_UNSAFE_PATH", "REVIEW_UNSAFE_PATH"}
    assert external.exists()


def test_root_symlink_and_relative_root_rejected(job, tmp_path):
    linked = tmp_path / "link"
    linked.symlink_to(job[0], target_is_directory=True)
    for directory in (linked, Path("relative")):
        with pytest.raises(review.ReviewError) as error:
            media_manifest.build_media_manifest(directory, "done")
        assert error.value.code == "MEDIA_UNSAFE_PATH"


def test_hardlinked_source_rejected(job, tmp_path):
    directory = job[0]
    os.link(directory / "01_source.wav", tmp_path / "outside.wav")
    with pytest.raises(review.ReviewError) as error:
        media_manifest.build_media_manifest(directory, "done")
    assert error.value.code == "MEDIA_UNSAFE_PATH"


def test_unknown_aligned_output_path_rejected_even_with_current_receipt(job):
    directory = job[0]
    data = review.read_json(directory / "06_aligned.json")
    data["dubbed_path"] = "/private/uncontrolled.wav"
    review.atomic_json(directory / "06_aligned.json", data)
    review.record_stage(directory, "align")
    review.record_stage(directory, "mux")
    with pytest.raises(review.ReviewError) as error:
        media_manifest.build_media_manifest(directory, "done")
    assert error.value.code == "MEDIA_UNSAFE_PATH"


def test_manifest_changes_when_source_file_identity_changes(job):
    directory = job[0]
    first = media_manifest.build_media_manifest(directory, "done")
    data = (directory / "01_source.wav").read_bytes()
    replacement = directory / "replacement.wav"
    replacement.write_bytes(data)
    replacement.replace(directory / "01_source.wav")
    second = media_manifest.build_media_manifest(directory, "done")
    assert first["source_audio"]["identity_token"] != second["source_audio"]["identity_token"]
    assert first["manifest_token"] != second["manifest_token"]


def test_media_changes_during_snapshot_is_rejected(job, monkeypatch):
    directory = job[0]
    original = review.get_review
    def changed(job_dir, state):
        result = original(job_dir, state)
        path = directory / "01_source.wav"
        path.write_bytes(path.read_bytes())
        return result
    monkeypatch.setattr(review, "get_review", changed)
    with pytest.raises(review.ReviewError) as error:
        media_manifest.build_media_manifest(directory, "done")
    assert error.value.code == "MEDIA_CHANGED"


def test_missing_sources_and_current_dub_not_ready(tmp_path):
    directory = tmp_path / "empty"
    directory.mkdir()
    with pytest.raises(review.ReviewError) as error:
        media_manifest.build_media_manifest(directory, "failed")
    assert error.value.code == "MEDIA_NOT_READY" and error.value.http == 404


def test_multiple_source_videos_are_ambiguous(job):
    directory = job[0]
    for name in ("01_source.mp4", "01_source.webm"):
        (directory / name).write_bytes(b"synthetic")
    with pytest.raises(review.ReviewError) as error:
        media_manifest.build_media_manifest(directory, "done")
    assert error.value.code == "MEDIA_AMBIGUOUS_SOURCE"


def test_empty_blocked_dubbing_preserves_original_preview(job):
    directory, options, _, _, aligned, outputs = job
    (directory / "06_dubbed.wav").write_bytes(b"")
    report = quality.generate_report(directory, options, aligned, outputs)
    assert report["status"] == "blocked"
    review.record_stage(directory, "align")
    review.record_stage(directory, "mux")
    result = media_manifest.build_media_manifest(directory, "done")
    assert result["quality"]["status"] == "blocked"
    assert result["dubbed_audio"] is None and result["cues"]["rendered"] == []
    assert result["source_audio"]["path"] == str(directory / "01_source.wav")


def test_empty_asr_derivative_does_not_block_original_video_preview(job):
    directory = job[0]
    (directory / "01_source.mp4").write_bytes(b"synthetic complete original video")
    (directory / "01_source.wav").write_bytes(b"")
    result = media_manifest.build_media_manifest(directory, "failed")
    assert result["source_video"]["path"] == result["source_audio"]["path"] == str(directory / "01_source.mp4")
    assert result["dubbed_audio"] is None


def test_missing_reference_is_nullable(job):
    assert media_manifest.build_media_manifest(job[0], "done")["reference_audio"] is None


def test_current_reference_snapshot_has_controlled_audio_and_original_text(job):
    directory = job[0]
    wavutil.write_wav(directory / "05_ref.wav", wavutil.sine(2))
    review.atomic_json(directory / "05_voice_ref.json", {"ref_audio": str(directory / "05_ref.wav"), "ref_text": "Reference source speech"})
    review.record_stage(directory, "synthesize")
    result = media_manifest.build_media_manifest(directory, "done")
    reference = result["reference_audio"]
    assert reference["path"] == str(directory / "05_ref.wav")
    assert reference["text"] == "Reference source speech" and reference["current"] is True
    assert reference["reference_token"]


@pytest.mark.parametrize("kind", ["empty", "silent", "truncated", "symlink"])
def test_bad_optional_reference_preserves_source_preview(job, tmp_path, kind):
    directory = job[0]
    path = directory / "05_ref.wav"
    if kind == "empty":
        path.write_bytes(b"")
    elif kind == "silent":
        wavutil.write_wav(path, wavutil.silence(2))
    elif kind == "truncated":
        path.write_bytes(b"truncated WAV")
    else:
        external = tmp_path / "private-reference.wav"
        wavutil.write_wav(external, wavutil.sine(2))
        path.symlink_to(external)
    review.atomic_json(directory / "05_voice_ref.json", {"ref_audio": str(path), "ref_text": "Original speech"})
    if kind != "symlink":
        review.record_stage(directory, "synthesize")
    result = media_manifest.build_media_manifest(directory, "done")
    assert result["reference_audio"] is None
    assert result["source_audio"] is not None
    assert any(issue["code"] == "MEDIA_REFERENCE_UNAVAILABLE" for issue in result["issues"])


def test_source_word_projection_uses_effective_text_without_reusing_changed_sentence_words(job, monkeypatch):
    from yt2zh import source_review
    from yt2zh.schemas import TranscriptArtifact
    from test_forced_alignment_projection import manifest_word_fixture
    ctx, _ = manifest_word_fixture(job)
    original = (ctx.job_dir / "03_transcript.json").read_bytes()
    effective = TranscriptArtifact.model_validate_json(original)
    effective.segments[0].text = "Corrected source one"
    effective.segments[0].words = []
    effective.segments[0].quality_flags = ["ASR_TIMING_ESTIMATED"]
    monkeypatch.setattr(source_review, "load_effective_transcript", lambda job: effective.model_copy(deep=True))
    manifest = media_manifest.build_media_manifest(ctx.job_dir, "done")
    assert {row["segment_id"] for row in manifest["word_cues"]["source"]} == {2}
    assert "".join(row["text"] for row in manifest["word_cues"]["source"]) == "Sourcetwo"
    assert (ctx.job_dir / "03_transcript.json").read_bytes() == original


def test_source_revision_created_during_word_projection_cannot_publish_old_snapshot(job, monkeypatch):
    from test_forced_alignment_projection import manifest_word_fixture
    ctx, _ = manifest_word_fixture(job)
    source_words = media_manifest._source_words
    def changing_projection(*args):
        result = source_words(*args)
        review.atomic_json(ctx.job_dir / "03_source_revision.json", {"concurrent_revision": "changed"})
        return result
    monkeypatch.setattr(media_manifest, "_source_words", changing_projection)
    with pytest.raises(review.ReviewError) as failure:
        media_manifest.build_media_manifest(ctx.job_dir, "done")
    assert failure.value.code == "MEDIA_CHANGED"


@pytest.mark.parametrize("retranslate", [False, True])
def test_saved_source_revision_keeps_source_playback_and_only_unchanged_word_evidence(job, retranslate):
    from yt2zh import source_review
    from yt2zh.backends.mock import MockTranslateBackend
    from yt2zh.stages import translate
    from test_forced_alignment_projection import manifest_word_fixture
    ctx, _ = manifest_word_fixture(job)
    original = (ctx.job_dir / "03_transcript.json").read_bytes()
    current = source_review.get_source_review(ctx.job_dir)
    source_review.save_source_review(ctx.job_dir, current["revision"], current["translation_revision"],
                                    [{"id": 1, "text": "Corrected source one"}, {"id": 2, "text": "Source two"}])
    if retranslate:
        ctx.backends.translator = MockTranslateBackend()
        translate.run(ctx)
        review.record_stage(ctx.job_dir, "translate", ctx.options)
    manifest = media_manifest.build_media_manifest(ctx.job_dir, "done")
    assert manifest["source_audio"] is not None and manifest["dubbed_audio"] is None
    assert manifest["result_current"] is False
    assert manifest["segments"][0]["text"] == ("Corrected source one" if retranslate else "Source one")
    assert {row["segment_id"] for row in manifest["word_cues"]["source"]} == {2}
    assert manifest["word_cues"]["dubbed"] == []
    assert (ctx.job_dir / "03_transcript.json").read_bytes() == original


def test_source_revision_history_change_during_projection_prevents_manifest_publication(job, monkeypatch):
    from yt2zh import source_review
    from test_forced_alignment_projection import manifest_word_fixture
    ctx, _ = manifest_word_fixture(job)
    current = source_review.get_source_review(ctx.job_dir)
    source_review.save_source_review(ctx.job_dir, current["revision"], current["translation_revision"],
                                    [{"id": 1, "text": "Corrected source one"}, {"id": 2, "text": "Source two"}])
    revision = ctx.job_dir / source_review.NAME
    original = revision.read_bytes()
    history = next((ctx.job_dir / source_review.HISTORY).glob("*.json"))
    project = media_manifest._source_words
    def changed_history(*args):
        result = project(*args)
        history.write_text('{"changed_after_projection":true}')
        return result
    monkeypatch.setattr(media_manifest, "_source_words", changed_history)
    with pytest.raises(review.ReviewError) as failure:
        media_manifest.build_media_manifest(ctx.job_dir, "done")
    assert failure.value.code == "MEDIA_CHANGED"
    assert revision.read_bytes() == original
