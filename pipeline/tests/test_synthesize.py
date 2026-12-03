"""克隆参考匹配/取消/质量阻断：合成 PCM 与内存 fake 后端，不访问 oMLX。"""
from __future__ import annotations

import json
from array import array
import wave

import pytest

from yt2zh import wavutil, reference_audio
from yt2zh.backends.base import Backends
from yt2zh.backends.mock import MockTTSBackend, MockTranslateBackend
from yt2zh.backends.omlx_client import OmlxError
from yt2zh.backends.omlx_tts import OmlxTTS
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.schemas import JobOptions, Segment, SynthesisArtifact, TranscriptArtifact, TranslationArtifact, Word
from yt2zh.stages import synthesize
from conftest import make_test_wav


class ClipASR:
    def __init__(self, text="最终短音频的精确参考文字", cancel=None, failure=None):
        self.text, self.cancel, self.failure = text, cancel, failure
        self.calls = []

    def transcribe(self, audio):
        duration = wavutil.wav_duration(audio)
        self.calls.append((audio, duration, audio.read_bytes()))
        if self.cancel: self.cancel()
        if self.failure: raise self.failure
        return [Segment(id=1, start=0, end=duration, text=self.text)] if self.text else []


class RecordingTTS(MockTTSBackend):
    def __init__(self):
        super().__init__()
        self.calls = []

    def synthesize(self, text, out_path, ref_audio, ref_text):
        self.calls.append((ref_audio, ref_text, ref_audio.read_bytes() if ref_audio else None))
        return super().synthesize(text, out_path, ref_audio, ref_text)


def _ctx(ctx_factory, *, options=None, asr=None, tts=None, transcript=None, seconds=16):
    asr, tts = asr or ClipASR(), tts or RecordingTTS()
    ctx = ctx_factory(options=options or JobOptions(mock=True, clone_voice=True),
                      backends=Backends(asr=asr, translator=MockTranslateBackend(), tts=tts))
    make_test_wav(ctx.job_dir / "01_source.wav", seconds)
    transcript = transcript or [Segment(id=1, start=0, end=seconds,
        text="全文有很多词，最终短音频的精确参考文字，但没有可靠词时间")]
    (ctx.job_dir / "03_transcript.json").write_text(TranscriptArtifact(segments=transcript).model_dump_json())
    segments = [Segment(id=1, start=0, end=3, text="Test.", text_zh="合成测试。")]
    (ctx.job_dir / "04_translation.json").write_text(TranslationArtifact(segments=segments).model_dump_json())
    return ctx, asr, tts


def _receipt(ctx):
    return json.loads((ctx.job_dir / synthesize.VOICE_REF_NAME).read_text())


def test_no_word_timestamps_recognizes_the_actual_final_short_clip(ctx_factory):
    ctx, asr, tts = _ctx(ctx_factory)
    synthesize.run(ctx)
    reference = _receipt(ctx)
    assert len(asr.calls) == 1 and asr.calls[0][1] == 8
    assert asr.calls[0][0].name == "05_ref.wav"
    assert reference["ref_text"] == asr.text
    assert tts.calls[0][1] == asr.text and tts.calls[0][2] == asr.calls[0][2]
    assert reference["ref_text"] != "全文有很多词，但没有可靠词时间"


