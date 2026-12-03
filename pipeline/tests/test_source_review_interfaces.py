"""Source revision adapters preserve the shared core's CAS and execution boundary."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from yt2zh import cli, cli_commands, review
from yt2zh.schemas import JobOptions
from yt2zh.server import create_app
from yt2zh.storage import StorageError
from yt2zh.task_core import TaskManager


SOURCE = "a" * 64
TRANSLATION = "b" * 64
EDITS = [{"id": 1, "text": "Corrected source."}, {"id": 2, "text": "Second sentence."}]


@pytest.fixture
def http_env(tmp_path):
    app = create_app(tmp_path / "jobs", token="source-interface-test")
    manager = app.state.manager
    source = tmp_path / "source.wav"
    source.write_bytes(b"ISOLATED-SOURCE")
    runner = manager.create(str(source), JobOptions(mock=True))
    runner.status.state = "done"
    runner._save()
    with TestClient(app, headers={"X-YT2ZH-Token": "source-interface-test"}) as client:
        yield client, manager, runner


def body(translation=TRANSLATION, *, edits=True):
    value = {"base_revision": SOURCE, "base_translation_revision": translation}
    if edits:
        value["edits"] = EDITS
    return value


@pytest.mark.parametrize("method,suffix", [("get", ""), ("put", ""), ("post", "/retranslate")])
def test_http_source_revision_requires_token(http_env, method, suffix):
    client, manager, runner = http_env
    kwargs = {"headers": {"X-YT2ZH-Token": "wrong"}}
    if method != "get":
        kwargs["json"] = body(edits=method == "put")
    response = getattr(client, method)(f"/jobs/{runner.job_id}/source-review{suffix}", **kwargs)
    assert response.status_code == 401


def test_http_get_delegates_to_read_only_core_query_and_sets_no_store(http_env, monkeypatch):
    client, manager, runner = http_env
    calls = []
    expected = {"schema_version": 1, "revision": SOURCE, "translation_revision": TRANSLATION,
                "segments": EDITS, "scope": "saved_source_revision"}
    monkeypatch.setattr(manager, "get_source_review", lambda job: calls.append(job) or expected, raising=False)
    monkeypatch.setattr(manager, "get", lambda *a: pytest.fail("GET adapter created/recovered a runner"))
    response = client.get(f"/jobs/{runner.job_id}/source-review")
    assert response.status_code == 200 and response.json() == expected
    assert calls == [runner.job_id]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("translation", [TRANSLATION, None])
def test_http_save_preserves_explicit_translation_token_and_order(http_env, monkeypatch, translation):
    client, manager, runner = http_env
    calls = []
    monkeypatch.setattr(manager, "save_source_review", lambda *args: calls.append(args) or {"saved": True}, raising=False)
    response = client.put(f"/jobs/{runner.job_id}/source-review", json=body(translation))
    assert response.status_code == 200 and response.json() == {"saved": True}
    assert calls == [(runner.job_id, SOURCE, translation, EDITS)]
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("translation", [TRANSLATION, None])
def test_http_retranslate_is_explicit_async_and_returns_atomic_status(http_env, monkeypatch, translation):
    client, manager, runner = http_env
    calls = []
    def retranslate(*args, **kwargs):
        calls.append((args, kwargs))
        # This is intentionally not serializable as JobStatus. The adapter must
        # read the atomic repository instead of a concurrently changing object.
        return object()
    monkeypatch.setattr(manager, "retranslate_source", retranslate, raising=False)
    response = client.post(f"/jobs/{runner.job_id}/source-review/retranslate", json=body(translation, edits=False))
    assert response.status_code == 200
    assert response.json()["job_id"] == runner.job_id and response.json()["state"] == "done"
    assert calls == [((runner.job_id, SOURCE, translation), {"synchronous": False})]
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("method,change", [
    ("put", {"base_revision": "bad"}), ("put", {"base_revision": 42}),
    ("put", {"base_translation_revision": "bad"}), ("put", {"base_translation_revision": False}),
    ("put", {"edits": [{"id": True, "text": "text"}]}),
    ("put", {"edits": [{"id": "1", "text": "text"}]}),
    ("put", {"edits": [{"id": 0, "text": "text"}]}),
    ("put", {"edits": [{"id": 1, "text": 123}]}),
    ("put", {"edits": [{"id": 1, "text": ""}]}),
    ("put", {"edits": [{"id": 1, "text": "x" * 20001}]}),
    ("put", {"edits": [{"id": 1, "text": "text", "start": 0}]}),
    ("put", {"edits": []}), ("put", {"extra": True}),
    ("post", {"edits": EDITS}), ("post", {"retry_unknown": True}),
])
def test_http_invalid_edit_shapes_never_reach_core(http_env, monkeypatch, method, change):
    client, manager, runner = http_env
    def forbidden(*args, **kwargs):
        pytest.fail("invalid source request reached mutation core")
    monkeypatch.setattr(manager, "save_source_review", forbidden, raising=False)
    monkeypatch.setattr(manager, "retranslate_source", forbidden, raising=False)
    value = body(edits=method == "put")
    value.update(change)
    suffix = "/retranslate" if method == "post" else ""
    assert getattr(client, method)(f"/jobs/{runner.job_id}/source-review{suffix}", json=value).status_code == 422


@pytest.mark.parametrize("method", ["put", "post"])
def test_http_omitted_translation_token_is_not_null(http_env, method):
    client, manager, runner = http_env
    value = body(edits=method == "put")
    del value["base_translation_revision"]
    suffix = "/retranslate" if method == "post" else ""
    assert getattr(client, method)(f"/jobs/{runner.job_id}/source-review{suffix}", json=value).status_code == 422


@pytest.mark.parametrize("method", ["get", "put", "post"])
@pytest.mark.parametrize("failure,status,code", [
    (review.ReviewError("SOURCE_REVIEW_CONFLICT", "source changed"), 409, "SOURCE_REVIEW_CONFLICT"),
    (StorageError("JOB_BUSY", "leased"), 409, "JOB_BUSY"),
    (KeyError("missing"), 404, "NOT_FOUND"),
])
def test_http_core_errors_keep_contract(http_env, monkeypatch, method, failure, status, code):
    client, manager, runner = http_env
    def fail(*args, **kwargs):
        raise failure
    target = {"get": "get_source_review", "put": "save_source_review", "post": "retranslate_source"}[method]
    monkeypatch.setattr(manager, target, fail, raising=False)
    suffix = "/retranslate" if method == "post" else ""
    kwargs = {} if method == "get" else {"json": body(edits=method == "put")}
    response = getattr(client, method)(f"/jobs/{runner.job_id}/source-review{suffix}", **kwargs)
    assert response.status_code == status and response.json()["error"]["code"] == code


@pytest.fixture
def cli_job(tmp_path):
    root = tmp_path / "jobs"
    with TaskManager(root) as manager:
        source = tmp_path / "source.wav"
        source.write_bytes(b"ISOLATED-SOURCE")
        runner = manager.create(str(source), JobOptions(mock=True))
        runner.status.state = "done"
        runner._save()
        job_id = runner.job_id
    return root, job_id


def fake_source_module(monkeypatch, function):
    # Adapter isolation while the shared source core is tested separately.
    import yt2zh
    module = ModuleType("yt2zh.source_review")
    module.get_source_review = function
    monkeypatch.setitem(sys.modules, "yt2zh.source_review", module)
    monkeypatch.setattr(yt2zh, "source_review", module, raising=False)


def test_cli_get_uses_repository_only_without_owner_or_backend(cli_job, monkeypatch, capsys):
    root, job = cli_job
    calls = []
    before = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    fake_source_module(monkeypatch, lambda folder, state: calls.append((folder, state)) or {"revision": SOURCE})
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a, **k: pytest.fail("query acquired write ownership"))
    assert cli.main(["source-review", "get", job, "--out", str(root)]) == 0
    assert json.loads(capsys.readouterr().out) == {"revision": SOURCE}
    assert calls == [(root / job, "done")]
    assert {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


def install_cli_writer(monkeypatch, calls):
    fake_source_module(monkeypatch, lambda *a: pytest.fail("mutation queried outside the core"))
    class Writer:
        def __init__(self, root): calls.append(("owner", root))
        def __enter__(self): return self
        def __exit__(self, *args): calls.append(("closed",))
        def save_source_review(self, *args): calls.append(("save", *args)); return {"revision": "c" * 64}
        def retranslate_source(self, *args, **kwargs): calls.append(("retranslate", args, kwargs))
        def get(self, job): calls.append(("get", job)); return SimpleNamespace()
    monkeypatch.setattr(cli_commands, "TaskManager", Writer)


@pytest.mark.parametrize("translation,expected", [(TRANSLATION, TRANSLATION), ("null", None)])
def test_cli_set_passes_both_tokens_and_complete_order(cli_job, tmp_path, monkeypatch, capsys, translation, expected):
    root, job = cli_job
    calls = []
    install_cli_writer(monkeypatch, calls)
    edits = tmp_path / "edits.json"
    edits.write_text(json.dumps(EDITS))
    assert cli.main(["source-review", "set", job, "--out", str(root), "--revision", SOURCE,
                     "--translation-revision", translation, "--edits", str(edits)]) == 0
    assert ("save", job, SOURCE, expected, EDITS) in calls
    assert calls[-1] == ("closed",)
    assert json.loads(capsys.readouterr().out)["revision"] == "c" * 64


@pytest.mark.parametrize("state,expected", [("done", 0), ("awaiting_review", 4), ("failed", 5), ("canceled", 130)])
def test_cli_retranslate_waits_for_core_and_reports_actual_exit(cli_job, monkeypatch, capsys, state, expected):
    root, job = cli_job
    calls = []
    install_cli_writer(monkeypatch, calls)
    value = {"job_state": state, "result_current": state == "done", "quality_status": "pass"}
    monkeypatch.setattr(cli_commands, "result", lambda runner: value)
    code = cli.main(["source-review", "retranslate", job, "--out", str(root), "--revision", SOURCE,
                     "--translation-revision", TRANSLATION])
    assert code == expected and json.loads(capsys.readouterr().out) == value
    assert ("retranslate", (job, SOURCE, TRANSLATION), {"synchronous": True}) in calls


@pytest.mark.parametrize("action,args", [
    ("set", []), ("set", ["--revision", SOURCE]),
    ("set", ["--revision", "bad", "--translation-revision", "null"]),
    ("set", ["--revision", SOURCE, "--translation-revision", "bad"]),
    ("set", ["--revision", SOURCE, "--translation-revision", "null"]),
    ("get", ["--revision", SOURCE]), ("get", ["--edits", "/unused.json"]),
    ("retranslate", ["--revision", SOURCE, "--translation-revision", "null", "--edits", "/unused.json"]),
])
def test_cli_incomplete_or_mixed_actions_fail_before_write_owner(cli_job, monkeypatch, capsys, action, args):
    root, job = cli_job
    fake_source_module(monkeypatch, lambda *a: pytest.fail("invalid action queried source"))
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a: pytest.fail("invalid action acquired owner"))
    assert cli.main(["source-review", action, job, "--out", str(root), *args]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CONFIG_INVALID"


@pytest.mark.parametrize("code,status", [("SOURCE_REVIEW_CONFLICT", 3), ("JOB_BUSY", 3),
                                         ("SOURCE_REVISION_BASE_CHANGED", 5), ("SOURCE_ASR_STALE", 5)])
def test_cli_preserves_core_error_and_conflict_exit(cli_job, monkeypatch, capsys, code, status):
    root, job = cli_job
    calls = []
    install_cli_writer(monkeypatch, calls)
    def fail(*args, **kwargs):
        raise review.ReviewError(code, "unchanged input")
    monkeypatch.setattr(cli_commands.TaskManager, "retranslate_source", fail)
    assert cli.main(["source-review", "retranslate", job, "--out", str(root), "--revision", SOURCE,
                     "--translation-revision", TRANSLATION]) == status
    assert json.loads(capsys.readouterr().out)["error"]["code"] == code
    assert calls[-1] == ("closed",)


def test_cli_malformed_edits_fail_without_opening_writer(cli_job, tmp_path, monkeypatch, capsys):
    root, job = cli_job
    fake_source_module(monkeypatch, lambda *a: None)
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a: pytest.fail("malformed input acquired owner"))
    edits = tmp_path / "bad-edits.json"
    edits.write_text("[")
    assert cli.main(["source-review", "set", job, "--out", str(root), "--revision", SOURCE,
                     "--translation-revision", "null", "--edits", str(edits)]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CONFIG_INVALID"


def seed_source(runner, *, translated):
    from yt2zh import wavutil
    from yt2zh.generation_identity import generation_fingerprint
    from yt2zh.schemas import Segment, TranscriptArtifact, TranslationArtifact
    wavutil.write_wav(runner.job_dir / "01_source.wav", wavutil.sine(2))
    segments = [Segment(id=1, start=0, end=1, text="One."), Segment(id=2, start=1, end=2, text="Two.")]
    review.atomic_json(runner.job_dir / "03_transcript.json", TranscriptArtifact(segments=segments).model_dump())
    review.record_stage(runner.job_dir, "transcribe", runner.options)
    if translated:
        segments[0].text_zh = "一。"
        segments[1].text_zh = "二。"
        review.new_translation(runner.job_dir / "04_translation.json", TranslationArtifact(segments=segments).model_dump(),
                               generation_fingerprint(runner.job_dir, "translate", runner.options))
        review.record_stage(runner.job_dir, "translate", runner.options)


@pytest.mark.parametrize("translated", [False, True])
def test_real_http_source_overlay_preserves_raw_and_requires_both_current_tokens(http_env, monkeypatch, translated):
    client, manager, runner = http_env
    seed_source(runner, translated=translated)
    protected = {p: p.read_bytes() for p in runner.job_dir.rglob("*") if p.is_file()}
    def forbidden(*args, **kwargs):
        pytest.fail("source GET/save started execution or constructed backends")
    monkeypatch.setattr(manager, "start", forbidden)
    monkeypatch.setattr("yt2zh.backends.factory.build_backends", forbidden)
    response = client.get(f"/jobs/{runner.job_id}/source-review")
    assert response.status_code == 200, response.text
    original = response.json()
    assert original["translation_state"] == ("current" if translated else "missing")
    assert all(p.read_bytes() == data for p, data in protected.items())
    items = [{"id": row["id"], "text": "Corrected first." if row["id"] == 1 else row["text"]}
             for row in original["segments"]]
    request = {"base_revision": original["revision"], "base_translation_revision": original["translation_revision"], "edits": items}
    saved = client.put(f"/jobs/{runner.job_id}/source-review", json=request)
    assert saved.status_code == 200, saved.text
    current = saved.json()
    assert current["revision"] != original["revision"]
    assert current["segments"][0]["original_text"] == "One."
    assert current["segments"][0]["text"] == "Corrected first."
    assert current["segments"][0]["timing_status"] == "revised_segment_only"
    assert current["segments"][1]["timing_status"] == "asr_original"
    assert current["translation_state"] == ("stale" if translated else "missing")
    assert client.get(f"/jobs/{runner.job_id}/source-review").json() == current
    conflict = client.put(f"/jobs/{runner.job_id}/source-review", json=request)
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "SOURCE_REVIEW_CONFLICT"
    assert all(p.read_bytes() == data for p, data in protected.items())


def test_real_http_source_save_rejects_partial_order_change_and_active_media_lease(http_env):
    client, manager, runner = http_env
    seed_source(runner, translated=False)
    original = client.get(f"/jobs/{runner.job_id}/source-review").json()
    items = [{"id": row["id"], "text": row["text"]} for row in original["segments"]]
    request = {"base_revision": original["revision"], "base_translation_revision": None, "edits": items[:1]}
    response = client.put(f"/jobs/{runner.job_id}/source-review", json=request)
    assert response.status_code == 422 and response.json()["error"]["code"] == "SOURCE_REVIEW_INVALID_EDIT"
    request["edits"] = list(reversed(items))
    assert client.put(f"/jobs/{runner.job_id}/source-review", json=request).status_code == 422
    request["edits"] = items
    lease = manager.acquire_read_lease(runner.job_id)
    try:
        response = client.put(f"/jobs/{runner.job_id}/source-review", json=request)
        assert response.status_code == 409 and response.json()["error"]["code"] == "JOB_BUSY"
        assert client.get(f"/jobs/{runner.job_id}/source-review").json() == original
    finally:
        manager.release_read_lease(runner.job_id, lease["lease_id"])


def test_real_standalone_cli_get_works_under_owner_without_server_or_inference(http_env):
    client, manager, runner = http_env
    seed_source(runner, translated=True)
    before = {str(p): p.read_bytes() for p in manager.jobs_root.rglob("*") if p.is_file()}
    script = """import builtins,sys
sys.path.insert(0,sys.argv.pop(1))
original=builtins.__import__
def no_server(name,*a,**kw):
 if name in {'yt2zh.server','fastapi','uvicorn'} or name.startswith('fastapi.'):
  raise AssertionError('CLI imported server dependency')
 return original(name,*a,**kw)
builtins.__import__=no_server
def no_network(event,args):
 if event in {'socket.connect','socket.getaddrinfo'}:raise AssertionError('CLI queried network')
sys.addaudithook(no_network)
import yt2zh.backends.factory as factory
def forbidden(*a,**kw):raise AssertionError('GET constructed backends')
factory.build_backends=forbidden
from yt2zh.cli import main
raise SystemExit(main(sys.argv[1:]))
"""
    process = subprocess.run([sys.executable, "-I", "-B", "-c", script, str(Path(__file__).resolve().parents[1]),
                              "source-review", "get", runner.job_id, "--out", str(manager.jobs_root)],
                             capture_output=True, text=True, timeout=20)
    assert process.returncode == 0, process.stdout + process.stderr
    assert json.loads(process.stdout) == client.get(f"/jobs/{runner.job_id}/source-review").json()
    assert {str(p): p.read_bytes() for p in manager.jobs_root.rglob("*") if p.is_file()} == before
