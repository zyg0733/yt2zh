"""S6 adapters keep overview/recovery reads pure and restoration explicit."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from yt2zh import cli, cli_commands, source_store
from yt2zh.schemas import JobOptions
from yt2zh.server import create_app
from yt2zh.storage import StorageError


RECOVERY = "a" * 64
TOKEN = "b" * 64
RECEIPT = {"schema_version": 1, "recovery_id": RECOVERY, "job_id": "sample", "request_token": TOKEN,
           "restored": True, "job_dir": "/synthetic/jobs/sample"}


@pytest.fixture
def http_env(tmp_path, monkeypatch):
    monkeypatch.setenv("YT2ZH_SOURCES_ROOT", str(tmp_path / "uninitialized-sources"))
    app = create_app(tmp_path / "jobs", token="library-test")
    manager = app.state.manager
    with TestClient(app, headers={"X-YT2ZH-Token": "library-test"}) as client:
        yield client, manager


def tree(path):
    if not path.exists():
        return None
    return {str(p.relative_to(path)): (p.stat().st_size, p.stat().st_mtime_ns, p.stat().st_ctime_ns,
            hashlib.sha256(p.read_bytes()).hexdigest()) for p in path.rglob("*") if p.is_file()}


def run_cli(capsys, *arguments):
    result = cli.main(list(map(str, arguments)))
    captured = capsys.readouterr()
    return result, json.loads(captured.out)


@pytest.mark.parametrize("method,path", [("get", "/storage/sources"), ("get", "/storage/recovery"),
    ("get", f"/storage/recovery/{RECOVERY}"), ("post", f"/storage/recovery/{RECOVERY}/restore")])
def test_library_http_requires_authentication(http_env, method, path):
    client, _ = http_env
    kwargs = {"headers": {"X-YT2ZH-Token": "wrong"}}
    if method == "post":
        kwargs["json"] = {"expected_token": TOKEN}
    assert getattr(client, method)(path, **kwargs).status_code == 401


@pytest.mark.parametrize("kind", ["sources", "catalog", "detail"])
def test_library_http_get_delegates_to_pure_query_once(http_env, monkeypatch, tmp_path, kind):
    client, manager = http_env
    calls = []
    expected = {"scope": kind}
    monkeypatch.setattr(manager, "get", lambda *a: pytest.fail("query loaded a runner"))
    monkeypatch.setattr(manager, "backend_factory", lambda *a: pytest.fail("query constructed a backend"))
    monkeypatch.setattr(manager, "restore_record", lambda *a: pytest.fail("query restored a record"), raising=False)
    if kind == "sources":
        monkeypatch.setattr(source_store, "source_overview", lambda root: calls.append(root) or expected, raising=False)
        path, arguments = "/storage/sources", [tmp_path / "uninitialized-sources"]
    elif kind == "catalog":
        monkeypatch.setattr(manager.repository, "recovery_catalog", lambda: calls.append(()) or expected, raising=False)
        path, arguments = "/storage/recovery", [()]
    else:
        monkeypatch.setattr(manager.repository, "recovery_detail", lambda value: calls.append(value) or expected, raising=False)
        path, arguments = f"/storage/recovery/{RECOVERY}", [RECOVERY]
    before = tree(manager.jobs_root)
    response = client.get(path)
    assert response.status_code == 200 and response.json() == expected
    assert calls == arguments
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert tree(manager.jobs_root) == before
    assert not (tmp_path / "uninitialized-sources").exists()


def test_library_http_actual_empty_queries_do_not_initialize_sources_or_construct_runners(http_env, monkeypatch, tmp_path):
    from yt2zh.job import JobRunner
    from yt2zh.task_repository import TaskRootOwner

    client, manager = http_env
    monkeypatch.setattr(manager, "get", lambda *a: pytest.fail("query loaded a runner"))
    monkeypatch.setattr(manager, "backend_factory", lambda *a: pytest.fail("query constructed a backend"))
    monkeypatch.setattr(JobRunner, "from_existing", lambda *a, **k: pytest.fail("query recovered a runner"))
    monkeypatch.setattr(TaskRootOwner, "__init__", lambda *a: pytest.fail("query obtained a writer"))
    before = tree(manager.jobs_root)
    sources = client.get("/storage/sources")
    recovery = client.get("/storage/recovery")
    assert sources.status_code == recovery.status_code == 200
    assert sources.json()["assets"] == [] and recovery.json()["records"] == []
    assert tree(manager.jobs_root) == before
    assert not (tmp_path / "uninitialized-sources").exists()


def test_library_http_restore_delegates_once_and_returns_core_receipt(http_env, monkeypatch):
    client, manager = http_env
    calls = []
    monkeypatch.setattr(manager, "restore_record", lambda *args: calls.append(args) or RECEIPT, raising=False)
    monkeypatch.setattr(manager, "start", lambda *a, **k: pytest.fail("restore started execution"))
    response = client.post(f"/storage/recovery/{RECOVERY}/restore", json={"expected_token": TOKEN})
    assert response.status_code == 200 and response.json() == RECEIPT
    assert calls == [(RECOVERY, TOKEN)]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("payload", [{}, {"expected_token": True}, {"expected_token": 123},
    {"expected_token": None}, {"expected_token": "bad"}, {"expected_token": "B" * 64}, {"expected_token": TOKEN + "\n"},
    {"expected_token": TOKEN, "retry_unknown": True}, {"expected_token": TOKEN, "path": "/private/source"}])
def test_library_http_restore_rejects_invalid_body_before_core(http_env, monkeypatch, payload):
    client, manager = http_env
    monkeypatch.setattr(manager, "restore_record", lambda *a: pytest.fail("invalid restore reached core"), raising=False)
    before = tree(manager.jobs_root)
    response = client.post(f"/storage/recovery/{RECOVERY}/restore", json=payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "STORAGE_RECOVERY_INVALID"
    assert "/private/source" not in response.text
    assert tree(manager.jobs_root) == before


@pytest.mark.parametrize("recovery_id", ["bad", "a" * 63, "A" * 64])
def test_library_http_rejects_invalid_detail_and_restore_ids_before_core(http_env, monkeypatch, recovery_id):
    client, manager = http_env
    monkeypatch.setattr(manager.repository, "recovery_detail", lambda *a: pytest.fail("invalid detail reached core"), raising=False)
    monkeypatch.setattr(manager, "restore_record", lambda *a: pytest.fail("invalid restore reached core"), raising=False)
    responses = [client.get(f"/storage/recovery/{recovery_id}"),
                 client.post(f"/storage/recovery/{recovery_id}/restore", json={"expected_token": TOKEN})]
    assert all(r.status_code == 422 and r.json()["error"]["code"] == "STORAGE_RECOVERY_INVALID" for r in responses)


def test_library_http_unconfirmed_response_is_read_only_reconciled_without_repost(http_env, monkeypatch):
    client, manager = http_env
    restores = []
    queries = []
    def committed_then_lost(*arguments):
        restores.append(arguments)
        raise OSError("synthetic response lost after commit")
    monkeypatch.setattr(manager, "restore_record", committed_then_lost, raising=False)
    monkeypatch.setattr(manager.repository, "recovery_detail", lambda value: queries.append(value)
                        or {"recovery_id": value, "restoration": RECEIPT}, raising=False)
    response = client.post(f"/storage/recovery/{RECOVERY}/restore", json={"expected_token": TOKEN})
    assert response.status_code == 500 and response.json()["error"]["code"] == "STORAGE_IO_ERROR"
    detail = client.get(f"/storage/recovery/{RECOVERY}")
    assert detail.status_code == 200 and detail.json()["restoration"] == RECEIPT
    assert restores == [(RECOVERY, TOKEN)] and queries == [RECOVERY]


@pytest.mark.parametrize("kind", ["sources", "catalog", "detail"])
def test_library_cli_queries_delegate_without_writer(http_env, tmp_path, monkeypatch, capsys, kind):
    _, manager = http_env
    calls = []
    expected = {"scope": kind}
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a: pytest.fail("query obtained a task writer"))
    if kind == "sources":
        monkeypatch.setattr(source_store, "source_overview", lambda root: calls.append(root) or expected, raising=False)
        arguments = ["sources", "--sources-root", str(tmp_path / "sources")]
        wanted = [str(tmp_path / "sources")]
    else:
        repository = SimpleNamespace(recovery_catalog=lambda: calls.append(()) or expected,
            recovery_detail=lambda value: calls.append(value) or expected)
        monkeypatch.setattr(cli_commands, "TaskRepository", lambda root: repository)
        arguments = ["recovery"] + ([RECOVERY] if kind == "detail" else [])
        wanted = [RECOVERY] if kind == "detail" else [()]
    before = tree(manager.jobs_root)
    result, value = run_cli(capsys, "library", *arguments, "--jobs-root", manager.jobs_root)
    assert result == 0 and value == expected and calls == wanted
    assert tree(manager.jobs_root) == before


@pytest.mark.parametrize("arguments", [
    ["restore", RECOVERY, "--token", TOKEN],
    ["restore", RECOVERY, "--confirm"],
    ["restore", "bad", "--token", TOKEN, "--confirm"],
    ["restore", RECOVERY, "--token", "bad", "--confirm"],
    ["sources", RECOVERY],
    ["sources", "--confirm"],
    ["recovery", "--token", TOKEN],
    ["recovery", "--sources-root", "/synthetic/sources"],
])
def test_library_cli_rejects_ambiguous_or_unconfirmed_actions_without_root_write(tmp_path, monkeypatch, capsys, arguments):
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a: pytest.fail("invalid action obtained a writer"))
    monkeypatch.setattr(cli_commands, "TaskRepository", lambda *a: pytest.fail("invalid action queried recovery"))
    monkeypatch.setattr(source_store, "source_overview", lambda *a: pytest.fail("invalid action queried sources"), raising=False)
    root = tmp_path / "missing-jobs"
    result, value = run_cli(capsys, "library", *arguments, "--jobs-root", root)
    assert result == 2 and value["error"]["code"] == "CONFIG_INVALID"
    assert not root.exists()


def test_library_cli_restore_is_explicit_single_core_call_without_resume(tmp_path, monkeypatch, capsys):
    calls = []
    class Core:
        def __init__(self, root):
            calls.append(("owner", root))
        def __enter__(self):
            return self
        def __exit__(self, *args):
            calls.append(("closed",))
        def restore_record(self, *arguments):
            calls.append(("restore", *arguments))
            return RECEIPT
        def start(self, *args, **kwargs):
            pytest.fail("restore automatically resumed")
    monkeypatch.setattr(cli_commands, "TaskManager", Core)
    root = tmp_path / "jobs"
    result, value = run_cli(capsys, "library", "restore", RECOVERY, "--token", TOKEN, "--confirm", "--out", root)
    assert result == 0 and value == RECEIPT
    assert calls == [("owner", root), ("restore", RECOVERY, TOKEN), ("closed",)]


def test_library_cli_actual_queries_leave_both_missing_roots_absent(tmp_path, monkeypatch, capsys):
    from yt2zh.task_repository import TaskRootOwner

    root, sources = tmp_path / "missing-jobs", tmp_path / "missing-sources"
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a: pytest.fail("query obtained a task writer"))
    monkeypatch.setattr(TaskRootOwner, "__init__", lambda *a: pytest.fail("query initialized a root writer"))
    code, catalog = run_cli(capsys, "library", "recovery", "--jobs-root", root)
    assert code == 0 and catalog["records"] == []
    code, overview = run_cli(capsys, "library", "sources", "--sources-root", sources, "--jobs-root", root)
    assert code == 0 and overview["assets"] == []
    assert not root.exists() and not sources.exists()


@pytest.mark.parametrize("action", ["sources", "recovery"])
def test_library_standalone_cli_query_needs_no_http_package_and_creates_no_root(tmp_path, action):
    from test_cli_core import invoke, payload

    root, sources = tmp_path / "missing-jobs", tmp_path / "missing-sources"
    arguments = ["library", action, "--jobs-root", root]
    if action == "sources":
        arguments += ["--sources-root", sources]
    process = invoke(tmp_path, arguments)
    assert process.returncode == 0, process.stderr
    assert payload(process)["assets" if action == "sources" else "records"] == []
    assert not root.exists() and not sources.exists()


def test_library_cli_restore_failure_is_not_retried(tmp_path, monkeypatch, capsys):
    attempts = []
    class Core:
        def __init__(self, root):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def restore_record(self, *arguments):
            attempts.append(arguments)
            raise OSError("synthetic unconfirmed response")
    monkeypatch.setattr(cli_commands, "TaskManager", Core)
    result, value = run_cli(capsys, "library", "restore", RECOVERY, "--token", TOKEN, "--confirm", "--jobs-root", tmp_path / "jobs")
    assert result == 5 and value["error"]["code"] == "EXECUTION_FAILED"
    assert attempts == [(RECOVERY, TOKEN)]


def test_library_http_preserves_shared_core_conflict_error(http_env, monkeypatch):
    client, manager = http_env
    def conflict(*args):
        raise StorageError("STORAGE_RESTORE_CONFLICT", "synthetic directory conflict", 409)
    monkeypatch.setattr(manager, "restore_record", conflict, raising=False)
    response = client.post(f"/storage/recovery/{RECOVERY}/restore", json={"expected_token": TOKEN})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "STORAGE_RESTORE_CONFLICT"


@pytest.mark.parametrize("code,status", [("STORAGE_RECOVERY_INVALID", 2), ("STORAGE_RESTORE_CONFLICT", 3),
    ("STORAGE_PLAN_CHANGED", 3), ("STORAGE_SOURCE_IN_USE", 3), ("JOB_BUSY", 3),
    ("STORAGE_RECOVERY_UNAVAILABLE", 4)])
def test_library_cli_uses_stable_recovery_error_exit_codes(tmp_path, monkeypatch, capsys, code, status):
    class Core:
        def __init__(self, root):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def restore_record(self, *arguments):
            raise StorageError(code, "synthetic recovery failure")
        def delete_record(self, *arguments, **options):
            raise StorageError(code, "synthetic existing deletion protection")
    monkeypatch.setattr(cli_commands, "TaskManager", Core)
    result, value = run_cli(capsys, "library", "restore", RECOVERY, "--token", TOKEN, "--confirm", "--jobs-root", tmp_path / "jobs")
    assert result == status and value["error"]["code"] == code
    if code in {"STORAGE_PLAN_CHANGED", "STORAGE_SOURCE_IN_USE"}:
        result, value = run_cli(capsys, "jobs", "delete", "existing", "--out", tmp_path / "jobs")
        assert result == 5 and value["error"]["code"] == code


def test_library_actual_cli_recycles_then_restores_through_shared_core_without_execution(tmp_path, capsys):
    from yt2zh.task_core import TaskManager
    from yt2zh.task_repository import TaskRepository

    root = tmp_path / "jobs"
    source = tmp_path / "external-source.wav"
    source.write_bytes(b"EXTERNAL-SOURCE-MUST-REMAIN")
    protected = {"03_transcript.json": b'{"original":"source"}',
                 "04_translation.json": b'{"original":"translation"}', "private-note": b"PRIVATE"}
    with TaskManager(root) as core:
        runner = core.create(str(source), JobOptions(mock=True))
        runner.status.state = "done"
        runner._save()
        for name, data in protected.items():
            (runner.job_dir / name).write_bytes(data)
        job_id = runner.job_id
        retired = core.delete_record(job_id, keep_files=False)
    code, catalog = run_cli(capsys, "library", "recovery", "--jobs-root", root)
    assert code == 0 and len(catalog["records"]) == 1
    record = catalog["records"][0]
    assert record["can_restore"] and record["disposition"] == "recycled"
    assert not (root / job_id).exists()
    code, receipt = run_cli(capsys, "library", "restore", record["recovery_id"], "--token", record["token"],
                            "--confirm", "--jobs-root", root)
    assert code == 0 and receipt["restored"] and receipt["job_id"] == job_id
    assert receipt["request_token"] == record["token"]
    assert TaskRepository(root).read(job_id)["state"] == "done"
    assert {name: (root / job_id / name).read_bytes() for name in protected} == protected
    assert source.read_bytes() == b"EXTERNAL-SOURCE-MUST-REMAIN"
    assert not (root / job_id / "request_attempts.json").exists()
    assert not Path(retired["recovery_path"]).exists()
    code, detail = run_cli(capsys, "library", "recovery", record["recovery_id"], "--jobs-root", root)
    assert code == 0 and detail["restoration"] == receipt and detail["state"] == "restored"


def test_library_actual_http_restores_record_only_task_and_preserves_artifacts(http_env, tmp_path):
    client, manager = http_env
    source = tmp_path / "external-source.wav"
    source.write_bytes(b"EXTERNAL-HTTP-SOURCE")
    runner = manager.create(str(source), JobOptions(mock=True))
    runner.status.state = "done"
    runner._save()
    unknown = runner.job_dir / "unknown-private-file"
    unknown.write_bytes(b"RETAINED-CONTENT")
    manager.delete_record(runner.job_id, keep_files=True)
    catalog = client.get("/storage/recovery")
    assert catalog.status_code == 200 and len(catalog.json()["records"]) == 1
    record = catalog.json()["records"][0]
    assert record["disposition"] == "retained" and record["can_restore"]
    response = client.post(f"/storage/recovery/{record['recovery_id']}/restore", json={"expected_token": record["token"]})
    assert response.status_code == 200 and response.json()["restored"]
    assert response.json()["job_id"] == runner.job_id
    assert unknown.read_bytes() == b"RETAINED-CONTENT" and source.read_bytes() == b"EXTERNAL-HTTP-SOURCE"
    assert not manager.threads and not (runner.job_dir / "request_attempts.json").exists()
    detail = client.get(f"/storage/recovery/{record['recovery_id']}")
    assert detail.status_code == 200 and detail.json()["restoration"] == response.json()
    assert manager.repository.read(runner.job_id)["state"] == "done"
