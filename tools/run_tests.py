#!/usr/bin/env python3
"""Explicit-scope pytest isolation with real exit codes and JUnit evidence; no network bootstrap."""
from __future__ import annotations
import argparse
import importlib.metadata
import json
import os
import platform
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def selected_files(requested: list[str] | None) -> list[Path]:
    """Select explicit test files without silently expanding to the full suite."""
    directory = (ROOT / "pipeline/tests").resolve()
    if requested is None:
        return sorted(directory.glob("test_*.py"))
    files = []
    for raw in requested:
        path = Path(raw)
        if not path.is_absolute():
            path = (directory if path.parent == Path(".") else ROOT) / path
        path = path.resolve()
        if (path.parent != directory or not path.name.startswith("test_")
                or path.suffix != ".py" or not path.is_file()):
            raise ValueError("--file must name an existing test_*.py directly in pipeline/tests: " + raw)
        if path not in files:
            files.append(path)
    if not files:
        raise ValueError("at least one test file is required")
    return files


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "tests_evidence/local")
    parser.add_argument("--file-timeout", type=int, default=90)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--file", action="append", help="Run only this pipeline/tests file; repeat to select several (duplicates run once)")
    scope.add_argument("--full", action="store_true", help="Run the complete Python suite explicitly, for final frozen-source verification")
    args = parser.parse_args(argv)
    if args.file_timeout < 1: parser.error("timeout must be positive")
    try:
        files = selected_files(args.file)
    except ValueError as error:
        parser.error(str(error))
    output = args.output.resolve()
    if output.exists(): parser.error("evidence output exists; select a fresh directory")
    output.mkdir(parents=True)
    env = dict(os.environ, PYTHONPATH=str(ROOT / "pipeline"), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    results = []; totals = dict(tests=0, failures=0, errors=0, skipped=0)
    for file in files:
        start = time.monotonic(); xml = output / (file.stem + ".xml")
        if xml.exists(): xml.unlink()  # never count stale JUnit after a timeout
        with (output / (file.stem + ".log")).open("w") as log:
            proc = subprocess.Popen([sys.executable, "-m", "pytest", str(file), "-q", "--junitxml=" + str(xml)],
                cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=(os.name == "posix"))
            try: code = proc.wait(timeout=args.file_timeout)
            except subprocess.TimeoutExpired:
                if os.name == "posix": os.killpg(proc.pid, signal.SIGKILL)
                else: proc.kill()
                proc.wait(); code = 124
        results.append({"file": file.name, "exit_code": code, "seconds": round(time.monotonic()-start, 3)})
        print(f"{file.name}: exit={code}", flush=True)
        (output / "progress.json").write_text(json.dumps(results, indent=2))
        if xml.exists():
            for suite in ET.parse(xml).getroot().iter("testsuite"):
                for key in totals: totals[key] += int(suite.get(key, "0"))
        elif code == 0:
            results[-1]["exit_code"] = 3  # missing evidence is not PASS
    ok = bool(results) and all(row["exit_code"] == 0 for row in results)
    versions = {}
    for name in ("pytest", "pydantic", "fastapi", "starlette", "uvicorn", "httpx", "numpy"):
        try: versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError: versions[name] = "not_installed"
    status = "FAIL" if not ok else "PASS_WITH_SKIPS" if totals["skipped"] else "PASS"
    if ok and args.file is not None:
        status = "PASS_SELECTED_TESTS_WITH_SKIPS" if totals["skipped"] else "PASS_SELECTED_TESTS"
    summary = {"ok": ok, "status": status,
               "scope": "full_python_suite" if args.file is None else "selected_python_files",
               "selection": [file.name for file in files],
               "totals": totals, "results": results, "environment": {"python": platform.python_version(),
               "system": platform.system(), "architecture": platform.machine(), "packages": versions}}
    (output / "result.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps({"status": summary["status"], "totals": totals}))
    return 0 if ok else 1


if __name__ == "__main__": raise SystemExit(main())
