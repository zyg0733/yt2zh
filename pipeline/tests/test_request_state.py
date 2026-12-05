"""Inference attempts are durable before sending; unknown work is never resumed twice."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading
from types import SimpleNamespace

import pytest

from yt2zh import wavutil
from yt2zh.backends.base import Backends
from yt2zh.backends.mock import MockASRBackend, MockTTSBackend, MockTranslateBackend
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.job import JobRunner
from yt2zh.request_state import JOURNAL_NAME, JOURNAL_SCHEMA_VERSION, RequestJournal, RequestReplayBlocked, digest, request_scope
from yt2zh.schemas import JobOptions, Segment
from yt2zh.stages import align, synthesize, translate


def _event(phase="prepared", **extra):
    return {"phase": phase, "request_key": digest("stable request"), "role": "tts",
            "input_hash": digest("私人原文，不应出现在记录里"),
            "config_hash": digest({"model": "private-model"}), **extra}


def _rows(path):
    return json.loads((path / JOURNAL_NAME).read_text())["attempts"]


def _prepared(journal, phase="sent"):
    identifier = journal(_event())
    journal(_event(phase, attempt_id=identifier))
    return identifier


@pytest.mark.parametrize("state", ["sent", "unknown", "received", "completed"])
def test_resume_blocks_sent_unknown_and_uncommitted_responses(tmp_path, state):
    journal = RequestJournal(tmp_path)
    _prepared(journal)
    if state in ("unknown", "received", "completed"):
        journal(_event("received" if state == "completed" else state))
    if state == "completed":
        journal.mark_stage_completed("transcribe")
    with pytest.raises(RequestReplayBlocked):
        RequestJournal(tmp_path)(_event())
    assert len(_rows(tmp_path)) == 1


@pytest.mark.parametrize("state", ["prepared", "not_sent", "rejected"])
def test_proven_unsubmitted_or_rejected_attempt_can_be_explicitly_attempted_again(tmp_path, state):
    journal = RequestJournal(tmp_path)
    journal(_event())
    if state == "rejected":
        journal(_event("sent"))
    if state != "prepared":
        journal(_event(state))
    RequestJournal(tmp_path)(_event())
    assert len(_rows(tmp_path)) == 2


def test_explicit_retry_creates_new_attempt_and_keeps_unknown_evidence(tmp_path):
    journal = RequestJournal(tmp_path)
    original = _prepared(journal)
    journal(_event("unknown"))
    journal.authorize_reexecution("transcribe", original)
    replacement = journal(_event())
    assert replacement != original
    rows = _rows(tmp_path)
    assert rows[0]["state"] == "unknown" and rows[0]["retry_authorized"]
    journal(_event("sent", attempt_id=replacement))
    with pytest.raises(RequestReplayBlocked):
        journal(_event())


def test_ordinary_rerun_authorization_does_not_clear_unknown(tmp_path):
    journal = RequestJournal(tmp_path)
    _prepared(journal)
    journal.authorize_reexecution("transcribe", include_unknown=False)
    with pytest.raises(RequestReplayBlocked):
        journal(_event())


def test_same_words_in_two_segments_are_different_operations(tmp_path):
    journal = RequestJournal(tmp_path)
    ctx = SimpleNamespace(request_stage="synthesize")
    with request_scope(ctx, "segment:1"):
        _prepared(journal)
    with request_scope(ctx, "segment:2"):
        _prepared(journal)
    assert len(_rows(tmp_path)) == 2
    with request_scope(ctx, "segment:1"):
        with pytest.raises(RequestReplayBlocked):
            journal(_event())


def test_scope_reset_and_distinct_actual_request_digest(tmp_path):
    journal = RequestJournal(tmp_path)
    ctx = SimpleNamespace(request_stage="translate")
    with request_scope(ctx, "batch:0"):
        _prepared(journal)
        journal(_event(request_key=digest("other actual payload"), config_hash=digest("other")))
    journal(_event())
    assert len(_rows(tmp_path)) == 3


def test_journal_contains_only_hashes_not_text_keys_urls_or_operation(tmp_path):
    journal = RequestJournal(tmp_path)
    with request_scope(SimpleNamespace(), "private operation", "synthesize"):
        _prepared(journal)
    raw = (tmp_path / JOURNAL_NAME).read_text()
    for secret in ("私人原文", "private-model", "private operation", "api_key", "http://"):
        assert secret not in raw
    assert (tmp_path / JOURNAL_NAME).stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("contents", ["{bad", '{"schema_version":3,"attempts":[]}',
                                    '{"schema_version":2,"attempts":[{"state":"fake"}]}'])
def test_bad_or_future_journal_cannot_be_treated_as_no_requests(tmp_path, contents):
    (tmp_path / JOURNAL_NAME).write_text(contents)
    with pytest.raises(StageError) as error:
        RequestJournal(tmp_path)
    assert error.value.code == "REQUEST_STATE_INVALID"


@pytest.mark.parametrize("state", [None, "prepared", "sent", "unknown", "received", "completed"])
def test_old_journal_version_is_rejected_without_migration_or_overwrite(tmp_path, state):
    journal = RequestJournal(tmp_path)
    if state:
        journal(_event()) if state == "prepared" else _prepared(journal, "sent")
        if state in ("unknown", "received", "completed"):
            journal(_event("received" if state == "completed" else state))
        if state == "completed":
            journal.mark_stage_completed("transcribe")
    data = journal._data
    data["schema_version"] = 1
    path = tmp_path / JOURNAL_NAME
    raw = json.dumps(data, ensure_ascii=False, indent=1).encode()
    path.write_bytes(raw)

    with pytest.raises(StageError) as error:
        RequestJournal(tmp_path)

    assert error.value.code == "REQUEST_STATE_INVALID" and "版本不支持" in error.value.message
    assert path.read_bytes() == raw
    assert not list(tmp_path.glob(".request-attempts-*"))


def test_new_journal_records_schema_two_with_configuration_only_for_audit(tmp_path):
    journal = RequestJournal(tmp_path)
    _prepared(journal)
    journal(_event("unknown"))
    raw = (tmp_path / JOURNAL_NAME).read_bytes()
    assert json.loads(raw)["schema_version"] == JOURNAL_SCHEMA_VERSION == 2
    with pytest.raises(RequestReplayBlocked):
        RequestJournal(tmp_path)(_event(config_hash=digest("changed but not sent configuration")))
    assert (tmp_path / JOURNAL_NAME).read_bytes() == raw


@pytest.mark.parametrize("unauthorized", ["false", 1, None, {}])
def test_malformed_reexecution_authorization_cannot_make_unknown_replayable(tmp_path, unauthorized):
    journal = RequestJournal(tmp_path)
    _prepared(journal)
    journal(_event("unknown"))
    path = tmp_path / JOURNAL_NAME
    data = json.loads(path.read_text())
    data["attempts"][0]["retry_authorized"] = unauthorized
    raw = json.dumps(data).encode()
    path.write_bytes(raw)

    with pytest.raises(StageError) as error:
        RequestJournal(tmp_path)

    assert error.value.code == "REQUEST_STATE_INVALID"
    assert path.read_bytes() == raw


def test_journal_link_is_rejected_without_touching_target(tmp_path):
    target = tmp_path / "target.json"
    target.write_text("private")
    (tmp_path / JOURNAL_NAME).symlink_to(target)
    with pytest.raises(StageError):
        RequestJournal(tmp_path)
    assert target.read_text() == "private"


def test_sent_state_is_fsynced_before_observer_returns(tmp_path):
    journal = RequestJournal(tmp_path)
    _prepared(journal)
    assert _rows(tmp_path)[0]["state"] == "sent"
    with pytest.raises(RequestReplayBlocked):
        RequestJournal(tmp_path)(_event())


def test_invalid_transition_does_not_replace_uncertain_state(tmp_path):
    journal = RequestJournal(tmp_path)
    _prepared(journal)
    with pytest.raises(StageError):
        journal(_event("not_sent"))
    assert _rows(tmp_path)[0]["state"] == "sent"


class UnknownError(RuntimeError):
    execution_state = "unknown"


def _seg():
    return Segment(id=1, start=0, end=4, text="original", text_zh="配音文字比较长需要压缩", tts_duration=8)


def test_unknown_tts_has_one_call_no_silence_or_receipt(ctx_factory):
    class TTS(MockTTSBackend):
        calls = 0
        def synthesize(self, *args):
            self.calls += 1
            raise UnknownError("raw payload must not leak")
    backend = TTS()
    ctx = ctx_factory(backends=Backends(MockASRBackend(), MockTranslateBackend(), backend))
    output = ctx.job_dir / "unknown.wav"
    with pytest.raises(RequestReplayBlocked) as error:
        synthesize.synthesize_segment(ctx, _seg(), output, None, None)
    assert backend.calls == 1 and not output.exists()
    assert "raw payload" not in error.value.message


def test_unknown_translation_never_falls_back_to_single(ctx_factory):
    class Translator(MockTranslateBackend):
        calls = 0
        def translate(self, *args):
            self.calls += 1
            raise UnknownError()
    backend = Translator()
    ctx = ctx_factory(backends=Backends(MockASRBackend(), backend, MockTTSBackend()))
    with pytest.raises(RequestReplayBlocked):
        translate.translate_segments(ctx, [_seg(), _seg().model_copy(update={"id": 2})], {}, 20)
    assert backend.calls == 1


def test_generic_translation_failure_is_not_an_automatic_second_inference(ctx_factory):
    class Translator(MockTranslateBackend):
        calls = 0
        def translate(self, *args):
            self.calls += 1
            raise RuntimeError("unclassified failure")
    backend = Translator()
    ctx = ctx_factory(backends=Backends(MockASRBackend(), backend, MockTTSBackend()))
    with pytest.raises(StageError):
        translate.translate_segments(ctx, [_seg()], {}, 20)
    assert backend.calls == 1


def test_align_uses_only_independent_rewriter_and_unknown_stops_before_tts(ctx_factory):
    class Main(MockTranslateBackend):
        def rewrite_shorter(self, *args):
            pytest.fail("must never call main translation for duration rewriting")
    class Rewriter:
        supports_duration_rewrite = True
        calls = 0
        def rewrite_for_duration(self, *args):
            self.calls += 1
            raise UnknownError()
    rewrite = Rewriter()
    ctx = ctx_factory(backends=Backends(MockASRBackend(), Main(), MockTTSBackend(), rewriter=rewrite))
    with pytest.raises(RequestReplayBlocked):
        align.align_segment(ctx, _seg(), wavutil.sine(8), wavutil.DEFAULT_SR, None)
    assert rewrite.calls == 1 and not (ctx.job_dir / "06_audio").exists()


def test_absent_rewriter_never_falls_back_to_main_translation(ctx_factory):
    class Main(MockTranslateBackend):
        def rewrite_shorter(self, *args):
            pytest.fail("duration capability must be explicitly bound")
    ctx = ctx_factory(backends=Backends(MockASRBackend(), Main(), MockTTSBackend()))
    segment = _seg()
    align.align_segment(ctx, segment, wavutil.sine(8), wavutil.DEFAULT_SR, None)
    assert segment.text_zh == _seg().text_zh and "ALIGN_REWRITE_FAILED" not in segment.quality_flags


def test_generic_client_protocol_binds_cancellation_and_journal_including_rewriter(tmp_path):
    class Client:
        def set_cancel_event(self, event): self.cancel = event
        def set_request_observer(self, observer): self.observer = observer
    clients = [Client() for _ in range(4)]
    backends = Backends(*(SimpleNamespace(client=client) for client in clients[:3]),
                        rewriter=SimpleNamespace(client=clients[3]))
    runner = JobRunner("source", JobOptions(mock=True), backends, tmp_path)
    assert all(client.cancel is runner._cancel and client.observer is runner.requests for client in clients)
    runner.cancel()
    assert all(client.cancel.is_set() for client in clients)


@pytest.fixture
def inference_server():
    """Only synthetic loopback traffic; count POSTs accepted before disconnection."""
    state = {"calls": 0, "mode": "drop", "job_dir": None, "requests": []}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            state["calls"] += 1
            state["requests"].append((self.path, raw))
            if state["job_dir"] is not None:
                state["sent_recorded"] = _rows(state["job_dir"])[-1]["state"] == "sent"
            if state["mode"] == "drop":
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            queued = state.get("responses")
            response = json.dumps(queued.pop(0)).encode() if queued else b"{}"
            self.send_response(200)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", state
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def test_actual_transport_disconnect_and_restart_resume_have_one_post(tmp_path, inference_server):
    from yt2zh.backends.omlx_client import OmlxClient
    url, state = inference_server
    source = tmp_path / "source.wav"
    wavutil.write_wav(source, wavutil.sine(2))
    class ASR(MockASRBackend):
        def __init__(self):
            self.client = OmlxClient(url, api_key="", timeout=2)
        def transcribe(self, audio):
            self.client._post_json("/audio/transcriptions", {"model": "synthetic-asr", "input": "private test"})
            return super().transcribe(audio)
    def backends():
        return Backends(ASR(), MockTranslateBackend(), MockTTSBackend(), rewriter=MockTranslateBackend())
    runner = JobRunner(str(source), JobOptions(mock=True), backends(), tmp_path / "jobs")
    state["job_dir"] = runner.job_dir
    first = runner.run(str(source))
    assert first.state == "failed" and first.error.code == "REQUEST_RESULT_UNKNOWN"
    assert state["calls"] == 1 and state["sent_recorded"]
    restored = JobRunner.from_existing(runner.job_dir, backends())
    assert restored.run(str(source)).error.code == "REQUEST_RESULT_UNKNOWN"
    assert state["calls"] == 1
    state["mode"] = "success"
    retried = restored.rerun(str(source), "transcribe", retry_unknown_requests=True)
    assert retried.state == "done" and state["calls"] == 2
    rows = _rows(runner.job_dir)
    assert rows[0]["state"] == "unknown" and rows[1]["state"] == "completed"


def test_http_explicit_unknown_retry_reaches_real_journal_without_automatic_replay(tmp_path, inference_server):
    from fastapi.testclient import TestClient
    from yt2zh.server import create_app
    from yt2zh.backends.omlx_client import OmlxClient

    url, state = inference_server
    source = tmp_path / "source.wav"
    wavutil.write_wav(source, wavutil.sine(2))

    class ASR(MockASRBackend):
        def __init__(self):
            self.client = OmlxClient(url, api_key="", timeout=2)
        def transcribe(self, audio):
            self.client._post_json("/audio/transcriptions", {"model": "synthetic-asr", "input": "synthetic"})
            return super().transcribe(audio)

    def factory(options):
        return Backends(ASR(), MockTranslateBackend(), MockTTSBackend(), rewriter=MockTranslateBackend())

    app = create_app(jobs_root=tmp_path / "jobs", token="test")
    app.state.manager.backend_factory = factory
    with TestClient(app) as client:
        client.headers["X-YT2ZH-Token"] = "test"
        core = app.state.manager
        runner = core.create(str(source), JobOptions(mock=True))
        state["job_dir"] = runner.job_dir
        assert core.run_sync(runner, str(source)).error.code == "REQUEST_RESULT_UNKNOWN"
        assert state["calls"] == 1

        ordinary = client.post(f"/jobs/{runner.job_id}/rerun", json={"from_stage": "transcribe"})
        assert ordinary.status_code == 200
        core.threads[runner.job_id].join(10)
        assert not core.threads[runner.job_id].is_alive()
        assert runner.status.error.code == "REQUEST_RESULT_UNKNOWN" and state["calls"] == 1

        state["mode"] = "success"
        explicit = client.post(f"/jobs/{runner.job_id}/rerun", json={"from_stage": "transcribe", "retry_unknown": True})
        assert explicit.status_code == 200
        core.threads[runner.job_id].join(10)
        assert not core.threads[runner.job_id].is_alive()
        assert runner.status.state == "done" and state["calls"] == 2
        rows = _rows(runner.job_dir)
        assert rows[0]["state"] == "unknown" and rows[0]["retry_authorized"]
        assert rows[1]["state"] == "completed" and len(rows) == 2


def test_received_response_then_process_commit_failure_is_not_sent_again(tmp_path, inference_server):
    from yt2zh.backends.omlx_client import OmlxClient
    url, state = inference_server
    state["mode"] = "success"
    client = OmlxClient(url, api_key="", timeout=2)
    client.request_role = "translate"
    client.set_request_observer(RequestJournal(tmp_path))
    assert client._post_json("/chat/completions", {"model": "synthetic", "messages": []}) == {}
    assert _rows(tmp_path)[0]["state"] == "received"
    client.set_request_observer(RequestJournal(tmp_path))
    with pytest.raises(RequestReplayBlocked):
        client._post_json("/chat/completions", {"model": "synthetic", "messages": []})
    assert state["calls"] == 1


def _observed_client(tmp_path, url, *, role="translate", config="first", key="", dialect="omlx"):
    from yt2zh.backends.omlx_client import OmlxClient
    client = OmlxClient(base_url=url, api_key=key, timeout=2, audio_timeout=2)
    client.provider = dialect
    client.request_role, client.request_config_hash = role, digest(config)
    client.set_request_observer(RequestJournal(tmp_path))
    return client


def _numbered_response(count):
    return {"choices": [{"message": {"content": "\n".join(f"{i}. 完整译文。" for i in range(1, count + 1))},
                         "finish_reason": "stop"}]}


@pytest.mark.parametrize("returned_count,empty_count", [(7, 0), (8, 1)])
def test_received_invalid_translation_batch_is_not_resent_and_corrections_have_distinct_operations(
        ctx_factory, tmp_path, inference_server, returned_count, empty_count):
    from yt2zh.backends.omlx_translate import OmlxTranslate

    url, state = inference_server
    batch_response = _numbered_response(returned_count)
    if empty_count:
        batch_response["choices"][0]["message"]["content"] = batch_response["choices"][0]["message"]["content"].replace("4. 完整译文。", "4. ")
    state.update(mode="success", responses=[batch_response] + [_numbered_response(1) for _ in range(10)])
    client = _observed_client(tmp_path, url)
    translator = OmlxTranslate(client=client)
    ctx = ctx_factory(backends=Backends(MockASRBackend(), translator, MockTTSBackend()))
    segments = [Segment(id=i, start=i, end=i + 0.8, text="Same source fragment.") for i in range(1, 11)]

    result = translate.translate_segments(ctx, segments, {}, 20)

    assert len(result) == 10 and all(segment.text_zh == "完整译文。" for segment in result)
    assert state["calls"] == 11 and not state["responses"]
    payloads = [json.loads(raw) for _, raw in state["requests"]]
    assert len(payloads[0]["messages"][-1]["content"].splitlines()) == 10
    assert all(len(payload["messages"][-1]["content"].splitlines()) == 1 for payload in payloads[1:])
    rows = _rows(tmp_path)
    assert len(rows) == 11 and all(row["state"] == "received" for row in rows)
    assert rows[0]["operation_hash"] == digest(["translate", "batch:0"])
    assert [row["operation_hash"] for row in rows[1:]] == [digest(["translate", f"correction:{i}"]) for i in range(10)]
    warnings = [event["message"] for event in ctx_factory.events if event.get("level") == "warn"]
    assert len(warnings) == 1 and f"输入 10 条，返回 {returned_count} 条" in warnings[0]
    if empty_count:
        assert "其中 1 条空译文" in warnings[0]
    assert "最多新增 10 个独立请求" in warnings[0] and "不重发原批次" in warnings[0]
    with pytest.raises(RequestReplayBlocked):
        translate.translate_segments(ctx, segments, {}, 20)
    assert state["calls"] == 11 and len(_rows(tmp_path)) == 11


def test_single_empty_translation_and_empty_correction_stop_after_two_observed_posts(
        ctx_factory, tmp_path, inference_server):
    from yt2zh.backends.omlx_translate import OmlxTranslate

    url, state = inference_server
    empty = {"choices": [{"message": {"content": "1."}, "finish_reason": "stop"}]}
    state.update(mode="success", responses=[empty, empty])
    translator = OmlxTranslate(client=_observed_client(tmp_path, url))
    ctx = ctx_factory(backends=Backends(MockASRBackend(), translator, MockTTSBackend()))
    with pytest.raises(StageError) as failure:
        translate.translate_segments(ctx, [_seg()], {}, 20)
    assert "第 1 句翻译失败" in str(failure.value) and "其中 1 条空译文" in str(failure.value)
    rows = _rows(tmp_path)
    assert state["calls"] == len(rows) == 2 and all(row["state"] == "received" for row in rows)
    assert [row["operation_hash"] for row in rows] == [digest(["translate", "batch:0"]), digest(["translate", "correction:0"])]


def test_unique_unnumbered_translation_is_one_observed_post_without_correction(
        ctx_factory, tmp_path, inference_server):
    from yt2zh.backends.omlx_translate import OmlxTranslate

    url, state = inference_server
    response = {"choices": [{"message": {"content": "Diego Almeida。"}, "finish_reason": "stop"}]}
    state.update(mode="success", responses=[response])
    translator = OmlxTranslate(client=_observed_client(tmp_path, url))
    ctx = ctx_factory(backends=Backends(MockASRBackend(), translator, MockTTSBackend()))
    source = Segment(id=25, start=8, end=8.8, text="Almeida.")
    result = translate.translate_segments(ctx, [source], {}, 20)
    assert len(result) == 1 and result[0].id == 25 and result[0].text_zh == "Diego Almeida。"
    rows = _rows(tmp_path)
    assert state["calls"] == len(rows) == 1 and rows[0]["state"] == "received"
    assert rows[0]["operation_hash"] == digest(["translate", "batch:0"])
    assert not any("校正" in event.get("message", "") for event in ctx_factory.events)


def test_unknown_translation_batch_transport_stops_after_one_post_without_correction(
        ctx_factory, tmp_path, inference_server):
    from yt2zh.backends.omlx_translate import OmlxTranslate

    url, state = inference_server
    translator = OmlxTranslate(client=_observed_client(tmp_path, url))
    ctx = ctx_factory(backends=Backends(MockASRBackend(), translator, MockTTSBackend()))
    with pytest.raises(RequestReplayBlocked):
        translate.translate_segments(ctx, [_seg(), _seg()], {}, 20)
    assert state["calls"] == 1 and [row["state"] for row in _rows(tmp_path)] == ["unknown"]
    assert not any("校正" in event.get("message", "") for event in ctx_factory.events)


def test_actual_unknown_same_payload_changed_config_and_credentials_has_one_post(tmp_path, inference_server):
    from yt2zh.backends.omlx_client import OmlxError
    url, state = inference_server
    payload = {"model": "synthetic", "messages": [{"role": "user", "content": "同一实际请求"}], "max_tokens": 2048}
    first = _observed_client(tmp_path, url, config={"max_tokens": 4096}, key="synthetic-key-one")
    with request_scope(None, "summary", "translate"):
        with pytest.raises(OmlxError) as error:
            first._post_json("/chat/completions", payload)
    assert error.value.execution_state == "unknown"
    before = (tmp_path / JOURNAL_NAME).read_bytes()

    restored = _observed_client(tmp_path, url, config={"max_tokens": 8192, "display_name": "Renamed"},
                                key="synthetic-key-two")
    with request_scope(None, "summary", "translate"):
        with pytest.raises(RequestReplayBlocked):
            restored._post_json("/chat/completions", payload)

    assert state["calls"] == 1 and len(_rows(tmp_path)) == 1
    assert (tmp_path / JOURNAL_NAME).read_bytes() == before


@pytest.mark.parametrize("change", ["payload", "endpoint", "dialect", "role", "origin"])
def test_genuinely_changed_actual_request_has_a_new_identity(tmp_path, inference_server, change):
    from yt2zh.backends.omlx_client import OmlxError
    url, state = inference_server
    payload = {"model": "synthetic", "messages": [{"role": "user", "content": "original"}]}
    first = _observed_client(tmp_path, url)
    with request_scope(None, "operation", "translate"):
        with pytest.raises(OmlxError) as error:
            first._post_json("/chat/completions", payload)
    assert error.value.execution_state == "unknown"
    state["mode"] = "success"
    replacement_url = url.replace("127.0.0.1", "localhost") if change == "origin" else url
    changed = _observed_client(tmp_path, replacement_url,
                               dialect="openai_compatible" if change == "dialect" else "omlx",
                               role="rewrite" if change == "role" else "translate")
    endpoint = "/other/chat/completions" if change == "endpoint" else "/chat/completions"
    if change == "payload":
        payload["messages"][0]["content"] = "changed wire input"
    with request_scope(None, "operation", "translate"):
        assert changed._post_json(endpoint, payload) == {}

    assert state["calls"] == 2
    rows = _rows(tmp_path)
    assert [row["state"] for row in rows] == ["unknown", "received"]
    assert rows[0]["request_key"] != rows[1]["request_key"]


def test_summary_token_clamp_cannot_replay_unknown_when_role_budget_changes(tmp_path, inference_server):
    from yt2zh.backends.omlx_client import OmlxError
    from yt2zh.backends.omlx_translate import OmlxTranslate
    url, state = inference_server
    source = [Segment(id=1, start=0, end=1, text="Hello world.")]
    first = OmlxTranslate(model="synthetic", max_tokens=4096,
                           client=_observed_client(tmp_path, url, config={"max_tokens": 4096}))
    with request_scope(None, "summarize_terms", "translate"):
        with pytest.raises(OmlxError) as error:
            first.summarize_terms(source)
    assert error.value.execution_state == "unknown"
    assert json.loads(state["requests"][0][1])["max_tokens"] == 2048
    changed = OmlxTranslate(model="synthetic", max_tokens=8192,
                             client=_observed_client(tmp_path, url, config={"max_tokens": 8192}))

    with request_scope(None, "summarize_terms", "translate"):
        with pytest.raises(RequestReplayBlocked):
            changed.summarize_terms(source)

    assert state["calls"] == 1 and len(_rows(tmp_path)) == 1


def test_reference_auto_asr_cannot_replay_unknown_when_main_prompt_changes(tmp_path, inference_server):
    from yt2zh.backends.omlx_client import OmlxError
    from yt2zh.backends.omlx_asr import OmlxASR
    url, state = inference_server
    audio = tmp_path / "reference.wav"
    wavutil.write_wav(audio, wavutil.sine(2))
    first = OmlxASR(model="Qwen3-ASR-test", language="en", prompt="first source terms",
                    client=_observed_client(tmp_path, url, role="asr", config={"prompt": "first source terms"}))
    with request_scope(None, "reference_asr", "synthesize"):
        with pytest.raises(OmlxError) as error:
            first.transcribe_reference(audio)
    assert error.value.execution_state == "unknown"
    assert b'name="language"' not in state["requests"][0][1]
    assert b'name="prompt"' not in state["requests"][0][1]
    changed = OmlxASR(model="Qwen3-ASR-test", language="zh", prompt="changed source terms",
                      client=_observed_client(tmp_path, url, role="asr", config={"prompt": "changed source terms", "language": "zh"}))

    with request_scope(None, "reference_asr", "synthesize"):
        with pytest.raises(RequestReplayBlocked):
            changed.transcribe_reference(audio)

    assert state["calls"] == 1 and len(_rows(tmp_path)) == 1


@pytest.mark.parametrize("interrupted", [None, "unknown", "received"])
def test_core_configuration_update_allows_only_committed_same_wire_generation(
        tmp_path, inference_server, interrupted):
    from yt2zh.backends.omlx_client import OmlxClient, OmlxError
    from yt2zh.schemas import TranscriptArtifact
    from yt2zh.task_core import TaskManager
    url, state = inference_server
    state["mode"] = "success"
    source = tmp_path / "original.wav"
    wavutil.write_wav(source, wavutil.sine(6))

    class WireSummary(MockTranslateBackend):
        def __init__(self, options):
            self.tokens = options.services.roles["translate"].max_tokens
            self.client = OmlxClient(base_url=url, api_key="", timeout=2)
            self.client.request_config_hash = options.services.role_fingerprint("translate")
        def summarize_terms(self, segments):
            self.client._post_json("/chat/completions", {
                "model": "synthetic", "messages": [{"role": "user", "content": "same summary input"}],
                "max_tokens": min(self.tokens, 2048)})
            return super().summarize_terms(segments)

    def backend_factory(options):
        return Backends(MockASRBackend(), WireSummary(options), MockTTSBackend(), rewriter=MockTranslateBackend())
    manager = TaskManager(tmp_path / "jobs", backend_factory=backend_factory)
    try:
        options = JobOptions(mock=True, clone_voice=False, output="wav")
        runner = manager.create(str(source), options)
        assert manager.run_sync(runner, str(source)).state == "done"
        assert state["calls"] == 1 and _rows(runner.job_dir)[0]["state"] == "completed"
        source_before = (runner.job_dir / "01_source.wav").read_bytes()
        if interrupted:
            # A later explicit attempt can fail after an older complete output
            # exists. Changing configuration must never authorize that attempt.
            runner.requests.authorize_reexecution("translate", include_unknown=False)
            transcript = TranscriptArtifact.model_validate_json(
                (runner.job_dir / "03_transcript.json").read_text())
            state["mode"] = "drop" if interrupted == "unknown" else "success"
            with request_scope(None, "terms", "translate"):
                if interrupted == "unknown":
                    with pytest.raises(OmlxError):
                        runner.backends.translator.summarize_terms(transcript.segments)
                else:
                    runner.backends.translator.summarize_terms(transcript.segments)
            assert _rows(runner.job_dir)[-1]["state"] == interrupted
        proposed = runner.options.model_copy(deep=True)
        proposed.services.roles["translate"].max_tokens = 8192
        manager.update_options(runner.job_id, proposed)
        calls_before = state["calls"]

        result = manager.run_sync(runner, str(source))

        if interrupted:
            assert result.state == "failed" and result.error.code == "REQUEST_RESULT_UNKNOWN"
            assert state["calls"] == calls_before
            assert _rows(runner.job_dir)[-1]["state"] == interrupted
            assert not _rows(runner.job_dir)[-1].get("retry_authorized", False)
        else:
            assert result.state == "done" and state["calls"] == calls_before + 1
            assert state["requests"][0] == state["requests"][1]
            assert _rows(runner.job_dir)[0]["retry_authorized"] is True
            assert [row["state"] for row in _rows(runner.job_dir)] == ["completed", "completed"]
            assert manager.run_sync(runner, str(source)).state == "done"
            assert state["calls"] == 2
        assert (runner.job_dir / "01_source.wav").read_bytes() == source_before
    finally:
        manager.close()


def test_main_asr_prompt_change_rebuilds_completed_unbiased_reference_without_reusing_source(
        tmp_path, inference_server):
    import hashlib
    from yt2zh.backends.omlx_client import OmlxClient
    from yt2zh.task_core import TaskManager
    url, state = inference_server
    state["mode"] = "success"
    source = tmp_path / "original.wav"
    wavutil.write_wav(source, wavutil.sine(9))

    class ReferenceASR(MockASRBackend):
        def __init__(self, options):
            self.client = OmlxClient(base_url=url, api_key="", timeout=2)
            self.client.request_config_hash = options.services.role_fingerprint("asr")
        def transcribe(self, audio):
            segments = super().transcribe(audio)
            for segment in segments:
                segment.words = []
                segment.quality_flags = ["ASR_TIMING_ESTIMATED"]
            return segments
        def transcribe_reference(self, audio):
            self.client._post_json("/audio/transcriptions", {
                "model": "synthetic-reference", "audio_sha256": hashlib.sha256(audio.read_bytes()).hexdigest()})
            return [Segment(id=1, start=0, end=8, text="Independent reference audio transcript.")]

    def factory(options):
        return Backends(ReferenceASR(options), MockTranslateBackend(), MockTTSBackend(), rewriter=MockTranslateBackend())
    manager = TaskManager(tmp_path / "jobs", backend_factory=factory)
    try:
        runner = manager.create(str(source), JobOptions(mock=True, clone_voice=True, output="wav"))
        assert manager.run_sync(runner, str(source)).state == "done"
        source_before = (runner.job_dir / "01_source.wav").read_bytes()
        assert state["calls"] == 1 and _rows(runner.job_dir)[0]["stage"] == "synthesize"
        assert _rows(runner.job_dir)[0]["state"] == "completed"
        proposed = runner.options.model_copy(deep=True)
        proposed.services.roles["asr"].prompt = "changed main-video vocabulary"
        manager.update_options(runner.job_id, proposed)

        assert manager.run_sync(runner, str(source)).state == "done"

        assert state["calls"] == 2 and state["requests"][0] == state["requests"][1]
        assert [row["state"] for row in _rows(runner.job_dir)] == ["completed", "completed"]
        assert _rows(runner.job_dir)[0]["retry_authorized"] is True
        assert (runner.job_dir / "01_source.wav").read_bytes() == source_before
    finally:
        manager.close()


def test_local_model_history_is_measured_at_response_and_survives_reopen(tmp_path, monkeypatch):
    from yt2zh import request_state
    ticks = iter((10.0, 10.25, 11.0, 11.5))
    monkeypatch.setattr(request_state.time, "monotonic", lambda: next(ticks))
    journal = RequestJournal(tmp_path)
    ident = {"model_id": "index-translate-9b", "weights_sha256": "1" * 64, "path": "/private/model"}
    first = journal(_event(role="rewrite", native_model=ident))
    journal(_event("sent", attempt_id=first))
    journal(_event("received", attempt_id=first, native_usage={
        "prompt_tokens": 50, "generated_tokens": 9, "cached_tokens": 12,
        "first_token_ms": 51.4, "worker_peak_bytes": 1_241_000_000, "response": "private text"}))
    journal.mark_attempt_completed(first)
    audio = {"model_id": "qwen3-tts-base", "weights_sha256": "2" * 64}
    key = digest("second independent request")
    second = journal(_event(role="tts", request_key=key, native_model=audio, native_setup_ms=17))
    journal(_event("sent", request_key=key, attempt_id=second))
    journal(_event("unknown", request_key=key, attempt_id=second))
    journal(_event("prepared", request_key=digest("external service")))
    rows = RequestJournal(tmp_path).native_model_summary()
    assert len(rows) == 2
    text, sound = rows
    assert (text["elapsed_ms"], text["first_token_total_ms"], text["first_token_samples"]) == (250, 51.4, 1)
    assert (text["cached_tokens"], text["generated_tokens"], text["responses"], text["role"]) == (12, 9, 1, "rewrite")
    assert (sound["elapsed_ms"], sound["responses"], sound["unresolved"]) == (517, 0, 1)
    assert text["worker_peak_bytes"] == 1_241_000_000 and "worker_peak_bytes" not in sound
    data = (tmp_path / JOURNAL_NAME).read_text()
    assert "/private/model" not in data and "private text" not in data


def test_unavailable_or_invalid_performance_data_never_changes_replay_or_exposes_text(tmp_path):
    journal = RequestJournal(tmp_path)
    ident = {"model_id": "/private/file", "weights_sha256": "c" * 64}
    journal(_event(native_model=ident))
    journal(_event("sent"))
    journal(_event("received", native_usage={"prompt_tokens": 1000}))
    assert RequestJournal(tmp_path).native_model_summary() == []
    assert "/private/file" not in (tmp_path / JOURNAL_NAME).read_text()
    with pytest.raises(RequestReplayBlocked):
        RequestJournal(tmp_path)(_event())
