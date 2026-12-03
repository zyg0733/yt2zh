"""Bounded reference inspection and explicit PCM copies; no inference or quality claims."""
from __future__ import annotations

import asyncio
from array import array
from contextlib import suppress
import hashlib
import math
import os
from pathlib import Path
import sys
import tempfile
import threading
import wave

from yt2zh import media_inspection as media, review
from yt2zh.errors import JobCanceledError, StageError

MAX_SECONDS = 8.0
MAX_BYTES = 14 * 1024 * 1024
_SLOTS = threading.BoundedSemaphore(2)


def reference_frame_range(total_frames: int, sample_rate: int,
                          start_frame: int | None = None,
                          end_frame: int | None = None) -> tuple[int, int]:
    """Resolve an exact, bounded PCM interval; never round or clamp a selection."""
    if (type(total_frames) is not int or type(sample_rate) is not int
            or total_frames <= 0 or sample_rate <= 0):
        raise ValueError("invalid PCM dimensions")
    if start_frame is None and end_frame is None:
        return 0, min(total_frames, int(MAX_SECONDS * sample_rate))
    if (type(start_frame) is not int or type(end_frame) is not int
            or not 0 <= start_frame < end_frame <= total_frames
            or end_frame - start_frame > int(MAX_SECONDS * sample_rate)):
        raise ValueError("invalid reference frame range")
    return start_frame, end_frame


def inspect_reference(source: str, is_canceled=None, *,
                      start_frame: int | None = None,
                      end_frame: int | None = None) -> dict:
    if not _SLOTS.acquire(blocking=False):
        raise StageError("MEDIA_INSPECTION_BUSY", "参考音频检查繁忙，请稍后重试", None)
    try:
        media._check_cancel(is_canceled)
        path = media.resolve_source(source)
        before = media._signature(path)
        if path.suffix.lower() != ".wav":
            raise ValueError("not WAV")
        metadata = media._wave_metadata(path, is_canceled)
        if metadata is None:
            raise ValueError("invalid PCM WAV")
        with path.open("rb") as raw:
            bounded = media._BoundedWaveReader(raw, is_canceled)
            with wave.open(bounded, "rb") as audio:
                rate, channels, width = audio.getframerate(), audio.getnchannels(), audio.getsampwidth()
                if width != 2 or channels < 1 or channels > 8 or rate <= 0:
                    raise ValueError("requires PCM16")
                total_frames = audio.getnframes()
                duration = total_frames / rate
                first, last = reference_frame_range(total_frames, rate, start_frame, end_frame)
                frames = last - first
                if frames * channels * width > MAX_BYTES:
                    raise ValueError("reference exceeds bounded preview")
                # Header parsing is bounded above; PCM reads use a separately
                # bounded frame count and check cancellation between chunks.
                bounded.bytes_left = MAX_BYTES
                audio.setpos(first)
                count, squares, clipped = 0, 0, 0
                pcm_hash = hashlib.sha256()
                remaining = frames
                while remaining:
                    media._check_cancel(is_canceled)
                    n = min(remaining, 65536)
                    data = audio.readframes(n)
                    if len(data) != n * channels * width:
                        raise ValueError("truncated reference")
                    pcm_hash.update(data)
                    samples = array("h"); samples.frombytes(data)
                    if sys.byteorder != "little": samples.byteswap()
                    squares += sum(x * x for x in samples)
                    clipped += sum(x <= -32768 or x >= 32767 for x in samples)
                    count += len(samples)
                    remaining -= n
        if media._signature(path) != before:
            raise ValueError("reference changed")
        media._check_cancel(is_canceled)
        rms = math.sqrt(squares / count) if count else 0
        warnings = []
        if duration > MAX_SECONDS and start_frame is None:
            warnings.append("REFERENCE_WILL_BE_SLICED")
        if clipped / max(count, 1) > 0.005: warnings.append("REFERENCE_POSSIBLE_CLIPPING")
        selection = {"start_frame": first, "end_frame": last, "sample_rate": rate,
                     "channels": channels, "pcm_sha256": pcm_hash.hexdigest()}
        # Preview tokens bind the actual opened file version as well as PCM.
        # No pathname or inode details are exposed; checking remains bounded
        # to the selected PCM instead of scanning an arbitrarily long source.
        selection["token"] = review.digest({"schema_version": 1, "source_stamp": before,
                                             "total_frames": total_frames, "selection": selection})
        return {"schema_version": 1, "scope": "reference_pcm_not_voice_quality",
                "duration_seconds": duration, "selected_seconds": frames / rate,
                "total_frames": total_frames, "selection": selection,
                "sample_rate": rate, "channels": channels,
                "usable": rms >= 100, "warnings": warnings,
                "reason": None if rms >= 100 else "所选参考声音太弱或静音，请换一段清晰语音"}
    except (OSError, ValueError, wave.Error, EOFError):
        raise StageError("VOICE_REFERENCE_INVALID", "参考音频不可用、已截断或不是支持的16位PCM WAV，请重新选择", None) from None
    finally:
        _SLOTS.release()


