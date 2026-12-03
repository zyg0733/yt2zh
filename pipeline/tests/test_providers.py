"""Explicit independent roles, secure transport and credential-free generation identity."""
import json

import pytest
from pydantic import ValidationError

from yt2zh.backends.factory import build_backends, service_client
from yt2zh.providers import Capabilities, ProviderProfile, RoleBinding, ServiceConfig, local_service_config
from yt2zh.schemas import JobOptions
from yt2zh import runtime
from yt2zh.backends.omlx_client import OmlxError


def test_default_configuration_has_explicit_four_roles_and_two_destinations():
    config = local_service_config()
    assert set(config.roles) == {"asr", "translate", "rewrite", "tts"}
    assert config.profile("asr").base_url == "http://localhost:8000/v1"
    assert config.profile("tts").id == "audio"
    assert config.profile("translate").base_url == "http://localhost:1234/v1"
    assert config.profile("rewrite").id == "text"
    assert config.roles["translate"].temperature == 0 and config.roles["rewrite"].temperature == 0.3
    assert config.roles["tts"].temperature == 0.3


def test_mlx_serve_admission_and_required_inventory(monkeypatch):
    profile = dict(id="mac", dialect="mlx_serve", base_url="http://127.0.0.1:11234/v1")
    for invalid in ({"deployment": "remote"}, {"discovery": "disabled"}, {"max_upload_bytes": 25_000_001},
                    {"base_url": "https://remote.example/v1"}):
        with pytest.raises(ValidationError):
            ProviderProfile(**(profile | invalid))
    services = local_service_config()
    services.providers.append(ProviderProfile(**profile))
    services.roles["translate"].provider_id = "mac"
    raw = services.model_dump()
    for role, model in (("translate", "text@cloud"), ("rewrite", "/tmp/weights"), ("asr", "mlx-serve"), ("tts", "local-voice")):
        values = dict(raw, roles={**raw["roles"], role: RoleBinding(provider_id="mac", model_id=model).model_dump()})
        with pytest.raises(ValidationError):
            ServiceConfig.model_validate(values)
    config = JobOptions(services=services, output="srt", subtitle_input_path="/private/tmp/exercise.srt")
    class NoList:
        service_name = "Test"
        def list_models(self):
            raise OmlxError("inventory missing", status=404)
    monkeypatch.setattr(runtime, "service_client", lambda *_: NoList())
    preflight = runtime.preflight(config, probe=True)
    assert preflight["ok"] is False
    assert preflight["services"]["mac"]["inventory_status"] == "unavailable"


@pytest.mark.parametrize("url", ["file:///private/path", "http://user:secret@localhost/v1",
    "https://example.invalid/v1?key=secret", "https://example.invalid/v1#secret",
    "http://localhost:0/v1", "https://example.invalid/a/../v1", "https://example.invalid/v1\n"])
def test_unsafe_provider_addresses_are_rejected(url):
    with pytest.raises(ValidationError):
        ProviderProfile(id="test", dialect="openai_compatible", deployment="remote", base_url=url)


@pytest.mark.parametrize("url", ["http://localhost:9000/gateway", "http://127.0.0.1:9000/gateway", "http://[::1]:9000/gateway"])
def test_local_http_preserves_complete_gateway_path(url):
    profile = ProviderProfile(id="test", dialect="openai_compatible", base_url=url + "/")
    config = local_service_config()
    config.providers.append(profile)
    config.roles["translate"].provider_id = "test"
    assert service_client(config, "translate").base_url == url


@pytest.mark.parametrize("deployment,url,allowed", [
    ("local", "https://api.example.invalid/v1", False),
    ("remote", "http://api.example.invalid/v1", False),
    ("remote", "http://api.example.invalid/v1", True),
    ("cloud", "http://api.example.invalid/v1", True),
    ("cloud", "http://127.0.0.1/v1", True),
])
def test_public_and_cloud_transport_policy(deployment, url, allowed):
    values = dict(id="test", dialect="openai_compatible", deployment=deployment,
                  base_url=url, allow_insecure_http=allowed)
    if deployment == "remote" and allowed:
        assert ProviderProfile(**values).allow_insecure_http
    else:
        with pytest.raises(ValidationError):
            ProviderProfile(**values)


def test_explicit_cloud_https_profile_constructs_without_network():
    profile = ProviderProfile(id="cloud", dialect="openai", deployment="cloud",
                              base_url="https://api.example.invalid/gateway/v1")
    assert profile.base_url.endswith("/gateway/v1")


