"""Privacy-first diagnostic ZIP, constructed from an allowlist, never a directory walk.

No raw job.json/logs/media/transcripts, no source URLs, paths, model names, API
keys or environment. Unknown fields in future versions remain excluded.
"""
from __future__ import annotations

import io
import json
import math
import platform
import zipfile
from typing import Iterable

from yt2zh import __version__
from yt2zh.schemas import STAGE_ORDER, utc_now_iso

SAFE_ERROR_CODES = frozenset({"DOWNLOAD_FAILED", "ASR_FAILED", "TRANSLATE_FAILED", "TTS_FAILED", "ALIGN_FAILED", "MUX_FAILED", "SEPARATE_FAILED", "PIPELINE_ERROR", "INTERNAL_ERROR", "JOB_INTERRUPTED", "CONFIG_UNSUPPORTED", "RUNTIME_PREFLIGHT_FAILED", "RUNTIME_MEMORY_BUDGET_EXCEEDED", "ARTIFACT_MISSING", "CANCELED"})
SAFE_ERROR_CODES = SAFE_ERROR_CODES | {
    "ASR_TIMING_EVIDENCE_INSUFFICIENT", "SOURCE_AUDIO_TAIL_INVALID",
    "TRANSCRIPTION_RECOVERY_UNAVAILABLE", "TRANSCRIPTION_DIAGNOSTIC_STALE", "ASR_RECOVERY_INVALID",
    "ASR_OUTPUT_INCOMPLETE", "SOURCE_AUDIO_HEAD_INVALID", "VOICE_REFERENCE_REQUIRED",
}

STATES = {"queued", "running", "paused", "pending", "skipped", "done", "failed", "canceled", "interrupted"}


def _number(value):
    return value if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) else None


def safe_audio_event(event):
    """Bounded execution facts only; never model text, paths or credentials."""
    if not isinstance(event, dict): return {}
    value = {key: item for key, item in event.items() if key in {"event", "code", "error_type"}
             and isinstance(item, str) and item.isascii() and item.replace('_', '').isalnum() and len(item) <= 64}
    if event.get("event") == "audio_execution_finished":
        if event.get("role") in {"asr", "tts"}: value["role"] = event["role"]
        if event.get("outcome") in {"complete", "output_limit", "incomplete", "failed"}:
            value["outcome"] = event["outcome"]
        limits = {"elapsed_ms": 7 * 24 * 3600 * 1000, "generation_tokens": 65536,
                  "output_frames": 24000 * 600, "output_rate": 192000}
        for key, limit in limits.items():
            item = event.get(key)
            if type(item) is int and 0 <= item <= limit: value[key] = item
    return value


def safe_runtime(runtime: dict) -> dict:
    memory = runtime.get("memory", {})
    return {
        "resources": {name: {key: _number(runtime.get("resources", {}).get(name, {}).get(key))
                              for key in ("active", "limit", "waiting")}
                      for name in ("inference", "media_cpu", "download")},
        "memory": {key: _number(memory.get(key)) for key in ("total_gb", "available_gb", "admissible_gb", "reserved_active_gb", "reserve_gb", "max_fraction")},
        "pressure_basis": "available_ratio_heuristic",
        "pressure": memory.get("pressure") if memory.get("pressure") in ("normal", "warning", "critical", "unknown") else "unknown",
        "model_residency": "omitted_for_privacy",
        "sse_dropped_events": _number(runtime.get("sse_dropped_events")),
        "alignment_worker": [{"state": row.get("state") if row.get("state") in {"running", "stopped"} else "unknown",
            "exit_code": _number(row.get("exit_code")),
            "error_code": row.get("error_code") if row.get("error_code") in {"ALIGNMENT_START_FAILED", "ALIGNMENT_MODEL_CHANGED", "ALIGNMENT_RUNTIME_MISSING", "ALIGNMENT_RUNTIME_INVALID"} else None,
            "events": [{key: value for key, value in event.items() if key in {"event", "code", "error_type"}
                        and isinstance(value, str) and value.isascii() and value.replace('_', '').isalnum() and len(value) <= 64}
                       for event in row.get("events", [])[:16] if isinstance(event, dict)]}
            for row in runtime.get("alignment_worker", [])[:8] if isinstance(row, dict)],
        "audio_workers": [{"role": row.get("role") if row.get("role") in {"asr", "tts"} else "unknown",
            "state": row.get("state") if row.get("state") in {"running", "stopped"} else "unknown",
            "exit_code": _number(row.get("exit_code")),
            "error_code": row.get("error_code") if row.get("error_code") in {"AUDIO_START_FAILED", "AUDIO_MODEL_CHANGED", "AUDIO_BUSY"} else None,
            "events": [safe_audio_event(event) for event in row.get("events", [])[:16] if isinstance(event, dict)]}
            for row in runtime.get("audio_workers", [])[:2] if isinstance(row, dict)],
    }


def safe_job(status: dict, metrics: dict) -> dict:
    error = status.get("error") or {}
    code = error.get("code", "")
    timing = metrics.get("stages") or {}
    return {
        "state": status.get("state") if status.get("state") in STATES else "unknown",
        "stages": {stage: value if value in STATES else "unknown" for stage, value in status.get("stages", {}).items() if stage in STAGE_ORDER},
        "error_code": code if isinstance(code, str) and code in SAFE_ERROR_CODES else ("OTHER" if code else None),
        "timings": {stage: {"queue_seconds": _number(item.get("queue_seconds")),
                            "execution_seconds": _number(item.get("execution_seconds"))}
                    for stage, item in timing.items() if stage in STAGE_ORDER and isinstance(item, dict)},
        "media_seconds": _number(metrics.get("media_seconds")),
        "eta_status": metrics.get("eta", {}).get("status") if metrics.get("eta", {}).get("status") in ("estimated", "uncalibrated", "overrun", "terminal") else "unknown",
    }


def build_bundle(runtime: dict, jobs: Iterable[tuple[dict, dict]], *, max_jobs: int = 100) -> bytes:
    files = {"runtime.json": safe_runtime(runtime)}
    count = 0
    for count, (status, metrics) in enumerate(jobs, 1):
        if count > max_jobs:
            count = max_jobs
            break
        files[f"jobs/job-{count:03d}.json"] = safe_job(status, metrics)
    files["manifest.json"] = {"schema_version": 1, "app_version": __version__, "created_at": utc_now_iso(),
        "platform": platform.system(), "architecture": platform.machine(), "job_count": count,
        "max_jobs": max_jobs, "privacy": "allowlist_only", "uploaded": False,
        "excluded": ["source_urls", "titles", "paths", "model_ids", "credentials", "environment", "logs", "media", "transcripts", "translation", "raw_job_json", "history_database"]}
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in files.items():
            archive.writestr(name, json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False))
        archive.writestr("README.txt", "yt2zh local diagnostics. No upload was performed.\nReview the archive before sharing. Logs and source content are intentionally excluded.\nMemory pressure is an available-memory-ratio heuristic, not an OS pressure measurement.\n")
    return output.getvalue()