def test_source_text_review_does_not_silently_replace_independent_reference_or_redo_tts(ctx_factory):
    from yt2zh import review, source_review
    from yt2zh.segment_audio_cache import reference_identity
    from yt2zh.stages import translate
    ctx, asr, tts = _ctx(ctx_factory)
    translate.run(ctx)
    saved_chinese = review.load_document(ctx.job_dir)["segments"][0]["text_zh"]
    synthesize.run(ctx)
    assert len(asr.calls) == len(tts.calls) == 1
    identity = reference_identity(ctx)
    original_reference = (ctx.job_dir / "05_ref.wav").read_bytes()
    original_metadata = (ctx.job_dir / synthesize.VOICE_REF_NAME).read_bytes()
    original_asr = (ctx.job_dir / "03_transcript.json").read_bytes()
    current = source_review.get_source_review(ctx.job_dir)
    source_review.save_source_review(ctx.job_dir, current["revision"], current["translation_revision"],
                                    [{"id": 1, "text": "Source wording explicitly corrected for translation."}])
    translate.run(ctx)
    current_translation = review.get_review(ctx.job_dir)
    review.save_review(ctx.job_dir, current_translation["revision"], [{"id": 1, "text_zh": saved_chinese}])
    assert reference_identity(ctx) == identity
    (ctx.job_dir / "05_ref.wav").unlink()
    for path in (ctx.job_dir / "05_audio").glob("*.wav"): path.unlink()
    synthesize.run(ctx)
    assert len(asr.calls) == len(tts.calls) == 1
    assert (ctx.job_dir / "05_ref.wav").read_bytes() == original_reference
    assert (ctx.job_dir / synthesize.VOICE_REF_NAME).read_bytes() == original_metadata
    assert (ctx.job_dir / "03_transcript.json").read_bytes() == original_asr


def test_no_words_selects_an_actual_audible_window_after_leading_silence(ctx_factory):
    ctx, asr, _ = _ctx(ctx_factory)
    samples = array("h", wavutil.silence(8)); samples.extend(wavutil.sine(8))
    wavutil.write_wav(ctx.job_dir / "01_source.wav", samples)
    synthesize.run(ctx)
    assert len(asr.calls) == 1 and asr.calls[0][1] == 8
    _, extracted = wavutil.read_wav(ctx.job_dir / "05_ref.wav")
    assert extracted == wavutil.sine(8)
    assert any("[8.00s, 16.00s]" in event.get("message", "") for event in ctx_factory.events)


def test_word_crossing_reference_budget_is_not_included_in_reference_text(ctx_factory):
    words = [Word(start=i, end=i+1, text=f"w{i}") for i in range(6)]
    words.append(Word(start=6, end=14.5, text="crossing"))
    transcript = [Segment(id=1, start=0, end=16, text=" ".join(w.text for w in words), words=words)]
    ctx, asr, tts = _ctx(ctx_factory, transcript=transcript)
    synthesize.run(ctx)
    assert not asr.calls
    assert wavutil.wav_duration(ctx.job_dir / "05_ref.wav") == 6
    assert tts.calls[0][1] == "w0 w1 w2 w3 w4 w5" and "crossing" not in _receipt(ctx)["ref_text"]


def test_late_exact_eight_second_reference_uses_pcm_frames_and_complete_words(ctx_factory):
    # Real full-video failure: subtraction is 8.000000000000014, even though
    # the selected complete-word PCM range is exactly 128000 frames.
    boundaries = [126.42999999999999, *[127.43 + i for i in range(8)]]
    words = [Word(start=first, end=last, text=f"w{i}")
             for i, (first, last) in enumerate(zip(boundaries, boundaries[1:]))]
    text = " ".join(word.text for word in words)
    ctx, asr, tts = _ctx(ctx_factory, seconds=136, transcript=[
        Segment(id=1, start=boundaries[0], end=boundaries[-1], text=text, words=words)])
    picked = synthesize.pick_clone_reference(TranscriptArtifact.model_validate_json(
        (ctx.job_dir / "03_transcript.json").read_text()).segments)
    assert picked[1] - picked[0] > 8
    with wave.open(str(ctx.job_dir / "01_source.wav"), "rb") as source:
        first, last = round(picked[0] * source.getframerate()), round(picked[1] * source.getframerate())
        source.setpos(first)
        expected = source.readframes(last - first)
    synthesize.run(ctx)
    assert not asr.calls and len(tts.calls) == 1 and tts.calls[0][1] == text
    assert _receipt(ctx)["ref_text"] == text
    with wave.open(str(ctx.job_dir / "05_ref.wav"), "rb") as reference:
        assert reference.getnframes() == 128000
        assert reference.readframes(reference.getnframes()) == expected


