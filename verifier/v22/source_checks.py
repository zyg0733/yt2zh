#!/usr/bin/env python3
"""R7-05B source checks. Explicit --full/--quick required; neither implies a native build."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import compiler_cache_retention as compiler_cache

VERSION = "0.7.0"
EXPECTED_TESTS = 4747


@compiler_cache.managed_entry
def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    scope = p.add_mutually_exclusive_group(required=True)
    scope.add_argument("--full", action="store_true", help="Run source checks and the complete Python suite explicitly")
    scope.add_argument("--quick", action="store_true", help="Broad source checks, including collection; excludes Python behavior")
    p.add_argument("--defer-python-inventory", action="store_true",
                   help="Internal full-gate orchestration: defer collection to executed Python totals (requires --quick)")
    p.add_argument("--output", type=Path, default=ROOT / "tests_evidence/verification")
    args = p.parse_args(argv)
    if args.defer_python_inventory and not args.quick:
        p.error("--defer-python-inventory requires --quick and an enclosing full Python gate")
    out = args.output.resolve()
    if out.exists():
        print("FAIL: evidence output exists; select a fresh directory")
        return 1
    # Reserve before creating evidence or launching collection/compileall.
    swift = shutil.which("swiftc")
    cache_session = (compiler_cache.Session(ROOT, out, "swift", compiler=swift,
                      context=platform.machine()+"-host-contract-and-macos15.0-app") if swift else None)
    out.mkdir(parents=True)
    env = dict(os.environ, PYTHONPATH=str(ROOT / "pipeline"), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    checks = []
    def check(name, good, detail="", status=None):
        row = {"name": name, "status": status or ("PASS" if good else "FAIL"), "detail": detail}
        checks.append(row); print(f'{row["status"]} {name}: {detail}', flush=True)
    def command(name, cmd, timeout=60):
        try:
            if cache_session is not None: cache_session.checkpoint()
            r = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout,
                               pass_fds=cache_session.pass_fds if cache_session else ())
            if cache_session is not None and r.returncode < 0: cache_session.uncertain = True
            text = r.stdout + r.stderr
            (out / (name + ".log")).write_text(text)
            check(name, r.returncode == 0, f"exit={r.returncode}")
            return r.returncode, text
        except (OSError, subprocess.TimeoutExpired) as exc:
            if cache_session is not None and isinstance(exc, subprocess.TimeoutExpired): cache_session.uncertain = True
            check(name, False, type(exc).__name__); return 124, ""
    for rel, expected in [("pipeline/pyproject.toml", f'version = "{VERSION}"'), ("pipeline/yt2zh/__init__.py", f'__version__ = "{VERSION}"'), ("app/project.yml", f'MARKETING_VERSION: "{VERSION}"')]:
        check("version:" + rel, expected in (ROOT / rel).read_text())
    for rel in ("AGENTS.md", "TODO.md", "docs/API_CONTRACT_V9.md", "docs/iterations/R6_PLAN.md", "docs/MAC_ACCEPTANCE_R6.md", "docs/TEST_EVIDENCE_R6.md", "CURRENT_STATE.md", "docs/r7/23_CLOSEOUT_PLAN.md", "docs/r7/24_RUNTIME_BUILD.md", "docs/r7/25_NATIVE_DEV_AND_TESTS.md", "docs/r7/26_CLOSEOUT_REVIEW.md", "docs/r7/27_FIRST_RELEASE_AUDIT.md", "docs/r7/28_TEST_EVIDENCE.md", "docs/r7/57_TEST_SELECTION.md"):
        check("document:"+rel, (ROOT / rel).is_file())
    manifest = ROOT / "SOURCE_MANIFEST.sha256"
    if manifest.exists():
        bad = []
        for line in manifest.read_text().splitlines():
            digest, name = line.split("  ", 1)
            path = ROOT / name
            if path.resolve().is_relative_to(ROOT) and path.is_file():
                if hashlib.sha256(path.read_bytes()).hexdigest() != digest: bad.append(name)
            else: bad.append(name)
        check("source_manifest", not bad, f"mismatches={len(bad)}")
    else:
        check("source_manifest", False, "missing release manifest")
    if args.defer_python_inventory or not args.quick:
        owner = "the enclosing full Python execution" if args.defer_python_inventory else "this run's full Python execution"
        check("inventory", True, "deferred to " + owner + " totals", "DEFERRED")
    else:
        code, text = command("collection", [sys.executable, "-m", "pytest", "--collect-only", "-q", "pipeline/tests"])
        check("inventory", code == 0 and f"{EXPECTED_TESTS} tests collected" in text, str(EXPECTED_TESTS))
    command("python_compile", [sys.executable, "-m", "compileall", "-q", "pipeline/yt2zh", "tools", "verifier/v22"])
    if swift:
        if sys.platform == "darwin":
            check("swift_parse", True, "covered by this run's full application typecheck", "NOT_RUN")
        else:
            command("swift_parse", [swift, "-frontend", "-parse"] + [str(f) for f in sorted((ROOT / "app/yt2zh").rglob("*.swift"))])
        command("swift_contract_typecheck", [swift, "-typecheck", "-swift-version", "6", "-module-cache-path", str(cache_session.module_cache)] +
                [str(f) for folder in ("Core", "Models") for f in sorted((ROOT / "app/yt2zh" / folder).glob("*.swift"))])
        command("native_test_syntax", [swift, "-frontend", "-parse"] + [str(f) for f in sorted((ROOT / "app/UITests").glob("*.swift"))])
        if sys.platform == "darwin":
            # Typecheck current application sources at the minimum deployment
            # target. This does not build/link an Xcode target or execute UI.
            command("swift_app_typecheck", [swift, "-disable-sandbox", "-typecheck", "-swift-version", "6", "-D", "DEBUG",
                "-target", platform.machine() + "-apple-macos15.0",
                "-module-cache-path", str(cache_session.module_cache)] +
                [str(f) for f in sorted((ROOT / "app/yt2zh").rglob("*.swift"))], timeout=120)
        cache_report = cache_session.finish(success=not any(row["status"] == "FAIL" for row in checks))
        check("compiler_cache_retention", cache_report["status"] != "REVIEW_REQUIRED", json.dumps(cache_report))
        cache_session = None
    else: check("swift_checks", False, "compiler not available", "SKIP")
    for file in sorted((ROOT / "app/scripts").glob("*.sh")) + sorted((ROOT / "tools").glob("*.sh")):
        command("shell_"+file.stem, ["bash", "-n", str(file)])
    if not args.quick:
        command("pytest", [sys.executable, "tools/run_tests.py", "--full", "--output", str(out / "pytest")], timeout=1800)
        result = out / "pytest/result.json"
        if result.exists():
            result = json.loads(result.read_text())
            check("pytest_counts", result.get("status") == "PASS" and result["totals"]["tests"] == EXPECTED_TESTS, str(result.get("totals")))
        else: check("pytest_counts", False, "no result.json")
    failed = any(c["status"] == "FAIL" for c in checks)
    skipped = any(c["status"] == "SKIP" for c in checks)
    status = "FAIL" if failed else "PARTIAL" if skipped else "PASS"
    summary = {"version": VERSION, "mode": "quick_no_pytest" if args.quick else "full", "status": status,
               "checks": checks, "native_build": "NOT_RUN", "real_omlx": "NOT_RUN", "mac_sleep_wake": "NOT_RUN"}
    (out / "result.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False))
    print(f"RESULT: {status}; native build / real oMLX / mac sleep-wake are separate gates.")
    return 1 if failed else 2 if skipped else 0


if __name__ == "__main__": raise SystemExit(main())
