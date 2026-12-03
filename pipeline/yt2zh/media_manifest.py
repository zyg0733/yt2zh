"""Read-only media/cue snapshot for the single desktop playback session.

The caller must hold the task mutation gate and issue a read lease before
publishing this snapshot. This module never acquires a runner, mutates a job,
performs inference, or grants export permission. Filesystem stamps detect
ordinary changes; they are not decode checks or cryptographic media hashes.
"""
from __future__ import annotations

from dataclasses import asdict
import math
import os
from pathlib import Path
import stat

from yt2zh import media_inspection, quality, reference_audio, review, subtitles
from yt2zh.schemas import Segment

SCHEMA_VERSION = 1
_METADATA = ("job.json", "03_transcript.json", "03_source_alignment.json", "03_source_revision.json", "04_translation.json", "05_synthesis.json", "05_voice_ref.json", "06_aligned.json", "06_dubbed.wav", "07_outputs.json", "07_quality.json", "07_subtitle_timing.json", review.RECEIPTS, review.PREVIOUS, "01_source_store.json")


def _error(code: str, message: str, http=409):
    return review.ReviewError(code, message, http)


def _root(job_dir) -> Path:
    path = Path(job_dir)
    if not path.is_absolute() or ".." in path.parts:
        raise _error("MEDIA_UNSAFE_PATH", "媒体任务目录必须使用受控绝对路径")
    for candidate in (path, *path.parents):
        try:
            info = candidate.lstat()
        except OSError:
            raise _error("MEDIA_UNSAFE_PATH", "媒体任务目录不存在或无法读取") from None
        if not stat.S_ISDIR(info.st_mode):
            raise _error("MEDIA_UNSAFE_PATH", "媒体任务目录包含链接或非目录节点")
    return path


def _identity(info) -> dict:
    return {"size_bytes": info.st_size, "device": info.st_dev, "inode": info.st_ino,
            "modified_ns": info.st_mtime_ns, "changed_ns": info.st_ctime_ns}


def _file(job_dir: Path, relative: str, *, missing_ok=False, allow_empty=False) -> tuple[Path, dict] | None:
    try:
        path = review._safe_relative(job_dir, relative)
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise _error("MEDIA_UNSAFE_PATH", "播放文件不是受控的独立普通文件")
        if before.st_size <= 0 and not allow_empty:
            raise _error("MEDIA_INVALID_FILE", "播放文件为空或尚未完成")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or _identity(opened) != _identity(before):
                raise _error("MEDIA_CHANGED", "播放文件在读取期间发生变化")
        finally:
            os.close(fd)
        return path, _identity(before)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise _error("MEDIA_NOT_READY", "播放媒体尚未生成", 404) from None
    except OSError:
        raise _error("MEDIA_INVALID_FILE", "播放文件无法读取") from None


def _metadata(job_dir: Path) -> dict:
    snapshots = {}
    for relative in _METADATA:
        checked = _file(job_dir, relative, missing_ok=True, allow_empty=relative == "06_dubbed.wav")
        if checked is not None:
            snapshots[relative] = checked[1]
    return snapshots


def _media(job_dir: Path, relative: str, *, current: bool, role: str) -> dict:
    path, identity = _file(job_dir, relative)
    return {"path": str(path), "relative_path": relative, "identity": identity,
            "identity_token": review.digest(identity), "current": current,
            "playable": True, "role": role, "scope": "file_identity_not_decode_or_perceptual"}


def _source(job_dir: Path) -> tuple[dict | None, dict | None]:
    video, original_audio, normalized_audio = [], [], None
    for path in sorted(job_dir.glob("01_source.*")):
        if path.stem != "01_source" or path.suffix.lower() not in media_inspection.MEDIA_SUFFIXES:
            continue
        # An empty failed ASR derivative cannot block the intact original
        # video. Links and ownership violations are rejected for every candidate.
        _file(job_dir, path.name, allow_empty=path.name == "01_source.wav")
        if path.suffix.lower() in media_inspection.VIDEO_SUFFIXES:
            video.append(path)
        elif path.name == "01_source.wav":
            normalized_audio = path
        else:
            original_audio.append(path)
    if len(video) > 1 or len(original_audio) > 1:
        raise _error("MEDIA_AMBIGUOUS_SOURCE", "任务包含多个源媒体，无法确定当前播放输入")
    # Preserve the video's original audio track for comparison. 01_source.wav
    # is an ASR-oriented 16 kHz mono derivative and loses source fidelity.
    source_video = _media(job_dir, video[0].name, current=True, role="source") if video else None
    source_audio = ({**source_video, "role": "source_audio"} if source_video else
                    _media(job_dir, original_audio[0].name, current=True, role="source_audio") if original_audio else
                    _media(job_dir, normalized_audio.name, current=True, role="source_audio") if normalized_audio else None)
    return source_video, source_audio


def _duration(raw: dict) -> float:
    value = raw.get("duration")
    if type(value) not in {int, float} or not math.isfinite(value) or value <= 0:
        raise _error("MEDIA_ALIGNMENT_INVALID", "配音时间轴时长无效")
    return value


