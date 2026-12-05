"""Find an installed, role-compatible MLX model without starting an engine."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat


MODEL_NAMES = {
    "asr": "Qwen3-ASR-1.7B-8bit",
    "tts": "Qwen3-TTS-12Hz-1.7B-Base-8bit",
    "alignment": "Qwen3-ForcedAligner-0.6B-8bit",
}


class LinkedSnapshot(ValueError):
    """A Hub checkout is present, but the worker needs ordinary model files."""


def _directory(value):
    if not isinstance(value, str) or not value or len(value) > 4096 or any(ord(c) < 32 for c in value):
        return None
    if value.startswith("~/"):
        value = str(Path.home() / value[2:])
    path = Path(value)
    return path if path.is_absolute() and ".." not in path.parts else None


def _small_file(path, limit):
    try:
        if path.parent.resolve(strict=True) != path.parent:
            return b""
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                return b""
            data = os.read(fd, limit + 1)
            return data if len(data) == info.st_size else b""
        finally:
            os.close(fd)
    except (OSError, RuntimeError):
        return b""


def _settings(path):
    try:
        value = json.loads(_small_file(path, 256 * 1024))
        return value if isinstance(value, dict) else {}
    except (ValueError, RecursionError):
        return {}


def _known_roots(role):
    home = Path.home()
    omlx = _directory(os.getenv("OMLX_BASE_PATH"))
    if omlx is None:
        raw = _small_file(home / "Library/Application Support/oMLX/base-path", 4096)
        try:
            omlx = _directory(raw.decode().strip())
        except UnicodeError:
            pass
    omlx = omlx or home / ".omlx"
    model = _settings(omlx / "settings.json").get("model")
    configured = os.environ.get("OMLX_MODEL_DIR", "").split(",") if os.environ.get("OMLX_MODEL_DIR") else []
    if not configured and isinstance(model, dict):
        configured = model.get("model_dirs") or model.get("model_dir") or []
    if isinstance(configured, str):
        configured = [configured]
    omlx_roots = []
    if isinstance(configured, list):
        omlx_roots = [_directory(item.strip()) for item in configured[:16] if isinstance(item, str)]
    lm = home / ".lmstudio"
    lm_roots = [_directory(_settings(lm / "settings.json").get("downloadsFolder")), lm / "models",
                home / ".cache/lm-studio/models"]
    engines = [("oMLX", [*omlx_roots, omlx / "models"]), ("LM Studio", lm_roots)]
    # Keep the existing default installation first within its role.
    if role == "alignment":
        engines.reverse()
    for origin, roots in engines:
        for root in roots:
            if root is not None:
                yield origin, root
    yield "mlx-serve", home / ".mlx-serve/models"
    yield "yt2zh", home / "Library/Application Support/yt2zh/models"


def candidates(role):
    """Probe exact repository paths and the selected Hub revision, never walk a home directory."""
    if role in {"translate", "rewrite"}:
        family = "Index-Translate-9B" if role == "translate" else "Index-Homura-9B"
        repositories = [("IndexTeam", family + "-oQ4"), ("mlx-community", family + "-MLX-mxfp8"),
                        ("IndexTeam", family)]
    else:
        repositories = [("mlx-community", MODEL_NAMES[role])]
    seen = set()
    for origin, root in _known_roots(role):
        for owner, name in repositories:
            for path in (root / owner / name, root / name):
                if path not in seen:
                    seen.add(path)
                    yield origin, path
    hf_home = _directory(os.getenv("HF_HOME")) or Path.home() / ".cache/huggingface"
    unsloth_home = _directory(os.getenv("UNSLOTH_HOME")) or Path.home() / ".unsloth"
    studio = _directory(os.getenv("UNSLOTH_STUDIO_HOME")) or unsloth_home / "studio"
    hubs = [
        ("Hugging Face", _directory(os.getenv("HF_HUB_CACHE"))),
        ("Hugging Face", hf_home / "hub"),
        ("Hugging Face", Path.home() / ".cache/huggingface/hub"),
        ("Unsloth Studio", studio / "cache/huggingface/hub"),
    ]
    for origin, root in hubs:
        if root is None:
            continue
        for owner, name in repositories:
            repo = root / f"models--{owner}--{name}"
            revision = _small_file(repo / "refs/main", 128).strip()
            if re.fullmatch(rb"[0-9a-f]{40}", revision):
                path = repo / "snapshots" / revision.decode("ascii")
                if path not in seen:
                    seen.add(path)
                    yield origin, path


def installed_candidates(role):
    """List known local packages cheaply. Full role and content validation happens on selection."""
    result = []
    for origin, path in candidates(role):
        try:
            if path.resolve(strict=True) != path or not stat.S_ISREG((path / "config.json").lstat().st_mode):
                continue
            if not any(item.is_file() and not item.is_symlink() for item in
                       (path / "model.safetensors", path / "model.safetensors.index.json")):
                continue
            name = path.parent.parent.name if path.parent.name == "snapshots" else path.name
            if name.startswith("models--"):
                name = name.removeprefix("models--").replace("--", "/")
            result.append({"origin": origin, "name": name, "path": str(path)})
        except (OSError, RuntimeError):
            continue
    return result


def find_installed(role, inspect):
    linked = False
    for origin, path in candidates(role):
        try:
            if path.resolve(strict=True) != path or not path.is_dir():
                continue
            if origin in ("Hugging Face", "Unsloth Studio") and (path / "config.json").is_symlink():
                linked = True
                continue
            result = inspect(path)
            return {**result, "installation_source": origin}
        except (OSError, ValueError, TypeError, RuntimeError):
            continue
    if linked:
        raise LinkedSnapshot("已发现使用文件链接的 Hugging Face 缓存，请选择包含独立模型文件的完整目录。")
    raise FileNotFoundError("未在已知位置找到完整且匹配的本机模型。")