async def inspect_reference_async(source: str, is_disconnected=None, *,
                                  start_frame: int | None = None,
                                  end_frame: int | None = None) -> dict:
    canceled = threading.Event()
    # Keep default callers' invocation unchanged; explicit intervals are an
    # additional contract rather than a different default reference policy.
    selection = {} if start_frame is None and end_frame is None else {
        "start_frame": start_frame, "end_frame": end_frame}
    worker = asyncio.create_task(asyncio.to_thread(inspect_reference, source, canceled.is_set, **selection))
    async def monitor():
        while not worker.done():
            try:
                if is_disconnected is not None and await is_disconnected():
                    canceled.set(); return
            except Exception:
                canceled.set(); return
            await asyncio.sleep(0.05)
    watcher = asyncio.create_task(monitor())
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        canceled.set()
        with suppress(JobCanceledError, StageError): await asyncio.shield(worker)
        raise
    finally:
        canceled.set(); watcher.cancel()
        with suppress(asyncio.CancelledError): await watcher


def write_selection(source: str, output: Path, start_frame: int, end_frame: int,
                    expected_token: str, is_canceled=None) -> dict:
    """Copy checked PCM to a new WAV, without replacing any existing target.

    The returned inspection binds the new file's complete selected frames. The
    caller owns this immutable input and chooses whether to commit its path.
    """
    path = media.resolve_source(source)
    output = Path(output)
    before = media._signature(path)
    inspection = inspect_reference(str(path), is_canceled, start_frame=start_frame, end_frame=end_frame)
    if inspection["selection"]["token"] != expected_token:
        raise StageError("VOICE_REFERENCE_CHANGED", "参考音频或所选范围已变化，请重新检查", None)
    if not inspection["usable"]:
        raise StageError("VOICE_REFERENCE_INVALID", "所选参考声音太弱或静音，请换一段清晰语音", None)
    if output.exists() or output.is_symlink() or output.parent.is_symlink():
        raise FileExistsError("reference output must be a new regular file")
    media._check_cancel(is_canceled)
    with path.open("rb") as raw:
        bounded = media._BoundedWaveReader(raw, is_canceled)
        with wave.open(bounded, "rb") as audio:
            first, last = reference_frame_range(audio.getnframes(), audio.getframerate(), start_frame, end_frame)
            rate, channels, width = audio.getframerate(), audio.getnchannels(), audio.getsampwidth()
            if (rate != inspection["sample_rate"] or channels != inspection["channels"] or width != 2
                    or audio.getnframes() != inspection["total_frames"]):
                raise StageError("VOICE_REFERENCE_CHANGED", "参考音频已变化，请重新检查", None)
            bounded.bytes_left = MAX_BYTES
            audio.setpos(first)
            pcm = audio.readframes(last - first)
    media._check_cancel(is_canceled)
    if (len(pcm) != (last - first) * channels * width or media._signature(path) != before
            or hashlib.sha256(pcm).hexdigest() != inspection["selection"]["pcm_sha256"]):
        raise StageError("VOICE_REFERENCE_CHANGED", "参考音频读取不完整或已变化，请重新检查", None)
    fd, temporary_name = tempfile.mkstemp(prefix=".reference-selection-", suffix=".wav", dir=output.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        with wave.open(str(temporary), "wb") as audio:
            audio.setparams((channels, width, rate, 0, "NONE", "not compressed"))
            audio.writeframes(pcm)
        with temporary.open("rb") as audio:
            os.fsync(audio.fileno())
        media._check_cancel(is_canceled)
        if media._signature(path) != before:
            raise StageError("VOICE_REFERENCE_CHANGED", "参考音频已变化，请重新检查", None)
        # Atomic no-clobber publication, including a target created after the
        # preliminary existence check. Only our temporary file is removed.
        os.link(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    return inspect_reference(str(output), is_canceled, start_frame=0, end_frame=last-first)


def task_reference(job_dir: Path) -> dict:
    current = review.revision(job_dir)
    unavailable = {"schema_version": 1, "scope": "task_reference_snapshot_not_voice_quality",
                   "state": "unavailable", "revision": current, "audio": None,
                   "text": None, "inspection": None, "token": None}
    if not review.stage_current(job_dir, "synthesize"):
        return unavailable
    receipt = review._receipt_data(job_dir)["stages"].get("synthesize")
    files = receipt.get("files", {}) if isinstance(receipt, dict) else {}
    if (not isinstance(files, dict) or not {"05_voice_ref.json", "05_ref.wav"}.issubset(files)
            or receipt.get("revision") != current):
        return unavailable  # Old unbound references remain unverified.
    try:
        if not review._valid_receipt(job_dir, receipt):
            return unavailable
        data = review.read_json(review._safe_relative(job_dir, "05_voice_ref.json"))
        audio = review._safe_relative(job_dir, "05_ref.wav")
        if (data.get("ref_audio") != str(audio) or not isinstance(data.get("ref_text"), str)
                or not data["ref_text"].strip() or len(data["ref_text"]) > 4096):
            return unavailable
        inspection = inspect_reference(str(audio))
        if not inspection["usable"] or inspection["duration_seconds"] > MAX_SECONDS:
            return unavailable
        # A newer valid receipt does not make the snapshot read above current.
        # Recheck the captured files, commit, and receipt before exposing text
        # together with a path whose contents may have changed during inspection.
        if (not review._valid_receipt(job_dir, receipt) or review.revision(job_dir) != current
                or review._receipt_data(job_dir)["stages"].get("synthesize") != receipt):
            return unavailable
        return {**unavailable, "state": "current", "audio": "05_ref.wav",
                "text": data["ref_text"], "inspection": inspection, "token": review.digest(receipt)}
    except (review.ReviewError, StageError, OSError, ValueError):
        return unavailable
