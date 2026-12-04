"""Versioned, credential-free configuration for independent inference roles.

These objects describe service requests. They never acquire model weights or
infer that a declaration is a successful capability test.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, Field, field_validator, model_validator

InferenceRole = Literal["asr", "translate", "rewrite", "tts"]
Dialect = Literal["omlx", "lmstudio", "mlx_serve", "openai", "openai_compatible", "siliconflow", "managed_mlx_audio", "managed_mlx_text"]
CapabilityState = Literal["unknown", "declared", "verified", "unsupported"]
MANAGED_TEXT_CONTEXT_VERSION = 3
GGUF_QUANTIZATIONS = frozenset({"Q2_K", "Q3_K_S", "Q3_K_M", "Q3_K_L", "Q4_0", "Q4_1", "Q4_K_S", "Q4_K_M",
    "Q5_0", "Q5_1", "Q5_K_S", "Q5_K_M", "Q6_K", "Q8_0", "F16", "BF16"})


class Capabilities(BaseModel):
    model_config = {"extra": "forbid"}
    chat: CapabilityState = "unknown"
    asr: CapabilityState = "unknown"
    tts: CapabilityState = "unknown"
    voice_clone: CapabilityState = "unknown"


def loopback_host(host: str) -> bool:
    if host.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def mlx_serve_local_id(model: str) -> bool:
    # MLX-Serve accepts its own name for a mutable default model, absolute
    # paths for registry entries, and id@provider or id@peer for forwarding.
    return bool(model.strip()) and model != "mlx-serve" and "@" not in model and not model.startswith("/")


class ProviderProfile(BaseModel):
    model_config = {"extra": "forbid"}
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    name: str = Field(default="", max_length=128)
    dialect: Dialect
    base_url: str = Field(min_length=1, max_length=2048)
    deployment: Literal["local", "remote", "cloud"] = "local"
    credential_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,127}$")
    allow_insecure_http: bool = False
    discovery: Literal["optional", "disabled"] = "optional"
    timeout: float = Field(default=300, gt=0, le=3600, allow_inf_nan=False)
    connect_timeout: float = Field(default=10, gt=0, le=120, allow_inf_nan=False)
    audio_timeout: float = Field(default=600, gt=0, le=7200, allow_inf_nan=False)
    max_upload_bytes: int = Field(default=20 * 1024 * 1024, gt=0, le=100 * 1024 * 1024)
    concurrency: int = Field(default=1, ge=1, le=32)
    capabilities: Capabilities = Field(default_factory=Capabilities)

    @field_validator("base_url")
    @classmethod
    def endpoint(cls, value: str) -> str:
        try:
            parsed = urlsplit(value)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                    or parsed.username or parsed.password or parsed.query or parsed.fragment
                    or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
                    or parsed.port == 0):
                raise ValueError()
            if any(part in {".", ".."} for part in parsed.path.split("/")):
                raise ValueError()
            return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))
        except (TypeError, ValueError):
            raise ValueError("服务地址须为不含凭据、查询或相对路径的完整HTTP(S) base URL") from None

    @model_validator(mode="after")
    def transport_policy(self):
        parsed = urlsplit(self.base_url)
        local = loopback_host(parsed.hostname or "")
        if self.deployment == "local" and not local:
            raise ValueError("非loopback服务必须明确配置为remote或cloud")
        if self.dialect == "mlx_serve" and (
                self.deployment != "local" or self.discovery == "disabled"
                or self.max_upload_bytes > 25_000_000):
            raise ValueError("MLX-Serve 使用本机服务、读取模型清单，单次音频上传上限为 25 MB")
        if self.deployment == "cloud" and parsed.scheme != "https":
            raise ValueError("云端服务必须使用HTTPS")
        if parsed.scheme == "http" and not local:
            if self.deployment == "cloud" or not self.allow_insecure_http:
                raise ValueError("公网/云端服务须使用HTTPS；自建HTTP须显式允许")
        if self.dialect == "managed_mlx_audio" or self.id == "local-audio":
            if (self.dialect != "managed_mlx_audio" or self.id != "local-audio"
                    or self.base_url != "http://127.0.0.1/v1" or self.deployment != "local"
                    or self.credential_env is not None or self.discovery != "disabled"
                    or self.allow_insecure_http or self.concurrency != 1
                    or self.max_upload_bytes != 100 * 1024 * 1024
                    or self.capabilities.model_dump() != {"asr": "declared", "tts": "declared", "voice_clone": "declared", "chat": "unsupported"}):
                raise ValueError("本机音频使用App受管传输，不能设置外部地址、密钥或并行度")
        if self.dialect == "managed_mlx_text" or self.id == "local-text":
            if (self.dialect != "managed_mlx_text" or self.id != "local-text"
                    or self.base_url != "http://127.0.0.1/v1" or self.deployment != "local"
                    or self.credential_env is not None or self.discovery != "disabled"
                    or self.allow_insecure_http or self.concurrency != 1
                    or self.capabilities.model_dump() != {"asr": "unsupported", "tts": "unsupported", "voice_clone": "unsupported", "chat": "declared"}):
                raise ValueError("本机文本使用 App 内置运行环境和模型目录，不能设置外部地址、密钥或并行度")
        return self

    def credential(self) -> str:
        """Resolve only this provider's explicit reference; never another origin's key."""
        if not self.credential_env:
            return ""
        if (self.credential_env == "OMLX_API_KEY"
                and os.environ.get("YT2ZH_CREDENTIAL_ERROR_OMLX") == "unavailable"):
            raise ValueError("外部oMLX凭据不可读取，请在设置中修复凭据或选择App内置音频")
        reserved = {"OMLX_API_KEY": ("omlx", "OMLX_BASE_URL", "http://localhost:8000/v1"),
                    "LMSTUDIO_API_KEY": ("lmstudio", "LMSTUDIO_BASE_URL", "http://localhost:1234/v1")}
        if self.credential_env in reserved:
            dialect, endpoint_env, fallback = reserved[self.credential_env]
            if self.dialect != dialect:
                return ""
            def origin(url):
                p = urlsplit(url)
                return p.scheme, p.hostname, p.port or (443 if p.scheme == "https" else 80)
            try:
                if origin(self.base_url) != origin(os.environ.get(endpoint_env, fallback)):
                    return ""
            except ValueError:
                return ""
        return os.environ.get(self.credential_env, "")


class RoleBinding(BaseModel):
    model_config = {"extra": "forbid"}
    provider_id: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=256)
    language: str | None = Field(default=None, max_length=32)
    prompt: str | None = Field(default=None, max_length=4096)
    voice: str | None = Field(default=None, max_length=256)
    temperature: float | None = Field(default=None, ge=0, le=2, allow_inf_nan=False)
    max_tokens: int = Field(default=4096, ge=1, le=65536)
    quantization: str | None = Field(default=None, max_length=16)
    context_output: Literal["prompt_json", "json_schema"] | None = None
    # Absence preserves the existing request/fingerprint. An explicit word
    # request is a requirement, never permission to fabricate missing times.
    timestamp_mode: Literal["word", "segment"] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    local_model_path: str | None = Field(default=None, max_length=4096, exclude_if=lambda value: value is None)
    local_model_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def local_files(self):
        if self.local_model_path is not None or self.local_model_sha256 is not None:
            from pathlib import Path
            value = self.local_model_path
            if (not value or self.local_model_sha256 is None or not Path(value).is_absolute()
                    or value == "/" or any(p in {".", ".."} for p in value.split("/"))
                    or any(ord(c) < 32 or ord(c) == 127 for c in value)):
                raise ValueError("本机模型须提供已检查的绝对模型目录与完整文件指纹")
        return self

    @field_validator("quantization")
    @classmethod
    def gguf_hint(cls, value):
        if value is None: return None
        value = value.strip().upper()
        if value not in GGUF_QUANTIZATIONS: raise ValueError("不支持的GGUF量化预算提示")
        return value

    @field_validator("model_id", "provider_id", "language", "voice", "quantization")
    @classmethod
    def identifiers(cls, value):
        if value is None:
            return None
        value = value.strip()
        if not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("服务/模型/语言标识无效")
        return value


class AlignmentBinding(BaseModel):
    """Explicit known-text protocol declaration, not a capability test."""
    model_config = {"extra": "forbid"}
    provider_id: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=256)
    protocol: Literal["mlx_audio", "omlx_known_text", "managed_mlx"] = "mlx_audio"
    local_model_path: str | None = Field(default=None, max_length=4096, exclude_if=lambda value: value is None)
    local_model_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda value: value is None)
    source_language: str | None = Field(default=None, max_length=32, exclude_if=lambda value: value is None)
    resolution_policy: Literal["strict_words", "word_groups", "word_or_phrase"] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def native_model(self):
        if self.protocol == "managed_mlx":
            from pathlib import Path
            if (not self.local_model_path or not Path(self.local_model_path).is_absolute()
                    or self.local_model_path == "/" or any(part in {".", ".."} for part in self.local_model_path.split("/"))
                    or any(ord(c) < 32 or ord(c) == 127 for c in self.local_model_path)
                    or self.local_model_sha256 is None or self.provider_id != "local-alignment"
                    or self.model_id != "qwen3-forcedaligner-0.6b"):
                raise ValueError("本机MLX对齐需要已检查的绝对模型目录、文件指纹及固定能力标识")
        elif self.local_model_path is not None or self.local_model_sha256 is not None:
            raise ValueError("外部HTTP对齐不得携带本机模型目录或文件指纹")
        if self.protocol != "managed_mlx" and self.resolution_policy is not None:
            raise ValueError("该精度策略仅适用于App内置MLX对齐")
        return self

    @field_validator("model_id", "provider_id", "source_language")
    @classmethod
    def identifiers(cls, value):
        if value is None: return None
        value = value.strip()
        if not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("对齐服务/模型标识无效")
        return value


class ServiceConfig(BaseModel):
    model_config = {"extra": "forbid"}
    schema_version: Literal[1]
    providers: list[ProviderProfile] = Field(min_length=1, max_length=16)
    roles: dict[InferenceRole, RoleBinding | None]
    alignment: AlignmentBinding | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def bindings(self):
        profiles = {p.id: p for p in self.providers}
        if len(profiles) != len(self.providers):
            raise ValueError("服务ID不得重复")
        if set(self.roles) != {"asr", "translate", "rewrite", "tts"}:
            raise ValueError("必须显式配置四角色；禁用时长改写请设rewrite=null")
        key_origins = {}
        for profile in self.providers:
            if profile.credential_env:
                p = urlsplit(profile.base_url)
                scope = (p.scheme, p.hostname, p.port or (443 if p.scheme == "https" else 80))
                prior = key_origins.setdefault(profile.credential_env, scope)
                if prior != scope:
                    raise ValueError("不同服务端点不得复用同一密钥引用")
        for role, binding in self.roles.items():
            if binding is None:
                if role != "rewrite":
                    raise ValueError("仅时长改写角色可禁用")
                continue
            if binding.provider_id not in profiles:
                raise ValueError("角色引用未知服务")
            profile = profiles[binding.provider_id]
            if profile.dialect == "mlx_serve" and (role == "tts" or not mlx_serve_local_id(binding.model_id)):
                raise ValueError("MLX-Serve 识别和文本角色须选择清单中的本机模型 ID；配音请选独立服务")
            if profile.id == "local-alignment":
                raise ValueError("本机对齐服务仅用于alignment辅助能力")
            if profile.dialect == "managed_mlx_audio":
                if (role not in {"asr", "tts"} or binding.local_model_path is None
                        or binding.local_model_sha256 is None
                        or binding.model_id != {"asr": "qwen3-asr", "tts": "qwen3-tts-base"}.get(role)
                        or binding.quantization is not None or binding.voice is not None):
                    raise ValueError("本机音频仅支持已检查的Qwen3 ASR与Base克隆模型，不能用于文本或预置音色")
                if role == "asr" and binding.timestamp_mode == "word":
                    raise ValueError("本机Qwen3 ASR不提供可靠词时，请使用独立字幕对齐能力")
            elif profile.dialect == "managed_mlx_text":
                from yt2zh.text_model import MODEL_IDS
                if (role not in MODEL_IDS or binding.model_id != MODEL_IDS[role]
                        or not binding.local_model_path or not binding.local_model_sha256
                        or binding.quantization is not None or binding.language is not None or binding.voice is not None
                        or binding.context_output == "json_schema"):
                    raise ValueError("本机文本需要已检查的角色专用 Index 模型，仅支持提示词 JSON 和原生权重")
            elif binding.local_model_path is not None or binding.local_model_sha256 is not None:
                raise ValueError("外部音频/文本服务不得携带本机模型目录或文件指纹")
            capability = "chat" if role in {"translate", "rewrite"} else role
            if getattr(profile.capabilities, capability) == "unsupported":
                raise ValueError("服务不支持所绑定角色")
            if profile.dialect == "lmstudio" and role in {"asr", "tts"}:
                raise ValueError("LM Studio方言仅用于文本角色")
            if role != "asr" and binding.prompt is not None:
                raise ValueError("术语prompt仅用于ASR角色")
            if role != "translate" and binding.context_output is not None:
                raise ValueError("上下文输出协议仅用于主翻译角色")
            if role != "asr" and binding.timestamp_mode is not None:
                raise ValueError("时间定位模式仅用于ASR角色")
            if role == "asr" and profile.dialect == "siliconflow" and binding.timestamp_mode is not None:
                raise ValueError("SiliconFlow转写方言未声明词级或段级时间参数")
        if self.alignment is not None:
            if self.alignment.provider_id not in profiles:
                raise ValueError("对齐能力引用未知服务")
            profile = profiles[self.alignment.provider_id]
            if profile.dialect not in {"omlx", "openai_compatible"}:
                raise ValueError("已知文本对齐须使用明确支持该协议的oMLX扩展或自建兼容服务")
            if self.alignment.protocol == "managed_mlx":
                if (profile.id != "local-alignment" or profile.dialect != "openai_compatible"
                        or profile.base_url != "http://127.0.0.1/v1" or profile.deployment != "local"
                        or profile.credential_env is not None or profile.discovery != "disabled"
                        or profile.allow_insecure_http):
                    raise ValueError("本机对齐使用App管理的本地传输，不能设置外部地址或密钥")
            elif profile.id == "local-alignment":
                raise ValueError("本机对齐服务只接受managed_mlx协议")
        return self

    def profile(self, role: InferenceRole | Literal["alignment"]) -> ProviderProfile | None:
        if role == "alignment":
            return self.alignment_profile()
        binding = self.roles[role]
        return next(p for p in self.providers if p.id == binding.provider_id) if binding else None

    def alignment_profile(self) -> ProviderProfile | None:
        binding = self.alignment
        return next(p for p in self.providers if p.id == binding.provider_id) if binding else None

    def alignment_fingerprint(self) -> str:
        binding, profile = self.alignment, self.alignment_profile()
        value = None if binding is None else {
            "role": "alignment", "provider_id": profile.id, "dialect": profile.dialect,
            "base_url": profile.base_url, "binding": binding.model_dump(exclude={"source_language", "resolution_policy"}), "protocol_version": 1,
        }
        if binding is not None and binding.protocol == "managed_mlx":
            value["managed_execution_contract"] = {"worker": 1, "mlx_audio": "0.4.8", "mlx": "0.32.2", "mlx_lm": "0.32.2"}
        return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def role_fingerprint(self, role: InferenceRole) -> str:
        """Generation identity excludes key rotation, timeouts and display labels."""
        binding, profile = self.roles[role], self.profile(role)
        generated = None if not binding else binding.model_dump(exclude={"quantization", "context_output"})
        if generated is not None and role == "translate":
            generated["context_output"] = binding.context_output or "prompt_json"
        value = None if not binding else {
            "role": role, "provider_id": profile.id, "dialect": profile.dialect,
            "base_url": profile.base_url, "binding": generated,
            "protocol_version": 1, "prompt_version": 1,
        }
        if binding is not None and profile.dialect == "managed_mlx_audio":
            value["managed_execution_contract"] = {"worker": 2, "mlx_audio": "0.4.8", "mlx": "0.32.2", "mlx_lm": "0.32.2"}
        if binding is not None and profile.dialect == "managed_mlx_text":
            value["managed_execution_contract"] = {"worker": "yt2zh_text_v1", "mlx": "0.32.2", "mlx_lm": "0.32.2"}
            if role == "translate":
                value["managed_execution_contract"]["context_protocol"] = MANAGED_TEXT_CONTEXT_VERSION
            value["managed_execution_contract"]["prefill_checkpoint"] = 2
        return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def upload_summary(self, *, clone_voice=True, realign_subtitles=False, forced_alignment=None) -> list[dict]:
        result = [{"role": role, "provider_id": self.profile(role).id,
                 "destination": ({"managed_mlx_audio":"本机App内置MLX音频", "managed_mlx_text":"本机App内置MLX文本"}.get(self.profile(role).dialect, self.profile(role).base_url)),
                 "data_types": (["source_audio", "dubbed_audio"] if realign_subtitles else ["source_audio"]) if role == "asr" else
                 (["translated_text", "reference_audio", "reference_text"] if clone_voice else ["translated_text"]) if role == "tts" else
                 ["source_text", "translated_text", "duration_budget"] if role == "rewrite" else ["source_text", "context", "terms"]}
                for role, binding in self.roles.items() if binding is not None]
        if forced_alignment is not None and self.alignment is not None:
            result.append({"role": "alignment", "provider_id": self.alignment.provider_id,
                "destination": ("本机App内置MLX对齐" if self.alignment.protocol == "managed_mlx" else self.alignment_profile().base_url),
                "data_types": (["source_audio", "known_source_text", "dubbed_audio", "actual_spoken_text"]
                               if forced_alignment == "source_and_dubbed" else ["dubbed_audio", "actual_spoken_text"])})
        return result


def local_service_config(*, audio_url="http://localhost:8000/v1",
                         text_url="http://localhost:1234/v1") -> ServiceConfig:
    return ServiceConfig(schema_version=1, providers=[
        ProviderProfile(id="audio", name="oMLX", dialect="omlx", base_url=audio_url,
                        credential_env="OMLX_API_KEY",
                        max_upload_bytes=100 * 1024 * 1024,
                        capabilities=Capabilities(asr="declared", tts="declared", voice_clone="declared")),
        ProviderProfile(id="text", name="LM Studio", dialect="lmstudio", base_url=text_url,
                        credential_env="LMSTUDIO_API_KEY", capabilities=Capabilities(chat="declared")),
    ], roles={
        "asr": RoleBinding(provider_id="audio", model_id="Qwen3-ASR-1.7B-8bit"),
        "tts": RoleBinding(provider_id="audio", model_id="Qwen3-TTS-12Hz-1.7B-Base-8bit", language="zh", temperature=0.3),
        "translate": RoleBinding(provider_id="text", model_id="index-translate-9b", temperature=0, quantization="Q4_K_S", context_output="json_schema"),
        "rewrite": RoleBinding(provider_id="text", model_id="index-homura-9b", temperature=0.3, quantization="Q4_K_S"),
    })
