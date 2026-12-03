"""Clone-reference transcripts cannot inherit the video ASR's language or prompt."""

import json

import pytest

from conftest import make_test_wav
from test_synthesize import _ctx, _receipt
from yt2zh import generation_identity, review, quality
from yt2zh.backends.base import ReferenceASRBackend
from yt2zh.backends.cloud_client import OpenAIClient, OpenAICompatibleClient, SiliconFlowClient
from yt2zh.backends.omlx_asr import OmlxASR
from yt2zh.backends.mock import MockASRBackend
from yt2zh.backends.omlx_client import OmlxClient, OmlxError
from yt2zh.backends.omlx_tts import OmlxTTS
from yt2zh.errors import StageError
from yt2zh.schemas import JobOptions, Segment
from yt2zh.stages import synthesize


def test_mock_has_an_explicit_simulated_reference_contract(tmp_path):
    audio = make_test_wav(tmp_path / "synthetic-reference.wav", 3)
    backend = MockASRBackend()
    assert isinstance(backend, ReferenceASRBackend)
    assert backend.transcribe_reference(audio) == backend.transcribe(audio)


@pytest.mark.parametrize("client_type", [OmlxClient, OpenAIClient, OpenAICompatibleClient, SiliconFlowClient])
def test_reference_wire_has_no_language_or_prompt_and_main_request_keeps_both(tmp_path, client_type):
    """Exercise each real dialect's multipart builder without opening a socket."""
    audio = make_test_wav(tmp_path / "chinese-reference.wav", 3)
    client = client_type(base_url="http://localhost:9876/v1", api_key="")
    posts = []
    def post(path, fields, files, **kwargs):
        posts.append((path, dict(fields), files))
        return {"text": "这是独立中文参考。", "language": "Chinese"}
    client._post_multipart = post
    asr = OmlxASR(client=client, language="en", prompt="AI, language models, agents, reasoning")
    assert isinstance(asr, ReferenceASRBackend)

    reference = asr.transcribe_reference(audio)
    assert reference[0].text == "这是独立中文参考。"
    assert posts[0][0] == "/audio/transcriptions"
    assert "language" not in posts[0][1] and "prompt" not in posts[0][1]
    assert posts[0][2][0][2] == audio.read_bytes()
    if client_type is SiliconFlowClient:
        with pytest.raises(OmlxError, match="未声明 language/prompt"):
            asr.transcribe(audio)
        assert len(posts) == 1
        assert asr.language == "en" and asr.prompt == "AI, language models, agents, reasoning"
        return
    main = asr.transcribe(audio)
    assert main[0].text == reference[0].text
    assert posts[1][1]["language"] == "en"
    assert posts[1][1]["prompt"] == "AI, language models, agents, reasoning"
    assert asr.language == "en" and asr.prompt == posts[1][1]["prompt"]


class BiasedClient:
    def __init__(self, failure=None):
        self.calls = []
        self.failure = failure

    def audio_transcriptions(self, audio, model, **kwargs):
        self.calls.append((audio, audio.read_bytes(), kwargs))
        if self.failure:
            raise self.failure
        # A strong source prompt replaces the clip's true transcript, as the
        # real 45-second failure did. The fake has explicit waveform identity.
        return {"text": kwargs.get("prompt", "Excellent. I might speedrun through this.")}


def test_synthesis_uses_unbiased_transcript_of_the_exact_reference_waveform(ctx_factory):
    client = BiasedClient()
    asr = OmlxASR(client=client, language="en", prompt="AI, language models, agents, reasoning.")
    ctx, _, tts = _ctx(ctx_factory, options=JobOptions(mock=False), asr=asr,
        transcript=[Segment(id=1, start=0, end=16,
                            text="Excellent. I might speedrun through this.")])
    source = (ctx.job_dir / "01_source.wav").read_bytes()

    synthesize.run(ctx)

    assert len(client.calls) == 1
    ref_path, uploaded, params = client.calls[0]
    assert ref_path == ctx.job_dir / "05_ref.wav"
    assert "language" not in params and "prompt" not in params
    assert tts.calls[0][2] == uploaded
    assert tts.calls[0][1] == _receipt(ctx)["ref_text"] == "Excellent. I might speedrun through this."
    assert tts.calls[0][1] != asr.prompt
    assert (ctx.job_dir / "01_source.wav").read_bytes() == source
    assert any("独立参考识别" in row.get("message", "") or "独立识别" in row.get("message", "")
               for row in ctx_factory.events)


