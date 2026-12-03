"""Read bounded UTF-8 SRT cues without inventing source timings."""
from __future__ import annotations

import hashlib
import html
import os
from pathlib import Path
import re
import stat
import wave

from yt2zh.errors import JobCanceledError, StageError
from yt2zh.schemas import Segment, StageResult, TranscriptArtifact

MAX_BYTES = 2 * 1024 * 1024
MAX_CUES = 10_000
MAX_CUE_CHARACTERS = 1_024
_STAMP = r"([0-9]{2,4}):([0-5][0-9]):([0-5][0-9])[,.]([0-9]{3})"
_TIME = re.compile(rf"{_STAMP}[ \t]*-->[ \t]*{_STAMP}")
_BLANK = re.compile(r"\n[ \t]*\n(?:[ \t]*\n)*")
_FORMATTING = re.compile(r"</?(?:[bius]|font(?:[ \t][^<>\n]*)?)>", re.IGNORECASE)


class SubtitleInputError(ValueError):
    """Invalid or unreadable input, with a message safe for the task UI."""


def _cancel(is_canceled):
    if is_canceled is not None and is_canceled():
        raise JobCanceledError()


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_bytes(path: Path, is_canceled=None) -> bytes:
    if path.suffix.casefold() != ".srt":
        raise SubtitleInputError("请选择 .srt 字幕文件")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_BYTES:
                raise SubtitleInputError("SRT 必须是非空普通文件，大小不得超过 2 MiB")
            _cancel(is_canceled)
            payload = stream.read(MAX_BYTES + 1)
            _cancel(is_canceled)
            if (len(payload) != before.st_size or _identity(before) != _identity(os.fstat(stream.fileno()))
                    or _identity(before) != _identity(path.lstat())):
                raise SubtitleInputError("SRT 在读取时发生变化，请重新选择文件")
    except OSError:
        raise SubtitleInputError("无法安全读取 SRT，请检查文件是否存在、可读且不是链接") from None
    return payload


def _milliseconds(fields) -> int:
    hours, minutes, seconds, milli = map(int, fields)
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + milli


def read_srt(source: str | Path, is_canceled=None) -> tuple[list[Segment], str]:
    path = Path(source).expanduser().absolute()
    payload = _read_bytes(path, is_canceled)
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SubtitleInputError("SRT 字符编码无效，请另存为 UTF-8 后重试") from None
    if any((ord(char) < 32 or ord(char) == 127) and char not in "\n\r\t" for char in text):
        raise SubtitleInputError("SRT 包含无效的控制字符")
    blocks = _BLANK.split(text.replace("\r\n", "\n").replace("\r", "\n").strip())
    if len(blocks) > MAX_CUES:
        raise SubtitleInputError(f"SRT 最多支持 {MAX_CUES:,} 条字幕")
    segments = []
    previous_end = 0
    for index, block in enumerate(blocks, 1):
        _cancel(is_canceled)
        lines = block.split("\n")
        if len(lines) < 3 or not re.fullmatch(r"[0-9]{1,9}", lines[0].strip()):
            raise SubtitleInputError(f"SRT 第 {index} 条缺少序号、时间或文字")
        timing = _TIME.fullmatch(lines[1].strip())
        if not timing:
            raise SubtitleInputError(f"SRT 第 {index} 条时间格式无效")
        start = _milliseconds(timing.groups()[:4])
        end = _milliseconds(timing.groups()[4:])
        if end <= start or start < previous_end:
            raise SubtitleInputError(f"SRT 第 {index} 条结束时间无效，或与上一条重叠／顺序错误")
        caption = " ".join(html.unescape(_FORMATTING.sub("", "\n".join(lines[2:]))).split())
        if (not caption or len(caption) > MAX_CUE_CHARACTERS
                or any(ord(char) < 32 or ord(char) == 127 for char in caption)):
            raise SubtitleInputError(f"SRT 第 {index} 条文字为空、过长或无效")
        segments.append(Segment(id=index, start=start / 1000, end=end / 1000, text=caption))
        previous_end = end
    return segments, hashlib.sha256(payload).hexdigest()


def _details(segments, sha256) -> dict:
    return {"cue_count": len(segments), "duration_seconds": segments[-1].end, "sha256": sha256}


def inspect_srt(path: str | Path) -> dict:
    return _details(*read_srt(path))


def import_transcript(ctx) -> StageResult:
    from yt2zh import review
    from yt2zh.generation_identity import file_digest

    path = Path(ctx.options.subtitle_input_path).expanduser().absolute()
    out = review._safe_relative(ctx.job_dir, "03_transcript.json")
    try:
        segments, sha256 = read_srt(path, ctx.is_canceled)
        if ctx.options.output != "srt":
            source = review._safe_relative(ctx.job_dir, "01_source.wav")
            try:
                with wave.open(str(source), "rb") as audio:
                    duration_ms = round(audio.getnframes() * 1000 / audio.getframerate())
            except (OSError, EOFError, wave.Error, ZeroDivisionError):
                raise SubtitleInputError("无法读取用于核对 SRT 时间的输入音轨") from None
            if round(segments[-1].end * 1000) > duration_ms:
                raise SubtitleInputError("SRT 末条字幕超出源音轨时长，请为所选素材使用匹配字幕")
        document = TranscriptArtifact(segments=segments).model_dump()
        document["subtitle_import"] = _details(segments, sha256)
        _cancel(ctx.is_canceled)
        if file_digest(path) != sha256:
            raise SubtitleInputError("SRT 在读取后发生变化，请重新选择文件")
        review.atomic_json(out, document)
    except (SubtitleInputError, OSError, ValueError) as error:
        message = str(error) if isinstance(error, SubtitleInputError) else "SRT 无法读取或保存"
        raise StageError("SUBTITLE_INPUT_INVALID", message, "transcribe") from error
    return StageResult(artifacts=[out.name], summary=f"已导入 {len(segments)} 条原文字幕及时间")
