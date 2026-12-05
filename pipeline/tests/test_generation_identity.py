"""Changing generation inputs invalidates the right stage without fetching source again."""

import json

import pytest

from yt2zh import quality, review, wavutil
from yt2zh.backends.base import Backends
from yt2zh.backends.mock import MockASRBackend, MockTTSBackend, MockTranslateBackend
from yt2zh.errors import StageError
from yt2zh.generation_identity import GENERATION_STAGES, generation_fingerprint
from yt2zh.job import JobRunner
from yt2zh.schemas import JobOptions, Segment


def _job(tmp_path, *, reference=None):
    source = tmp_path / "original.wav"
    wavutil.write_wav(source, wavutil.sine(2))
    calls = {"asr": 0, "translate": 0, "tts": 0, "synthesis_tts": 0}
    class ASR(MockASRBackend):
        def transcribe(self, *args):
            calls["asr"] += 1
            return super().transcribe(*args)
    class Translator(MockTranslateBackend):
        def translate(self, *args):
            calls["translate"] += 1
            return super().translate(*args)
    class TTS(MockTTSBackend):
        def synthesize(self, *args):
            calls["tts"] += 1
            if args[1].parent.name == '05_audio':
                calls['synthesis_tts'] += 1
            return super().synthesize(*args)
    options = JobOptions(mock=True, clone_voice=reference is not None, output="wav",
                         voice_ref_path=str(reference) if reference else None,
                         voice_ref_text="参考文字" if reference else None)
    backends = Backends(ASR(), Translator(), TTS(), rewriter=MockTranslateBackend())
    runner = JobRunner(str(source), options, backends, tmp_path / "jobs")
    assert runner.run(str(source)).state == "done"
    return runner, source, calls


@pytest.mark.parametrize("role,first", [("asr", "transcribe"), ("translate", "translate"),
                                      ("tts", "synthesize"), ("rewrite", "align")])
def test_model_change_invalidates_only_related_generation_and_keeps_source(tmp_path, role, first):
    runner, source, calls = _job(tmp_path)
    source_before = (runner.job_dir / "01_source.wav").read_bytes()
    source_stamp = review.stamp(runner.job_dir, "01_source.wav")
    runner.options.services.roles[role].model_id = "changed-model"
    runner._save()
    index = GENERATION_STAGES.index(first)
    assert runner._stage_done("download")
    assert all(runner._stage_done(stage) for stage in GENERATION_STAGES[:index])
    assert all(not runner._stage_done(stage) for stage in GENERATION_STAGES[index:])
    assert review.result_state(runner.job_dir)["state"] == "stale"
    prior_calls = dict(calls)
    assert runner.run(str(source)).state == "done"
    assert all(runner._stage_done(stage) for stage in GENERATION_STAGES)
    assert review.stamp(runner.job_dir, "01_source.wav") == source_stamp
    assert (runner.job_dir / "01_source.wav").read_bytes() == source_before
    assert calls["asr"] == prior_calls["asr"] + (role == "asr")
    if role == "tts":
        assert calls["tts"] > prior_calls["tts"]
    previous = review.result_state(runner.job_dir)["previous"]
    assert previous is not None and (runner.job_dir / previous["outputs"]["audio"]).exists()


@pytest.mark.parametrize("field,value", [("name", "New display name"), ("credential_env", "OTHER_TEST_KEY"),
                                        ("timeout", 45), ("audio_timeout", 120),
                                        ("connect_timeout", 8), ("concurrency", 2),
                                        ("max_upload_bytes", 5 * 1024 * 1024), ("discovery", "disabled")])
def test_transport_or_labels_do_not_invalidate_generation(tmp_path, field, value):
    runner, source, calls = _job(tmp_path)
    original = dict(calls)
    profile = runner.options.services.profile("tts")
    setattr(profile, field, value)
    runner._save()
    assert all(runner._stage_done(stage) for stage in GENERATION_STAGES)
    assert runner.run(str(source)).state == "done" and calls == original
    assert review.result_state(runner.job_dir)["state"] == "current"


def test_output_format_only_invalidates_mux(tmp_path):
    runner, source, calls = _job(tmp_path)
    runner.options.output = "m4a"
    runner._save()
    assert all(runner._stage_done(stage) for stage in GENERATION_STAGES[:-1])
    assert not runner._stage_done("mux")
    before = dict(calls)
    assert runner.run(str(source)).state == "done" and calls == before


