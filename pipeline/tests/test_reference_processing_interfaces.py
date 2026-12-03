"""S4 adapters preserve explicit consent, CAS and owner-free preview semantics."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest

from yt2zh import cli, cli_commands, reference_audio, reference_processing, review, wavutil
from yt2zh.task_core import preview_reference_processing
from test_reference_interfaces import TOKEN, SELECTION, cli_job, http_env, request_body
from test_reference_settings import task, selected, tree


RECIPE = {"version": 1, "normalize_peak": True, "trim_edges": False}


def processing_body(**updates):
    return {**request_body(), "recipe": dict(RECIPE), **updates}


@pytest.mark.parametrize("path", ["reference-processing/preview", "reference-processing", "reference-processing/undo"])
def test_processing_http_requires_auth(http_env, path):
    client, _, runner = http_env
    assert client.post(f"/jobs/{runner.job_id}/{path}", json={},
                       headers={"X-YT2ZH-Token": "wrong"}).status_code == 401


@pytest.mark.parametrize("action,method", [("preview", "preview_reference_processing"),
    ("save", "save_reference_processing"), ("undo", "undo_reference_processing")])
def test_processing_http_delegates_once_with_no_store(http_env, monkeypatch, action, method):
    client, manager, runner = http_env
    body = {"expected_token": TOKEN} if action == "undo" else processing_body()
    if action == "save": body["preview_token"] = SELECTION
    calls = []
    monkeypatch.setattr(manager, method, lambda job, **kw: calls.append((job, kw)) or {"ok": True})
    suffix = "/preview" if action == "preview" else "/undo" if action == "undo" else ""
    response = client.post(f"/jobs/{runner.job_id}/reference-processing{suffix}", json=body)
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert calls == [(runner.job_id, body)]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_http_actual_preview_save_undo_preserves_task_until_explicit_commit(http_env,tmp_path,monkeypatch):
    client,manager,runner=http_env
    audio=tmp_path/"reference.wav"
    wavutil.write_wav(audio,wavutil.sine(3))
    settings=client.get(f"/jobs/{runner.job_id}/reference-settings").json()
    inspected=client.post("/media/reference-inspect",json={"source":str(audio),"start_frame":0,"end_frame":48000}).json()
    body=processing_body(source=str(audio),start_frame=0,end_frame=48000,
                         selection_token=inspected["selection"]["token"],expected_token=settings["token"])
    before=tree(runner.job_dir)
    monkeypatch.setattr(manager,"start",lambda *a,**kw:pytest.fail("reference started task"))
    monkeypatch.setattr(manager,"backend_factory",lambda *a:pytest.fail("reference constructed provider"))
    response=client.post(f"/jobs/{runner.job_id}/reference-processing/preview",json=body)
    assert response.status_code==200 and response.json()["changes_audio"]
    assert tree(runner.job_dir)==before
    saved=client.post(f"/jobs/{runner.job_id}/reference-processing",json={**body,"preview_token":response.json()["token"]})
    assert saved.status_code==200 and saved.json()["processing"]
    undone=client.post(f"/jobs/{runner.job_id}/reference-processing/undo",json={"expected_token":saved.json()["token"]})
    assert undone.status_code==200 and undone.json()["processing"] is None
    assert audio.is_file() and not manager.threads


@pytest.mark.parametrize("change", [
    {"recipe": {}}, {"recipe": {**RECIPE, "version": True}}, {"recipe": {**RECIPE, "version": "1"}},
    {"recipe": {**RECIPE, "version": 2}}, {"recipe": {**RECIPE, "normalize_peak": 1}},
    {"recipe": {**RECIPE, "trim_edges": "false"}}, {"recipe": {**RECIPE, "denoise": True}},
    {"recipe": {"version": 1, "normalize_peak": True}}, {"start_frame": True},
    {"end_frame": "32000"}, {"expected_token": "bad"}, {"selection_token": True},
    {"text": 123}, {"text": "x" * 4097}, {"preview_token": TOKEN}, {"confirm": True},
])
def test_processing_preview_strict_shape_is_rejected_before_core(http_env, monkeypatch, change):
    client, manager, runner = http_env
    monkeypatch.setattr(manager, "preview_reference_processing", lambda *a, **kw: pytest.fail("invalid preview reached core"))
    response = client.post(f"/jobs/{runner.job_id}/reference-processing/preview", json=processing_body(**change))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "REFERENCE_PROCESSING_INVALID"
    assert "/synthetic/reference.wav" not in response.text


@pytest.mark.parametrize("extra", [{"preview_token": True}, {}, {"preview_token": "bad"},
                                    {"preview_token": TOKEN, "retry_unknown": True}])
def test_processing_save_requires_strict_preview_token(http_env, extra):
    client, _, runner = http_env
    response = client.post(f"/jobs/{runner.job_id}/reference-processing", json=processing_body(**extra))
    assert response.status_code == 422 and response.json()["error"]["code"] == "REFERENCE_PROCESSING_INVALID"


@pytest.mark.parametrize("body", [{}, {"expected_token": True}, {"expected_token": "bad"},
                                  {"expected_token": TOKEN, "recipe": RECIPE}])
def test_processing_undo_rejects_extra_or_missing_fields(http_env, body):
    client, _, runner = http_env
    assert client.post(f"/jobs/{runner.job_id}/reference-processing/undo", json=body).status_code == 422


def test_generated_reference_get_is_pure_repository_query(task, monkeypatch):
    manager, runner, _ = task
    before = tree(runner.job_dir)
    monkeypatch.setattr(manager, "get", lambda *a: pytest.fail("read constructed runner"))
    monkeypatch.setattr(manager, "backend_factory", lambda *a: pytest.fail("read constructed backend"))
    expected = reference_audio.task_reference(runner.job_dir)
    assert manager.get_reference(runner.job_id) == expected
    with pytest.raises(KeyError): manager.get_reference("000000000000")
    assert tree(runner.job_dir) == before


def test_preview_read_only_and_rechecks_repository_after_processing(task, monkeypatch):
    manager, runner, _ = task
    arguments = {**selected(task), "recipe": RECIPE}
    before = tree(runner.job_dir)
    monkeypatch.setattr(manager, "get", lambda *a: pytest.fail("preview constructed runner"))
    candidate = manager.preview_reference_processing(runner.job_id, **arguments)
    assert candidate["scope"] == "reference_processing_preview_not_voice_quality" and candidate["changes_audio"]
    assert tree(runner.job_dir) == before
    original = reference_processing.preview
    def changed(*a, **kw):
        result = original(*a, **kw)
        runner.options.clone_voice = not runner.options.clone_voice
        runner._save()
        return result
    monkeypatch.setattr(reference_processing, "preview", changed)
    with pytest.raises(review.ReviewError) as caught:
        preview_reference_processing(manager.repository,runner.job_id,**arguments)
    assert caught.value.code == "REFERENCE_CONFLICT"


def cli_selection(root, job, recipe):
    return [job,"--out",str(root),"--source","/synthetic/reference.wav","--start-frame","16000",
            "--end-frame","32000","--token",TOKEN,"--selection-token",SELECTION,"--recipe",str(recipe)]


@pytest.fixture
def recipe_file(tmp_path):
    path = tmp_path / "recipe.json"
    path.write_text(json.dumps(RECIPE))
    return path


@pytest.mark.parametrize("action,extra", [
    ("get",["--recipe","unused.json"]), ("inspect",["--confirm"]),
    ("set",["--confirm"]), ("process-preview",[]), ("process",[]), ("undo",[]),
    ("undo",["--token",TOKEN,"--confirm","--source","/unused.wav"]),
    ("undo",["--token",TOKEN,"--confirm","--preview-token",SELECTION]),
])
def test_processing_cli_invalid_actions_fail_before_task_or_audio_read(tmp_path, monkeypatch, capsys, action, extra):
    def forbidden(*a, **kw): pytest.fail("invalid action entered repository/writer/file read")
    monkeypatch.setattr(cli_commands,"TaskRepository",forbidden)
    monkeypatch.setattr(cli_commands,"TaskManager",forbidden)
    monkeypatch.setattr(cli_commands,"read_json_file",forbidden)
    monkeypatch.setattr(reference_audio,"inspect_reference",forbidden)
    assert cli.main(["reference",action,"value","--out",str(tmp_path / "absent"),*extra]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CONFIG_INVALID"


@pytest.mark.parametrize("action,extra", [("process-preview",["--confirm"]),
    ("process-preview",["--preview-token",TOKEN]), ("process",[]),
    ("process",["--confirm"]), ("process",["--confirm","--preview-token",TOKEN,"--export-original","x.wav"])])
def test_processing_cli_rejects_wrong_action_arguments_before_recipe_or_task_read(cli_job,recipe_file,monkeypatch,capsys,action,extra):
    root,job = cli_job
    monkeypatch.setattr(cli_commands,"TaskRepository",lambda *a: pytest.fail("invalid action read tasks"))
    monkeypatch.setattr(cli_commands,"read_json_file",lambda *a: pytest.fail("invalid action read recipe"))
    assert cli.main(["reference",action,*cli_selection(root,job,recipe_file),*extra]) == 2
    capsys.readouterr()


@pytest.mark.parametrize("action", ["process","undo"])
def test_processing_cli_writer_calls_only_explicit_shared_action_once(cli_job,recipe_file,monkeypatch,capsys,action):
    root,job = cli_job
    calls=[]
    class Writer:
        def __init__(self,folder): calls.append(("owner",folder))
        def __enter__(self): return self
        def __exit__(self,*a): calls.append(("closed",))
        def save_reference_processing(self,*a,**kw): calls.append(("save",a,kw)); return {"ok":True}
        def undo_reference_processing(self,*a,**kw): calls.append(("undo",a,kw)); return {"ok":True}
    monkeypatch.setattr(cli_commands,"TaskManager",Writer)
    args = cli_selection(root,job,recipe_file)+["--preview-token",TOKEN,"--confirm"] if action=="process" else [job,"--out",str(root),"--token",TOKEN,"--confirm"]
    assert cli.main(["reference",action,*args]) == 0
    expected = {**request_body(text=None),"recipe":RECIPE,"preview_token":TOKEN} if action=="process" else {"expected_token":TOKEN}
    assert calls == [("owner",root),("save" if action=="process" else "undo",(job,),expected),("closed",)]
    assert json.loads(capsys.readouterr().out) == {"ok":True}


def test_processing_cli_preview_has_no_owner_and_exports_verified_new_wavs(task,tmp_path,recipe_file,monkeypatch,capsys):
    manager,runner,_ = task
    arguments = {**selected(task),"recipe":RECIPE}
    root,job = manager.jobs_root,runner.job_id
    before = tree(root)
    monkeypatch.setattr(cli_commands,"TaskManager",lambda *a: pytest.fail("preview acquired writer"))
    dest1,dest2 = tmp_path / "original.wav",tmp_path / "processed.wav"
    args = ["reference","process-preview",job,"--out",str(root),"--source",arguments["source"],
        "--start-frame",str(arguments["start_frame"]),"--end-frame",str(arguments["end_frame"]),
        "--token",arguments["expected_token"],"--selection-token",arguments["selection_token"],
        "--text",arguments["text"],"--recipe",str(recipe_file),"--export-original",str(dest1),"--export-processed",str(dest2)]
    assert cli.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert tree(root) == before
    for key,path in (("original",dest1),("processed",dest2)):
        assert path.read_bytes() == base64.b64decode(result[key]["wav_base64"],validate=True)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == result[key]["wav_sha256"]
    old = dest1.read_bytes()
    assert cli.main(args) == 2
    capsys.readouterr()
    assert dest1.read_bytes() == old and tree(root) == before


def test_cli_actual_process_and_undo_do_not_start_pipeline(cli_job,tmp_path,recipe_file,capsys):
    from yt2zh import reference_settings
    from yt2zh.task_repository import TaskRepository
    root,job=cli_job
    source=tmp_path/"reference.wav"; wavutil.write_wav(source,wavutil.sine(3))
    inspection=reference_audio.inspect_reference(str(source),start_frame=0,end_frame=48000)
    settings=reference_settings.get_settings(root/job,TaskRepository(root).read(job))
    args=[job,"--out",str(root),"--source",str(source),"--start-frame","0","--end-frame","48000",
          "--token",settings["token"],"--selection-token",inspection["selection"]["token"],"--recipe",str(recipe_file)]
    before=tree(root/job)
    assert cli.main(["reference","process-preview",*args])==0
    candidate=json.loads(capsys.readouterr().out)
    assert tree(root/job)==before
    assert cli.main(["reference","process",*args,"--preview-token",candidate["token"],"--confirm"])==0
    result=json.loads(capsys.readouterr().out)
    assert result["processing"] and not (root/job/"request_attempts.json").exists()
    assert cli.main(["reference","undo",job,"--out",str(root),"--token",result["token"],"--confirm"])==0
    result=json.loads(capsys.readouterr().out)
    assert result["processing"] is None and not (root/job/"request_attempts.json").exists()


@pytest.mark.parametrize("destination", ["existing","task-root","symlink","same"])
def test_candidate_export_preflight_never_overwrites_or_writes_task_root(task,tmp_path,destination):
    manager,runner,_ = task
    candidate = manager.preview_reference_processing(runner.job_id,**selected(task),recipe=RECIPE)
    target = tmp_path / "copy.wav"
    second = tmp_path / "second.wav"
    if destination=="existing": target.write_bytes(b"keep")
    elif destination=="task-root": target = runner.job_dir / "new.wav"
    elif destination=="symlink":
        alias = tmp_path / "alias"; alias.symlink_to(tmp_path,target_is_directory=True); target=alias / "new.wav"
    else: second=target
    before=tree(tmp_path)
    with pytest.raises(ValueError): cli_commands.export_reference_candidates(manager.jobs_root,candidate,target,second)
    assert tree(tmp_path) == before


def test_candidate_export_verifies_both_hashes_before_first_publish(task,tmp_path):
    manager,runner,_ = task
    candidate = manager.preview_reference_processing(runner.job_id,**selected(task),recipe=RECIPE)
    candidate["processed"]["wav_sha256"] = "0" * 64
    first,second=tmp_path / "first.wav",tmp_path / "second.wav"
    with pytest.raises(ValueError): cli_commands.export_reference_candidates(manager.jobs_root,candidate,first,second)
    assert not first.exists() and not second.exists()
