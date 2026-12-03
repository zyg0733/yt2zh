from __future__ import annotations

from array import array
import base64
import hashlib
import io
import json
import math
from pathlib import Path
from types import SimpleNamespace
import wave

import pytest

from yt2zh import reference_audio, reference_processing as processing, reference_settings, review
from yt2zh.generation_identity import generation_fingerprint
from yt2zh.errors import StageError, JobCanceledError
from yt2zh.schemas import JobOptions
from yt2zh.segment_audio_cache import reference_identity, synthesis_identity


def pcm(frames=16000, amplitude=1600, channels=1):
    return array("h", (round(amplitude*math.sin(2*math.pi*440*i/16000))
                       for i in range(frames) for _ in range(channels))).tobytes()


def write(path, data, rate=16000, channels=1):
    with wave.open(str(path), "wb") as stream:
        stream.setparams((channels, 2, rate, 0, "NONE", "not compressed")); stream.writeframes(data)


def tree(folder):
    return {p.relative_to(folder).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in folder.rglob("*") if p.is_file()}


@pytest.fixture
def task(tmp_path):
    folder = tmp_path / "jobs" / "abc123"
    folder.mkdir(parents=True)
    source = tmp_path / "original.wav"
    write(source, pcm())
    record = {"job_id": "abc123", "state": "done", "options": JobOptions(mock=True, output="wav").model_dump()}
    review.atomic_json(folder / "job.json", record)
    check = reference_audio.inspect_reference(str(source))
    request = {"expected_token": reference_settings.get_settings(folder, record)["token"],
               "source": str(source), "start_frame": 0, "end_frame": 16000,
               "text": "Original reference speech.", "selection_token": check["selection"]["token"],
               "recipe": {"version": 1, "normalize_peak": True, "trim_edges": False}}
    return folder, source, record, request


def commit(task):
    folder, source, record, request = task
    result = processing.preview(folder, record, **request)
    options = processing.prepare_save(folder, record, preview_token=result["token"], **request)
    current = {**record, "options": options.model_dump()}
    review.atomic_json(folder / "job.json", current)
    return result, options, current


def test_preview_is_pure_bounded_deterministic_and_contains_real_wav(task):
    folder, source, record, request = task
    before = tree(folder.parent.parent)
    result = processing.preview(folder, record, **request)
    assert result == processing.preview(folder, record, **request)
    assert result["scope"] == "reference_processing_preview_not_voice_quality" and result["changes_audio"]
    assert before == tree(folder.parent.parent)
    for name in ("original", "processed"):
        audio = result[name]; data = base64.b64decode(audio["wav_base64"], validate=True)
        assert len(data) <= processing.MAX_WAV and hashlib.sha256(data).hexdigest() == audio["wav_sha256"]
        with wave.open(io.BytesIO(data)) as stream:
            assert (stream.getnframes(), stream.getframerate(), stream.getnchannels()) == (16000, 16000, 1)
            assert hashlib.sha256(stream.readframes(16000)).hexdigest() == audio["pcm_sha256"]


@pytest.mark.parametrize("field,value", [("version", True), ("version", 2), ("version", 1.0),
    ("normalize_peak", 1), ("normalize_peak", "true"), ("trim_edges", None)])
def test_recipe_is_strict(task, field, value):
    folder, _, record, request = task
    request["recipe"][field] = value
    with pytest.raises(review.ReviewError): processing.preview(folder, record, **request)


def test_extra_recipe_parameters_rejected(task):
    folder, _, record, request = task
    request["recipe"]["threshold"] = -20
    with pytest.raises(review.ReviewError): processing.preview(folder, record, **request)


@pytest.mark.parametrize("field,value", [("start_frame", True), ("end_frame", False), ("end_frame", 16001),
    ("text", "bad\0text"), ("text", "\ud800"), ("text", "x"*4097), ("selection_token", "f"*64),
    ("expected_token", "f"*64)])
def test_invalid_or_stale_preview_is_read_only(task, field, value):
    folder, _, record, request = task
    before = tree(folder.parent.parent); request[field] = value
    with pytest.raises((review.ReviewError, StageError)):
        processing.preview(folder, record, **request)
    assert tree(folder.parent.parent) == before