def test_subtitle_layout_upgrade_rebuilds_only_mux(tmp_path, monkeypatch):
    from yt2zh import generation_identity

    current_rule = generation_identity.SUBTITLE_CUES_VERSION
    with monkeypatch.context() as old:
        old.setattr(generation_identity, "SUBTITLE_CUES_VERSION", 2)
        runner, source, calls = _job(tmp_path)
    assert current_rule > 2
    assert all(runner._stage_done(stage) for stage in GENERATION_STAGES[:-1])
    assert not runner._stage_done("mux")
    assert review.result_state(runner.job_dir)["state"] == "stale"
    before = calls.copy()
    assert runner.run(str(source)).state == "done"
    assert calls == before
    assert review.result_state(runner.job_dir)["state"] == "current"


def test_context_output_change_invalidates_translation_not_asr_or_source(tmp_path):
    runner, source, calls = _job(tmp_path)
    fingerprints = {role: runner.options.services.role_fingerprint(role) for role in runner.options.services.roles}
    source_before = (runner.job_dir / "01_source.wav").read_bytes()
    runner.options.services.roles["translate"].context_output = "prompt_json"
    runner._save()
    assert runner._stage_done("download") and runner._stage_done("transcribe")
    assert all(not runner._stage_done(stage) for stage in GENERATION_STAGES[1:])
    assert all(runner.options.services.role_fingerprint(role) == fingerprints[role] for role in ("asr", "tts", "rewrite"))
    before = dict(calls)
    assert runner.run(str(source)).state == "done"
    assert calls["asr"] == before["asr"] and calls["translate"] > before["translate"]
    assert (runner.job_dir / "01_source.wav").read_bytes() == source_before
    assert runner._stage_done("mux")


@pytest.mark.parametrize("rule,old,new,first", [
    ("TRANSCRIPTION_PROCESSING_VERSION", 5, 6, "transcribe"),
    ("TTS_PROCESSING_VERSION", 2, 3, "synthesize"),
])
def test_new_audio_rules_invalidate_affected_work_and_preserve_source(tmp_path, monkeypatch, rule, old, new, first):
    from yt2zh import generation_identity
    monkeypatch.setattr(generation_identity, rule, old)
    runner, source, calls = _job(tmp_path)
    original = {name: (runner.job_dir / name).read_bytes()
                for name in ("01_source.wav", "03_transcript.json", "04_translation.json")}
    before = dict(calls)
    monkeypatch.setattr(generation_identity, rule, new)
    index = GENERATION_STAGES.index(first)
    assert runner._stage_done("download")
    assert all(runner._stage_done(stage) for stage in GENERATION_STAGES[:index])
    assert all(not runner._stage_done(stage) for stage in GENERATION_STAGES[index:])
    assert runner.run(str(source)).state == "done"
    assert (runner.job_dir / "01_source.wav").read_bytes() == original["01_source.wav"]
    assert calls["tts"] > before["tts"]
    if first == "synthesize":
        assert calls["asr"] == before["asr"] and calls["translate"] == before["translate"]
        assert all((runner.job_dir / name).read_bytes() == original[name]
                   for name in ("03_transcript.json", "04_translation.json"))
    else:
        assert calls["asr"] > before["asr"] and calls["translate"] > before["translate"]


def test_translation_processing_version_invalidates_translation_and_downstream_only(tmp_path, monkeypatch):
    from yt2zh import generation_identity

    monkeypatch.setattr(generation_identity, "TRANSLATION_PROCESSING_VERSION", 6)
    runner, source, calls = _job(tmp_path)
    source_before = (runner.job_dir / "01_source.wav").read_bytes()
    source_stamp = review.stamp(runner.job_dir, "01_source.wav")
    asr_before = (runner.job_dir / "03_transcript.json").read_bytes()
    fingerprints = {role: runner.options.services.role_fingerprint(role) for role in runner.options.services.roles}
    before = dict(calls)

    monkeypatch.setattr(generation_identity, "TRANSLATION_PROCESSING_VERSION", 7)
    assert runner._stage_done("download") and runner._stage_done("transcribe")
    assert all(not runner._stage_done(stage) for stage in GENERATION_STAGES[1:])
    assert review.result_state(runner.job_dir)["state"] == "stale"
    assert runner.run(str(source)).state == "done"

    assert calls["asr"] == before["asr"] and calls["translate"] > before["translate"]
    assert calls["tts"] > before["tts"]
    assert (runner.job_dir / "01_source.wav").read_bytes() == source_before
    assert review.stamp(runner.job_dir, "01_source.wav") == source_stamp
    assert (runner.job_dir / "03_transcript.json").read_bytes() == asr_before
    assert all(runner.options.services.role_fingerprint(role) == fingerprints[role] for role in fingerprints)
    assert all(runner._stage_done(stage) for stage in GENERATION_STAGES)


