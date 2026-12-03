"""CLI configuration input must reject non-regular files without blocking."""
import os
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from yt2zh.backends.omlx_client import OmlxError
from yt2zh.cli_commands import options_from_args
from yt2zh import cli, cli_commands
from yt2zh.schemas import JobOptions
from yt2zh.task_core import TaskManager
from test_cli_core import completed_job, invoke, payload


@pytest.mark.parametrize("damage", ["fifo", "directory", "symlink", "oversize"])
def test_configuration_rejects_unsafe_file_before_read(tmp_path, monkeypatch, damage):
    path = tmp_path / "config.json"
    if damage == "fifo": os.mkfifo(path)
    elif damage == "directory": path.mkdir()
    elif damage == "symlink":
        target = tmp_path / "private.json"
        target.write_text("{}")
        path.symlink_to(target)
    else:
        with path.open("wb") as stream: stream.truncate(1024 * 1024 + 1)
    original_read = Path.read_text
    def guarded_read(item, *args, **kwargs):
        if item == path: pytest.fail("unsafe CLI configuration reached a blocking/unbounded read")
        return original_read(item, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", guarded_read)
    with pytest.raises((ValueError, OmlxError)):
        options_from_args(SimpleNamespace(config=str(path)))


@pytest.mark.parametrize("damage", ["fifo", "symlink"])
def test_unsafe_config_is_rejected_before_writer_or_job_mutation(tmp_path, monkeypatch, capsys, damage):
    root = tmp_path / "jobs"
    folder = root / "existing"
    folder.mkdir(parents=True)
    record = folder / "job.json"
    record.write_bytes(b'{"untouched":"sentinel"}')
    original = record.read_bytes()
    config = tmp_path / "configuration.json"
    if damage == "fifo": os.mkfifo(config)
    else: config.symlink_to(record)
    monkeypatch.setattr(cli_commands, "TaskManager", lambda *args: pytest.fail("unsafe configuration acquired a task writer"))
    assert cli.main(["run", "synthetic.wav", "--config", str(config), "--out", str(root)]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CONFIG_INVALID"
    assert record.read_bytes() == original
    assert not (root / ".task-owner.lock").exists()


@pytest.mark.parametrize("destination_kind", ["input", "reference", "source_cache"])
def test_export_never_replaces_protected_input_reference_or_cached_source(completed_job, tmp_path, destination_kind):
    root, job_id, source = completed_job
    if destination_kind == "input": target = source
    elif destination_kind == "source_cache":
        target = tmp_path / "sources" / "objects" / "synthetic-hash" / "source.wav"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"protected cached source")
    else:
        target = tmp_path / "reference.wav"
        target.write_bytes(b"protected reference")
        with TaskManager(root) as core:
            core.create("synthetic-other-source.wav", JobOptions(mock=True, voice_ref_path=str(target)))
    original = target.read_bytes()
    process = invoke(tmp_path, ["export", job_id, target, "--replace", "--out", root])
    assert process.returncode == 5, (process.stdout, process.stderr)
    assert payload(process)["error"]["code"] == "STORAGE_SOURCE_IN_USE"
    assert target.read_bytes() == original
    assert not list(target.parent.glob("." + target.name + ".backup-*"))
    assert not list(target.parent.glob(".yt2zh-export-*"))
