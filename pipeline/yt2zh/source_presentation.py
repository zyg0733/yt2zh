"""Small, optional video presentation data. Reading a job never contacts a website."""
from __future__ import annotations

import base64
import binascii
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import unicodedata
from urllib.parse import urlencode, urlsplit

from yt2zh import media_inspection, review
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.source_store import normalize_source

COVER_LIMIT = 24 * 1024
RECORD = "01_source.presentation.json"


def clean_title(value):
    if not isinstance(value, str):
        return None
    safe = "".join(c for c in value[:2000] if unicodedata.category(c) not in {"Cc", "Cf", "Cs"})
    return " ".join(safe.split())[:500] or None


def _safe_record(folder, name):
    # The name comes only from code. Never follow an alias, read a device or
    # allocate according to untrusted lengths in historical task directories.
    parent = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 256 * 1024:
                return {}
            payload = handle.read(256 * 1024 + 1)
            if len(payload) > 256 * 1024:
                return {}
            value = json.loads(payload)
            return value if isinstance(value, dict) else {}
    finally:
        os.close(parent)


def _jpeg(data):
    return bool(4 < len(data) <= COVER_LIMIT and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"))


def _render_jpeg(args, picture=None, pass_fds=()):
    executable = shutil.which("ffmpeg")
    if not executable:
        return None
    cmd = [executable, "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "1",
           "-filter_threads", "1", *args, "-map", "0:v:0", "-frames:v", "1", "-an",
           "-vf", "scale=192:108:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
           "-map_metadata", "-1", "-c:v", "mjpeg", "-q:v", "5", "-f", "image2pipe", "pipe:1"]
    try:
        result = subprocess.run(cmd, input=picture, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4, pass_fds=pass_fds)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 and _jpeg(result.stdout) else None


def _duration(value):
    # Comparing first also handles JSON integers too large for a float,
    # positive/negative infinity, and NaN without an overflowing conversion.
    return value if type(value) in (int, float) and 0 < value <= 10**9 else None


def video_frame(path, duration=None):
    # Pin the local file while decoding. A renamed or replaced path must not
    # turn the optional poster into an image from a different source.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
            sample_at = min(5.0, (_duration(duration) or 0) * 0.1)
            return _render_jpeg(["-ss", str(sample_at), "-protocol_whitelist", "file",
                                 "-format_whitelist", media_inspection.LOCAL_FORMATS,
                                 "-max_pixels", "67108864", "-i", f"/dev/fd/{fd}"], pass_fds=(fd,))
        finally:
            os.close(fd)
    except OSError:
        return None


def _official_bytes(host, path, mime, maximum, timeout):
    connection = None
    try:
        connection = http.client.HTTPSConnection(host, timeout=timeout)
        connection.request("GET", path)
        response = connection.getresponse()
        if response.status != 200 or response.getheader("Content-Type", "").split(";")[0].lower() != mime:
            return None
        data = response.read(maximum + 1)
        return data if 0 < len(data) <= maximum else None
    except (OSError, http.client.HTTPException):
        return None
    finally:
        if connection is not None:
            connection.close()


def read_download_fields(staging):
    try:
        return _safe_record(staging, "source-display.json")
    except (OSError, ValueError, RecursionError):
        return {}


def youtube_cover(url, metadata, is_canceled=None):
    identity, _ = normalize_source(url)
    video_id = identity.get("video_id")
    thumbnail = metadata.get("thumbnail")
    if not video_id or metadata.get("id") != video_id or not isinstance(thumbnail, str):
        return None
    try:
        supplied = urlsplit(thumbnail)
    except ValueError:
        return None
    if supplied.scheme != "https" or supplied.netloc != "i.ytimg.com":
        return None
    parts = supplied.path.split("/")
    if len(parts) != 4 or parts[1] not in ("vi", "vi_webp") or parts[2] != video_id:
        return None
    if is_canceled and is_canceled():
        raise JobCanceledError()
    # Request one small static rendition for the verified video ID. The
    # extractor may include signed or third-party URLs; never follow them.
    data = _official_bytes("i.ytimg.com", f"/vi/{video_id}/mqdefault.jpg", "image/jpeg", 128 * 1024, 2)
    if not data:
        return None
    return _render_jpeg(["-protocol_whitelist", "pipe", "-f", "image2pipe", "-c:v", "mjpeg",
                         "-max_pixels", "1048576", "-i", "pipe:0"], picture=data)


def make_record(title, duration, cover=None):
    result = {}
    if title := clean_title(title):
        result["title"] = title
    if duration := _duration(duration):
        result["duration_seconds"] = duration
    if cover and _jpeg(cover):
        result["cover_jpeg"] = base64.b64encode(cover).decode("ascii")
    return result


def cover_bytes(record):
    encoded = record.get("cover_jpeg")
    if not isinstance(encoded, str) or len(encoded) > (COVER_LIMIT * 4 // 3):
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return None
    return data if _jpeg(data) else None


def manifest_record(manifest, url):
    if not isinstance(manifest, dict) or manifest.get("complete") is not True:
        return {}
    identity, _ = normalize_source(url)
    metadata = manifest.get("metadata")
    media = manifest.get("media")
    if manifest.get("source") != identity or not isinstance(metadata, dict) or not isinstance(media, dict):
        return {}
    return make_record(metadata.get("title"), media.get("duration_seconds"), cover_bytes(metadata))


def read_record(folder, url):
    try:
        try:
            return _safe_record(folder, RECORD)
        except FileNotFoundError:
            if not url.startswith(("https://", "http://")):
                return {}
            receipt = _safe_record(folder, "01_source_store.json")
            return manifest_record(receipt.get("manifest"), url)
    except (OSError, ValueError, RecursionError, StageError):
        return {}


def summary(record):
    result = make_record(record.get("title"), record.get("duration_seconds"))
    if cover := cover_bytes(record):
        result["cover_sha256"] = hashlib.sha256(cover).hexdigest()
    return result or None


def fetch_missing(url, record):
    """One explicit request for a public video's missing display fields."""
    identity, canonical = normalize_source(url)
    video_id = identity.get("video_id")
    if not video_id:
        raise review.ReviewError("SOURCE_PREVIEW_UNSUPPORTED", "仅可补全 YouTube 视频信息", 422)
    title = clean_title(record.get("title"))
    cover = cover_bytes(record)
    if title and cover:
        return record
    if not title:
        data = _official_bytes("www.youtube.com", "/oembed?" + urlencode({"url": canonical, "format": "json"}),
                               "application/json", 32 * 1024, 4)
        try:
            if not data:
                raise ValueError()
            payload = json.loads(data)
            if not isinstance(payload, dict) or payload.get("provider_name") != "YouTube":
                raise ValueError()
            title = clean_title(payload.get("title"))
            if not title:
                raise ValueError()
            thumbnail = payload.get("thumbnail_url")
        except (ValueError, RecursionError):
            raise review.ReviewError("SOURCE_PREVIEW_UNAVAILABLE", "未取得 YouTube 视频标题，可稍后重试", 502) from None
    else:
        thumbnail = f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg"
    if not cover:
        cover = youtube_cover(canonical, {"id": video_id, "thumbnail": thumbnail})
        if not cover and title == clean_title(record.get("title")):
            raise review.ReviewError("SOURCE_COVER_UNAVAILABLE", "未取得 YouTube 视频封面，可稍后重试", 502)
    return make_record(title, record.get("duration_seconds"), cover)


def record_stamp(directory):
    try:
        info = os.stat(RECORD, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise review.ReviewError("SOURCE_PREVIEW_UNSAFE", "展示文件不是独立普通文件，保留原文件")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
