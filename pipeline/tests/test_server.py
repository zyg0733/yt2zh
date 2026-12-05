"""server 层测试（fastapi TestClient）：

- 错误信封：HTTPException 统一转 {"error": {code, message, stage}}
- rerun from_stage 非法值 → 422（不再静默死线程）
- SSE 订阅状态回放：终态立即补发 job 事件并结束流；运行中补发阶段快照
- PUT artifacts/translate：running 409、语义校验 422、原子写
- JobManager 重启恢复：扫描 jobs_root/*/job.json 重建注册表
"""

from __future__ import annotations

import json
import threading

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from yt2zh.backends.mock import mock_backends  # noqa: E402
from yt2zh.job import JobRunner  # noqa: E402
from yt2zh.schemas import JobOptions, Segment  # noqa: E402
from yt2zh.server import create_app  # noqa: E402
from yt2zh.storage import StorageError  # noqa: E402

from conftest import make_test_wav  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    app = create_app(jobs_root=tmp_path / "jobs", token="test-token")
    c = TestClient(app)
    c.headers["X-YT2ZH-Token"] = "test-token"
    c.app_state = app.state  # type: ignore[attr-defined]
    try:
        yield c
    finally:
        c.close()


def _auth_headers(token="test-token"):
    return {"X-YT2ZH-Token": token}


# ---------------------------------------------------------------------------
# 错误信封（契约 §4）
# ---------------------------------------------------------------------------


def test_401_error_envelope(tmp_path):
    app = create_app(jobs_root=tmp_path / "jobs", token="test-token")
    c = TestClient(app)
    resp = c.get("/jobs")
    assert resp.status_code == 401
    body = resp.json()
    assert body == {
        "error": {"code": "UNAUTHORIZED", "message": "invalid token", "stage": None}
    }


def test_404_error_envelope(client):
    resp = client.get("/jobs/nonexistent")
    assert resp.status_code == 404
    err = resp.json()["error"]
    assert err["code"] == "NOT_FOUND"
    assert "message" in err and "stage" in err


