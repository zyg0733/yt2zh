"""R7-02: storage API safety, persistence, fault injection, and regression."""
from __future__ import annotations
import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from yt2zh.schemas import JobOptions
from yt2zh.server import create_app

@pytest.fixture
def env(tmp_path):
    app = create_app(tmp_path / "jobs", token="storage-test")
    manager = app.state.manager
    source = tmp_path / "original.wav"
    source.write_bytes(b"ORIGINAL-MUST-SURVIVE")
    runner = manager.create(str(source), JobOptions(mock=True))
    runner.status.state = "done"
    runner._save()
    (runner.job_dir / "01_source.wav").write_bytes(b"import")
    (runner.job_dir / "04_translation.json").write_text('{"segments":[]}')
    (runner.job_dir / "07_output.wav").write_bytes(b"RESULT")
    (runner.job_dir / "07_outputs.json").write_text('{"audio":"07_output.wav"}')
    (runner.job_dir / "05_audio").mkdir()
    (runner.job_dir / "05_audio/seg_0001.wav").write_bytes(b"cache")
    with TestClient(app, headers={"X-YT2ZH-Token":"storage-test"}) as client:
        yield client, manager, runner, source

def test_plan_lists_only_generated_cache(env):
    c, m, r, source = env
    result = c.get(f"/jobs/{r.job_id}/storage")
    assert result.status_code == 200
    plan = result.json()
    assert plan["cache_files"] == 1
    assert plan["cache_bytes"] == 5
    assert plan["plan_token"]

def test_delete_record_retains_all_files_and_survives_restart(env):
    c, m, r, source = env
    result = c.post(f"/jobs/{r.job_id}/storage/delete-record", json={})
    assert result.status_code == 200
    assert result.json()["record_deleted"] is True
    assert c.get(f"/jobs/{r.job_id}").status_code == 404
    assert source.read_bytes() == b"ORIGINAL-MUST-SURVIVE"
    assert (r.job_dir/"07_output.wav").read_bytes() == b"RESULT"
    assert (r.job_dir/"05_audio/seg_0001.wav").exists()
    assert (r.job_dir/"job.json").exists()
    from yt2zh.server import JobManager
    m.close()
    with JobManager(m.jobs_root) as restored:
        assert r.job_id not in restored.jobs

def plan(c, r):
    response = c.get(f"/jobs/{r.job_id}/storage")
    assert response.status_code == 200, response.text
    return response.json()


def clean(c, r, token=None):
    token = token or plan(c, r)["plan_token"]
    return c.post(f"/jobs/{r.job_id}/storage/cleanup", json={"plan_token": token})


def test_cleanup_preserves_sources_text_outputs_and_unknowns(env):
    c, m, r, source = env
    unknown = r.job_dir / "05_audio/my_recording.wav"
    unknown.write_bytes(b"PRIVATE")
    snapshots = {p: p.read_bytes() for p in (source, r.job_dir/"01_source.wav", r.job_dir/"04_translation.json", r.job_dir/"07_output.wav", unknown)}
    result = clean(c, r)
    assert result.status_code == 200 and result.json()["ok"]
    assert result.json()["deleted_files"] == 1
    assert not (r.job_dir/"05_audio/seg_0001.wav").exists()
    assert {p:p.read_bytes() for p in snapshots} == snapshots
    assert r.status.state == "done"
    assert plan(c, r)["cache_files"] == 0


def test_repeat_cleanup_is_successful_noop(env):
    c, m, r, source = env
    assert clean(c, r).json()["ok"]
    again = clean(c, r).json()
    assert again["ok"] and again["deleted_files"] == 0


def test_estimated_alignment_cache_cleanup_preserves_reference_and_unknowns(env):
    c, m, r, source = env
    directory = r.job_dir / "06_audio"
    directory.mkdir()
    generated = directory / "seg_0001_estimated.wav"
    protected = directory / "seg_0002_estimated.wav"
    unknown = directory / "seg_0001_estimated_backup.wav"
    generated.write_bytes(b"GENERATED")
    protected.write_bytes(b"REFERENCE")
    unknown.write_bytes(b"PRIVATE")
    r.options.voice_ref_path = str(protected)
    data = plan(c, r)
    assert data["cache_files"] == 2 and data["protected_files"] == 1
    response = clean(c, r, data["plan_token"])
    assert response.status_code == 200 and response.json()["deleted_files"] == 2
    assert not generated.exists()
    assert protected.read_bytes() == b"REFERENCE" and unknown.read_bytes() == b"PRIVATE"
    assert source.read_bytes() == b"ORIGINAL-MUST-SURVIVE"
    assert (r.job_dir / "07_output.wav").read_bytes() == b"RESULT"


def test_estimated_alignment_cache_link_rejects_cleanup_before_deleting(env):
    c, m, r, source = env
    directory = r.job_dir / "06_audio"
    directory.mkdir()
    (directory / "seg_0001_estimated.wav").symlink_to(source)
    response = c.get(f"/jobs/{r.job_id}/storage")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "STORAGE_UNSAFE_PATH"
    assert (r.job_dir / "05_audio/seg_0001.wav").read_bytes() == b"cache"
    assert source.read_bytes() == b"ORIGINAL-MUST-SURVIVE"


def test_repeat_delete_after_restart(env):
    c, m, r, source = env
    url = f"/jobs/{r.job_id}/storage/delete-record"
    assert c.post(url, json={}).json()["ok"]
    assert c.post(url, json={}).json()["ok"]
    m.close()
    with TestClient(create_app(m.jobs_root, token="storage-test"), headers=c.headers) as new:
        assert new.post(url, json={}).json()["ok"]
        assert new.get("/jobs").json() == []


