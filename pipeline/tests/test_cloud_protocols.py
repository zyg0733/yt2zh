"""Cloud protocol behavior using only temporary loopback fixtures, never cloud."""
from __future__ import annotations

import base64
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import threading
import wave

import pytest

from yt2zh.backends.cloud_client import CloudTTS, OpenAIClient, OpenAICompatibleClient, SiliconFlowClient
from yt2zh.backends.omlx_client import OmlxError
from yt2zh.errors import JobCanceledError


def wav_bytes(frames: int = 1600, rate: int = 16000) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x01\x01" * frames)
    return output.getvalue()


@pytest.fixture(autouse=True)
def loopback_connections_only(monkeypatch):
    """Fail closed if any test accidentally tries a real external API."""
    original = socket.create_connection
    def guarded(address, *args, **kwargs):
        assert address[0] in ("127.0.0.1", "localhost", "::1"), "Real cloud connections are forbidden"
        return original(address, *args, **kwargs)
    monkeypatch.setattr(socket, "create_connection", guarded)


@pytest.fixture
def service():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            self.server.reads.append(self.path)
            self.send_response(200)
            raw = json.dumps({"data": self.server.models}).encode()
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.server.requests.append((self.path, dict(self.headers), body))
            self.server.received.set()
            if self.server.mode == "disconnect":
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            if self.server.mode == "wait":
                self.server.release.wait(2)
            status = self.server.status
            raw = self.server.raw
            if raw is None:
                raw = wav_bytes() if self.path.endswith("/audio/speech") else b'{"text":"Hello","choices":[{"message":{"content":"Chinese"},"finish_reason":"stop"}]}'
            self.send_response(status)
            if status == 307:
                self.send_header("Location", self.server.base + "/stolen")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.requests, server.status, server.raw, server.mode = [], 200, None, "normal"
    server.reads, server.models = [], []
    server.received, server.release = threading.Event(), threading.Event()
    server.base = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        thread.join(2)


@pytest.fixture
def audio(tmp_path):
    path = tmp_path / "片段.wav"
    path.write_bytes(wav_bytes())
    return path


def client(service, cls=OpenAICompatibleClient, **kwargs):
    return cls(base_url=service.base + "/gateway/api", api_key="", **kwargs)


def test_mlx_serve_exact_local_model_required_for_every_generation(service, audio):
    from yt2zh.backends.factory import service_client
    from yt2zh.backends.omlx_asr import OmlxASR
    from yt2zh.providers import local_service_config, ProviderProfile
    from yt2zh.timing_evidence import TimingEvidenceUnavailable

    config = local_service_config()
    config.providers.append(ProviderProfile(id="mac", dialect="mlx_serve", base_url=service.base + "/v1"))
    for role in ("asr", "translate", "rewrite"):
        config.roles[role].provider_id = "mac"
    chat = service_client(config, "translate")
    rewrite = service_client(config, "rewrite")
    asr = service_client(config, "asr")
    service.models = [{"id": "local-text", "capabilities": ["chat", "json_schema"]},
                      {"id": "qwen3-asr", "capabilities": ["transcription"]},
                      {"id": "text@peer", "capabilities": ["chat"]}]
    assert [row["id"] for row in chat.list_models()["data"]] == ["local-text", "qwen3-asr"]
    messages = [{"role": "user", "content": "synthetic"}]
    schema = {"type": "json_schema", "json_schema": {"name": "answer", "schema": {"type": "object"}}}
    response = chat.chat_completions(messages, "local-text", max_tokens=128, response_format=schema)
    assert response["choices"][0]["message"]["content"] == "Chinese"
    rewrite.chat_completions(messages, "local-text", max_tokens=24)
    service.raw = b'{"text":"Hi","language":"en","segments":[{"start":0,"end":0.1,"text":"Hi"}]}'
    with pytest.raises(TimingEvidenceUnavailable):
        OmlxASR("qwen3-asr", client=asr, language="en", timestamp_mode="word").transcribe(audio)
    assert [path for path, _, _ in service.requests] == ["/v1/chat/completions"] * 2 + ["/v1/audio/transcriptions"]
    assert json.loads(service.requests[0][2]) == {"messages": messages, "model": "local-text", "max_tokens": 128, "response_format": schema}
    assert b'timestamp_granularities[]' in service.requests[2][2] and b'verbose_json' in service.requests[2][2]
    assert all("Authorization" not in headers for _, headers, _ in service.requests)
    assert service.reads == ["/v1/models"] * 4
    for model in ("missing", "qwen3-asr", "text@peer", "mlx-serve", "/tmp/model"):
        with pytest.raises(OmlxError) as failure:
            chat.chat_completions(messages, model)
        assert failure.value.execution_state == "not_sent"
    service.models[0]["capabilities"] = ["chat"]
    with pytest.raises(OmlxError, match="json_schema"):
        chat.chat_completions(messages, "local-text", response_format=schema)
    service.models.clear()
    with pytest.raises(OmlxError):
        rewrite.chat_completions(messages, "local-text")
    with pytest.raises(OmlxError):
        asr.audio_transcriptions(audio, "qwen3-asr")
    assert len(service.requests) == 3


