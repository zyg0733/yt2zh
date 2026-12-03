"""Synthesis termination on complete HTTP responses from a synthetic loopback server."""

from concurrent.futures import ThreadPoolExecutor
import json
import threading

import pytest

from conftest import make_test_wav
from test_align import DurationTranslator, _ctx, _seg
from test_job import _make_runner, _backends
from test_omlx_backends import fake_omlx
from test_window_alignment import assert_immutable, rewrite_fixture
from yt2zh import wavutil
from yt2zh.backends.cloud_client import OpenAIClient
from yt2zh.backends.omlx_client import OmlxClient, OmlxError
from yt2zh.backends.omlx_tts import OmlxTTS
from yt2zh.errors import StageError
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, SpeechGenerationLimit, digest, request_scope
from yt2zh.schemas import JobOptions
from yt2zh.stages import align, synthesize, window_alignment


def reply(handler, raw, headers, *, announced_size=None):
    handler.send_response(200)
    handler.send_header("Content-Type", "audio/wav")
    handler.send_header("Content-Length", str(len(raw) if announced_size is None else announced_size))
    for value in headers:
        handler.send_header("x-finish-reason", value)
    handler.end_headers()
    handler.wfile.write(raw)


@pytest.fixture
def speech_service(fake_omlx, tmp_path):
    url, server = fake_omlx
    pcm = make_test_wav(tmp_path / "response.wav", 0.2).read_bytes()
    client = OmlxClient(url, api_key="", timeout=5)
    client.request_role = "tts"
    journal = RequestJournal(tmp_path)
    client.set_request_observer(journal)
    return server, pcm, client, journal


@pytest.mark.parametrize("headers,reason,present", [
    ([], "unknown", False), ([" StOP "], "stop", True),
    (["private-fixture-only"], "unknown", True), (["unknown"], "unknown", True),
])
def test_valid_audio_preserves_explicit_and_unreported_terminal(speech_service, tmp_path, headers, reason, present):
    server, pcm, client, journal = speech_service
    server.override = lambda handler, body: reply(handler, pcm, headers)
    with request_scope(None, "segment:1", "synthesize"):
        output = client.audio_speech("完成", "fixture", "voice", tmp_path / "out.wav")
    assert output.read_bytes() == pcm
    journal.mark_stage_completed("synthesize")
    row, = journal._read()["attempts"]
    assert (row["state"], row["tts_finish_reason"], row["tts_finish_header_present"]) == ("completed", reason, present)
    assert "private-fixture-only" not in journal.path.read_text()


@pytest.mark.parametrize("existing,headers", [(False, ["length"]), (True, ["stop", " LENGTH "])])
def test_audio_limit_preserves_files_and_received_history_across_restart(speech_service, tmp_path, existing, headers):
    server, pcm, client, journal = speech_service
    server.override = lambda handler, body: reply(handler, pcm, headers)
    output = tmp_path / "out.wav"
    original = make_test_wav(output, 0.3).read_bytes() if existing else None
    with request_scope(None, "segment:1", "synthesize"):
        with pytest.raises(OmlxError) as failure:
            client.audio_speech("待合成", "fixture", "voice", output)
        assert (failure.value.status, failure.value.execution_state, failure.value.error_kind) == (
            200, "invalid_response", "tts_generation_length")
        if existing:
            assert output.read_bytes() == original
        else:
            assert not output.exists()
        assert not list(tmp_path.glob(".yt2zh-speech-*"))
        restored = RequestJournal(tmp_path)
        client.set_request_observer(restored)
        with pytest.raises(SpeechGenerationLimit):
            client.audio_speech("待合成", "fixture", "voice", output)
        assert len(server.requests) == 1
        old, = restored._read()["attempts"]
        assert (old["state"], old["tts_finish_reason"], old["tts_finish_header_present"]) == ("received", "length", True)
        with pytest.raises(StageError, match="不可视为已发布"):
            restored.mark_attempt_completed(old["attempt_id"])
        restored.authorize_reexecution("synthesize", old["attempt_id"])
        server.override = lambda handler, body: reply(handler, pcm, ["stop"])
        assert client.audio_speech("待合成", "fixture", "voice", output).read_bytes() == pcm
        restored.mark_stage_completed("synthesize")
    first, second = journal._read()["attempts"]
    assert first["state"] == "received" and first["tts_finish_reason"] == "length" and first["retry_authorized"]
    assert second["state"] == "completed" and second["tts_finish_reason"] == "stop"
    assert len(server.requests) == 2