@pytest.mark.parametrize("path,method,payload", [("storage", "get", None), ("storage/cleanup","post",{"plan_token":"x"}), ("storage/delete-record","post",{}),("storage/lease","post",{})])
def test_storage_requires_auth(env, path, method, payload):
    c, m, r, source = env
    req = getattr(c, method)
    kwargs = {"headers":{"X-YT2ZH-Token":"wrong"}}
    if payload is not None: kwargs["json"] = payload
    assert req(f"/jobs/{r.job_id}/{path}", **kwargs).status_code == 401


@pytest.mark.parametrize("suffix,body", [("cleanup",{"plan_token":"x","path":"/tmp"}),("delete-record",{"path":"/tmp"}),("lease",{"path":"/tmp"})])
def test_arbitrary_paths_are_rejected(env, suffix, body):
    c, m, r, source = env
    assert c.post(f"/jobs/{r.job_id}/storage/{suffix}", json=body).status_code == 422


@pytest.mark.parametrize("state", ["running","queued"])
def test_nonterminal_cannot_maintain(env, state):
    c, m, r, source = env
    r.status.state = state
    assert c.get(f"/jobs/{r.job_id}/storage").json()["error"]["code"] == "JOB_BUSY"
    assert c.post(f"/jobs/{r.job_id}/storage/delete-record", json={}).status_code == 409


def test_live_thread_blocks_terminal_status(env):
    import threading
    c, m, r, source = env
    stop = threading.Event()
    thread = threading.Thread(target=lambda: stop.wait(5))
    m.threads[r.job_id] = thread
    thread.start()
    try:
        assert c.get(f"/jobs/{r.job_id}/storage").status_code == 409
    finally:
        stop.set(); thread.join()


def test_runner_lock_blocks_direct_execution(env):
    c, m, r, source = env
    with r._lock:
        assert c.get(f"/jobs/{r.job_id}/storage").status_code == 409


def test_storage_operation_serializes_start_edit_cleanup_and_import(env):
    from yt2zh.storage import StorageError
    c, m, r, source = env
    with m.operation(r.job_id):
        assert c.get(f"/jobs/{r.job_id}/storage").status_code == 409
        assert c.put(f"/jobs/{r.job_id}/artifacts/translate", json={"segments":[]}).status_code == 409
        with pytest.raises(StorageError) as busy:
            m.start(r, str(source), "mux")
        assert busy.value.code == "JOB_BUSY"
        with pytest.raises(StorageError): m.create(str(r.job_dir/"05_audio/seg_0001.wav"), JobOptions(mock=True))
    assert c.get(f"/jobs/{r.job_id}/storage").status_code == 200


def test_export_leases_block_mutation_until_all_released(env):
    c, m, r, source = env
    leases = [c.post(f"/jobs/{r.job_id}/storage/lease", json={}).json()["lease_id"] for _ in range(2)]
    for index, lease in enumerate(leases):
        assert c.post(f"/jobs/{r.job_id}/rerun", json={"from_stage":"mux"}).status_code == 409
        assert c.put(f"/jobs/{r.job_id}/artifacts/translate", json={"segments":[]}).status_code == 409
        assert c.post(f"/jobs/{r.job_id}/storage/delete-record", json={}).status_code == 409
        assert c.delete(f"/jobs/{r.job_id}/storage/lease/{lease}").json()["ok"]
    assert c.delete(f"/jobs/{r.job_id}/storage/lease/{leases[0]}").json()["ok"]
    assert c.get(f"/jobs/{r.job_id}/storage").status_code == 200


def test_lease_acquire_missing_job(env):
    c, m, r, source = env
    assert c.post("/jobs/missing/storage/lease", json={}).status_code == 404


def test_changed_plan_refuses_all_deletion(env):
    c, m, r, source = env
    token = plan(c, r)["plan_token"]
    (r.job_dir/"05_ref.wav").write_bytes(b"new cache")
    response = clean(c, r, token)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "STORAGE_PLAN_CHANGED"
    assert (r.job_dir/"05_audio/seg_0001.wav").exists()
    assert (r.job_dir/"05_ref.wav").exists()


@pytest.mark.parametrize("kind", ["candidate","directory","root","metadata"])
def test_symlinks_are_rejected_without_touching_target(env, tmp_path, kind):
    import shutil
    c, m, r, source = env
    if kind == "candidate":
        target = r.job_dir / "05_audio/seg_0001.wav"
        target.unlink(); target.symlink_to(source)
    elif kind == "directory":
        shutil.rmtree(r.job_dir/"05_audio")
        (r.job_dir/"05_audio").symlink_to(source.parent, target_is_directory=True)
    elif kind == "root":
        moved = tmp_path / "outside"
        r.job_dir.rename(moved); r.job_dir.symlink_to(moved, target_is_directory=True)
    else:
        meta = r.job_dir / "job.json"
        copied = tmp_path / "record.json"
        copied.write_bytes(meta.read_bytes()); meta.unlink(); meta.symlink_to(copied)
    response = c.get(f"/jobs/{r.job_id}/storage")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "STORAGE_UNSAFE_PATH"
    assert source.read_bytes() == b"ORIGINAL-MUST-SURVIVE"


def test_hardlinks_retained(env, tmp_path):
    import os
    c, m, r, source = env
    cache = r.job_dir / "05_audio/seg_0001.wav"
    os.link(cache, tmp_path/"reference.wav")
    p = plan(c, r)
    assert p["cache_files"] == 0 and p["protected_files"] == 1
    assert clean(c, r).json()["deleted_files"] == 0
    assert cache.read_bytes() == b"cache"


