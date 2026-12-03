"""Pure review projection of source provenance and current rendered metrics."""
from __future__ import annotations
import math
from yt2zh import review
from yt2zh.schemas import Segment
from yt2zh.timing_evidence import word_timing_issue


def _positive(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value > 0 else None


def source_evidence(original, *, imported=False):
    segment = Segment.model_validate(original)
    if imported:
        kind = "imported_subtitle"
    elif segment.words and word_timing_issue([segment], segment.end) is None:
        kind = "service_words"
    elif segment.source_window is not None:
        kind = "pcm_window_estimated"
    elif "ASR_TIMING_ESTIMATED" in segment.quality_flags:
        kind = "audio_duration_estimated"
    else:
        kind = "service_segment"
    window = segment.source_window
    return {"schema_version": 1, "source_kind": kind,
            "source_window_start": window.start if window else None,
            "source_window_end": window.end if window else None,
            "capacity_seconds": None, "original_tts_duration": None,
            "alignment_input_duration": None, "rendered_duration": None,
            "tempo": None, "rewrite_count": 0,
            "window_original_duration": None, "window_alignment_duration": None,
            "window_rendered_duration": None,
            "subtitle_source": "unavailable", "subtitle_start": None, "subtitle_end": None}


def project(job, document, actual):
    from yt2zh.generation_identity import saved_options

    try:
        options = saved_options(job)
    except (OSError, ValueError):
        options = None
    imported = bool(options and options.subtitle_input_path)
    result = {seg["id"]: source_evidence(seg, imported=imported) for seg in document["segments"]}
    if not actual:
        if options and options.output == "srt" and review.stage_current(job, "mux", options):
            _apply_subtitle_intervals(job, document, result, {"source_interval"})
        return result
    receipt = review._receipt_data(job)["stages"].get("align")
    if not review._valid_receipt(job, receipt):
        return result
    try:
        aligned = review.read_json(review._safe_relative(job, "06_aligned.json"))
        for seg in aligned.get("segments", []):
            if seg["id"] in result:
                start, end = seg.get("rendered_start"), seg.get("rendered_end")
                if all(type(value) in (int, float) and math.isfinite(value) for value in (start, end)):
                    result[seg["id"]]["rendered_duration"] = _positive(end - start)
        for group in aligned.get("_window_timing", {}).get("groups", []):
            window = group["source_window"]
            capacity = _positive(group["end_capacity"] - window["start"])
            placements = group["placements"]
            for item in placements:
                target = result.get(item["id"])
                if target is None or (target["source_window_start"], target["source_window_end"]) != (window["start"], window["end"]):
                    continue
                original = item.get("input_provenance", {})
                candidate = item.get("processed_input", {})
                history = item.get("rewrites", [])
                target.update(capacity_seconds=capacity,
                    original_tts_duration=_positive(original.get("duration")),
                    alignment_input_duration=_positive(candidate.get("duration")),
                    tempo=_positive(item.get("tempo")),
                    rewrite_count=len(history) if isinstance(history, list) and len(history) <= 32 else 0,
                    window_original_duration=_positive(group.get("original_input_seconds")),
                    window_alignment_duration=_positive(group.get("input_seconds")),
                    window_rendered_duration=_positive(sum((p["end_frame"]-p["start_frame"])/16000 for p in placements)))
        _apply_subtitle_intervals(job, document, result, {"rendered_pcm", "acoustic_activity", "service_words", "forced_alignment"})
        return result if review._valid_receipt(job, receipt) else {seg["id"]: source_evidence(seg, imported=imported) for seg in document["segments"]}
    except (review.ReviewError, OSError, ValueError, TypeError, KeyError):
        return {seg["id"]: source_evidence(seg, imported=imported) for seg in document["segments"]}


def _apply_subtitle_intervals(job, document, result, sources):
    from yt2zh.subtitle_alignment import current_report

    timing = current_report(job, review.digest(document))
    if timing is None:
        return
    for row in timing["segments"]:
        if row.get("segment_id") not in result or row.get("source") not in sources:
            continue
        start, end = row.get("start_ms"), row.get("end_ms")
        if type(start) is int and type(end) is int and 0 <= start < end:
            result[row["segment_id"]].update(subtitle_source=row["source"], subtitle_start=start / 1000,
                                            subtitle_end=end / 1000)