def test_409_error_envelope(client, tmp_path):
    runner = JobRunner("x", JobOptions(mock=True), mock_backends(), client.app_state.manager.jobs_root)
    runner.status.state = "running"
    client.app_state.manager.jobs[runner.job_id] = runner
    resp = client.post(
        f"/jobs/{runner.job_id}/rerun", json={"from_stage": "translate"}
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "CONFLICT"


def test_rerun_invalid_from_stage_422(client, tmp_path):
    """非法 from_stage 在 schema 层 422，而不是工作线程里 ValueError。"""
    runner = JobRunner("x", JobOptions(mock=True), mock_backends(), client.app_state.manager.jobs_root)
    client.app_state.manager.jobs[runner.job_id] = runner
    resp = client.post(f"/jobs/{runner.job_id}/rerun", json={"from_stage": "bogus"})
    assert resp.status_code == 422


def test_rerun_valid_from_stage_accepted(client, tmp_path):
    src = make_test_wav(tmp_path / "in.wav", seconds=6.0)
    runner = JobRunner(str(src), JobOptions(mock=True), mock_backends(), client.app_state.manager.jobs_root)
    runner.run(str(src))
    client.app_state.manager.jobs[runner.job_id] = runner
    resp = client.post(f"/jobs/{runner.job_id}/rerun", json={"from_stage": "mux"})
    assert resp.status_code == 200


@pytest.mark.parametrize("payload,expected", [({}, False), ({"retry_unknown": False}, False), ({"retry_unknown": True}, True)])
def test_rerun_requires_explicit_unknown_authorization_on_wire(client, monkeypatch, payload, expected):
    manager = client.app_state.manager
    runner = manager.create("synthetic.wav", JobOptions(mock=True))
    runner.status.state = "failed"
    calls = []
    monkeypatch.setattr(manager, "start", lambda r, source, **kwargs: calls.append(kwargs))
    response = client.post(f"/jobs/{runner.job_id}/rerun", json={"from_stage": "transcribe", **payload})
    assert response.status_code == 200
    assert calls == [{"from_stage": "transcribe", "retry_unknown_requests": expected}]


@pytest.mark.parametrize("value", ["true", "false", 1, 0, None])
def test_rerun_unknown_authorization_rejects_non_boolean_without_starting(client, monkeypatch, value):
    manager = client.app_state.manager
    runner = manager.create("synthetic.wav", JobOptions(mock=True))
    calls = []
    monkeypatch.setattr(manager, "start", lambda *args, **kwargs: calls.append(kwargs))
    response = client.post(f"/jobs/{runner.job_id}/rerun", json={"from_stage": "transcribe", "retry_unknown": value})
    assert response.status_code == 422
    assert calls == []


# ---------------------------------------------------------------------------
# SSE 状态回放
# ---------------------------------------------------------------------------


def _parse_sse(body: str) -> list[dict]:
    return [
        json.loads(line[len("data: "):])
        for line in body.splitlines()
        if line.startswith("data: ")
    ]


def test_sse_terminal_job_replays_and_closes(client, tmp_path):
    """订阅已终态任务：立即补发 job 事件并结束流（不再只有心跳）。"""
    src = make_test_wav(tmp_path / "in.wav", seconds=6.0)
    runner = JobRunner(str(src), JobOptions(mock=True, output="m4a"), mock_backends(), client.app_state.manager.jobs_root)
    runner.run(str(src))
    assert runner.status.state == "done"
    client.app_state.manager.jobs[runner.job_id] = runner

    resp = client.get(f"/jobs/{runner.job_id}/events")
    events = _parse_sse(resp.text)
    assert events, "终态任务订阅不应为空"
    assert events[0]["type"] == "job"
    assert events[0]["state"] == "done"
    assert events[0]["outputs"]["srt_bilingual"] == "07_bilingual.srt"


def test_sse_running_job_replays_stage_snapshot(client, tmp_path):
    runner = JobRunner("x", JobOptions(mock=True), mock_backends(), client.app_state.manager.jobs_root)
    runner.status.state = "running"
    runner.status.current_stage = "translate"
    runner.status.stages["download"] = "done"
    runner.status.stages["separate"] = "skipped"
    runner.status.stages["transcribe"] = "done"
    runner.status.stages["translate"] = "running"
    client.app_state.manager.jobs[runner.job_id] = runner

    # 逻辑层验证（避免 TestClient 对永不结束的流阻塞）
    events = client.app_state.manager.snapshot_events(runner.job_id)
    assert {e["stage"]: e["status"] for e in events} == {
        "download": "done",
        "separate": "skipped",
        "transcribe": "done",
        "translate": "running",
    }


def test_sse_reconnect_replays_latest_progress_without_mutating_job_or_leaking_old_stage(client):
    runner = JobRunner("synthetic", JobOptions(mock=True), mock_backends(), client.app_state.manager.jobs_root)
    runner.status.state = "running"
    runner.status.current_stage = "download"
    runner.status.stages["download"] = "running"
    client.app_state.manager.jobs[runner.job_id] = runner
    before = runner.status_path.read_bytes()
    runner.emit({"type": "progress", "stage": "download", "done": 10, "total": 100, "message": "current track"})
    latest = {"type": "progress", "stage": "download", "done": 30, "total": 100, "message": "current track"}
    runner.emit(latest)
    # Caller/listener mutation cannot change the stored replay snapshot.
    latest["done"] = 99
    events = client.app_state.manager.snapshot_events(runner.job_id)
    assert events == [{"type": "stage", "stage": "download", "status": "running"},
        {"type": "progress", "stage": "download", "done": 30, "total": 100, "message": "current track"}]
    events[-1]["done"] = 88
    assert runner.latest_progress_event()["done"] == 30
    assert runner.status_path.read_bytes() == before
    runner.emit({"type": "stage", "stage": "download", "status": "done"})
    runner.status.current_stage = "transcribe"
    runner.status.stages["download"] = "done"
    runner.status.stages["transcribe"] = "running"
    assert runner.latest_progress_event() is None
    runner.emit({"type": "progress", "stage": "download", "done": 100, "total": 100})
    assert runner.latest_progress_event() is None
    runner.emit({"type": "progress", "stage": "transcribe", "done": 1, "total": 4})
    runner.status.current_stage = "translate"
    runner.status.stages["translate"] = "running"
    sample = {"type":"inference", "role":"translate", "model":"index-translate-9b",
              "request_id":"1"*32, "stage":"translate", "activity":{"phase":"prefill", "prompt_tokens":120}}
    runner.emit(sample)
    assert client.app_state.manager.snapshot_events(runner.job_id)[-1] == sample
    runner.status.state = "canceled"
    assert runner.latest_progress_event() is None
    assert runner.latest_progress_event(inference=True) is None
    assert client.app_state.manager.snapshot_events(runner.job_id) == [{"type": "job", "state": "canceled", "outputs": None}]
    assert runner.status_path.read_bytes() == before


def test_sse_canceled_job_replays(client, tmp_path):
    runner = JobRunner("x", JobOptions(mock=True), mock_backends(), client.app_state.manager.jobs_root)
    runner.status.state = "canceled"
    runner._save()
    client.app_state.manager.jobs[runner.job_id] = runner
    resp = client.get(f"/jobs/{runner.job_id}/events")
    events = _parse_sse(resp.text)
    assert events[0] == {"type": "job", "state": "canceled", "outputs": None}


# ---------------------------------------------------------------------------
# PUT artifacts/translate 守卫 + 原子写 + 语义校验
# ---------------------------------------------------------------------------


def _mk_segments(n=2):
    return [
        {"id": i, "start": float(i), "end": float(i) + 1.0, "text": f"s{i}", "text_zh": f"译{i}"}
        for i in range(1, n + 1)
    ]


def test_put_translate_rejects_while_running(client, tmp_path):
    runner = JobRunner("x", JobOptions(mock=True), mock_backends(), client.app_state.manager.jobs_root)
    runner.status.state = "running"
    client.app_state.manager.jobs[runner.job_id] = runner
    resp = client.put(
        f"/jobs/{runner.job_id}/artifacts/translate", json={"segments": _mk_segments()}
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "CONFLICT"


def test_put_translate_validation(client, tmp_path):
    runner = JobRunner("x", JobOptions(mock=True), mock_backends(), client.app_state.manager.jobs_root)
    client.app_state.manager.jobs[runner.job_id] = runner
    url = f"/jobs/{runner.job_id}/artifacts/translate"

    # start >= end
    bad = [{"id": 1, "start": 2.0, "end": 1.0, "text": "a", "text_zh": "甲"}]
    assert client.put(url, json={"segments": bad}).status_code == 422
    # id 重复
    dup = _mk_segments() + [_mk_segments()[0]]
    assert client.put(url, json={"segments": dup}).status_code == 422
    # id 乱序
    segs = _mk_segments()
    segs.reverse()
    assert client.put(url, json={"segments": segs}).status_code == 422
    # 均未写入产物
    assert not (runner.job_dir / "04_translation.json").exists()


def test_put_translate_atomic_write_and_content(client, tmp_path):
    runner = JobRunner("x", JobOptions(mock=True), mock_backends(), client.app_state.manager.jobs_root)
    client.app_state.manager.jobs[runner.job_id] = runner
    resp = client.put(
        f"/jobs/{runner.job_id}/artifacts/translate", json={"segments": _mk_segments()}
    )
    assert resp.status_code == 200 and resp.json() == {"ok": True}
    path = runner.job_dir / "04_translation.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert [s["text_zh"] for s in data["segments"]] == ["译1", "译2"]
    # 原子写：不残留临时文件
    assert not list(runner.job_dir.glob("*.tmp"))


# ---------------------------------------------------------------------------
# JobManager 重启恢复
# ---------------------------------------------------------------------------


def test_manager_restores_jobs_on_startup(tmp_path):
    jobs_root = tmp_path / "jobs"
    src = make_test_wav(tmp_path / "in.wav", seconds=6.0)
    runner = JobRunner(str(src), JobOptions(mock=True, output="m4a"), mock_backends(), jobs_root)
    runner.run(str(src))
    job_id = runner.job_id

    app = create_app(jobs_root=jobs_root, token="t")
    manager = app.state.manager
    assert job_id in manager.jobs
    restored = manager.jobs[job_id]
    assert restored.status.state == "done"
    assert restored.options.mock is True
    assert not restored.is_canceled()  # 取消标志初始化非运行/未取消


def test_manager_restore_marks_interrupted_running_as_failed(tmp_path):
    jobs_root = tmp_path / "jobs"
    runner = JobRunner("x", JobOptions(mock=True), mock_backends(), jobs_root)
    # 模拟崩溃前停在 running
    runner.status.state = "running"
    runner.status.current_stage = "transcribe"
    runner.status.stages["download"] = "done"
    runner.status.stages["transcribe"] = "running"
    runner._save()

    app = create_app(jobs_root=jobs_root, token="t")
    restored = app.state.manager.jobs[runner.job_id]
    assert restored.status.state == "failed"
    assert restored.status.error is not None
    assert restored.status.error.code == "INTERNAL_ERROR"
    assert restored.status.stages["transcribe"] == "pending"  # 回置可重跑
    assert runner.job_id not in app.state.manager.threads


def test_manager_restore_skips_corrupt_job_dir(tmp_path):
    jobs_root = tmp_path / "jobs"
    bad = jobs_root / "badjob"
    bad.mkdir(parents=True)
    (bad / "job.json").write_text("{not json", encoding="utf-8")
    app = create_app(jobs_root=jobs_root, token="t")  # 不阻塞启动
    assert app.state.manager.jobs == {}


@pytest.mark.parametrize("reference", ["source", "voice_reference", "deleted_source"])
def test_implicit_resume_cannot_delete_another_jobs_referenced_audio(client, tmp_path, reference):
    manager = client.app_state.manager
    source = make_test_wav(tmp_path / "original.wav", seconds=6.0)
    owner = manager.create(str(source), JobOptions(mock=True, output="wav"))
    assert owner.run(str(source)).state == "done"
    protected = owner.job_dir / "05_audio/seg_0001.wav"
    original = protected.read_bytes()
    if reference == "voice_reference":
        other = manager.create(str(source), JobOptions(mock=True, voice_ref_path=str(protected)))
    else:
        other = manager.create(str(protected), JobOptions(mock=True))
    if reference == "deleted_source":
        other.status.state = "done"
        other._save()
        manager.delete_record(other.job_id)
    (owner.job_dir / "03_transcript.json").unlink()

    try:
        with pytest.raises(StorageError) as failure:
            manager.start(owner, str(source))
        assert failure.value.code == "STORAGE_SOURCE_IN_USE"
        assert protected.read_bytes() == original
        assert owner.status.state == "done"
        assert owner.job_id not in manager.threads
    finally:
        worker = manager.threads.get(owner.job_id)
        if worker is not None:
            worker.join(5)


@pytest.mark.parametrize("reference", ["source", "voice_reference"])
def test_create_cannot_register_new_reference_while_owner_worker_is_active(client, tmp_path, reference):
    manager = client.app_state.manager
    source = make_test_wav(tmp_path / "original.wav", seconds=6.0)
    owner = manager.create(str(source), JobOptions(mock=True, output="wav"))
    assert owner.run(str(source)).state == "done"
    protected = owner.job_dir / "05_audio/seg_0001.wav"
    stop = threading.Event()
    worker = threading.Thread(target=lambda: stop.wait(5), daemon=True)
    manager.threads[owner.job_id] = worker
    worker.start()
    try:
        options = JobOptions(mock=True, voice_ref_path=str(protected)) if reference == "voice_reference" else JobOptions(mock=True)
        selected_source = str(source) if reference == "voice_reference" else str(protected)
        with pytest.raises(StorageError) as failure:
            manager.create(selected_source, options)
        assert failure.value.code == "JOB_BUSY"
        assert set(manager.jobs) == {owner.job_id}
    finally:
        stop.set()
        worker.join(5)


def test_source_preview_readonly_legacy_titles_and_optional_safe_cover(client, monkeypatch):
    from yt2zh import source_presentation as display
    import hashlib
    manager = client.app_state.manager
    url = "https://www.youtube.com/watch?v=mockSrc0--A"
    runner = JobRunner(url, JobOptions(mock=True), mock_backends(), manager.jobs_root, title="我的任务")
    runner.status.state = "done"
    runner.status.stages["download"] = "done"
    runner._save()
    before = runner.status_path.read_bytes()
    receipt = runner.job_dir / "01_source_store.json"
    receipt.write_text(json.dumps({"manifest": {"complete": True,
        "source": {"provider": "youtube", "video_id": "mockSrc0--A"},
        "metadata": {"title": "  历史演讲  "}, "media": {"duration_seconds": 73.25}}}))
    restored = JobRunner.from_existing(runner.job_dir, mock_backends(), manager.jobs_root)
    manager.jobs[runner.job_id] = restored
    row = client.get("/jobs").json()[0]
    assert row["title"] == "我的任务" and row["source_preview"]["title"] == "历史演讲"
    assert row["source_preview"]["duration_seconds"] == 73.25
    assert runner.status_path.read_bytes() == before
    jpeg = b"\xff\xd8\xff" + b"wire jpeg" + b"\xff\xd9"
    poster = runner.job_dir / display.RECORD
    poster.write_text(json.dumps(display.make_record("当前演讲", 75, jpeg)))
    restored._load_source_preview()
    digest = hashlib.sha256(jpeg).hexdigest()
    restored.status.state = "running"
    replay = manager.snapshot_events(runner.job_id)
    # Close after the real snapshot so TestClient can collect the wire stream.
    monkeypatch.setattr(manager, "snapshot_events", lambda _id: replay + [{"type":"job","state":"canceled"}])
    wire = _parse_sse(client.get(f"/jobs/{runner.job_id}/events").text)
    assert wire[0]["stage"] == "download" and wire[0]["source_preview"]["cover_sha256"] == digest
    endpoint = f"/jobs/{runner.job_id}/cover/{digest}"
    r = client.get(endpoint)
    assert r.content == jpeg and r.headers["content-type"] == "image/jpeg"
    assert client.get(endpoint, headers={"X-YT2ZH-Token": "wrong"}).status_code == 401
    listed = client.get("/jobs").json()[0]["source_preview"]
    assert listed["cover_sha256"] == digest and "cover_jpeg" not in listed
    assert client.get(endpoint[:-1]).status_code == 404
    poster.write_text(json.dumps(display.make_record("替换", 75, jpeg[:-2] + b"X\xff\xd9")))
    assert client.get(endpoint).status_code == 404
    poster.unlink()
    poster.symlink_to(receipt)
    assert client.get(endpoint).status_code == 404
    assert runner.status_path.read_bytes() == before


def test_explicit_source_preview_fill_changes_only_display_and_is_idempotent(client, monkeypatch):
    from yt2zh import source_presentation as display
    from yt2zh.generation_identity import generation_fingerprint
    manager = client.app_state.manager
    source = "https://youtu.be/DemoVideo01?t=7"
    runner = JobRunner(source, JobOptions(mock=True), mock_backends(), manager.jobs_root, title="我的任务")
    manager.jobs[runner.job_id] = runner
    runner.status.state = "done"
    runner.status.stages["download"] = "done"
    runner._save()
    (runner.job_dir / "01_source.mp4").write_bytes(b"existing movie")
    (runner.job_dir / "requests.jsonl").write_bytes(b"existing request")
    protected = {p:p.read_bytes() for p in (runner.status_path,runner.job_dir/"01_source.mp4",runner.job_dir/"requests.jsonl")}
    generation = generation_fingerprint(runner.job_dir, "transcribe", runner.options)
    hits = []
    class OEmbed:
        status = 200
        def __init__(self, host, timeout): assert host == "www.youtube.com" and timeout == 4
        def request(self, method, path):
            assert method == "GET" and "DemoVideo01" in path and "t%3D7" not in path
            hits.append("oembed")
        def getresponse(self): return self
        def getheader(self,key,default): return "application/json"
        def read(self, limit):
            assert limit <= 32769
            return b'{"provider_name":"YouTube","title":"Manual talk","thumbnail_url":"https://i.ytimg.com/vi/DemoVideo01/hqdefault.jpg"}'
        def close(self): pass
    monkeypatch.setattr(display.http.client, "HTTPSConnection", OEmbed)
    jpeg = b"\xff\xd8\xff" + b"wire" + b"\xff\xd9"
    def cover(url, info):
        hits.append("cover")
        assert info["id"] == "DemoVideo01"
        return jpeg
    monkeypatch.setattr(display,"youtube_cover",cover)
    endpoint = f"/jobs/{runner.job_id}/source-preview/fill"
    assert client.get("/jobs").status_code == 200 and hits == []
    assert client.post(endpoint, headers={"X-YT2ZH-Token":"wrong"}).status_code == 401 and hits == []
    filled = client.post(endpoint)
    assert filled.status_code == 200, filled.text
    preview = filled.json()["source_preview"]
    assert preview["title"] == "Manual talk" and filled.json()["job_id"] == runner.job_id
    assert client.get(f"/jobs/{runner.job_id}/cover/{preview['cover_sha256']}").content == jpeg
    saved = (runner.job_dir/display.RECORD).stat().st_mtime_ns
    assert client.post(endpoint).json() == filled.json() and hits == ["oembed","cover"]
    assert (runner.job_dir/display.RECORD).stat().st_mtime_ns == saved
    restored = JobRunner.from_existing(runner.job_dir, mock_backends(), manager.jobs_root)
    assert restored.status.source_preview.title == "Manual talk" and restored.status.title == "我的任务"
    assert {p:p.read_bytes() for p in protected} == protected
    assert generation_fingerprint(runner.job_dir, "transcribe", runner.options) == generation


def test_source_preview_fill_canceled_changed_or_busy_job_keeps_original(client, monkeypatch):
    import asyncio
    from yt2zh import source_presentation as display, review
    manager = client.app_state.manager
    runner = JobRunner("https://youtu.be/DemoVideo01", JobOptions(mock=True), mock_backends(), manager.jobs_root)
    manager.jobs[runner.job_id] = runner
    endpoint = f"/jobs/{runner.job_id}/source-preview/fill"
    runner.status.state = "running"
    assert client.post(endpoint).status_code == 409
    runner.status.state = "done"
    runner._save()
    before = runner.status_path.read_bytes()
    async def disconnected(): return True
    monkeypatch.setattr(display, "fetch_missing", lambda *_: {"title":"late"})
    with pytest.raises(review.ReviewError, match="取消"):
        asyncio.run(manager.fill_source_preview(runner.job_id, disconnected))
    record = runner.job_dir/display.RECORD
    assert not record.exists() and runner.status.source_preview is None
    def changed(*args):
        record.write_text('{"title":"newer"}')
        return {"title":"late"}
    monkeypatch.setattr(display, "fetch_missing", changed)
    assert client.post(endpoint).status_code == 409 and record.read_text() == '{"title":"newer"}'
    record.unlink()
    record.symlink_to(runner.status_path)
    assert client.post(endpoint).status_code == 409
    assert record.is_symlink() and runner.status_path.read_bytes() == before


def test_installed_model_choices_only_list_local_regular_packages(client, tmp_path, monkeypatch):
    from yt2zh import model_discovery

    complete = tmp_path / "variant-a"
    partial = tmp_path / "variant-b"
    linked = tmp_path / "variant-c"
    for folder in (complete, partial, linked):
        folder.mkdir()
        (folder / "config.json").write_text("{}")
    (complete / "model.safetensors").write_bytes(b"content deliberately not loaded for listing")
    (linked / "model.safetensors").symlink_to(complete / "model.safetensors")
    monkeypatch.setattr(model_discovery, "candidates", lambda role: [
        ("oMLX", complete), ("LM Studio", partial), ("yt2zh", linked)])
    endpoint = "/runtime/model-candidates/translate"
    assert client.get(endpoint, headers=_auth_headers("invalid")).status_code == 401
    assert client.get("/runtime/model-candidates/unknown").status_code == 422
    response = client.get(endpoint)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == [{"origin": "oMLX", "name": "variant-a", "path": str(complete)}]