@pytest.mark.parametrize("text", [None, "", "   ", "  matched speech  "])
def test_text_binding_is_normalized_and_preserved(task, text):
    folder, _, record, request = task; request["text"] = text
    preview, options, current = commit(task)
    expected = text.strip() or None if isinstance(text, str) else None
    assert preview["text"] == options.voice_ref_text == expected
    assert reference_settings.get_settings(folder, current)["processing"]["text"] == expected


def test_save_preserves_both_immutable_inputs_and_undo_survives_external_deletion(task):
    folder, source, record, request = task
    raw = source.read_bytes(); preview, options, current = commit(task)
    assert source.read_bytes() == raw
    saved = reference_settings.get_settings(folder, current)
    value = saved["processing"]
    assert value["token"] == options.voice_ref_processing
    for name in ("original", "processed"):
        path = Path(value[name]["path"])
        assert path.parent == folder / ".reference-inputs"
        assert path.stem == hashlib.sha256(path.read_bytes()).hexdigest() == preview[name]["wav_sha256"]
    source.unlink()
    before = tree(folder)
    restored = processing.prepare_undo(folder, current, expected_token=saved["token"])
    assert restored.voice_ref_processing is None and restored.voice_ref_text == request["text"]
    assert restored.voice_ref_path == value["original"]["path"]
    assert tree(folder) == before
    assert reference_audio.inspect_reference(restored.voice_ref_path, start_frame=0, end_frame=16000)["usable"]


def test_valid_noop_and_stale_undo_have_zero_writes(task):
    folder, _, record, request = task
    before = tree(folder)
    assert processing.prepare_undo(folder, record, expected_token=request["expected_token"]).model_dump() == record["options"]
    request["recipe"] = {"version": 1, "normalize_peak": False, "trim_edges": False}
    result = processing.preview(folder, record, **request)
    assert result["changes_audio"] is False
    assert processing.prepare_save(folder, record, preview_token=result["token"], **request).model_dump() == record["options"]
    assert tree(folder) == before
    with pytest.raises(review.ReviewError): processing.prepare_undo(folder, record, expected_token="0"*64)
    assert tree(folder) == before


def test_repeat_save_uses_same_original_and_does_not_publish_or_invalidate(task):
    folder, _, _, request = task
    _, options, current = commit(task)
    settings = reference_settings.get_settings(folder, current); origin = settings["processing"]["original"]
    request.update(expected_token=settings["token"], source=origin["path"], start_frame=0,
                   end_frame=origin["frames"], selection_token=origin["selection_token"])
    before = tree(folder)
    result = processing.preview(folder, current, **request)
    assert processing.prepare_save(folder, current, preview_token=result["token"], **request) == options
    assert tree(folder) == before


def test_preview_token_binds_text_recipe_and_actual_audio(task):
    folder, _, record, request = task
    result = processing.preview(folder, record, **request)
    before = tree(folder)
    for delta in ({"text": "Another text"}, {"recipe": {"version": 1, "normalize_peak": True, "trim_edges": True}}):
        with pytest.raises(review.ReviewError) as failure:
            processing.prepare_save(folder, record, preview_token=result["token"], **{**request, **delta})
        assert failure.value.code == "REFERENCE_PROCESSING_CONFLICT"
    assert tree(folder) == before


def test_enabled_identity_only_affects_synthesis_and_downstream(task):
    folder, _, record, _ = task
    before = {stage: generation_fingerprint(folder, stage, JobOptions.model_validate(record["options"]))
              for stage in ("transcribe", "translate", "synthesize", "align", "mux")}
    _, options, current = commit(task)
    after = {stage: generation_fingerprint(folder, stage, options) for stage in before}
    assert all(before[stage] == after[stage] for stage in ("transcribe", "translate"))
    assert all(before[stage] != after[stage] for stage in ("synthesize", "align", "mux"))
    assert "voice_ref_processing" not in JobOptions().model_dump()
    assert JobOptions(voice_ref_processing=None).model_dump() == JobOptions().model_dump()


def test_tts_content_identity_does_not_depend_on_processing_descriptor(task):
    folder, _, _, _ = task
    _, options, current = commit(task)
    backend = SimpleNamespace(model="same-model", temperature=.3)
    ctx = SimpleNamespace(job_dir=folder, options=options, backends=SimpleNamespace(tts=backend))
    processed = Path(options.voice_ref_path)
    with_descriptor = synthesis_identity(ctx, "同一中文。", processed, "reference")
    reference_with_descriptor = reference_identity(ctx)
    ctx.options = options.model_copy(update={"voice_ref_processing": None})
    assert synthesis_identity(ctx, "同一中文。", processed, "reference") == with_descriptor
    assert "reference_transform" not in reference_identity(ctx)
    assert "reference_transform" in reference_with_descriptor


