"""Native audio's project-level boundaries, without loading model libraries.

The worker/model suites cover inference details. These checks cover the user
choices, immutable identities, read-only control plane and resume behavior.
"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import zipfile

import pytest
from pydantic import ValidationError

from yt2zh import cli, cli_commands, diagnostics, managed_audio, runtime, wavutil
from yt2zh.backends import factory, omlx_client
from yt2zh.backends.omlx_asr import OmlxASR
from yt2zh.errors import StageError
from yt2zh.providers import ServiceConfig, local_service_config
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest
from yt2zh.schemas import JobOptions
from yt2zh.stages import transcribe
from test_native_audio_model import installed


CAPABILITIES = {"chat": "unsupported", "asr": "declared", "tts": "declared", "voice_clone": "declared"}
MODEL_IDS = {"asr": "qwen3-asr", "tts": "qwen3-tts-base"}


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    for name in ("YT2ZH_MOCK", "YT2ZH_BACKEND", "YT2ZH_BUNDLED_RUNTIME", "YT2ZH_CREDENTIAL_ERROR_OMLX", "LMSTUDIO_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OMLX_BASE_URL", "http://localhost:8000/v1")
    monkeypatch.setenv("LMSTUDIO_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("OMLX_API_KEY", "synthetic-external-key")


def services(*native_roles):
    value = local_service_config().model_dump()
    if native_roles:
        value["providers"].append({"id": "local-audio", "name": "本机语音", "dialect": "managed_mlx_audio",
            "base_url": "http://127.0.0.1/v1", "deployment": "local", "discovery": "disabled",
            "max_upload_bytes": 100 * 1024 * 1024, "concurrency": 1, "capabilities": CAPABILITIES.copy()})
    for role in native_roles:
        value["roles"][role].update(provider_id="local-audio", model_id=MODEL_IDS[role],
            local_model_path="/synthetic/" + role, local_model_sha256="a" * 64,
            voice=None, quantization=None, max_tokens=16384 if role == "asr" else 4096)
    return ServiceConfig.model_validate(value)


def inspection(role, path=None):
    return {"role": role, "available": True, "model_path": str(path or "/synthetic/" + role),
        "model_id": MODEL_IDS[role], "model_sha256": "a" * 64,
        "capabilities": CAPABILITIES.copy()}


def parsed(*args):
    return cli.build_parser().parse_args(["run", "/synthetic/source.wav", *map(str, args)])


@pytest.mark.parametrize("native_roles", [("asr",), ("tts",), ("asr", "tts")])
def test_audio_choices_are_independent_of_each_other_text_and_alignment(native_roles):
    original = local_service_config()
    selected = services(*native_roles)
    for role in ("asr", "tts"):
        assert selected.profile(role).dialect == ("managed_mlx_audio" if role in native_roles else "omlx")
    assert selected.roles["translate"] == original.roles["translate"]
    assert selected.roles["rewrite"] == original.roles["rewrite"]
    assert selected.alignment is None
    assert ServiceConfig.model_validate_json(selected.model_dump_json()) == selected


@pytest.mark.parametrize("change", [
    {"id": "other-native"}, {"dialect": "omlx"}, {"base_url": "http://127.0.0.1:8000/v1"},
    {"deployment": "remote"}, {"credential_env": "OMLX_API_KEY"}, {"discovery": "optional"},
    {"concurrency": 2}, {"max_upload_bytes": 16 * 1024 * 1024},
    {"capabilities": {**CAPABILITIES, "asr": "unknown"}},
    {"capabilities": {**CAPABILITIES, "voice_clone": "verified"}},
])
def test_reserved_native_profile_cannot_be_repurposed_or_overclaim_file_check(change):
    value = services("asr").model_dump()
    value["providers"][-1].update(change)
    with pytest.raises(ValidationError):
        ServiceConfig.model_validate(value)


@pytest.mark.parametrize("field,value", [
    ("local_model_path", None), ("local_model_sha256", None), ("local_model_path", "/"),
    ("local_model_path", "~/models"), ("local_model_path", "/models/../asr"),
    ("local_model_sha256", "bad"), ("model_id", "qwen3-tts-base"), ("timestamp_mode", "word"),
    ("voice", "preset"), ("quantization", "Q4_K_M"),
])
def test_native_asr_requires_complete_matching_identity_and_cannot_claim_words(field, value):
    raw = services("asr").model_dump()
    raw["roles"]["asr"][field] = value
    with pytest.raises(ValidationError):
        ServiceConfig.model_validate(raw)


@pytest.mark.parametrize("role", ["asr", "tts", "translate", "rewrite"])
def test_external_bindings_never_accept_local_model_paths(role):
    raw = local_service_config().model_dump()
    raw["roles"][role].update(local_model_path="/synthetic/model", local_model_sha256="a" * 64)
    with pytest.raises(ValidationError):
        ServiceConfig.model_validate(raw)


def test_external_binding_serialization_does_not_acquire_local_fields():
    for binding in local_service_config().roles.values():
        assert "local_model_path" not in binding.model_dump()
        assert "local_model_sha256" not in binding.model_dump()


def test_bad_credential_marker_blocks_only_affected_external_execution(monkeypatch):
    monkeypatch.setenv("YT2ZH_CREDENTIAL_ERROR_OMLX", "unavailable")
    external = local_service_config()
    with pytest.raises(ValueError, match="凭据"):
        external.profile("asr").credential()
    assert runtime.option_issue(JobOptions(services=external))[0] == "SERVICE_CREDENTIAL_UNAVAILABLE"
    native = services("asr", "tts")
    assert native.profile("asr").credential() == ""
    assert native.profile("tts").credential() == ""
    assert runtime.option_issue(JobOptions(services=native)) is None


def test_base_tts_requires_cloning_without_preset_voice():
    assert runtime.option_issue(JobOptions(services=services("tts"), clone_voice=False))[0] == "VOICE_REFERENCE_REQUIRED"
    assert runtime.option_issue(JobOptions(services=services("tts"), clone_voice=True)) is None
    raw = services("tts").model_dump(); raw["roles"]["tts"]["voice"] = "preset"
    with pytest.raises(ValidationError): ServiceConfig.model_validate(raw)


def test_native_generation_identity_ignores_ephemeral_credentials_and_labels_but_tracks_model(monkeypatch):
    value = services("asr", "tts")
    before = {role: value.role_fingerprint(role) for role in value.roles}
    monkeypatch.setenv("OMLX_API_KEY", "rotated-synthetic-key")
    monkeypatch.setenv("YT2ZH_NATIVE_AUDIO_TOKEN", "ephemeral-session-token")
    value.providers[-1].name = "另一个显示名称"
    value.providers[-1].timeout = 200
    assert {role: value.role_fingerprint(role) for role in value.roles} == before
    value.roles["asr"].local_model_sha256 = "b" * 64
    assert value.role_fingerprint("asr") != before["asr"]
    assert all(value.role_fingerprint(role) == before[role] for role in ("tts", "translate", "rewrite"))
    serialized = value.model_dump_json()
    assert "ephemeral-session-token" not in serialized and "rotated-synthetic-key" not in serialized


@pytest.mark.parametrize("native_roles", [("asr",), ("tts",), ("asr", "tts")])
def test_factory_builds_lazy_native_audio_and_keeps_text_and_other_audio_external(monkeypatch, native_roles):
    monkeypatch.setattr(managed_audio, "worker_for", lambda *_: pytest.fail("factory started a worker"))
    monkeypatch.setattr(managed_audio.NativeAudioClient, "validate_configuration", lambda *_: pytest.fail("factory opened model files"))
    config = services(*native_roles)
    backends = factory.build_service_backends(JobOptions(services=config))
    for role in ("asr", "tts"):
        client = getattr(backends, role).client
        if role in native_roles:
            assert isinstance(client, managed_audio.NativeAudioClient)
            assert client.api_key == "" and client.request_role == role
            assert client.origin == "native-mlx-audio://local-audio/" + role
            assert client.request_config_hash == config.role_fingerprint(role)
        else: assert client.provider == "omlx"
    assert backends.asr.max_tokens == (16384 if "asr" in native_roles else 4096)
    assert backends.translator.client.provider == "lmstudio"
    assert backends.rewriter.client.provider == "lmstudio"


def test_native_upload_summary_uses_execution_description_without_model_directory():
    value = services("asr", "tts")
    summary = value.upload_summary(clone_voice=True)
    for row in summary:
        if row["role"] in {"asr", "tts"}:
            assert row["destination"] == "本机App内置MLX音频"
    assert "/synthetic" not in json.dumps(summary)


def test_local_audio_memory_is_not_zero_and_sequential_asr_tts_use_peak_not_sum(monkeypatch):
    def verified(path, expected, *, role):
        return {"files": [{"name": "model.safetensors", "size": 2**30 if role == "asr" else 2 * 2**30}]}
    from yt2zh import audio_model
    monkeypatch.setattr(audio_model, "verify_model", verified)
    options = JobOptions(services=services("asr", "tts"), clone_voice=True)
    assert runtime.stage_admission("transcribe", options) == (3.6, ["qwen3-asr"])
    amount, models = runtime.stage_admission("synthesize", options)
    assert amount == 5.2 and set(models) == {"qwen3-asr", "qwen3-tts-base"}
    assert amount < 3.6 + 5.2
    assert runtime.stage_admission("translate", options)[0] == 0


def test_invalid_native_model_does_not_become_zero_weight_http_reservation(monkeypatch):
    from yt2zh import audio_model
    def invalid(*_, **__): raise ValueError("synthetic model unavailable")
    monkeypatch.setattr(audio_model, "verify_model", invalid)
    amount, models = runtime.stage_admission("synthesize", JobOptions(services=services("asr", "tts")))
    assert amount > 0 and set(models) == {"qwen3-asr", "qwen3-tts-base"}


def test_stage_binding_reports_owned_audio_separately_from_external_advisory(monkeypatch):
    from yt2zh import audio_model
    monkeypatch.setattr(audio_model, "verify_model", lambda *_, **__: {"files": [{"name": "model.safetensors", "size": 2**30}]})
    monkeypatch.setattr(managed_audio, "worker_for", lambda *_: pytest.fail("binding report started worker"))
    options = JobOptions(services=services("asr", "tts"))
    audio = runtime.stage_model_bindings("transcribe", options)[0]
    text = runtime.stage_model_bindings("translate", options)[0]
    assert audio["execution_scope"] == "managed_local_process"
    assert audio["estimate_basis"] == "native_model_manifest_estimate"
    assert audio["origin"] == "native-mlx-audio://local-audio/asr" and audio["estimated_gb"] > 0
    assert text["execution_scope"] == "external_http"
    assert text["estimate_basis"] == "external_service_advisory_not_residency"


def test_preflight_checks_each_native_role_read_only_without_discovery_or_worker(monkeypatch):
    calls = []
    monkeypatch.setattr(managed_audio, "inspect_audio", lambda role, path: calls.append((role, path)) or inspection(role, path))
    monkeypatch.setattr(managed_audio, "worker_for", lambda *_: pytest.fail("preflight started worker"))
    monkeypatch.setattr(runtime, "service_client", lambda *_: pytest.fail("preflight queried external provider"))
    result = runtime.preflight(JobOptions(services=services("asr", "tts")), probe=False)
    assert result["ok"] and set(calls) == {("asr", "/synthetic/asr"), ("tts", "/synthetic/tts")}
    assert result["services"]["local-audio"]["inventory_status"] == "local_files_verified"
    assert result["memory_scope"] == "project_owned_inference_only" and result["estimated_peak_gb"] > 0
    assert "尚未执行推理" in result["services"]["local-audio"]["message"]


def test_preflight_stale_model_fails_locally_without_external_fallback(monkeypatch):
    monkeypatch.setattr(managed_audio, "inspect_audio", lambda role, path: {**inspection(role, path), "model_sha256": "b" * 64})
    monkeypatch.setattr(runtime, "service_client", lambda *_: pytest.fail("stale native model fell back externally"))
    result = runtime.preflight(JobOptions(services=services("asr", "tts")))
    assert not result["ok"] and result["services"]["local-audio"]["inventory_status"] == "local_supply_unavailable"


@pytest.mark.parametrize("role", ["asr", "tts"])
def test_audio_inspection_http_requires_auth_and_stays_read_only_and_swift_compatible(tmp_path, monkeypatch, role):
    from fastapi.testclient import TestClient
    from yt2zh.server import create_app
    path = installed(tmp_path / role, role)
    monkeypatch.setattr(managed_audio, "runtime_python", lambda: Path(sys.executable))
    monkeypatch.setattr(managed_audio, "worker_for", lambda *_: pytest.fail("read-only API started worker"))
    monkeypatch.setattr(factory, "build_backends", lambda *_: pytest.fail("read-only API constructed inference"))
    with TestClient(create_app(tmp_path / "jobs", token="synthetic-control-token")) as client:
        assert client.post("/audio/inspect", json={"role": role, "model_path": str(path)}).status_code == 401
        response = client.post("/audio/inspect", headers={"X-YT2ZH-Token": "synthetic-control-token"},
            json={"role": role, "model_path": str(path)})
        assert response.status_code == 200
        report = response.json()
        assert report["role"] == role and report["available"] and report["model_id"] == MODEL_IDS[role]
        assert set(report["capabilities"]) == set(CAPABILITIES)
        assert report["capabilities"][role] == "declared"
        assert "verified" not in report["capabilities"].values()
        assert response.headers["cache-control"] == "no-store"
        assert not list((tmp_path / "jobs").glob("*/job.json"))
        assert client.post("/audio/inspect", headers={"X-YT2ZH-Token": "synthetic-control-token"},
            json={"role": "translate"}).status_code == 422


def test_cli_new_task_defaults_native_only_after_both_readonly_inspections(monkeypatch):
    calls = []
    monkeypatch.setattr(managed_audio, "inspect_audio", lambda role, path: calls.append(role) or inspection(role))
    value = cli_commands.options_from_args(parsed())
    assert calls == ["asr", "tts"]
    assert value.services.roles["asr"].max_tokens == 16384
    assert value.services.roles["tts"].max_tokens == 4096
    assert all(value.services.profile(role).dialect == "managed_mlx_audio" for role in ("asr", "tts"))


def test_cli_native_inspection_failure_never_selects_external(monkeypatch):
    monkeypatch.setattr(managed_audio, "inspect_audio", lambda role, path: {"role": role, "available": False, "error": "missing native model"})
    with pytest.raises(ValueError, match="missing native"):
        cli_commands.options_from_args(parsed())


def test_cli_explicit_external_choices_do_not_inspect_local_models(monkeypatch):
    monkeypatch.setattr(managed_audio, "inspect_audio", lambda *_: pytest.fail("explicit external inspected local model"))
    options = cli_commands.options_from_args(parsed("--asr-execution", "external", "--tts-execution", "external"))
    assert options.services == local_service_config()


def test_cli_one_native_role_leaves_other_explicit_external_role_unchanged(monkeypatch):
    calls = []
    monkeypatch.setattr(managed_audio, "inspect_audio", lambda role, path: calls.append((role, path)) or inspection(role, path))
    options = cli_commands.options_from_args(parsed("--native-asr-model-path", "/synthetic/custom-asr", "--tts-execution", "external"))
    assert calls == [("asr", "/synthetic/custom-asr")]
    assert options.services.roles["asr"].local_model_path == "/synthetic/custom-asr"
    assert options.services.roles["tts"] == local_service_config().roles["tts"]


def test_cli_explicit_configuration_preserves_existing_native_model_and_budget(tmp_path, monkeypatch):
    selected = services("asr", "tts"); selected.roles["asr"].max_tokens = 22000
    options = JobOptions(services=selected)
    path = tmp_path / "configuration.json"; path.write_text(options.model_dump_json())
    monkeypatch.setattr(managed_audio, "inspect_audio", lambda *_: pytest.fail("explicit config silently reinspected or rebound roles"))
    assert cli_commands.options_from_args(parsed("--config", path)) == options


def test_cli_native_rejects_existing_word_requirement_and_preset_instead_of_erasing_them(monkeypatch):
    monkeypatch.setattr(managed_audio, "inspect_audio", lambda role, path: inspection(role, path))
    value = local_service_config(); value.roles["asr"].timestamp_mode = "word"
    with pytest.raises(ValueError): cli_commands.native_audio_config(value, "asr")
    assert value.roles["asr"].timestamp_mode == "word"
    value = local_service_config(); value.roles["tts"].voice = "preset"
    with pytest.raises(ValueError): cli_commands.native_audio_config(value, "tts")
    assert value.roles["tts"].voice == "preset"


def test_cli_external_mode_rejects_simultaneous_native_path(monkeypatch):
    monkeypatch.setattr(managed_audio, "inspect_audio", lambda *_: pytest.fail("conflict checked model before validation"))
    with pytest.raises(ValueError, match="外部"):
        cli_commands.options_from_args(parsed("--asr-execution", "external", "--native-asr-model-path", "/synthetic/asr"))


def test_native_worker_diagnostics_omit_secrets_paths_and_preserve_incomplete_error():
    secret = "synthetic-private-audio-token"
    output = diagnostics.build_bundle({"audio_workers": [{"role": "asr", "state": "running",
        "error_code": "AUDIO_START_FAILED", "token": secret, "model_path": "/synthetic/private/model",
        "events": [{"event": "start_failed", "code": "AUDIO_START_FAILED", "error_type": "ValueError", "token": secret}]}]},
        [({"state": "failed", "error": {"code": "ASR_OUTPUT_INCOMPLETE", "message": secret}}, {})])
    with zipfile.ZipFile(io.BytesIO(output)) as archive:
        runtime_doc = json.loads(archive.read("runtime.json"))
        job_doc = json.loads(archive.read("jobs/job-001.json"))
        everything = b"\n".join(archive.read(name) for name in archive.namelist())
    assert runtime_doc["audio_workers"][0]["role"] == "asr"
    assert job_doc["error_code"] == "ASR_OUTPUT_INCOMPLETE"
    assert secret.encode() not in everything and b"/synthetic/private" not in everything


@pytest.mark.parametrize("finish_reason", ["length", "incomplete", "stop", None, "unrecognized"])
def test_incomplete_native_asr_raw_is_retained_and_ordinary_resume_does_not_resend(tmp_path, monkeypatch, finish_reason):
    from yt2zh import audio_model
    path = installed(tmp_path / "asr-model", "asr")
    model = audio_model.inspect_model(path, role="asr")
    selected = services("asr")
    selected.roles["asr"].local_model_path = str(path)
    selected.roles["asr"].local_model_sha256 = model["model_sha256"]
    client = factory.service_client(selected, "asr")
    journal = RequestJournal(tmp_path); client.set_request_observer(journal)
    payload = {"text": "Only a partial response.", "duration": 2.0, "segments": [], "words": [], "finish_reason": finish_reason}
    encoded = json.dumps(payload).encode(); sends = []
    class Response:
        status = 200
        def __init__(self): self.stream = io.BytesIO(encoded)
        def getheader(self, name): return str(len(encoded)) if name.lower() == "content-length" else None
        def read1(self, n): return self.stream.read(n)
        def close(self): pass
    class Connection:
        def __init__(self, *_, **__): self.sock = SimpleNamespace(settimeout=lambda *_: None, shutdown=lambda *_: None)
        def connect(self): pass
        def request(self, method, url, body, headers): sends.append((method, url))
        def getresponse(self): return Response()
        def close(self): pass
    monkeypatch.setattr(omlx_client.http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(managed_audio, "worker_for", lambda *_: SimpleNamespace(start=lambda *_: ("http://127.0.0.1:43210/v1", "synthetic-ephemeral")))
    audio = tmp_path / "01_source.wav"; wavutil.write_wav(audio, wavutil.sine(2.0))
    cache = tmp_path / "03_asr_cache/full.json"; cache.parent.mkdir()
    binding = {"audio_sha256": hashlib.sha256(audio.read_bytes()).hexdigest(), "generation": selected.role_fingerprint("asr")}
    ctx = SimpleNamespace(job_dir=tmp_path, options=JobOptions(services=selected), requests=journal,
        backends=SimpleNamespace(asr=OmlxASR("qwen3-asr", client=client, max_tokens=16384)),
        request_stage="transcribe", is_canceled=lambda: False)
    with pytest.raises(StageError) as caught:
        transcribe._recognize(ctx, audio, cache, binding, "whole-source", 2.0)
    assert caught.value.code == "ASR_OUTPUT_INCOMPLETE"
    retained = list(cache.parent.glob("full.incomplete-*.json")); assert len(retained) == 1
    original_bytes = retained[0].read_bytes(); raw = json.loads(original_bytes)
    assert raw["raw_response"] == payload and raw["raw_sha256"] == digest(payload)
    assert raw["status"] == "received_incomplete_response" and not cache.exists()
    assert RequestJournal(tmp_path)._data["attempts"][0]["state"] == "received"
    with pytest.raises(RequestReplayBlocked):
        transcribe._recognize(ctx, audio, cache, binding, "whole-source", 2.0)
    assert len(sends) == 1 and retained[0].read_bytes() == original_bytes


def test_audio_execution_facts_survive_export_but_freeform_content_does_not():
    event = {"event": "audio_execution_finished", "role": "tts", "outcome": "complete",
        "elapsed_ms": 1234, "output_frames": 24000, "output_rate": 24000,
        "text": "private sentence", "ref_text": "private reference", "path": "/private/model",
        "token": "private credential", "generation_tokens": True}
    result = diagnostics.safe_runtime({"audio_workers": [{"role": "tts", "state": "running", "events": [event]}]})
    safe = result["audio_workers"][0]["events"][0]
    assert safe == {"event": "audio_execution_finished", "role": "tts", "outcome": "complete",
        "elapsed_ms": 1234, "output_frames": 24000, "output_rate": 24000}
    assert "private" not in json.dumps(result)
    for field, value in [("elapsed_ms", float("nan")), ("output_frames", -1),
                         ("output_rate", 1000000), ("outcome", "private sentence")]:
        assert field not in diagnostics.safe_audio_event({**event, field: value})