@pytest.mark.parametrize("cls", [OpenAIClient, OpenAICompatibleClient, SiliconFlowClient])
def test_full_base_path_no_v1_rewrite(service, cls):
    api = client(service, cls)
    api.chat_completions([{"role": "user", "content": "sample"}], "explicit-model", temperature=0)
    path, headers, body = service.requests[0]
    assert path == "/gateway/api/chat/completions"
    assert "Authorization" not in headers
    assert json.loads(body) == {"model": "explicit-model", "messages": [{"role": "user", "content": "sample"}], "temperature": 0}


@pytest.mark.parametrize("cls,field", [(OpenAIClient, "max_completion_tokens"), (OpenAICompatibleClient, "max_tokens"), (SiliconFlowClient, "max_tokens")])
def test_chat_output_budget_mapping_is_dialect_specific(service, cls, field):
    client(service, cls).chat_completions([{"role": "user", "content": "synthetic"}], "explicit-model", max_tokens=128)
    payload = json.loads(service.requests[0][2])
    assert payload[field] == 128
    assert ("max_tokens" if field == "max_completion_tokens" else "max_completion_tokens") not in payload
    assert len(service.requests) == 1


def test_openai_explicit_completion_budget_preserved(service):
    client(service, OpenAIClient).chat_completions([], "explicit-model", max_completion_tokens=64)
    payload = json.loads(service.requests[0][2])
    assert payload["max_completion_tokens"] == 64 and "max_tokens" not in payload
    assert len(service.requests) == 1


def test_openai_duplicate_output_budgets_rejected_before_send(service):
    with pytest.raises(OmlxError) as failure:
        client(service, OpenAIClient).chat_completions([], "explicit-model", max_tokens=128, max_completion_tokens=64)
    assert failure.value.execution_state == "not_sent"
    assert not service.requests


def test_explicit_credentials_only(service, monkeypatch):
    monkeypatch.setenv("OMLX_API_KEY", "synthetic-omlx-secret")
    monkeypatch.setenv("OMLX_BASE_URL", service.base)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-openai-secret")
    api = OpenAIClient(base_url=service.base)
    api.chat_completions([], "model")
    assert api.api_key == ""
    assert "Authorization" not in service.requests[0][1]


@pytest.mark.parametrize("status", [401, 429, 503])
@pytest.mark.parametrize("cls", [OpenAIClient, SiliconFlowClient])
def test_http_failure_no_retry_or_raw_error(service, status, cls):
    service.status, service.raw = status, b'{"error":"synthetic-secret user text"}'
    with pytest.raises(OmlxError) as failure:
        client(service, cls).chat_completions([], "model")
    assert failure.value.status == status
    assert failure.value.execution_state == ("unknown" if status == 503 else "rejected")
    assert "synthetic-secret" not in str(failure.value)
    assert len(service.requests) == 1


