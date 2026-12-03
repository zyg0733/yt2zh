"""Stable bounded upload reads; all transports are replaced before execution."""
from __future__ import annotations

import io
import os
from pathlib import Path
import threading
import time
import wave

import pytest

from yt2zh.backends import omlx_client as transport
from yt2zh.backends.cloud_client import OpenAIClient, OpenAICompatibleClient, SiliconFlowClient
from yt2zh.backends.omlx_client import OmlxClient, OmlxError, bounded_file_bytes
from yt2zh.backends.omlx_tts import OmlxTTS
from yt2zh.errors import JobCanceledError


def wav_bytes():
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(b"\x01\x01" * 1600)
    return output.getvalue()


def consumer(kind, path, tmp_path, monkeypatch, *, canceled=None, limit=None):
    classes = {"omlx": OmlxClient, "openai": OpenAIClient,
               "compatible": OpenAICompatibleClient, "siliconflow": SiliconFlowClient,
               "reference": OmlxClient}
    api = classes[kind](base_url="http://127.0.0.1:9999/v1", api_key="",
                        is_canceled=canceled, **({"max_upload_bytes": limit} if limit else {}))
    calls = []
    def send(request, **kwargs):
        calls.append(request)
        return wav_bytes() if request.full_url.endswith("/audio/speech") else b'{"text":"synthetic"}'
    monkeypatch.setattr(api, "_open", send)
    if kind == "reference":
        backend = OmlxTTS(model="Qwen3-TTS-12Hz-1.7B-Base-8bit", client=api)
        return lambda: backend.synthesize("你好", tmp_path / "dub.wav", path, "Synthetic reference"), calls
    return lambda: api.audio_transcriptions(path, "synthetic-asr"), calls


def test_stable_read_returns_exact_bytes_with_bounded_chunks(tmp_path, monkeypatch):
    data = bytes(range(256)) * 9000
    path = tmp_path / "input.bin"
    path.write_bytes(data)
    reads, checks = [], []
    read = os.read
    def measured(fd, size):
        reads.append(size)
        return read(fd, size)
    monkeypatch.setattr(transport.os, "read", measured)
    assert bounded_file_bytes(path, len(data), lambda: checks.append(True)) == data
    assert len(reads) >= 4 and all(0 < size <= 1024 * 1024 for size in reads)
    assert len(checks) == len(reads)


@pytest.mark.parametrize("kind", ["omlx", "openai", "compatible", "siliconflow", "reference"])
@pytest.mark.parametrize("damage", ["empty", "symlink", "oversize", "directory"])
def test_invalid_upload_rejected_before_post(tmp_path, monkeypatch, kind, damage):
    path = tmp_path / "input.wav"
    path.write_bytes(wav_bytes())
    if damage == "empty": path.write_bytes(b"")
    elif damage == "symlink":
        target = tmp_path / "protected.wav"
        target.write_bytes(wav_bytes())
        path.unlink()
        path.symlink_to(target)
    elif damage == "directory":
        path.unlink()
        path.mkdir()
    elif kind == "reference":
        with path.open("r+b") as stream:
            stream.truncate(14 * 1024 * 1024 + 4097)
    execute, calls = consumer(kind, path, tmp_path, monkeypatch,
                              limit=10 if damage == "oversize" and kind != "reference" else None)
    with pytest.raises(OmlxError) as failure:
        execute()
    assert failure.value.execution_state == "not_sent"
    assert calls == []
    assert not (tmp_path / "dub.wav").exists()
    if damage == "symlink": assert target.read_bytes() == wav_bytes()