def _reference(job_dir: Path, revision: str | None) -> tuple[dict | None, list[dict]]:
    path = job_dir / "05_ref.wav"
    if not path.exists() and not path.is_symlink():
        return None, []
    try:
        _file(job_dir, "05_ref.wav", allow_empty=True)
        if revision is None:
            raise _error("MEDIA_REFERENCE_UNAVAILABLE", "参考音频尚未绑定当前修订")
        snapshot = reference_audio.task_reference(job_dir)
        if snapshot["state"] != "current" or snapshot["audio"] != "05_ref.wav":
            raise _error("MEDIA_REFERENCE_UNAVAILABLE", "参考音频未通过当前快照校验")
        audio = _media(job_dir, "05_ref.wav", current=True, role="reference")
        audio.update(reference_token=snapshot["token"], text=snapshot["text"], scope=snapshot["scope"])
        return audio, []
    except (review.ReviewError, OSError, ValueError):
        return None, [{"code": "MEDIA_REFERENCE_UNAVAILABLE", "severity": "warning"}]


def _source_words(job_dir, captions):
    from yt2zh.timing_evidence import word_timing_issue
    from yt2zh.word_timeline import valid_cues, words_to_cues
    from yt2zh.errors import StageError
    from yt2zh.source_review import load_effective_transcript
    if not captions or not review.stage_current(job_dir, "transcribe"):
        return None
    try:
        transcript = load_effective_transcript(job_dir)
        by_id = {row["segment_id"]: row for row in captions}
        rows, selected = [], []
        for segment in transcript.segments:
            cue = by_id.get(segment.id)
            if not cue or not segment.words or word_timing_issue([segment], segment.end) is not None:
                continue
            if subtitles.clean_text(segment.text) != cue["original"]:
                continue
            rows.extend(words_to_cues(cue["original"], segment.words, segment.id))
            selected.append(cue)
        return rows if rows and valid_cues(rows, selected) else None
    except (review.ReviewError, OSError, ValueError, KeyError, TypeError, StageError):
        return None  # Lack of word evidence cannot prevent intact source playback.