def test_processing_pointer_requires_complete_clone_binding():
    for delta in ({}, {"clone_voice": False}, {"voice_ref_path": "/tmp/a.wav"},
                  {"voice_ref_path": "/tmp/a.wav", "voice_ref_start_frame": 0, "voice_ref_end_frame": 4}):
        with pytest.raises(ValueError): JobOptions(voice_ref_processing="a"*64, **delta)


def test_publication_failure_only_leaves_unreferenced_objects(task, monkeypatch):
    folder, source, record, request = task
    preview = processing.preview(folder, record, **request)
    job_before = (folder / "job.json").read_bytes(); input_before = source.read_bytes()
    original = processing._publish
    def fail_descriptor(job, directory, data, suffix):
        if directory == processing.DIRECTORY: raise OSError("injected descriptor publication failure")
        return original(job, directory, data, suffix)
    monkeypatch.setattr(processing, "_publish", fail_descriptor)
    with pytest.raises(OSError): processing.prepare_save(folder, record, preview_token=preview["token"], **request)
    assert (folder / "job.json").read_bytes() == job_before and source.read_bytes() == input_before
    assert reference_settings.get_settings(folder, record)["processing"] is None


def test_symlinked_or_corrupt_existing_content_is_never_overwritten(task):
    folder, source, record, request = task
    preview = processing.preview(folder, record, **request)
    directory = folder / ".reference-inputs"; directory.mkdir()
    target = directory / (preview["original"]["wav_sha256"] + ".wav")
    target.write_bytes(b"corrupt")
    with pytest.raises(review.ReviewError): processing.prepare_save(folder, record, preview_token=preview["token"], **request)
    assert target.read_bytes() == b"corrupt"
    target.unlink(); target.symlink_to(source)
    original = source.read_bytes()
    with pytest.raises(review.ReviewError): processing.prepare_save(folder, record, preview_token=preview["token"], **request)
    assert target.is_symlink() and source.read_bytes() == original


@pytest.mark.parametrize("kind", ["original", "processed", "descriptor"])
def test_corrupt_saved_inputs_fail_query_and_identity(task, kind):
    folder, _, _, _ = task
    _, options, current = commit(task)
    settings = reference_settings.get_settings(folder, current)
    path = (folder / processing.DIRECTORY / (options.voice_ref_processing + ".json") if kind == "descriptor"
            else Path(settings["processing"][kind]["path"]))
    path.write_bytes(b"changed")
    with pytest.raises((review.ReviewError, OSError)):
        reference_settings.get_settings(folder, current)
    with pytest.raises((review.ReviewError, OSError)):
        generation_fingerprint(folder, "synthesize", options)


@pytest.mark.parametrize("when", [0, 3, 15])
def test_cancellation_before_or_during_dsp_keeps_task_and_original_unchanged(task, when):
    folder, _, record, request = task
    request["recipe"]["trim_edges"] = True
    before = tree(folder.parent.parent)
    calls = 0
    def canceled():
        nonlocal calls
        calls += 1
        return calls > when
    with pytest.raises(JobCanceledError): processing.preview(folder, record, is_canceled=canceled, **request)
    assert tree(folder.parent.parent) == before
    assert processing.preview(folder, record, **request)["changes_audio"]


def test_busy_preview_is_fail_fast_and_does_not_leak_slot(task):
    folder, _, record, request = task
    before = tree(folder.parent.parent)
    assert processing._SLOTS.acquire(blocking=False) and processing._SLOTS.acquire(blocking=False)
    try:
        with pytest.raises(review.ReviewError) as failure: processing.preview(folder, record, **request)
        assert failure.value.code == "REFERENCE_PROCESSING_BUSY"
    finally:
        processing._SLOTS.release(); processing._SLOTS.release()
    assert tree(folder.parent.parent) == before
    assert processing.preview(folder, record, **request)["changes_audio"]


def test_missing_descriptor_is_typed_invalid_not_a_green_unprocessed_reference(task):
    folder, _, _, _ = task
    _, options, current = commit(task)
    (folder / processing.DIRECTORY / (options.voice_ref_processing + ".json")).unlink()
    with pytest.raises(review.ReviewError) as failure: reference_settings.get_settings(folder, current)
    assert failure.value.code == "REFERENCE_PROCESSING_INVALID"