@pytest.mark.parametrize("rate", [16000, 24000, 44100])
def test_one_pcm_frame_over_reference_budget_is_rejected_without_clamping(ctx_factory, rate):
    ctx = ctx_factory()
    source = ctx.job_dir / "reference.wav"
    wavutil.write_wav(source, wavutil.sine(9, sr=rate), sr=rate)
    target = ctx.job_dir / "05_ref.wav"
    with pytest.raises(ValueError, match="reference audio exceeds budget"):
        synthesize._slice_reference(ctx, source, .25, .25 + (8 * rate + 1) / rate,
                                    target, synthesize._reference_stamp(source))
    assert not target.exists() and not list(ctx.job_dir.glob(".yt2zh_ref_*"))


@pytest.mark.parametrize("rate", [16000, 24000, 44100])
def test_explicit_reference_frames_preserve_user_text_of_late_long_source(ctx_factory, rate):
    ctx, asr, tts = _ctx(ctx_factory)
    source = ctx.job_dir / "selected-long.wav"
    wavutil.write_wav(source, wavutil.silence(10, sr=rate) + wavutil.sine(9, sr=rate), sr=rate)
    first, last = 10 * rate + 1, 18 * rate + 1
    preview = reference_audio.inspect_reference(str(source), start_frame=first, end_frame=last)
    ctx.options.voice_ref_path = str(source)
    ctx.options.voice_ref_text = "The complete explicitly selected reference text."
    ctx.options.voice_ref_start_frame, ctx.options.voice_ref_end_frame = first, last
    ctx.options.voice_ref_token = preview["selection"]["token"]
    with wave.open(str(source), "rb") as audio:
        audio.setpos(first); expected = audio.readframes(last-first)
    synthesize.run(ctx)
    assert not asr.calls and tts.calls[0][1] == ctx.options.voice_ref_text
    with wave.open(str(ctx.job_dir / "05_ref.wav"), "rb") as audio:
        assert audio.getnframes() == last-first and audio.getframerate() == rate
        assert audio.readframes(last-first) == expected


def test_explicit_reference_without_text_recognizes_only_selected_pcm(ctx_factory):
    ctx, asr, tts = _ctx(ctx_factory)
    source = ctx.job_dir / "selected-long.wav"
    wavutil.write_wav(source, wavutil.silence(10) + wavutil.sine(3))
    ctx.options.voice_ref_path = str(source)
    ctx.options.voice_ref_start_frame, ctx.options.voice_ref_end_frame = 160001, 192007
    with wave.open(str(source), "rb") as audio:
        audio.setpos(160001); expected = audio.readframes(32006)
    synthesize.run(ctx)
    assert len(asr.calls) == len(tts.calls) == 1
    assert asr.calls[0][1] == 32006 / 16000 and tts.calls[0][1] == asr.text
    with wave.open(str(ctx.job_dir / "05_ref.wav"), "rb") as audio:
        assert audio.readframes(audio.getnframes()) == expected


def test_stale_preview_token_blocks_reference_cache_and_tts(ctx_factory):
    ctx, asr, tts = _ctx(ctx_factory)
    source = ctx.job_dir / "selected.wav"
    wavutil.write_wav(source, wavutil.sine(3))
    ctx.options.voice_ref_path = str(source); ctx.options.voice_ref_text = "Checked reference."
    ctx.options.voice_ref_token = reference_audio.inspect_reference(str(source))["selection"]["token"]
    synthesize.run(ctx)
    prior = (ctx.job_dir / "05_ref.wav").read_bytes()
    # Rewrite identical bytes: the old preview file version must not authorize
    # another run, even though reference/TTS semantic caches could still match.
    source.write_bytes(source.read_bytes())
    with pytest.raises(StageError) as caught: synthesize.run(ctx)
    assert caught.value.code == "VOICE_REFERENCE_CHANGED"
    assert not asr.calls and len(tts.calls) == 1
    assert (ctx.job_dir / "05_ref.wav").read_bytes() == prior


