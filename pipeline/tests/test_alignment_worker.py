"""Owned worker boundary tests; models are fakes, HTTP/processes are real."""
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import selectors
import socket
import subprocess
import sys
import threading
import types
from urllib import error, request
import wave

import pytest

from yt2zh import alignment_worker as worker

TOKEN = "worker-test-token-with-at-least-32-characters"


@pytest.fixture
def model_path(tmp_path):
    root = tmp_path / "installed-model"
    root.mkdir()
    (root / "config.json").write_text(json.dumps({"thinker_config": {"model_type": "qwen3_forced_aligner"}}))
    for name in ("tokenizer_config.json", "tokenizer.json", "preprocessor_config.json"):
        (root / name).write_text("{}")
    (root / "model.safetensors").write_bytes(b"not-real-weights")
    return root


def audio(seconds=1.0, *, rate=16000, channels=1):
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\0\0" * int(seconds * rate) * channels)
    return out.getvalue()


def fields(**changes):
    return {"model": worker.DEFAULT_MODEL_ID, "text": "Hello world.", "language": "en",
            "response_format": "verbose_json", **changes}


class Model:
    def __init__(self):
        self.calls = []

    def generate(self, path, *, text, language):
        self.calls.append((Path(path), text, language, Path(path).read_bytes(), Path(path).stat().st_mode & 0o777))
        return types.SimpleNamespace(items=[types.SimpleNamespace(text="Hello", start_time=0.1, end_time=0.4),
                                             types.SimpleNamespace(text="world.", start_time=0.5, end_time=0.9)])


@pytest.fixture
def engine(model_path):
    model = Model()
    value = worker.AlignmentEngine(model_path, loader=lambda path: model)
    value.test_model = model
    yield value
    value.close()


@contextmanager
def running(engine):
    server = worker.AlignmentHTTPServer(engine, TOKEN)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def http(server, path="/health", *, data=None, headers=None):
    h = {"Authorization": "Bearer " + TOKEN, **(headers or {})}
    req = request.Request(f"http://127.0.0.1:{server.server_port}" + path, data=data, headers=h)
    try:
        with request.urlopen(req, timeout=5) as response:
            return response.status, json.load(response)
    except error.HTTPError as response:
        return response.code, json.load(response)


def multipart(values=None, wav=None):
    boundary = "worker-test-boundary"
    values = fields() if values is None else values
    body = bytearray()
    for name, value in values.items():
        body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        body.extend(value.encode("utf-8") + b"\r\n")
    body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="segment.wav"\r\nContent-Type: audio/wav\r\n\r\n'.encode())
    body.extend((audio() if wav is None else wav) + b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode())
    return bytes(body), {"Content-Type": "multipart/form-data; boundary=" + boundary}


def test_valid_local_model_only(model_path):
    assert worker.validate_model_path(model_path) == model_path
    with pytest.raises(worker.WorkerError, match="绝对目录"):
        worker.validate_model_path(Path("mlx-community/Qwen3-ForcedAligner-0.6B-8bit"))


@pytest.mark.parametrize("missing", ["config.json", "model.safetensors", "tokenizer.json", "preprocessor_config.json"])
def test_incomplete_local_model_rejected(model_path, missing):
    (model_path / missing).unlink()
    with pytest.raises(worker.WorkerError) as caught:
        worker.AlignmentEngine(model_path)
    assert caught.value.code == "MODEL_FILES_UNAVAILABLE"


def test_wrong_model_never_loaded(model_path):
    (model_path / "config.json").write_text('{"model_type":"qwen3_asr"}')
    with pytest.raises(worker.WorkerError) as caught:
        worker.AlignmentEngine(model_path, loader=lambda _: pytest.fail("loaded wrong model"))
    assert caught.value.code == "MODEL_FILES_UNAVAILABLE"


def test_shard_escape_rejected(model_path):
    (model_path / "model.safetensors.index.json").write_text('{"weight_map":{"x":"../other.safetensors"}}')
    with pytest.raises(worker.WorkerError):
        worker.AlignmentEngine(model_path)


