"""Build local file-verified role bindings for newly configured tasks."""

def native_audio_config(services, role, model_path=None):
    """Only the selected role changes; inspection is read-only, never inference."""
    from yt2zh.managed_audio import inspect_audio
    if role not in {"asr", "tts"}: raise ValueError("原生音频角色须为asr或tts")
    report = inspect_audio(role, model_path)
    if not report.get("available") or report.get("role") != role:
        raise ValueError(report.get("error", "本机音频模型或运行时不可用"))
    value = services.model_dump()
    profile = {"id": "local-audio", "name": "App本机音频", "dialect": "managed_mlx_audio",
        "base_url": "http://127.0.0.1/v1", "deployment": "local", "discovery": "disabled",
        "max_upload_bytes": 100 * 1024 * 1024, "concurrency": 1,
        "capabilities": {"asr": "declared", "tts": "declared", "voice_clone": "declared", "chat": "unsupported"}}
    value["providers"] = [p for p in value["providers"] if p["id"] != "local-audio"] + [profile]
    previous = value["roles"][role]
    if previous.get("voice") is not None:
        raise ValueError("内置Base音色克隆不使用预置音色，请先在配置中显式清除voice")
    if role == "asr" and previous.get("timestamp_mode") == "word":
        raise ValueError("本机Qwen3 ASR不提供独立词时，请显式清除word要求或选择外部ASR")
    previous.update(provider_id="local-audio", model_id=report["model_id"],
        local_model_path=report["model_path"], local_model_sha256=report["model_sha256"],
        voice=None, quantization=None)
    if role == "asr": previous["max_tokens"] = 16384
    else:
        previous["language"] = previous.get("language") or "zh"
        if previous.get("temperature") is None: previous["temperature"] = .3
    return type(services).model_validate(value)


def native_text_config(services, role, model_path=None):
    from yt2zh.managed_text import CAPABILITIES, inspect_text
    report = inspect_text(role, model_path)
    if not report["available"]:
        link = report.get("download_url")
        message = report["error"] + (f" {link}" if link else "")
        raise ValueError(message)
    value = services.model_dump()
    profile = dict(id="local-text", name="App 内置文本", dialect="managed_mlx_text",
                   base_url="http://127.0.0.1/v1", deployment="local", discovery="disabled",
                   concurrency=1, capabilities=CAPABILITIES)
    value["providers"] = [p for p in value["providers"] if p["id"] != profile["id"]] + [profile]
    value["roles"][role].update(provider_id=profile["id"], model_id=report["model_id"],
                                local_model_path=report["model_path"], local_model_sha256=report["model_sha256"],
                                quantization=None, context_output="prompt_json" if role == "translate" else None)
    return type(services).model_validate(value)


def configure_new_native_job(source, options):
    from yt2zh.runtime import _active_bindings
    from yt2zh.task_core import TaskManager
    if source is not None:
        TaskManager._configure_subtitle_input(source, options)
    services = options.services
    for role, binding in _active_bindings(options).items():
        if binding and role in {"asr", "tts"}:
            services = native_audio_config(services, role)
        elif binding and role in {"translate", "rewrite"}:
            services = native_text_config(services, role)
    options.services = services