def test_descriptor_binds_the_owning_task_even_with_self_consistent_content_hash(task):
    folder, _, _, _ = task
    _, options, current = commit(task)
    path = folder / processing.DIRECTORY / (options.voice_ref_processing + ".json")
    data = json.loads(path.read_bytes()); data["job_id"] = "another-task"
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    pointer = hashlib.sha256(raw).hexdigest()
    (folder / processing.DIRECTORY / (pointer + ".json")).write_bytes(raw)
    current["options"]["voice_ref_processing"] = pointer
    with pytest.raises(review.ReviewError): reference_settings.get_settings(folder, current)


def test_actual_synthesis_uses_processed_PCM_and_undo_reuses_original_content_objects(task, ctx_factory):
    from yt2zh.backends.base import Backends
    from yt2zh.backends.mock import MockTTSBackend, MockTranslateBackend
    from yt2zh.schemas import Segment, TranscriptArtifact, TranslationArtifact
    from yt2zh.stages import synthesize

    folder, source, record, request = task
    check = reference_audio.inspect_reference(str(source), start_frame=0, end_frame=16000)
    options = JobOptions(mock=True, output="wav", clone_voice=True, voice_ref_path=str(source),
        voice_ref_text=request["text"], voice_ref_start_frame=0, voice_ref_end_frame=16000,
        voice_ref_token=check["selection"]["token"])
    record["options"] = options.model_dump(); review.atomic_json(folder / "job.json", record)
    write(folder / "01_source.wav", pcm(48000))
    rows = [Segment(id=i, start=(i-1)*1.5, end=i*1.5, text=f"Source {i}.", text_zh=f"译文{i}。") for i in (1, 2)]
    review.atomic_json(folder / "03_transcript.json", TranscriptArtifact(segments=rows).model_dump())
    review.atomic_json(folder / "04_translation.json", TranslationArtifact(segments=rows).model_dump())
    original_inputs = {name: (folder / name).read_bytes() for name in ("01_source.wav", "03_transcript.json", "04_translation.json")}

    class ForbiddenASR:
        def transcribe(self, *args): pytest.fail("Source ASR must be reused")
        def transcribe_reference(self, *args): pytest.fail("Saved reference text must be reused")
    class CountingTTS(MockTTSBackend):
        def __init__(self):
            super().__init__(seconds_per_char=.005, base_seconds=.5); self.calls = []
        def synthesize(self, text, out_path, ref_audio, ref_text):
            self.calls.append((hashlib.sha256(ref_audio.read_bytes()).hexdigest(), ref_text))
            return super().synthesize(text, out_path, ref_audio, ref_text)

    tts = CountingTTS()
    ctx = ctx_factory(options=options, job_dir=folder,
        backends=Backends(asr=ForbiddenASR(), translator=MockTranslateBackend(), tts=tts))
    synthesize.run(ctx)
    assert len(tts.calls) == 2
    original_reference = (folder / "05_ref.wav").read_bytes()
    baseline_objects = {p.name: p.read_bytes() for p in (folder / "05_tts_objects").iterdir() if p.is_file()}
    request["expected_token"] = reference_settings.get_settings(folder, record)["token"]
    preview = processing.preview(folder, record, **request)
    updated = processing.prepare_save(folder, record, preview_token=preview["token"], **request)
    ctx.options = updated; record["options"] = updated.model_dump(); review.atomic_json(folder / "job.json", record)
    synthesize.run(ctx)
    assert len(tts.calls) == 4
    assert {value[0] for value in tts.calls[:2]} == {preview["original"]["wav_sha256"]}
    assert {value[0] for value in tts.calls[2:]} == {preview["processed"]["wav_sha256"]}
    restored = processing.prepare_undo(folder, record,
        expected_token=reference_settings.get_settings(folder, record)["token"])
    ctx.options = restored; record["options"] = restored.model_dump(); review.atomic_json(folder / "job.json", record)
    synthesize.run(ctx)
    report = json.loads((folder / "05_synthesis_cache.json").read_bytes())
    assert len(tts.calls) == 4 and report["generated"] == 0 and report["cache_hits"] == 2
    assert (folder / "05_ref.wav").read_bytes() == original_reference
    assert all((folder / name).read_bytes() == value for name, value in original_inputs.items())
    assert all((folder / "05_tts_objects" / name).read_bytes() == value for name, value in baseline_objects.items())