@pytest.mark.parametrize("value", ["", "short", "a" * 31, "a" * 513, "a" * 32 + "\n", "界" * 32])
def test_weak_or_malformed_token_rejected(value):
    with pytest.raises(worker.WorkerError):
        worker._validate_token(value)


def test_token_environment_removed(monkeypatch):
    monkeypatch.setenv("YT2ZH_ALIGNMENT_TOKEN", TOKEN)
    assert worker.read_token(None) == TOKEN
    assert "YT2ZH_ALIGNMENT_TOKEN" not in os.environ


def test_token_file_enforces_private_regular_owned_file(tmp_path):
    path = tmp_path / "credential"
    path.write_text(TOKEN)
    path.chmod(0o600)
    assert worker.read_token(path) == TOKEN
    path.chmod(0o644)
    with pytest.raises(worker.WorkerError):
        worker.read_token(path)
    path.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(worker.WorkerError):
        worker.read_token(link)


def test_complete_pcm_text_and_language_forwarded_without_estimation(engine, monkeypatch):
    for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_HUB_DISABLE_TELEMETRY"):
        monkeypatch.delenv(name, raising=False)
    pcm = audio()
    result = engine.align(fields(), pcm)
    assert result["items"] == [{"text": "Hello", "start_time": 0.1, "end_time": 0.4},
                               {"text": "world.", "start_time": 0.5, "end_time": 0.9}]
    path, text, language, uploaded, permissions = engine.test_model.calls[0]
    assert uploaded == pcm and text == "Hello world." and language == "English"
    assert permissions == 0o600 and not path.exists() and not path.parent.exists()
    assert all(os.environ[x] == "1" for x in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_HUB_DISABLE_TELEMETRY"))
    assert engine.loaded and engine.completed == 1


@pytest.mark.parametrize("change,code", [({"model": "other"}, "MODEL_NOT_CONFIGURED"),
    ({"text": ""}, "KNOWN_TEXT_REQUIRED"), ({"text": "..."}, "KNOWN_TEXT_REQUIRED"),
    ({"language": "auto"}, "LANGUAGE_REQUIRED"), ({"response_format": "text"}, "UNSUPPORTED_RESPONSE_FORMAT")])
def test_bad_request_never_loads(engine, change, code):
    with pytest.raises(worker.WorkerError) as caught:
        engine.align(fields(**change), audio())
    assert caught.value.code == code
    assert not engine.loaded and not engine.test_model.calls


@pytest.mark.parametrize("wav", [b"broken", audio(channels=2), audio(seconds=0), audio(seconds=1)[:-1]])
def test_invalid_or_partial_pcm_never_loads(engine, wav):
    with pytest.raises(worker.WorkerError) as caught:
        engine.align(fields(), wav)
    assert caught.value.code == "INVALID_ALIGNMENT_AUDIO"
    assert not engine.loaded


def test_oversize_audio_never_loads(engine):
    engine.max_seconds = 0.5
    with pytest.raises(worker.WorkerError):
        engine.align(fields(), audio())
    assert not engine.loaded


def test_modified_model_is_not_loaded_or_reused(engine):
    engine.align(fields(), audio())
    (engine.model_path / "config.json").write_text('{"changed":true}')
    with pytest.raises(worker.WorkerError) as caught:
        engine.align(fields(), audio())
    assert caught.value.code == "MODEL_FILES_CHANGED"
    assert len(engine.test_model.calls) == 1


def test_complete_model_manifest_is_verified_before_loading(model_path):
    from yt2zh.alignment_model import inspect_model
    expected = inspect_model(model_path)["model_sha256"]
    model = Model()
    engine = worker.AlignmentEngine(model_path, loader=lambda _: model, expected_model_sha256=expected)
    engine.align(fields(), audio())
    (model_path / "merges.txt").write_text("changed processor identity")
    with pytest.raises(worker.WorkerError) as caught:
        engine.align(fields(), audio())
    assert caught.value.code == "MODEL_FILES_CHANGED"
    assert len(model.calls) == 1


def test_wrong_model_manifest_never_loads(model_path):
    loaded = []
    engine = worker.AlignmentEngine(model_path, loader=lambda path: loaded.append(path), expected_model_sha256="0" * 64)
    with pytest.raises(worker.WorkerError) as caught:
        engine.align(fields(), audio())
    assert caught.value.code == "MODEL_DIGEST_MISMATCH"
    assert not loaded and not engine.busy


def test_model_load_failure_has_stable_safe_diagnostic(model_path):
    def fail(_):
        raise ValueError("SECRET and private path")
    engine = worker.AlignmentEngine(model_path, loader=fail)
    with pytest.raises(worker.WorkerError) as caught:
        engine.align(fields(), audio())
    assert caught.value.code == "ALIGNMENT_MODEL_LOAD_FAILED"
    assert "SECRET" not in str(caught.value)
    assert not engine.loaded and not engine.busy


def test_failed_inference_cleans_temporary_input_and_unlocks(engine):
    paths = []
    def fail(path, **kwargs):
        paths.append(Path(path))
        raise RuntimeError("private text")
    engine.test_model.generate = fail
    with pytest.raises(worker.WorkerError) as caught:
        engine.align(fields(), audio())
    assert caught.value.code == "ALIGNMENT_INFERENCE_FAILED"
    assert len(paths) == 1 and not paths[0].exists() and not engine.busy


@pytest.mark.parametrize("items", [None, [{"text":"Hello world", "start_time":0.5, "end_time":float("nan")}],
    [{"text":"Hello world", "start_time":0.5, "end_time":True}]])
def test_non_json_output_is_not_counted_completed(engine, items):
    engine.test_model.generate = lambda *args, **kwargs: {"items": items}
    with pytest.raises(worker.WorkerError) as caught:
        engine.align(fields(), audio())
    assert caught.value.code == "ALIGNMENT_OUTPUT_INVALID"
    assert engine.completed == 0 and not engine.busy


@pytest.mark.parametrize("items", [[], [{"text":"Hello", "start_time":0.1, "end_time":0.9}],
    [{"text":"Hello world", "start_time":0.5, "end_time":0.4}],
    [{"text":"Hello world", "start_time":0.5, "end_time":1.01}],
    [{"text":"Hello world", "start_time":0.5, "end_time":0.5}]])
def test_invalid_timing_preserved_verbatim_for_client_raw_evidence(engine, items):
    engine.test_model.generate = lambda *args, **kwargs: {"items": items}
    assert engine.align(fields(), audio())["items"] == items


def test_health_and_inventory_do_not_import_or_load_model(engine):
    with running(engine) as server:
        status, health = http(server)
        assert status == 200 and not health["model_loaded"] and not health["busy"]
        status, listing = http(server, "/v1/models")
        assert status == 200 and listing["data"][0]["id"] == worker.DEFAULT_MODEL_ID
        assert not engine.loaded and not engine.test_model.calls


def test_http_auth_and_browser_boundary(engine):
    with running(engine) as server:
        for headers, expected in [({"Authorization":"Bearer wrong"},401),
            ({"Origin":"https://evil.test"},403), ({"Host":"evil.test"},403)]:
            status, payload = http(server, headers=headers)
            assert status == expected and "error" in payload
        assert not engine.loaded


def test_real_multipart_http_routes_to_known_text_model(engine):
    body, headers = multipart()
    with running(engine) as server:
        status, payload = http(server, "/v1/audio/transcriptions", data=body, headers=headers)
        assert status == 200 and len(payload["items"]) == 2
        assert engine.test_model.calls[0][1:3] == ("Hello world.", "English")
        assert http(server)[1]["completed"] == 1


def test_http_rejects_missing_text_before_model(engine):
    values = fields()
    del values["text"]
    body, headers = multipart(values)
    with running(engine) as server:
        status, payload = http(server, "/v1/audio/transcriptions", data=body, headers=headers)
        assert status == 400 and payload["error"]["code"] == "INVALID_MULTIPART"
        assert not engine.loaded


def test_duplicate_field_and_transfer_encoding_are_rejected(engine):
    from http.client import HTTPConnection

    body, headers = multipart()
    duplicate = body.replace(b'--worker-test-boundary--\r\n',
        b'--worker-test-boundary\r\nContent-Disposition: form-data; name="text"\r\n\r\nother\r\n--worker-test-boundary--\r\n')
    with running(engine) as server:
        assert http(server, "/v1/audio/transcriptions", data=duplicate, headers=headers)[0] == 400
        # Transfer-Encoding is rejected from headers before any body is read.
        # Sending a chunked body through urllib races its final chunk against
        # the server's deliberate early close, obscuring the 411 response.
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            connection.putrequest("POST", "/v1/audio/transcriptions")
            connection.putheader("Authorization", "Bearer " + TOKEN)
            connection.putheader("Content-Type", headers["Content-Type"])
            connection.putheader("Transfer-Encoding", "chunked")
            connection.endheaders()
            response = connection.getresponse()
            assert response.status == 411
            assert json.loads(response.read())["error"]["code"] == "CONTENT_LENGTH_REQUIRED"
        finally:
            connection.close()
        assert not engine.loaded
        assert engine.test_model.calls == []


def test_unknown_route_is_not_a_success(engine):
    with running(engine) as server:
        assert http(server, "/openapi.json")[0] == 404
        assert http(server, "/v1/chat/completions", data=b"{}")[0] == 404
        assert not engine.loaded


def test_concurrent_request_is_busy_and_does_not_generate_twice(engine):
    entered, release = threading.Event(), threading.Event()
    original = engine.test_model.generate
    def block(*args, **kwargs):
        entered.set()
        assert release.wait(4)
        return original(*args, **kwargs)
    engine.test_model.generate = block
    result = []
    body, headers = multipart()
    with running(engine) as server:
        thread = threading.Thread(target=lambda: result.append(http(server, "/v1/audio/transcriptions", data=body, headers=headers)))
        thread.start()
        try:
            assert entered.wait(3)
            assert http(server)[1]["busy"]
            status, payload = http(server, "/v1/audio/transcriptions", data=body, headers=headers)
            assert status == 429 and payload["error"]["code"] == "ALIGNMENT_BUSY"
        finally:
            release.set()
            thread.join(timeout=4)
        assert result[0][0] == 200 and len(engine.test_model.calls) == 1


def test_private_worker_process_ready_and_exits_on_parent_pipe_close(model_path):
    script = Path(worker.__file__).resolve()
    env = {**os.environ, "YT2ZH_ALIGNMENT_TOKEN": TOKEN}
    process = subprocess.Popen([sys.executable, "-I", "-B", str(script), "--model-path", str(model_path),
                                "--parent-pid", str(os.getpid())], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=env)
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            assert selector.select(timeout=8), "worker did not become ready"
        ready = json.loads(process.stdout.readline())
        assert ready["event"] == "ready" and ready["pid"] == process.pid and not ready["model_loaded"]
        assert ready["base_url"].startswith("http://127.0.0.1:")
        assert TOKEN.encode() not in json.dumps(ready).encode()
        process.stdin.close()
        process.wait(timeout=5)
        assert process.returncode == 0
        assert b"PARENT_PIPE_CLOSED" in process.stderr.read()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_no_credential_process_fails_without_publishing_ready(model_path):
    env = {k:v for k,v in os.environ.items() if k != "YT2ZH_ALIGNMENT_TOKEN"}
    result = subprocess.run([sys.executable, "-I", "-B", worker.__file__, "--model-path", str(model_path)],
                            capture_output=True, env=env, timeout=8)
    assert result.returncode == 2 and not result.stdout
    assert json.loads(result.stderr)["code"] == "WORKER_TOKEN_INVALID"


def test_client_maximum_audio_size_has_multipart_envelope_room(engine):
    # RIFF permits a JUNK chunk after PCM; use a small true duration while
    # exercising the client's exact 16 MiB upload boundary over real HTTP.
    import struct
    pcm = bytearray(audio())
    extra = 16 * 1024 * 1024 - len(pcm) - 8
    pcm.extend(b"JUNK" + struct.pack("<I", extra) + b"\0" * extra)
    pcm[4:8] = struct.pack("<I", len(pcm) - 8)
    assert len(pcm) == 16 * 1024 * 1024
    body, headers = multipart(wav=bytes(pcm))
    assert len(body) > len(pcm)
    with running(engine) as server:
        status, payload = http(server, "/v1/audio/transcriptions", data=body, headers=headers)
        assert status == 200 and len(payload["items"]) == 2
        assert len(engine.test_model.calls[0][3]) == len(pcm)


def test_request_above_audio_and_envelope_limit_is_rejected_before_body_read(engine):
    with running(engine) as server:
        status, payload = http(server, "/v1/audio/transcriptions", data=b"", headers={
            "Content-Length": str(16 * 1024 * 1024 + 64 * 1024 + 1),
            "Content-Type": "multipart/form-data; boundary=test"})
        assert status == 413 and payload["error"]["code"] == "REQUEST_TOO_LARGE"
        assert not engine.loaded


def test_model_lifecycle_and_native_items_stay_on_one_thread(model_path):
    operations = []
    def record(name):
        operations.append((name, threading.get_ident(), threading.current_thread().name))
    class NativeResult:
        @property
        def items(self):
            record("materialize")
            return [{"text": "Hello world.", "start_time": 0.1, "end_time": 0.9}]
    class ThreadOwnedModel:
        def generate(self, *args, **kwargs):
            record("generate")
            return NativeResult()
    def load(path):
        record("load")
        return ThreadOwnedModel()
    engine = worker.AlignmentEngine(model_path, loader=load)
    body, headers = multipart()
    with running(engine) as server:
        assert not engine._native_thread
        assert http(server)[0] == 200 and not engine._native_thread
        for _ in range(2):
            assert http(server, "/v1/audio/transcriptions", data=body, headers=headers)[0] == 200
        assert [x[0] for x in operations] == ["load", "generate", "materialize", "generate", "materialize"]
        assert len({x[1] for x in operations}) == 1
        assert all(x[2] == "yt2zh-mlx-alignment" for x in operations)
        assert operations[0][1] != threading.get_ident()
    assert not engine._native_thread.is_alive()
    with pytest.raises(worker.WorkerError) as caught:
        engine.align(fields(), audio())
    assert caught.value.code == "ALIGNMENT_STOPPING"


def test_native_exception_traceback_is_not_transferred_to_http_thread(engine):
    def failure(*args, **kwargs):
        raise ValueError("native arrays could live in this traceback")
    engine.test_model.generate = failure
    with pytest.raises(worker.WorkerError) as caught:
        engine.align(fields(), audio())
    assert caught.value.__context__ is None
    names = []
    traceback = caught.value.__traceback__
    while traceback:
        names.append(traceback.tb_frame.f_code.co_name)
        traceback = traceback.tb_next
    assert "failure" not in names and "_infer" not in names


def test_existing_vocab_and_merges_model_is_accepted_without_tokenizer_json(model_path):
    (model_path / "tokenizer.json").unlink()
    (model_path / "vocab.json").write_text('{"Hello":1,"world":2}')
    (model_path / "merges.txt").write_text("#version: 0.2\nH e\n")
    model = Model()
    engine = worker.AlignmentEngine(model_path, loader=lambda _: model)
    try:
        assert engine.align(fields(), audio())["items"][0]["text"] == "Hello"
        (model_path / "merges.txt").write_text("changed tokenizer")
        with pytest.raises(worker.WorkerError) as caught:
            engine.align(fields(), audio())
        assert caught.value.code == "MODEL_FILES_CHANGED" and len(model.calls) == 1
    finally:
        engine.close()


@pytest.mark.parametrize("present", ["vocab.json", "merges.txt"])
def test_incomplete_vocab_and_merges_pair_is_rejected(model_path, present):
    (model_path / "tokenizer.json").unlink()
    (model_path / present).write_text("data")
    with pytest.raises(worker.WorkerError) as caught:
        worker.validate_model_path(model_path)
    assert caught.value.code == "MODEL_FILES_UNAVAILABLE"


@pytest.mark.parametrize("event,address", [
    ("socket.connect",("never-contact.invalid",443)),
    ("socket.connect",("127.0.0.1",9)),
    ("socket.sendto",("never-contact.invalid",53)),
    ("socket.sendmsg",("203.0.113.1",53)),
])
def test_worker_audit_denies_all_outbound_without_attempting_network(event,address):
    with pytest.raises(PermissionError,match="ALIGNMENT_OFFLINE_NETWORK_BLOCKED"):
        worker._deny_worker_network(event,(None,address))


@pytest.mark.parametrize("event,arguments", [
    ("socket.getaddrinfo",("never-contact.invalid",443,0,0,0)),
    ("socket.gethostbyname",("never-contact.invalid",)),
    ("socket.gethostbyname_ex",("never-contact.invalid",)),
    ("socket.gethostbyaddr",("203.0.113.1",)),
    ("socket.getnameinfo",(("203.0.113.1",443),0)),
])
def test_worker_audit_blocks_external_dns_without_real_resolution(event,arguments):
    with pytest.raises(PermissionError,match="ALIGNMENT_OFFLINE_NETWORK_BLOCKED"):
        worker._deny_worker_network(event,arguments)


@pytest.mark.parametrize("event,arguments", [
    ("socket.getaddrinfo",("127.0.0.1",1234,0,0,0)),
    ("socket.gethostbyname",("localhost",)),
    ("socket.gethostbyaddr",("::1",)),
    ("socket.getnameinfo",(("127.0.0.1",1234),0)),
    ("socket.bind",(None,("127.0.0.1",0))),
    ("socket.accept",(None,)),
])
def test_worker_audit_keeps_local_listener_and_local_host_lookup(event,arguments):
    worker._deny_worker_network(event,arguments)


def test_audit_guard_installer_is_idempotent_without_polluting_test_process(monkeypatch):
    hooks=[]
    monkeypatch.setattr(worker,"_NETWORK_GUARD_INSTALLED",False)
    monkeypatch.setattr(sys,"addaudithook",hooks.append)
    worker.install_offline_network_guard()
    worker.install_offline_network_guard()
    assert hooks==[worker._deny_worker_network]


def test_real_worker_process_http_health_survives_installed_network_guard(model_path):
    env={**os.environ,"YT2ZH_ALIGNMENT_TOKEN":TOKEN}
    process=subprocess.Popen([sys.executable,"-I","-B",worker.__file__,"--model-path",str(model_path),
                              "--parent-pid",str(os.getpid())],stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env)
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout,selectors.EVENT_READ)
            assert selector.select(timeout=8)
        ready=json.loads(process.stdout.readline())
        assert ready["event"]=="ready"
        req=request.Request(ready["base_url"].removesuffix("/v1")+"/health",headers={"Authorization":"Bearer "+TOKEN})
        with request.urlopen(req,timeout=5) as response:
            assert response.status==200 and json.load(response)["model_loaded"] is False
        process.stdin.close()
        process.wait(timeout=5)
        assert process.returncode==0
    finally:
        if process.poll() is None:
            process.kill();process.wait(timeout=5)


def test_actual_python_audit_hook_blocks_synthetic_connect_in_isolated_process():
    # sys.audit emits the identical event without contacting any address.
    code=("import runpy,sys\nm=runpy.run_path(sys.argv[1])\nm['install_offline_network_guard']()\n"
          "try:\n sys.audit('socket.connect',None,('never-contact.invalid',443))\n"
          "except PermissionError as error:\n print(error.errno)\n raise SystemExit(17)\n")
    result=subprocess.run([sys.executable,"-I","-B","-c",code,worker.__file__],capture_output=True,timeout=8)
    assert result.returncode==17 and b"ALIGNMENT_OFFLINE_NETWORK_BLOCKED" in result.stderr
    assert b"never-contact.invalid" not in result.stderr and result.stdout.strip()==b"1"