def test_saved_new_text_can_synthesize_in_same_operation_after_known_limit(speech_service, tmp_path):
    server, pcm, client, journal = speech_service
    output = tmp_path / "cue.wav"
    with request_scope(None, "segment:1", "synthesize"):
        server.override = lambda handler, body: reply(handler, pcm, ["length"])
        with pytest.raises(OmlxError) as failure:
            client.audio_speech("原译文超过时窗", "fixture", "voice", output)
        assert failure.value.error_kind == "tts_generation_length"
        restored = RequestJournal(tmp_path)
        client.set_request_observer(restored)
        server.override = lambda handler, body: reply(handler, pcm, ["stop"])
        assert client.audio_speech("已校订", "fixture", "voice", output).read_bytes() == pcm
        restored.mark_stage_completed("synthesize")
        with pytest.raises(SpeechGenerationLimit):
            client.audio_speech("原译文超过时窗", "fixture", "voice", output)
    original, revised = journal._read()["attempts"]
    assert original["operation_hash"] == revised["operation_hash"]
    assert original["request_key"] != revised["request_key"] and not original.get("retry_authorized")
    assert (original["state"], original["tts_finish_reason"]) == ("received", "length")
    assert (revised["state"], revised["tts_finish_reason"]) == ("completed", "stop")
    assert [json.loads(request[2])["input"] for request in server.requests] == ["原译文超过时窗", "已校订"]


def test_partial_http_body_cannot_commit_model_terminal(speech_service, tmp_path):
    server, pcm, client, journal = speech_service
    server.override = lambda handler, body: reply(handler, pcm, ["length"], announced_size=len(pcm) + 10)
    with request_scope(None, "segment:1", "synthesize"), pytest.raises(OmlxError) as failure:
        client.audio_speech("输入", "fixture", "voice", tmp_path / "out.wav")
    row, = journal._read()["attempts"]
    assert row["state"] == "unknown" and "tts_finish_reason" not in row
    assert failure.value.execution_state == "unknown" and failure.value.error_kind != "tts_generation_length"
    assert not (tmp_path / "out.wav").exists()


def test_other_post_endpoint_does_not_inherit_speech_header(speech_service):
    server, pcm, client, journal = speech_service
    server.override = lambda handler, body: reply(handler, b'{"text":"complete"}', ["length"])
    client.request_role = "asr"
    with request_scope(None, "segment:1", "transcribe"):
        assert client._post_json("/audio/transcriptions", {}) == {"text": "complete"}
    row, = journal._read()["attempts"]
    assert row["state"] == "received" and "tts_finish_reason" not in row


def test_cloud_speech_fixture_refuses_length(speech_service, tmp_path):
    server, pcm, transport, journal = speech_service
    server.override = lambda handler, body: reply(handler, pcm, ["length"])
    client = OpenAIClient(transport.base_url, api_key="local-fixture-only")
    client.request_role = "tts"
    client.set_request_observer(journal)
    with request_scope(None, "segment:1", "synthesize"), pytest.raises(OmlxError) as failure:
        client.audio_speech("输入", "tts-1", "alloy", tmp_path / "out.wav")
    assert failure.value.error_kind == "tts_generation_length" and not (tmp_path / "out.wav").exists()
    assert journal._read()["attempts"][0]["tts_finish_reason"] == "length" and len(server.requests) == 1