@pytest.mark.parametrize("old_alignment", [18, 21, None])
def test_alignment_policy_upgrade_invalidates_only_alignment_and_mux(tmp_path, monkeypatch, old_alignment):
    import copy
    from yt2zh import generation_identity
    runner, source, calls = _job(tmp_path)
    captured = {}
    original = generation_identity._digest
    def capture(value):
        if isinstance(value, dict) and "rules" in value:
            captured[value["stage"]] = copy.deepcopy(value)
        return original(value)
    monkeypatch.setattr(generation_identity, "_digest", capture)
    receipts = review.read_json(runner.job_dir / review.RECEIPTS)
    for stage in ("align", "mux"):
        generation_identity.generation_fingerprint(runner.job_dir, stage, runner.options)
        old = captured[stage]
        assert old["rules"]["alignment"] == generation_identity.ALIGNMENT_PROCESSING_VERSION
        assert old["rules"]["translation_prompt"] == generation_identity.TRANSLATION_PROCESSING_VERSION
        if old_alignment is None:
            # Receipts made before the local filter-tail placement fix.
            assert old["rules"].pop("alignment_placement") == 1
        else:
            old["rules"]["alignment"] = old_alignment
        receipts["stages"][stage]["generation"] = original(old)
    review.atomic_json(runner.job_dir / review.RECEIPTS, receipts)
    assert all(runner._stage_done(stage) for stage in ("download", "transcribe", "translate", "synthesize"))
    assert not runner._stage_done("align") and not runner._stage_done("mux")
    before = dict(calls)
    source_before = (runner.job_dir / "01_source.wav").read_bytes()
    synthesis_before = (runner.job_dir / "05_synthesis.json").read_bytes()
    audio_before = {path: path.read_bytes() for path in (runner.job_dir / "05_audio").glob("*.wav")}
    assert runner.run(str(source)).state == "done"
    assert calls["asr"] == before["asr"] and calls["translate"] == before["translate"]
    assert calls['synthesis_tts'] == before['synthesis_tts']
    assert (runner.job_dir / "01_source.wav").read_bytes() == source_before
    assert (runner.job_dir / "05_synthesis.json").read_bytes() == synthesis_before
    assert all(path.read_bytes() == content for path, content in audio_before.items())
    assert runner._stage_done("align") and runner._stage_done("mux")


def test_reference_content_change_regenerates_tts_but_not_source_or_text(tmp_path):
    reference = tmp_path / "reference.wav"
    wavutil.write_wav(reference, wavutil.sine(5))
    runner, source, calls = _job(tmp_path, reference=reference)
    old = dict(calls)
    original_audio = (runner.job_dir / "01_source.wav").read_bytes()
    old_generation = review.read_json(runner.job_dir / review.RECEIPTS)["stages"]["synthesize"]["generation"]
    wavutil.write_wav(reference, wavutil.sine(5, freq=550))
    assert runner._stage_done("transcribe") and runner._stage_done("translate")
    assert not runner._stage_done("synthesize") and not runner._stage_done("align")
    assert runner.run(str(source)).state == "done"
    assert calls["asr"] == old["asr"] and calls["translate"] == old["translate"]
    assert calls["tts"] > old["tts"] and (runner.job_dir / "01_source.wav").read_bytes() == original_audio
    assert review.read_json(runner.job_dir / review.RECEIPTS)["stages"]["synthesize"]["generation"] != old_generation


def test_reference_text_change_invalidates_synthesis_only(tmp_path):
    reference = tmp_path / "reference.wav"
    wavutil.write_wav(reference, wavutil.sine(5))
    runner, _, _ = _job(tmp_path, reference=reference)
    runner.options.voice_ref_text = "另一份参考原文"
    runner._save()
    assert runner._stage_done("translate") and not runner._stage_done("synthesize")
    assert review.result_state(runner.job_dir)["state"] == "stale"


