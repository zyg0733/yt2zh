from __future__ import annotations
import asyncio
from array import array
import hashlib
import json
import os
import threading
import time
import wave
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from yt2zh import reference_audio as refs, wavutil, review
from yt2zh.backends.mock import mock_backends
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.job import JobRunner
from yt2zh.schemas import JobOptions
from yt2zh.server import create_app


def fixture(path, seconds=2, samples=None):
    wavutil.write_wav(path, samples if samples is not None else wavutil.sine(seconds))
    return path


def test_short_reference_inspection_preserves_input(tmp_path):
    path = fixture(tmp_path / "参考.wav")
    before = path.read_bytes()
    report = refs.inspect_reference(str(path))
    assert report["usable"] and report["selected_seconds"] == 2
    assert report["scope"] == "reference_pcm_not_voice_quality" and not report["warnings"]
    assert path.read_bytes() == before and str(tmp_path) not in json.dumps(report)


def test_long_reference_checks_exact_first_eight_seconds(tmp_path):
    path = fixture(tmp_path / "long.wav", 10)
    report = refs.inspect_reference(str(path))
    assert report["duration_seconds"] == 10 and report["selected_seconds"] == 8
    assert report["warnings"] == ["REFERENCE_WILL_BE_SLICED"]


def test_silent_selected_window_is_not_rescued_by_later_speech(tmp_path):
    path = fixture(tmp_path / "quiet-first.wav", samples=wavutil.silence(8) + wavutil.sine(2))
    assert not refs.inspect_reference(str(path))["usable"]


def test_silence_has_reason_and_cannot_be_used(tmp_path):
    report = refs.inspect_reference(str(fixture(tmp_path / "silence.wav", samples=wavutil.silence(2))))
    assert not report["usable"] and report["reason"]


def test_clipping_is_reported_separately_from_basic_usability(tmp_path):
    report = refs.inspect_reference(str(fixture(tmp_path / "clipped.wav", samples=array("h", [32767] * 16000))))
    assert report["usable"] and "REFERENCE_POSSIBLE_CLIPPING" in report["warnings"]


@pytest.mark.parametrize("kind", ["truncated", "garbage", "float", "missing", "relative"])
def test_invalid_reference_is_rejected_without_path_or_contents(tmp_path, kind):
    path = tmp_path / "private-secret.wav"
    if kind == "truncated":
        fixture(path); path.write_bytes(path.read_bytes()[:-4])
    elif kind == "garbage": path.write_bytes(b"private text")
    elif kind == "float":
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 3, 16000, 0, "NONE", "not compressed")); audio.writeframes(b"\0" * 48000)
    with pytest.raises(StageError) as caught:
        refs.inspect_reference(path.name if kind == "relative" else str(path))
    assert "private" not in caught.value.message and str(tmp_path) not in caught.value.message


def test_cancel_releases_inspection_capacity(tmp_path):
    path = fixture(tmp_path / "cancel.wav")
    with pytest.raises(JobCanceledError): refs.inspect_reference(str(path), lambda: True)
    assert refs.inspect_reference(str(path))["usable"]


def test_busy_is_explicit_and_does_not_start_io(monkeypatch):
    monkeypatch.setattr(refs, "_SLOTS", threading.BoundedSemaphore(0))
    with pytest.raises(StageError) as caught: refs.inspect_reference("/must-not-read.wav")
    assert caught.value.code == "MEDIA_INSPECTION_BUSY"


def test_authenticated_read_only_endpoint_and_invalid_envelope(tmp_path):
    path = fixture(tmp_path / "input.wav")
    app = create_app(jobs_root=tmp_path / "jobs", token="fixture-token")
    with TestClient(app) as client:
        route = "/media/reference-inspect"
        assert client.post(route, json={"source": str(path), "output": "wav"}).status_code == 401
        client.headers["X-YT2ZH-Token"] = "fixture-token"
        report = client.post(route, json={"source": str(path), "output": "wav"})
        assert report.status_code == 200 and report.headers["cache-control"] == "no-store"
        assert report.json()["usable"] and not app.state.manager.jobs
        bad = client.post(route, json={"source": str(path), "output": "wav", "secret": "must-not-echo"})
        assert bad.status_code == 422 and "must-not-echo" not in bad.text


@pytest.fixture
def reference_task(tmp_path):
    path = fixture(tmp_path / "source.wav", 6)
    options = JobOptions(mock=True, voice_ref_path=str(path), voice_ref_text="A synthetic reference.")
    runner = JobRunner(str(path), options, mock_backends(), tmp_path / "jobs")
    runner.run(str(path))
    assert runner.status.state == "done"
    return runner


