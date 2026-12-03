"""Read-only inspection of explicitly installed alignment weights (stdlib only).

No repository identifiers are resolved and no hub client is imported. The digest
binds tokenizer/configuration and every referenced weight, not a mutable directory
name. Inspection never loads a model or starts the managed service.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import stat
import threading

from yt2zh.model_discovery import find_installed

MODEL_ID = "qwen3-forcedaligner-0.6b"
_CACHE: dict[tuple, dict] = {}
_LOCK = threading.Lock()
_CONFIG_NAMES = {"config.json", "tokenizer.json", "tokenizer_config.json", "vocab.json",
                 "merges.txt", "special_tokens_map.json", "preprocessor_config.json",
                 "processor_config.json", "generation_config.json", "model.safetensors.index.json", "chat_template.json", "chat_template.jinja"}


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read(path: Path, *, limit: int, content=False):
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= limit:
        raise ValueError("对齐模型包含链接、空文件或超限文件，请检查已下载目录")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if _stamp(os.fstat(descriptor)) != _stamp(before):
            raise ValueError("对齐模型在检查时发生变化")
        digest, pieces, total = hashlib.sha256(), [], 0
        while chunk := os.read(descriptor, 1024 * 1024):
            total += len(chunk)
            if total > limit: raise ValueError("对齐模型文件超过检查上限")
            digest.update(chunk)
            if content: pieces.append(chunk)
        if total != before.st_size or _stamp(os.fstat(descriptor)) != _stamp(before) or _stamp(path.lstat()) != _stamp(before):
            raise ValueError("对齐模型在检查时发生变化")
        return {"name": path.name, "size": total, "sha256": digest.hexdigest()}, b"".join(pieces)
    finally:
        os.close(descriptor)


def _object(path):
    _, raw = _read(path, limit=32 * 1024 * 1024, content=True)
    value = json.loads(raw)
    if not isinstance(value, dict): raise ValueError("对齐模型配置格式无效")
    return value


def inspect_model(model_path: str | Path | None = None) -> dict:
    if not model_path:
        return find_installed("alignment", inspect_model)
    path = Path(model_path)
    if not path.is_absolute() or ".." in path.parts or "\0" in str(path):
        raise ValueError("请选择已下载对齐模型的绝对目录")
    root_info = path.lstat()
    if not stat.S_ISDIR(root_info.st_mode): raise ValueError("对齐模型目录不存在或是链接")
    path = path.resolve(strict=True)
    config = _object(path / "config.json")
    thinker = config.get("thinker_config") or {}
    if not isinstance(thinker, dict): raise ValueError("对齐模型配置格式无效")
    if config.get("model_type") != "qwen3_forced_aligner" and thinker.get("model_type") != "qwen3_forced_aligner":
        raise ValueError("所选目录不是 Qwen3 ForcedAligner 模型")
    quantum = config.get("timestamp_segment_time", thinker.get("timestamp_segment_time", 80))
    if type(quantum) not in (int, float) or not math.isfinite(quantum) or not 0 < quantum <= 1000:
        raise ValueError("对齐模型时间网格配置无效")
    for name in ("tokenizer_config.json", "preprocessor_config.json"):
        if not (path / name).exists():
            raise ValueError("对齐模型缺少完整词表或音频处理配置")
    if not (path / "tokenizer.json").exists() and not ((path / "vocab.json").exists() and (path / "merges.txt").exists()):
        raise ValueError("对齐模型缺少完整词表")
    names = {name for name in _CONFIG_NAMES if (path / name).exists() or (path / name).is_symlink()}
    index_path = path / "model.safetensors.index.json"
    if index_path.exists():
        weights = _object(index_path).get("weight_map")
        if not isinstance(weights, dict) or not weights:
            raise ValueError("对齐模型权重索引为空或无效")
        shards = set(weights.values())
        if any(not isinstance(name, str) or Path(name).name != name or not name.endswith(".safetensors") for name in shards):
            raise ValueError("对齐模型权重索引包含目录外文件")
    else:
        shards = {"model.safetensors"}
    names.update(shards)
    if not 1 <= len(shards) <= 32 or len(names) > 64:
        raise ValueError("对齐模型文件数量超过安全上限")
    stamps = tuple((name, _stamp((path / name).lstat())) for name in sorted(names))
    key = (str(path), _stamp(path.stat()), stamps)
    with _LOCK:
        cached = _CACHE.get(key)
        if cached is not None: return json.loads(json.dumps(cached))
    files = [_read(path / name, limit=8 * 1024**3 if name in shards else 32 * 1024**2)[0] for name in sorted(names)]
    if (tuple((name, _stamp((path / name).lstat())) for name in sorted(names)) != stamps
            or _stamp(path.stat()) != key[1]):
        raise ValueError("对齐模型在检查时发生变化")
    digest = hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    result = {"model_path": str(path), "model_id": MODEL_ID, "model_sha256": digest, "files": files, "timestamp_quantum_ms": quantum}
    with _LOCK:
        if len(_CACHE) >= 8: _CACHE.clear()
        _CACHE[key] = result
    return json.loads(json.dumps(result))


def verify_model(model_path: str | Path, expected_sha256: str) -> dict:
    result = inspect_model(model_path)
    if result["model_sha256"] != expected_sha256:
        raise ValueError("已下载对齐模型发生变化，请重新检查模型目录后创建任务")
    return result
