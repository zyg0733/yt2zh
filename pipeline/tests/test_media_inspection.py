"""Real local-file and child-process behavior; ffprobe itself is explicitly injected."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import wave

import pytest
from fastapi.testclient import TestClient

from yt2zh import media_inspection as media, wavutil
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.schemas import JobOptions
from yt2zh.server import create_app
from yt2zh.stages import download


def audio_stream(**changes):
    return dict(codec_type="audio", codec_name="aac", channels=1, sample_rate="16000", duration="2", **changes)


def payload(video=False):
    streams = [audio_stream()]
    if video:
        streams.append(dict(codec_type="video", disposition=dict(attached_pic=0)))
    return dict(format=dict(duration="2"), streams=streams)


def local_file(tmp_path, suffix=".mp4"):
    path = tmp_path / ("含 空格 source" + suffix)
    path.write_bytes(b"explicit fake container")
    return path


def fake_probe(tmp_path, monkeypatch, code):
    executable = tmp_path / "ffprobe-fixture"
    executable.write_text(f"#!{sys.executable}\n" + code)
    executable.chmod(0o755)
    monkeypatch.setattr(media.shutil, "which", lambda name: str(executable) if name == "ffprobe" else None)
    return executable


def inspect_fixture(tmp_path, monkeypatch, data=None, suffix=".mp4", output="mp4"):
    source = local_file(tmp_path, suffix)
    monkeypatch.setattr(media, "probe_metadata", lambda path, is_canceled=None: data if data is not None else payload())
    return source, media.inspect_local_media(str(source), output, tmp_path)


def test_real_pcm_metadata_is_read_without_external_tool(tmp_path, monkeypatch):
    source = tmp_path / "真实 音轨.wav"
    wavutil.write_wav(source, wavutil.sine(2))
    monkeypatch.setattr(media, "probe_metadata", lambda *a: pytest.fail("valid PCM must use real WAV parser"))
    report = media.inspect_local_media(str(source), "mp4", tmp_path)
    assert report["schema_version"] == 1 and report["scope"] == "metadata_not_full_decode_or_quality"
    assert report["duration_seconds"] == 2 and report["has_audio"] and not report["has_video"]
    assert report["effective_output"] == "m4a" and report["size_bytes"] == source.stat().st_size
    assert report["disk"]["minimum_bytes"] >= 2 * 32000 + 4096
    assert str(tmp_path) not in json.dumps(report)


@pytest.mark.parametrize("output", ["m4a", "wav"])
def test_explicit_audio_output_is_preserved(tmp_path, monkeypatch, output):
    _, report = inspect_fixture(tmp_path, monkeypatch, output=output)
    assert report["effective_output"] == output


def test_attached_cover_art_is_not_a_video_output(tmp_path, monkeypatch):
    data = payload()
    data["streams"].append(dict(codec_type="video", disposition=dict(attached_pic=1)))
    _, report = inspect_fixture(tmp_path, monkeypatch, data, suffix=".m4a")
    assert not report["has_video"] and report["effective_output"] == "m4a"


def test_real_video_track_controls_copy_budget_even_with_audio_suffix(tmp_path, monkeypatch):
    source, report = inspect_fixture(tmp_path, monkeypatch, payload(True), suffix=".m4a")
    assert report["has_video"] and report["effective_output"] == "mp4"
    assert report["disk"]["minimum_bytes"] == source.stat().st_size + 2 * 32000 + 4096


@pytest.mark.parametrize("source_kind", ["relative", "url", "directory", "empty", "fifo", "unsupported"])
def test_invalid_local_input_never_starts_probe(tmp_path, monkeypatch, source_kind):
    source = tmp_path / "bad.wav"
    if source_kind == "relative": value = "bad.wav"
    elif source_kind == "url": value = "https://example.test/private.wav"
    elif source_kind == "directory": source.mkdir(); value = str(source)
    elif source_kind == "fifo": os.mkfifo(source); value = str(source)
    elif source_kind == "unsupported": source = local_file(tmp_path, ".txt"); value = str(source)
    else: source.touch(); value = str(source)
    monkeypatch.setattr(media, "probe_metadata", lambda *a: pytest.fail("invalid input must not spawn"))
    with pytest.raises(StageError) as error:
        media.inspect_local_media(value, "mp4", tmp_path)
    assert error.value.code in {"MEDIA_INVALID_SOURCE", "MEDIA_UNSUPPORTED"}
    assert str(tmp_path) not in error.value.message


@pytest.mark.parametrize("duration", [None, "N/A", "nan", "inf", "0", "-1", "1e308"])
def test_invalid_or_unrepresentable_duration_is_stable_error(tmp_path, monkeypatch, duration):
    data = payload(); data["format"]["duration"] = duration
    data["streams"][0]["duration"] = duration
    with pytest.raises(StageError) as error:
        inspect_fixture(tmp_path, monkeypatch, data)
    assert error.value.code == "MEDIA_DURATION_INVALID"


@pytest.mark.parametrize("change", [dict(codec_name="unknown"), dict(channels=0), dict(sample_rate="0"), dict(channels=None)])
def test_invalid_audio_track_is_not_ready(tmp_path, monkeypatch, change):
    data = payload(); data["streams"][0].update(change)
    with pytest.raises(StageError) as error:
        inspect_fixture(tmp_path, monkeypatch, data)
    assert error.value.code == "MEDIA_MISSING_AUDIO"


def test_media_without_audio_is_rejected(tmp_path, monkeypatch):
    data = payload(True); data["streams"].pop(0)
    with pytest.raises(StageError) as error:
        inspect_fixture(tmp_path, monkeypatch, data)
    assert error.value.code == "MEDIA_MISSING_AUDIO"


@pytest.mark.parametrize("free,status", [(0, "insufficient"), (100000, "low"), (10**9, "sufficient"), (None, "unknown")])
def test_disk_budget_status_and_minimum_have_estimate_semantics(tmp_path, monkeypatch, free, status):
    def usage(root):
        if free is None: raise OSError("unavailable")
        return SimpleNamespace(free=free)
    monkeypatch.setattr(media.shutil, "disk_usage", usage)
    _, report = inspect_fixture(tmp_path, monkeypatch)
    assert report["disk"]["status"] == status
    assert report["disk"]["recommended_bytes"] > report["disk"]["minimum_bytes"]
    assert any("不保证" in text for text in report["warnings"])


def test_truncated_wav_header_is_rejected_without_ffprobe_fallback(tmp_path, monkeypatch):
    source = tmp_path / "truncated.wav"
    wavutil.write_wav(source, wavutil.sine(2))
    source.write_bytes(source.read_bytes()[:100])
    monkeypatch.setattr(media, "probe_metadata", lambda *a: pytest.fail("truncation must not be hidden by ffprobe"))
    with pytest.raises(StageError) as error:
        media.inspect_local_media(str(source), "wav", tmp_path)
    assert error.value.code == "MEDIA_PROBE_FAILED"


def test_malformed_wav_chunk_inventory_is_bounded(tmp_path):
    source = tmp_path / "chunks.wav"
    junk = (b"JUNK" + struct.pack("<I", 0)) * 3000
    source.write_bytes(b"RIFF" + struct.pack("<I", len(junk) + 4) + b"WAVE" + junk)
    with pytest.raises(StageError) as error:
        media.inspect_local_media(str(source), "wav", tmp_path)
    assert error.value.code == "MEDIA_PROBE_OUTPUT_LIMIT"


def test_probe_uses_local_protocol_format_limits_and_no_report_env(tmp_path, monkeypatch):
    source = local_file(tmp_path)
    arguments = tmp_path / "arguments.json"
    fake_probe(tmp_path, monkeypatch, "import sys,os,json\n" + f"open({str(arguments)!r},'w').write(json.dumps([sys.argv[1:],os.environ.get('FFREPORT')]))\n" + f"print({json.dumps(payload())!r})\n")
    monkeypatch.setenv("FFREPORT", "file=private-report.log")
    assert media.inspect_local_media(str(source), "mp4", tmp_path)["has_audio"]
    args, report_env = json.loads(arguments.read_text())
    assert args[args.index("-protocol_whitelist") + 1] == "file"
    assert "concat" not in args[args.index("-format_whitelist") + 1]
    assert args[args.index("-max_streams") + 1] == "32" and report_env is None
    entries = args[args.index("-show_entries") + 1]
    assert "format_tags" not in entries
    assert "stream_tags=language" in entries
    assert "stream_tags=" not in entries.replace("stream_tags=language", "")


@pytest.mark.parametrize("pipe", ["stdout", "stderr"])
def test_process_output_is_limited_during_execution(tmp_path, monkeypatch, pipe):
    source = local_file(tmp_path)
    fake_probe(tmp_path, monkeypatch, f"import os\nwhile True: os.write({1 if pipe == 'stdout' else 2}, b'x'*65536)\n")
    with pytest.raises(StageError) as error:
        media.inspect_local_media(str(source), "mp4", tmp_path)
    assert error.value.code == "MEDIA_PROBE_OUTPUT_LIMIT"


def test_probe_timeout_kills_and_reaps_child(tmp_path, monkeypatch):
    source = local_file(tmp_path)
    fake_probe(tmp_path, monkeypatch, "import time\ntime.sleep(20)\n")
    original = media.subprocess.Popen
    processes = []
    def capture(*args, **kwargs):
        proc = original(*args, **kwargs); processes.append(proc); return proc
    monkeypatch.setattr(media.subprocess, "Popen", capture)
    monkeypatch.setattr(media, "PROBE_TIMEOUT", 0.3)
    with pytest.raises(StageError) as error:
        media.inspect_local_media(str(source), "mp4", tmp_path)
    assert error.value.code == "MEDIA_PROBE_TIMEOUT"
    assert processes and processes[0].returncode is not None
    with pytest.raises(ProcessLookupError): os.kill(processes[0].pid, 0)


def test_probe_cancellation_kills_stubborn_child(tmp_path, monkeypatch):
    source = local_file(tmp_path); pid_file = tmp_path / "pid"
    fake_probe(tmp_path, monkeypatch, f"import os,time,signal\nsignal.signal(signal.SIGTERM,signal.SIG_IGN)\nopen({str(pid_file)!r},'w').write(str(os.getpid()))\ntime.sleep(20)\n")
    with pytest.raises(JobCanceledError):
        media.inspect_local_media(str(source), "mp4", tmp_path, lambda: pid_file.exists())
    with pytest.raises(ProcessLookupError): os.kill(int(pid_file.read_text()), 0)


def test_nonzero_probe_error_never_exposes_stderr_paths(tmp_path, monkeypatch):
    source = local_file(tmp_path)
    fake_probe(tmp_path, monkeypatch, f"import sys\nprint({str(source)!r},file=sys.stderr)\nsys.exit(1)\n")
    with pytest.raises(StageError) as error:
        media.inspect_local_media(str(source), "mp4", tmp_path)
    assert error.value.code == "MEDIA_PROBE_FAILED" and str(source) not in error.value.message


def test_exit_zero_with_error_stderr_is_not_green(tmp_path, monkeypatch):
    source = local_file(tmp_path)
    fake_probe(tmp_path, monkeypatch, f"import sys\nprint({json.dumps(payload())!r})\nprint('corrupted packet',file=sys.stderr)\n")
    with pytest.raises(StageError) as error:
        media.inspect_local_media(str(source), "mp4", tmp_path)
    assert error.value.code == "MEDIA_PROBE_FAILED"


def test_async_cancel_waits_for_probe_cleanup(tmp_path, monkeypatch):
    source = local_file(tmp_path); pid_file = tmp_path / "pid"
    fake_probe(tmp_path, monkeypatch,
               f"import os,time\nready={str(pid_file)!r}\n"
               "with open(ready+'.tmp','w') as handle: handle.write(str(os.getpid()))\n"
               "os.replace(ready+'.tmp',ready)\ntime.sleep(20)\n")
    async def scenario():
        task = asyncio.create_task(media.inspect_local_async(str(source), "mp4", tmp_path))
        try:
            deadline = time.monotonic() + 5
            while not pid_file.exists():
                if task.done():
                    await task  # An actual inspection failure remains visible.
                    pytest.fail("inspection ended before the synthetic child announced startup")
                if time.monotonic() >= deadline:
                    pytest.fail("synthetic probe did not announce startup within 5 seconds")
                await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError): await task
            with pytest.raises(ProcessLookupError): os.kill(int(pid_file.read_text()), 0)
        finally:
            # Failed readiness assertions must also stop/reap the owned probe.
            task.cancel()
            try: await task
            except asyncio.CancelledError: pass
    asyncio.run(scenario())


def test_async_disconnect_stops_probe(tmp_path, monkeypatch):
    source = local_file(tmp_path); pid_file = tmp_path / "pid"
    fake_probe(tmp_path, monkeypatch, f"import os,time\nopen({str(pid_file)!r},'w').write(str(os.getpid()))\ntime.sleep(20)\n")
    async def disconnected(): return pid_file.exists()
    async def scenario():
        with pytest.raises(JobCanceledError):
            await media.inspect_local_async(str(source), "mp4", tmp_path, disconnected)
    asyncio.run(scenario())
    with pytest.raises(ProcessLookupError): os.kill(int(pid_file.read_text()), 0)


def test_finished_parent_does_not_leave_a_live_group_child(tmp_path, monkeypatch):
    source = local_file(tmp_path); child_pid = tmp_path / "child-pid"
    fake_probe(tmp_path, monkeypatch, "import os,time,signal\n" +
        "child=os.fork()\n" +
        f"if child: open({str(child_pid)!r},'w').write(str(child)); os._exit(0)\n" +
        "signal.signal(signal.SIGTERM,signal.SIG_IGN)\ntime.sleep(20)\n")
    monkeypatch.setattr(media, "PROBE_TIMEOUT", 1.5)
    with pytest.raises(StageError) as error:
        media.inspect_local_media(str(source), "mp4", tmp_path)
    assert error.value.code == "MEDIA_PROBE_TIMEOUT" and child_pid.exists()
    pid = int(child_pid.read_text())
    for _ in range(100):
        try: os.kill(pid, 0)
        except ProcessLookupError: return
        time.sleep(0.01)
    pytest.fail("probe process-group child was left alive")


def test_concurrent_inspection_is_rejected_without_starting_another_worker(tmp_path, monkeypatch):
    source = local_file(tmp_path)
    first = media._INSPECTIONS.acquire(blocking=False)
    second = media._INSPECTIONS.acquire(blocking=False)
    try:
        assert first and second
        monkeypatch.setattr(media, "probe_metadata", lambda *a: pytest.fail("capacity refusal must precede probe"))
        with pytest.raises(StageError) as error:
            media.inspect_local_media(str(source), "mp4", tmp_path)
        assert error.value.code == "MEDIA_INSPECTION_BUSY"
    finally:
        if first: media._INSPECTIONS.release()
        if second: media._INSPECTIONS.release()


def test_authenticated_inspect_is_readonly_and_create_rechecks_disk(tmp_path, monkeypatch):
    source = tmp_path / "input.wav"; wavutil.write_wav(source, wavutil.sine(2))
    app = create_app(tmp_path / "jobs", token="t")
    monkeypatch.setattr(media.shutil, "disk_usage", lambda root: SimpleNamespace(free=10**9))
    with TestClient(app) as client:
        denied = client.post("/media/inspect", json=dict(source=str(source), output="mp4"))
        assert denied.status_code == 401
        assert denied.headers["cache-control"] == "no-store" and denied.headers["x-content-type-options"] == "nosniff"
        client.headers["X-YT2ZH-Token"] = "t"
        response = client.post("/media/inspect", json=dict(source=str(source), output="mp4"))
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert app.state.manager.jobs == {} and not list((tmp_path / "jobs").glob("*/job.json"))
        monkeypatch.setattr(media.shutil, "disk_usage", lambda root: SimpleNamespace(free=0))
        response = client.post("/jobs", json=dict(url=str(source), options=JobOptions(mock=True, output="mp4").model_dump()))
        assert response.status_code == 422 and response.json()["error"]["code"] == "MEDIA_DISK_INSUFFICIENT"
        assert response.headers["cache-control"] == "no-store" and response.headers["x-content-type-options"] == "nosniff"
        assert app.state.manager.jobs == {}


def test_create_rechecks_corrupt_file_after_successful_preview(tmp_path):
    source = tmp_path / "input.wav"; wavutil.write_wav(source, wavutil.sine(2))
    app = create_app(tmp_path / "jobs", token="t")
    with TestClient(app) as client:
        client.headers["X-YT2ZH-Token"] = "t"
        assert client.post("/media/inspect", json=dict(source=str(source), output="wav")).status_code == 200
        source.write_bytes(source.read_bytes()[:100])
        response = client.post("/jobs", json=dict(url=str(source), options=JobOptions(mock=True, output="wav").model_dump()))
        assert response.status_code == 422 and response.json()["error"]["code"] == "MEDIA_PROBE_FAILED"
        assert app.state.manager.jobs == {}


def test_create_stores_actual_audio_output_mapping(tmp_path, monkeypatch):
    source = tmp_path / "input.wav"; wavutil.write_wav(source, wavutil.sine(2))
    app = create_app(tmp_path / "jobs", token="t")
    monkeypatch.setattr(app.state.manager, "start", lambda *a, **kw: None)
    with TestClient(app) as client:
        client.headers["X-YT2ZH-Token"] = "t"
        response = client.post("/jobs", json=dict(url=str(source), options=JobOptions(mock=True, output="mp4").model_dump()))
        assert response.status_code == 200
        runner = app.state.manager.jobs[response.json()["job_id"]]
        assert runner.options.output == "m4a"


def test_bad_inspection_request_has_redacted_stable_error_envelope(tmp_path):
    app = create_app(tmp_path / "jobs", token="t")
    with TestClient(app) as client:
        client.headers["X-YT2ZH-Token"] = "t"
        response = client.post("/media/inspect", json=dict(source="private-source", output="avi"))
    assert response.status_code == 422 and response.json()["error"]["code"] == "MEDIA_INSPECTION_REQUEST_INVALID"
    assert response.headers["cache-control"] == "no-store" and response.headers["x-content-type-options"] == "nosniff"
    assert "private-source" not in response.text and app.state.manager.jobs == {}


@pytest.mark.parametrize("actual_video,suffix", [(True, ".m4a"), (False, ".mp4")])
def test_download_keeps_actual_video_and_rechecks_output_policy(tmp_path, monkeypatch, actual_video, suffix):
    source = local_file(tmp_path, suffix)
    monkeypatch.setattr(media, "probe_metadata", lambda *a: payload(actual_video))
    job = tmp_path / "job"; job.mkdir()
    monkeypatch.setattr(download, "run_ffmpeg", lambda args, **kw: wavutil.write_wav(Path(args[-1]), wavutil.sine(2)))
    ctx = SimpleNamespace(job_dir=job, options=JobOptions(mock=True, output="mp4"), is_canceled=lambda: False, emit=lambda e: None)
    result = download.run(ctx, str(source))
    assert ctx.options.output == ("mp4" if actual_video else "m4a")
    assert (job / "01_source.mp4").exists() == actual_video
    assert ("01_source.mp4" in result.artifacts) == actual_video


@pytest.mark.parametrize("damage", ["silent", "truncated"])
def test_download_rejects_unusable_real_pcm(tmp_path, monkeypatch, damage):
    source = tmp_path / "source.wav"; wavutil.write_wav(source, wavutil.sine(2))
    job = tmp_path / "job"; job.mkdir()
    def convert(args, **kw):
        target = Path(args[-1])
        wavutil.write_wav(target, wavutil.silence(2) if damage == "silent" else wavutil.sine(2))
        if damage == "truncated": target.write_bytes(target.read_bytes()[:100])
    monkeypatch.setattr(media.shutil, "which", lambda name: "/fake/ffmpeg" if name == "ffmpeg" else None)
    monkeypatch.setattr(download, "run_ffmpeg", convert)
    ctx = SimpleNamespace(job_dir=job, options=JobOptions(mock=True, output="wav"), is_canceled=lambda: False, emit=lambda e: None)
    with pytest.raises(StageError) as error: download.run(ctx, str(source))
    assert error.value.code == ("MEDIA_SILENT_AUDIO" if damage == "silent" else "DOWNLOAD_FAILED")


@pytest.mark.parametrize("kind", ["wav", "compressed", "video"])
def test_download_decode_uses_the_same_local_input_allowlist(tmp_path, monkeypatch, kind):
    source = local_file(tmp_path, ".wav" if kind == "wav" else ".mp4" if kind == "video" else ".m4a")
    if kind == "wav": wavutil.write_wav(source, wavutil.sine(2))
    monkeypatch.setattr(media, "probe_metadata", lambda *a: payload(kind == "video"))
    monkeypatch.setattr(media.shutil, "which", lambda name: "/fake/ffmpeg" if name == "ffmpeg" else None)
    calls = []
    def convert(args, **kw):
        calls.append(args); wavutil.write_wav(Path(args[-1]), wavutil.sine(2))
    monkeypatch.setattr(download, "run_ffmpeg", convert)
    job = tmp_path / "job"; job.mkdir()
    ctx = SimpleNamespace(job_dir=job, options=JobOptions(mock=True, output="wav"), is_canceled=lambda: False, emit=lambda e: None)
    download.run(ctx, str(source))
    args = calls[0]
    assert args[args.index("-protocol_whitelist") + 1] == "file"
    assert args[args.index("-format_whitelist") + 1] == media.LOCAL_FORMATS
    assert args.index("-protocol_whitelist") < args.index("-i")


def test_source_changed_during_decode_never_becomes_a_successful_import(tmp_path, monkeypatch):
    source = tmp_path / "input.wav"; wavutil.write_wav(source, wavutil.sine(2))
    monkeypatch.setattr(media.shutil, "which", lambda name: "/fake/ffmpeg" if name == "ffmpeg" else None)
    def convert(args, **kw):
        wavutil.write_wav(Path(args[-1]), wavutil.sine(2))
        wavutil.write_wav(source, wavutil.sine(3))
    monkeypatch.setattr(download, "run_ffmpeg", convert)
    job = tmp_path / "job"; job.mkdir()
    ctx = SimpleNamespace(job_dir=job, options=JobOptions(mock=True, output="wav"), is_canceled=lambda: False, emit=lambda e: None)
    with pytest.raises(StageError) as error: download.run(ctx, str(source))
    assert error.value.code == "MEDIA_INPUT_CHANGED"


@pytest.mark.parametrize("failure", ["launch", "timeout"])
def test_local_decode_process_failure_has_a_stable_redacted_error(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(download.shutil, "which", lambda name: "/fake/ffmpeg")
    def fail(*args, **kwargs):
        if failure == "launch": raise OSError(f"cannot open {tmp_path}/private-input.wav")
        raise subprocess.TimeoutExpired([str(tmp_path / "private-input.wav")], 1800)
    monkeypatch.setattr(download, "_run_cancellable", fail)
    with pytest.raises(StageError) as error:
        download.run_ffmpeg(["-i", str(tmp_path / "private-input.wav")])
    assert error.value.code == "DOWNLOAD_FAILED" and str(tmp_path) not in error.value.message


def test_local_video_copy_failure_has_a_stable_redacted_error(tmp_path, monkeypatch):
    source = local_file(tmp_path)
    monkeypatch.setattr(media, "probe_metadata", lambda *a: payload(True))
    def fail_copy(*args): raise OSError(f"cannot read {source}")
    monkeypatch.setattr(download.shutil, "copyfile", fail_copy)
    job = tmp_path / "job"; job.mkdir()
    ctx = SimpleNamespace(job_dir=job, options=JobOptions(mock=True, output="mp4"), is_canceled=lambda: False, emit=lambda e: None)
    with pytest.raises(StageError) as error: download.run(ctx, str(source))
    assert error.value.code == "DOWNLOAD_FAILED" and str(tmp_path) not in error.value.message