@pytest.mark.parametrize("invalid", ["out_of_bounds", "silent"])
def test_explicit_range_without_preview_token_cannot_fallback_to_preset(ctx_factory, invalid):
    ctx, asr, tts = _ctx(ctx_factory)
    source = ctx.job_dir / "selected.wav"
    samples = wavutil.silence(3) if invalid == "silent" else wavutil.sine(3)
    wavutil.write_wav(source, samples)
    ctx.options.voice_ref_path = str(source); ctx.options.voice_ref_text = "Selected reference."
    ctx.options.voice_ref_start_frame = 0
    ctx.options.voice_ref_end_frame = 48001 if invalid == "out_of_bounds" else 16000
    tts.supports_preset_voice = True
    with pytest.raises(StageError) as caught: synthesize.run(ctx)
    assert caught.value.code == "VOICE_REFERENCE_INVALID"
    assert not asr.calls and not tts.calls and not (ctx.job_dir / "05_ref.wav").exists()


def test_trusted_words_beyond_actual_audio_are_not_clamped_and_reused(ctx_factory):
    words = [Word(start=i, end=i+1, text=f"w{i}") for i in range(6)]
    ctx, asr, tts = _ctx(ctx_factory, seconds=3,
        transcript=[Segment(id=1, start=0, end=6, text=" ".join(w.text for w in words), words=words)])
    synthesize.run(ctx)
    assert not asr.calls and tts.calls[0][:2] == (None, None)
    assert _receipt(ctx) == {"ref_audio": None, "ref_text": None}


@pytest.mark.parametrize("partial_words", [True, False])
def test_restored_unreliable_words_recognize_actual_clip_instead_of_reusing_text(ctx_factory, partial_words):
    words = [Word(start=i, end=i+1, text=f"w{i}") for i in range(6)]
    text = " ".join(w.text for w in words)
    if partial_words:
        text = text.replace("w2", "w2 untimed")
    transcript = [Segment(id=1, start=0, end=8, text=text, words=words,
                          quality_flags=[] if partial_words else ["ASR_TIMING_ESTIMATED"])]
    ctx, asr, tts = _ctx(ctx_factory, transcript=transcript, asr=ClipASR(text=text))

    synthesize.run(ctx)

    assert len(asr.calls) == 1 and asr.calls[0][1] == 8
    assert tts.calls[0][1] == asr.text and tts.calls[0][2] == asr.calls[0][2]
    assert _receipt(ctx)["ref_text"] == asr.text


def test_explicit_short_reference_preserves_matching_supplied_text(ctx_factory, tmp_path):
    ref = make_test_wav(tmp_path / "manual.wav", 5)
    options = JobOptions(mock=True, voice_ref_path=str(ref), voice_ref_text="  用户给出的五秒参考文字  ")
    ctx, asr, tts = _ctx(ctx_factory, options=options)
    synthesize.run(ctx)
    assert not asr.calls
    assert tts.calls[0] == (ctx.job_dir / "05_ref.wav", "用户给出的五秒参考文字", ref.read_bytes())
    assert _receipt(ctx)["ref_text"] == "用户给出的五秒参考文字"


@pytest.mark.parametrize("seconds, supplied", [(5, None), (10, None), (10, "这是十秒完整音频的文字，不可配给八秒")])
def test_manual_reference_recognizes_final_clip_when_text_missing_or_audio_long(ctx_factory, tmp_path, seconds, supplied):
    ref = make_test_wav(tmp_path / "manual.wav", seconds)
    options = JobOptions(mock=True, voice_ref_path=str(ref), voice_ref_text=supplied)
    ctx, asr, tts = _ctx(ctx_factory, options=options)
    synthesize.run(ctx)
    assert len(asr.calls) == 1 and asr.calls[0][1] == min(seconds, 8)
    assert tts.calls[0][1] == asr.text and tts.calls[0][2] == asr.calls[0][2]
    assert _receipt(ctx)["ref_text"] == asr.text


def test_cancellation_during_reference_asr_cleans_slice_and_never_starts_tts(ctx_factory):
    canceled = [False]
    asr = ClipASR(cancel=lambda: canceled.__setitem__(0, True))
    ctx, _, tts = _ctx(ctx_factory, asr=asr)
    ctx.is_canceled = lambda: canceled[0]
    with pytest.raises(JobCanceledError): synthesize.run(ctx)
    assert len(asr.calls) == 1 and not tts.calls
    assert not (ctx.job_dir / "05_ref.wav").exists()
    assert not (ctx.job_dir / synthesize.VOICE_REF_NAME).exists()
    assert not list(ctx.job_dir.glob(".yt2zh_ref_*"))


