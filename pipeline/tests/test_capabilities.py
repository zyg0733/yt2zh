"""Read-only capability semantics and transport safety (no model operations)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from yt2zh.capabilities import OPERATIONS, MAX_PROBE_BYTES, ProbeError, ReadOnlyProbe, discover_capabilities
from yt2zh.schemas import JobOptions
from yt2zh.providers import ProviderProfile, ServiceConfig, local_service_config


def test_mlx_serve_discovery_only_reads_local_inventory():
    from yt2zh.capabilities import _discover_provider
    calls = []
    class Inventory:
        def get_json(self, path):
            calls.append(path)
            return {"data": [{"id": "local-model"}, {"id": "local-model@remote"}, {"id": "mlx-serve"}]}
    profile = ProviderProfile(id="mac", dialect="mlx_serve", base_url="http://127.0.0.1:11234/v1")
    result = _discover_provider(JobOptions(), profile, probe_factory=lambda *_args, **_kwargs: Inventory())
    assert calls == ["/v1/models"]
    assert result["inventory_count"] == 1 and result["inventory_models"] == ["local-model"]
    assert set(result["operations"]) == {"inventory", "chat", "transcription"}
    assert result["residency"]["truth"] == "unknown"


def audio_options(**overrides):
    """Explicit single-provider fixture; no saved flat-route compatibility."""
    config = local_service_config().model_dump()
    config["providers"] = config["providers"][:1]
    config["providers"][0]["capabilities"]["chat"] = "declared"
    for binding in config["roles"].values():
        binding["provider_id"] = "audio"
    return JobOptions(services=ServiceConfig.model_validate(config), **overrides)


class Probe:
    calls = []
    schema = {"openapi": "3.1.0", "paths": {p: {m: {}} for p, m in OPERATIONS.values()}}
    admin = {"models": [{"id": "one", "loaded": True, "model_path": "/private"}, {"id": "two"}]}
    def __init__(self, *args, **kwargs): pass
    def get_json(self, path, *, authenticated=True):
        self.calls.append((path, authenticated))
        result = self.schema if path == "/openapi.json" else self.admin if path.startswith("/admin") else {"data": [{"id": "one"}]}
        if isinstance(result, Exception): raise result
        return result


@pytest.fixture(autouse=True)
def reset(monkeypatch):
    monkeypatch.delenv("YT2ZH_MOCK", raising=False)
    monkeypatch.setattr(Probe, "calls", [])


def test_advertised_is_not_executable_or_verified():
    result = discover_capabilities(audio_options(), probe_factory=Probe)
    assert result["read_only"]
    for name in ("chat", "speech", "transcription", "load", "unload"):
        assert result["operations"][name] == {"advertised": True, "verified": False, "executable": False}
    assert result["residency"]["models"] == [{"model": "one", "loaded": True}, {"model": "two", "loaded": None}]
    assert Probe.calls == [("/openapi.json", True), ("/v1/models", True), ("/admin/api/models", False)]


def test_unauthorized_admin_is_unknown_not_unloaded(monkeypatch):
    monkeypatch.setattr(Probe, "admin", ProbeError("unauthorized"))
    result = discover_capabilities(audio_options(), probe_factory=Probe)
    assert result["residency"]["truth"] == "unknown"
    assert result["residency"]["status"] == "unauthorized"
    assert result["inventory_count"] == 1


def test_invalid_inventory_rows_are_not_verified(monkeypatch):
    original = Probe.get_json
    monkeypatch.setattr(Probe, "get_json", lambda self, path, **kw: {"data": [None]} if path == "/v1/models" else original(self, path, **kw))
    report = discover_capabilities(audio_options(), probe_factory=Probe)
    assert report["inventory_status"] == "invalid_inventory" and report["inventory_count"] is None
    assert not report["operations"]["inventory"]["verified"]


def test_invalid_residency_rows_remain_unknown(monkeypatch):
    monkeypatch.setattr(Probe, "admin", {"models": [None]})
    report = discover_capabilities(audio_options(), probe_factory=Probe)
    assert report["residency"]["truth"] == "unknown" and report["residency"]["status"] == "invalid_residency"


def test_capability_env_credential_is_not_sent_to_another_origin(monkeypatch):
    monkeypatch.setenv("OMLX_BASE_URL", "http://localhost:8000/v1")
    monkeypatch.setenv("OMLX_API_KEY", "fake-env-key")
    supplied = []
    class RecordingProbe(Probe):
        def __init__(self, base, api_key=None): supplied.append((base, api_key))
    options = audio_options()
    config = options.services.model_dump()
    config["providers"][0]["base_url"] = "http://localhost:9000/v1"
    options.services = ServiceConfig.model_validate(config)
    discover_capabilities(options, probe_factory=RecordingProbe)
    assert supplied == [("http://localhost:9000/v1", "")]


@pytest.mark.parametrize("schema", [ProbeError("not_found"), {}, {"openapi": "3.0", "paths": []}])
def test_missing_schema_does_not_claim_no_api(schema, monkeypatch):
    monkeypatch.setattr(Probe, "schema", schema)
    result = discover_capabilities(audio_options(), probe_factory=Probe)
    assert result["operations"]["unload"]["advertised"] is None
    assert result["operations"]["inventory"]["verified"]
    assert not any(path.startswith("/admin") for path, _ in Probe.calls)


def test_unadvertised_admin_is_not_probed(monkeypatch):
    monkeypatch.setattr(Probe, "schema", {"openapi": "3.1.0", "paths": {}})
    result = discover_capabilities(audio_options(), probe_factory=Probe)
    assert result["operations"]["unload"]["advertised"] is False
    assert len(Probe.calls) == 2


@pytest.mark.parametrize("options", [JobOptions(mock=True), JobOptions(backend_mode="mock"), JobOptions(backend_mode="embedded")])
def test_non_omlx_never_probes(options):
    assert discover_capabilities(options, probe_factory=Probe)["schema_status"] == "not_applicable"
    assert not Probe.calls


@pytest.mark.parametrize("url", ["file:///tmp/x", "http://user:secret@localhost/v1", "http://localhost/v1?key=secret", "http://localhost:invalid/v1", "http://local host/v1"])
def test_bad_url_rejected(url):
    with pytest.raises(ProbeError): ReadOnlyProbe(url)


def test_only_fixed_read_paths_allowed():
    probe = ReadOnlyProbe("http://localhost/proxy/v1")
    assert probe.mount == "/proxy"
    with pytest.raises(ProbeError, match="path_not_allowed"):
        probe.get_json("/admin/api/models/example/unload")


@pytest.mark.parametrize("deployment", ["remote", "cloud"])
def test_remote_cloud_capabilities_never_construct_network_probe(deployment):
    config = local_service_config().model_dump()
    for profile in config["providers"]:
        profile.update(deployment=deployment, base_url=f"https://{profile['id']}.example.invalid/inference", credential_env=None)
    options = JobOptions(services=ServiceConfig.model_validate(config))
    def forbidden_probe(*args, **kwargs):
        pytest.fail("declared remote/cloud capabilities must not query an endpoint")
    report = discover_capabilities(options, probe_factory=forbidden_probe)
    assert set(report["services"]) == {"audio", "text"}
    for service in report["services"].values():
        assert service["schema_status"] == "declared_only"
        assert service["inventory_status"] == "not_requested"
        assert service["inventory_models"] == []
        assert service["residency"]["truth"] == "unknown"
        assert all(not operation["verified"] and not operation["executable"] for operation in service["operations"].values())


def test_disabled_local_discovery_uses_explicit_declarations_only():
    options = audio_options()
    config = options.services.model_dump()
    config["providers"][0]["discovery"] = "disabled"
    options.services = ServiceConfig.model_validate(config)
    def forbidden_probe(*args, **kwargs):
        pytest.fail("disabled discovery must not construct a network probe")
    result = discover_capabilities(options, probe_factory=forbidden_probe)
    assert result["schema_status"] == "declared_only"
    assert result["inventory_status"] == "not_requested"


@pytest.fixture
def http_server():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_GET(self):
            self.server.seen.append((self.command, self.path, self.headers.get("Authorization")))
            code, content, extra = self.server.response
            self.send_response(code)
            for key, value in extra.items(): self.send_header(key, value)
            self.end_headers()
            self.wfile.write(content)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.block_on_close = False
    server.seen = []
    server.response = (200, b'{"data": []}', {})
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, ReadOnlyProbe(f"http://127.0.0.1:{server.server_port}/v1", api_key="private-token")
    server.shutdown(); server.server_close(); thread.join(2)


def test_real_http_get_no_admin_bearer(http_server):
    server, probe = http_server
    probe.get_json("/v1/models")
    probe.get_json("/admin/api/models", authenticated=False)
    assert server.seen == [("GET", "/v1/models", "Bearer private-token"), ("GET", "/admin/api/models", None)]


@pytest.mark.parametrize("base_path,expected", [("/proxy/v1", "/proxy/v1/models"), ("/gateway", "/gateway/models"), ("/", "/models")])
def test_inventory_preserves_exact_configured_api_base(http_server, base_path, expected):
    server, _ = http_server
    probe = ReadOnlyProbe(f"http://127.0.0.1:{server.server_port}{base_path}", api_key="synthetic-token")
    probe.get_json("/v1/models")
    assert server.seen == [("GET", expected, "Bearer synthetic-token")]


@pytest.mark.parametrize("code,body,extra,error", [
    (302, b"", {"Location": "http://localhost:9/secret"}, "redirect_blocked"),
    (401, b"private-token", {}, "unauthorized"),
    (404, b"missing", {}, "not_found"),
    (200, b"{broken", {}, "invalid_json"),
    (200, b"[]", {}, "invalid_json_shape"),
    (200, b"x" * (MAX_PROBE_BYTES + 1), {}, "response_too_large"),
])
def test_transport_bounds_and_error_redaction(http_server, code, body, extra, error):
    server, probe = http_server
    server.response = code, body, extra
    with pytest.raises(ProbeError) as caught:
        probe.get_json("/openapi.json")
    assert caught.value.code == error
    assert "private-token" not in str(caught.value)
    assert len(server.seen) == 1  # redirects were NOT followed