@pytest.mark.parametrize("reference", ["source","voice","output","other_job","deleted_other_job"])
def test_referenced_cache_is_protected(env, reference):
    c, m, r, source = env
    cache = r.job_dir/"05_audio/seg_0001.wav"
    if reference == "source": r.status.url = str(cache)
    elif reference == "voice": r.options.voice_ref_path = str(cache)
    elif reference == "output": (r.job_dir/"07_outputs.json").write_text('{"audio":"05_audio/seg_0001.wav"}')
    else:
        other = m.create(str(cache), JobOptions(mock=True))
        if reference == "deleted_other_job":
            other.status.state = "failed"; other._save()
            m.delete_record(other.job_id)
    assert plan(c, r)["cache_files"] == 0
    assert clean(c, r).json()["ok"]
    assert cache.exists()


def test_corrupt_output_manifest_refuses_cleanup(env):
    c, m, r, source = env
    (r.job_dir/"07_outputs.json").write_text('broken')
    response = c.get(f"/jobs/{r.job_id}/storage")
    assert response.json()["error"]["code"] == "STORAGE_INVALID_OUTPUTS"
    assert (r.job_dir/"05_audio/seg_0001.wav").exists()


def test_mismatched_metadata_refuses_cleanup(env):
    c, m, r, source = env
    data = json.loads((r.job_dir/"job.json").read_text());data["job_id"]="wrong"
    (r.job_dir/"job.json").write_text(json.dumps(data))
    assert c.get(f"/jobs/{r.job_id}/storage").json()["error"]["code"] == "STORAGE_INVALID_RECORD"


def test_partial_failure_truthful_and_retryable(env, monkeypatch):
    from yt2zh.storage import StorageService
    c, m, r, source = env
    (r.job_dir/"02_vocals.wav").write_bytes(b"first")
    original = StorageService._unlink
    def fail_second(self, item):
        if item.name.startswith("05_audio/"): raise PermissionError("fault injection")
        original(self, item)
    monkeypatch.setattr(StorageService, "_unlink", fail_second)
    result = clean(c, r).json()
    assert not result["ok"] and result["status"] == "partial"
    assert result["deleted_files"] == 1 and result["failed_files"] == 1
    assert plan(c, r)["last_cleanup"] == "partial"
    assert source.exists() and (r.job_dir/"07_output.wav").exists()
    monkeypatch.setattr(StorageService, "_unlink", original)
    assert clean(c, r).json()["ok"]
    assert not m._maintenance


