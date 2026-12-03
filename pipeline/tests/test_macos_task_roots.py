"""Real Darwin system aliases identify one task root without admitting user links."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

from yt2zh.backends.mock import mock_backends
from yt2zh.schemas import JobOptions
from yt2zh.storage import StorageError
from yt2zh.task_core import TaskManager
from yt2zh.task_repository import TaskRepository, TaskRootOwner, normalize_task_root
from test_cli_core import invoke, payload


@pytest.fixture(params=("var", "tmp"))
def system_roots(request):
    if sys.platform != "darwin":
        pytest.skip("real Darwin system alias behavior requires macOS")
    alias = Path("/" + request.param)
    canonical_parent = Path("/private") / request.param
    assert alias.is_symlink() and alias.resolve() == canonical_parent
    if request.param == "var":
        # Match Cocoa NSTemporaryDirectory, including runs whose TMPDIR was
        # explicitly isolated under /private/tmp by the regression runner.
        raw = subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True, timeout=5).strip()
        temporary_parent = Path(raw).resolve()
        assert temporary_parent.is_relative_to(canonical_parent)
    else:
        temporary_parent = canonical_parent
    with tempfile.TemporaryDirectory(prefix="yt2zh-system-alias-", dir=temporary_parent) as directory:
        canonical = Path(directory).resolve() / "jobs"
        aliased = alias / canonical.relative_to(canonical_parent)
        yield aliased, canonical


def test_core_repository_and_cli_share_real_system_alias_without_recovery(system_roots, tmp_path):
    aliased, canonical = system_roots
    calls = []
    def factory(options):
        calls.append(True)
        return mock_backends()
    with TaskManager(aliased, backend_factory=factory) as manager:
        runner = manager.create(str(tmp_path / "synthetic-input.wav"), JobOptions(mock=True))
        assert manager.jobs_root == manager._owner.root == manager.repository.root == canonical
        assert runner.job_dir == canonical / runner.job_id
        before = (runner.job_dir / "job.json").read_bytes()
        repository = TaskRepository(aliased)
        assert repository.root == canonical
        assert repository.read(runner.job_id)["state"] == "queued"
        assert repository.list()[0]["job_id"] == runner.job_id
        for root in (aliased, canonical):
            result = invoke(tmp_path, ["jobs", "show", runner.job_id, "--out", root])
            assert result.returncode == 0, (result.stdout, result.stderr)
            record = payload(result)
            assert record["job_dir"] == str(canonical / runner.job_id)
            assert record["state"] == "queued"
            listed = invoke(tmp_path, ["jobs", "list", "--out", root])
            assert listed.returncode == 0 and payload(listed)[0]["job_id"] == runner.job_id
        assert calls == [True], "read-only queries constructed another backend"
        assert (runner.job_dir / "job.json").read_bytes() == before


@pytest.mark.parametrize("parent_uses_alias", [True, False])
def test_cross_process_alias_and_canonical_writers_share_one_lock(system_roots, tmp_path, parent_uses_alias):
    aliased, canonical = system_roots
    owner_root, child_root = (aliased, canonical) if parent_uses_alias else (canonical, aliased)
    owner = TaskRootOwner(owner_root)
    assert owner.root == canonical
    script = """from pathlib import Path
import sys
from yt2zh.storage import StorageError
from yt2zh.task_repository import TaskRootOwner, normalize_task_root
root=Path(sys.argv[1]); canonical=Path(sys.argv[2])
assert normalize_task_root(root)==canonical
try:
 TaskRootOwner(root)
except StorageError as exc:
 assert exc.code=='JOB_BUSY', exc.code
 sys.exit(0)
sys.exit(99)
"""
    environment = {"PATH": str(Path(sys.executable).parent) + ":/usr/bin:/bin", "HOME": str(tmp_path),
                   "PYTHONPATH": str(Path(__file__).resolve().parents[1]), "PYTHONDONTWRITEBYTECODE": "1",
                   "YT2ZH_SOURCES_ROOT": str(tmp_path / "sources")}
    try:
        result = subprocess.run([sys.executable, "-c", script, str(child_root), str(canonical)],
                                env=environment, capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, (result.stdout, result.stderr)
    finally:
        owner.close()
    released = TaskRootOwner(child_root)
    assert released.root == canonical
    released.close()


@pytest.mark.parametrize("entry", ["owner", "core", "repository", "cli"])
@pytest.mark.parametrize("link_kind", ["leaf", "parent"])
def test_user_links_remain_unsafe_for_every_task_entry(tmp_path, entry, link_kind):
    actual = tmp_path / "actual"
    actual.mkdir()
    sentinel = actual / "private.json"
    sentinel.write_bytes(b"unchanged private resource")
    linked = tmp_path / "user-link"
    linked.symlink_to(actual, target_is_directory=True)
    root = linked if link_kind == "leaf" else linked / "jobs"
    if entry == "cli":
        result = invoke(tmp_path, ["jobs", "list", "--out", root])
        assert result.returncode != 0 and payload(result)["error"]["code"] == "STORAGE_UNSAFE_PATH"
    else:
        constructor = {"owner": TaskRootOwner, "core": TaskManager, "repository": TaskRepository}[entry]
        with pytest.raises(StorageError) as error:
            constructor(root)
        assert error.value.code == "STORAGE_UNSAFE_PATH"
    assert sentinel.read_bytes() == b"unchanged private resource"
    assert not (actual / ".task-owner.lock").exists() and not (actual / "jobs").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="real Darwin aliases require macOS")
@pytest.mark.parametrize("alias", ["/var", "/tmp", "/etc"])
def test_system_alias_is_not_accepted_as_the_leaf_task_root(alias):
    with pytest.raises(StorageError) as error:
        normalize_task_root(Path(alias))
    assert error.value.code == "STORAGE_UNSAFE_PATH"