@pytest.mark.parametrize("change", ["missing_role", "unknown_provider", "duplicate_provider", "unknown_role", "missing_version"])
def test_incomplete_or_ambiguous_service_contract_is_rejected(change):
    raw = local_service_config().model_dump()
    if change == "missing_role": raw["roles"].pop("tts")
    elif change == "unknown_provider": raw["roles"]["tts"]["provider_id"] = "missing"
    elif change == "duplicate_provider": raw["providers"].append(dict(raw["providers"][0]))
    elif change == "unknown_role": raw["roles"]["unexpected"] = dict(raw["roles"]["asr"])
    else: raw.pop("schema_version")
    with pytest.raises(ValidationError):
        ServiceConfig.model_validate(raw)


@pytest.mark.parametrize("role", ["asr", "translate", "tts"])
def test_only_duration_rewriting_can_be_disabled(role):
    raw = local_service_config().model_dump()
    raw["roles"][role] = None
    with pytest.raises(ValidationError): ServiceConfig.model_validate(raw)
    raw = local_service_config().model_dump()
    raw["roles"]["rewrite"] = None
    options = JobOptions(services=ServiceConfig.model_validate(raw))
    assert build_backends(options).rewriter is None


def test_capability_unsupported_is_not_overridden_by_a_model_name():
    raw = local_service_config().model_dump()
    raw["providers"][0]["capabilities"]["asr"] = "unsupported"
    with pytest.raises(ValidationError): ServiceConfig.model_validate(raw)


@pytest.mark.parametrize("state", ["unknown", "unsupported"])
def test_voice_clone_requires_its_own_capability_declaration(state):
    raw = local_service_config().model_dump()
    raw["providers"][0]["capabilities"]["voice_clone"] = state
    options = JobOptions(services=ServiceConfig.model_validate(raw), clone_voice=True)
    with pytest.raises(ValueError): build_backends(options)
    readiness = runtime.preflight(options)
    assert not readiness["ok"] and readiness["error_code"] == "CONFIG_UNSUPPORTED"
    assert all(service.get("inventory_status") != "observed" for service in readiness["services"].values())


def test_lmstudio_audio_binding_is_rejected():
    raw = local_service_config().model_dump()
    raw["roles"]["asr"]["provider_id"] = "text"
    with pytest.raises(ValidationError): ServiceConfig.model_validate(raw)


@pytest.mark.parametrize("role", ["translate", "rewrite", "tts"])
def test_asr_terminology_prompt_is_not_silently_sent_to_other_roles(role):
    raw = local_service_config().model_dump()
    raw["roles"][role]["prompt"] = "terminology"
    with pytest.raises(ValidationError): ServiceConfig.model_validate(raw)


def test_generic_credential_reference_is_explicit_and_provider_scoped(monkeypatch):
    monkeypatch.setenv("OMLX_API_KEY", "never-leak-audio")
    monkeypatch.setenv("LMSTUDIO_API_KEY", "never-leak-text")
    monkeypatch.setenv("TEST_CLOUD_KEY", "synthetic-cloud-key")
    profile = ProviderProfile(id="cloud", dialect="openai", deployment="cloud",
                              base_url="https://api.example.invalid/v1", credential_env="TEST_CLOUD_KEY")
    assert profile.credential() == "synthetic-cloud-key"
    profile.credential_env = None
    assert profile.credential() == ""
    assert "synthetic-cloud-key" not in profile.model_dump_json()


@pytest.mark.parametrize("env,dialect,endpoint", [
    ("OMLX_API_KEY", "omlx", "http://localhost:8000/v1"),
    ("LMSTUDIO_API_KEY", "lmstudio", "http://localhost:1234/v1"),
])
def test_reserved_local_credentials_are_bound_to_their_provider_origin(monkeypatch, env, dialect, endpoint):
    monkeypatch.setenv(env, "synthetic-secret")
    monkeypatch.delenv("OMLX_BASE_URL", raising=False)
    monkeypatch.delenv("LMSTUDIO_BASE_URL", raising=False)
    profile = ProviderProfile(id="test", dialect=dialect, base_url=endpoint, credential_env=env)
    assert profile.credential() == "synthetic-secret"
    profile.base_url = "http://localhost:9876/v1"
    assert profile.credential() == ""
    profile.base_url = endpoint
    profile.dialect = "openai_compatible"
    assert profile.credential() == ""


def test_same_key_reference_on_different_origins_is_rejected():
    raw = local_service_config().model_dump()
    raw["providers"][0]["credential_env"] = "TEST_SHARED_KEY"
    raw["providers"][1]["credential_env"] = "TEST_SHARED_KEY"
    with pytest.raises(ValidationError): ServiceConfig.model_validate(raw)