def build_media_manifest(job_dir: Path | str, state: str) -> dict:
    """Build a verified snapshot, leaving lease ownership to the shared core."""
    from yt2zh.source_review import current_source_identity
    from yt2zh.generation_identity import saved_options
    job_dir = _root(job_dir)
    root_identity = _identity(job_dir.lstat())
    metadata = _metadata(job_dir)
    source_identity = current_source_identity(job_dir)
    source_video, source_audio = _source(job_dir)
    options = saved_options(job_dir)
    subtitle_only = options is not None and options.output == "srt"
    try:
        document = review.get_review(job_dir, state)
    except review.ReviewError as exc:
        if exc.code != "REVIEW_NOT_READY":
            raise
        document = {"revision": None, "revision_number": None, "segments": [], "result": {"state": "missing", "token": None}}
    result = document["result"]
    result_current = result["state"] == "current"
    report = quality.get_quality(job_dir, state)
    issues = []
    reference, reference_issues = _reference(job_dir, document["revision"])
    issues.extend(reference_issues)
    segments = []
    source_segments = []
    rendered_segments = []
    # Actual spoken text only comes through review's verified align receipt.
    # The saved translation has a distinct name and cannot masquerade as speech.
    spoken_by_id = {}
    for item in document["segments"]:
        rendered_text = item.get("rendered_text_zh")
        spoken_by_id[item["id"]] = item.get("text_zh") if subtitle_only and result_current else rendered_text
        segments.append({"id": item["id"], "source_start": item["start"], "source_end": item["end"],
                         "rendered_start": item.get("rendered_start"), "rendered_end": item.get("rendered_end"),
                         "text": item["text"], "text_zh": rendered_text, "rendered_text_zh": rendered_text,
                         "saved_text_zh": item.get("text_zh"), "quality_flags": item.get("quality_flags", [])})
        source_segments.append(Segment(id=item["id"], start=item["start"], end=item["end"], text=item["text"], text_zh=rendered_text or item["text"]))
        if rendered_text is not None:
            rendered_segments.append(Segment(id=item["id"], start=item["start"], end=item["end"], text=item["text"], text_zh=rendered_text,
                                             rendered_start=item.get("rendered_start"), rendered_end=item.get("rendered_end")))
    source_cues, source_issues = subtitles.make_cues(source_segments)
    source_payload = [asdict(cue) for cue in source_cues]
    for cue in source_payload:
        spoken = spoken_by_id[cue["segment_id"]]
        cue["translated"] = subtitles.clean_text(spoken) if spoken is not None else ""
    issues.extend({**issue, "timeline": "source"} for issue in source_issues)
    dubbed_audio = None
    rendered_payload = []
    if result_current and len(rendered_segments) == len(segments) and segments:
        raw = review.read_json(review._safe_relative(job_dir, "06_aligned.json"))
        # The path in intermediate JSON is not a grant to open arbitrary media.
        if raw.get("dubbed_path") != "06_dubbed.wav":
            raise _error("MEDIA_UNSAFE_PATH", "配音清单引用了未知媒体路径")
        duration = _duration(raw)
        generated_cues, generated_issues = subtitles.make_cues(rendered_segments, duration)
        issues.extend({**issue, "timeline": "rendered"} for issue in generated_issues)
        valid_cues = not any(issue["severity"] == "blocker" for issue in generated_issues)
        if report["status"] in {"pass", "warning"} and valid_cues:
            dubbed_audio = _media(job_dir, "06_dubbed.wav", current=True, role="dubbed")
            rendered_payload = [asdict(cue) for cue in generated_cues]
        else:
            issues.append({"code": "MEDIA_DUBBED_QUALITY_UNAVAILABLE", "severity": "blocker", "quality_status": report["status"]})
    elif result_current and not subtitle_only:
        issues.append({"code": "MEDIA_CURRENT_ALIGNMENT_UNAVAILABLE", "severity": "blocker"})
    elif document["revision"] is not None and not subtitle_only:
        issues.append({"code": "MEDIA_DUBBED_NOT_CURRENT", "severity": "warning", "result_state": result["state"]})
    if source_video is None and source_audio is None and dubbed_audio is None:
        raise _error("MEDIA_NOT_READY", "任务尚无可播放的源媒体或当前配音", 404)
    # Recheck every input and returned file before publishing. The caller's
    # gate handles cooperating writers; this detects ordinary external changes.
    if _metadata(job_dir) != metadata or _identity(job_dir.lstat()) != root_identity:
        raise _error("MEDIA_CHANGED", "任务或媒体在清单生成期间发生变化")
    for media in (source_video, source_audio, dubbed_audio, reference):
        if media is not None and _file(job_dir, media["relative_path"])[1] != media["identity"]:
            raise _error("MEDIA_CHANGED", "媒体在清单生成期间发生变化")
    from yt2zh.subtitle_alignment import current_report
    # Subtitle highlights belong to a playable dubbed axis. A current timing
    # receipt cannot qualify blocked/unknown audio, or prevent source playback.
    subtitle_timing = (current_report(job_dir, document["revision"])
                       if result_current and dubbed_audio is not None and rendered_payload else None)
    subtitle_payload = subtitle_timing["cues"] if subtitle_timing else None
    if subtitle_payload is not None and (
            [row["segment_id"] for row in subtitle_payload] != [row["segment_id"] for row in rendered_payload]
            or any(row["original"] != placement["original"] or row["translated"] != placement["translated"]
                   or row["start_ms"] < placement["start_ms"] or row["end_ms"] > placement["end_ms"]
                   for row, placement in zip(subtitle_payload, rendered_payload))):
        raise _error("MEDIA_ALIGNMENT_INVALID", "配音字幕定位与当前完整音频排布不一致")
    source_words = _source_words(job_dir, source_payload) if source_audio is not None else None
    dubbed_words = (subtitle_timing.get("word_cues") if subtitle_timing and
                    subtitle_timing.get("method") == "forced_alignment" else None)
    manifest = {"schema_version": SCHEMA_VERSION, "revision": document["revision"], "revision_number": document["revision_number"],
                "result_token": result["token"], "result_state": result["state"], "result_current": result_current,
                "quality": {key: report[key] for key in ("status", "report_token", "requires_acknowledgement", "scope")},
                "source_video": source_video, "source_audio": source_audio, "dubbed_audio": dubbed_audio, "reference_audio": reference,
                "segments": segments, "cues": {"source": source_payload, "rendered": rendered_payload, "subtitles": subtitle_payload}, "issues": issues,
                "interval_semantics": "half_open", "scope": "playback_snapshot_not_export_permission"}
    if source_words is not None or dubbed_words is not None:
        manifest["word_cues"] = {"source": source_words or [], "dubbed": dubbed_words or []}
    # Word/subtitle projection reads additional receipt-bound metadata. Its
    # snapshot must be rechecked after projection and before the lease token.
    if _metadata(job_dir) != metadata or _identity(job_dir.lstat()) != root_identity:
        raise _error("MEDIA_CHANGED", "词时间或媒体在清单生成期间发生变化")
    # The effective source also validates its immutable history object. Its
    # contents may change without altering the active revision file's stamp.
    try:
        current_source = current_source_identity(job_dir)
    except (review.ReviewError, OSError, ValueError):
        raise _error("MEDIA_CHANGED", "原文修订依据在清单生成期间发生变化") from None
    if current_source != source_identity:
        raise _error("MEDIA_CHANGED", "原文修订在清单生成期间发生变化")
    if source_words is not None and not review.stage_current(job_dir, "transcribe"):
        raise _error("MEDIA_CHANGED", "源音在词时间投影期间发生变化")
    for media in (source_video, source_audio, dubbed_audio, reference):
        if media is not None and _file(job_dir, media["relative_path"])[1] != media["identity"]:
            raise _error("MEDIA_CHANGED", "媒体在词时间清单生成期间发生变化")
    manifest["manifest_token"] = review.digest(manifest)
    return manifest
