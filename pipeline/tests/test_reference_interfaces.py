"""Reference selection adapters are strict, read-only until explicit CAS save."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from types import ModuleType

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from yt2zh import cli, cli_commands, reference_audio, review
from yt2zh.schemas import JobOptions
from yt2zh.server import create_app
from yt2zh.storage import StorageError
from yt2zh.task_core import TaskManager
from conftest import make_test_wav


TOKEN = "a" * 64
SELECTION = "b" * 64


def request_body(**updates):
    return {"expected_token": TOKEN, "source": "/synthetic/reference.wav", "start_frame": 16000,
            "end_frame": 32000, "text": "Selected reference.", "selection_token": SELECTION, **updates}


@pytest.mark.parametrize("fields", [
    {"voice_ref_start_frame": 0}, {"voice_ref_end_frame": 1},
    {"voice_ref_start_frame": True, "voice_ref_end_frame": 2},
    {"voice_ref_start_frame": 0, "voice_ref_end_frame": True},
    {"voice_ref_start_frame": "0", "voice_ref_end_frame": 2},
    {"voice_ref_start_frame": 0, "voice_ref_end_frame": "2"},
    {"voice_ref_start_frame": 0.0, "voice_ref_end_frame": 2},
    {"voice_ref_start_frame": -1, "voice_ref_end_frame": 2},
    {"voice_ref_start_frame": 2, "voice_ref_end_frame": 2},
    {"voice_ref_start_frame": 3, "voice_ref_end_frame": 2},
    {"voice_ref_token": "bad"}, {"voice_ref_token": True},
])
def test_job_options_reject_coercion_unpaired_ranges_and_invalid_tokens(fields):
    with pytest.raises(ValidationError):
        JobOptions(voice_ref_path="/synthetic/reference.wav", **fields)


@pytest.mark.parametrize("path", [None, "", "  "])
@pytest.mark.parametrize("fields", [
    {"voice_ref_start_frame": 0, "voice_ref_end_frame": 2}, {"voice_ref_token": TOKEN},
])
def test_job_options_selection_requires_reference_path(path, fields):
    with pytest.raises(ValidationError):
        JobOptions(voice_ref_path=path, **fields)


def test_job_options_unselected_configuration_omits_new_identity_fields():
    value = JobOptions().model_dump()
    assert not {"voice_ref_start_frame", "voice_ref_end_frame", "voice_ref_token"}.intersection(value)
    assert JobOptions.model_validate(value).model_dump() == value


def test_schema_keeps_frame_units_and_leaves_duration_to_file_inspection():
    value = JobOptions(voice_ref_path="/synthetic/reference.wav", voice_ref_start_frame=123,
                       voice_ref_end_frame=960123, voice_ref_token=TOKEN)
    assert value.model_dump()["voice_ref_end_frame"] == 960123
    assert JobOptions.model_validate(value.model_dump()) == value


@pytest.fixture
def http_env(tmp_path):
    app = create_app(tmp_path / "jobs", token="reference-interface-test")
    manager = app.state.manager
    source = tmp_path / "source.wav"
    source.write_bytes(b"ISOLATED-SOURCE")
    runner = manager.create(str(source), JobOptions(mock=True))
    runner.status.state = "done"
    runner._save()
    with TestClient(app, headers={"X-YT2ZH-Token": "reference-interface-test"}) as client:
        yield client, manager, runner


@pytest.mark.parametrize("method", ["get", "put"])
def test_http_settings_requires_session_authentication(http_env, method):
    client, _, runner = http_env
    kwargs = {"headers": {"X-YT2ZH-Token": "wrong"}}
    if method == "put": kwargs["json"] = request_body()
    assert getattr(client, method)(f"/jobs/{runner.job_id}/reference-settings", **kwargs).status_code == 401


def test_http_reference_get_delegates_only_to_read_query(http_env, monkeypatch):
    client, manager, runner = http_env
    calls = []
    expected = {"schema_version": 1, "job_id": runner.job_id, "token": TOKEN}
    monkeypatch.setattr(manager, "get_reference_settings", lambda job: calls.append(job) or expected, raising=False)
    monkeypatch.setattr(manager, "get", lambda *a: pytest.fail("query constructed a runner"))
    response = client.get(f"/jobs/{runner.job_id}/reference-settings")
    assert response.status_code == 200 and response.json() == expected
    assert calls == [runner.job_id]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("text", ["Selected reference.", "", None])
def test_http_save_forwards_exact_range_tokens_and_text_without_start(http_env, monkeypatch, text):
    client, manager, runner = http_env
    calls = []
    monkeypatch.setattr(manager, "replace_reference", lambda *a, **kw: calls.append((a, kw)) or {"token": SELECTION}, raising=False)
    monkeypatch.setattr(manager, "start", lambda *a, **kw: pytest.fail("saving reference started inference"))
    body = request_body(text=text)
    response = client.put(f"/jobs/{runner.job_id}/reference-settings", json=body)
    assert response.status_code == 200 and response.json() == {"token": SELECTION}
    assert calls == [((runner.job_id,), body)]
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("change", [
    {"expected_token": "bad"}, {"selection_token": True}, {"source": 12},
    {"start_frame": True}, {"end_frame": "32000"}, {"start_frame": 0.0},
    {"start_frame": -1}, {"start_frame": 32000}, {"end_frame": 0},
    {"text": 12}, {"text": "x" * 4097}, {"retry_unknown": True},
])
def test_http_save_rejects_invalid_shapes_before_core(http_env, monkeypatch, change):
    client, manager, runner = http_env
    monkeypatch.setattr(manager, "replace_reference", lambda *a, **kw: pytest.fail("invalid shape reached mutation"), raising=False)
    response = client.put(f"/jobs/{runner.job_id}/reference-settings", json=request_body(**change))
    assert response.status_code == 422 and response.json()["error"]["code"] == "REFERENCE_INVALID"
    assert "/synthetic/reference.wav" not in response.text


@pytest.mark.parametrize("missing", ["expected_token", "selection_token", "source", "start_frame", "end_frame"])
def test_http_save_requires_both_bindings_and_explicit_range(http_env, missing):
    client, _, runner = http_env
    body = request_body(); del body[missing]
    assert client.put(f"/jobs/{runner.job_id}/reference-settings", json=body).status_code == 422


@pytest.mark.parametrize("failure,status,code", [
    (review.ReviewError("REFERENCE_CONFLICT", "reference changed"), 409, "REFERENCE_CONFLICT"),
    (StorageError("JOB_BUSY", "leased"), 409, "JOB_BUSY"),
    (KeyError("missing"), 404, "NOT_FOUND"),
])
def test_http_save_keeps_shared_conflict_and_lease_errors(http_env, monkeypatch, failure, status, code):
    client, manager, runner = http_env
    def fail(*a, **kw): raise failure
    monkeypatch.setattr(manager, "replace_reference", fail, raising=False)
    response = client.put(f"/jobs/{runner.job_id}/reference-settings", json=request_body())
    assert response.status_code == status and response.json()["error"]["code"] == code


@pytest.mark.parametrize("selection", [{}, {"start_frame": 48000, "end_frame": 96000}])
def test_http_inspection_forwards_frames_and_cancellation_without_task(http_env, monkeypatch, selection):
    client, manager, _ = http_env
    calls = []
    async def inspect(source, is_disconnected, **kwargs):
        calls.append((source, callable(is_disconnected), kwargs)); return {"usable": True, "selection": {"token": SELECTION}}
    monkeypatch.setattr(reference_audio, "inspect_reference_async", inspect)
    monkeypatch.setattr(manager, "create", lambda *a, **kw: pytest.fail("preview created a task"))
    response = client.post("/media/reference-inspect", json={"source": "/synthetic/reference.wav", **selection})
    assert response.status_code == 200 and response.json()["selection"]["token"] == SELECTION
    assert calls == [("/synthetic/reference.wav", True, selection)]
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("selection", [
    {"start_frame": 0}, {"end_frame": 1}, {"start_frame": True, "end_frame": 2},
    {"start_frame": 0, "end_frame": "2"}, {"start_frame": -1, "end_frame": 2},
    {"start_frame": 2, "end_frame": 2}, {"start_frame": 3, "end_frame": 2},
])
def test_http_inspection_rejects_invalid_range_without_reading_file(http_env, monkeypatch, selection):
    client, _, _ = http_env
    async def forbidden(*a, **kw): pytest.fail("invalid preview opened source")
    monkeypatch.setattr(reference_audio, "inspect_reference_async", forbidden)
    response = client.post("/media/reference-inspect", json={"source": "/private/not-read.wav", **selection})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "MEDIA_INSPECTION_REQUEST_INVALID"
    assert "/private/not-read.wav" not in response.text


@pytest.fixture
def cli_job(tmp_path):
    root = tmp_path / "jobs"
    with TaskManager(root) as manager:
        source = tmp_path / "source.wav"; source.write_bytes(b"ISOLATED-SOURCE")
        runner = manager.create(str(source), JobOptions(mock=True))
        runner.status.state = "done"; runner._save()
        job_id = runner.job_id
    return root, job_id


def test_cli_get_uses_repository_and_shared_pure_query_without_owner(cli_job, monkeypatch, capsys):
    import yt2zh
    root, job = cli_job
    before = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    calls = []
    module = ModuleType("yt2zh.reference_settings")
    module.get_settings = lambda folder, record: calls.append((folder, record["job_id"])) or {"token": TOKEN}
    monkeypatch.setitem(sys.modules, "yt2zh.reference_settings", module)
    monkeypatch.setattr(yt2zh, "reference_settings", module, raising=False)
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a, **kw: pytest.fail("query acquired writer"))
    assert cli.main(["reference", "get", job, "--out", str(root)]) == 0
    assert json.loads(capsys.readouterr().out) == {"token": TOKEN}
    assert calls == [(root / job, job)]
    assert {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


def test_cli_inspect_does_not_construct_repository_owner_or_backend(tmp_path, monkeypatch, capsys):
    root = tmp_path / "not-created"
    calls = []
    monkeypatch.setattr(cli_commands, "TaskRepository", lambda *a: pytest.fail("preview queried task root"))
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a: pytest.fail("preview acquired writer"))
    monkeypatch.setattr(reference_audio, "inspect_reference", lambda source, **kw: calls.append((source, kw)) or {"selection": {"token": SELECTION}})
    assert cli.main(["reference", "inspect", "/synthetic/reference.wav", "--out", str(root),
                     "--start-frame", "16000", "--end-frame", "32000"]) == 0
    assert calls == [("/synthetic/reference.wav", {"start_frame": 16000, "end_frame": 32000})]
    assert json.loads(capsys.readouterr().out)["selection"]["token"] == SELECTION and not root.exists()


@pytest.mark.parametrize("text_args,text", [([], None), (["--text", ""], ""), (["--text", "Selected text."], "Selected text.")])
def test_cli_set_calls_shared_save_once_without_resume(cli_job, monkeypatch, capsys, text_args, text):
    root, job = cli_job
    calls = []
    class Writer:
        def __init__(self, folder): calls.append(("owner", folder))
        def __enter__(self): return self
        def __exit__(self, *args): calls.append(("closed",))
        def replace_reference(self, *args, **kwargs): calls.append((args, kwargs)); return {"token": SELECTION}
    monkeypatch.setattr(cli_commands, "TaskManager", Writer)
    assert cli.main(["reference", "set", job, "--out", str(root), "--source", "/synthetic/reference.wav",
                     "--token", TOKEN, "--selection-token", SELECTION, "--start-frame", "16000", "--end-frame", "32000", *text_args]) == 0
    assert calls == [("owner", root), ((job,), request_body(text=text)), ("closed",)]
    assert json.loads(capsys.readouterr().out) == {"token": SELECTION}


@pytest.mark.parametrize("action,extra", [
    ("get", ["--text", "draft"]), ("get", ["--start-frame", "0", "--end-frame", "1"]),
    ("inspect", ["--token", TOKEN]), ("inspect", ["--source", "/unused.wav"]),
    ("inspect", ["--start-frame", "0"]), ("inspect", ["--start-frame", "2", "--end-frame", "1"]),
    ("set", []), ("set", ["--token", TOKEN, "--selection-token", SELECTION]),
])
def test_cli_invalid_action_fails_before_any_task_or_file_read(tmp_path, monkeypatch, capsys, action, extra):
    def forbidden(*a, **kw): pytest.fail("invalid action entered task or PCM access")
    monkeypatch.setattr(cli_commands, "TaskRepository", forbidden)
    monkeypatch.setattr(cli_commands, "TaskManager", forbidden)
    monkeypatch.setattr(reference_audio, "inspect_reference", forbidden)
    assert cli.main(["reference", action, "value", "--out", str(tmp_path / "not-created"), *extra]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CONFIG_INVALID"


@pytest.mark.parametrize("config", [False, True])
def test_cli_run_passes_validated_reference_selection_with_or_without_config(tmp_path, config):
    args = ["run", "/synthetic/source.wav", "--mock", "--voice-ref-path", "/synthetic/reference.wav",
            "--voice-ref-start-frame", "16000", "--voice-ref-end-frame", "32000", "--voice-ref-token", SELECTION]
    if config:
        path = tmp_path / "options.json"; path.write_text(json.dumps(JobOptions(mock=True).model_dump()))
        args += ["--config", str(path)]
    options = cli_commands.options_from_args(cli.build_parser().parse_args(args))
    assert options.voice_ref_path == "/synthetic/reference.wav"
    assert (options.voice_ref_start_frame, options.voice_ref_end_frame, options.voice_ref_token) == (16000, 32000, SELECTION)


def inventory(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_http_actual_get_inspect_save_and_cli_query_preserve_sources_outputs_and_no_inference(http_env, tmp_path, monkeypatch, capsys):
    from yt2zh import reference_settings
    client, manager, runner = http_env
    source = make_test_wav(runner.job_dir / "01_source.wav", seconds=3)
    retained = {"01_source.wav": source.read_bytes(), "03_transcript.json": b"ORIGINAL-ASR",
                "04_translation.json": b"UNVERIFIED-OLD-TRANSLATION", "07_output.wav": b"UNVERIFIED-OLD-OUTPUT"}
    for name, contents in retained.items(): (runner.job_dir / name).write_bytes(contents)
    before = inventory(runner.job_dir)
    monkeypatch.setattr(manager, "backend_factory", lambda *a: pytest.fail("reference operation constructed backends"))
    monkeypatch.setattr(manager, "start", lambda *a, **kw: pytest.fail("reference save started inference"))
    route = f"/jobs/{runner.job_id}/reference-settings"
    current = client.get(route)
    assert current.status_code == 200 and current.json()["source_audio_path"] == str(source)
    inspected = client.post("/media/reference-inspect", json={"source": str(source), "start_frame": 16000, "end_frame": 32000})
    assert inspected.status_code == 200 and inspected.json()["usable"]
    assert inventory(runner.job_dir) == before
    selection = inspected.json()["selection"]
    body = request_body(expected_token=current.json()["token"], source=str(source), selection_token=selection["token"])
    saved = client.put(route, json=body)
    assert saved.status_code == 200
    result = saved.json()
    assert result["token"] != current.json()["token"]
    snapshot = Path(result["voice_ref_path"])
    assert snapshot.parent == runner.job_dir / ".reference-inputs"
    assert (result["voice_ref_start_frame"], result["voice_ref_end_frame"]) == (0, 16000)
    assert reference_audio.inspect_reference(str(snapshot))["selection"]["pcm_sha256"] == selection["pcm_sha256"]
    assert all((runner.job_dir / name).read_bytes() == contents for name, contents in retained.items())
    assert list((runner.job_dir / ".reference-history").glob("outputs-*/07_output.wav"))[0].read_bytes() == retained["07_output.wav"]
    assert result == reference_settings.get_settings(runner.job_dir, manager.repository.read(runner.job_id))
    after = inventory(runner.job_dir)
    assert client.put(route, json=body).status_code == 409 and inventory(runner.job_dir) == after
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *a, **kw: pytest.fail("CLI GET acquired owner while HTTP owner held"))
    assert cli.main(["reference", "get", runner.job_id, "--out", str(manager.jobs_root)]) == 0
    assert json.loads(capsys.readouterr().out) == result and inventory(runner.job_dir) == after


@pytest.mark.parametrize("blocked", ["lease", "source_changed", "translation_changed"])
def test_http_actual_conflicts_keep_original_configuration_and_all_task_bytes(http_env, tmp_path, blocked):
    client, manager, runner = http_env
    source = make_test_wav(tmp_path / "reference.wav", seconds=3)
    route = f"/jobs/{runner.job_id}/reference-settings"
    current = client.get(route).json()
    selection = client.post("/media/reference-inspect", json={"source": str(source), "start_frame": 16000, "end_frame": 32000}).json()["selection"]
    lease = None
    if blocked == "lease":
        lease = manager.acquire_read_lease(runner.job_id)
    elif blocked == "source_changed":
        with source.open("r+b") as stream:
            stream.seek(44 + 32000); stream.write(b"\x01\x02")
    else:
        (runner.job_dir / "04_translation.json").write_bytes(b"translation-changed-after-preview")
    before = inventory(runner.job_dir)
    response = client.put(route, json=request_body(expected_token=current["token"], source=str(source), selection_token=selection["token"]))
    expected = {"lease": "JOB_BUSY", "source_changed": "REFERENCE_SELECTION_CHANGED", "translation_changed": "REFERENCE_CONFLICT"}[blocked]
    assert response.status_code == 409 and response.json()["error"]["code"] == expected
    assert inventory(runner.job_dir) == before
    if lease: manager.release_read_lease(runner.job_id, lease["lease_id"])


def test_cli_actual_preview_save_get_parity_and_stale_conflict_exit(cli_job, tmp_path, monkeypatch, capsys):
    root, job = cli_job
    source = make_test_wav(tmp_path / "reference.wav", seconds=3)
    monkeypatch.setattr(TaskManager, "start", lambda *a, **kw: pytest.fail("CLI reference save started task"))
    assert cli.main(["reference", "get", job, "--out", str(root)]) == 0
    current = json.loads(capsys.readouterr().out)
    assert cli.main(["reference", "inspect", str(source), "--start-frame", "16000", "--end-frame", "32000"]) == 0
    selection = json.loads(capsys.readouterr().out)["selection"]
    args = ["reference", "set", job, "--out", str(root), "--source", str(source), "--start-frame", "16000", "--end-frame", "32000",
            "--token", current["token"], "--selection-token", selection["token"]]
    original = source.read_bytes()
    assert cli.main(args) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["voice_ref_text"] is None and saved["voice_ref_start_frame"] == 0
    assert source.read_bytes() == original
    before = inventory(root / job)
    assert cli.main(args) == 3
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "REFERENCE_CONFLICT"
    assert inventory(root / job) == before