def test_four_roles_can_use_four_independent_clients_and_mixed_deployments(monkeypatch):
    config = local_service_config()
    config.providers += [
        ProviderProfile(id="remote", dialect="openai_compatible", deployment="remote",
                        base_url="https://remote.example.invalid/gateway", credential_env="TEST_REMOTE_KEY",
                        capabilities=Capabilities(chat="declared")),
        ProviderProfile(id="cloud", dialect="openai", deployment="cloud",
                        base_url="https://cloud.example.invalid/api", credential_env="TEST_CLOUD_KEY",
                        capabilities=Capabilities(tts="declared")),
    ]
    config.roles["rewrite"].provider_id = "remote"
    config.roles["tts"] = RoleBinding(provider_id="cloud", model_id="synthetic-cloud-tts", voice="alloy")
    monkeypatch.setenv("TEST_REMOTE_KEY", "remote-test-key")
    monkeypatch.setenv("TEST_CLOUD_KEY", "cloud-test-key")
    backends = build_backends(JobOptions(services=config, clone_voice=False))
    clients = [backends.asr.client, backends.translator.client, backends.rewriter.client, backends.tts.client]
    assert len({id(client) for client in clients}) == 4
    assert [client.request_role for client in clients] == ["asr", "translate", "rewrite", "tts"]
    assert clients[2].base_url == "https://remote.example.invalid/gateway"
    assert clients[2].api_key == "remote-test-key" and clients[3].api_key == "cloud-test-key"
    assert clients[3].base_url == "https://cloud.example.invalid/api"


@pytest.mark.parametrize("field,value", [("name", "rename"), ("credential_env", "OTHER_TEST_KEY"),
    ("timeout", 20), ("connect_timeout", 5), ("audio_timeout", 60), ("concurrency", 2),
    ("max_upload_bytes", 1024), ("discovery", "disabled")])
def test_generation_fingerprints_ignore_transport_and_labels(field, value):
    config = local_service_config()
    original = config.role_fingerprint("tts")
    setattr(config.profile("tts"), field, value)
    assert config.role_fingerprint("tts") == original


@pytest.mark.parametrize("field,value", [("model_id", "new-model"), ("temperature", 0.6),
    ("max_tokens", 128), ("language", "en"), ("voice", "different")])
def test_role_generation_parameter_changes_are_not_hidden(field, value):
    config = local_service_config()
    original = config.role_fingerprint("tts")
    setattr(config.roles["tts"], field, value)
    assert config.role_fingerprint("tts") != original


def test_upload_summary_has_destinations_and_data_types_but_no_credentials():
    config = local_service_config()
    summary = config.upload_summary()
    assert len(summary) == 4 and {item["role"] for item in summary} == set(config.roles)
    assert next(item for item in summary if item["role"] == "tts")["data_types"] == ["translated_text", "reference_audio", "reference_text"]
    assert "credential_env" not in json.dumps(summary)


def test_default_preflight_never_constructs_inventory_client(monkeypatch):
    monkeypatch.setattr(runtime, "service_client", lambda *args: pytest.fail("configuration checks must not construct a discovery client"))
    result = runtime.preflight(JobOptions())
    assert result["ok"] and not result["inventory_complete"]
    assert all(service["inventory_status"] == "not_probed" for service in result["services"].values())
    assert result["memory_scope"] == "project_owned_inference_only"
    assert result["estimate_basis"] == "inprocess_estimates_http_service_weights_advisory"
    assert result["client_working_set_gb"] is None


@pytest.mark.parametrize("deployment", ["remote", "cloud"])
def test_explicit_discovery_does_not_probe_remote_or_cloud_provider(monkeypatch, deployment):
    raw = local_service_config().model_dump()
    for profile in raw["providers"]:
        profile.update(deployment=deployment, base_url=f"https://{profile['id']}.example.invalid/gateway", credential_env=None)
    options = JobOptions(services=ServiceConfig.model_validate(raw))
    monkeypatch.setattr(runtime, "service_client", lambda *args: pytest.fail("remote/cloud discovery needs no client"))
    result = runtime.preflight(options, probe=True)
    assert result["ok"] and not result["inventory_complete"]
    assert result["estimated_peak_gb"] == 0
    assert all(service["inventory_status"] == "not_probed" for service in result["services"].values())
    assert all(runtime.stage_admission(stage, options) == (0.0, []) for stage in ("transcribe", "translate", "synthesize", "align"))


@pytest.mark.parametrize("status", [404, 405, 501])
def test_missing_optional_model_inventory_keeps_explicit_models_usable(monkeypatch, status):
    class MissingInventory:
        service_name = "Synthetic service"
        def list_models(self):
            raise OmlxError("inventory unsupported", status=status)
    monkeypatch.setattr(runtime, "service_client", lambda *args: MissingInventory())
    result = runtime.preflight(JobOptions(), probe=True)
    assert result["ok"] and not result["inventory_complete"]
    assert result["missing_models"] == []
    assert all(service["inventory_status"] == "unsupported_optional" for service in result["services"].values())
    assert len(result["required_models"]) == 4