@pytest.mark.parametrize("kind", ["omlx", "openai", "compatible", "siliconflow", "reference"])
def test_fifo_swap_at_open_is_nonblocking_and_never_posts(tmp_path, monkeypatch, kind):
    path = tmp_path / "input.wav"
    path.write_bytes(wav_bytes())
    execute, calls = consumer(kind, path, tmp_path, monkeypatch)
    original_open = os.open
    changed = False
    def swap_before_open(name, flags, *args, **kwargs):
        nonlocal changed
        if Path(name) == path and not changed:
            changed = True
            path.unlink()
            os.mkfifo(path)
        return original_open(name, flags, *args, **kwargs)
    monkeypatch.setattr(transport.os, "open", swap_before_open)
    failures = []
    def work():
        try: execute()
        except BaseException as exc: failures.append(exc)
    worker = threading.Thread(target=work, daemon=True)
    started = time.monotonic()
    worker.start()
    worker.join(0.5)
    promptly_rejected = not worker.is_alive()
    if not promptly_rejected:
        # Reap a regressed blocking FIFO reader before reporting the failure.
        writer = original_open(path, os.O_WRONLY | os.O_NONBLOCK)
        os.close(writer)
        worker.join(1)
    assert promptly_rejected, "raced FIFO read blocked before detecting the unsafe input"
    assert time.monotonic() - started < 0.5
    assert len(failures) == 1 and isinstance(failures[0], OmlxError)
    assert calls == []


@pytest.mark.parametrize("kind", ["omlx", "openai", "compatible", "siliconflow", "reference"])
@pytest.mark.parametrize("damage", ["replace", "mutate"])
def test_changed_file_during_read_rejected_before_post(tmp_path, monkeypatch, kind, damage):
    path = tmp_path / "input.wav"
    path.write_bytes(wav_bytes())
    before = path.stat()
    execute, calls = consumer(kind, path, tmp_path, monkeypatch)
    original_read = os.read
    changed = False
    def change_after_read(fd, size):
        nonlocal changed
        result = original_read(fd, size)
        if result and not changed:
            changed = True
            if damage == "replace":
                replacement = tmp_path / "new.wav"
                replacement.write_bytes(wav_bytes())
                replacement.replace(path)
            else:
                with path.open("r+b") as stream:
                    stream.seek(50)
                    stream.write(b"\x02\x02")
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
        return result
    monkeypatch.setattr(transport.os, "read", change_after_read)
    with pytest.raises(OmlxError) as failure:
        execute()
    assert changed and failure.value.execution_state == "not_sent"
    assert calls == []


def test_growth_is_read_at_most_limit_plus_one_and_rejected(tmp_path, monkeypatch):
    path = tmp_path / "input.bin"
    path.write_bytes(b"original")
    read, chunks = os.read, []
    changed = False
    def grow(fd, size):
        nonlocal changed
        chunk = read(fd, size)
        chunks.append(chunk)
        if not changed:
            changed = True
            with path.open("ab") as stream: stream.write(b"x" * 100)
        return chunk
    monkeypatch.setattr(transport.os, "read", grow)
    with pytest.raises(OmlxError): bounded_file_bytes(path, 10)
    assert len(b"".join(chunks)) == 11


@pytest.mark.parametrize("kind", ["omlx", "openai", "compatible", "siliconflow", "reference"])
@pytest.mark.parametrize("when", ["before", "during"])
def test_cancelled_file_read_never_posts(tmp_path, monkeypatch, kind, when):
    path = tmp_path / "input.wav"
    path.write_bytes(wav_bytes())
    cancellation = threading.Event()
    if when == "before": cancellation.set()
    execute, calls = consumer(kind, path, tmp_path, monkeypatch, canceled=cancellation.is_set)
    read = os.read
    def cancel_on_read(fd, size):
        chunk = read(fd, size)
        cancellation.set()
        return chunk
    if when == "during": monkeypatch.setattr(transport.os, "read", cancel_on_read)
    with pytest.raises(JobCanceledError): execute()
    assert calls == []


@pytest.mark.parametrize("kind", ["omlx", "openai", "compatible", "siliconflow"])
def test_valid_upload_posts_exact_bounded_bytes_once(tmp_path, monkeypatch, kind):
    path = tmp_path / "input.wav"
    expected = wav_bytes()
    path.write_bytes(expected)
    execute, calls = consumer(kind, path, tmp_path, monkeypatch)
    assert execute()["text"] == "synthetic"
    assert len(calls) == 1 and calls[0].method == "POST"
    assert expected in calls[0].data