def test_redirect_does_not_replay_credentials(service):
    service.status = 307
    api = OpenAIClient(base_url=service.base, api_key="synthetic-test-token")
    with pytest.raises(OmlxError) as failure:
        api.chat_completions([], "model")
    assert failure.value.status == 307
    assert len(service.requests) == 1
    assert service.requests[0][1]["Authorization"] == "Bearer synthetic-test-token"


def test_disconnect_after_received_post_not_retried(service):
    service.mode = "disconnect"
    with pytest.raises(OmlxError) as failure:
        client(service).chat_completions([], "model")
    assert failure.value.execution_state == "unknown"
    assert len(service.requests) == 1


def test_timeout_after_received_post_not_retried(service):
    service.mode = "wait"
    with pytest.raises(OmlxError, match="超时") as failure:
        client(service, timeout=0.1).chat_completions([], "model")
    assert failure.value.execution_state == "unknown"
    assert len(service.requests) == 1


@pytest.fixture
def deadline_interrupted_transport(monkeypatch):
    """Control the deadline and socket interruption without a network race."""
    import http.client
    from types import SimpleNamespace
    import yt2zh.backends.omlx_client as transport_module

    state = SimpleNamespace(now=10.0, shutdown=threading.Event(), canceled=threading.Event(),
                            connections=[], fail_at_connect=False, cancel_after_expiry=False,
                            expire_before_failure=True,
                            failure=http.client.RemoteDisconnected("synthetic transport detail"))

    class Socket:
        def settimeout(self, timeout):
            pass
        def shutdown(self, how):
            state.shutdown.set()

    class Connection:
        def __init__(self, *args, **kwargs):
            self.sock = None
            self.requests = self.close_calls = 0
            state.connections.append(self)
        def connect(self):
            if state.fail_at_connect:
                state.now = 20.0
                raise OSError("synthetic transport detail")
            self.sock = Socket()
        def request(self, *args, **kwargs):
            self.requests += 1
        def getresponse(self):
            if state.expire_before_failure:
                state.now = 20.0
                # shutdown happens only after watch() has marked its expired Event.
                assert state.shutdown.wait(2), "request watcher did not expire"
                # Deliberately roll back only this fake clock, proving that the
                # expired fact is honored even without a second clock comparison.
                state.now = 10.0
            if state.cancel_after_expiry:
                state.canceled.set()
            raise state.failure
        def close(self):
            self.close_calls += 1
            self.sock = None

    monkeypatch.setattr(transport_module, "time", SimpleNamespace(monotonic=lambda: state.now))
    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    state.api = OpenAICompatibleClient(base_url="http://127.0.0.1:1/v1", timeout=5,
                                      is_canceled=state.canceled.is_set)
    state.events = []
    state.api.set_request_observer(state.events.append)
    return state


def test_watcher_expired_http_exception_is_timeout_unknown_once(deadline_interrupted_transport):
    transport = deadline_interrupted_transport
    with pytest.raises(OmlxError, match="超时") as failure:
        transport.api.chat_completions([], "synthetic-model")
    assert transport.shutdown.is_set()
    assert failure.value.execution_state == "unknown"
    assert "synthetic transport detail" not in str(failure.value)
    assert len(transport.connections) == 1
    assert transport.connections[0].requests == 1
    assert transport.connections[0].close_calls == 1
    assert [event["phase"] for event in transport.events] == ["prepared", "sent", "unknown"]
    assert not any(thread.name == f"yt2zh-{transport.api.provider}-request" for thread in threading.enumerate())