def test_task_reference_is_owned_revision_and_receipt_bound(reference_task):
    runner = reference_task
    report = refs.task_reference(runner.job_dir)
    assert report["state"] == "current" and report["audio"] == "05_ref.wav"
    assert report["text"] == "A synthetic reference." and report["token"]
    assert report["revision"] == review.revision(runner.job_dir)


@pytest.mark.parametrize("tamper", ["audio", "text", "legacy", "outside", "revision"])
def test_stale_or_unbound_task_reference_is_unavailable(reference_task, tamper):
    runner = reference_task; root = runner.job_dir
    if tamper == "audio": fixture(root / "05_ref.wav", 1)
    elif tamper in ("text", "outside"):
        value = review.read_json(root / "05_voice_ref.json")
        value["ref_text" if tamper == "text" else "ref_audio"] = "tampered" if tamper == "text" else "/private-must-not-read.wav"
        review.atomic_json(root / "05_voice_ref.json", value)
    elif tamper == "legacy":
        value = review._receipt_data(root)
        value["stages"]["synthesize"]["files"].pop("05_ref.wav", None)
        review.atomic_json(root / review.RECEIPTS, value)
    else:
        document = review.get_review(root)
        edits = [{"id": row["id"], "text_zh": row["text_zh"] + "修改"} for row in document["segments"]]
        review.save_review(root, document["revision"], edits)
    report = refs.task_reference(root)
    assert report["state"] == "unavailable" and report["audio"] is None and report["text"] is None


@pytest.mark.parametrize("files", [None, [], ["05_voice_ref.json", "05_ref.wav"]])
def test_task_reference_rejects_malformed_captured_file_map(reference_task, monkeypatch, files):
    root = reference_task.job_dir
    captured = review._receipt_data(root)
    captured["stages"]["synthesize"]["files"] = files
    # A writer may replace the receipt after the first freshness check.
    original = review._receipt_data
    calls = 0
    def replace_after_first_read(job_dir):
        nonlocal calls
        calls += 1
        return original(job_dir) if calls == 1 else captured
    monkeypatch.setattr(review, "_receipt_data", replace_after_first_read)
    monkeypatch.setattr(refs, "inspect_reference", lambda *_: pytest.fail("unbound file map reached PCM inspection"))
    assert refs.task_reference(root)["state"] == "unavailable"


def test_task_reference_rejects_revision_change_before_capture(reference_task, monkeypatch):
    root = reference_task.job_dir
    original = review.stage_current
    initial = review.revision(root)
    def change_after_freshness_check(job_dir, stage):
        result = original(job_dir, stage)
        review.new_translation(root / review.TRANSLATION, review.load_document(root))
        review.record_stage(root, "synthesize")
        return result
    monkeypatch.setattr(review, "stage_current", change_after_freshness_check)
    monkeypatch.setattr(refs, "inspect_reference", lambda *_: pytest.fail("stale captured revision reached PCM inspection"))
    report = refs.task_reference(root)
    assert report["state"] == "unavailable" and report["revision"] == initial
    assert review.revision(root) != initial


@pytest.mark.parametrize("change", ["reference", "receipt", "revision"])
def test_task_reference_rejects_new_valid_snapshot_during_inspection(reference_task, monkeypatch, change):
    root = reference_task.job_dir
    initial = review.revision(root)
    original = refs.inspect_reference
    def replace_after_inspection(source, is_canceled=None):
        report = original(source, is_canceled)
        if change == "reference":
            fixture(root / "05_ref.wav", 1)
            value = review.read_json(root / "05_voice_ref.json")
            value["ref_text"] = "A different synthetic reference."
            review.atomic_json(root / "05_voice_ref.json", value)
            review.record_stage(root, "synthesize")
        elif change == "revision":
            review.new_translation(root / review.TRANSLATION, review.load_document(root))
            review.record_stage(root, "synthesize")
        else:
            value = review._receipt_data(root)
            value["stages"]["synthesize"]["revision_number"] += 1
            review.atomic_json(root / review.RECEIPTS, value)
        assert review.stage_current(root, "synthesize")
        return report
    monkeypatch.setattr(refs, "inspect_reference", replace_after_inspection)
    report = refs.task_reference(root)
    assert report["state"] == "unavailable" and report["revision"] == initial
    assert report["audio"] is None and report["text"] is None and report["token"] is None


def test_async_reference_completes_normally(tmp_path):
    path = fixture(tmp_path / "test.wav")
    async def run(): return await refs.inspect_reference_async(str(path))
    assert asyncio.run(run())["usable"]


