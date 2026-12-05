"""Local model measurements from actual dispatches. No prompt, path or endpoint."""
from __future__ import annotations

import math

from yt2zh.audio_model import MODEL_IDS as AUDIO_MODELS
from yt2zh.text_model import MODEL_IDS as TEXT_MODELS


def model_identity(value, role):
    if not isinstance(value, dict):
        return None
    model = value.get("model_id")
    allowed = (TEXT_MODELS["translate"], TEXT_MODELS["rewrite"]) if role == "rewrite" else (
        AUDIO_MODELS.get(role) or TEXT_MODELS.get(role),)
    digest = value.get("weights_sha256")
    if (not isinstance(model, str) or model not in allowed or not isinstance(digest, str)
            or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest)):
        return None
    return {"model_id": model, "weights_sha256": digest}


def milliseconds(value):
    if type(value) in (int, float) and 0 <= value <= 7 * 24 * 3600 * 1000 and math.isfinite(value):
        return round(value, 2)
    return None


def text_usage(value):
    if not isinstance(value, dict):
        return {}
    usage = {}
    for key in ("prompt_tokens", "generated_tokens", "cached_tokens"):
        count = value.get(key)
        if type(count) is int and 0 <= count <= 16_777_216:
            usage[key] = count
    if "cached_tokens" in usage and usage["cached_tokens"] > usage.get("prompt_tokens", 0):
        del usage["cached_tokens"]
    first = milliseconds(value.get("first_token_ms"))
    if first is not None:
        usage["first_token_ms"] = first
    peak = value.get("worker_peak_bytes")
    if type(peak) is int and 0 < peak <= 2**50:
        usage["worker_peak_bytes"] = peak
    return usage


def model_totals(attempts):
    """Aggregate all recorded attempts, including retries and actual compact rewrites."""
    groups = {}
    for row in attempts:
        role = row["role"]
        model = model_identity(row.get("native_model"), role)
        if model is None:
            continue
        key = role, model["model_id"], model["weights_sha256"]
        if key not in groups:
            groups[key] = dict(role=role, **model, requests=0, responses=0, failed=0, unresolved=0,
                               measured_requests=0, elapsed_ms=0.0, prompt_tokens=0, generated_tokens=0,
                               cached_tokens=0, first_token_samples=0, first_token_total_ms=0.0)
        total = groups[key]
        total["requests"] += 1
        state = row["state"]
        if state in ("received", "completed"):
            total["responses"] += 1
        if state in ("not_sent", "rejected") or row.get("tts_finish_reason") == "length":
            total["failed"] += 1
        if state in ("prepared", "sent", "unknown"):
            total["unresolved"] += 1
        elapsed = milliseconds(row.get("native_elapsed_ms"))
        if elapsed is not None:
            total["measured_requests"] += 1
            total["elapsed_ms"] += elapsed
        usage = text_usage(row.get("native_usage"))
        for field in ("prompt_tokens", "generated_tokens", "cached_tokens"):
            total[field] += usage.get(field, 0)
        if "first_token_ms" in usage:
            total["first_token_samples"] += 1
            total["first_token_total_ms"] += usage["first_token_ms"]
        if "worker_peak_bytes" in usage:
            total["worker_peak_bytes"] = max(total.get("worker_peak_bytes", 0), usage["worker_peak_bytes"])
    for total in groups.values():
        for field in ("elapsed_ms", "first_token_total_ms"):
            total[field] = round(total[field], 2)
    return list(groups.values())