def test_elapsed_deadline_transport_error_before_send_is_not_sent_once(deadline_interrupted_transport):
    transport = deadline_interrupted_transport
    transport.fail_at_connect = True
    with pytest.raises(OmlxError, match="超时") as failure:
        transport.api.chat_completions([], "synthetic-model")
    assert failure.value.execution_state == "not_sent"
    assert len(transport.connections) == 1
    assert transport.connections[0].requests == 0
    assert transport.connections[0].close_calls == 1
    assert [event["phase"] for event in transport.events] == ["prepared", "not_sent"]


def test_disconnect_before_deadline_keeps_connection_failure_once(deadline_interrupted_transport):
    transport = deadline_interrupted_transport
    transport.expire_before_failure = False
    with pytest.raises(OmlxError, match="无法连接或读取") as failure:
        transport.api.chat_completions([], "synthetic-model")
    assert "超时" not in str(failure.value)
    assert failure.value.execution_state == "unknown"
    assert not transport.shutdown.is_set()
    assert len(transport.connections) == 1
    assert transport.connections[0].requests == 1
    assert transport.connections[0].close_calls == 1
    assert [event["phase"] for event in transport.events] == ["prepared", "sent", "unknown"]


@pytest.mark.parametrize("transport_failure", ["socket_timeout", "http_exception"])
def test_cancellation_wins_over_expired_transport_once(deadline_interrupted_transport, transport_failure):
    transport = deadline_interrupted_transport
    if transport_failure == "socket_timeout":
        transport.failure = socket.timeout("synthetic transport detail")
    transport.cancel_after_expiry = True
    with pytest.raises(JobCanceledError):
        transport.api.chat_completions([], "synthetic-model")
    assert transport.shutdown.is_set()
    assert len(transport.connections) == 1
    assert transport.connections[0].requests == 1
    assert transport.connections[0].close_calls == 1
    assert [event["phase"] for event in transport.events] == ["prepared", "sent", "unknown"]


def test_cancel_after_received_post_not_retried(service):
    service.mode = "wait"
    canceled = threading.Event()
    api = client(service, timeout=2, is_canceled=canceled.is_set)
    result = []
    def run():
        try:
            api.chat_completions([], "model")
        except Exception as failure:
            result.append(failure)
    thread = threading.Thread(target=run)
    thread.start()
    assert service.received.wait(1)
    canceled.set()
    thread.join(1)
    assert not thread.is_alive()
    assert isinstance(result[0], JobCanceledError)
    assert len(service.requests) == 1


def test_cancel_before_send_has_zero_requests(service):
    with pytest.raises(JobCanceledError):
        client(service, is_canceled=lambda: True).chat_completions([], "model")
    assert not service.requests


def test_whisper_form_preserves_prompt_language_without_omlx_fields(service, audio):
    client(service, OpenAIClient).audio_transcriptions(audio, "whisper-1", language="en", prompt="Sample term")
    path, headers, body = service.requests[0]
    assert path == "/gateway/api/audio/transcriptions"
    assert next(value for key, value in headers.items() if key.lower() == "content-type").startswith("multipart/form-data")
    for text in (b'name="file"', b'name="model"', b'whisper-1', b'name="language"', b'\r\nen\r\n', b'name="prompt"', b'Sample term', b'name="timestamp_granularities[]"'):
        assert text in body
    assert b'name="word_timestamps"' not in body
    assert wav_bytes() in body


@pytest.mark.parametrize("model", ["gpt-transcribe", "gpt-4o-transcribe", "gpt-4o-mini-transcribe-2025-12-15"])
def test_json_only_transcription_models_do_not_claim_timestamps(service, audio, model):
    client(service, OpenAIClient).audio_transcriptions(audio, model)
    body = service.requests[0][2]
    assert b'name="response_format"\r\n\r\njson\r\n' in body
    assert b"timestamp_granularities" not in body
    assert b"word_timestamps" not in body


