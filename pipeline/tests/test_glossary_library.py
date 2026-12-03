"""Workspace glossary CAS and explicit per-task application."""
from __future__ import annotations

import json
import stat

from fastapi.testclient import TestClient
import pytest

from yt2zh import cli, review
from yt2zh.glossary_library import FILENAME, GlossaryLibrary, decode_document, get_task_glossary
from yt2zh.schemas import JobOptions
from yt2zh.server import create_app


NEURAL = {"en": "neural network", "zh": "神经网络"}
WRONG = {"en": "neural network", "zh": "神经网"}
DESCENT = {"en": "gradient descent", "zh": "梯度下降"}


def test_library_compare_and_swap_and_portable_export(tmp_path):
    root = tmp_path / "jobs"
    library = GlossaryLibrary(root)
    empty = library.get()
    assert not root.exists()
    added = library.save(empty["revision"], [NEURAL, DESCENT], [WRONG, NEURAL])
    assert added["entries"] == [DESCENT, NEURAL]
    assert added["dismissed"] == [WRONG]
    assert stat.S_IMODE((root / FILENAME).stat().st_mode) == 0o600
    assert library.save(added["revision"], [NEURAL, DESCENT], [WRONG]) == added
    assert library.export_document() == {"version": 1, "entries": [DESCENT, NEURAL], "dismissed": [WRONG]}
    assert [term.model_dump() for term in library.check_snapshot(added["revision"], [NEURAL])] == [NEURAL]

    with pytest.raises(review.ReviewError, match="当前术语库"):
        library.check_snapshot(added["revision"], [WRONG])
    with pytest.raises(review.ReviewError) as error:
        library.save(empty["revision"], [], [])
    assert error.value.code == "GLOSSARY_CONFLICT"

    removed = library.save(added["revision"], [], [])
    assert removed["entries"] == [] and removed["revision"] != empty["revision"]
    with pytest.raises(review.ReviewError) as error:
        library.check_snapshot(added["revision"], [NEURAL])
    assert error.value.code == "GLOSSARY_CONFLICT"


def test_library_rejects_corruption_duplicates_and_unsafe_location(tmp_path):
    library = GlossaryLibrary(tmp_path)
    with pytest.raises(review.ReviewError) as error:
        library.save(library.get()["revision"], [NEURAL, {**WRONG, "en": "NEURAL NETWORK"}], [])
    assert error.value.code == "GLOSSARY_INVALID"
    assert not (tmp_path / FILENAME).exists()
    with pytest.raises(review.ReviewError):
        decode_document(b'{"version":1,"version":1,"entries":[],"dismissed":[]}')
    original = library.get()["revision"]
    invalid = b'{"entries":[]}'
    (tmp_path / FILENAME).write_bytes(invalid)
    with pytest.raises(review.ReviewError) as error:
        library.save(original, [NEURAL], [])
    assert error.value.code == "GLOSSARY_STORAGE_ERROR"
    assert (tmp_path / FILENAME).read_bytes() == invalid


def _task(folder, *, origin="automatic"):
    folder.mkdir(parents=True, exist_ok=True)
    segment = {"id": 1, "text": "A neural network.", "start": 0.0, "end": 1.0}
    review.atomic_json(folder / "03_transcript.json", {"segments": [segment]})
    review.atomic_json(folder / review.TRANSLATION,
                       {"segments": [{**segment, "text_zh": "一个神经网络。"}],
                        "terms": {"glossary_origin": origin, "terms": [NEURAL]}})


def test_task_candidates_track_exact_effective_source_and_origin(tmp_path):
    _task(tmp_path)
    record = {"options": {}, "state": "done", "job_id": "a" * 12}
    initial = get_task_glossary(tmp_path, record)
    assert initial["entries"] == [] and initial["candidates"] == [NEURAL] and initial["can_edit"]
    transcript = {"segments": [{"id": 1, "text": "Different text", "start": 0.0, "end": 1.0}]}
    review.atomic_json(tmp_path / "03_transcript.json", transcript)
    changed = get_task_glossary(tmp_path, record)
    assert changed["candidates"] == [] and changed["token"] != initial["token"]
    _task(tmp_path, origin="manual")
    assert get_task_glossary(tmp_path, record)["candidates"] == []


def test_http_explicit_apply_and_clear_snapshot_keeps_translation_and_other_tasks(tmp_path, monkeypatch):
    app = create_app(tmp_path / "jobs", token="glossary-test")
    manager = app.state.manager
    source = tmp_path / "source.wav"
    source.write_bytes(b"isolated source")
    runner = manager.create(str(source), JobOptions(mock=True))
    peer = manager.create(str(source), JobOptions(mock=True))
    for job in (runner, peer):
        job.status.state = "done"
        job._save()
        _task(job.job_dir)
    original_translation = (runner.job_dir / review.TRANSLATION).read_bytes()
    original_peer = (peer.job_dir / "job.json").read_bytes()
    monkeypatch.setattr(manager, "start", lambda *args, **kwargs: pytest.fail("glossary save started inference"))
    task_route = f"/jobs/{runner.job_id}/glossary"
    with TestClient(app, headers={"X-YT2ZH-Token": "glossary-test"}) as client:
        assert client.get("/glossary", headers={"X-YT2ZH-Token": "wrong"}).status_code == 401
        empty = client.get("/glossary").json()
        result = client.put("/glossary", json={"expected_revision": empty["revision"], "entries": [NEURAL], "dismissed": []})
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        library = result.json()
        task = client.get(task_route).json()
        assert task["entries"] == [] and task["candidates"] == [NEURAL]
        body = {"expected_token": task["token"], "library_revision": library["revision"], "entries": [NEURAL]}
        invalid = client.put(task_route, json={**body, "retry_unknown": True})
        assert invalid.status_code == 422 and invalid.json()["error"]["code"] == "GLOSSARY_INVALID"
        applied = client.put(task_route, json=body)
        assert applied.status_code == 200 and applied.json()["entries"] == [NEURAL]
        assert client.put(task_route, json=body).json()["error"]["code"] == "GLOSSARY_TASK_CONFLICT"
        replaced = client.put("/glossary", json={"expected_revision": library["revision"], "entries": [DESCENT], "dismissed": []})
        assert replaced.status_code == 200
        assert client.get(task_route).json() == applied.json()
        cleared = client.put(task_route, json={"expected_token": applied.json()["token"],
                             "library_revision": replaced.json()["revision"], "entries": []})
        assert cleared.status_code == 200 and cleared.json()["entries"] == []
        assert (runner.job_dir / review.TRANSLATION).read_bytes() == original_translation
        assert (peer.job_dir / "job.json").read_bytes() == original_peer


def test_cli_round_trips_portable_library_without_task_owner(tmp_path, capsys):
    root = tmp_path / "jobs"
    input_path = tmp_path / "terms.json"
    portable = {"version": 1, "entries": [NEURAL], "dismissed": [WRONG]}
    input_path.write_text(json.dumps(portable), encoding="utf-8")

    def command(*args):
        code = cli.main(["glossary", *args, "--out", str(root)])
        return code, json.loads(capsys.readouterr().out)

    status, initial = command("show")
    assert status == 0 and not root.exists()
    args = ("import", "--file", str(input_path), "--revision", initial["revision"])
    assert command(*args)[0] == 0
    assert command(*args)[0] == 3
    assert command("export") == (0, portable)
    assert not (root / ".task-owner.lock").exists()