def test_cancellation_before_reference_preparation_does_not_send_asr_or_tts(ctx_factory):
    ctx, asr, tts = _ctx(ctx_factory)
    ctx.is_canceled = lambda: True
    with pytest.raises(JobCanceledError): synthesize.run(ctx)
    assert not asr.calls and not tts.calls


def test_cancellation_while_reference_snapshot_is_written_cleans_owned_temp(ctx_factory, tmp_path):
    ref = make_test_wav(tmp_path / "manual.wav", 5)
    options = JobOptions(mock=True, voice_ref_path=str(ref), voice_ref_text="匹配参考文本")
    ctx, asr, tts = _ctx(ctx_factory, options=options)
    ctx.is_canceled = lambda: bool(list(ctx.job_dir.glob(".yt2zh_ref_*")))
    with pytest.raises(JobCanceledError): synthesize.run(ctx)
    assert not list(ctx.job_dir.glob(".yt2zh_ref_*"))
    assert not (ctx.job_dir / "05_ref.wav").exists() and not asr.calls and not tts.calls
    assert not (ctx.job_dir / synthesize.VOICE_REF_NAME).exists()


def test_selected_reference_change_during_preparation_is_not_paired_with_old_text(ctx_factory, tmp_path, monkeypatch):
    ref = make_test_wav(tmp_path / "manual.wav", 5)
    options = JobOptions(mock=True, voice_ref_path=str(ref), voice_ref_text="原始参考文本")
    ctx, asr, tts = _ctx(ctx_factory, options=options)
    original = synthesize.quality.audio_stats
    def inspect(path, is_canceled=None):
        result = original(path, is_canceled)
        if path == ref: wavutil.write_wav(ref, wavutil.sine(5, freq=880))
        return result
    monkeypatch.setattr(synthesize.quality, "audio_stats", inspect)
    synthesize.run(ctx)
    assert _receipt(ctx)["ref_audio"] is None and tts.calls[0][:2] == (None, None)
    assert not asr.calls and not (ctx.job_dir / "05_ref.wav").exists()


@pytest.mark.parametrize("failure", [OmlxError("合成错误"), None])
def test_unrecognized_reference_is_unavailable_with_quality_evidence(ctx_factory, failure):
    asr = ClipASR(text="", failure=failure)
    ctx, _, tts = _ctx(ctx_factory, asr=asr)
    synthesize.run(ctx)
    assert tts.calls[0][:2] == (None, None)
    assert _receipt(ctx)["ref_audio"] is None
    artifact = SynthesisArtifact.model_validate_json((ctx.job_dir / "05_synthesis.json").read_text())
    assert "VOICE_REFERENCE_UNAVAILABLE" in artifact.segments[0].quality_flags
    assert not (ctx.job_dir / "05_ref.wav").exists()


def test_base_without_reference_blocks_whole_stage_before_mass_silence(ctx_factory):
    class NoRequestClient:
        def audio_speech(self, *args, **kwargs):
            pytest.fail("no TTS request may precede a required clone reference")
    ctx, asr, _ = _ctx(ctx_factory, tts=OmlxTTS(client=NoRequestClient()))
    wavutil.write_wav(ctx.job_dir / "01_source.wav", wavutil.silence(16))
    segments = [Segment(id=i, start=i-1, end=i, text="source", text_zh="译文")
                for i in range(1, 264)]
    (ctx.job_dir / "04_translation.json").write_text(TranslationArtifact(segments=segments).model_dump_json())
    audio = ctx.job_dir / "05_audio"; audio.mkdir()
    previous = make_test_wav(audio / "previous.wav", 1).read_bytes()
    with pytest.raises(StageError) as error: synthesize.run(ctx)
    assert error.value.code == "VOICE_REFERENCE_REQUIRED" and error.value.stage == "synthesize"
    assert not asr.calls and list(audio.iterdir()) == [audio / "previous.wav"]
    assert (audio / "previous.wav").read_bytes() == previous
    assert not (ctx.job_dir / "05_synthesis.json").exists()
    assert not (ctx.job_dir / "05_synthesis_cache.json").exists()
    assert not (ctx.job_dir / synthesize.VOICE_REF_NAME).exists()