def test_production_backend_missing_unbiased_reference_contract_cannot_reuse_biased_transcribe(ctx_factory):
    ctx, asr, tts = _ctx(ctx_factory, options=JobOptions(mock=False))

    synthesize.run(ctx)

    assert not asr.calls
    assert tts.calls[0][:2] == (None, None)
    assert _receipt(ctx) == {"ref_audio": None, "ref_text": None}
    artifact = json.loads((ctx.job_dir / "05_synthesis.json").read_text())
    assert "VOICE_REFERENCE_UNAVAILABLE" in artifact["segments"][0]["quality_flags"]
    assert not (ctx.job_dir / "05_ref.wav").exists()


def test_unknown_reference_post_stops_before_tts_and_cannot_fallback_to_main_asr(ctx_factory):
    client = BiasedClient(OmlxError("response lost", execution_state="unknown"))
    ctx, _, tts = _ctx(ctx_factory, options=JobOptions(mock=False),
                       asr=OmlxASR(client=client, language="en", prompt="bias"))

    with pytest.raises(StageError) as failure:
        synthesize.run(ctx)

    assert getattr(failure.value, "code", None) == "REQUEST_RESULT_UNKNOWN"
    assert len(client.calls) == 1 and not tts.calls
    assert not (ctx.job_dir / "05_ref.wav").exists()
    assert not (ctx.job_dir / synthesize.VOICE_REF_NAME).exists()


def test_empty_independent_reference_blocks_base_clone_before_any_tts_post(ctx_factory):
    class EmptyReference(BiasedClient):
        speech_calls = 0
        def audio_transcriptions(self, audio, model, **kwargs):
            self.calls.append((audio, audio.read_bytes(), kwargs))
            return {"text": ""}
        def audio_speech(self, *args, **kwargs):
            self.speech_calls += 1
            raise AssertionError("empty reference cannot submit clone inference")
    client = EmptyReference()
    ctx, _, _ = _ctx(ctx_factory, options=JobOptions(mock=False),
                     asr=OmlxASR(client=client, language="en", prompt="biased terms"),
                     tts=OmlxTTS(model="Qwen3-TTS-12Hz-1.7B-Base-8bit", client=client, language="zh"))

    with pytest.raises(StageError) as failure:
        synthesize.run(ctx)

    assert failure.value.code == "VOICE_REFERENCE_REQUIRED"
    assert 1 <= len(client.calls) <= 3 and client.speech_calls == 0
    assert len({uploaded for _, uploaded, _ in client.calls}) == len(client.calls)
    assert not (ctx.job_dir / "05_synthesis.json").exists()
    assert not (ctx.job_dir / synthesize.VOICE_REF_NAME).exists()
    assert not list((ctx.job_dir / "05_audio").glob("*.wav"))


def test_reference_rule_change_invalidates_synthesis_receipt_but_keeps_transcript_and_source(ctx_factory, monkeypatch):
    ctx, _, _ = _ctx(ctx_factory)
    synthesize.run(ctx)
    review.record_stage(ctx.job_dir, "synthesize", ctx.options)
    assert review.stage_current(ctx.job_dir, "synthesize", ctx.options)
    stages = ("transcribe", "translate", "synthesize", "align", "mux")
    current = {stage: generation_identity.generation_fingerprint(ctx.job_dir, stage, ctx.options)
               for stage in stages}
    assert generation_identity.REFERENCE_PROCESSING_VERSION == 5
    source = (ctx.job_dir / "01_source.wav").read_bytes()
    monkeypatch.setattr(generation_identity, "REFERENCE_PROCESSING_VERSION", 4)
    old = {stage: generation_identity.generation_fingerprint(ctx.job_dir, stage, ctx.options)
           for stage in stages}
    assert old["transcribe"] == current["transcribe"] and old["translate"] == current["translate"]
    assert all(old[stage] != current[stage] for stage in ("synthesize", "align", "mux"))
    assert not review.stage_current(ctx.job_dir, "synthesize", ctx.options)
    assert (ctx.job_dir / "01_source.wav").read_bytes() == source
