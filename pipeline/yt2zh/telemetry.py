"""Local timing / ETA. No transcript, source URL, voice path, or credentials.

Stage queue and execution are timed separately using a monotonic clock. Only
successful, uncached executions enter bounded SQLite history. Mock profiles are
isolated. ETA is an estimate of service time, NEVER an estimate of queue time.
"""
from __future__ import annotations

import copy
from contextlib import contextmanager
import hashlib
import json
import math
import os
import platform
import sqlite3
import statistics
import tempfile
import threading
import time
import uuid
import wave
from pathlib import Path
from typing import Callable

from yt2zh.schemas import JobOptions, STAGE_ORDER, utc_now_iso

MIN_SAMPLES = 3
MAX_SAMPLES = 5000


def profile_key(stage: str, options: JobOptions) -> str:
    config = options.model_dump(exclude={"voice_ref_path", "voice_ref_text", "priority"})
    config["custom_voice_reference"] = bool(options.voice_ref_path)
    config["effective_backend"] = "mock" if options.mock or os.environ.get("YT2ZH_MOCK") == "1" else options.backend_mode
    config["effective_endpoint"] = options.omlx_base_url or os.environ.get("OMLX_BASE_URL", "http://localhost:8000/v1")
    config["effective_text_endpoint"] = (options.lmstudio_base_url or os.environ.get("LMSTUDIO_BASE_URL", "http://localhost:1234/v1")) if options.text_backend == "lmstudio" else config["effective_endpoint"]
    config.update(stage=stage, platform=platform.system(), architecture=platform.machine(), policy=2)
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def media_seconds(job_dir: Path) -> float | None:
    try:
        with wave.open(str(job_dir / "01_source.wav"), "rb") as wav:
            value = wav.getnframes() / wav.getframerate()
        return value if value > 0 and math.isfinite(value) else None
    except (OSError, ValueError, wave.Error, EOFError, ZeroDivisionError):
        return None


class CostHistory:
    """Thread/process safe bounded local history; persistence failures degrade ETA only."""
    def __init__(self, path: Path, *, max_samples: int = MAX_SAMPLES):
        self.path = Path(path)
        self.max_samples = max(1, int(max_samples))
        self.last_error: str | None = None
        self._lock = threading.Lock()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with self._connect() as db:
                db.execute("CREATE TABLE IF NOT EXISTS samples (sample_id TEXT PRIMARY KEY, profile TEXT NOT NULL, stage TEXT NOT NULL, media REAL NOT NULL, execution REAL NOT NULL, recorded REAL NOT NULL)")
                db.execute("CREATE INDEX IF NOT EXISTS idx_profile ON samples(profile, recorded)")
            os.chmod(self.path, 0o600)
        except (OSError, sqlite3.Error):
            self.last_error = "history_unavailable"

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=1.0)
        try:
            with db:
                yield db
        finally:
            db.close()

    def record(self, *, sample_id: str, profile: str, stage: str, duration: float | None, execution: float) -> bool:
        if stage not in STAGE_ORDER or duration is None or not all(math.isfinite(v) and v > 0 for v in (duration, execution)):
            return False
        try:
            with self._lock, self._connect() as db:
                db.execute("INSERT OR IGNORE INTO samples VALUES (?, ?, ?, ?, ?, ?)",
                           (sample_id, profile, stage, duration, execution, time.time()))
                db.execute("DELETE FROM samples WHERE sample_id NOT IN (SELECT sample_id FROM samples ORDER BY recorded DESC LIMIT ?)", (self.max_samples,))
            self.last_error = None
            return True
        except sqlite3.Error:
            self.last_error = "history_unavailable"
            return False

    def estimate(self, profile: str, duration: float | None) -> dict:
        result = {"sample_count": 0, "median_seconds": None, "lower_seconds": None,
                  "upper_seconds": None, "confidence": "uncalibrated"}
        if duration is None or duration <= 0 or not math.isfinite(duration):
            return result
        try:
            with self._lock, self._connect() as db:
                # Restrict to broadly comparable lengths and the latest 31 runs.
                rows = db.execute("SELECT media, execution FROM samples WHERE profile=? AND media BETWEEN ? AND ? ORDER BY recorded DESC LIMIT 31",
                                  (profile, duration / 4, duration * 4)).fetchall()
        except sqlite3.Error:
            self.last_error = "history_unavailable"
            return result
        predictions = sorted(execution / media * duration for media, execution in rows if media > 0)
        result["sample_count"] = len(predictions)
        if len(predictions) < MIN_SAMPLES:
            return result
        # Descriptive historical envelope, NOT a statistical confidence interval.
        median = statistics.median(predictions)
        result.update(median_seconds=round(median, 3),
                      lower_seconds=round(min(predictions) * .8, 3),
                      upper_seconds=round(max(predictions) * 1.2, 3),
                      confidence="limited" if len(predictions) < 10 else "historical")
        return result

    def summary(self) -> dict:
        try:
            with self._lock, self._connect() as db:
                count = db.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
            return {"sample_count": count, "max_samples": self.max_samples, "status": "available"}
        except sqlite3.Error:
            return {"sample_count": 0, "max_samples": self.max_samples, "status": "unavailable"}