def test_initial_journal_failure_deletes_nothing(env, monkeypatch):
    import yt2zh.storage as storage
    c, m, r, source = env
    monkeypatch.setattr(storage, "atomic_json", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    response = clean(c, r)
    assert response.status_code == 500
    assert (r.job_dir/"05_audio/seg_0001.wav").exists()
    assert not m._maintenance


def test_final_journal_failure_is_not_success(env, monkeypatch):
    import yt2zh.storage as storage
    c, m, r, source = env
    original = storage.atomic_json
    calls = 0
    def fault(path, value):
        nonlocal calls
        calls += 1
        if calls == 2: raise OSError("disk full")
        original(path, value)
    monkeypatch.setattr(storage, "atomic_json", fault)
    result = clean(c, r).json()
    assert not result["ok"] and not result["journal_persisted"]
    assert result["deleted_files"] == 1
    assert plan(c, r)["last_cleanup"] == "in_progress"


def test_delete_marker_failure_retains_registry(env, monkeypatch):
    import yt2zh.storage as storage
    c, m, r, source = env
    monkeypatch.setattr(storage, "atomic_json", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    response = c.post(f"/jobs/{r.job_id}/storage/delete-record", json={})
    assert response.status_code == 500
    assert m.get(r.job_id) is r
    assert (r.job_dir/"job.json").exists()


def test_restore_does_not_follow_symlinked_directory(env, tmp_path):
    from yt2zh.server import JobManager
    c, m, r, source = env
    moved = tmp_path/"outside"
    r.job_dir.rename(moved); r.job_dir.symlink_to(moved, target_is_directory=True)
    before = (moved/"job.json").read_bytes()
    m.close()
    with JobManager(m.jobs_root) as restored:
        assert r.job_id not in restored.jobs
    assert (moved/"job.json").read_bytes() == before


def test_mock_cleanup_then_mux_rerun_rebuilds_and_preserves_translation(tmp_path, monkeypatch):
    import os
    media_bin = Path(__file__).resolve().parents[2] / "app" / "yt2zh" / "Resources" / "python-runtime" / "bin"
    monkeypatch.setenv("PATH", str(media_bin) + os.pathsep + os.environ.get("PATH", ""))
    from conftest import make_test_wav
    from yt2zh.server import JobManager
    source = make_test_wav(tmp_path/"input.wav", seconds=2.0)
    original = source.read_bytes()
    manager = JobManager(tmp_path/"jobs")
    runner = manager.create(str(source), JobOptions(mock=True, output="m4a"))
    runner.run(str(source))
    assert runner.status.state == "done"
    translation = (runner.job_dir/"04_translation.json").read_bytes()
    outputs = (runner.job_dir/"07_output.m4a").read_bytes()
    data = manager.storage_plan(runner.job_id)
    result = manager.cleanup(runner.job_id, data["plan_token"])
    assert result["ok"] and result["deleted_files"] > 0
    assert (runner.job_dir/"07_output.m4a").read_bytes() == outputs
    runner.rerun(str(source), "mux")
    assert runner.status.state == "done", runner.status.error
    assert runner._stage_done("synthesize") and runner._stage_done("align")
    assert source.read_bytes() == original
    assert (runner.job_dir/"04_translation.json").read_bytes() == translation
    manager.close()

def test_candidate_replaced_after_confirmation_is_not_unlinked(env, monkeypatch):
    from yt2zh.storage import StorageService
    c, m, r, source = env
    original = StorageService._unlink
    def swap(self, item):
        target = self.path/item.name
        target.unlink(); target.symlink_to(source)
        original(self, item)
    monkeypatch.setattr(StorageService, "_unlink", swap)
    result = clean(c, r).json()
    assert not result["ok"] and result["deleted_files"] == 0
    assert source.read_bytes() == b"ORIGINAL-MUST-SURVIVE"


def test_directory_swapped_to_symlink_after_plan_refused(env, monkeypatch, tmp_path):
    from yt2zh.storage import StorageService
    c, m, r, source = env
    original = StorageService._unlink
    external = tmp_path/"unrelated"; external.mkdir()
    (external/"seg_0001.wav").write_bytes(b"EXTERNAL")
    def swap(self, item):
        (self.path/"05_audio").rename(self.path/"05_old")
        (self.path/"05_audio").symlink_to(external, target_is_directory=True)
        original(self, item)
    monkeypatch.setattr(StorageService, "_unlink", swap)
    result = clean(c, r).json()
    assert not result["ok"]
    assert (external/"seg_0001.wav").read_bytes() == b"EXTERNAL"
    assert (r.job_dir/"05_old/seg_0001.wav").read_bytes() == b"cache"


def test_nonregular_candidate_refused(env):
    import os
    c, m, r, source = env
    os.mkfifo(r.job_dir/"05_ref.wav")
    assert c.get(f"/jobs/{r.job_id}/storage").status_code == 409
    assert (r.job_dir/"05_audio/seg_0001.wav").exists()


def test_interrupted_cleanup_is_not_automatically_resumed(env):
    from yt2zh.server import JobManager
    c, m, r, source = env
    (r.job_dir/".cache-cleanup.json").write_text('{"status":"in_progress"}')
    m.close()
    with JobManager(m.jobs_root) as new:
        assert new.storage_plan(r.job_id)["last_cleanup"] == "in_progress"
    assert (r.job_dir/"05_audio/seg_0001.wav").exists()


def test_deleted_source_references_stay_protected_after_restart(env):
    from yt2zh.server import JobManager
    c, m, r, source = env
    cache = r.job_dir/"05_audio/seg_0001.wav"
    other = m.create(str(cache), JobOptions(mock=True))
    other.status.state = "done";other._save();m.delete_record(other.job_id)
    m.close()
    with JobManager(m.jobs_root) as restored:
        assert restored.storage_plan(r.job_id)["protected_files"] == 1


def test_storage_path_outside_registered_root_rejected(env, tmp_path):
    c, m, r, source = env
    outside = tmp_path/"unregistered";outside.mkdir()
    r.job_dir = outside
    assert c.get(f"/jobs/{r.job_id}/storage").json()["error"]["code"] == "STORAGE_UNSAFE_PATH"


def test_unknown_deleted_job_does_not_create_tombstone(env):
    c, m, r, source = env
    assert c.post("/jobs/nonexistent/storage/delete-record", json={}).status_code == 404
    assert not (m.jobs_root/"nonexistent").exists()


def test_thread_start_failure_does_not_poison_storage_guard(env, monkeypatch):
    import threading
    c, m, r, source = env
    def fail(self): raise RuntimeError("thread limit")
    with monkeypatch.context() as worker_fault:
        worker_fault.setattr(threading.Thread, "start", fail)
        with pytest.raises(RuntimeError): m.start(r, str(source), "mux")
    assert m.storage_plan(r.job_id)["cache_files"] == 1


def test_storage_payloads_compile_and_decode_in_swift(env, tmp_path, monkeypatch):
    import shutil, subprocess
    monkeypatch.setenv("CLANG_MODULE_CACHE_PATH", str(tmp_path / "clang-modules"))
    monkeypatch.setenv("SWIFT_MODULE_CACHE_PATH", str(tmp_path / "swift-modules"))
    compiler = shutil.which("swiftc")
    if not compiler: pytest.skip("Swift compiler unavailable")
    c, m, r, source = env
    p = plan(c, r)
    lease = c.post(f"/jobs/{r.job_id}/storage/lease", json={}).json()
    c.delete(f"/jobs/{r.job_id}/storage/lease/{lease['lease_id']}")
    result = clean(c, r, p["plan_token"]).json()
    deleted = c.post(f"/jobs/{r.job_id}/storage/delete-record", json={}).json()
    fixture = tmp_path/"storage.json"
    fixture.write_text(json.dumps(dict(plan=p, result=result, deleted=deleted, lease=lease)))
    sourcefile = tmp_path/"smoke.swift"
    sourcefile.write_text('''import Foundation
@main struct Smoke {
 static func main() throws {
  struct Fixtures: Decodable {
   let plan: StoragePlan; let result: StorageCleanupResult
   let deleted: StorageDeleteResult; let lease: StorageReadLease
  }
  let f = try JSONDecoder().decode(Fixtures.self, from: Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1])))
  precondition(f.plan.supportsCleanup && f.plan.cacheFiles == 1)
  precondition(f.result.isComplete && f.result.deletedFiles == 1)
  precondition(f.deleted.filesRetained && f.deleted.recordDeleted)
  precondition(!f.lease.leaseID.isEmpty)
  print("PASS: real Python storage responses decoded by Swift")
 }
}''')
    root = Path(__file__).resolve().parents[2]
    binary = tmp_path/"smoke"
    compiled = subprocess.run([compiler,"-swift-version","6",str(root/"app/yt2zh/Core/StorageContracts.swift"),str(sourcefile),"-o",str(binary)],capture_output=True,text=True,timeout=45)
    assert compiled.returncode == 0, compiled.stderr
    executed = subprocess.run([str(binary),str(fixture)],capture_output=True,text=True,timeout=10)
    assert executed.returncode == 0, executed.stderr
    assert "PASS:" in executed.stdout


def retire(c, runner, *, keep_files=False):
    return c.post(f"/jobs/{runner.job_id}/storage/delete-record", json={"keep_files": keep_files})


def test_explicit_delete_recycles_complete_private_tree_and_preserves_external_files(env, tmp_path, monkeypatch):
    import os
    from yt2zh.source_store import SourceStore
    c, m, r, source = env
    external_export = tmp_path / "my-export.mp4"
    external_export.write_bytes(b"EXTERNAL-EXPORT")
    private = r.job_dir / "private-note.txt"
    private.write_bytes(b"UNKNOWN-PRIVATE-FILE")
    hardlink = tmp_path / "external-reference.wav"
    os.link(r.job_dir / "05_audio/seg_0001.wav", hardlink)
    (r.job_dir / "external-link").symlink_to(source)
    before = {str(path.relative_to(r.job_dir)): path.read_bytes()
              for path in r.job_dir.rglob("*") if path.is_file() and not path.is_symlink()}
    monkeypatch.setattr(SourceStore, "release_reference", lambda *args, **kwargs: pytest.fail("recycling released shared source reference"))
    result = retire(c, r)
    assert result.status_code == 200, result.text
    body = result.json()
    assert body == {"ok": True, "record_deleted": True, "files_retained": False,
                    "disposition": "recycled", "recovery_path": body["recovery_path"],
                    "source_reference_retained": True}
    recovered = Path(body["recovery_path"])
    assert recovered.is_absolute() and recovered.is_dir()
    assert not recovered.is_relative_to(m.jobs_root)
    assert not r.job_dir.exists() and r.job_id not in m.jobs
    assert {name: (recovered / name).read_bytes() for name in before} == before
    assert (recovered / "external-link").is_symlink()
    assert (recovered / "external-link").readlink() == source
    assert source.read_bytes() == b"ORIGINAL-MUST-SURVIVE"
    assert external_export.read_bytes() == b"EXTERNAL-EXPORT"
    assert hardlink.read_bytes() == b"cache"
    assert c.get("/jobs").json() == []
    assert c.get(f"/jobs/{r.job_id}").status_code == 404
    assert retire(c, r).json() == body
    m.close()
    from yt2zh.server import JobManager
    with JobManager(m.jobs_root) as restored:
        assert restored.delete_record(r.job_id, keep_files=False) == body
        assert restored.repository.list() == []
    assert {name: (recovered / name).read_bytes() for name in before} == before


def test_recycle_keeps_shared_pinned_asset_index_references_and_independent_task_copy(env, tmp_path):
    from yt2zh.source_store import SourceStore, FetchedSource
    c, m, r, source = env
    store = SourceStore(tmp_path / "shared-sources")
    def fetch(directory, *args):
        path = directory / "synthetic.mp4"
        path.write_bytes(b"OFFLINE-SHARED-MEDIA")
        return FetchedSource(path, {"title": "synthetic"}, "test")
    def validate(*args):
        return {"duration_seconds": 2.0, "has_audio": True, "has_video": True, "height": 720,
                "decode_validation": {"version": 1, "audio_sample_seconds": 0.25, "video_frames": 1,
                                      "scope": "sampled_decode_not_full_media"}}
    asset = store.acquire("https://example.test/synthetic.mp4", fetcher=fetch, validator=validate)
    reference_id = "job:" + r.job_id
    store.materialize(asset, r.job_dir / "01_source.mp4", reference_id=reference_id)
    other_copy = tmp_path / "other-job" / "01_source.mp4"
    store.materialize(asset, other_copy, reference_id="job:other")
    store.pin(asset.content_hash)
    (r.job_dir / "01_source_store.json").write_text(json.dumps(
        {"source_store": str(store.root), "content_hash": asset.content_hash, "reference_id": reference_id}))
    before = store.list()
    response = retire(c, r)
    assert response.status_code == 200, response.text
    recovered = Path(response.json()["recovery_path"])
    assert store.list() == before
    assert other_copy.read_bytes() == asset.path.read_bytes() == (recovered / "01_source.mp4").read_bytes() == b"OFFLINE-SHARED-MEDIA"
    protected = store.cleanup_preview()["protected"]
    assert protected[0]["reasons"] == ["pinned", "referenced"]


@pytest.mark.parametrize("keep_files", [True, False])
def test_genuinely_missing_registered_directory_can_drop_record_and_survives_restart(env, keep_files):
    import shutil
    from yt2zh.server import JobManager
    c, m, r, source = env
    shutil.rmtree(r.job_dir)  # Only the isolated fixture, simulating user deletion.
    response = retire(c, r, keep_files=keep_files)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["disposition"] == "already_missing"
    assert result["record_deleted"] and not result["files_retained"]
    assert result["recovery_path"] is None and r.job_id not in m.jobs
    assert c.get("/jobs").json() == []
    assert retire(c, r, keep_files=not keep_files).json() == result
    m.close()
    with JobManager(m.jobs_root) as restored:
        assert restored.delete_record(r.job_id, keep_files=keep_files) == result
        assert restored.repository.list() == []
        with pytest.raises(KeyError): restored.repository.read(r.job_id)
    assert not r.job_dir.exists()
    assert source.read_bytes() == b"ORIGINAL-MUST-SURVIVE"


@pytest.mark.parametrize("keep_files", [True, False])
@pytest.mark.parametrize("kind", ["link", "broken_link", "file", "outside", "metadata"])
def test_delete_never_treats_unsafe_registered_location_as_missing(env, tmp_path, keep_files, kind):
    import shutil
    c, m, r, source = env
    original = r.job_dir
    if kind in ("link", "broken_link"):
        moved = tmp_path / "outside-job"
        original.rename(moved)
        original.symlink_to(moved if kind == "link" else tmp_path / "absent", target_is_directory=True)
    elif kind == "file":
        shutil.rmtree(original)
        original.write_bytes(b"UNRELATED")
    elif kind == "outside":
        r.job_dir = tmp_path / "outside"
    else:
        (original / "job.json").unlink()
        (original / "job.json").symlink_to(source)
    response = retire(c, r, keep_files=keep_files)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "STORAGE_UNSAFE_PATH"
    assert m.jobs[r.job_id] is r
    assert source.read_bytes() == b"ORIGINAL-MUST-SURVIVE"
    assert not m._maintenance


@pytest.mark.parametrize("keep_files", [True, False])
@pytest.mark.parametrize("busy", ["running", "queued", "lease", "lock", "maintenance"])
def test_missing_directory_still_obeys_maintenance_and_lease_guards(env, keep_files, busy):
    import shutil
    c, m, r, source = env
    if busy in ("running", "queued"): r.status.state = busy
    elif busy == "lease": m.acquire_read_lease(r.job_id)
    elif busy == "lock": r._lock.acquire()
    else: m._maintenance.add(r.job_id)
    shutil.rmtree(r.job_dir)
    try:
        response = retire(c, r, keep_files=keep_files)
        assert response.status_code == 409 and response.json()["error"]["code"] == "JOB_BUSY"
        assert m.jobs[r.job_id] is r
    finally:
        r.status.state = "done"
        m._read_leases.clear()
        m._maintenance.discard(r.job_id)
        if busy == "lock": r._lock.release()


@pytest.mark.parametrize("keep_files", [None, 0, 1, "false", "true", [], {}])
def test_delete_mode_requires_real_boolean(env, keep_files):
    c, m, r, source = env
    assert retire(c, r, keep_files=keep_files).status_code == 422
    assert r.job_id in m.jobs and r.job_dir.is_dir()


@pytest.mark.parametrize("mode", [{}, {"keep_files": True}])
def test_missing_delete_intent_keeps_files_at_original_location(env, mode):
    c, m, r, source = env
    response = c.post(f"/jobs/{r.job_id}/storage/delete-record", json=mode)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["disposition"] == "retained" and result["files_retained"]
    assert result["recovery_path"] is None
    assert (r.job_dir / "05_audio/seg_0001.wav").read_bytes() == b"cache"


@pytest.mark.parametrize("reference", ["source", "voice", "own_source", "own_voice", "retained", "recycled"])
def test_recycle_rejects_existing_task_input_and_reference_paths(env, reference):
    c, m, r, source = env
    cache = r.job_dir / "05_audio/seg_0001.wav"
    if reference == "own_source": r.status.url = str(cache)
    elif reference == "own_voice": r.options.voice_ref_path = str(cache)
    else:
        other = m.create(str(cache) if reference != "voice" else str(source), JobOptions(mock=True))
        if reference == "voice": other.options.voice_ref_path = str(cache)
        if reference in ("retained", "recycled"):
            other.status.state = "done"; other._save()
            m.delete_record(other.job_id, keep_files=reference == "retained")
    response = retire(c, r)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "STORAGE_SOURCE_IN_USE"
    assert m.jobs[r.job_id] is r and cache.read_bytes() == b"cache"


def test_recycled_task_references_remain_protected_after_restart(env):
    from yt2zh.server import JobManager
    c, m, r, source = env
    cache = r.job_dir / "05_audio/seg_0001.wav"
    other = m.create(str(cache), JobOptions(mock=True))
    other.status.state = "done"; other._save()
    removed = m.delete_record(other.job_id, keep_files=False)
    assert removed["disposition"] == "recycled"
    m.close()
    with JobManager(m.jobs_root) as restored:
        assert restored.storage_plan(r.job_id)["protected_files"] == 1
        with pytest.raises(Exception) as busy:
            restored.delete_record(r.job_id, keep_files=False)
        assert busy.value.code == "STORAGE_SOURCE_IN_USE"
    assert cache.read_bytes() == b"cache"


@pytest.mark.parametrize("fault", ["manifest", "rename"])
def test_recycle_precommit_failure_keeps_original_and_prepared_entry_does_not_hide_on_restart(env, monkeypatch, fault):
    import yt2zh.storage as storage
    from yt2zh.server import JobManager
    c, m, r, source = env
    original_writer, original_rename = storage._write_json_at, storage.os.rename
    def writer(fd, name, value):
        if name == "manifest.json": raise OSError("synthetic disk full")
        return original_writer(fd, name, value)
    def rename(source, target, **kwargs):
        if source == r.job_id: raise OSError("synthetic rename failure")
        return original_rename(source, target, **kwargs)
    with monkeypatch.context() as fault_context:
        fault_context.setattr(storage, "_write_json_at", writer if fault == "manifest" else original_writer)
        fault_context.setattr(storage.os, "rename", rename if fault == "rename" else original_rename)
        response = retire(c, r)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "STORAGE_RECOVERY_UNAVAILABLE"
    assert m.jobs[r.job_id] is r and not m._maintenance
    assert (r.job_dir / "05_audio/seg_0001.wav").read_bytes() == b"cache"
    assert list(m._recycle.path.iterdir())  # Failed preparation is preserved.
    m.close()
    with JobManager(m.jobs_root) as restored:
        assert not restored._recycle_protection_error
        assert restored.get(r.job_id).status.state == "done"
        result = restored.delete_record(r.job_id, keep_files=False)
        assert result["disposition"] == "recycled"
    assert (Path(result["recovery_path"]) / "05_audio/seg_0001.wav").read_bytes() == b"cache"


@pytest.mark.parametrize("kind", ["link", "owner", "manifest", "missing_manifest", "fifo"])
def test_unverifiable_recovery_location_fails_closed_without_moving_active_job(env, tmp_path, kind):
    import os
    import yt2zh.storage as storage
    from yt2zh.server import JobManager
    c, m, r, source = env
    recovery = m._recycle.path
    if kind == "link": recovery.symlink_to(tmp_path, target_is_directory=True)
    else:
        with m._recycle._directory(create=True) as fd:
            if kind == "owner": storage._write_json_at(fd, "owner.json", {})
            elif kind == "fifo":
                os.unlink("owner.json", dir_fd=fd)
                os.mkfifo("owner.json", dir_fd=fd)
            else:
                name = r.job_id + "-" + "a" * 32
                (recovery / name).mkdir()
                if kind == "manifest": (recovery / name / "manifest.json").write_text("broken")
                else: (recovery / name / "task").mkdir()
    m.close()
    with JobManager(m.jobs_root) as restored:
        assert restored._recycle_protection_error
        with pytest.raises(storage.StorageError) as unsafe:
            restored.delete_record(r.job_id, keep_files=False)
        assert unsafe.value.code == "STORAGE_RECOVERY_UNAVAILABLE"
        assert restored.jobs[r.job_id].job_dir == r.job_dir
    assert (r.job_dir / "05_audio/seg_0001.wav").read_bytes() == b"cache"
    assert source.read_bytes() == b"ORIGINAL-MUST-SURVIVE"


def test_recycled_id_replaced_by_new_directory_is_not_silently_acknowledged(env):
    c, m, r, source = env
    result = retire(c, r).json()
    r.job_dir.mkdir()
    (r.job_dir / "new-user-file").write_bytes(b"NEW")
    response = retire(c, r)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "STORAGE_PLAN_CHANGED"
    assert (r.job_dir / "new-user-file").read_bytes() == b"NEW"
    assert (Path(result["recovery_path"]) / "05_audio/seg_0001.wav").read_bytes() == b"cache"


@pytest.mark.parametrize("keep_files", [True, False])
@pytest.mark.parametrize("replacement", ["root", "lock"])
def test_delete_asserts_root_and_published_writer_lock_identity_before_missing_check(env, tmp_path, keep_files, replacement):
    c, m, r, source = env
    if replacement == "root":
        m.jobs_root.rename(tmp_path / "old-root")
        m.jobs_root.mkdir()
        (m.jobs_root / ".task-owner.lock").write_bytes(b"NEW-ROOT")
    else:
        lock = m.jobs_root / ".task-owner.lock"
        lock.rename(m.jobs_root / ".previous-owner.lock")
        lock.write_bytes(b"REPLACEMENT")
    response = retire(c, r, keep_files=keep_files)
    assert response.status_code == 409 and response.json()["error"]["code"] == "STORAGE_UNSAFE_PATH"
    assert r.job_id in m.jobs
    preserved = (tmp_path / "old-root" / r.job_id) if replacement == "root" else r.job_dir
    assert (preserved / "05_audio/seg_0001.wav").read_bytes() == b"cache"


def test_task_directory_change_before_move_is_refused_without_moving_replacement(env, tmp_path, monkeypatch):
    c, m, r, source = env
    original = m._owner.job_location
    calls = 0
    def replaced(job_id, path, **kwargs):
        nonlocal calls
        calls += 1
        # operation + missing check + retire snapshot, then final check.
        if calls == 4:
            r.job_dir.rename(tmp_path / "previous-job")
            r.job_dir.mkdir()
            (r.job_dir / "new-user-file").write_bytes(b"NEW")
        return original(job_id, path, **kwargs)
    monkeypatch.setattr(m._owner, "job_location", replaced)
    response = retire(c, r)
    assert response.status_code == 409 and response.json()["error"]["code"] == "STORAGE_PLAN_CHANGED"
    assert (r.job_dir / "new-user-file").read_bytes() == b"NEW"
    assert (tmp_path / "previous-job/05_audio/seg_0001.wav").read_bytes() == b"cache"
    assert r.job_id in m.jobs


def test_last_moment_external_swap_preserves_both_trees_and_reports_unconfirmed_recovery(env, tmp_path, monkeypatch):
    import yt2zh.storage as storage
    c, m, r, source = env
    original = storage.os.rename
    previous = tmp_path / "previous-job"
    def swapped(src, dst, **kwargs):
        if src == r.job_id:
            original(r.job_dir, previous)
            r.job_dir.mkdir()
            (r.job_dir / "new-user-file").write_bytes(b"NEW")
        return original(src, dst, **kwargs)
    monkeypatch.setattr(storage.os, "rename", swapped)
    response = retire(c, r)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "STORAGE_RECOVERY_UNAVAILABLE"
    assert r.job_id in m.jobs
    assert (previous / "05_audio/seg_0001.wav").read_bytes() == b"cache"
    recovered = list(m._recycle.path.glob("*/task/new-user-file"))
    assert len(recovered) == 1 and recovered[0].read_bytes() == b"NEW"
    assert source.read_bytes() == b"ORIGINAL-MUST-SURVIVE"


@pytest.mark.parametrize("reference_kind", ["source", "voice", "options"])
def test_delete_maintenance_blocks_registration_of_new_reference(env, monkeypatch, reference_kind):
    import threading
    from yt2zh.storage import StorageError
    c, m, r, source = env
    other = m.create(str(source), JobOptions(mock=True))
    other.status.state = "done"; other._save()
    cache = r.job_dir / "05_audio/seg_0001.wav"
    ready, proceed = threading.Event(), threading.Event()
    original_retire = m._recycle.retire
    results, errors = [], []
    def paused(*args, **kwargs):
        ready.set()
        if not proceed.wait(5): raise AssertionError("test synchronization timed out")
        return original_retire(*args, **kwargs)
    monkeypatch.setattr(m._recycle, "retire", paused)
    def remove():
        try: results.append(m.delete_record(r.job_id, keep_files=False))
        except BaseException as exc: errors.append(exc)
    thread = threading.Thread(target=remove)
    thread.start()
    try:
        assert ready.wait(5)
        with pytest.raises(StorageError) as busy:
            if reference_kind == "source": m.create(str(cache), JobOptions(mock=True))
            elif reference_kind == "voice": m.create(str(source), JobOptions(mock=True, voice_ref_path=str(cache)))
            else: m.update_options(other.job_id, JobOptions(mock=True, voice_ref_path=str(cache)))
        assert busy.value.code == "JOB_BUSY"
    finally:
        proceed.set(); thread.join(5)
    assert not thread.is_alive() and not errors
    assert results[0]["disposition"] == "recycled" and not m._pending_references


@pytest.mark.parametrize("prepare_fails", [False, True])
def test_pending_reference_before_prepare_blocks_recycle_without_holding_global_lock(env, monkeypatch, prepare_fails):
    import threading
    from yt2zh.storage import StorageError
    c, m, r, source = env
    other = m.create(str(source), JobOptions(mock=True))
    other.status.state = "done"; other._save()
    cache = r.job_dir / "05_audio/seg_0001.wav"
    ready, proceed = threading.Event(), threading.Event()
    errors = []
    def paused(*args, **kwargs):
        ready.set()
        if not proceed.wait(5): raise AssertionError("test synchronization timed out")
        if prepare_fails: raise ValueError("synthetic invalid reference")
    monkeypatch.setattr(m, "prepare", paused)
    def update():
        try: m.update_options(other.job_id, JobOptions(mock=True, voice_ref_path=str(cache)))
        except BaseException as exc: errors.append(exc)
    thread = threading.Thread(target=update)
    thread.start()
    try:
        assert ready.wait(5)
        assert m.storage_plan(r.job_id)["protected_files"] == 1
        with pytest.raises(StorageError) as referenced: m.delete_record(r.job_id, keep_files=False)
        assert referenced.value.code == "STORAGE_SOURCE_IN_USE"
    finally:
        proceed.set(); thread.join(5)
    assert not thread.is_alive() and not m._pending_references
    assert bool(errors) == prepare_fails
    if prepare_fails:
        assert other.options.voice_ref_path is None
        assert m.delete_record(r.job_id, keep_files=False)["disposition"] == "recycled"
    else:
        assert other.options.voice_ref_path == str(cache)
        assert cache.read_bytes() == b"cache"

def test_rerun_cannot_invalidate_another_jobs_input(env):
    c, m, r, source = env
    cached = r.job_dir/"05_audio/seg_0001.wav"
    other = m.create(str(cached), JobOptions(mock=True))
    response = c.post(f"/jobs/{r.job_id}/rerun", json={"from_stage":"synthesize"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "STORAGE_SOURCE_IN_USE"
    assert cached.read_bytes() == b"cache"


def test_rerun_cannot_overwrite_own_reference_inside_job(env):
    c, m, r, source = env
    r.options.voice_ref_path = str(r.job_dir/"05_audio/seg_0001.wav")
    response = c.post(f"/jobs/{r.job_id}/rerun", json={"from_stage":"mux"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "STORAGE_SOURCE_IN_USE"

def test_cleaned_alignment_missing_promotes_mux_to_synthesis(env, monkeypatch):
    c, m, r, source = env
    r.status.stages["synthesize"] = "done"
    r.status.stages["align"] = "done"
    (r.job_dir/"05_synthesis.json").write_text(json.dumps({"segments":[{"id":1,"start":0,"end":1,"text":"a","tts_path":"05_audio/seg_0001.wav"}]}))
    (r.job_dir/"05_synthesis_cache.json").write_text('{"schema":1,"scope":"synthetic_storage_fixture"}')
    (r.job_dir/".cache-cleanup.json").write_text('{"status":"partial"}')
    # V7: valid cache requires an identity receipt, not just an existing filename.
    from yt2zh import review
    # This case isolates cleaned downstream cache with a current translation.
    # A missing/stale upstream receipt must instead promote rerun to translate.
    review.new_translation(r.job_dir / review.TRANSLATION, review.read_json(r.job_dir / review.TRANSLATION))
    review.record_stage(r.job_dir, "translate")
    assert review.stage_current(r.job_dir, "translate")
    review.record_stage(r.job_dir, "synthesize")
    assert r._stage_done("synthesize")
    stages = []
    monkeypatch.setattr(r,"_invalidate_from",lambda stage: stages.append(stage))
    monkeypatch.setattr(r,"run",lambda source: r.status)
    r.rerun(str(source), "mux")
    assert stages == ["synthesize"]
