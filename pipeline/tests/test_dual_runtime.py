"""Explicit four-role routing, credentials and conservative admission.

All requests go to disposable loopback fixtures, never a user's model service.
"""
import json
import os
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from conftest import make_test_wav
from test_omlx_backends import FakeOmlxHandler, fake_omlx
from yt2zh import cli, runtime
from yt2zh.backends.factory import build_backends
from yt2zh.backends.lmstudio_client import LMStudioClient
from yt2zh.backends.omlx_client import OmlxClient, OmlxError
from yt2zh.backends.omlx_translate import OmlxTranslate
from yt2zh.capabilities import OPERATIONS, ProbeError, discover_capabilities
from yt2zh.errors import JobCanceledError
from yt2zh.job import JobRunner
from yt2zh.schemas import JobOptions, Segment
from yt2zh.providers import ServiceConfig, local_service_config
from yt2zh.errors import StageError
from yt2zh.telemetry import profile_key


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for key in ("YT2ZH_MOCK", "OMLX_BASE_URL", "OMLX_API_KEY", "LMSTUDIO_BASE_URL", "LMSTUDIO_API_KEY"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def dual_servers(monkeypatch):
    servers, threads = [], []
    for provider in ("omlx", "lmstudio"):
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOmlxHandler)
        server.daemon_threads, server.block_on_close = True, False
        server.requests, server.with_words, server.accept_clone = [], True, True
        server.clone_reject_status = 422
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append(server)
        threads.append(thread)
        prefix = "OMLX" if provider == "omlx" else "LMSTUDIO"
        monkeypatch.setenv(prefix + "_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        monkeypatch.setenv(prefix + "_API_KEY", provider + "-fake-token")
    yield servers
    for server in servers:
        server.shutdown()
        server.server_close()
    for thread in threads:
        thread.join(2)


def dual_options(**overrides):
    config = overrides.pop("services", None) or local_service_config(
        audio_url=os.environ.get("OMLX_BASE_URL", "http://localhost:8000/v1"),
        text_url=os.environ.get("LMSTUDIO_BASE_URL", "http://localhost:1234/v1"),
    )
    return JobOptions(services=config, **overrides)


def role_options(role, **updates):
    options = dual_options()
    config = options.services.model_dump()
    config["roles"][role].update(updates)
    options.services = ServiceConfig.model_validate(config)
    return options


def test_old_saved_options_are_rejected_without_route_migration(tmp_path):
    runner = JobRunner("/synthetic/source.wav", JobOptions(mock=True), build_backends(JobOptions(mock=True)), tmp_path / "jobs")
    path = runner.job_dir / "job.json"
    original = json.loads(path.read_text())
    original["options"].pop("config_version")
    original["options"].pop("services")
    original["options"].update(asr_model="old-asr", translate_model="old-text")
    blob = json.dumps(original)
    path.write_text(blob)
    with pytest.raises(StageError) as caught:
        JobRunner.from_existing(runner.job_dir, runner.backends)
    assert caught.value.code == "CONFIG_VERSION_UNSUPPORTED"
    assert path.read_text() == blob


def test_factory_dual_routes_real_adapter_requests_and_uses_separate_keys(dual_servers, tmp_path):
    audio, text = dual_servers
    options = dual_options()
    backends = build_backends(options)
    assert len({id(backend.client) for backend in (backends.asr, backends.translator, backends.tts, backends.rewriter)}) == 4
    ref = make_test_wav(tmp_path / "ref.wav", seconds=5)
    backends.asr.transcribe(ref)
    terms = backends.translator.summarize_terms([Segment(id=1, start=0, end=1, text="Hello.")])
    backends.translator.translate([Segment(id=1, start=0, end=1, text="Hello.")], terms, 20)
    backends.rewriter.rewrite_for_duration("Hello.", "压缩后的中文", 6, {"terms": []})
    backends.tts.synthesize("你好。", tmp_path / "dub.wav", ref, "Hello.")
    assert [request[1] for request in audio.requests] == ["/v1/audio/transcriptions", "/v1/audio/speech"]
    assert len(text.requests) == 3 and all(request[1] == "/v1/chat/completions" for request in text.requests)
    assert all(request[3]["Authorization"] == "Bearer omlx-fake-token" for request in audio.requests)
    assert all(request[3]["Authorization"] == "Bearer lmstudio-fake-token" for request in text.requests)
    assert all("chat_template_kwargs" not in request[2] for request in text.requests)
    assert [request[2]["temperature"] for request in text.requests] == [0.0, 0.0, 0.3]
    assert text.requests[0][2]["response_format"]["type"] == "json_schema"
    assert text.requests[0][2]["response_format"]["json_schema"]["strict"] is True
    assert all("response_format" not in request[2] for request in text.requests[1:])
    assert text.requests[-1][2]["model"] == options.services.roles["rewrite"].model_id


def test_independent_role_request_parameters_reach_their_transports(dual_servers, tmp_path):
    audio, text = dual_servers
    options = dual_options(clone_voice=False)
    config = options.services.model_dump()
    config["roles"]["asr"].update(language="en", prompt="synthetic terminology")
    config["roles"]["translate"].update(temperature=0.15, max_tokens=256)
    config["roles"]["rewrite"].update(temperature=0.55, max_tokens=128)
    config["roles"]["tts"].update(model_id="Qwen3-TTS-12Hz-1.7B-CustomVoice-8bit", voice="Ryan", language="zh")
    options.services = ServiceConfig.model_validate(config)
    backends = build_backends(options)
    source = make_test_wav(tmp_path / "sample.wav", seconds=2)
    backends.asr.transcribe(source)
    backends.translator.summarize_terms([Segment(id=1, start=0, end=1, text="Hello.")])
    backends.rewriter.rewrite_for_duration("Hello.", "压缩后的中文", 6, {"terms": []})
    backends.tts.synthesize("你好。", tmp_path / "dub.wav", None, None)
    fields = audio.requests[0][2]["fields"]
    assert fields["language"] == ["en"] and fields["prompt"] == ["synthetic terminology"]
    assert [(request[2]["temperature"], request[2]["max_tokens"]) for request in text.requests] == [(0.15, 256), (0.55, 128)]
    assert audio.requests[-1][2]["voice"] == "Ryan" and audio.requests[-1][2]["language"] == "Chinese"
    assert "ref_audio" not in audio.requests[-1][2] and "ref_text" not in audio.requests[-1][2]


@pytest.mark.parametrize("budget,response,error", [
    (49, "这模式很糟，但这就是目前 AI 的实际状态。RLHF 是什么，我可以快速带过，大家似乎都了解。", None),
    (49, "糟糕的模式，但这就是AI现状。RLHF是什么我略过，大家似乎都懂。", "音节预算"),
    (39, "糟糕的模式，但这就是AI现状。RLHF是什么我略过，大家似乎都懂。", "音节预算"),
    (7, "应采用其他方法。", "遗漏固定术语"),
])
def test_lmstudio_duration_wire_uses_reviewed_text_and_rejects_overcompression_or_missing_terms(
        fake_omlx, budget, response, error):
    url, server = fake_omlx
    server.override = lambda handler, body: handler._json({"choices": [{
        "message": {"role": "assistant", "content": response}, "finish_reason": "stop"}]})
    source = ("RLHF is used." if budget == 7 else
              "Horrible pattern, but that is the state of AI. I can blitz through what is RHF because you all seem to know it.")
    saved = ("我们应该采用强化学习的方法。" if budget == 7 else
             "这是个糟糕的模式，但这就是目前 AI 的真实状态。关于 RLHF 是什么，我可以快速带过，因为大家似乎都了解它的基本概念。")
    terms = {"terms": [{"en": "RLHF", "zh": "强化学习"}]} if budget == 7 else {"terms": []}
    terms["summary"] = "摘要中另有名字，不是本次待改写的句子。"
    backend = OmlxTranslate(model="index-homura-9b", rewrite_model="index-homura-9b",
                            temperature=0.3, client=LMStudioClient(base_url=url, api_key=""))
    if error:
        with pytest.raises(OmlxError, match=error) as failure:
            backend.rewrite_for_duration(source, saved, budget, terms)
        assert failure.value.execution_state == "invalid_response"
    else:
        assert backend.rewrite_for_duration(source, saved, budget, terms) == response
    assert len(server.requests) == 1
    method, path, raw, headers = server.requests[0]
    assert (method, path) == ("POST", "/v1/chat/completions")
    assert "Authorization" not in headers
    payload = json.loads(raw)
    assert payload["model"] == "index-homura-9b" and payload["temperature"] == 0.3
    assert payload["max_tokens"] != budget and "chat_template_kwargs" not in payload
    assert len(payload["messages"]) == 1 and payload["messages"][0]["role"] == "user"
    prompt = payload["messages"][0]["content"]
    assert prompt.startswith(f"请将以下文本翻译为中文，译文严格控制在 {budget} 个音节。")
    assert "保留原意" not in prompt
    assert "直接输出翻译结果，不要进行任何解释。\n\n" in prompt
    assert prompt.endswith("\n\n" + saved) and prompt.count(saved) == 1
    assert source not in prompt and terms["summary"] not in prompt
    if budget == 7:
        assert "RLHF -> 强化学习" in prompt
    else:
        assert 'AI:AI' in prompt and 'RLHF:RLHF' in prompt
        assert 'RHF:RHF' not in prompt
        assert '否定范围' in prompt and '数值与单位' in prompt


def test_credentials_remain_provider_scoped_even_at_same_origin(monkeypatch):
    endpoint = "http://localhost:9000/v1"
    for prefix, token in (("OMLX", "audio-secret"), ("LMSTUDIO", "text-secret")):
        monkeypatch.setenv(prefix + "_BASE_URL", endpoint)
        monkeypatch.setenv(prefix + "_API_KEY", token)
    assert OmlxClient(base_url=endpoint).api_key == "audio-secret"
    assert LMStudioClient(base_url=endpoint).api_key == "text-secret"
    monkeypatch.delenv("LMSTUDIO_API_KEY")
    assert LMStudioClient(base_url=endpoint).api_key is None


@pytest.mark.parametrize("selection,expected", [("same", "Bearer text-secret"), ("different", None), ("explicit_empty", None)])
def test_lmstudio_key_is_bound_to_own_origin(fake_omlx, monkeypatch, selection, expected):
    url, server = fake_omlx
    monkeypatch.setenv("OMLX_API_KEY", "never-text")
    monkeypatch.setenv("LMSTUDIO_BASE_URL", url if selection != "different" else "http://127.0.0.1:1/v1")
    monkeypatch.setenv("LMSTUDIO_API_KEY", "text-secret")
    client = LMStudioClient(base_url=url, **({"api_key": ""} if selection == "explicit_empty" else {}))
    client.list_models()
    assert server.requests[-1][3].get("Authorization") == expected


@pytest.mark.parametrize("method", ["audio_speech", "audio_transcriptions", "list_voices"])
def test_lmstudio_rejects_audio_before_transport(monkeypatch, method):
    monkeypatch.setattr(LMStudioClient, "_open", lambda *args: pytest.fail("audio reached text service"))
    with pytest.raises(OmlxError, match="LM Studio"):
        getattr(LMStudioClient(), method)()


@pytest.mark.parametrize("url", ["http://user:private-token@localhost/v1", "http://localhost/v1?token=private-token", "file:///private-token", "http://localhost:0/v1", "http://localhost/v1\x01"])
def test_lmstudio_configuration_errors_do_not_echo_input(url):
    with pytest.raises(OmlxError) as caught:
        LMStudioClient(base_url=url)
    assert "LM Studio" in str(caught.value) and "private-token" not in str(caught.value)


def test_lmstudio_unauthorized_stops_without_fallback_or_echo(fake_omlx):
    url, server = fake_omlx
    server.override = lambda handler, body: handler._json({"error": "private-source-and-token"}, status=401)
    client = LMStudioClient(base_url=url, api_key="private-source-and-token")
    with pytest.raises(OmlxError) as caught:
        OmlxTranslate(model="alias", client=client).summarize_terms([Segment(id=1, start=0, end=1, text="private-source-and-token")])
    assert caught.value.status == 401
    assert "LM Studio" in str(caught.value) and "private-source-and-token" not in str(caught.value)
    assert len(server.requests) == 1


@pytest.mark.parametrize("error", [
    {"param": "model", "type": "invalid_request_error", "message": 'Failed to load model "private-model": private-source-and-token'},
    {"param": "model", "code": "model_load_failed", "message": "private-source-and-token"},
    {"param": "model", "type": "model_loading_failed", "message": "private-source-and-token"},
    {"param": "model", "type": "invalid_request_error", "message": 'Model "private-model" has failed to load: private-source-and-token'},
])
def test_lmstudio_load_failure_has_actionable_redacted_hint_without_retry(fake_omlx, error):
    url, server = fake_omlx
    server.override = lambda handler, body: handler._json({"error": error}, status=400)
    client = LMStudioClient(base_url=url, api_key="private-source-and-token")
    with pytest.raises(OmlxError) as caught:
        client.chat_completions([{"role": "user", "content": "private-source-and-token"}], "private-model")
    assert caught.value.status == 400 and not caught.value.clone_rejected
    assert str(caught.value) == "LM Studio无法执行所选模型，请在服务端检查模型状态后重新生成"
    assert caught.value.error_kind == "model_unavailable"
    assert "private-model" not in str(caught.value) and "private-source-and-token" not in str(caught.value)
    assert len(server.requests) == 1 and server.requests[0][:2] == ("POST", "/v1/chat/completions")


@pytest.mark.parametrize("payload", [
    {"error": {"param": "messages", "type": "model_load_failed", "message": "Failed to load model"}},
    {"error": {"type": "model_load_failed", "message": "Failed to load model"}},
    {"error": {"param": "model", "type": "invalid_request_error", "message": "Invalid model identifier private-source-and-token"}},
    {"error": {"param": "model", "type": "invalid_request_error", "message": "Failed to load image private-source-and-token"}},
    {"error": "Failed to load model private-source-and-token"},
    ["Failed to load model private-source-and-token"],
])
def test_lmstudio_unrelated_errors_keep_generic_status_and_redaction(fake_omlx, payload):
    url, server = fake_omlx
    server.override = lambda handler, body: handler._json(payload, status=400)
    with pytest.raises(OmlxError) as caught:
        LMStudioClient(base_url=url).chat_completions([{"role": "user", "content": "private-source-and-token"}], "private-model")
    assert caught.value.status == 400
    assert str(caught.value) == "LM Studio 服务返回 HTTP 400，请检查服务权限与请求配置"
    assert caught.value.error_kind is None
    assert len(server.requests) == 1


@pytest.mark.parametrize("provider,operation,status", [
    ("omlx", "chat", 400), ("lmstudio", "models", 400), ("lmstudio", "chat", 422),
])
def test_model_load_hint_is_scoped_to_lmstudio_chat_400(fake_omlx, provider, operation, status):
    url, server = fake_omlx
    server.override = lambda handler, body: handler._json({"error": {"param": "model", "type": "model_load_failed"}}, status=status)
    client = (LMStudioClient if provider == "lmstudio" else OmlxClient)(base_url=url)
    with pytest.raises(OmlxError) as caught:
        if operation == "models": client.list_models()
        else: client.chat_completions([{"role": "user", "content": "source"}], "alias")
    assert caught.value.status == status and "无法执行所选模型" not in str(caught.value)
    assert caught.value.error_kind is None
    assert len(server.requests) == 1


@pytest.mark.parametrize("framing", ["oversize", "unknown_oversize", "truncated", "invalid_json"])
def test_lmstudio_bad_error_body_keeps_generic_and_reads_at_most_16k(fake_omlx, monkeypatch, framing):
    import http.client
    url, server = fake_omlx
    raw = json.dumps({"error": {"param": "model", "message": "Failed to load model private-source-and-token"}}).encode()
    if framing in ("oversize", "unknown_oversize"): raw += b" " * 16384
    if framing == "invalid_json": raw = b"private-source-and-token is not JSON"
    def fail(handler, body):
        handler.send_response(400)
        if framing != "unknown_oversize":
            handler.send_header("Content-Length", str(len(raw) + (1 if framing == "truncated" else 0)))
        handler.end_headers()
        handler.wfile.write(raw)
    server.override = fail
    read = http.client.HTTPResponse.read1
    sizes = []
    def track(response, count):
        chunk = read(response, count)
        sizes.append(len(chunk))
        return chunk
    monkeypatch.setattr(http.client.HTTPResponse, "read1", track)
    with pytest.raises(OmlxError) as caught:
        LMStudioClient(base_url=url).chat_completions([{"role": "user", "content": "source"}], "alias")
    assert caught.value.status == 400
    assert str(caught.value) == "LM Studio 服务返回 HTTP 400，请检查服务权限与请求配置"
    assert sum(sizes) <= 16384 and len(server.requests) == 1


@pytest.mark.parametrize("cancel_request", [False, True])
def test_lmstudio_error_inspection_is_bounded_and_cancel_is_not_a_hint(fake_omlx, cancel_request):
    url, server = fake_omlx
    headers_sent, release, cancel = threading.Event(), threading.Event(), threading.Event()
    def slow_error(handler, body):
        handler.send_response(400)
        handler.send_header("Content-Length", "1000")
        handler.end_headers()
        handler.wfile.flush()
        headers_sent.set()
        release.wait(3)
    server.override = slow_error
    errors = []
    client = LMStudioClient(base_url=url, timeout=10, is_canceled=cancel.is_set)
    def run():
        try: client.chat_completions([{"role": "user", "content": "source"}], "alias")
        except BaseException as exc: errors.append(exc)
    thread = threading.Thread(target=run)
    start = time.monotonic()
    thread.start()
    try:
        assert headers_sent.wait(1)
        if cancel_request: cancel.set()
        thread.join(1 if cancel_request else 1.5)
        assert not thread.is_alive() and len(errors) == 1
        if cancel_request:
            assert isinstance(errors[0], JobCanceledError)
        else:
            assert isinstance(errors[0], OmlxError) and errors[0].status == 400
            assert str(errors[0]) == "LM Studio 服务返回 HTTP 400，请检查服务权限与请求配置"
            assert time.monotonic() - start < 1.5
        assert len(server.requests) == 1
    finally:
        release.set()
        thread.join(1)


def test_lmstudio_redirect_and_proxy_do_not_replay_post(fake_omlx, monkeypatch):
    url, server = fake_omlx
    def redirect(handler, body):
        handler.send_response(307)
        handler.send_header("Location", "http://127.0.0.1:9/private-token")
        handler.send_header("Content-Length", "0")
        handler.end_headers()
    server.override = redirect
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    with pytest.raises(OmlxError) as caught:
        LMStudioClient(base_url=url).chat_completions([{"role": "user", "content": "source"}], "alias")
    assert caught.value.status == 307 and len(server.requests) == 1
    assert "private-token" not in str(caught.value)


@pytest.mark.parametrize("entry", ["new", "restored"])
def test_new_and_restored_runner_cancel_reaches_both_transports(tmp_path, entry):
    options = dual_options()
    backends = build_backends(options)
    runner = JobRunner("/synthetic/source.wav", options, backends, tmp_path / "jobs")
    if entry == "restored":
        runner = JobRunner.from_existing(runner.job_dir, build_backends(options), tmp_path / "jobs")
    runner.cancel()
    for backend in (runner.backends.asr, runner.backends.translator, runner.backends.tts, runner.backends.rewriter):
        with pytest.raises(JobCanceledError):
            backend.client.list_models()


def test_lmstudio_cancel_interrupts_inflight_without_post_retry(fake_omlx):
    url, server = fake_omlx
    started, release, cancel = threading.Event(), threading.Event(), threading.Event()
    def hang(handler, body):
        started.set()
        release.wait(2)
    server.override = hang
    errors = []
    client = LMStudioClient(base_url=url, timeout=3, is_canceled=cancel.is_set)
    def run():
        try: client.chat_completions([{"role": "user", "content": "source"}], "alias")
        except BaseException as exc: errors.append(type(exc))
    thread = threading.Thread(target=run)
    thread.start()
    assert started.wait(1)
    cancel.set()
    thread.join(1)
    release.set()
    assert not thread.is_alive() and errors == [JobCanceledError] and len(server.requests) == 1


@pytest.mark.parametrize("bad_content,finish", [("<think>private</think>你好", "stop"), ("你好", "length"), (None, "stop"), ("", "stop"), ("你好", "tool_calls")])
def test_lmstudio_rejects_invalid_chat_content_before_speech(bad_content, finish):
    class Client:
        provider, service_name = "lmstudio", "LM Studio"
        def chat_completions(self, *args, **kwargs):
            return {"choices": [{"message": {"content": bad_content}, "finish_reason": finish}]}
    with pytest.raises(OmlxError, match="LM Studio"):
        OmlxTranslate(model="alias", client=Client()).rewrite_shorter("你好", 8)


def test_dual_inventory_cannot_satisfy_text_models_from_audio_provider(monkeypatch):
    options = dual_options()
    monkeypatch.setattr(OmlxClient, "list_models", lambda self: {"data": [{"id": model} for model in runtime.required_models(options)]})
    monkeypatch.setattr(LMStudioClient, "list_models", lambda self: {"data": [{"id": options.services.roles["asr"].model_id}]})
    result = runtime.preflight(options, probe=True)
    assert not result["ok"] and result["inventory_complete"]
    assert result["services"]["audio"]["ok"]
    assert result["services"]["text"]["missing_models"] == [options.services.roles["translate"].model_id, options.services.roles["rewrite"].model_id]
    assert result["services"]["text"]["provider"] == "lmstudio"


def test_dual_inventory_both_services_checked_when_text_auth_fails(monkeypatch):
    options = dual_options()
    calls = []
    def audio(self):
        calls.append("omlx")
        return {"data": [{"id": options.services.roles[role].model_id} for role in ("asr", "tts")]}
    def text(self):
        calls.append("lmstudio")
        raise OmlxError("LM Studio 服务返回 HTTP 401", status=401)
    monkeypatch.setattr(OmlxClient, "list_models", audio)
    monkeypatch.setattr(LMStudioClient, "list_models", text)
    result = runtime.preflight(options, probe=True)
    assert calls == ["omlx", "lmstudio"] and not result["inventory_complete"]
    assert result["services"]["audio"]["inventory_models"] == sorted(options.services.roles[role].model_id for role in ("asr", "tts"))
    assert result["services"]["text"]["inventory_status"] == "unauthorized"


@pytest.mark.parametrize("payload", [{"data": [None]}, {"data": [{"id": ""}]}, {"data": [{"id": "alias\x01"}]}, {"data": {}}, []])
def test_dual_invalid_inventory_never_turns_green(monkeypatch, payload):
    options = dual_options()
    monkeypatch.setattr(OmlxClient, "list_models", lambda self: {"data": [{"id": options.services.roles[role].model_id} for role in ("asr", "tts")]})
    monkeypatch.setattr(LMStudioClient, "list_models", lambda self: payload)
    result = runtime.preflight(options, probe=True)
    assert not result["ok"] and not result["services"]["text"]["inventory_complete"]
    assert result["services"]["audio"]["ok"]


def test_dual_capabilities_separate_inventory_and_never_probe_lmstudio_admin():
    calls = []
    class Probe:
        def __init__(self, base, api_key=None): self.base = base
        def get_json(self, path, **kwargs):
            calls.append((self.base, path))
            if path == "/openapi.json":
                return {"openapi": "3.1", "paths": {p: {m: {}} for p, m in OPERATIONS.values()}}
            if path == "/admin/api/models": return {"models": [{"id": "audio-alias", "loaded": True}]}
            return {"data": [{"id": "text-alias" if ":1234/" in self.base else "audio-alias"}]}
    report = discover_capabilities(dual_options(), probe_factory=Probe)
    audio, text = report["services"]["audio"], report["services"]["text"]
    assert audio["inventory_models"] == ["audio-alias"] and text["inventory_models"] == ["text-alias"]
    assert text["residency"]["truth"] == "unknown"
    assert set(text["operations"]) == {"chat", "inventory"}
    assert not text["operations"]["chat"]["verified"]
    assert not any(":1234/" in base and "/admin" in path for base, path in calls)


def test_dual_capabilities_text_schema_missing_preserves_inventory_unknown_api():
    class Probe:
        def __init__(self, base, api_key=None): pass
        def get_json(self, path, **kwargs):
            if path == "/openapi.json": raise ProbeError("not_found")
            return {"data": [{"id": "alias"}]}
    text = discover_capabilities(dual_options(), probe_factory=Probe)["services"]["text"]
    assert text["inventory_status"] == "observed"
    assert text["operations"]["chat"]["advertised"] is None and not text["operations"]["chat"]["verified"]


@pytest.mark.parametrize("quantization", ["Q4_K_M", "Q6_K", "Q8_0", "F16"])
def test_gguf_hint_matches_filename_and_is_conservative(quantization):
    estimate = runtime.estimate_model_gb("IndexTeam/Index-Homura-9B-GGUF", quantization)
    assert estimate == runtime.estimate_model_gb(f"Index-Homura-9B-{quantization}.gguf")
    nominal_bits = int(quantization[1]) if quantization.startswith("Q") else 16
    assert estimate > 9 * nominal_bits / 8


def test_missing_quantization_uses_conservative_default_and_marks_basis():
    options = role_options("translate", quantization=None)
    footprint, _ = runtime.stage_admission("translate", options)
    assert footprint == 0
    binding = runtime.stage_model_bindings("translate", options)[0]
    assert binding["estimated_gb"] == runtime.estimate_model_gb(options.services.roles["translate"].model_id)
    assert binding["quantization"] is None and binding["estimate_basis"] == "external_service_advisory_not_residency"
    assert binding["execution_scope"] == "external_http" and binding["client_working_set_gb"] is None
    assert binding["provider"] == "lmstudio" and binding["origin"] == "http://localhost:1234"


@pytest.mark.parametrize("model", ["Index-Homura-9B-Q6_K.gguf", "Index-Homura-9B-BF16.gguf", "Index-Homura-9B-8bit"])
def test_default_quantization_cannot_understate_more_precise_model_id(model):
    assert runtime.estimate_model_gb(model, "Q4_K_S") >= runtime.estimate_model_gb(model)


def test_gguf_extension_preserves_parameter_size_without_quantization():
    assert runtime.estimate_model_gb("Index-Homura-9B.gguf") == runtime.estimate_model_gb("index-homura-9b")


def test_disabled_homura_never_reserves_or_falls_back_to_main_translation():
    options = dual_options()
    config = options.services.model_dump()
    config["roles"]["rewrite"] = None
    config["roles"]["translate"]["quantization"] = "Q6_K"
    options.services = ServiceConfig.model_validate(config)
    bindings = runtime.stage_model_bindings("align", options)
    assert [binding["role"] for binding in bindings] == ["tts"]
    assert bindings[0]["model"] == options.services.roles["tts"].model_id
    assert build_backends(options).rewriter is None


@pytest.mark.parametrize("quantization", ["Q4", "Q6", "unknown", "Q4_K_M\x01"])
def test_bad_quantization_is_rejected(quantization):
    with pytest.raises(ValueError): role_options("translate", quantization=quantization)


def test_shared_stage_keeps_separate_provider_hints_without_reserving_http_weights():
    options = role_options("rewrite", model_id="same-9B", quantization="Q6_K")
    config = options.services.model_dump()
    config["roles"]["tts"]["model_id"] = "same-9B"
    options.services = ServiceConfig.model_validate(config)
    required, models = runtime.stage_admission("align", options)
    assert models == ["same-9B"]
    assert required == 0
    bindings = runtime.stage_model_bindings("align", options)
    assert len(bindings) == 2
    assert sum(item["estimated_gb"] for item in bindings) == (runtime.estimate_model_gb("same-9B", "Q6_K")
                                                            + runtime.estimate_model_gb("same-9B"))


def test_usage_hints_separate_provider_origin_and_do_not_claim_loaded():
    scheduler = runtime.ResourceScheduler({"inference": 1}, memory_provider=lambda: runtime.MemorySnapshot(64, 60, "test"))
    first = role_options("translate", model_id="same-9B")
    bindings = runtime.stage_model_bindings("translate", first)
    lease = scheduler.acquire(job_id="first", resource="inference", is_canceled=lambda: False, memory_gb=1, models=["same-9B"], model_bindings=bindings)
    lease.release()
    second = first.model_copy(deep=True)
    config = second.services.model_dump()
    config["providers"][1]["base_url"] = "http://localhost:1235/v1"
    second.services = ServiceConfig.model_validate(config)
    bindings = runtime.stage_model_bindings("translate", second)
    lease = scheduler.acquire(job_id="second", resource="inference", is_canceled=lambda: False, memory_gb=1, models=["same-9B"], model_bindings=bindings)
    snap = scheduler.snapshot()
    rows = snap["residency"]["recent_models"]
    assert len(rows) == 2 and {row["origin"] for row in rows} == {"http://localhost:1234", "http://localhost:1235"}
    assert all(row["model"] == "same-9B" and row["provider"] == "lmstudio" and "loaded" not in row for row in rows)
    assert snap["residency"]["truth"] == "usage_hint" and snap["memory"]["reserved_active_gb"] == 1
    lease.release()
    assert all(row["active"] == 0 for row in scheduler.snapshot()["residency"]["recent_models"])


def test_dual_snapshot_preserves_explicit_urls_without_environment_migration(monkeypatch):
    monkeypatch.setenv("OMLX_BASE_URL", "http://localhost:8001/proxy")
    monkeypatch.setenv("LMSTUDIO_BASE_URL", "http://localhost:1235/proxy/v1/")
    options = JobOptions(services=local_service_config(audio_url="http://localhost:8002/audio", text_url="http://localhost:1236/text/v1"))
    original = options.services.model_dump()
    runtime.freeze_service_endpoints(options)
    assert options.services.model_dump() == original
    assert options.services.profile("asr").base_url == "http://localhost:8002/audio"
    assert options.services.profile("translate").base_url == "http://localhost:1236/text/v1"
    invalid = json.loads(json.dumps(original))
    invalid["providers"][1]["base_url"] = "file:///private-token"
    with pytest.raises(ValueError): ServiceConfig.model_validate(invalid)
    assert options.services.model_dump() == original


@pytest.mark.parametrize("forced", ["option", "mode", "environment"])
def test_mock_snapshot_never_consults_invalid_service_environment(monkeypatch, forced):
    monkeypatch.setenv("OMLX_BASE_URL", "file:///private-token")
    monkeypatch.setenv("LMSTUDIO_BASE_URL", "file:///private-token")
    options = JobOptions(services=local_service_config(), mock=forced == "option", backend_mode="mock" if forced == "mode" else "omlx")
    if forced == "environment": monkeypatch.setenv("YT2ZH_MOCK", "1")
    runtime.freeze_service_endpoints(options)
    assert options.omlx_base_url is None and options.lmstudio_base_url is None
    assert runtime.preflight(options)["ok"]
    assert not isinstance(build_backends(options).translator, OmlxTranslate)


def test_profile_identity_distinguishes_bound_text_endpoint_without_key_or_reference(monkeypatch):
    options = dual_options(voice_ref_text="private-reference")
    key = profile_key("translate", options)
    monkeypatch.setenv("LMSTUDIO_API_KEY", "private-key")
    assert key == profile_key("translate", options.model_copy(update={"voice_ref_text": "another-reference"}))
    config = options.services.model_dump()
    config["providers"][1]["base_url"] = "http://localhost:9999/v1"
    changed = options.model_copy(update={"services": ServiceConfig.model_validate(config)})
    assert key != profile_key("translate", changed)


@pytest.mark.parametrize("backend", ["mock", "embedded"])
def test_unsupported_lmstudio_config_rejected_or_mock_never_probes(backend, monkeypatch):
    monkeypatch.setattr(LMStudioClient, "list_models", lambda self: pytest.fail("unexpected model probe"))
    options = dual_options(backend_mode=backend)
    report = runtime.preflight(options)
    assert report["ok"] == (backend == "mock")


def test_new_cli_defaults_are_versioned_and_unversioned_config_is_rejected(tmp_path):
    from yt2zh.cli_commands import options_from_args
    args = cli.build_parser().parse_args(["run", "/synthetic/source.wav", "--out", str(tmp_path),
        "--asr-execution", "external", "--tts-execution", "external",
        "--translate-execution", "external", "--rewrite-execution", "external"])
    options = options_from_args(args)
    assert options.config_version == 2
    assert options.services.roles["asr"].model_id == "Qwen3-ASR-1.7B-8bit"
    assert options.services.roles["tts"].model_id == "Qwen3-TTS-12Hz-1.7B-Base-8bit"
    assert options.services.roles["translate"].model_id == "index-translate-9b"
    assert options.services.roles["rewrite"].model_id == "index-homura-9b"
    assert options.services.profile("translate").base_url == "http://localhost:1234/v1"
    legacy = tmp_path / "unversioned.json"
    legacy.write_text('{"mock":true,"text_backend":"omlx"}')
    args = cli.build_parser().parse_args(["run", "/synthetic/source.wav", "--config", str(legacy)])
    with pytest.raises(ValueError):
        options_from_args(args)