def test_reference_frame_range_invalidates_only_voice_and_downstream(tmp_path):
    reference = tmp_path / "reference.wav"
    wavutil.write_wav(reference, wavutil.sine(3) + wavutil.sine(3, freq=550))
    runner, source, calls = _job(tmp_path, reference=reference)
    old = dict(calls)
    source_bytes = (runner.job_dir / "01_source.wav").read_bytes()
    fingerprints = {s: generation_fingerprint(runner.job_dir, s, runner.options) for s in GENERATION_STAGES}
    runner.options.voice_ref_start_frame, runner.options.voice_ref_end_frame = 48001, 80001
    runner._save()
    for stage in GENERATION_STAGES:
        same = fingerprints[stage] == generation_fingerprint(runner.job_dir, stage, runner.options)
        assert same == (stage in {"transcribe", "translate"})
    assert runner._stage_done("transcribe") and runner._stage_done("translate")
    assert not runner._stage_done("synthesize") and review.result_state(runner.job_dir)["state"] == "stale"
    assert runner.run(str(source)).state == "done"
    assert calls["asr"] == old["asr"] and calls["translate"] == old["translate"]
    assert calls["tts"] > old["tts"] and (runner.job_dir / "01_source.wav").read_bytes() == source_bytes


def test_reference_preview_token_is_not_a_new_generation_input(tmp_path):
    reference = tmp_path / "reference.wav"
    wavutil.write_wav(reference, wavutil.sine(3))
    runner, _, _ = _job(tmp_path, reference=reference)
    before = {s: generation_fingerprint(runner.job_dir, s, runner.options) for s in GENERATION_STAGES}
    runner.options.voice_ref_token = "a" * 64
    assert {s: generation_fingerprint(runner.job_dir, s, runner.options) for s in GENERATION_STAGES} == before


def test_tts_cache_requires_matching_generation_not_only_matching_text(tmp_path):
    audio = tmp_path / "seg.wav"
    wavutil.write_wav(audio, wavutil.sine(1))
    seg = Segment(id=1, start=0, end=1, text="source", text_zh="中文", tts_status="generated")
    quality.cache_receipt(audio, seg, "中文", "a" * 64)
    assert quality.cache_current(audio, "中文", "a" * 64)
    assert not quality.cache_current(audio, "中文", "b" * 64)
    quality.restore_cache(audio, seg, "中文", "b" * 64)
    assert seg.tts_status == "cached_unverified" and "TTS_CACHE_UNVERIFIED" in seg.quality_flags


@pytest.mark.parametrize("flags", [[{}], [None], ["UNRECOGNIZED_FLAG"]])
def test_malformed_tts_cache_flags_cannot_be_reused_or_confirmed(tmp_path, flags):
    path = tmp_path / "seg.wav"
    wavutil.write_wav(path, wavutil.sine(1))
    segment = Segment(id=1, start=0, end=1, text="source", text_zh="中文", tts_status="generated")
    quality.cache_receipt(path, segment, "中文", "a" * 64)
    receipt = review.read_json(path.with_suffix(".quality.json"))
    receipt["quality_flags"] = flags
    review.atomic_json(path.with_suffix(".quality.json"), receipt)
    assert not quality.cache_current(path, "中文", "a" * 64)
    quality.restore_cache(path, segment, "中文", "a" * 64)
    assert segment.tts_status == "cached_unverified"
    assert quality.SEVERITIES["TTS_CACHE_UNVERIFIED"] == "unknown"


def test_direct_synthesis_does_not_reuse_audio_after_model_change(ctx_factory):
    from yt2zh.stages import synthesize
    from yt2zh.schemas import TranslationArtifact
    ctx = ctx_factory(options=JobOptions(mock=True, clone_voice=False, output="wav"))
    document = TranslationArtifact(segments=[Segment(id=1, start=0, end=3, text="source", text_zh="中文")])
    (ctx.job_dir / "04_translation.json").write_text(document.model_dump_json())
    calls = []
    actual = ctx.backends.tts.synthesize
    def counted(*args):
        calls.append(1)
        return actual(*args)
    ctx.backends.tts.synthesize = counted
    synthesize.run(ctx)
    synthesize.run(ctx)
    assert len(calls) == 1
    ctx.options.services.roles["tts"].model_id = "different-tts"
    synthesize.run(ctx)
    assert len(calls) == 2