def test_missing_reference_keeps_real_preset_voice_fallback(ctx_factory):
    class Client:
        def __init__(self): self.calls = []
        def audio_speech(self, text, model, voice, out_path, extra_fields=None):
            self.calls.append((text, voice, extra_fields))
            make_test_wav(out_path, 1)
    client = Client()
    ctx, asr, _ = _ctx(ctx_factory, tts=OmlxTTS(
        model="Qwen3-TTS-1.7B-CustomVoice-8bit", voice="Cherry", client=client))
    wavutil.write_wav(ctx.job_dir / "01_source.wav", wavutil.silence(16))
    synthesize.run(ctx)
    assert not asr.calls and client.calls == [("合成测试。", "Cherry", None)]
    assert _receipt(ctx) == {"ref_audio": None, "ref_text": None}


@pytest.mark.parametrize("status", [400, 422])
def test_base_clone_rejection_keeps_silence_blocker_instead_of_preset_success(ctx_factory, status):
    class Client:
        def __init__(self): self.calls = []
        def audio_speech(self, text, model, voice, out_path, extra_fields=None):
            self.calls.append((voice, extra_fields))
            raise OmlxError("克隆被拒绝", status, clone_rejected=True)
    client = Client()
    ctx, _, _ = _ctx(ctx_factory, tts=OmlxTTS(client=client))
    synthesize.run(ctx)
    assert len(client.calls) == synthesize.MAX_RETRIES
    assert all(voice is None and fields.get("ref_audio") for voice, fields in client.calls)
    artifact = SynthesisArtifact.model_validate_json((ctx.job_dir / "05_synthesis.json").read_text())
    seg = artifact.segments[0]
    assert seg.tts_status == "silence_fallback" and "TTS_SILENCE_FALLBACK" in seg.quality_flags
    assert wavutil.rms(wavutil.read_wav(ctx.job_dir / seg.tts_path)[1]) == 0


class CandidateASR(ClipASR):
    def __init__(self, results):
        super().__init__()
        self.results = iter(results)

    def transcribe(self, audio):
        duration = wavutil.wav_duration(audio)
        self.calls.append((audio, duration, audio.read_bytes()))
        value = next(self.results)
        if isinstance(value, Exception): raise value
        return [Segment(id=1, start=0, end=duration, text=value)] if value else []


def _different_candidate_windows(ctx):
    samples = array("h")
    for frequency, seconds in [(220, 12), (440, 12), (660, 12), (880, 4)]:
        samples.extend(wavutil.sine(seconds, freq=frequency))
    source = ctx.job_dir / "01_source.wav"
    wavutil.write_wav(source, samples)
    return source.read_bytes()


@pytest.mark.parametrize("first_result", ["", "Unrelated hallucinated reference phrase."])
def test_completed_bad_reference_uses_a_distinct_actual_window(ctx_factory, first_result):
    expected = "最终短音频的精确参考文字"
    asr = CandidateASR([first_result, expected])
    ctx, _, tts = _ctx(ctx_factory, asr=asr, seconds=40)
    before = _different_candidate_windows(ctx)

    synthesize.run(ctx)

    assert len(asr.calls) == 2 and asr.calls[0][2] != asr.calls[1][2]
    assert all(call[1] == 8 for call in asr.calls)
    assert tts.calls[0][1:] == (expected, asr.calls[1][2])
    assert _receipt(ctx)["ref_text"] == expected
    assert any("[12.00s, 20.00s]" in row.get("message", "") for row in ctx_factory.events)
    assert (ctx.job_dir / "01_source.wav").read_bytes() == before


