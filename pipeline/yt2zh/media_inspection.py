"""Bounded local-media discovery; a preview is never permission to run a job."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import math
import os
from pathlib import Path
import selectors
import shutil
import signal
import stat
import subprocess
import threading
import time
import wave
from typing import Callable

from yt2zh.errors import JobCanceledError, StageError

AUDIO_SUFFIXES = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus"}
VIDEO_SUFFIXES = {".mp4", ".mov", ".mkv", ".webm", ".avi"}
MEDIA_SUFFIXES = AUDIO_SUFFIXES | VIDEO_SUFFIXES
LOCAL_FORMATS = "wav,mov,mp3,aac,flac,ogg,matroska,webm,avi"
PROBE_TIMEOUT = 15.0
STDOUT_LIMIT = 256 * 1024
STDERR_LIMIT = 64 * 1024
_INSPECTIONS = threading.BoundedSemaphore(2)


def _error(code: str, message: str) -> StageError:
    return StageError(code, message, "download")


def _check_cancel(is_canceled) -> None:
    if is_canceled is not None and is_canceled():
        raise JobCanceledError()


def resolve_source(source: str) -> Path:
    if not isinstance(source, str) or not source or "\0" in source or len(source) > 8192:
        raise _error("MEDIA_INVALID_SOURCE", "请选择有效的本地媒体文件")
    path = Path(source)
    if not path.is_absolute():
        raise _error("MEDIA_INVALID_SOURCE", "本地媒体必须使用绝对文件路径")
    try:
        path = path.resolve(strict=True)
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or not os.access(path, os.R_OK):
            raise OSError("not a readable non-empty regular file")
        with path.open("rb") as handle:
            handle.read(1)
    except (OSError, RuntimeError, ValueError):
        raise _error("MEDIA_INVALID_SOURCE", "媒体文件不存在、为空或无法读取") from None
    if path.suffix.lower() not in MEDIA_SUFFIXES:
        raise _error("MEDIA_UNSUPPORTED", "请选择受支持的本地音视频文件")
    return path


def _signature(path: Path) -> tuple:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _stop_process(proc) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        proc.wait()
    finally:
        # A parent may already have exited while a child retains its pipe FDs.
        # The private process group belongs to this probe, so reap that group.
        if os.name == "posix":
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)


def probe_metadata(path: Path, is_canceled=None) -> dict:
    """No shell/config/network protocols; bounds are checked while pipes drain."""
    _check_cancel(is_canceled)
    executable = shutil.which("ffprobe")
    if executable is None:
        raise _error("MEDIA_PROBE_UNAVAILABLE", "缺少媒体检查工具，请检查运行环境")
    args = [executable, "-v", "error", "-max_alloc", "67108864",
            "-protocol_whitelist", "file", "-format_whitelist", LOCAL_FORMATS,
            "-max_streams", "32", "-probesize", "8388608", "-analyzeduration", "5000000",
            "-show_entries", "format=duration,format_name:stream=codec_type,codec_name,sample_rate,channels,duration,width,height:stream_tags=language:stream_disposition=attached_pic",
            "-of", "json", "-i", str(path)]
    environment = dict(os.environ)
    environment.pop("FFREPORT", None)
    environment["AV_LOG_FORCE_NOCOLOR"] = "1"
    proc = None
    streams = {"stdout": bytearray(), "stderr": bytearray()}
    deadline = time.monotonic() + PROBE_TIMEOUT
    try:
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=environment, start_new_session=(os.name == "posix"))
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
            selector.register(proc.stderr, selectors.EVENT_READ, "stderr")
            while selector.get_map() or proc.poll() is None:
                _check_cancel(is_canceled)
                if time.monotonic() >= deadline:
                    raise _error("MEDIA_PROBE_TIMEOUT", "媒体检查超时，请检查文件或重试")
                for key, _ in selector.select(timeout=0.05):
                    name = key.data
                    limit = STDOUT_LIMIT if name == "stdout" else STDERR_LIMIT
                    chunk = os.read(key.fileobj.fileno(), min(65536, limit - len(streams[name]) + 1))
                    if not chunk:
                        selector.unregister(key.fileobj)
                    elif len(streams[name]) + len(chunk) > limit:
                        raise _error("MEDIA_PROBE_OUTPUT_LIMIT", "媒体检查响应超出安全大小限制")
                    else:
                        streams[name].extend(chunk)
            _check_cancel(is_canceled)
        if proc.wait() != 0 or streams["stderr"].strip():
            raise _error("MEDIA_PROBE_FAILED", "媒体无法解析或不属于受支持的本地容器")
        try:
            payload = json.loads(streams["stdout"].decode("utf-8"))
        except (ValueError, UnicodeError):
            raise _error("MEDIA_PROBE_FAILED", "媒体检查响应无效") from None
        if not isinstance(payload, dict):
            raise _error("MEDIA_PROBE_FAILED", "媒体检查响应无效")
        return payload
    except OSError:
        raise _error("MEDIA_PROBE_FAILED", "无法启动或读取媒体检查工具") from None
    finally:
        if proc is not None:
            _stop_process(proc)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()


def _positive_duration(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


class _BoundedWaveReader:
    def __init__(self, handle, is_canceled):
        self.handle, self.is_canceled = handle, is_canceled
        self.deadline = time.monotonic() + PROBE_TIMEOUT
        self.bytes_left, self.operations_left = 64 * 1024, 2048

    def _guard(self):
        _check_cancel(self.is_canceled)
        self.operations_left -= 1
        if time.monotonic() >= self.deadline:
            raise _error("MEDIA_PROBE_TIMEOUT", "媒体检查超时，请检查文件或重试")
        if self.operations_left < 0:
            raise _error("MEDIA_PROBE_OUTPUT_LIMIT", "WAV 头结构超过安全检查限制")

    def read(self, size=-1):
        self._guard()
        if size < 0 or size > self.bytes_left:
            raise _error("MEDIA_PROBE_OUTPUT_LIMIT", "WAV 头结构超过安全检查限制")
        chunk = self.handle.read(size)
        self.bytes_left -= len(chunk)
        return chunk

    def seek(self, offset, whence=0):
        self._guard()
        return self.handle.seek(offset, whence)

    def tell(self):
        self._guard()
        return self.handle.tell()


def _wave_metadata(path: Path, is_canceled) -> dict | None:
    """Read a real PCM header and last frame; no full audio scan during preview."""
    if path.suffix.lower() != ".wav":
        return None
    try:
        with path.open("rb") as raw, wave.open(_BoundedWaveReader(raw, is_canceled), "rb") as handle:
            frames, rate, channels, width = handle.getnframes(), handle.getframerate(), handle.getnchannels(), handle.getsampwidth()
            if frames <= 0 or rate <= 0 or channels <= 0 or width <= 0:
                raise _error("MEDIA_DURATION_INVALID", "媒体时长不可用或音轨为空")
            _check_cancel(is_canceled)
            handle.setpos(frames - 1)
            if len(handle.readframes(1)) != channels * width:
                raise _error("MEDIA_PROBE_FAILED", "媒体音轨已损坏或截断")
            return {"format": {"duration": frames / rate}, "streams": [{"codec_type": "audio", "codec_name": "pcm", "sample_rate": rate, "channels": channels, "duration": frames / rate}]}
    except (wave.Error, EOFError):
        return None  # A supported container may have a misleading .wav suffix.


def disk_estimate(root: Path, duration: float, size: int, has_video: bool) -> dict:
    pcm_estimate = duration * 32000
    if not math.isfinite(pcm_estimate) or pcm_estimate > 2**63 - 1:
        raise _error("MEDIA_DURATION_INVALID", "媒体时长过大，无法安全估算处理空间")
    pcm_bytes = math.ceil(pcm_estimate) + 4096
    minimum = (size if has_video else 0) + pcm_bytes
    recommended = minimum + pcm_bytes * 8 + 256 * 1024 * 1024
    if recommended > 2**63 - 1:
        raise _error("MEDIA_DURATION_INVALID", "媒体时长过大，无法安全估算处理空间")
    return _disk_status(root, minimum, recommended)


def _disk_status(root: Path, minimum: int, recommended: int) -> dict:
    try:
        free = shutil.disk_usage(root).free
        if type(free) is not int or free < 0:
            raise ValueError("invalid free disk")
    except (OSError, ValueError):
        free = None
    status = "unknown" if free is None else "insufficient" if free < minimum else "low" if free < recommended else "sufficient"
    return dict(free_bytes=free, minimum_bytes=minimum, recommended_bytes=recommended, status=status)


def inspect_local_media(source: str, output: str, disk_root: Path, is_canceled: Callable[[], bool] | None = None) -> dict:
    _check_cancel(is_canceled)
    if output not in {"mp4", "m4a", "wav", "srt"}:
        raise _error("MEDIA_OUTPUT_UNSUPPORTED", "请选择 MP4、M4A、WAV 或 SRT 输出")
    if not _INSPECTIONS.acquire(blocking=False):
        raise _error("MEDIA_INSPECTION_BUSY", "媒体检查正在运行，请稍后重试")
    try:
        subtitle = Path(source) if isinstance(source, str) else None
        if subtitle is not None and subtitle.suffix.lower() == ".srt":
            from yt2zh.subtitle_import import SubtitleInputError, inspect_srt

            try:
                report = inspect_srt(subtitle)
                size = subtitle.stat().st_size
            except SubtitleInputError as exc:
                raise _error("SUBTITLE_INPUT_INVALID", str(exc)) from exc
            _check_cancel(is_canceled)
            disk = _disk_status(Path(disk_root), size * 4 + 4096, size * 12 + 8 * 1024 * 1024)
            warnings = ["SRT 可输出中文字幕和双语字幕。制作配音视频时，请选择视频并另行导入原字幕。"]
            return dict(schema_version=1, scope="metadata_not_full_decode_or_quality", source_kind="subtitle",
                        duration_seconds=report["duration_seconds"], has_audio=False, has_video=False,
                        size_bytes=size, effective_output="srt", disk=disk, warnings=warnings)
        path = resolve_source(source)
        original = _signature(path)
        payload = _wave_metadata(path, is_canceled)
        if payload is None:
            payload = probe_metadata(path, is_canceled)
        _check_cancel(is_canceled)
        streams = payload.get("streams")
        if not isinstance(streams, list) or len(streams) > 32 or any(not isinstance(stream, dict) for stream in streams):
            raise _error("MEDIA_PROBE_FAILED", "媒体音视频轨信息无效")
        audio = [stream for stream in streams if stream.get("codec_type") == "audio"]
        if not audio:
            raise _error("MEDIA_MISSING_AUDIO", "媒体没有可用音轨，请选择带声音的文件")
        for stream in audio:
            codec = stream.get("codec_name")
            rate = _positive_duration(stream.get("sample_rate"))
            channels = _positive_duration(stream.get("channels"))
            if not isinstance(codec, str) or not codec or codec in {"unknown", "none"} or rate is None or channels is None or not channels.is_integer():
                raise _error("MEDIA_MISSING_AUDIO", "媒体音轨编码或声道信息不可用")
        video = False
        for stream in streams:
            if stream.get("codec_type") != "video":
                continue
            disposition = stream.get("disposition", {})
            if not isinstance(disposition, dict) or disposition.get("attached_pic", 0) not in (0, 1, "0", "1"):
                raise _error("MEDIA_PROBE_FAILED", "媒体视频轨信息无效")
            if disposition.get("attached_pic", 0) in (0, "0"):
                video = True
        format_info = payload.get("format")
        duration = _positive_duration(format_info.get("duration")) if isinstance(format_info, dict) else None
        if duration is None:
            durations = [_positive_duration(stream.get("duration")) for stream in audio]
            duration = max((value for value in durations if value is not None), default=None)
        if duration is None:
            raise _error("MEDIA_DURATION_INVALID", "媒体时长未知或无效，无法估算处理空间")
        if _signature(path) != original:
            raise _error("MEDIA_INPUT_CHANGED", "媒体在检查期间发生变化，请重新检查")
        disk = disk_estimate(Path(disk_root), duration, original[2], video)
        effective = "m4a" if output == "mp4" and not video else output
        warnings = ["磁盘估算包含输入副本和保守中间产物余量，不保证任务期间始终有足够空间。"]
        if effective != output:
            warnings.append("输入实际没有视频画面，MP4 输出已调整为 M4A。")
        if disk["status"] == "unknown":
            warnings.append("无法读取可用磁盘空间，请自行确认剩余空间。")
        elif disk["status"] == "low":
            warnings.append("可用空间低于推荐余量，长任务可能因空间不足失败。")
        elif disk["status"] == "insufficient":
            warnings.append("可用空间不足以保存最小输入与 PCM 音轨，不能创建任务。")
        return dict(schema_version=1, scope="metadata_not_full_decode_or_quality", source_kind="local", duration_seconds=duration, has_audio=True, has_video=video,
                    size_bytes=original[2], effective_output=effective, disk=disk, warnings=warnings)
    except OSError:
        raise _error("MEDIA_INVALID_SOURCE", "媒体文件无法读取或已发生变化") from None
    finally:
        _INSPECTIONS.release()


def require_disk_space(report: dict) -> None:
    if report["disk"]["status"] == "insufficient":
        raise _error("MEDIA_DISK_INSUFFICIENT", "可用磁盘空间不足以保存任务输入和中间产物")


async def inspect_local_async(source: str, output: str, disk_root: Path, is_disconnected=None) -> dict:
    """Keep the worker alive until its cancellation signal has reaped its child."""
    canceled = threading.Event()
    worker = asyncio.create_task(asyncio.to_thread(inspect_local_media, source, output, disk_root, canceled.is_set))

    async def watch_disconnect():
        try:
            while not worker.done():
                if is_disconnected is not None and await is_disconnected():
                    canceled.set()
                    return
                await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            raise
        except Exception:
            canceled.set()

    monitor = asyncio.create_task(watch_disconnect())
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        canceled.set()
        with suppress(JobCanceledError, StageError):
            await asyncio.shield(worker)
        raise
    finally:
        canceled.set()
        monitor.cancel()
        with suppress(asyncio.CancelledError):
            await monitor
