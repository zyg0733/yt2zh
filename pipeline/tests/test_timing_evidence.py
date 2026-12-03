"""External word-time requirements preserve text, raw evidence and old identities."""
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from yt2zh import wavutil
from yt2zh.backends.factory import build_backends
from yt2zh.backends.omlx_asr import OmlxASR, verbose_json_to_segments
from yt2zh.backends.omlx_client import OmlxError
from yt2zh.providers import ServiceConfig, local_service_config
from yt2zh.request_state import RequestJournal, request_scope
from yt2zh.schemas import JobOptions, Segment, Word
from yt2zh.timing_evidence import (TimingEvidenceUnavailable, describe_timing,
                                  normalized_text, require_word_timing,
                                  sanitize_partial_words)

from test_omlx_backends import fake_omlx, _client


def complete():
    return {"text": "Hello world.", "duration": 2.0, "segments": [
        {"start": .2, "end": 1.8, "text": "Hello world.", "words": [
            {"word": "Hello", "start": .2, "end": .8},
            {"word": "world.", "start": .9, "end": 1.8}]}]}


class Client:
    provider = "omlx"
    def __init__(self, result=None, failure=None):
        self.result, self.failure = result if result is not None else complete(), failure
        self.calls = []
    def audio_transcriptions(self, *args, **kwargs):
        self.calls.append(kwargs)
        if self.failure:
            raise self.failure
        return copy.deepcopy(self.result)


def audio(tmp_path):
    path = tmp_path / "audio.wav"
    wavutil.write_wav(path, wavutil.sine(2))
    return path


