"""Explicit duration suggestion adapters keep the saved revision and chosen segment IDs."""
import json

from fastapi.testclient import TestClient
import pytest

from yt2zh import cli, cli_commands, review
from yt2zh.schemas import JobOptions
from yt2zh.server import create_app
from yt2zh.task_core import TaskManager


REVISION = "a" * 64
ROUTE = "/jobs/fixture/review/duration-suggestions"


@pytest.fixture
def http(tmp_path):
    app = create_app(tmp_path / "jobs", token="fixture-token")
    with TestClient(app, headers={"X-YT2ZH-Token": "fixture-token"}) as client:
        yield client, app.state.manager


def test_http_preview_delegates_once_and_keeps_saved_revision(http, monkeypatch):
    client, manager = http
    calls = []
    result = {"revision": REVISION, "candidates": []}
    monkeypatch.setattr(manager, "suggest_duration", lambda *args: calls.append(args) or result, raising=False)
    body = {"base_revision": REVISION, "segment_ids": [5, 2]}
    assert client.post(ROUTE, json=body, headers={"X-YT2ZH-Token": "other"}).status_code == 401
    response = client.post(ROUTE, json=body)
    assert response.status_code == 200 and response.json() == result
    assert response.headers["cache-control"] == "no-store"
    assert calls == [("fixture", REVISION, [5, 2])]


@pytest.mark.parametrize("changed", [
    {"base_revision": "wrong"}, {"segment_ids": [False]}, {"segment_ids": ["1"]}, {"segment_ids": []},
    {"segment_ids": [-1]}, {"segment_ids": [1, 1]}, {"segment_ids": list(range(1, 22))}, {"confirm": True},
])
def test_http_invalid_duration_requests_do_not_execute(http, changed, monkeypatch):
    client, manager = http
    monkeypatch.setattr(manager, "suggest_duration", lambda *args: pytest.fail("invalid request reached core"), raising=False)
    body = {"base_revision": REVISION, "segment_ids": [1], **changed}
    assert client.post(ROUTE, json=body).status_code == 422


def test_http_stale_suggestion_preserves_conflict(http, monkeypatch):
    client, manager = http
    def stale(*args):
        raise review.ReviewError("REVIEW_CONFLICT", "修订已变化", 409)
    monkeypatch.setattr(manager, "suggest_duration", stale, raising=False)
    response = client.post(ROUTE, json={"base_revision": REVISION, "segment_ids": [1]})
    assert response.status_code == 409 and response.json()["error"]["code"] == "REVIEW_CONFLICT"


@pytest.fixture
def job(tmp_path):
    root = tmp_path / "jobs"
    with TaskManager(root) as manager:
        source = tmp_path / "source.wav"
        source.write_bytes(b"isolated-adapter-fixture")
        runner = manager.create(str(source), JobOptions(mock=True))
        return root, runner.job_id


@pytest.mark.parametrize("segments", [["5,2"], ["5", "2"]])
def test_cli_preserves_selection_order_and_calls_core_once(job, monkeypatch, capsys, segments):
    root, job_id = job
    calls = []
    def suggest(self, *args):
        calls.append(args)
        return {"revision": REVISION, "candidates": []}
    monkeypatch.setattr(TaskManager, "suggest_duration", suggest, raising=False)
    assert cli.main(["review", "suggest-duration", job_id, "--out", str(root), "--revision", REVISION,
                     "--segments", *segments]) == 0
    assert json.loads(capsys.readouterr().out)["revision"] == REVISION
    assert calls == [(job_id, REVISION, [5, 2])]


@pytest.mark.parametrize("args", [
    [], ["--segments", "1,1"], ["--segments", "0"], ["--segments", "3,"],
    ["--segments", "1", "--confirm"], ["--segments", "1", "--edits", "changes.json"],
])
def test_cli_malformed_request_never_acquires_writer(job, monkeypatch, args):
    root, job_id = job
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a: pytest.fail("invalid request acquired writer"))
    assert cli.main(["review", "suggest-duration", job_id, "--out", str(root), "--revision", REVISION, *args]) == 2