def test_reference_candidate_asr_has_a_three_distinct_input_limit(ctx_factory):
    asr = CandidateASR(["Unrelated hallucinated reference phrase."] * 3)
    ctx, _, tts = _ctx(ctx_factory, asr=asr, seconds=40)
    _different_candidate_windows(ctx)
    synthesize.run(ctx)
    assert len(asr.calls) == len({call[2] for call in asr.calls}) == 3
    assert tts.calls[0][:2] == (None, None)
    assert _receipt(ctx) == {"ref_audio": None, "ref_text": None}
    assert not (ctx.job_dir / "05_ref.wav").exists()


def test_identical_candidate_waveforms_are_not_resubmitted(ctx_factory):
    asr = CandidateASR([""])
    ctx, _, tts = _ctx(ctx_factory, asr=asr, seconds=40)
    # All regular and tail windows contain precisely the same PCM bytes.
    wavutil.write_wav(ctx.job_dir / "01_source.wav", wavutil.sine(4, freq=330) * 10)
    synthesize.run(ctx)
    assert len(asr.calls) == 1 and tts.calls[0][:2] == (None, None)
    assert not (ctx.job_dir / "05_ref.wav").exists()


def test_unknown_second_reference_stops_without_a_third_asr_or_tts(ctx_factory):
    asr = CandidateASR(["", OmlxError("response lost", execution_state="unknown")])
    ctx, _, tts = _ctx(ctx_factory, asr=asr, seconds=40)
    _different_candidate_windows(ctx)
    with pytest.raises(StageError) as error:
        synthesize.run(ctx)
    assert getattr(error.value, "code", None) == "REQUEST_RESULT_UNKNOWN"
    assert len(asr.calls) == 2 and not tts.calls
    assert not (ctx.job_dir / "05_ref.wav").exists()
    assert not (ctx.job_dir / synthesize.VOICE_REF_NAME).exists()


@pytest.mark.parametrize("changed", ["source", "reference"])
def test_audio_change_during_reference_asr_cannot_publish_old_text(ctx_factory, changed):
    class ChangingASR(ClipASR):
        def transcribe(self, audio):
            result = super().transcribe(audio)
            target = ctx.job_dir / "01_source.wav" if changed == "source" else audio
            wavutil.write_wav(target, wavutil.sine(8, freq=880))
            return result
    ctx, asr, tts = _ctx(ctx_factory, asr=ChangingASR())
    synthesize.run(ctx)
    assert len(asr.calls) == 1 and tts.calls[0][:2] == (None, None)
    assert _receipt(ctx) == {"ref_audio": None, "ref_text": None}
    assert not (ctx.job_dir / "05_ref.wav").exists()


def test_complete_timed_words_can_form_a_reference_across_short_cues():
    segments = []
    for cue in range(4):
        words = [Word(start=index, end=index + 1, text=f"w{index}")
                 for index in range(cue * 2, cue * 2 + 2)]
        segments.append(Segment(id=cue + 1, start=cue * 2, end=cue * 2 + 2,
                                text=" ".join(word.text for word in words), words=words))
    assert synthesize.pick_clone_reference(segments) == (0, 8, "w0 w1 w2 w3 w4 w5 w6 w7")


@pytest.mark.parametrize("barrier", ["missing", "estimated", "pause"])
def test_cross_cue_reference_never_bridges_unreliable_text_or_real_pause(barrier):
    def cue(start, words, identifier, **changes):
        timed = [Word(start=start + index, end=start + index + 1, text=word)
                 for index, word in enumerate(words)]
        return Segment(id=identifier, start=start, end=start + len(words),
                       text=" ".join(words), words=timed, **changes)
    first = cue(0, ["one", "two", "three"], 1)
    if barrier == "pause":
        segments = [first, cue(5, ["five", "six", "seven"], 2)]
    else:
        middle = cue(3, ["untimed"], 2,
                     quality_flags=["ASR_TIMING_ESTIMATED"] if barrier == "estimated" else [])
        if barrier == "missing": middle.words = []
        segments = [first, middle, cue(4, ["five", "six", "seven"], 3)]
    assert synthesize.pick_clone_reference(segments) is None