@pytest.fixture
def controlled_reference_worker(monkeypatch):
    """Pause the real PCM worker after it owns capacity, until cancellation."""
    entered, observed, exited = threading.Event(), threading.Event(), threading.Event()
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(refs, "_SLOTS", slots)
    original_check, original_inspect = refs.media._check_cancel, refs.inspect_reference
    def controlled_check(is_canceled):
        original_check(is_canceled)
        if is_canceled is not None and not entered.is_set():
            entered.set()
            deadline = time.monotonic() + 2
            while not is_canceled() and time.monotonic() < deadline:
                time.sleep(0.005)
            assert is_canceled(), "PCM worker did not observe cancellation"
            observed.set()
        original_check(is_canceled)
    def tracked_inspection(source, is_canceled=None):
        try:
            return original_inspect(source, is_canceled)
        finally:
            exited.set()
    monkeypatch.setattr(refs.media, "_check_cancel", controlled_check)
    monkeypatch.setattr(refs, "inspect_reference", tracked_inspection)
    return entered, observed, exited, slots


async def wait_for_worker(entered):
    async def wait():
        while not entered.is_set():
            await asyncio.sleep(0.001)
    await asyncio.wait_for(wait(), timeout=2)


def test_async_disconnect_stops_worker_and_releases_slot(tmp_path, controlled_reference_worker):
    path = fixture(tmp_path / "disconnected.wav")
    entered, observed, exited, slots = controlled_reference_worker
    disconnected = threading.Event()
    async def probe(): return disconnected.is_set()
    async def run():
        pending = asyncio.create_task(refs.inspect_reference_async(str(path), probe))
        await wait_for_worker(entered)
        assert not slots.acquire(blocking=False)
        disconnected.set()
        with pytest.raises(JobCanceledError):
            await asyncio.wait_for(pending, timeout=2)
        assert observed.is_set() and exited.is_set()
    asyncio.run(run())
    assert slots.acquire(blocking=False)
    slots.release()
    assert refs.inspect_reference(str(path))["usable"]


def test_async_task_cancel_waits_for_worker_and_releases_slot(tmp_path, controlled_reference_worker):
    path = fixture(tmp_path / "task-canceled.wav")
    entered, observed, exited, slots = controlled_reference_worker
    async def run():
        pending = asyncio.create_task(refs.inspect_reference_async(str(path)))
        await wait_for_worker(entered)
        assert not slots.acquire(blocking=False)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, timeout=2)
        assert observed.is_set() and exited.is_set()
    asyncio.run(run())
    assert slots.acquire(blocking=False)
    slots.release()
    assert refs.inspect_reference(str(path))["usable"]


def test_explicit_late_selection_uses_exact_pcm_and_not_silent_prefix(tmp_path):
    path = fixture(tmp_path / "long.wav", samples=wavutil.silence(10) + wavutil.sine(3))
    first, last = 10 * 16000 + 1, 12 * 16000 + 7
    before = path.read_bytes()
    report = refs.inspect_reference(str(path), start_frame=first, end_frame=last)
    with wave.open(str(path), "rb") as audio:
        audio.setpos(first); pcm = audio.readframes(last-first)
    assert report["usable"] and not report["warnings"]
    assert report["total_frames"] == 13 * 16000
    assert report["selected_seconds"] == (last-first) / 16000
    assert report["selection"] == {"start_frame": first, "end_frame": last,
        "sample_rate": 16000, "channels": 1, "pcm_sha256": hashlib.sha256(pcm).hexdigest(),
        "token": report["selection"]["token"]}
    assert len(report["selection"]["token"]) == 64
    assert str(path) not in json.dumps(report) and path.read_bytes() == before


@pytest.mark.parametrize("start,end", [(None, 10), (0, None), (True, 100), (0, False),
    (0.0, 100), (0, 100.0), (-1, 100), (100, 100), (101, 100), (0, 128001), (159999, 160001)])
def test_selection_rejects_invalid_frames_without_clamp(tmp_path, start, end):
    path = fixture(tmp_path / "source.wav", 10)
    with pytest.raises(StageError) as caught:
        refs.inspect_reference(str(path), start_frame=start, end_frame=end)
    assert caught.value.code == "VOICE_REFERENCE_INVALID"


def test_selection_token_binds_range_and_file_version_but_never_exposes_path(tmp_path):
    path = fixture(tmp_path / "source.wav", samples=array("h", [1000] * 160000))
    a = refs.inspect_reference(str(path), start_frame=0, end_frame=16000)
    b = refs.inspect_reference(str(path), start_frame=16000, end_frame=32000)
    assert a["selection"]["pcm_sha256"] == b["selection"]["pcm_sha256"]
    assert a["selection"]["token"] != b["selection"]["token"]
    info = path.stat(); os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 10_000_000))
    c = refs.inspect_reference(str(path), start_frame=0, end_frame=16000)
    assert a["selection"]["pcm_sha256"] == c["selection"]["pcm_sha256"]
    assert a["selection"]["token"] != c["selection"]["token"]


