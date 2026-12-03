"""Standalone CLI behavior in isolated processes with no server dependency."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from yt2zh import wavutil
from yt2zh.schemas import JobOptions
from yt2zh.source_store import FetchedSource, SourceConstraints, SourceStore
from yt2zh.task_repository import TaskRootOwner

PIPELINE = Path(__file__).resolve().parents[1]
ROOT = PIPELINE.parent
MEDIA_BIN = ROOT / "app" / "yt2zh" / "Resources" / "python-runtime" / "bin"
_SCRIPT = """import builtins,sys
original=builtins.__import__
def guarded(name,*args,**kwargs):
 if name=='yt2zh.server' or name=='fastapi' or name.startswith('fastapi.'):
  raise AssertionError('standalone CLI imported a server dependency')
 return original(name,*args,**kwargs)
builtins.__import__=guarded
from yt2zh.cli import main
sys.exit(main(sys.argv[1:]))
"""


def invoke(tmp_path, args, *, timeout=30):
    home, temporary = tmp_path / "isolated-home", tmp_path / "process-tmp"
    home.mkdir(exist_ok=True)
    temporary.mkdir(exist_ok=True)
    env = {"PATH": str(MEDIA_BIN) + os.pathsep + str(Path(sys.executable).parent) + os.pathsep + "/usr/bin:/bin",
           "HOME": str(home), "TMPDIR": str(temporary), "LANG": "en_US.UTF-8", "PYTHONPATH": str(PIPELINE),
           "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1", "YT2ZH_SOURCES_ROOT": str(tmp_path / "sources")}
    return subprocess.run([sys.executable, "-c", _SCRIPT, *map(str, args)], cwd=tmp_path,
                          env=env, capture_output=True, text=True, timeout=timeout)


def payload(process):
    assert process.stdout.strip(), process.stderr
    return json.loads(process.stdout)


def config_file(tmp_path, **changes):
    path = tmp_path / "configuration.json"
    settings = {"asr_max_chars": 120, "translation_max_chars": 120}
    settings.update(changes)
    options = JobOptions(mock=True, clone_voice=False, output="wav", **settings)
    path.write_text(options.model_dump_json())
    return path


def test_source_character_defaults_match_schema_cli_and_direct_adapter():
    from argparse import Namespace
    from yt2zh.cli import build_parser
    from yt2zh.cli_commands import options_from_args

    schema = JobOptions()
    parsed = options_from_args(build_parser().parse_args(["run", "/synthetic.wav", "--backend", "mock"]))
    direct = options_from_args(Namespace(backend="mock"))
    current_payload = JobOptions.model_validate({"config_version": 2, "services": schema.services.model_dump()})
    for options in (schema, parsed, direct, current_payload):
        assert (options.asr_max_chars, options.max_chars_per_line, options.translation_max_chars) == (160, 20, 20)


def test_explicit_twenty_means_characters_not_words():
    from yt2zh.cli import build_parser
    from yt2zh.cli_commands import options_from_args
    from yt2zh.schemas import Segment
    from yt2zh.stages.transcribe import split_segments

    parser = build_parser()
    explicit = options_from_args(parser.parse_args(["run", "/synthetic.wav", "--backend", "mock", "--asr-max-chars", "20"]))
    default = options_from_args(parser.parse_args(["run", "/synthetic.wav", "--backend", "mock"]))
    # No sentence end: the explicit character target still splits, rather than
    # silently becoming a 20-word budget. Complete sentences may use 3x target.
    source = Segment(id=1, start=0, end=10, text="One two three four five")
    parts = split_segments([source], explicit.asr_max_chars)
    assert explicit.asr_max_chars == 20
    assert [part.text for part in parts] == ["One two three four", "five"]
    assert all(len(part.text) <= 20 for part in parts)
    assert " ".join(part.text for part in parts) == source.text
    assert all(not part.words and "ASR_TIMING_ESTIMATED" in part.quality_flags for part in parts)
    assert [part.text for part in split_segments([source], default.asr_max_chars)] == [source.text]
    assert explicit.max_chars_per_line == default.max_chars_per_line == 20
    assert explicit.translation_max_chars == default.translation_max_chars == 20


def test_explicit_source_character_budget_in_current_config_is_not_replaced(tmp_path):
    from yt2zh.cli import build_parser
    from yt2zh.cli_commands import options_from_args

    configuration = config_file(tmp_path, asr_max_chars=20, translation_max_chars=20)
    arguments = build_parser().parse_args(["run", "/synthetic.wav", "--config", str(configuration)])
    assert arguments.asr_max_chars == 160
    options = options_from_args(arguments)
    assert (options.asr_max_chars, options.max_chars_per_line, options.translation_max_chars) == (20, 20, 20)
    assert JobOptions.model_validate_json(options.model_dump_json()).asr_max_chars == 20


@pytest.fixture
def completed_job(tmp_path):
    source = tmp_path / "source.wav"
    wavutil.write_wav(source, wavutil.sine(60))
    root = tmp_path / "jobs"
    process = invoke(tmp_path, ["run", source, "--config", config_file(tmp_path), "--out", root], timeout=60)
    body = payload(process)
    assert process.returncode == 0, (body, process.stderr)
    assert body["job_state"] == "done" and body["result_current"] is True and body["quality_status"] == "pass"
    progress = [json.loads(line) for line in process.stderr.splitlines() if line.startswith("{")]
    assert any(event.get("type") == "stage" for event in progress)
    return root, body["job"]["job_id"], source


def test_real_mock_cli_run_has_json_stdout_and_progress_stderr(completed_job, tmp_path):
    root, job_id, source = completed_job
    process = invoke(tmp_path, ["resume", job_id, "--out", root])
    result = payload(process)
    assert process.returncode == 0 and result["job"]["job_id"] == job_id
    assert result["result_current"] is True and source.exists()
    assert "standalone CLI imported" not in process.stderr


def test_resume_replaces_role_config_and_regenerates_only_downstream(completed_job, tmp_path):
    root, job_id, _ = completed_job
    folder = root / job_id
    saved = json.loads((folder / "job.json").read_text())
    options = JobOptions.model_validate(saved["options"])
    options.services.roles["translate"].model_id = "synthetic-translator-v2"
    replacement = tmp_path / "new-services.json"
    replacement.write_text(options.model_dump_json())
    source_before = ((folder / "01_source.wav").stat().st_ino, (folder / "01_source.wav").read_bytes())
    transcript_before = ((folder / "03_transcript.json").stat().st_ino, (folder / "03_transcript.json").read_bytes())
    receipts_before = json.loads((folder / ".review_receipts.json").read_text())
    process = invoke(tmp_path, ["resume", job_id, "--config", replacement, "--out", root], timeout=60)
    body = payload(process)
    assert process.returncode == 0 and body["result_current"] is True, (body, process.stderr)
    updated = json.loads((folder / "job.json").read_text())
    assert updated["options"]["services"]["roles"]["translate"]["model_id"] == "synthetic-translator-v2"
    assert ((folder / "01_source.wav").stat().st_ino, (folder / "01_source.wav").read_bytes()) == source_before
    assert ((folder / "03_transcript.json").stat().st_ino, (folder / "03_transcript.json").read_bytes()) == transcript_before
    receipts_after = json.loads((folder / ".review_receipts.json").read_text())
    assert receipts_after["stages"]["transcribe"] == receipts_before["stages"]["transcribe"]
    assert receipts_after["stages"]["translate"]["generation"] != receipts_before["stages"]["translate"]["generation"]
    stages = [json.loads(line).get("stage") for line in process.stderr.splitlines()
              if line.startswith("{") and json.loads(line).get("type") == "stage"]
    assert "translate" in stages and "download" not in stages and "transcribe" not in stages


def test_jobs_list_and_show_are_pure_with_running_record_and_active_owner(tmp_path):
    root = tmp_path / "jobs"
    folder = root / "running-job"
    folder.mkdir(parents=True)
    record = {"job_id": "running-job", "state": "running", "url": "/synthetic.wav", "job_dir": str(folder), "options": JobOptions(mock=True).model_dump()}
    path = folder / "job.json"
    path.write_text(json.dumps(record))
    before = path.read_bytes()
    owner = TaskRootOwner(root)
    try:
        shown = invoke(tmp_path, ["jobs", "show", "running-job", "--out", root])
        listed = invoke(tmp_path, ["jobs", "list", "--out", root])
        assert shown.returncode == listed.returncode == 0
        assert payload(shown)["state"] == payload(listed)[0]["state"] == "running"
        assert path.read_bytes() == before
        # Failed/missing quality is a successful read of unavailable evidence.
        q = invoke(tmp_path, ["quality", "running-job", "--out", root])
        assert q.returncode == 0 and payload(q)["status"] == "unknown"
        assert path.read_bytes() == before
    finally:
        owner.close()


def test_query_missing_root_does_not_initialize_it(tmp_path):
    root = tmp_path / "missing"
    process = invoke(tmp_path, ["jobs", "list", "--out", root])
    assert process.returncode == 0 and payload(process) == []
    assert not root.exists()


@pytest.mark.parametrize("keep_files", [False, True])
def test_cli_jobs_delete_uses_shared_retirement_and_preserves_original(tmp_path, keep_files):
    from yt2zh.task_core import TaskManager
    root = tmp_path / "jobs"
    source = tmp_path / "source.wav"
    source.write_bytes(b"SYNTHETIC-EXTERNAL-SOURCE")
    with TaskManager(root) as core:
        runner = core.create(str(source), JobOptions(mock=True))
        runner.status.state = "done"; runner._save()
        private = runner.job_dir / "unknown-user-file"
        private.write_bytes(b"PRESERVED")
        before = (runner.job_dir / "job.json").read_bytes()
        job_id, folder = runner.job_id, runner.job_dir
    args = ["jobs", "delete", job_id, "--out", root]
    if keep_files: args.append("--keep-files")
    process = invoke(tmp_path, args)
    body = payload(process)
    assert process.returncode == 0, (body, process.stderr)
    assert body["ok"] and body["record_deleted"]
    assert body["files_retained"] is keep_files
    assert body["disposition"] == ("retained" if keep_files else "recycled")
    recovered = folder if keep_files else Path(body["recovery_path"])
    assert recovered.is_dir() and (recovered / "unknown-user-file").read_bytes() == b"PRESERVED"
    assert (recovered / "job.json").read_bytes() == before
    assert folder.exists() is keep_files
    assert source.read_bytes() == b"SYNTHETIC-EXTERNAL-SOURCE"
    again = invoke(tmp_path, args)
    assert again.returncode == 0 and payload(again) == body
    listed = invoke(tmp_path, ["jobs", "list", "--out", root])
    assert listed.returncode == 0 and payload(listed) == []


def test_cli_delete_requires_root_writer_and_does_not_move_files_when_busy(tmp_path):
    root = tmp_path / "jobs"
    folder = root / "existing"
    folder.mkdir(parents=True)
    record = {"job_id": "existing", "state": "done", "url": "/synthetic.wav",
              "options": JobOptions(mock=True).model_dump(), "stages": {}}
    metadata = folder / "job.json"
    metadata.write_text(json.dumps(record))
    before = metadata.read_bytes()
    owner = TaskRootOwner(root)
    try:
        process = invoke(tmp_path, ["jobs", "delete", "existing", "--out", root])
        assert process.returncode == 3 and payload(process)["error"]["code"] == "JOB_BUSY"
        assert metadata.read_bytes() == before
    finally:
        owner.close()


def test_cli_keep_files_flag_requires_delete_action_without_query_mutation(tmp_path):
    root = tmp_path / "missing-root"
    process = invoke(tmp_path, ["jobs", "list", "--keep-files", "--out", root])
    assert process.returncode == 2 and payload(process)["error"]["code"] == "CONFIG_INVALID"
    assert not root.exists()


@pytest.mark.parametrize("command", [["jobs", "show", "missing"], ["quality", "missing"], ["resume", "missing"]])
def test_missing_job_has_stable_not_found_json(tmp_path, command):
    process = invoke(tmp_path, [*command, "--out", tmp_path / "jobs"])
    assert process.returncode == 2 and payload(process)["error"]["code"] == "NOT_FOUND"
    assert "Traceback" not in process.stderr


def test_busy_cli_writer_preserves_running_record(tmp_path):
    root = tmp_path / "jobs"
    folder = root / "running-job"
    folder.mkdir(parents=True)
    path = folder / "job.json"
    path.write_text(json.dumps({"job_id": "running-job", "state": "running", "url": "/synthetic.wav", "options": JobOptions(mock=True).model_dump()}))
    before = path.read_bytes()
    owner = TaskRootOwner(root)
    try:
        process = invoke(tmp_path, ["resume", "running-job", "--out", root])
        assert process.returncode == 3 and payload(process)["error"]["code"] == "JOB_BUSY"
        assert path.read_bytes() == before
    finally:
        owner.close()


@pytest.mark.parametrize("configuration", [{}, {"config_version": 1, "mock": True}, {"config_version": 2, "mock": True}])
def test_invalid_versioned_config_rejected_before_task_root_creation(tmp_path, configuration):
    config = tmp_path / "invalid.json"
    config.write_text(json.dumps(configuration))
    root = tmp_path / "jobs"
    process = invoke(tmp_path, ["run", "/synthetic.wav", "--config", config, "--out", root])
    assert process.returncode == 2 and payload(process)["error"]["code"] == "CONFIG_INVALID"
    assert not root.exists(), "invalid config created the task root/history or recovered existing jobs"


def test_invalid_config_cannot_recover_and_rewrite_running_job(tmp_path):
    root = tmp_path / "jobs"
    folder = root / "existing-running"
    folder.mkdir(parents=True)
    config = JobOptions(mock=True)
    record = {"job_id": "existing-running", "state": "running", "url": "/synthetic.wav", "job_dir": str(folder), "options": config.model_dump(), "stages": {}}
    path = folder / "job.json"
    path.write_text(json.dumps(record))
    before = path.read_bytes()
    invalid = tmp_path / "invalid.json"
    invalid.write_text("{}")
    process = invoke(tmp_path, ["run", "/synthetic.wav", "--config", invalid, "--out", root])
    assert process.returncode == 2
    assert path.read_bytes() == before


def test_doctor_is_declaration_only_and_does_not_construct_server(tmp_path):
    process = invoke(tmp_path, ["doctor", "--config", config_file(tmp_path), "--out", tmp_path / "unused-jobs"])
    assert process.returncode == 0 and payload(process)["ok"] is True
    assert not (tmp_path / "unused-jobs").exists()


def test_inspect_is_read_only_and_wav_duration_exact(tmp_path):
    source = tmp_path / "source.wav"
    wavutil.write_wav(source, wavutil.sine(2))
    before = source.read_bytes()
    root = tmp_path / "unused-jobs"
    process = invoke(tmp_path, ["inspect", source, "--output", "wav", "--out", root])
    assert process.returncode == 0 and payload(process)["duration_seconds"] == 2
    assert source.read_bytes() == before and not root.exists()


def test_export_actual_current_media_and_replacement_backup(completed_job, tmp_path):
    root, job_id, _ = completed_job
    target = tmp_path / "export.wav"
    first = invoke(tmp_path, ["export", job_id, target, "--out", root])
    assert first.returncode == 0, (first.stdout, first.stderr)
    expected = (root / job_id / "07_output.wav").read_bytes()
    assert target.read_bytes() == expected
    target.write_bytes(b"old exported result")
    second = invoke(tmp_path, ["export", job_id, target, "--replace", "--out", root])
    assert second.returncode == 0
    assert Path(payload(second)["backup"]).read_bytes() == b"old exported result"
    assert target.read_bytes() == expected


def test_export_cannot_overwrite_managed_task_file(completed_job, tmp_path):
    root, job_id, _ = completed_job
    target = root / job_id / "01_source.wav"
    before = target.read_bytes()
    process = invoke(tmp_path, ["export", job_id, target, "--replace", "--out", root])
    assert process.returncode != 0 and payload(process)["error"]["code"] == "STORAGE_SOURCE_IN_USE"
    assert target.read_bytes() == before


def test_cas_edit_stales_result_and_export_does_not_replace_old_target(completed_job, tmp_path):
    root, job_id, _ = completed_job
    first = payload(invoke(tmp_path, ["review", "get", job_id, "--out", root]))
    edits = tmp_path / "edits.json"
    edits.write_text(json.dumps([{"id": item["id"], "text_zh": "人工改译" + str(item["id"])} for item in first["segments"]]))
    changed = invoke(tmp_path, ["review", "set", job_id, "--revision", first["revision"], "--edits", edits, "--out", root])
    assert changed.returncode == 0 and payload(changed)["result"]["state"] == "stale"
    conflict = invoke(tmp_path, ["review", "set", job_id, "--revision", first["revision"], "--edits", edits, "--out", root])
    assert conflict.returncode == 3 and payload(conflict)["error"]["code"] == "REVIEW_CONFLICT"
    target = tmp_path / "previous.wav"
    target.write_bytes(b"old exported bytes")
    blocked = invoke(tmp_path, ["export", job_id, target, "--replace", "--out", root])
    assert blocked.returncode == 4
    assert target.read_bytes() == b"old exported bytes"


def test_source_cache_cli_pin_unpin_token_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(MEDIA_BIN) + os.pathsep + os.environ.get("PATH", ""))
    root = tmp_path / "sources"
    store = SourceStore(root)
    def fetcher(staging, *args):
        target = staging / "source.wav"
        wavutil.write_wav(target, wavutil.sine(1))
        return FetchedSource(target)
    asset = store.acquire("https://youtu.be/mockSrc0--A", fetcher=fetcher, constraints=SourceConstraints(require_video=False))
    status = invoke(tmp_path, ["cache", "status", "--sources-root", root])
    assert status.returncode == 0 and payload(status)["asset_count"] == 1
    pinned = invoke(tmp_path, ["cache", "pin", asset.content_hash, "--sources-root", root])
    assert pinned.returncode == 0
    protected = payload(invoke(tmp_path, ["cache", "cleanup-preview", "--sources-root", root]))
    assert protected["candidates"] == [] and protected["protected"][0]["reasons"] == ["pinned"]
    assert invoke(tmp_path, ["cache", "unpin", asset.content_hash, "--sources-root", root]).returncode == 0
    preview = payload(invoke(tmp_path, ["cache", "cleanup-preview", "--sources-root", root]))
    executed = invoke(tmp_path, ["cache", "cleanup", preview["token"], "--sources-root", root])
    assert executed.returncode == 0 and payload(executed)["removed"] == [asset.content_hash]
    assert not asset.path.exists()


def test_cli_warning_requires_report_acknowledgement_before_export(tmp_path):
    source = tmp_path / "source.wav"
    wavutil.write_wav(source, wavutil.sine(12))
    root = tmp_path / "jobs"
    config = config_file(tmp_path, asr_max_chars=20, translation_max_chars=20)
    process = invoke(tmp_path, ["run", source, "--config", config, "--out", root])
    result = payload(process)
    assert process.returncode == 4 and result["result_current"] is True
    assert result["quality_status"] == "warning" and result["requires_acknowledgement"] is True
    job_id = result["job"]["job_id"]
    target = tmp_path / "export.wav"
    target.write_bytes(b"previous export")
    denied = invoke(tmp_path, ["export", job_id, target, "--replace", "--out", root])
    assert denied.returncode == 4 and payload(denied)["error"]["code"] == "OUTPUT_QUALITY_ACK_REQUIRED"
    assert target.read_bytes() == b"previous export"
    report = payload(invoke(tmp_path, ["quality", job_id, "--out", root]))
    allowed = invoke(tmp_path, ["export", job_id, target, "--replace", "--quality-token", report["report_token"], "--acknowledge-warnings", "--out", root])
    assert allowed.returncode == 0, (allowed.stdout, allowed.stderr)
    assert target.read_bytes() == (root / job_id / "07_output.wav").read_bytes()


@pytest.mark.parametrize("code", ["ASR_FAILED", "REQUEST_RESULT_UNKNOWN"])
def test_early_failed_run_still_reports_job_and_request_state(tmp_path, monkeypatch, capsys, code):
    from yt2zh import cli
    from yt2zh.backends.mock import MockASRBackend
    from yt2zh.errors import StageError
    monkeypatch.setenv("PATH", str(MEDIA_BIN) + os.pathsep + os.environ.get("PATH", ""))
    source = tmp_path / "source.wav"
    wavutil.write_wav(source, wavutil.sine(2))
    def failed(*args):
        raise StageError(code, "synthetic early ASR failure", "transcribe")
    monkeypatch.setattr(MockASRBackend, "transcribe", failed)
    rc = cli.main(["run", str(source), "--mock", "--no-clone", "--output", "wav", "--out", str(tmp_path / "jobs")])
    result = json.loads(capsys.readouterr().out)
    assert rc == 5
    assert result["job_state"] == "failed" and result["result_current"] is False
    assert result["quality_status"] == "unknown" and result["export_permission"] is False
    assert result["job"]["error"]["code"] == code
    if code == "REQUEST_RESULT_UNKNOWN":
        assert result["request_state"] == "unknown"


@pytest.mark.parametrize('mock_flags', [['--mock'], ['--backend','mock']])
def test_explicit_mock_overrides_cloud_config_without_constructing_or_calling_cloud(tmp_path,monkeypatch,capsys,mock_flags):
    from yt2zh import cli, task_core
    from yt2zh.backends import factory, cloud_client
    from yt2zh.providers import Capabilities, ProviderProfile, local_service_config
    services=local_service_config()
    services.providers=[ProviderProfile(id='paid-cloud',dialect='openai',deployment='cloud',
                                      base_url='https://api.example.invalid/v1',
                                      capabilities=Capabilities(asr='declared',chat='declared',tts='declared'))]
    for role in services.roles.values():
        if role is not None: role.provider_id='paid-cloud'
    configured=JobOptions(services=services,mock=False,backend_mode='omlx',clone_voice=False,
                          output='wav',asr_max_chars=120,translation_max_chars=120)
    configuration=tmp_path/'cloud-configuration.json';configuration.write_text(configured.model_dump_json())
    original=configuration.read_bytes()
    source=tmp_path/'source.wav';wavutil.write_wav(source,wavutil.sine(60))
    monkeypatch.setenv('PATH',str(MEDIA_BIN)+os.pathsep+os.environ.get('PATH',''))
    constructed=[]
    def checked_factory(options):
        constructed.append(options)
        assert options.mock is True and options.backend_mode=='mock'
        return factory.build_backends(options)
    monkeypatch.setattr(task_core,'build_backends',checked_factory)
    monkeypatch.setattr(factory,'build_service_backends',lambda *a,**k: pytest.fail('explicit mock constructed service backends'))
    monkeypatch.setattr(cloud_client.OpenAIClient,'__init__',lambda *a,**k: pytest.fail('explicit mock constructed a cloud client'))
    monkeypatch.setattr(cloud_client.OpenAIClient,'_open',lambda *a,**k: pytest.fail('explicit mock sent a cloud request'))
    root=tmp_path/'jobs'
    code=cli.main(['run',str(source),'--config',str(configuration),*mock_flags,'--out',str(root)])
    response=json.loads(capsys.readouterr().out)
    assert code==0 and response['job_state']=='done' and response['result_current'] is True
    assert len(constructed)==1 and configuration.read_bytes()==original
    persisted=json.loads((root/response['job']['job_id']/'job.json').read_text())['options']
    assert persisted['mock'] is True and persisted['backend_mode']=='mock'
    assert persisted['services']==configured.services.model_dump()


@pytest.mark.parametrize('mock_flags', [['--mock'], ['--backend','mock']])
def test_explicit_mock_cannot_bypass_invalid_config_version(tmp_path,monkeypatch,capsys,mock_flags):
    from yt2zh import cli, task_core
    configuration=tmp_path/'invalid.json'
    configuration.write_text(json.dumps({'config_version':1,'services':{},'mock':False}))
    monkeypatch.setattr(task_core,'build_backends',lambda *a,**k: pytest.fail('invalid config constructed a backend'))
    root=tmp_path/'jobs'
    code=cli.main(['run','/synthetic.wav','--config',str(configuration),*mock_flags,'--out',str(root)])
    assert code==2 and json.loads(capsys.readouterr().out)['error']['code']=='CONFIG_INVALID'
    assert not root.exists()
