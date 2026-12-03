"""Read-only, bounded oMLX capability discovery. Never execute lifecycle writes.

A route in OpenAPI is only advertised, not proven operational/authorized. An
inference API key is not assumed to be an admin session. Only the configured
origin and the fixed paths below are queried; redirects and environment proxies
are disabled to avoid forwarding credentials to another host.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from yt2zh.backends.omlx_client import DEFAULT_BASE_URL, OmlxClient, OmlxError, inventory_model_ids
from yt2zh.backends.lmstudio_client import LMStudioClient
from yt2zh.schemas import JobOptions, utc_now_iso
from yt2zh.providers import ProviderProfile, mlx_serve_local_id

MAX_PROBE_BYTES = 2 * 1024 * 1024
OPERATIONS = {
    "inventory": ("/v1/models", "get"),
    "chat": ("/v1/chat/completions", "post"),
    "transcription": ("/v1/audio/transcriptions", "post"),
    "speech": ("/v1/audio/speech", "post"),
    "residency": ("/admin/api/models", "get"),
    "load": ("/admin/api/models/{model_id}/load", "post"),
    "unload": ("/admin/api/models/{model_id}/unload", "post"),
}


class ProbeError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)  # deliberately no URL, response body, or secret


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProbeError("redirect_blocked")


class ReadOnlyProbe:
    def __init__(self, base_url: str, api_key: str | None = None, timeout: float = 3.0):
        p = urllib.parse.urlsplit(base_url)
        if (p.scheme not in ("http", "https") or not p.hostname or p.username
                or p.password or p.query or p.fragment or any(c.isspace() for c in base_url)):
            raise ProbeError("invalid_url")
        try:
            _ = p.port
        except ValueError as exc:
            raise ProbeError("invalid_url") from exc
        path = p.path.rstrip("/")
        # Preserve an explicitly configured reverse-proxy mount, not schema.servers.
        self.mount = path[:-3] if path.endswith("/v1") else path
        self.api_base = path
        self.origin = urllib.parse.urlunsplit((p.scheme, p.netloc, "", "", ""))
        self.api_key = api_key
        self.timeout = timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def get_json(self, path: str, *, authenticated: bool = True) -> dict:
        if path not in ("/openapi.json", "/v1/models", "/admin/api/models"):
            raise ProbeError("path_not_allowed")
        headers = {"Accept": "application/json"}
        if self.api_key and authenticated:
            headers["Authorization"] = "Bearer " + self.api_key
        route = self.api_base + "/models" if path == "/v1/models" else self.mount + path
        req = urllib.request.Request(self.origin + route, headers=headers, method="GET")
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                raw = response.read(MAX_PROBE_BYTES + 1)
            if len(raw) > MAX_PROBE_BYTES:
                raise ProbeError("response_too_large")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ProbeError("invalid_json_shape")
            return payload
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in (401, 403):
                raise ProbeError("unauthorized") from exc
            if exc.code == 404:
                raise ProbeError("not_found") from exc
            if 300 <= exc.code < 400:
                raise ProbeError("redirect_blocked") from exc
            raise ProbeError("http_error") from exc
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise ProbeError("invalid_json") from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise ProbeError("unreachable") from exc


def _discover_provider(options: JobOptions, profile: ProviderProfile, *, probe_factory: Callable) -> dict:
    provider = profile.dialect
    mode = "mock" if options.mock or os.environ.get("YT2ZH_MOCK") == "1" else options.backend_mode
    operations = {key: value for key, value in OPERATIONS.items()
                  if provider != "lmstudio" or key in ("inventory", "chat")}
    if provider == "managed_mlx_text":
        operations = {"chat": OPERATIONS["chat"]}
    if provider == "mlx_serve":
        operations = {key: OPERATIONS[key] for key in ("inventory", "chat", "transcription")}
    result = {
        "schema_version": 1, "checked_at": utc_now_iso(), "backend_mode": mode,
        "provider": profile.id, "dialect": provider, "deployment": profile.deployment,
        "declared_capabilities": profile.capabilities.model_dump(),
        "read_only": True, "schema_status": "not_probed", "inventory_status": "not_probed",
        "inventory_count": None, "inventory_models": [],
        "operations": {key: {"advertised": None, "verified": False, "executable": False}
                       for key in operations},
        "residency": {"truth": "unknown", "status": "not_probed", "models": []},
        "message": "只读探测；API 声明不等于调用权限，不会执行加载或卸载。",
    }
    if mode != "omlx":
        result["schema_status"] = "not_applicable"
        result["message"] = "当前后端不需要 oMLX 能力探测。"
        return result
    if provider in {"managed_mlx_audio", "managed_mlx_text"}:
        result["schema_status"] = "declared_only"
        result["inventory_status"] = "not_requested"
        result["message"] = "App内置服务使用独立模型目录检查；此只读查询不启动模型，不代表推理已验证。"
        return result
    if profile.deployment != "local" or profile.discovery == "disabled":
        result["schema_status"] = "declared_only"
        result["inventory_status"] = "not_requested"
        result["message"] = "使用配置的能力声明；远程/云端探测与真实调用尚未执行。"
        return result
    try:
        probe = probe_factory(profile.base_url, api_key=profile.credential())
    except (ProbeError, OmlxError, ValueError):
        result["schema_status"] = "invalid_url"
        return result
    if provider != "mlx_serve":
        try:
            schema = probe.get_json("/openapi.json")
            paths = schema.get("paths")
            if not isinstance(paths, dict) or not isinstance(schema.get("openapi"), str):
                raise ProbeError("invalid_schema")
            result["schema_status"] = "observed"
            for name, (path, method) in operations.items():
                operation = paths.get(path)
                result["operations"][name]["advertised"] = (
                    isinstance(operation, dict) and isinstance(operation.get(method), dict)
                )
        except ProbeError as exc:
            result["schema_status"] = exc.code
    try:
        inventory = probe.get_json("/v1/models")
        data = inventory.get("data")
        try:
            models = inventory_model_ids(inventory)
        except OmlxError:
            raise ProbeError("invalid_inventory")
        if provider == "mlx_serve":
            models = {model for model in models if mlx_serve_local_id(model)}
        result["inventory_count"] = len(models) if provider == "mlx_serve" else len(data)
        result["inventory_models"] = sorted(models)
        result["inventory_status"] = "observed"
        result["operations"]["inventory"]["verified"] = True
    except ProbeError as exc:
        result["inventory_status"] = exc.code
    # Never infer residency from /v1/models or from yt2zh's usage hints. Do not
    # forward the inference key as an assumed admin credential.
    if provider == "omlx" and result["operations"]["residency"]["advertised"] is True:
        try:
            payload = probe.get_json("/admin/api/models", authenticated=False)
            data = payload.get("models")
            if not isinstance(data, list):
                raise ProbeError("invalid_residency")
            rows = []
            for item in data[:500]:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
                    raise ProbeError("invalid_residency")
                # Missing/non-boolean loaded is UNKNOWN, never coerced to false.
                loaded = item.get("loaded")
                rows.append({"model": item["id"][:512],
                             "loaded": loaded if isinstance(loaded, bool) else None})
            result["residency"] = {"truth": "server_reported", "status": "observed", "models": rows}
            result["operations"]["residency"]["verified"] = True
        except ProbeError as exc:
            result["residency"]["status"] = exc.code
    return result


def discover_capabilities(options: JobOptions, *, probe_factory: Callable = ReadOnlyProbe) -> dict:
    """Read-only local discovery; remote/cloud profiles are declarations only.

    This is not inference verification. Discovery is optional and never uses
    saved flat routing fields or turns missing inventory into failed capability.
    """
    from yt2zh.runtime import _active_bindings
    active = _active_bindings(options)
    used = {binding.provider_id for role, binding in active.items() if binding and role != "alignment"}
    services = {profile.id: _discover_provider(options, profile, probe_factory=probe_factory)
                for profile in options.services.providers if profile.id in used}
    primary = services[(active.get("asr") or active["translate"]).provider_id]
    result = {**primary, "services": services}
    return result