def test_siliconflow_asr_only_documented_fields(service, audio):
    client(service, SiliconFlowClient).audio_transcriptions(audio, "FunAudioLLM/SenseVoiceSmall")
    body = service.requests[0][2]
    assert b'FunAudioLLM/SenseVoiceSmall' in body
    assert b'response_format' not in body
    assert b'timestamp' not in body


def test_upload_filename_cannot_inject_multipart_headers(service, tmp_path):
    audio = tmp_path / 'quote"\r\nfield.wav'
    audio.write_bytes(wav_bytes())
    client(service).audio_transcriptions(audio, "whisper-1")
    body = service.requests[0][2]
    assert b'filename="audio.wav"' in body
    assert b'quote"\r\nfield' not in body


def test_siliconflow_overlong_wav_rejected_before_send(service, tmp_path):
    audio = tmp_path / "long.wav"
    audio.write_bytes(wav_bytes(3601, 1))
    with pytest.raises(OmlxError, match="一小时"):
        client(service, SiliconFlowClient).audio_transcriptions(audio, "asr")
    assert not service.requests


@pytest.mark.parametrize("option", [{"language": "en"}, {"prompt": "term"}])
def test_siliconflow_unmapped_asr_option_rejected_before_send(service, audio, option):
    with pytest.raises(OmlxError, match="language/prompt"):
        client(service, SiliconFlowClient).audio_transcriptions(audio, "asr", **option)
    assert not service.requests


@pytest.mark.parametrize("cls", [OpenAIClient, SiliconFlowClient])
def test_upload_size_rejected_before_send(service, audio, cls):
    with pytest.raises(OmlxError, match="上传") as failure:
        client(service, cls, max_upload_bytes=10).audio_transcriptions(audio, "asr")
    assert failure.value.execution_state == "not_sent"
    assert not service.requests


def test_openai_ordinary_tts_and_atomic_invalid_response(service, tmp_path):
    out = tmp_path / "speech.wav"
    api = client(service, OpenAIClient)
    api.audio_speech("你好", "tts-1", "alloy", out, {"speed": 1.1})
    assert out.read_bytes() == wav_bytes()
    payload = json.loads(service.requests[0][2])
    assert payload == {"model": "tts-1", "input": "你好", "voice": "alloy", "response_format": "wav", "speed": 1.1}
    service.raw = b"invalid waveform"
    with pytest.raises(OmlxError):
        api.audio_speech("你好", "tts-1", "alloy", out)
    assert out.read_bytes() == wav_bytes()
    assert not list(tmp_path.glob(".yt2zh-cloud-speech-*"))


def test_symlink_output_rejected_before_sending(service, tmp_path):
    original = tmp_path / "protected.wav"
    original.write_bytes(b"original")
    output = tmp_path / "alias.wav"
    output.symlink_to(original)
    with pytest.raises(OmlxError, match="符号链接"):
        client(service).audio_speech("你好", "tts-1", "alloy", output)
    assert not service.requests
    assert original.read_bytes() == b"original"


@pytest.mark.parametrize("field", ["ref_audio", "ref_text", "references"])
def test_openai_clone_fields_preflight_reject(service, tmp_path, field):
    with pytest.raises(OmlxError, match="克隆"):
        client(service, OpenAIClient).audio_speech("你好", "tts-1", "alloy", tmp_path / "out.wav", {field: "sample"})
    assert not service.requests


def test_siliconflow_clone_reference_data_url_and_voice_omission(service, audio, tmp_path):
    api = client(service, SiliconFlowClient)
    backend = CloudTTS("FunAudioLLM/CosyVoice2-0.5B", api, clone_supported=True)
    duration = backend.synthesize("你好", tmp_path / "out.wav", audio, "Hello")
    assert duration == 0.1
    payload = json.loads(service.requests[0][2])
    assert payload["references"] == [{"audio": "data:audio/wav;base64," + base64.b64encode(wav_bytes()).decode(), "text": "Hello"}]
    assert "voice" not in payload and "ref_audio" not in payload and "ref_text" not in payload
    assert payload["response_format"] == "wav" and payload["stream"] is False


