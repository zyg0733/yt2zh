#!/usr/bin/env python3
"""Bounded local validation. Observe a real sidecar or exercise isolated mock jobs.

Observe never creates jobs or changes models; start real workloads in the App.
Mock tests runtime/FFmpeg/SQLite only, not Apple Silicon memory or model quality.
Credentials are read from YT2ZH_TOKEN, never from command-line arguments/reports.
"""
from __future__ import annotations
import argparse
import json
import math
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pipeline"))
from yt2zh import __version__
from yt2zh.capabilities import _NoRedirect
from yt2zh.diagnostics import safe_runtime
from yt2zh.schemas import JobOptions


def positive(value):
    number = float(value)
    if not math.isfinite(number) or not 0 < number <= 86400:
        raise argparse.ArgumentTypeError("expected a finite value in (0, 86400]")
    return number


def bounded_int(value):
    number = int(value)
    if not 1 <= number <= 32: raise argparse.ArgumentTypeError("expected 1..32")
    return number


def write_private(path, value):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False).encode()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".soak-")
    try:
        with os.fdopen(fd, "wb") as stream: stream.write(data)
        os.replace(tmp, path)
    finally:
        try: os.unlink(tmp)
        except FileNotFoundError: pass


def validate_base_url(url):
    p = urllib.parse.urlsplit(url)
    if p.scheme != "http" or p.hostname not in ("127.0.0.1", "localhost", "::1") or p.username or p.password or p.query or p.fragment or p.path not in ("", "/"):
        raise ValueError("observe requires an explicit loopback HTTP sidecar origin")
    _ = p.port  # validates port without performing a request
    return url.rstrip("/")


def observe(args):
    base = validate_base_url(args.base_url or "")
    token = os.environ.get("YT2ZH_TOKEN")
    if not token: raise ValueError("YT2ZH_TOKEN is required; do not pass secrets on the command line")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    samples = []; errors = 0; invariant_failures = 0
    started = time.monotonic(); deadline = started + args.duration
    while time.monotonic() < deadline:
        request = urllib.request.Request(base + "/runtime/status", headers={"X-YT2ZH-Token": token})
        try:
            with opener.open(request, timeout=min(5, max(.05, deadline-time.monotonic()))) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024: raise ValueError("oversize status")
            status = json.loads(raw)
            resources = status.get("resources", {})
            if not all(name in resources for name in ("inference", "media_cpu", "download")):
                raise ValueError("invalid runtime schema")
            for resource in resources.values():
                if not (0 <= resource["active"] <= resource["limit"] and resource["waiting"] >= 0):
                    invariant_failures += 1
            samples.append({"elapsed_seconds": round(time.monotonic()-started, 2), "runtime": safe_runtime(status)})
        except Exception:
            # Never record arbitrary response/error text, URLs or credentials.
            errors += 1
            samples.append({"elapsed_seconds": round(time.monotonic()-started, 2), "error": "probe_failed"})
        time.sleep(min(args.interval, max(0, deadline-time.monotonic())))
    return {"status": "PASS" if samples and errors == 0 and invariant_failures == 0 else "FAIL",
            "scope": "read_only_observation_not_workload_generation", "samples": samples,
            "probe_errors": errors, "invariant_failures": invariant_failures}


def mock(args):
    from yt2zh.server import JobManager
    deadline = time.monotonic() + args.duration
    completed = 0; rounds = 0; samples = []; manager = None
    with tempfile.TemporaryDirectory(prefix="yt2zh-soak-") as temp:
        temp = Path(temp)
        src = temp / "test.wav"
        with wave.open(str(src), "wb") as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(24000)
            wav.writeframes(b"\0\0" * 24000 * 6)
        manager = JobManager(temp / "jobs", token="local-test-only", runtime_limits={"inference": 1, "download": 1, "media_cpu": 1})
        status = "PASS"
        for _ in range(args.rounds):
            batch = [manager.create(str(src), JobOptions(mock=True, output="m4a", priority=("low", "normal", "high")[i % 3])) for i in range(args.jobs)]
            for runner in batch: manager.start(runner, str(src))
            while any(manager.is_active(r.job_id) for r in batch) and time.monotonic() < deadline:
                samples.append(safe_runtime(manager.scheduler.snapshot()))
                time.sleep(.1)
            if any(manager.is_active(r.job_id) for r in batch):
                for runner in batch: runner.cancel()
                for runner in batch: manager.threads[runner.job_id].join(timeout=2)
                status = "FAIL"; break
            if any(r.status.state != "done" for r in batch): status = "FAIL"
            completed += sum(r.status.state == "done" for r in batch)
            rounds += 1
            if status != "PASS" or time.monotonic() >= deadline: break
        runtime = manager.scheduler.snapshot()
        zero_leases = all(v["active"] == v["waiting"] == 0 for v in runtime["resources"].values())
        all_done = rounds == args.rounds and completed == args.rounds * args.jobs
        history = manager.history.summary()
        return {"status": "PASS" if status == "PASS" and zero_leases and all_done else "FAIL",
                "scope": "isolated_mock_runtime_not_real_models", "completed_jobs": completed,
                "completed_rounds": rounds, "history_samples": history["sample_count"],
                "leases_released": zero_leases, "samples": samples, "final_runtime": safe_runtime(runtime)}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--mode", choices=("observe", "mock"), default="observe")
    p.add_argument("--base-url", help="sidecar origin, not oMLX /v1; loopback only")
    p.add_argument("--duration", type=positive, default=60)
    p.add_argument("--interval", type=positive, default=5)
    p.add_argument("--jobs", type=bounded_int, default=2)
    p.add_argument("--rounds", type=bounded_int, default=3)
    p.add_argument("--output", type=Path, default=Path("soak-report.json"))
    args = p.parse_args(argv)
    try:
        result = mock(args) if args.mode == "mock" else observe(args)
    except Exception as exc:
        # Only structural categories are reported, no raw exception text.
        result = {"status": "FAIL", "scope": args.mode, "error": type(exc).__name__}
    result.update(version=__version__, real_mac_acceptance=False if args.mode == "mock" else "manual_review_required")
    write_private(args.output, result)
    print(json.dumps({"status": result["status"], "mode": args.mode}))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__": raise SystemExit(main())
