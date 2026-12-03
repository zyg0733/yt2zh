"""Managed model identity, transport boundaries and owned child lifecycle."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import urllib.request

import pytest
from pydantic import ValidationError

from yt2zh.alignment_model import inspect_model, verify_model
from yt2zh.backends.factory import service_client
from yt2zh.backends.omlx_client import OmlxError
from yt2zh import managed_alignment as managed
from yt2zh.providers import AlignmentBinding, ServiceConfig, local_service_config
from yt2zh.schemas import JobOptions


@pytest.fixture
def model(tmp_path):
    root = tmp_path / "模型目录"
    root.mkdir()
    (root / "config.json").write_text(json.dumps({"thinker_config": {"model_type": "qwen3_forced_aligner"}}))
    (root / "model.safetensors").write_bytes(b"test-owned-synthetic-model-not-real-weights")
    (root / "tokenizer_config.json").write_text('{"test":1}')
    (root / "tokenizer.json").write_text('{"test":1}')
    (root / "preprocessor_config.json").write_text('{"test":1}')
    return root


def configured(model):
    report = inspect_model(model)
    value = local_service_config().model_dump()
    value["providers"].append({"id": "local-alignment", "dialect": "openai_compatible",
        "base_url": "http://127.0.0.1/v1", "discovery": "disabled"})
    value["alignment"] = {"provider_id": "local-alignment", "model_id": report["model_id"],
        "protocol": "managed_mlx", "local_model_path": report["model_path"], "local_model_sha256": report["model_sha256"]}
    return ServiceConfig.model_validate(value)


def test_model_digest_binds_config_tokenizer_weights_and_ignores_readme(model):
    first = inspect_model(model)
    (model / "README.md").write_text("local notes")
    assert inspect_model(model)["model_sha256"] == first["model_sha256"]
    for name in ("config.json", "tokenizer_config.json", "model.safetensors"):
        original = (model / name).read_bytes()
        (model / name).write_bytes(original + (b" " if name.endswith("json") else b"x"))
        assert inspect_model(model)["model_sha256"] != first["model_sha256"]
        with pytest.raises(ValueError): verify_model(model, first["model_sha256"])
        (model / name).write_bytes(original)


@pytest.mark.parametrize("name", ["config.json", "model.safetensors", "tokenizer_config.json"])
def test_model_symlink_is_never_read(model, name):
    file = model / name
    original = file.read_bytes()
    file.unlink()
    outside = model.parent / "outside"
    outside.write_bytes(original)
    file.symlink_to(outside)
    with pytest.raises((ValueError, OSError)): inspect_model(model)


def test_index_cannot_reference_outside_model(model):
    (model / "model.safetensors.index.json").write_text('{"weight_map":{"x":"../outside.safetensors"}}')
    with pytest.raises(ValueError): inspect_model(model)


def test_no_remote_model_identifier_is_resolved():
    with pytest.raises(ValueError): inspect_model("mlx-community/Qwen3-ForcedAligner-0.6B-8bit")


@pytest.mark.parametrize("field,value", [("local_model_path", None), ("local_model_sha256", None),
    ("local_model_path", "relative"), ("model_id", "another-model"), ("provider_id", "audio")])
def test_native_binding_requires_verified_local_model(model, field, value):
    raw = configured(model).alignment.model_dump()
    raw[field] = value
    with pytest.raises(ValidationError): AlignmentBinding.model_validate(raw)


@pytest.mark.parametrize("field,value", [("base_url", "http://127.0.0.1:8000/v1"),
    ("credential_env", "LOCAL_KEY"), ("discovery", "optional"), ("deployment", "remote")])
def test_native_logical_profile_cannot_be_redirected(model, field, value):
    raw = configured(model).model_dump()
    raw["providers"][-1][field] = value
    with pytest.raises(ValidationError): ServiceConfig.model_validate(raw)


def test_native_profile_cannot_be_reused_for_another_role(model):
    raw = configured(model).model_dump()
    raw["roles"]["asr"]["provider_id"] = "local-alignment"
    with pytest.raises(ValidationError): ServiceConfig.model_validate(raw)


def test_preflight_and_client_creation_never_start_worker(model, monkeypatch):
    from yt2zh import runtime
    config = configured(model)
    monkeypatch.setattr(managed, "runtime_python", lambda: Path(sys.executable))
    monkeypatch.setattr(managed, "worker_for", lambda *_: pytest.fail("read-only started worker"))
    options = JobOptions(services=config, forced_alignment="source_and_dubbed")
    config.alignment.source_language = 'en'
    for profile in config.providers: profile.discovery = "disabled"
    result = runtime.preflight(options, probe=True)
    assert result["ok"]
    assert result["services"]["local-alignment"]["inventory_status"] == "local_files_verified"
    assert runtime.stage_admission("mux", options)[0] > 0
    assert runtime.stage_model_bindings("mux", options)[0]["execution_scope"] == "managed_local_process"
    assert service_client(config, "alignment").origin == "native-mlx://local-alignment"


def test_inspection_missing_runtime_never_loads_weights(model, monkeypatch):
    def missing(): raise OmlxError("missing")
    monkeypatch.setattr(managed, "runtime_python", missing)
    result = managed.inspect_alignment(model)
    assert result["available"] is False and "运行环境" in result["error"]


def test_release_ignores_development_interpreter_override(monkeypatch):
    monkeypatch.setattr(managed, "is_bundled", lambda: True)
    monkeypatch.setenv("YT2ZH_ALIGNMENT_PYTHON", sys.executable)
    monkeypatch.setattr(managed.sys, "prefix", "/missing-owned-bundle/python-runtime")
    with pytest.raises(OmlxError) as error: managed.runtime_python()
    assert error.value.error_kind == "ALIGNMENT_RUNTIME_MISSING"


def test_actual_transport_keeps_stable_identity_and_uses_ephemeral_token(model, monkeypatch):
    received, keys = [], []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_POST(self):
            received.append((self.path, self.headers.get("Authorization"), self.rfile.read(int(self.headers['Content-Length']))))
            raw = b'{"items":[]}'
            self.send_response(200); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
    for _ in range(2):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        monkeypatch.setattr(managed, "worker_for", lambda _: SimpleNamespace(start=lambda _: (endpoint, "ephemeral-owned-token")))
        client = service_client(configured(model), "alignment")
        client.set_request_observer(lambda e: keys.append(e["request_key"]) if e["phase"] == "prepared" else None)
        assert client._post_multipart("/audio/transcriptions", [("text", "hello")], []) == {"items": []}
        server.shutdown(); server.server_close(); thread.join()
    assert len(received) == 2 and all(r[:2] == ("/v1/audio/transcriptions", "Bearer ephemeral-owned-token") for r in received)
    assert keys[0] == keys[1]


def test_no_other_endpoint_can_start_native_process(model, monkeypatch):
    monkeypatch.setattr(managed, "worker_for", lambda *_: pytest.fail("invalid endpoint started child"))
    with pytest.raises(OmlxError): service_client(configured(model), "alignment").list_models()


def test_owned_child_starts_without_loading_mlx_and_exits_on_close(model, monkeypatch):
    monkeypatch.setattr(managed, "runtime_python", lambda: Path(sys.executable))
    child = managed.ManagedAlignmentProcess(configured(model).alignment)
    try:
        endpoint, token = child.start()
        req = urllib.request.Request(endpoint.removesuffix('/v1') + '/health', headers={"Authorization": "Bearer " + token})
        with urllib.request.urlopen(req, timeout=3) as response: health = json.load(response)
        assert health["model_loaded"] is False
        process = child.process
        assert child.start() == (endpoint, token)
    finally: child.close()
    assert process.poll() is not None


def test_source_language_does_not_change_asr_or_dubbed_objects(model, tmp_path):
    from yt2zh.generation_identity import asr_cache_fingerprint, generation_fingerprint
    from yt2zh import wavutil
    wavutil.write_wav(tmp_path/'01_source.wav', wavutil.sine(1))
    config=configured(model); options=JobOptions(services=config,forced_alignment='source_and_dubbed')
    original=asr_cache_fingerprint(tmp_path,options)
    source_before=generation_fingerprint(tmp_path,'transcribe',options)
    alignment_before=config.alignment_fingerprint()
    config.alignment.source_language='en'
    assert asr_cache_fingerprint(tmp_path,options)==original
    assert generation_fingerprint(tmp_path,'transcribe',options)!=source_before
    assert config.alignment_fingerprint()==alignment_before
    assert config.roles['asr'].language is None


def test_model_change_blocks_even_a_cached_alignment(model, tmp_path, monkeypatch):
    from yt2zh import wavutil
    from yt2zh.backends.factory import build_backends
    from yt2zh.errors import StageError
    from yt2zh.forced_alignment import align_known_text_result
    from yt2zh.request_state import RequestJournal
    calls=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*a):pass
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']));calls.append(1)
            raw=b'{"items":[{"text":"Hello","start_time":0.1,"end_time":0.7}]}'
            self.send_response(200);self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        endpoint=f'http://127.0.0.1:{server.server_port}/v1'
        monkeypatch.setattr(managed,'worker_for',lambda _:SimpleNamespace(start=lambda _:(endpoint,'test-token')))
        job=tmp_path/'job';job.mkdir();audio=job/'audio.wav';wavutil.write_wav(audio,wavutil.sine(1))
        options=JobOptions(services=configured(model),forced_alignment='dubbed')
        backends=build_backends(options);journal=RequestJournal(job)
        backends.aligner.client.set_request_observer(journal)
        ctx=SimpleNamespace(job_dir=job,options=options,backends=backends,requests=journal,is_canceled=lambda:False,emit=lambda _:None)
        first=align_known_text_result(ctx,audio,'Hello.','English',stage='mux')
        assert not first.cache_hit
        assert align_known_text_result(ctx,audio,'Hello.','English',stage='mux').cache_hit
        (model/'tokenizer_config.json').write_text('{"changed":1}')
        with pytest.raises(StageError) as error:
            align_known_text_result(ctx,audio,'Hello.','English',stage='mux')
        assert error.value.code=='ALIGNMENT_MODEL_CHANGED' and len(calls)==1
    finally:
        server.shutdown();server.server_close();thread.join()


def test_inspection_api_is_authenticated_read_only_and_does_not_start_worker(model,tmp_path,monkeypatch):
    from fastapi.testclient import TestClient
    from yt2zh.server import create_app
    monkeypatch.setattr(managed,'runtime_python',lambda:Path(sys.executable))
    monkeypatch.setattr(managed,'worker_for',lambda *_:pytest.fail('inspection started worker'))
    app=create_app(tmp_path/'jobs',token='test')
    with TestClient(app) as client:
        assert client.post('/alignment/inspect',json={'model_path':str(model)}).status_code==401
        response=client.post('/alignment/inspect',headers={'X-YT2ZH-Token':'test'},json={'model_path':str(model)})
        assert response.status_code==200 and response.json()['available']
        assert response.json()['model_sha256']==inspect_model(model)['model_sha256']
        assert not list((tmp_path/'jobs').glob('*/job.json'))


def test_discovery_prefers_valid_local_alignment_and_only_reports_runtime_when_files_exist(model, monkeypatch):
    from yt2zh.model_discovery import MODEL_NAMES
    home = model.parent
    monkeypatch.setenv("HOME", str(home))
    for key in ("OMLX_BASE_PATH", "OMLX_MODEL_DIR", "HF_HOME", "HF_HUB_CACHE", "UNSLOTH_STUDIO_HOME", "UNSLOTH_HOME"):
        monkeypatch.delenv(key, raising=False)
    name = MODEL_NAMES["alignment"]
    match = home / ".omlx/models/mlx-community" / name
    match.parent.mkdir(parents=True)
    model.rename(match)
    wrong = home / ".lmstudio/models/mlx-community" / name
    wrong.mkdir(parents=True)
    (wrong / "config.json").write_text('{"thinker_config":42}')
    monkeypatch.setattr(managed, "runtime_python", lambda: Path(sys.executable))
    result = managed.inspect_alignment()
    assert result["available"] and result["installation_source"] == "oMLX"
    assert result["model_sha256"] == inspect_model(match)["model_sha256"]
    assert managed.inspect_alignment(wrong)["issue"] == "model_files"

    def unavailable():
        raise OmlxError("synthetic runtime unavailable")

    monkeypatch.setattr(managed, "runtime_python", unavailable)
    assert managed.inspect_alignment()["issue"] == "runtime"
