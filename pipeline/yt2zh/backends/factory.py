"""Assemble independently configured service roles.

Native audio and external services use the same versioned role bindings. Mock
is an explicit test mode; inference failures never select it. Native workers
reuse checked local model files; external model lifecycle stays provider owned.
"""

from __future__ import annotations

import logging
import os

from yt2zh.backends.base import Backends
from yt2zh.backends.mock import mock_backends
from yt2zh.schemas import JobOptions

logger = logging.getLogger(__name__)

# omlx 模式下 tts_backend → oMLX 面板中的模型名映射。
# 注意：这些名字必须与 oMLX 管理面板里实际下载的模型名一致。
OMLX_TTS_MODELS: dict[str, str] = {
    "qwen3_tts": "mlx-community/Qwen3-TTS-1.7B-Base-4bit",
    "f5_tts": "mlx-community/F5-TTS-4bit",
    "indextts2": "mlx-community/IndexTTS2-4bit",
}


def effective_tts_model(options: JobOptions) -> str | None:
    """One model resolver shared by construction, inventory and admission."""
    if options.backend_mode == "omlx":
        return options.services.roles["tts"].model_id
    return OMLX_TTS_MODELS.get(options.tts_backend)


def _mock_forced(options: JobOptions) -> bool:
    return bool(options.mock or os.environ.get("YT2ZH_MOCK") == "1")


def build_backends(options: JobOptions) -> Backends:
    """按版本化配置构建后端；测试数据须显式选择mock。"""
    if _mock_forced(options):
        return mock_backends()

    mode = options.backend_mode
    if mode == "mock":
        return mock_backends()

    if mode == "embedded":
        raise ValueError("旧embedded后端已停用，请通过 services 为识别、翻译、改写和配音选择 App 内置 MLX 或外部服务。")

    separator = None
    if options.separate_vocals and not (options.output == "srt" and options.subtitle_input_path):
        from yt2zh.backends.demucs_separator import DemucsSeparator

        separator = DemucsSeparator()

    if mode == "omlx":
        from yt2zh.runtime import option_issue
        if issue := option_issue(options): raise ValueError(issue[1])
        return build_service_backends(options, separator=separator)

    raise ValueError(f"未知 backend_mode: {mode!r}")


def service_client(config, role):
    """One client per role, with explicit provider-scoped credentials."""
    from yt2zh.backends.omlx_client import OmlxClient
    from yt2zh.backends.lmstudio_client import LMStudioClient
    from yt2zh.backends.cloud_client import MLXServeClient, OpenAIClient, OpenAICompatibleClient, SiliconFlowClient
    profile = config.profile(role)
    if profile is None:
        return None
    if profile.dialect == "managed_mlx_text":
        from yt2zh.managed_text import NativeTextClient
        client = NativeTextClient(config.roles[role], role=role, base_url=profile.base_url, api_key="",
                                  timeout=profile.timeout, normalize_base_url=False)
        client.request_role = role
        client.request_config_hash = config.role_fingerprint(role)
        return client
    if profile.dialect == "managed_mlx_audio":
        from yt2zh.managed_audio import NativeAudioClient
        client = NativeAudioClient(config.roles[role], role=role, base_url=profile.base_url, api_key="",
            timeout=profile.timeout, connect_timeout=profile.connect_timeout,
            audio_timeout=profile.audio_timeout, max_upload_bytes=profile.max_upload_bytes,
            normalize_base_url=False)
        client.request_role = role
        client.request_config_hash = config.role_fingerprint(role)
        return client
    if role == "alignment" and config.alignment.protocol == "managed_mlx":
        from yt2zh.managed_alignment import NativeAlignmentClient
        client = NativeAlignmentClient(config.alignment, base_url=profile.base_url, api_key="",
            timeout=profile.timeout, connect_timeout=profile.connect_timeout,
            audio_timeout=profile.audio_timeout, max_upload_bytes=profile.max_upload_bytes,
            normalize_base_url=False)
        client.request_role = role
        client.request_config_hash = config.alignment_fingerprint()
        return client
    cls = {"omlx": OmlxClient, "lmstudio": LMStudioClient, "mlx_serve": MLXServeClient, "openai": OpenAIClient,
           "openai_compatible": OpenAICompatibleClient, "siliconflow": SiliconFlowClient}[profile.dialect]
    params = dict(base_url=profile.base_url, api_key=profile.credential(), timeout=profile.timeout,
                  connect_timeout=profile.connect_timeout, audio_timeout=profile.audio_timeout,
                  max_upload_bytes=profile.max_upload_bytes)
    if profile.dialect in {"omlx", "lmstudio"}: params["normalize_base_url"] = False
    else: params["allow_insecure_http"] = profile.allow_insecure_http
    client = cls(**params)
    client.request_role = role
    client.request_config_hash = config.alignment_fingerprint() if role == "alignment" else config.role_fingerprint(role)
    return client


def build_service_backends(options, *, separator=None):
    from yt2zh.backends.omlx_asr import OmlxASR
    from yt2zh.backends.omlx_translate import OmlxTranslate
    from yt2zh.backends.omlx_tts import OmlxTTS
    from yt2zh.backends.cloud_client import CloudTTS
    from yt2zh.backends.forced_aligner import KnownTextAligner
    from yt2zh.runtime import _active_bindings
    config = options.services
    bindings = config.roles
    clients = {role: service_client(config, role) for role, binding in _active_bindings(options).items() if binding}
    asr = bindings["asr"]
    translate = bindings["translate"]
    tts = bindings["tts"]
    rewrite = bindings["rewrite"]
    tts_profile = config.profile("tts")
    if "tts" in clients and options.clone_voice and tts_profile.capabilities.voice_clone in {"unsupported", "unknown"}:
        raise ValueError("克隆配音须显式声明参考音频克隆能力；普通TTS不代表支持克隆")
    if "tts" not in clients:
        tts_backend = None
    elif tts_profile.dialect in {"omlx", "managed_mlx_audio"}:
        tts_backend = OmlxTTS(model=tts.model_id, voice=tts.voice or "Cherry", client=clients["tts"],
                              language=tts.language, temperature=tts.temperature)
    else:
        tts_backend = CloudTTS(model=tts.model_id, voice=tts.voice, client=clients["tts"],
                               clone_supported=tts_profile.capabilities.voice_clone in {"declared", "verified"},
                               language=tts.language)
    return Backends(
        asr=OmlxASR(asr.model_id, client=clients["asr"], language=asr.language, prompt=asr.prompt,
                    max_tokens=asr.max_tokens, timestamp_mode=asr.timestamp_mode) if "asr" in clients else None,
        translator=OmlxTranslate(translate.model_id, client=clients["translate"],
                                 temperature=translate.temperature if translate.temperature is not None else 0,
                                 max_tokens=translate.max_tokens, context_output=translate.context_output),
        rewriter=OmlxTranslate(rewrite.model_id, client=clients["rewrite"], rewrite_model=rewrite.model_id,
                               temperature=rewrite.temperature if rewrite.temperature is not None else 0.3,
                               max_tokens=rewrite.max_tokens) if "rewrite" in clients else None,
        tts=tts_backend, separator=separator,
        aligner=(KnownTextAligner(config.alignment.model_id, client=clients["alignment"],
                                  protocol=config.alignment.protocol, resolution_policy=config.alignment.resolution_policy)
                 if "alignment" in clients else None),
    )