def test_async_explicit_selection_matches_sync_inspection(tmp_path):
    path = fixture(tmp_path / "source.wav", 10)
    async def run():
        return await refs.inspect_reference_async(str(path), start_frame=1001, end_frame=32007)
    assert asyncio.run(run()) == refs.inspect_reference(str(path), start_frame=1001, end_frame=32007)


def test_write_selection_publishes_exact_frames_and_new_bound_token(tmp_path):
    path = fixture(tmp_path / "long.wav", 10); before = path.read_bytes()
    first, last = 48001, 144003
    preview = refs.inspect_reference(str(path), start_frame=first, end_frame=last)
    out = tmp_path / "selection.wav"
    published = refs.write_selection(str(path), out, first, last, preview["selection"]["token"])
    assert published == refs.inspect_reference(str(out), start_frame=0, end_frame=last-first)
    assert published["selection"]["pcm_sha256"] == preview["selection"]["pcm_sha256"]
    assert published["selection"]["token"] != preview["selection"]["token"]
    assert published["total_frames"] == last-first and path.read_bytes() == before
    assert not list(tmp_path.glob(".reference-selection-*"))


def test_late_inspection_reads_only_bounded_selected_pcm(tmp_path, monkeypatch):
    path = fixture(tmp_path / "long.wav", 30)
    consumed = []
    original = refs.media._BoundedWaveReader.read
    def read(self, size=-1):
        value = original(self, size); consumed.append(len(value)); return value
    monkeypatch.setattr(refs.media._BoundedWaveReader, "read", read)
    refs.inspect_reference(str(path), start_frame=20 * 16000 + 1, end_frame=21 * 16000 + 1)
    assert 32000 <= sum(consumed) <= 32000 + 4096


def test_selection_canceled_after_temporary_creation_does_not_publish(tmp_path, monkeypatch):
    path = fixture(tmp_path / "source.wav", 3); out = tmp_path / "selection.wav"
    token = refs.inspect_reference(str(path), start_frame=0, end_frame=16000)["selection"]["token"]
    canceled = threading.Event(); original = refs.tempfile.mkstemp
    def make(*args, **kwargs):
        result = original(*args, **kwargs); canceled.set(); return result
    monkeypatch.setattr(refs.tempfile, "mkstemp", make)
    with pytest.raises(JobCanceledError):
        refs.write_selection(str(path), out, 0, 16000, token, canceled.is_set)
    assert not out.exists() and not list(tmp_path.glob(".reference-selection-*"))


def test_selection_sync_failure_does_not_publish_or_modify_source(tmp_path, monkeypatch):
    path = fixture(tmp_path / "source.wav", 3); out = tmp_path / "selection.wav"
    original = path.read_bytes()
    token = refs.inspect_reference(str(path), start_frame=0, end_frame=16000)["selection"]["token"]
    def fail_sync(*args): raise OSError("simulated synchronization failure")
    monkeypatch.setattr(refs.os, "fsync", fail_sync)
    with pytest.raises(OSError, match="synchronization"):
        refs.write_selection(str(path), out, 0, 16000, token)
    assert path.read_bytes() == original and not out.exists()
    assert not list(tmp_path.glob(".reference-selection-*"))


@pytest.mark.parametrize("change", ["token", "source", "target", "late_target", "canceled"])
def test_write_selection_rejects_conflict_without_overwriting(tmp_path, monkeypatch, change):
    path = fixture(tmp_path / "source.wav", 3); out = tmp_path / "selection.wav"
    preview = refs.inspect_reference(str(path), start_frame=1, end_frame=16001)
    token = preview["selection"]["token"]
    if change == "token": token = "0" * 64
    elif change == "source":
        original = refs.inspect_reference
        def mutate(*args, **kwargs):
            result = original(*args, **kwargs)
            fixture(path, samples=wavutil.sine(3, freq=550))
            return result
        monkeypatch.setattr(refs, "inspect_reference", mutate)
    elif change == "target": out.write_bytes(b"retained old target")
    elif change == "late_target":
        original = refs.os.link
        def publish(source, target):
            Path(target).write_bytes(b"retained old target")
            return original(source, target)
        monkeypatch.setattr(refs.os, "link", publish)
    with pytest.raises((StageError, FileExistsError, JobCanceledError)):
        refs.write_selection(str(path), out, 1, 16001, token, lambda: change == "canceled")
    if change in {"target", "late_target"}: assert out.read_bytes() == b"retained old target"
    else: assert not out.exists()
    assert not list(tmp_path.glob(".reference-selection-*"))