def test_clone_requires_explicit_declaration(service, audio, tmp_path):
    with pytest.raises(OmlxError, match="克隆"):
        CloudTTS("cosy", client(service, SiliconFlowClient)).synthesize("你好", tmp_path / "out.wav", audio, "Hello")
    assert not service.requests


def test_ordinary_and_clone_are_exclusive(service, audio, tmp_path):
    with pytest.raises(OmlxError, match="不能同时"):
        CloudTTS("cosy", client(service, SiliconFlowClient), voice="cosy:alex", clone_supported=True).synthesize("你好", tmp_path / "out.wav", audio, "Hello")
    assert not service.requests


def test_siliconflow_client_voice_and_references_exclusive(service, tmp_path):
    with pytest.raises(OmlxError, match="互斥"):
        client(service, SiliconFlowClient).audio_speech("你好", "cosy", "cosy:alex", tmp_path / "out.wav", {"ref_audio": "xxx", "ref_text": "sample"})
    assert not service.requests


def test_siliconflow_reference_duration_project_limit(service, tmp_path):
    encoded = base64.b64encode(wav_bytes(144000)).decode()
    with pytest.raises(OmlxError, match="8秒|8 秒"):
        client(service, SiliconFlowClient).audio_speech("你好", "cosy", None, tmp_path / "out.wav", {"ref_audio": encoded, "ref_text": "sample"})
    assert not service.requests


@pytest.mark.parametrize("references", [[{"audio": "https://example.invalid/ref.wav", "text": "sample"}], [{"audio": "data:audio/wav;base64,invalid!", "text": "sample"}], []])
def test_siliconflow_invalid_reference_rejected(service, tmp_path, references):
    with pytest.raises(OmlxError):
        client(service, SiliconFlowClient).audio_speech("你好", "cosy", None, tmp_path / "out.wav", {"references": references})
    assert not service.requests


def test_ordinary_tts_requires_voice(service, tmp_path):
    with pytest.raises(OmlxError, match="显式"):
        CloudTTS("tts-1", client(service, OpenAIClient)).synthesize("你好", tmp_path / "out.wav", None, None)
    assert not service.requests


def test_unmapped_tts_language_rejected_at_construction(service):
    with pytest.raises(OmlxError, match="language"):
        CloudTTS("tts", client(service), voice="alloy", language="zh")
    assert not service.requests


@pytest.mark.parametrize("kwargs", [{"max_upload_bytes": True}, {"max_upload_bytes": 0}, {"max_upload_bytes": 25_000_001}, {"timeout": float("nan")}])
def test_invalid_limits_preflight_reject(service, kwargs):
    with pytest.raises(OmlxError):
        client(service, **kwargs)
    assert not service.requests


def test_remote_http_requires_explicit_optin():
    with pytest.raises(OmlxError, match="HTTPS"):
        OpenAICompatibleClient(base_url="http://example.invalid/gateway", api_key="")
    assert OpenAICompatibleClient(base_url="http://example.invalid/gateway", api_key="", allow_insecure_http=True).base_url == "http://example.invalid/gateway"


@pytest.mark.parametrize("extras", [{"language": "zh"}, {"speed": float("nan")}, {"speed": True}, {"model": "replacement"}])
def test_unknown_or_invalid_tts_parameter_does_not_send(service, tmp_path, extras):
    with pytest.raises(OmlxError):
        client(service, OpenAIClient).audio_speech("你好", "tts-1", "alloy", tmp_path / "out.wav", extras)
    assert not service.requests


def test_generic_cloud_refuses_omlx_chat_extensions(service):
    with pytest.raises(OmlxError):
        client(service).chat_completions([], "model", chat_template_kwargs={"enable_thinking": False})
    assert not service.requests