def test_unspecified_timestamp_mode_preserves_legacy_role_fingerprint_and_snapshot():
    config = local_service_config()
    raw = config.model_dump()
    assert all("timestamp_mode" not in binding for binding in raw["roles"].values() if binding)
    legacy = {"role": "asr", "provider_id": "audio", "dialect": "omlx",
              "base_url": "http://localhost:8000/v1", "protocol_version": 1, "prompt_version": 1,
              "binding": {"provider_id": "audio", "model_id": "Qwen3-ASR-1.7B-8bit",
                          "language": None, "prompt": None, "voice": None,
                          "temperature": None, "max_tokens": 4096}}
    expected = hashlib.sha256(json.dumps(legacy, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    assert config.role_fingerprint("asr") == expected
    raw["roles"]["asr"]["timestamp_mode"] = None
    decoded = ServiceConfig.model_validate(raw)
    assert "timestamp_mode" not in decoded.model_dump()["roles"]["asr"]
    assert decoded.role_fingerprint("asr") == expected


@pytest.mark.parametrize("mode", ["word", "segment"])
def test_explicit_mode_is_semantic_and_reaches_the_factory(mode):
    config = local_service_config()
    previous = config.role_fingerprint("asr")
    config.roles["asr"].timestamp_mode = mode
    assert config.role_fingerprint("asr") != previous
    assert ServiceConfig.model_validate_json(config.model_dump_json()).roles["asr"].timestamp_mode == mode
    assert build_backends(JobOptions(services=config)).asr.timestamp_mode == mode


@pytest.mark.parametrize("role", ["translate", "rewrite", "tts"])
def test_non_asr_timestamp_mode_rejected(role):
    raw = local_service_config().model_dump()
    raw["roles"][role]["timestamp_mode"] = "word"
    with pytest.raises(ValidationError, match="时间定位模式仅用于ASR"):
        ServiceConfig.model_validate(raw)


def test_unsupported_dialect_cannot_silently_ignore_timestamp_mode():
    raw = local_service_config().model_dump()
    raw["providers"][0]["dialect"] = "siliconflow"
    raw["roles"]["asr"]["timestamp_mode"] = "word"
    with pytest.raises(ValidationError, match="未声明词级或段级"):
        ServiceConfig.model_validate(raw)


@pytest.mark.parametrize("value", [True, "auto_magic", 1, "forced_aligner"])
def test_unknown_timestamp_modes_fail_instead_of_becoming_estimates(value):
    with pytest.raises(ValueError):
        OmlxASR(timestamp_mode=value)


def test_strict_word_mode_requires_service_evidence_even_for_a_qwen_name(tmp_path):
    client = Client()
    backend = OmlxASR("Qwen3-ASR-1.7B-8bit", client=client, timestamp_mode="word")
    segments = backend.transcribe(audio(tmp_path))
    assert client.calls[0]["word_timestamps"] is True
    assert client.calls[0]["timestamp_granularities"] == ("word", "segment")
    assert len(segments[0].words) == 2
    assert backend.last_timing_evidence["source_kind"] == "service_word"
    assert backend.last_timing_evidence["complete_text_coverage"] is True


@pytest.mark.parametrize("damage", ["missing", "partial", "wrong_text", "backward", "overlap", "zero", "past_audio", "top_text"])
def test_strict_word_mode_rejects_incomplete_or_invalid_timing_without_retry(tmp_path, damage):
    result = complete()
    segment = result["segments"][0]
    if damage == "missing": segment.pop("words")
    elif damage == "partial": segment["words"].pop()
    elif damage == "wrong_text": segment["words"][1]["word"] = "other"
    elif damage == "backward": segment["words"].reverse()
    elif damage == "overlap": segment["words"][1]["start"] = .7
    elif damage == "zero": segment["words"][1]["end"] = .9
    elif damage == "past_audio": segment["end"] = segment["words"][1]["end"] = 2.1
    else: result["text"] += " Missing sentence."
    client = Client(result)
    with pytest.raises(TimingEvidenceUnavailable) as error:
        OmlxASR(client=client, timestamp_mode="word").transcribe(audio(tmp_path))
    assert error.value.code == "ASR_TIMING_UNAVAILABLE"
    assert error.value.execution_state == "invalid_response" and error.value.response_received
    assert len(client.calls) == 1


def test_transport_unknown_is_not_reclassified_as_a_complete_bad_response(tmp_path):
    client = Client(failure=OmlxError("synthetic timeout", execution_state="unknown"))
    with pytest.raises(OmlxError) as error:
        OmlxASR(client=client, timestamp_mode="word").transcribe(audio(tmp_path))
    assert error.value.execution_state == "unknown" and len(client.calls) == 1


def test_segment_mode_explicitly_discards_word_claims_and_labels_estimation(tmp_path):
    client = Client()
    backend = OmlxASR(client=client, timestamp_mode="segment")
    segments = backend.transcribe(audio(tmp_path))
    assert client.calls[0]["word_timestamps"] is False
    assert client.calls[0]["timestamp_granularities"] == ("segment",)
    assert segments[0].text == "Hello world." and not segments[0].words
    assert "ASR_TIMING_ESTIMATED" in segments[0].quality_flags
    assert backend.last_timing_evidence["source_kind"] == "service_segment"
    assert not backend.last_timing_evidence["complete_text_coverage"]


def test_partial_word_response_is_preserved_raw_but_splitter_working_copy_keeps_all_text():
    result = complete(); result["segments"][0]["words"].pop()
    raw = verbose_json_to_segments(result)
    before = raw[0].model_dump_json()
    working = sanitize_partial_words(raw, 2)
    assert raw[0].model_dump_json() == before and len(raw[0].words) == 1
    assert working[0].text == "Hello world." and not working[0].words
    assert "ASR_TIMING_ESTIMATED" in working[0].quality_flags
    assert describe_timing(raw, 2, segment_source="service_segment").reason == "partial_or_different_text"


def test_sanitizer_keeps_unrelated_complete_words_and_does_not_repair_bad_times():
    values = verbose_json_to_segments(complete())
    partial = Segment(id=2, start=2, end=3, text="Another sentence", words=[Word(start=2, end=2.3, text="Another")])
    result = sanitize_partial_words(values + [partial], 3)
    assert result[0].words == values[0].words and not result[1].words
    assert partial.words and partial.text == result[1].text


def test_word_coverage_normalizes_spacing_punctuation_and_fullwidth_only():
    assert normalized_text("Ｈｅｌｌｏ，世界！") == normalized_text("hello 世界")
    values = [Segment(id=1, start=0, end=1, text="你好，世界。", words=[
        Word(start=0, end=.5, text="你好"), Word(start=.5, end=1, text="世界")])]
    require_word_timing(values, 1)
    assert describe_timing(values, 1, segment_source="service_segment").complete_text_coverage


@pytest.mark.parametrize("duration", [None, False, 0, float("inf"), float("nan")])
def test_strict_words_need_a_finite_positive_audio_duration(duration):
    values = verbose_json_to_segments(complete())
    with pytest.raises(TimingEvidenceUnavailable): require_word_timing(values, duration)


def test_postdub_subtitle_recognition_is_auto_language_unbiased_and_forces_words(tmp_path):
    client = Client()
    backend = OmlxASR(client=client, language="en", prompt="source vocabulary", timestamp_mode=None)
    result = backend.transcribe_subtitles(audio(tmp_path))
    assert result[0].words
    assert "language" not in client.calls[0] and "prompt" not in client.calls[0]
    assert client.calls[0]["word_timestamps"] is True


def test_reference_text_recognition_does_not_require_primary_word_timing(tmp_path):
    client = Client({"text": "Reference audio", "duration": 2})
    backend = OmlxASR(client=client, language="en", prompt="source", timestamp_mode="word")
    result = backend.transcribe_reference(audio(tmp_path))
    assert result[0].text == "Reference audio"
    assert "language" not in client.calls[0] and "prompt" not in client.calls[0]
    assert client.calls[0]["word_timestamps"] is False


def test_real_transport_complete_response_without_words_remains_received_not_unknown(fake_omlx, tmp_path):
    unused, server = fake_omlx; server.with_words = False
    path = tmp_path / "five.wav"; wavutil.write_wav(path, wavutil.sine(5))
    client = _client(fake_omlx); journal = RequestJournal(tmp_path)
    client.set_request_observer(journal); client.request_role = "asr"
    ctx = SimpleNamespace(request_stage="transcribe")
    with request_scope(ctx, "strict-word-check", "transcribe"):
        with pytest.raises(TimingEvidenceUnavailable):
            OmlxASR(client=client, timestamp_mode="word").transcribe(path)
    assert len(server.requests) == 1
    rows = journal._read()["attempts"]
    assert len(rows) == 1 and rows[0]["state"] == "received"
