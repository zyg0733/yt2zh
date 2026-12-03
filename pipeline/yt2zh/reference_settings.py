"""Reference selection commits reuse existing task options and generation receipts.

Preview is read only. A committed selection is a small, immutable task-owned
PCM copy so later edits/deletion of the external source cannot change the voice.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import tempfile

from yt2zh import reference_audio, review
from yt2zh.generation_identity import file_digest
from yt2zh.schemas import JobOptions

INPUTS = ".reference-inputs"
HISTORY = ".reference-history"
_TOKEN = re.compile(r"[0-9a-f]{64}\Z")


def get_settings(job_dir: Path, record: dict) -> dict:
    """No runner, inference, credential resolution or write on this path."""
    job_dir = Path(job_dir)
    options = JobOptions.model_validate(record["options"])
    bindings = {name: file_digest(review._safe_relative(job_dir, name)) for name in
                (review.TRANSLATION, "03_source_revision.json", "03_transcript.json")}
    token = review.digest({"options": options.model_dump(), "bindings": bindings,
                           "job_id": record["job_id"], "state": record["state"]})
    source = review._safe_relative(job_dir, "01_source.wav")
    source_audio = None
    if source.exists():
        review._regular(source)
        source_audio = str(source)
    from yt2zh.reference_processing import get_processing
    return {"schema_version": 1, "job_id": record["job_id"], "token": token,
            "state": record["state"],
            "can_edit": record["state"] in ("done", "failed", "canceled", "awaiting_review"),
            "clone_voice": options.clone_voice, "source_audio_path": source_audio,
            "voice_ref_path": options.voice_ref_path, "voice_ref_text": options.voice_ref_text,
            "voice_ref_start_frame": options.voice_ref_start_frame,
            "voice_ref_end_frame": options.voice_ref_end_frame,
            "voice_ref_token": options.voice_ref_token,
            "processing": get_processing(job_dir, options)}


def check_token(job_dir: Path, record: dict, expected: str) -> dict:
    current = get_settings(job_dir, record)
    if not isinstance(expected, str) or not _TOKEN.fullmatch(expected) or current["token"] != expected:
        raise review.ReviewError("REFERENCE_CONFLICT", "任务、原文、译文或参考设置已变化，请重新载入后确认")
    return current


def owned_reference(job_dir: Path, path: str | None) -> bool:
    """Narrow execution exemption for this task's immutable reference input.

Never exempt a reference held by another task or any mutable stage output.
"""
    if not path:
        return False
    candidate = Path(path)
    if candidate.parent != job_dir / INPUTS or candidate.suffix != ".wav" or not _TOKEN.fullmatch(candidate.stem):
        return False
    checked = review._safe_relative(job_dir, candidate.relative_to(job_dir).as_posix())
    review._regular(checked)
    if file_digest(checked) != candidate.stem:
        raise review.ReviewError("REFERENCE_SNAPSHOT_CHANGED", "已保存的参考片段发生变化，请重新选择并确认")
    return True


def snapshot_selection(job_dir: Path, source: str, start_frame: int, end_frame: int,
                       selection_token: str) -> tuple[Path, dict]:
    directory = review._safe_relative(job_dir, INPUTS)
    directory.mkdir(mode=0o700, exist_ok=True)
    if not directory.is_dir():
        raise review.ReviewError("REFERENCE_INVALID", "参考保存位置不可用")
    # write_selection owns its temporary file and only publishes to a new path.
    fd, temporary_name = tempfile.mkstemp(prefix=".selection-", suffix=".wav", dir=directory)
    os.close(fd)
    temporary = Path(temporary_name)
    temporary.unlink()
    try:
        reference_audio.write_selection(source, temporary, start_frame, end_frame, selection_token)
        digest = file_digest(temporary)
        target = review._safe_relative(job_dir, f"{INPUTS}/{digest}.wav")
        try:
            os.link(temporary, target, follow_symlinks=False)
        except FileExistsError:
            review._regular(target)
            if file_digest(target) != digest:
                raise review.ReviewError("REFERENCE_SNAPSHOT_CHANGED", "已有参考副本损坏，未覆盖")
        temporary.unlink()
        # Persist the referenced object before job.json can point at it.
        for path, flags in ((target, os.O_RDONLY | os.O_NOFOLLOW),
                            (directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW),
                            (job_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)):
            descriptor = os.open(path, flags)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        report = reference_audio.inspect_reference(str(target), start_frame=0,
                                                    end_frame=end_frame-start_frame)
        if not report["usable"]:
            raise review.ReviewError("REFERENCE_INVALID", "选定片段声音太弱，未更换参考", 422)
        return target, report
    finally:
        temporary.unlink(missing_ok=True)


def preserve_outputs(job_dir: Path) -> None:
    # Shared retention path also keeps uncertified old outputs; it does not
    # grant export eligibility or mutate the original ASR/translation.
    from yt2zh.source_review import _preserve_outputs
    review.snapshot_previous(job_dir)
    _preserve_outputs(job_dir, history_name=HISTORY)
