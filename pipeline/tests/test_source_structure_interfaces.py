"""Strict S3 adapters and shared-core guards, without models or native UI."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from types import ModuleType
import sys

import pytest
from fastapi.testclient import TestClient

from yt2zh import cli, cli_commands, review
from yt2zh.schemas import JobOptions, Segment, TranslationArtifact
from yt2zh.server import create_app
from yt2zh.storage import StorageError

SOURCE = "a" * 64
TRANSLATION = "b" * 64
NEXT = "c" * 64
OPS = [{"kind": "split", "id": 1, "split_at": 2, "at": 0.5}]


@pytest.fixture
def http_task(tmp_path):
    app = create_app(tmp_path / "jobs", token="source-structure-fixture")
    manager = app.state.manager
    source = tmp_path / "source.wav"
    source.write_bytes(b"OWNED-STRUCTURE-INTERFACE-FIXTURE")
    runner = manager.create(str(source), JobOptions(mock=True))
    runner.status.state = "done"
    runner._save()
    with TestClient(app, headers={"X-YT2ZH-Token": "source-structure-fixture"}) as client:
        yield client, manager, runner


def payload(translation=TRANSLATION):
    return {"base_revision": SOURCE, "base_translation_revision": translation,
            "base_max_segment_id": 2, "operations": deepcopy(OPS)}


def structure_module(monkeypatch, *, preview=None, save=None):
    # The pure implementation has its own core tests; isolate exact adapter
    # forwarding and reject any accidental construction or mutation here.
    import yt2zh
    module = ModuleType("yt2zh.source_structure")
    module.preview = preview or (lambda *a: {"preview": True})
    module.save = save or (lambda *a: {"revision": NEXT})
    monkeypatch.setitem(sys.modules, "yt2zh.source_structure", module)
    monkeypatch.setattr(yt2zh, "source_structure", module, raising=False)
    return module


@pytest.mark.parametrize("suffix", ["", "/preview"])
def test_structure_http_requires_auth(http_task, suffix):
    client, manager, runner = http_task
    response = client.post(f"/jobs/{runner.job_id}/source-review/structure{suffix}",
                           json=payload(), headers={"X-YT2ZH-Token": "wrong"})
    assert response.status_code == 401


@pytest.mark.parametrize("suffix,method", [("", "save_source_structure"), ("/preview", "get_source_structure_preview")])
@pytest.mark.parametrize("translation", [None, TRANSLATION])
def test_structure_http_forwards_three_bases_and_typed_operations_without_sorting(http_task, monkeypatch, suffix, method, translation):
    client, manager, runner = http_task
    operations = [{"kind": "text", "id": 8, "text": "Eight."},
                  {"kind": "split", "id": 3, "split_at": 2, "at": 0.5},
                  {"kind": "merge", "ids": [8, 3]},
                  {"kind": "retime", "id": 6, "start": 0, "end": 2.5}]
    body = {**payload(translation), "operations": operations}
    calls = []
    monkeypatch.setattr(manager, method, lambda *a: calls.append(a) or {"result": "forwarded"})
    response = client.post(f"/jobs/{runner.job_id}/source-review/structure{suffix}", json=body)
    assert response.status_code == 200 and response.json() == {"result": "forwarded"}
    assert calls == [(runner.job_id, SOURCE, translation, 2, operations)]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


BAD_CHANGES = [
    {"base_revision": "bad"}, {"base_revision": False},
    {"base_translation_revision": "bad"}, {"base_translation_revision": 1},
    {"base_max_segment_id": True}, {"base_max_segment_id": "2"},
    {"base_max_segment_id": 0}, {"base_max_segment_id": 2147483648},
    {"operations": None}, {"operations": {}}, {"operations": [{"kind": "other", "id": 1}]},
    {"operations": [{"kind": "text", "id": True, "text": "text"}]},
    {"operations": [{"kind": "text", "id": "1", "text": "text"}]},
    {"operations": [{"kind": "text", "id": 0, "text": "text"}]},
    {"operations": [{"kind": "text", "id": 1, "text": 5}]},
    {"operations": [{"kind": "text", "id": 1, "text": ""}]},
    {"operations": [{"kind": "text", "id": 1, "text": "x" * 20001}]},
    {"operations": [{"kind": "text", "id": 1, "text": "text", "words": []}]},
    {"operations": [{"kind": "split", "id": 1, "split_at": True, "at": 0.5}]},
    {"operations": [{"kind": "split", "id": 1, "split_at": "2", "at": 0.5}]},
    {"operations": [{"kind": "split", "id": 1, "split_at": 0, "at": 0.5}]},
    {"operations": [{"kind": "split", "id": 1, "split_at": 2, "at": True}]},
    {"operations": [{"kind": "split", "id": 1, "split_at": 2, "at": "0.5"}]},
    {"operations": [{"kind": "merge", "ids": [1, 1]}]},
    {"operations": [{"kind": "merge", "ids": [1, 2, 3]}]},
    {"operations": [{"kind": "merge", "ids": [1, False]}]},
    {"operations": [{"kind": "merge", "ids": [1, 0]}]},
    {"operations": [{"kind": "retime", "id": 1, "start": False, "end": 2}]},
    {"operations": [{"kind": "retime", "id": 1, "start": 0, "end": "2"}]},
    {"operations": [{"kind": "retime", "id": 1, "start": 0, "end": 2, "source_window": {}}]},
    {"operations": [{"kind": "text", "id": 1, "text": "x"}] * 1001}, {"extra": True},
]


@pytest.mark.parametrize("suffix", ["", "/preview"])
@pytest.mark.parametrize("change", BAD_CHANGES)
def test_structure_http_bad_shapes_never_reach_core(http_task, monkeypatch, suffix, change):
    client, manager, runner = http_task
    def forbidden(*a):
        pytest.fail("invalid structure body reached shared core")
    monkeypatch.setattr(manager, "save_source_structure", forbidden)
    monkeypatch.setattr(manager, "get_source_structure_preview", forbidden)
    response = client.post(f"/jobs/{runner.job_id}/source-review/structure{suffix}", json={**payload(), **change})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "SOURCE_STRUCTURE_INVALID"


@pytest.mark.parametrize("suffix", ["", "/preview"])
@pytest.mark.parametrize("field", ["base_revision", "base_translation_revision", "base_max_segment_id", "operations"])
def test_structure_http_requires_explicit_all_bases_including_null_translation(http_task, suffix, field):
    client, manager, runner = http_task
    body = payload(None)
    del body[field]
    response = client.post(f"/jobs/{runner.job_id}/source-review/structure{suffix}", json=body)
    assert response.status_code == 422


@pytest.mark.parametrize("suffix", ["", "/preview"])
@pytest.mark.parametrize("operation", [
    {"kind": "split", "id": 1, "split_at": 2, "at": float("nan")},
    {"kind": "split", "id": 1, "split_at": 2, "at": float("inf")},
    {"kind": "retime", "id": 1, "start": float("-inf"), "end": 2},
    {"kind": "retime", "id": 1, "start": 0, "end": float("nan")},
])
def test_structure_http_nonfinite_times_have_serializable_invalid_envelope(http_task, monkeypatch, suffix, operation):
    client, manager, runner = http_task
    def forbidden(*a):
        pytest.fail("nonfinite time reached source core")
    monkeypatch.setattr(manager, "save_source_structure", forbidden)
    monkeypatch.setattr(manager, "get_source_structure_preview", forbidden)
    response = client.post(f"/jobs/{runner.job_id}/source-review/structure{suffix}",
        content=json.dumps({**payload(), "operations": [operation]}), headers={"content-type": "application/json"})
    assert response.status_code == 422 and response.json()["error"]["code"] == "SOURCE_STRUCTURE_INVALID"


@pytest.mark.parametrize("suffix,method", [("", "save_source_structure"), ("/preview", "get_source_structure_preview")])
@pytest.mark.parametrize("code,status", [("SOURCE_STRUCTURE_CONFLICT", 409), ("SOURCE_STRUCTURE_INVALID", 422),
                                         ("SOURCE_STRUCTURE_NOT_READY", 409)])
def test_structure_http_preserves_business_error_envelope(http_task, monkeypatch, suffix, method, code, status):
    client, manager, runner = http_task
    def fail(*a):
        raise review.ReviewError(code, "fixture", status)
    monkeypatch.setattr(manager, method, fail)
    response = client.post(f"/jobs/{runner.job_id}/source-review/structure{suffix}", json=payload())
    assert response.status_code == status and response.json()["error"]["code"] == code


def test_core_structure_preview_is_repository_only_with_unloaded_task(http_task, monkeypatch):
    client, manager, runner = http_task
    calls = []
    structure_module(monkeypatch, preview=lambda *a: calls.append(a) or {"preview": True})
    def forbidden(*a, **kw):
        pytest.fail("preview acquired owner or runner/backend")
    manager.jobs.pop(runner.job_id)
    monkeypatch.setattr(manager, "get", forbidden)
    monkeypatch.setattr(manager._owner, "assert_current", forbidden)
    monkeypatch.setattr(manager, "backend_factory", forbidden)
    before = {p: p.read_bytes() for p in runner.job_dir.rglob("*") if p.is_file()}
    assert manager.get_source_structure_preview(runner.job_id, SOURCE, None, 2, OPS) == {"preview": True}
    assert calls == [(runner.job_dir, SOURCE, None, 2, OPS, "done")]
    assert before == {p: p.read_bytes() for p in runner.job_dir.rglob("*") if p.is_file()}


@pytest.mark.parametrize("changed", [False, True])
def test_core_structure_save_updates_source_checkpoint_only_after_real_revision_change(http_task, monkeypatch, changed):
    client, manager, runner = http_task
    runner.status.state = "awaiting_review"
    runner.status.review_checkpoint_kind = "source"
    runner._save()
    calls, writes = [], []
    structure_module(monkeypatch, save=lambda *a: calls.append(a) or {"revision": NEXT if changed else SOURCE})
    monkeypatch.setattr(review, "stage_current", lambda *a: True)
    checkpoint = {"token": NEXT, "source_revision": NEXT, "source_revision_number": 1, "glossary_token": SOURCE}
    monkeypatch.setattr(manager.repository, "source_review_checkpoint", lambda job: checkpoint)
    monkeypatch.setattr(runner, "_save", lambda: writes.append(True))
    result = manager.save_source_structure(runner.job_id, SOURCE, None, 2, OPS)
    assert calls == [(runner.job_dir, SOURCE, None, 2, OPS, "awaiting_review")]
    assert len(writes) == int(changed) and result["revision"] == (NEXT if changed else SOURCE)
    if changed:
        assert runner.status.source_review_checkpoint.token == NEXT
        assert not runner.status.source_review_checkpoint.approved
    assert not manager._maintenance and not runner._lock.locked()


@pytest.mark.parametrize("guard", ["lease", "running", "maintenance", "stale_transcribe"])
def test_core_structure_save_keeps_lease_activity_and_source_currency_guards(http_task, monkeypatch, guard):
    client, manager, runner = http_task
    def forbidden(*a):
        pytest.fail("blocked structure save reached mutation producer")
    structure_module(monkeypatch, save=forbidden)
    monkeypatch.setattr(review, "stage_current", lambda *a: guard != "stale_transcribe")
    lease = None
    if guard == "lease":
        lease = manager.acquire_read_lease(runner.job_id)
    elif guard == "running":
        runner.status.state = "running"
    elif guard == "maintenance":
        manager._maintenance.add(runner.job_id)
    try:
        with pytest.raises((StorageError, review.ReviewError)) as error:
            manager.save_source_structure(runner.job_id, SOURCE, None, 2, OPS)
        assert error.value.code == ("SOURCE_STRUCTURE_NOT_READY" if guard == "stale_transcribe" else "JOB_BUSY")
    finally:
        if lease:
            manager.release_read_lease(runner.job_id, lease["lease_id"])
        manager._maintenance.discard(runner.job_id)


def cli_arguments(root, job_id, operations, *, action="structure-preview", translation="null"):
    return ["source-review", action, job_id, "--out", str(root), "--revision", SOURCE,
            "--translation-revision", translation, "--max-segment-id", "2", "--operations", str(operations)]


def test_cli_structure_preview_never_constructs_task_manager(http_task, tmp_path, monkeypatch, capsys):
    client, manager, runner = http_task
    operations = tmp_path / "operations.json"
    operations.write_text(json.dumps(OPS))
    calls = []
    structure_module(monkeypatch, preview=lambda *a: calls.append(a) or {"max_segment_id": 4})
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a: pytest.fail("preview acquired task owner"))
    assert cli.main(cli_arguments(manager.jobs_root, runner.job_id, operations)) == 0
    assert calls == [(runner.job_dir, SOURCE, None, 2, OPS, "done")]
    assert json.loads(capsys.readouterr().out) == {"max_segment_id": 4}


@pytest.mark.parametrize("translation,expected", [("null", None), (TRANSLATION, TRANSLATION)])
def test_cli_structure_commit_explicitly_confirms_then_delegates_to_core(http_task, tmp_path, monkeypatch, capsys, translation, expected):
    client, manager, runner = http_task
    operations = tmp_path / "operations.json"
    operations.write_text(json.dumps(OPS))
    calls = []
    structure_module(monkeypatch, preview=lambda *a: calls.append(("preview", *a)) or {})
    class Writer:
        def __init__(self, root): calls.append(("owner", root))
        def __enter__(self): return self
        def __exit__(self, *a): calls.append(("closed",))
        def save_source_structure(self, *a): calls.append(("save", *a)); return {"revision": NEXT}
        def get(self, *a): pytest.fail("structure commit requested runner")
    monkeypatch.setattr(cli_commands, "TaskManager", Writer)
    args = cli_arguments(manager.jobs_root, runner.job_id, operations, action="structure", translation=translation) + ["--confirm"]
    assert cli.main(args) == 0
    assert calls == [("preview", runner.job_dir, SOURCE, expected, 2, OPS, "done"), ("owner", manager.jobs_root),
                     ("save", runner.job_id, SOURCE, expected, 2, OPS), ("closed",)]
    assert json.loads(capsys.readouterr().out)["revision"] == NEXT


@pytest.mark.parametrize("action,change", [
    ("structure", []), ("structure-preview", ["--confirm"]),
    ("structure-preview", ["--edits", "/unused"]), ("structure-preview", ["--token", SOURCE]),
    ("structure-preview", ["--max-segment-id", "0"]),
    ("structure-preview", ["--max-segment-id", "2147483648"]),
    ("structure-preview", ["--revision", "bad"]),
    ("structure-preview", ["--translation-revision", "bad"]),
])
def test_cli_structure_incomplete_or_mixed_args_fail_before_preview_and_owner(http_task, tmp_path, monkeypatch, capsys, action, change):
    client, manager, runner = http_task
    def forbidden(*a):
        pytest.fail("invalid structure action reached preview/owner")
    structure_module(monkeypatch, preview=forbidden)
    monkeypatch.setattr(cli_commands, "TaskManager", forbidden)
    args = cli_arguments(manager.jobs_root, runner.job_id, tmp_path / "unused.json", action=action) + change
    assert cli.main(args) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CONFIG_INVALID"


@pytest.mark.parametrize("action", ["get", "set", "retranslate", "checkpoint", "continue"])
def test_cli_existing_source_actions_reject_structure_parameters(http_task, monkeypatch, capsys, action):
    client, manager, runner = http_task
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a: pytest.fail("mixed action acquired owner"))
    assert cli.main(["source-review", action, runner.job_id, "--out", str(manager.jobs_root),
                     "--operations", "/unused.json", "--max-segment-id", "2"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CONFIG_INVALID"


@pytest.mark.parametrize("code,status", [("SOURCE_STRUCTURE_CONFLICT", 3), ("SOURCE_STRUCTURE_INVALID", 2),
                                         ("SOURCE_STRUCTURE_NOT_READY", 4)])
def test_cli_structure_preserves_source_error_and_exit(http_task, tmp_path, monkeypatch, capsys, code, status):
    client, manager, runner = http_task
    operations = tmp_path / "operations.json"
    operations.write_text(json.dumps(OPS))
    def fail(*a):
        raise review.ReviewError(code, "fixture")
    structure_module(monkeypatch, preview=fail)
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a: pytest.fail("invalid preview acquired owner"))
    assert cli.main(cli_arguments(manager.jobs_root, runner.job_id, operations)) == status
    assert json.loads(capsys.readouterr().out)["error"]["code"] == code


def test_cli_malformed_operations_fail_before_owner(http_task, tmp_path, monkeypatch, capsys):
    client, manager, runner = http_task
    operations = tmp_path / "operations.json"
    operations.write_text("[")
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a: pytest.fail("malformed operations acquired owner"))
    assert cli.main(cli_arguments(manager.jobs_root, runner.job_id, operations, action="structure") + ["--confirm"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CONFIG_INVALID"


def test_legacy_translation_edit_preserves_stable_nonmonotonic_ids_and_current_order(http_task):
    client, manager, runner = http_task
    rows = [Segment(id=8, start=0, end=1, text="One.", text_zh="一。"),
            Segment(id=9, start=1, end=2, text="Two.", text_zh="二。"),
            Segment(id=2, start=2, end=3, text="Three.", text_zh="三。")]
    review.atomic_json(runner.job_dir / review.TRANSLATION, TranslationArtifact(segments=rows).model_dump())
    rows[0].text_zh = "改后的一。"
    response = client.put(f"/jobs/{runner.job_id}/artifacts/translate", json={"segments": [row.model_dump() for row in rows]})
    assert response.status_code == 200, response.text
    document = review.read_json(runner.job_dir / review.TRANSLATION)
    assert [row["id"] for row in document["segments"]] == [8, 9, 2]
    assert document["segments"][0]["text_zh"] == rows[0].text_zh
    before = (runner.job_dir / review.TRANSLATION).read_bytes()
    altered = [row.model_dump() for row in rows]
    altered[0]["id"], altered[1]["id"] = altered[1]["id"], altered[0]["id"]
    rejected = client.put(f"/jobs/{runner.job_id}/artifacts/translate", json={"segments": altered,
                          "base_revision": review.digest(document)})
    assert rejected.status_code == 422 and (runner.job_dir / review.TRANSLATION).read_bytes() == before


@pytest.mark.parametrize("bad_id", [True, "1", 0, -1, 2147483648])
def test_legacy_translation_id_input_is_strict_positive_integer(http_task, bad_id):
    client, manager, runner = http_task
    response = client.put(f"/jobs/{runner.job_id}/artifacts/translate", json={"segments": [
        {"id": bad_id, "start": 0, "end": 1, "text": "one", "text_zh": "一"}]})
    assert response.status_code == 422
    assert not (runner.job_dir / review.TRANSLATION).exists()