@pytest.mark.parametrize("field", ["config_version", "services"])
def test_old_saved_job_configuration_is_rejected_without_mutating_job(tmp_path, field):
    runner, _, _ = _job(tmp_path)
    raw = json.loads(runner.status_path.read_text())
    raw["options"].pop(field)
    runner.status_path.write_text(json.dumps(raw))
    before = runner.status_path.read_bytes()
    with pytest.raises(StageError) as error:
        JobRunner.from_existing(runner.job_dir, runner.backends)
    assert error.value.code == "CONFIG_VERSION_UNSUPPORTED"
    assert runner.status_path.read_bytes() == before


def test_receipt_cannot_be_current_if_generation_field_missing(tmp_path):
    runner, _, _ = _job(tmp_path)
    receipts = review.read_json(runner.job_dir / review.RECEIPTS)
    receipts["stages"]["synthesize"].pop("generation")
    review.atomic_json(runner.job_dir / review.RECEIPTS, receipts)
    assert not runner._stage_done("synthesize")


def test_source_content_and_prompt_changes_are_generation_inputs(tmp_path):
    runner, _, _ = _job(tmp_path)
    first = generation_fingerprint(runner.job_dir, "transcribe", runner.options)
    runner.options.services.roles["asr"].prompt = "terminology hint"
    assert generation_fingerprint(runner.job_dir, "transcribe", runner.options) != first
    runner.options.services.roles["asr"].prompt = None
    wavutil.write_wav(runner.job_dir / "01_source.wav", wavutil.sine(2, freq=700))
    assert generation_fingerprint(runner.job_dir, "transcribe", runner.options) != first


@pytest.mark.parametrize("field,first", [("asr_max_chars", "transcribe"),
                                       ("translation_max_chars", "translate"),
                                       ("max_chars_per_line", "mux")])
def test_segmentation_translation_length_and_subtitle_layout_are_independent(tmp_path, field, first):
    runner, _, _ = _job(tmp_path)
    setattr(runner.options, field, 24)
    runner._save()
    index = GENERATION_STAGES.index(first)
    assert all(runner._stage_done(stage) for stage in GENERATION_STAGES[:index])
    assert all(not runner._stage_done(stage) for stage in GENERATION_STAGES[index:])


def test_cas_edit_then_resume_preserves_saved_text_and_does_not_translate_again(tmp_path):
    runner, source, calls = _job(tmp_path)
    document = review.load_document(runner.job_dir)
    edits = [{"id": segment["id"], "text_zh": "人工校正后的文字"} for segment in document["segments"]]
    before = dict(calls)
    review.save_review(runner.job_dir, review.revision(runner.job_dir), edits)
    assert runner._stage_done("translate") and not runner._stage_done("synthesize")
    assert runner.run(str(source)).state == "done"
    assert calls["translate"] == before["translate"] and calls["asr"] == before["asr"]
    assert all(segment["text_zh"] == "人工校正后的文字" for segment in review.load_document(runner.job_dir)["segments"])


def test_cas_edit_keeps_single_translation_commit_provenance(tmp_path, monkeypatch):
    runner, _, _ = _job(tmp_path)
    original = review.atomic_json
    writes = []
    def observed(path, value):
        writes.append(path.name)
        return original(path, value)
    monkeypatch.setattr(review, "atomic_json", observed)
    document = review.load_document(runner.job_dir)
    review.save_review(runner.job_dir, review.revision(runner.job_dir),
                       [{"id": seg["id"], "text_zh": "改稿"} for seg in document["segments"]])
    assert writes == [review.TRANSLATION]
    assert runner._stage_done("translate")


def test_source_picture_changes_are_detected_even_with_identical_decoded_audio(tmp_path):
    runner, _, _ = _job(tmp_path)
    (runner.job_dir / "01_source.mp4").write_bytes(b"synthetic video identity A")
    before = generation_fingerprint(runner.job_dir, "transcribe", runner.options)
    (runner.job_dir / "01_source.mp4").write_bytes(b"synthetic video identity B")
    assert generation_fingerprint(runner.job_dir, "transcribe", runner.options) != before
