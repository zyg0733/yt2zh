"""Runner selection contracts; subprocesses are mocked, never audio or UI."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import run_request_lifecycle_checks as requests
import run_tests as python_runner


def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    tests = root / "pipeline/tests"
    tests.mkdir(parents=True)
    for name in ("test_alpha.py", "test_beta.py", "helper.py"):
        (tests / name).write_text("# runner fixture\n")
    monkeypatch.setattr(python_runner, "ROOT", root)
    return root, tests


def test_python_selection_accepts_explicit_paths_and_runs_duplicates_once(tmp_path, monkeypatch):
    _, tests = project(tmp_path, monkeypatch)
    assert python_runner.selected_files(["test_beta.py", "pipeline/tests/test_alpha.py",
                                         str(tests / "test_beta.py")]) == [tests / "test_beta.py", tests / "test_alpha.py"]


@pytest.mark.parametrize("raw", ["test_missing.py", "../test_alpha.py", "pipeline/tests", "helper.py", "pipeline/tests/helper.py"])
def test_python_selection_rejects_missing_or_non_test_paths(tmp_path, monkeypatch, raw):
    project(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        python_runner.selected_files([raw])


def test_python_selection_rejects_test_symlink_outside_test_root(tmp_path, monkeypatch):
    _, tests = project(tmp_path, monkeypatch)
    outside = tmp_path / "test_external.py"
    outside.write_text("# external\n")
    (tests / "test_link.py").symlink_to(outside)
    with pytest.raises(ValueError):
        python_runner.selected_files(["test_link.py"])


@pytest.mark.parametrize("selected", [False, True])
def test_python_runner_executes_exact_selection_and_labels_coverage(tmp_path, monkeypatch, selected):
    _, tests = project(tmp_path, monkeypatch)
    calls = []

    def popen(command, **kwargs):
        calls.append(command)
        xml = Path(next(part.split("=", 1)[1] for part in command if part.startswith("--junitxml=")))
        xml.write_text('<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0"/></testsuites>')
        return SimpleNamespace(wait=lambda timeout: 0)

    monkeypatch.setattr(python_runner.subprocess, "Popen", popen)
    output = tmp_path / "evidence"
    arguments = ["--output", str(output)]
    if selected:
        arguments += ["--file", "test_beta.py", "--file", "pipeline/tests/test_beta.py"]
    else:
        arguments += ["--full"]
    assert python_runner.main(arguments) == 0
    report = json.loads((output / "result.json").read_text())
    expected = ["test_beta.py"] if selected else ["test_alpha.py", "test_beta.py"]
    assert [Path(command[3]).name for command in calls] == expected
    assert report["selection"] == expected
    assert report["scope"] == ("selected_python_files" if selected else "full_python_suite")
    assert report["status"] == ("PASS_SELECTED_TESTS" if selected else "PASS")
    assert report["totals"] == {"tests": len(expected), "failures": 0, "errors": 0, "skipped": 0}
    assert (output / "test_alpha.log").exists() is not selected


@pytest.mark.parametrize("selected", [False, True])
def test_request_runner_executes_exact_modes_and_distinguishes_selected_pass(tmp_path, monkeypatch, selected):
    root = (tmp_path / "project").resolve()
    root.mkdir()
    compiler = root / "synthetic-swiftc"
    compiler.write_text("Compiler identity fixture; never executed.\n")
    monkeypatch.setattr(requests, "ROOT", root)
    monkeypatch.setattr(requests.native_development, "current_identity", lambda root: "owned-source")
    monkeypatch.setattr(requests.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(requests.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(requests.shutil, "which", lambda name: str(compiler))
    counts = dict(zip(requests.MODE_NAMES, (142, 32, 62, 23, 19, 2, 46, 16, 18)))
    behavior_calls = []
    compile_calls = []
    compile_timeouts = []
    behavior_timeouts = []

    def run(command, **kwargs):
        if command[0] == str(compiler):
            if "-o" in command:
                compile_calls.append(Path(command[-1]).name.removesuffix("-checks"))
                compile_timeouts.append(kwargs["timeout"])
            return SimpleNamespace(returncode=0, stdout="")
        name = Path(command[0]).name.removesuffix("-checks")
        behavior_calls.append(name)
        behavior_timeouts.append(kwargs["timeout"])
        count = counts[name]
        if name in ("reference_client", "job_options", "dual_services", "sidecar_pipes", "private_credentials"):
            text = json.dumps({"status": "PASS", "tests": count, "checks": [{"status": "PASS"}] * count})
        else:
            text = "PASS_" + name.upper() + "_REQUEST_LIFECYCLE cases=" + str(count) + ";\n"
        return SimpleNamespace(returncode=0, stdout=text)

    monkeypatch.setattr(requests.subprocess, "run", run)
    requested = ["sidecar_pipes", "job_options", "job_options"] if selected else None
    report, code = requests.run(tmp_path / "evidence", requested, full=not selected)
    expected = ["job_options", "sidecar_pipes"] if selected else list(requests.MODE_NAMES)
    assert code == 0
    assert compile_calls == behavior_calls == expected
    assert compile_timeouts == [120] * len(expected)
    assert behavior_timeouts == [60] * len(expected)
    assert report["selection"] == expected
    assert report["coverage"] == ("selected" if selected else "full")
    assert report["status"] == ("PASS_SELECTED_REQUEST_BEHAVIOR_ONLY" if selected else "PASS_REQUEST_BEHAVIOR_ONLY")
    assert report["tests"] == sum(counts[name] for name in expected)
    assert report["compiler_cache"]["status"] == "IDLE"
    assert (root / "build/compiler-cache/registry.json").is_file()


@pytest.mark.parametrize("requested,full", [(None, False), ([], False), (["unknown"], False), (["job_options"], True)])
def test_request_runner_rejects_missing_empty_unknown_or_mixed_scope_before_running(tmp_path, monkeypatch, requested, full):
    monkeypatch.setattr(requests.subprocess, "run", lambda *args, **kwargs: pytest.fail("unselected process started"))
    output = tmp_path / "not-created"
    with pytest.raises(ValueError):
        requests.run(output, requested, full=full)
    assert not output.exists()


@pytest.mark.parametrize("runner,scope_arguments", [
    (python_runner, []),
    (python_runner, ["--file", "test_alpha.py", "--full"]),
    (requests, []),
    (requests, ["--mode", "client", "--full"]),
])
def test_cli_rejects_missing_or_mixed_scope_before_output_or_subprocess(tmp_path, monkeypatch, runner, scope_arguments):
    project(tmp_path, monkeypatch)
    monkeypatch.setattr(runner.subprocess, "run", lambda *args, **kwargs: pytest.fail("unselected process started"))
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("unselected process started"))
    output = tmp_path / "not-created"
    with pytest.raises(SystemExit) as error:
        runner.main(["--output", str(output)] + scope_arguments)
    assert error.value.code == 2 and not output.exists()


def test_python_runner_does_not_repeat_or_overwrite_existing_evidence(tmp_path, monkeypatch):
    project(tmp_path, monkeypatch)
    monkeypatch.setattr(python_runner.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("repeated process started"))
    output = tmp_path / "existing"
    output.mkdir()
    previous = output / "result.json"
    previous.write_text("original execution evidence\n")
    with pytest.raises(SystemExit) as error:
        python_runner.main(["--output", str(output), "--file", "test_alpha.py"])
    assert error.value.code == 2 and previous.read_text() == "original execution evidence\n"


@pytest.mark.parametrize("full", [False, True])
def test_request_cli_routes_only_explicit_selected_or_full_scope(tmp_path, monkeypatch, full):
    output = tmp_path / "not-created-by-mock"
    calls = []
    def run(path, requested_modes, *, full):
        calls.append((path, requested_modes, full))
        return {"status": "MOCK_SCOPE_DISPATCH_ONLY"}, 0
    monkeypatch.setattr(requests, "run", run)
    selection = ["--full"] if full else ["--mode", "client", "--mode", "client"]
    assert requests.main(["--output", str(output)] + selection) == 0
    assert calls == [(output, None if full else ["client", "client"], full)]
    assert not output.exists()
