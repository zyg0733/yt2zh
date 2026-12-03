#!/usr/bin/env python3
"""Execute production Swift request/draft behavior with isolated dependencies.

This compiles Foundation/Combine ViewModels and a transport-only mock, then
separately compiles the real SidecarClient against an ephemeral URLProtocol.
It neither launches the application nor runs Xcode/UI development gates.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import time

import native_development
import compiler_cache_retention as compiler_cache

ROOT = Path(__file__).resolve().parents[1]
MODE_NAMES = ("vm", "reference_client", "client", "services", "private_credentials",
              "client_redirect", "job_options", "dual_services", "sidecar_pipes")


@compiler_cache.managed_entry
def run(output: Path, requested_modes: list[str] | None = None, *, full: bool = False) -> tuple[dict, int]:
    if (requested_modes is None and not full) or (requested_modes is not None and full):
        raise ValueError("select explicit request behavior modes or full=True, never both")
    if requested_modes is not None and (not requested_modes or any(mode not in MODE_NAMES for mode in requested_modes)):
        raise ValueError("select one or more known request behavior modes: " + ", ".join(MODE_NAMES))
    selected = list(MODE_NAMES) if requested_modes is None else [mode for mode in MODE_NAMES if mode in requested_modes]
    if not output.is_absolute() or output.exists():
        raise ValueError("a new absolute evidence directory is required")
    output.mkdir(parents=True)
    identity = native_development.current_identity(ROOT)
    result = {
        "schema": 1,
        "scope": "Foundation_Combine_request_behavior_NOT_Xcode_or_UI",
        "coverage": "full" if requested_modes is None else "selected",
        "selection": selected,
        "source_identity": identity,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "platform": platform.system() + " " + platform.machine(),
        "tests": 0,
        "steps": [],
    }

    cache_session = None

    def finish(status: str, code: int) -> tuple[dict, int]:
        if cache_session is not None:
            try:
                result["compiler_cache"] = cache_session.finish(success=code == 0)
                if result["compiler_cache"]["status"] == "REVIEW_REQUIRED":
                    result["behavior_status"] = status
                    status, code = "FAIL", 1
                    result["reason"] = "compiler cache retention requires review"
            except (OSError, ValueError, KeyError) as error:
                status, code = "FAIL", 1
                result["compiler_cache"] = {"status": "REVIEW_REQUIRED", "reason": str(error)}
        result["status"] = status
        result["finished_at"] = datetime.now(timezone.utc).isoformat()
        (output / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        return result, code

    swift = shutil.which("swiftc")
    if platform.system() != "Darwin" or not swift:
        result["reason"] = "requires macOS Foundation/Combine and an installed Swift compiler"
        return finish("NOT_RUN", 2)

    def execute(name: str, command: list[str], environment: dict | None = None, *, timeout: int = 60) -> tuple[int, str]:
        start = time.monotonic()
        log = output / (name + ".log")
        try:
            if cache_session is not None: cache_session.checkpoint()
            process = subprocess.run(command, cwd=ROOT, env=environment, stdout=subprocess.PIPE,
                                     pass_fds=cache_session.pass_fds if cache_session else (),
                                     stderr=subprocess.STDOUT, text=True, timeout=timeout)
            code, text = process.returncode, process.stdout
            if cache_session is not None and code < 0: cache_session.uncertain = True
        except subprocess.TimeoutExpired as error:
            if cache_session is not None: cache_session.uncertain = True
            code = 124
            raw = error.stdout or b""
            text = raw.decode(errors="replace") if isinstance(raw, bytes) else raw
            text += f"\nrequest check command timed out after {timeout}s\n"
        log.write_text(text)
        result["steps"].append({"name": name, "command": command, "exit_code": code,
                                "seconds": round(time.monotonic() - start, 3), "log": log.name})
        if cache_session is not None: cache_session.checkpoint()
        return code, text

    try:
        code, _ = execute("toolchain", [swift, "--version"])
        if code:
            return finish("FAIL", 1)
        scratch = output / "scratch"
        scratch.mkdir()
        cache_session = compiler_cache.Session(ROOT, output, "swift", compiler=swift, context=platform.machine()+"-apple-macos15.0-request")
        module_cache = cache_session.module_cache
        common = [swift, "-swift-version", "6", "-module-cache-path", str(module_cache)]
        # Explicit minimum system version matches the application; no user bin
        # or package installation is used to make the test compile.
        if platform.machine() in ("arm64", "x86_64"):
            common += ["-target", platform.machine() + "-apple-macos15.0"]
        sources = [str(path) for folder in ("Core", "Models")
                   for path in sorted((ROOT / "app/yt2zh" / folder).glob("*.swift"))]
        harness = str(ROOT / "tools/request_lifecycle_checks.swift")
        modes = (
            ("vm", 144, [str(ROOT / "app/yt2zh/ViewModels/JobViewModel.swift"),
                        str(ROOT / "app/yt2zh/ViewModels/StorageLibraryModel.swift"),
                        str(ROOT / "app/yt2zh/ViewModels/ReviewWorkspaceModel.swift"),
                        str(ROOT / "app/yt2zh/ViewModels/SourceReviewWorkspaceModel.swift"),
                        str(ROOT / "app/yt2zh/ViewModels/ReferenceSettingsModel.swift"),
                        str(ROOT / "app/yt2zh/Services/VoiceReferenceModel.swift"),
                        str(ROOT / "app/yt2zh/Services/ReferencePreviewFiles.swift"),
                        str(ROOT / "app/yt2zh/Services/MediaInspectionModel.swift")], []),
            ("reference_client", 32, [str(ROOT / "app/yt2zh/Services/SidecarClient.swift")], []),
            ("client", 64, [str(ROOT / "app/yt2zh/Services/SidecarClient.swift")], ["-D", "REAL_CLIENT_TESTS"]),
            ("services", 23, [str(ROOT / "app/yt2zh/ViewModels/JobViewModel.swift"),
                              str(ROOT / "app/yt2zh/ViewModels/StorageLibraryModel.swift"),
                              str(ROOT / "app/yt2zh/ViewModels/ReviewWorkspaceModel.swift"),
                        str(ROOT / "app/yt2zh/ViewModels/SourceReviewWorkspaceModel.swift"),
                        str(ROOT / "app/yt2zh/ViewModels/ReferenceSettingsModel.swift"),
                        str(ROOT / "app/yt2zh/Services/VoiceReferenceModel.swift"),
                        str(ROOT / "app/yt2zh/Services/ReferencePreviewFiles.swift"),
                              str(ROOT / "app/yt2zh/Services/MediaInspectionModel.swift"),
                              str(ROOT / "app/yt2zh/Services/OmlxMonitor.swift"),
                              str(ROOT / "app/yt2zh/Services/ServiceCredentialStore.swift"),
                              str(ROOT / "app/yt2zh/Services/RuntimeCapabilitiesModel.swift"),
                              str(ROOT / "tools/service_state_checks.swift")], ["-D", "SERVICE_STATE_TESTS", "-D", "DEBUG"]),
            ("private_credentials", 19, [str(ROOT / "app/yt2zh/Services/ServiceCredentialStore.swift"),
                                       str(ROOT / "app/yt2zh/Services/OmlxMonitor.swift")], ["-D", "DEBUG"]),
            ("client_redirect", 2, [str(ROOT / "app/yt2zh/Services/SidecarClient.swift"),
                                   str(ROOT / "tools/sidecar_redirect_checks.swift")],
             ["-D", "REAL_CLIENT_TESTS", "-D", "SIDECAR_REDIRECT_TESTS"]),
            ("job_options", 46, [], []),
            ("dual_services", 16, [str(ROOT / "app/yt2zh/Services/ServiceCredentialStore.swift"),
                                  str(ROOT / "app/yt2zh/Services/OmlxMonitor.swift"),
                                  str(ROOT / "app/yt2zh/Services/RuntimeCapabilitiesModel.swift")], ["-D", "DEBUG"]),
            ("sidecar_pipes", 18, [str(ROOT / "app/yt2zh/Services/ServiceCredentialStore.swift"),
                                    str(ROOT / "app/yt2zh/Services/SidecarManager.swift")], ["-D", "DEBUG"]),
        )
        environment = os.environ.copy()
        environment["YT2ZH_REQUEST_TEST_ROOT"] = str(output / "isolated-drafts")
        result["isolated_drafts"] = environment["YT2ZH_REQUEST_TEST_ROOT"]
        for name, expected, production, flags in modes:
            if name not in selected:
                continue
            executable = scratch / (name + "-checks")
            selected_harness = (str(ROOT / "app/Tests/ReferenceClientBehaviorHarness.swift") if name == "reference_client"
                                else str(ROOT / "app/Tests/PrivateCredentialBehaviorHarness.swift") if name == "private_credentials"
                                else str(ROOT / "app/Tests/SidecarPipeBehaviorHarness.swift") if name == "sidecar_pipes"
                                else str(ROOT / "app/Tests/DualServiceBehaviorHarness.swift") if name == "dual_services"
                                else str(ROOT / "app/Tests/JobOptionsBehaviorHarness.swift") if name == "job_options"
                                else harness)
            # Swift SDK/module construction is distinct from bounded request
            # behavior execution. A cold-cache S6 compile exceeded 60 seconds;
            # keep behavior at60 while allowing a bounded two-minute compile.
            code, _ = execute(name + "_compile", common + flags + sources + production +
                              [selected_harness, "-o", str(executable)], timeout=120)
            if code:
                return finish("FAIL", 1)
            mode_environment = environment.copy()
            if name in ("services", "dual_services", "sidecar_pipes", "private_credentials"):
                mode_environment["YT2ZH_UI_TESTING"] = "1"
            code, text = execute(name + "_behavior", [str(executable)], mode_environment)
            if name in ("reference_client", "job_options", "dual_services", "sidecar_pipes", "private_credentials"):
                payload = json.loads(text)
                rows = payload.get("checks", [])
                if (code or payload.get("status") != "PASS" or payload.get("tests") != expected
                        or len(rows) != expected or any(row.get("status") != "PASS" for row in rows)):
                    result["reason"] = "job options behavior failed or did not report its complete checks"
                    return finish("FAIL", 1)
                result["tests"] += expected
                continue
            counts = re.findall(r"^PASS_" + name.upper() + r"_REQUEST_LIFECYCLE cases=(\d+);", text, re.M)
            if code or counts != [str(expected)]:
                result["reason"] = name + " request behavior failed or did not report its complete checks"
                return finish("FAIL", 1)
            result["tests"] += expected
        if native_development.current_identity(ROOT) != identity:
            result["reason"] = "sources changed during request behavior checks"
            return finish("FAIL", 1)
        return finish("PASS_REQUEST_BEHAVIOR_ONLY" if requested_modes is None else "PASS_SELECTED_REQUEST_BEHAVIOR_ONLY", 0)
    except (OSError, ValueError) as error:
        result["reason"] = str(error)
        return finish("FAIL", 1)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--mode", action="append", choices=MODE_NAMES,
                        help="Run only this behavior group; repeat for several (duplicates run once)")
    scope.add_argument("--full", action="store_true",
                        help="Run every request behavior group explicitly, for final frozen-source verification")
    arguments = parser.parse_args(argv)
    try:
        result, code = run(arguments.output, arguments.mode, full=arguments.full)
        print(json.dumps(result, ensure_ascii=False))
        return code
    except (OSError, ValueError) as error:
        print(json.dumps({"status": "FAIL", "reason": str(error)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