def test_concurrent_speech_responses_keep_their_own_terminal(speech_service, tmp_path):
    server, pcm, client, journal = speech_service
    both = threading.Barrier(2, timeout=4)
    def respond(handler, body):
        cue = json.loads(body)["input"]
        both.wait()
        reply(handler, pcm, ["length" if cue == "1" else "stop"])
    server.override = respond
    def call(cue):
        with request_scope(None, f"segment:{cue}", "synthesize"):
            return client.audio_speech(cue, "fixture", "voice", tmp_path / (cue + ".wav"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        limited, successful = [pool.submit(call, cue) for cue in ("1", "2")]
        with pytest.raises(OmlxError, match="长度上限"):
            limited.result()
        assert successful.result().read_bytes() == pcm
    rows = {row["operation_hash"]: row["tts_finish_reason"] for row in journal._read()["attempts"]}
    assert rows == {digest(["synthesize", "segment:1"]): "length", digest(["synthesize", "segment:2"]): "stop"}
    assert not (tmp_path / "1.wav").exists()


@pytest.mark.parametrize("entry", ["initial", "align", "window"])
@pytest.mark.parametrize("partial", [False, True], ids=["known-length", "partial-http"])
def test_speech_failure_stops_normal_stage_before_silence_or_another_candidate(
    entry, partial, speech_service, ctx_factory, monkeypatch, tmp_path
):
    server, pcm, client, journal = speech_service
    server.override = lambda handler, body: reply(handler, pcm, ["length"], announced_size=len(pcm) + int(partial))
    expected_error = RequestReplayBlocked if partial else SpeechGenerationLimit
    tts = OmlxTTS("Qwen3-TTS-0.6B-CustomVoice", client=client)
    if entry == "window":
        ctx, prepared, groups, calls, before = rewrite_fixture(ctx_factory, monkeypatch)
        ctx.backends.tts = tts
        ctx.requests = journal
        with pytest.raises(expected_error):
            window_alignment.run_windowed(ctx, prepared, groups)
        assert len(calls["rewrite"]) == 1 and not (ctx.job_dir / "06_aligned.json").exists()
        assert_immutable(ctx, before)
    else:
        rewriter = DurationTranslator()
        ctx = _ctx(ctx_factory, rewriter)
        ctx.backends.tts = tts
        cue = _seg(4, 8, "这是一句需要保留原意的合成文本")
        path = tmp_path / cue.tts_path
        path.parent.mkdir()
        if entry == "initial":
            reference = make_test_wav(tmp_path / "ref.wav", 0.3)
            with pytest.raises(expected_error):
                synthesize.synthesize_segment(ctx, cue, path, reference, "参考音频")
            assert not path.exists() and not list(path.parent.glob(".tts-new-*"))
            assert "TTS_SILENCE_FALLBACK" not in cue.quality_flags
        else:
            original = make_test_wav(path, 0.2).read_bytes()
            with pytest.raises(expected_error):
                align.align_segment(ctx, cue, wavutil.sine(8), wavutil.DEFAULT_SR, None)
            assert path.read_bytes() == original and len(rewriter.calls) == 1
            assert not list((tmp_path / "06_audio").glob("*.wav"))
    row, = journal._read()["attempts"]
    if partial:
        assert row["state"] == "unknown" and "tts_finish_reason" not in row
    else:
        assert row["state"] == "received" and row["tts_finish_reason"] == "length"
    assert len(server.requests) == 1


def test_user_rerun_retries_known_tts_limit_but_resume_does_not(speech_service, tmp_path):
    server, pcm, client, _ = speech_service
    backends = _backends()
    backends.tts = OmlxTTS("Qwen3-TTS-0.6B-CustomVoice", client=client)
    runner, source = _make_runner(tmp_path, JobOptions(mock=True, output="m4a", clone_voice=False), backends)
    server.override = lambda handler, body: reply(handler, pcm, ["length"])
    assert runner.run(source).error.code == "TTS_FAILED"
    assert len(server.requests) == 1 and not (runner.job_dir / "05_synthesis.json").exists()
    server.override = lambda handler, body: reply(handler, pcm, ["stop"])
    assert runner.run(source).error.code == "TTS_FAILED"
    assert len(server.requests) == 1
    assert runner.rerun(source, "synthesize").state == "done"
    rows = runner.requests._read()["attempts"]
    original, retry = rows[:2]
    assert original["state"] == "received" and original["tts_finish_reason"] == "length" and original["retry_authorized"]
    assert retry["state"] == "completed" and retry["tts_finish_reason"] == "stop"
    assert retry["request_key"] == original["request_key"] and retry["attempt_id"] != original["attempt_id"]
    assert len(server.requests) == len(rows)


def test_known_limit_retry_permission_is_scoped_to_confirmed_length(tmp_path):
    journal = RequestJournal(tmp_path)
    for state in ("sent", "unknown", "received", "length"):
        key = digest(state)
        with request_scope(None, "segment:" + state, "synthesize"):
            attempt = journal(dict(phase="prepared", request_key=key, input_hash=key, config_hash=key, role="tts"))
            event = dict(request_key=key, attempt_id=attempt)
            journal(dict(event, phase="sent"))
            if state == "length":
                journal(dict(event, phase="received", tts_finish_reason="length", tts_finish_header_present=True))
            elif state != "sent":
                journal(dict(event, phase=state))
    journal.authorize_reexecution("synthesize", include_unknown=False)
    assert all("retry_authorized" not in row for row in journal._read()["attempts"])
    journal.authorize_reexecution("synthesize", include_unknown=False, retry_known_speech_limit=True)
    assert [row.get("retry_authorized", False) for row in journal._read()["attempts"]] == [False, False, False, True]