class JobTelemetry:
    def __init__(self, job_dir: Path, options: JobOptions, history: CostHistory, *,
                 restore: bool = False, clock: Callable[[], float] = time.monotonic):
        self.job_dir, self.options, self.history = Path(job_dir), options, history
        self.path = self.job_dir / "metrics.json"
        self.clock = clock
        self._lock = threading.RLock()
        self._queue_start: float | None = None
        self._run_start: float | None = None
        self.current: str | None = None
        self.persistence_error = False
        self.data = {"schema_version": 1, "attempt_id": "", "stages": {}}
        if restore:
            try:
                loaded = json.loads(self.path.read_text())
                if loaded.get("schema_version") == 1 and isinstance(loaded.get("stages"), dict):
                    self.data = {"schema_version": 1,
                                 "attempt_id": loaded.get("attempt_id") if isinstance(loaded.get("attempt_id"), str) else "",
                                 "stages": loaded["stages"]}
                    for stage, item in list(self.data["stages"].items()):
                        if stage not in STAGE_ORDER or not isinstance(item, dict):
                            del self.data["stages"][stage]
                        else:
                            for key in ("queue_seconds", "execution_seconds"):
                                value = item.get(key, 0)
                                item[key] = value if isinstance(value, (float, int)) and math.isfinite(value) and value >= 0 else 0.0
                            if item.get("state") in ("queued", "running"):
                                item["state"] = "interrupted"
                    self._save()
            except (OSError, ValueError, AttributeError):
                pass  # v0.6 and earlier have no telemetry

    def _save(self):
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix=".metrics-", suffix=".tmp", dir=self.job_dir)
            with os.fdopen(fd, "w") as stream:
                json.dump(self.data, stream, ensure_ascii=False, allow_nan=False)
            os.replace(tmp, self.path)
            self.persistence_error = False
        except (OSError, ValueError):
            self.persistence_error = True
        finally:
            if tmp:
                try: os.unlink(tmp)
                except OSError: pass

    def new_attempt(self):
        with self._lock:
            self.data["attempt_id"] = uuid.uuid4().hex
            self.current = None
            self._queue_start = self._run_start = None
            self._save()

    def invalidate_from(self, stage: str):
        with self._lock:
            for name in STAGE_ORDER[STAGE_ORDER.index(stage):]:
                self.data["stages"].pop(name, None)
            self._save()

    def queued(self, stage: str):
        with self._lock:
            self.current = stage
            self._queue_start, self._run_start = self.clock(), None
            self.data["stages"][stage] = {"state": "queued", "queued_at": utc_now_iso(),
                "queue_seconds": 0.0, "execution_seconds": 0.0,
                "profile": profile_key(stage, self.options), "attempt_id": self.data["attempt_id"]}
            self._save()

    def started(self, stage: str):
        with self._lock:
            now = self.clock()
            item = self.data["stages"][stage]
            item.update(state="running", started_at=utc_now_iso(),
                        queue_seconds=round(max(0, now - self._queue_start), 3) if self._queue_start is not None else 0.0)
            self._queue_start, self._run_start = None, now
            self._save()

    def finish_current(self, state: str):
        with self._lock:
            if self.current is None:
                return
            stage = self.current
            item = self.data["stages"][stage]
            now = self.clock()
            if self._run_start is not None:
                item["execution_seconds"] = round(max(0, now - self._run_start), 6)
            elif self._queue_start is not None:
                item["queue_seconds"] = round(max(0, now - self._queue_start), 6)
            duration = media_seconds(self.job_dir)
            item.update(state=state, finished_at=utc_now_iso(), media_seconds=duration)
            if state == "done":
                self.history.record(sample_id=f"{self.job_dir.name}:{item['attempt_id']}:{stage}",
                                    profile=item["profile"], stage=stage, duration=duration,
                                    execution=item["execution_seconds"])
            self.current = None
            self._queue_start = self._run_start = None
            self._save()

    def snapshot(self, states: dict[str, str], job_state: str) -> dict:
        with self._lock:
            data = copy.deepcopy(self.data)
            if self.current:
                item = data["stages"][self.current]
                now = self.clock()
                if self._run_start is not None:
                    item["execution_seconds"] = round(max(0, now - self._run_start), 3)
                elif self._queue_start is not None:
                    item["queue_seconds"] = round(max(0, now - self._queue_start), 3)
            current = self.current
        duration = media_seconds(self.job_dir)
        estimates, unknown, remaining, lower, upper = {}, [], 0.0, 0.0, 0.0
        overrun = False
        for stage in STAGE_ORDER:
            if states.get(stage) in ("done", "skipped"):
                continue
            if stage == "separate" and not self.options.separate_vocals:
                continue
            estimate = self.history.estimate(profile_key(stage, self.options), duration)
            estimates[stage] = estimate
            if estimate["median_seconds"] is None:
                unknown.append(stage)
                continue
            elapsed = data["stages"].get(stage, {}).get("execution_seconds", 0) if current == stage else 0
            if elapsed >= estimate["upper_seconds"]:
                overrun = True
            remaining += max(0.0, estimate["median_seconds"] - elapsed)
            lower += max(0.0, estimate["lower_seconds"] - elapsed)
            upper += max(0.0, estimate["upper_seconds"] - elapsed)
        # Stage records from cached earlier attempts remain visible, but must
        # not inflate the current attempt's displayed execution/queue totals.
        current_items = [item for item in data["stages"].values() if item.get("attempt_id") == data["attempt_id"]]
        retained_items = [item for item in data["stages"].values() if item.get("attempt_id") != data["attempt_id"]]
        terminal = job_state in ("done", "failed", "canceled")
        awaiting_review = job_state == "awaiting_review"
        calibrated = not unknown and not overrun and not terminal and not awaiting_review
        return {"schema_version": 1, "stages": data["stages"], "media_seconds": duration,
                "queue_seconds": round(sum(i.get("queue_seconds", 0) for i in current_items), 3),
                "execution_seconds": round(sum(i.get("execution_seconds", 0) for i in current_items), 3),
                "retained_execution_seconds": round(sum(i.get("execution_seconds", 0) for i in retained_items), 3),
                "persistence_status": "degraded" if self.persistence_error else "available",
                "history_status": self.history.summary()["status"],
                "eta": {"basis": "successful_similar_local_runs", "queue_included": False,
                        "status": "terminal" if terminal else "awaiting_review" if awaiting_review else "overrun" if overrun else "uncalibrated" if unknown else "estimated",
                        "remaining_seconds": round(remaining, 1) if calibrated else None,
                        "lower_seconds": round(lower, 1) if calibrated else None,
                        "upper_seconds": round(upper, 1) if calibrated else None,
                        "uncalibrated_stages": unknown, "stages": estimates}}
