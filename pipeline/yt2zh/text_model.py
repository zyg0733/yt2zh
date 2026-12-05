"""Validate offline Index text weights, tokenizer and templates before binding a role."""
from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import threading

from yt2zh.audio_model import _object, _read, _stamp, _weights
from yt2zh.model_discovery import find_installed

MODEL_IDS = {"translate": "index-translate-9b", "rewrite": "index-homura-9b"}
_FILE_NAMES = ("config.json", "tokenizer.json", "tokenizer_config.json", "generation_config.json",
               "merges.txt", "vocab.json", "special_tokens_map.json", "added_tokens.json",
               "chat_template.jinja", "chat_template.json", "model.safetensors.index.json")
_CACHE = {}
_LOCK = threading.Lock()


def inspect_model(model_path=None, *, role):
    if role not in MODEL_IDS:
        raise ValueError("本机文本只接受主译和时长改写角色")
    if not model_path:
        return find_installed(role, lambda path: inspect_model(path, role=role))
    folder = Path(model_path)
    if sys.platform == "darwin" and folder.parts[:2] in (("/", "var"), ("/", "tmp")):
        # Foundation may return /var/folders or /tmp from NSOpenPanel. Accept
        # only Apple's direct top-level link, then check the remaining path.
        alias = Path("/") / folder.parts[1]
        canonical = Path("/private") / folder.parts[1]
        if (alias.is_symlink() and os.readlink(alias) in (str(canonical), str(canonical.relative_to("/")))
                and alias.resolve(strict=True) == canonical):
            folder = canonical.joinpath(*folder.parts[2:])
    if (not folder.is_absolute() or ".." in folder.parts or folder.resolve(strict=True) != folder
            or not stat.S_ISDIR(folder.lstat().st_mode)):
        raise ValueError("请选择包含完整文本权重的绝对目录")
    config = _object(folder / "config.json")
    family = MODEL_IDS[role]
    repository = folder.parent.parent.name if folder.parent.name == "snapshots" else folder.name
    if family not in (repository + "/" + str(config.get("_name_or_path", ""))).casefold():
        raise ValueError("模型目录或配置须标明所选角色的 Index 模型名称")
    architectures = {"translate": ("qwen3_5", "Qwen3_5ForConditionalGeneration"),
                     "rewrite": ("qwen3_5_text", "Qwen3_5ForCausalLM")}
    model_type, architecture = architectures[role]
    if config.get("model_type") != model_type or architecture not in (config.get("architectures") or []):
        raise ValueError("模型架构与所选 Index 文本角色不匹配")
    tokens = _object(folder / "tokenizer_config.json")
    if not tokens.get("chat_template") and not (folder / "chat_template.jinja").is_file():
        raise ValueError("文本模型缺少聊天模板")
    if not (folder / "tokenizer.json").is_file() and not all((folder / n).is_file() for n in ("vocab.json", "merges.txt")):
        raise ValueError("文本模型缺少完整词表")
    # Include every local input consumed by the pinned tokenizer and model.
    # A side-loaded alternative template would otherwise escape the identity.
    if any((folder / name).exists() or (folder / name).is_symlink()
           for name in ("chat_templates", "adapter_config.json", "tokenizer.model")):
        raise ValueError("此模型包含不受支持的附加模板、适配器或词表")
    names = sorted({p.name for p in folder.glob("*.safetensors")} |
                   {n for n in _FILE_NAMES if (folder / n).exists() or (folder / n).is_symlink()})
    if len(names) > 64:
        raise ValueError("文本模型文件过多")
    def stamps():
        return (_stamp(folder.stat()), tuple((n, _stamp((folder / n).lstat())) for n in names))
    original = stamps()
    key = (role, str(folder), original)
    with _LOCK:
        if key in _CACHE:
            return copy.deepcopy(_CACHE[key])
    weights, tensors = _weights(folder)
    if any(not name.startswith("model") for name in weights):
        raise ValueError("模型权重文件名与内置加载器不匹配")
    if (not any(k.endswith("embed_tokens.weight") for k in tensors)
            or not any(".layers.0." in k for k in tensors)):
        raise ValueError("文本模型缺少词嵌入或解码器权重")
    def measure(name):
        info, _ = _read(folder / name, 16 * 1024**3 if name in weights else 64 * 1024**2)
        return {"name": name, **info}

    for name in names:
        if name.endswith(".json") and name != "tokenizer.json":
            _object(folder / name)
    # At most two read buffers. Each file keeps the same full digest and
    # descriptor/path identity checks, and map retains the original name order.
    if len(weights) > 1:
        with ThreadPoolExecutor(max_workers=2) as pool:
            files = list(pool.map(measure, names))
    else:
        files = [measure(name) for name in names]
    if original != stamps():
        raise ValueError("文本模型在检查时变化，请重新检查")
    sha = hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    result = dict(role=role, model_path=str(folder), model_id=family, model_sha256=sha, files=files)
    with _LOCK:
        if len(_CACHE) >= 8:
            _CACHE.clear()
        _CACHE[key] = result
    return copy.deepcopy(result)


def verify_model(model_path, expected_sha256, *, role):
    result = inspect_model(model_path, role=role)
    if result["model_sha256"] != expected_sha256:
        raise ValueError("文本模型文件已变化，请重新检查所选目录")
    return result
