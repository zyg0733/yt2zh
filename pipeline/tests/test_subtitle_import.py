import hashlib
from pathlib import Path

import pytest

from yt2zh import review, wavutil
from yt2zh.backends.mock import mock_backends
from yt2zh.errors import StageError
from yt2zh.job import JobRunner
from yt2zh.schemas import JobOptions, SourceAudioHead, SourceAudioTail
from yt2zh.stages import transcribe
from yt2zh.subtitle_import import SubtitleInputError, inspect_srt, read_srt


def _srt(path: Path, second_start="00:00:00,601") -> Path:
    path.write_bytes(("\ufeff10\r\n00:00:00,023 --> 00:00:00,511\r\n<i>First &amp;\r\nsecond</i>\r\n "
                      f"\r\n12\r\n{second_start}-->00:00:01.009\r\nLast.\r\n").encode())
    return path


def test_srt_renumbers_source_ids_and_preserves_millisecond_positions(tmp_path):
    path = _srt(tmp_path / "sample.SRT")
    segments, digest = read_srt(path)
    assert [(item.id, item.start, item.end, item.text) for item in segments] == [
        (1, .023, .511, "First & second"), (2, .601, 1.009, "Last.")]
    assert all(not item.words for item in segments)
    assert inspect_srt(path) == {"cue_count": 2, "duration_seconds": 1.009,
                                 "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    assert digest == inspect_srt(path)["sha256"]


def test_srt_refuses_overlap_and_linked_input(tmp_path):
    path = _srt(tmp_path / "overlap.srt", second_start="00:00:00,498")
    with pytest.raises(SubtitleInputError, match="第 2 条.*重叠"):
        read_srt(path)
    link = tmp_path / "linked.srt"
    link.symlink_to(path)
    with pytest.raises(SubtitleInputError, match="无法安全读取"):
        read_srt(link)


def test_srt_paired_with_media_rejects_cue_beyond_source_duration(ctx_factory, tmp_path):
    path = _srt(tmp_path / "timing.srt")
    ctx = ctx_factory(options=JobOptions(subtitle_input_path=str(path)))
    audio = ctx.job_dir / "01_source.wav"
    wavutil.write_wav(audio, wavutil.silence(1.0))
    with pytest.raises(StageError) as caught:
        transcribe.run(ctx)
    assert caught.value.code == "SUBTITLE_INPUT_INVALID" and not (ctx.job_dir / "03_transcript.json").exists()
    wavutil.write_wav(audio, wavutil.silence(2.0))
    transcribe.run(ctx)
    document = review.read_json(ctx.job_dir / "03_transcript.json")
    assert document["subtitle_import"] == inspect_srt(path)
    assert [(item["start"], item["end"]) for item in document["segments"]] == [(.023, .511), (.601, 1.009)]


def test_subtitle_only_runner_skips_all_audio_and_reuses_translation(tmp_path, monkeypatch):
    from yt2zh.stages import align, download, separate, synthesize

    def forbidden(*args, **kwargs):
        pytest.fail("subtitle-only with imported SRT touched an audio or download stage")

    for module in (align, download, separate, synthesize):
        monkeypatch.setattr(module, "run", forbidden)
    import_path = _srt(tmp_path / "standalone.srt")
    backends = mock_backends()
    monkeypatch.setattr(backends.asr, "transcribe", forbidden)
    options = JobOptions(mock=True, output="srt", subtitle_input_path=str(import_path))
    runner = JobRunner(str(import_path), options, backends, tmp_path / "jobs")
    assert runner.run(str(import_path)).state == "done"
    assert runner.status.output_format == "srt" and runner.status.subtitle_imported is True
    assert {name for name, state in runner.status.stages.items() if state == "skipped"} == {
        "download", "separate", "synthesize", "align"}
    output = review.read_json(runner.job_dir / "07_outputs.json")
    assert output["video"] is None and output["audio"] is None
    translated = runner.job_dir / "04_translation.json"
    prior = translated.read_bytes()
    monkeypatch.setattr(backends.translator, "translate", forbidden)
    assert runner.rerun(str(import_path), "mux").state == "done"
    assert translated.read_bytes() == prior


def test_subtitle_only_from_media_does_not_require_old_dubbing_alignment(tmp_path):
    source = tmp_path / "media.wav"
    wavutil.write_wav(source, wavutil.sine(4.0))
    options = JobOptions(mock=True, output="srt", forced_alignment="source_and_dubbed")
    runner = JobRunner(str(source), options, mock_backends(), tmp_path / "jobs")
    result = runner.run(str(source))
    assert result.state == "done", result.error
    assert result.stages["download"] == "done" and result.stages["transcribe"] == "done"
    assert result.stages["synthesize"] == result.stages["align"] == "skipped"
    assert not (runner.job_dir / "03_source_alignment.json").exists()


@pytest.mark.parametrize("edge", ["head", "tail"])
def test_paired_srt_passthrough_update_blocks_old_export_until_realigned(tmp_path, edge):
    from yt2zh.task_core import TaskManager

    source = tmp_path / "talk.wav"
    wavutil.write_wav(source, wavutil.sine(7.0))
    srt = tmp_path / "talk.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:05,000\nHello world.\n", encoding="utf-8")
    options = JobOptions(mock=True, output="wav", clone_voice=False, subtitle_input_path=str(srt))
    with TaskManager(tmp_path / "jobs") as manager:
        runner = manager.create(str(source), options)
        manager.run_sync(runner, str(source))
        assert runner.status.state == "done", runner.status.error
        before = manager.get_review(runner.job_id)
        previous_audio = runner.job_dir / "07_output.wav"
        old_bytes = previous_audio.read_bytes()
        source_hash = hashlib.sha256((runner.job_dir / "01_source.wav").read_bytes()).hexdigest()
        upstream = ("01_source.wav", "03_transcript.json", "04_translation.json", "05_synthesis.json")
        stamps = {name: review.stamp(runner.job_dir, name) for name in upstream}
        proposed = runner.options.model_copy(deep=True)
        if edge == "head":
            proposed.source_audio_head = SourceAudioHead(source_sha256=source_hash, end=.5)
        else:
            proposed.source_audio_tail = SourceAudioTail(source_sha256=source_hash, start=6.0)

        manager.update_options(runner.job_id, proposed)
        assert all(runner._stage_done(stage) for stage in ("download", "transcribe", "translate", "synthesize"))
        assert not runner._stage_done("align")
        assert not runner._stage_done("mux")
        assert manager.get_review(runner.job_id)["result"]["state"] == "stale"
        assert previous_audio.read_bytes() == old_bytes
        with pytest.raises(review.ReviewError) as error:
            manager.export_review(runner.job_id, before["revision"], before["result"]["token"])
        assert error.value.code == "REVIEW_RESULT_NOT_CURRENT"

        manager.run_sync(runner, str(source))
        assert runner.status.state == "done", runner.status.error
        assert all(review.stamp(runner.job_dir, name) == stamp for name, stamp in stamps.items())
        result = manager.get_review(runner.job_id)["result"]
        assert result["state"] == "current"
        assert (runner.job_dir / result["previous"]["outputs"]["audio"]).read_bytes() == old_bytes
        assert previous_audio.read_bytes() != old_bytes


def test_paired_alignment_rejects_ambiguous_old_receipt_even_with_no_passthrough(tmp_path, monkeypatch):
    from yt2zh import generation_identity

    srt = _srt(tmp_path / "paired.srt")
    options = JobOptions(mock=True, output="wav", subtitle_input_path=str(srt))
    digest = generation_identity._digest

    def legacy_digest(value):
        if isinstance(value, dict) and value.get("stage") == "align":
            # Build 58 discarded both boundaries, including the absence of a boundary.
            value["settings"].pop("source_audio_tail", None)
            value["settings"].pop("source_audio_head", None)
        return digest(value)

    with monkeypatch.context() as old:
        old.setattr(generation_identity, "_digest", legacy_digest)
        ambiguous = generation_identity.generation_fingerprint(tmp_path, "align", options)
    assert generation_identity.generation_fingerprint(tmp_path, "align", options) != ambiguous
