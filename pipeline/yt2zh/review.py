"""Revision-aware review. JSON commits are atomic; media is never edited here.

The translation document is the sole commit point. Its digest is the CAS token;
receipts describe which document downstream stages used. A missing receipt is
unknown, not proof of freshness. Filesystem stamps detect ordinary out-of-band
changes, not hostile writers. All HTTP operations use JobManager's shared gate.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import uuid

from yt2zh.schemas import TranslationArtifact
from yt2zh.generation_identity import GENERATION_STAGES, generation_fingerprint

TRANSLATION = "04_translation.json"
RECEIPTS = ".review_receipts.json"
PREVIOUS = ".review_previous.json"
DOWNSTREAM = ("synthesize", "align", "mux")
OUTPUT_NAMES = {"07_output.mp4", "07_output.m4a", "07_output.wav",
                "07_bilingual.srt", "07_subtitles.zh.srt"}
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_SEGMENT_ID = 2147483647


class ReviewError(Exception):
    def __init__(self, code: str, message: str, http: int = 409):
        super().__init__(message)
        self.code, self.message, self.http = code, message, http


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _regular(path: Path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ReviewError("REVIEW_UNSAFE_PATH", "修订文件不是普通文件，请检查任务目录")
    return info


def read_json(path: Path) -> dict:
    try:
        if _regular(path).st_size > MAX_JSON_BYTES:
            raise ReviewError("REVIEW_TOO_LARGE", "文本文件过大，拒绝载入", 413)
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not an object")
        digest(data)  # reject NaN and infinity, including unknown JSON fields
        return data
    except FileNotFoundError:
        raise ReviewError("REVIEW_NOT_READY", "译文或修订记录尚未生成", 404)
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ReviewError("REVIEW_INVALID_DOCUMENT", "文本或修订记录损坏；不会覆盖现有文件") from exc


def atomic_json(path: Path, value: dict) -> None:
    """Same-directory, unique temporary file. No delete-then-write window."""
    if path.is_symlink():
        raise ReviewError("REVIEW_UNSAFE_PATH", "拒绝覆盖符号链接")
    payload = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)
    if len(payload.encode("utf-8")) > MAX_JSON_BYTES:
        raise ReviewError("REVIEW_TOO_LARGE", "修订记录超出单文件上限，未提交", 413)
    fd, name = tempfile.mkstemp(prefix=".review-write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload); handle.flush(); os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def number(document: dict) -> int:
    meta = document.get("_review")
    value = meta.get("number", 1) if isinstance(meta, dict) else 1
    return value if type(value) is int and value >= 1 else 1


def new_translation(path: Path, document: dict, generation: str | None = None, *, source_revision=...) -> None:
    """A fresh machine translation is a fresh generation, even with equal text."""
    document = dict(document)
    if generation is None:
        generation = generation_fingerprint(path.parent, "translate")
    document["_review"] = {"schema": 1, "number": 1, "commit": uuid.uuid4().hex,
                           "generation": generation}
    from yt2zh.source_review import current_source_identity
    current_source = current_source_identity(path.parent)
    if source_revision is ...:
        source_revision = current_source
    elif source_revision != current_source:
        raise ReviewError('SOURCE_REVIEW_CONFLICT','原文在翻译发布前变化，未覆盖当前译文')
    if source_revision is not None:
        document["_review"]["source_revision"] = source_revision
    atomic_json(path, document)


def load_document(job_dir: Path) -> dict:
    document = read_json(job_dir / TRANSLATION)
    try:
        rows = document.get("segments")
        if not isinstance(rows, list) or len(rows) > 50000:
            raise ValueError("invalid segment list")
        seen = set()
        for row in rows:
            identifier = row.get("id") if isinstance(row, dict) else None
            # Inspect JSON before Pydantic can coerce bool/string/float IDs.
            if (type(identifier) is not int or not 0 < identifier <= MAX_SEGMENT_ID
                    or identifier in seen):
                raise ValueError("invalid segment identifier")
            seen.add(identifier)
        artifact = TranslationArtifact.model_validate(document)
        previous_start = -1.0
        for segment in artifact.segments:
            if (not math.isfinite(segment.start)
                    or not math.isfinite(segment.end) or segment.start < 0
                    or segment.end <= segment.start or segment.start < previous_start):
                raise ValueError("invalid timeline")
            previous_start = segment.start
    except (ValueError, TypeError) as exc:
        raise ReviewError("REVIEW_INVALID_DOCUMENT", "译文数据结构或时间轴异常") from exc
    return document


def revision(job_dir: Path) -> str:
    return digest(load_document(job_dir))


def _receipt_data(job_dir: Path) -> dict:
    try:
        value = read_json(job_dir / RECEIPTS)
        return value if value.get("schema") == 1 and isinstance(value.get("stages"), dict) else {"schema":1,"stages":{}}
    except ReviewError:
        return {"schema": 1, "stages": {}}


def _safe_relative(job_dir: Path, relative: str) -> Path:
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute() or ".." in Path(relative).parts:
        raise ReviewError("REVIEW_UNSAFE_PATH", "产物路径不在任务目录内")
    path = job_dir / relative
    cursor = path
    while cursor != job_dir:
        if cursor.is_symlink():
            raise ReviewError("REVIEW_UNSAFE_PATH", "产物路径包含符号链接")
        cursor = cursor.parent
    return path


def stamp(job_dir: Path, relative: str) -> dict:
    path = _safe_relative(job_dir, relative)
    info = _regular(path)
    value = {"size": info.st_size, "mtime_ns": info.st_mtime_ns,
             "ctime_ns": info.st_ctime_ns, "device": info.st_dev, "inode": info.st_ino}
    if path.suffix in (".json", ".srt") and info.st_size <= MAX_JSON_BYTES:
        value["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return value


def _valid_receipt(job_dir: Path, value) -> bool:
    if not isinstance(value, dict) or not isinstance(value.get("files"), dict) or not value["files"]:
        return False
    try:
        return all(stamp(job_dir, rel) == old for rel, old in value["files"].items())
    except (OSError, ReviewError, TypeError):
        return False


def stage_current(job_dir: Path, stage: str, options=None) -> bool:
    try:
        value = _receipt_data(job_dir)["stages"].get(stage)
        if stage == "translate":
            document = load_document(job_dir)
            generation = generation_fingerprint(job_dir, stage, options)
            return bool(isinstance(value, dict) and value.get("generation") == generation
                        and isinstance(document.get("_review"), dict)
                        and document["_review"].get("generation") == generation
                        and value.get("source_identity") == _translation_source_identity(document))
        return bool(_valid_receipt(job_dir, value)
                    and value.get("generation") == generation_fingerprint(job_dir, stage, options)
                    and (stage not in DOWNSTREAM or value.get("revision") == revision(job_dir)))
    except (ReviewError, OSError, ValueError, TypeError):
        return False


def generation_changed(job_dir: Path, stage: str, options=None) -> bool:
    """Distinguish config/input invalidation from an interrupted partial stage."""
    value = _receipt_data(job_dir)["stages"].get(stage)
    return bool(isinstance(value, dict)
                and value.get("generation") != generation_fingerprint(job_dir, stage, options))


def _translation_source_identity(document: dict) -> str:
    return digest({"summary": document.get("summary"), "terms": document.get("terms"),
                   "segments": [{key: value for key, value in segment.items() if key != "text_zh"}
                                for segment in document["segments"]]})


def record_stage(job_dir: Path, stage: str, options=None) -> None:
    """Called only after a successful stage, before the runner reports done."""
    if stage not in GENERATION_STAGES:
        return
    receipts = _receipt_data(job_dir)
    if stage in ("transcribe", "translate"):
        if stage == "translate":
            from yt2zh.source_review import translation_matches_source
            document = load_document(job_dir)
            if (not translation_matches_source(job_dir,document)
                    or document.get('_review',{}).get('generation') != generation_fingerprint(job_dir,stage,options)):
                raise ReviewError('SOURCE_REVIEW_CONFLICT','翻译输入已变化，未认证旧计算结果；原文件保留')
        name = "03_transcript.json" if stage == "transcribe" else "04_translation.json"
        source_files = [name]
        if stage == "transcribe":
            from yt2zh.generation_identity import file_digest, saved_options
            effective_options = options if options is not None else saved_options(job_dir)
            imported_path = getattr(effective_options, "subtitle_input_path", None)
            if (not imported_path and getattr(effective_options, "forced_alignment", None) == "source_and_dubbed"
                    and effective_options.output != "srt"):
                source_files.append("03_source_alignment.json")
        generation = generation_fingerprint(job_dir, stage, options)
        if stage == "transcribe" and imported_path:
            imported = read_json(_safe_relative(job_dir, name)).get("subtitle_import")
            if not isinstance(imported, dict) or not imported.get("sha256") or imported["sha256"] != file_digest(Path(imported_path)):
                raise ReviewError("SUBTITLE_INPUT_CHANGED", "原字幕在导入期间发生变化，未提交转写凭据")
        receipts["stages"][stage] = {"generation": generation,
                                     "files": {rel: stamp(job_dir, rel) for rel in source_files}}
        if stage == "translate":
            receipts["stages"][stage]["source_identity"] = _translation_source_identity(load_document(job_dir))
        atomic_json(job_dir / RECEIPTS, receipts)
        return
    document = load_document(job_dir)
    files = {"synthesize": ["05_synthesis.json", "05_synthesis_cache.json"], "align": ["06_aligned.json", "06_dubbed.wav"],
             "mux": ["07_outputs.json"]}[stage]
    if stage == "synthesize":
        synth = read_json(job_dir / "05_synthesis.json")
        files += [seg["tts_path"] for seg in synth.get("segments", []) if seg.get("tts_path")]
        reference_path = job_dir / "05_voice_ref.json"
        if reference_path.exists():
            reference = read_json(reference_path)
            audio, text = reference.get("ref_audio"), reference.get("ref_text")
            if audio is None and text is None:
                files.append("05_voice_ref.json")
            elif (audio == str(job_dir / "05_ref.wav") and isinstance(text, str)
                  and text.strip() and len(text) <= 4096 and "\x00" not in text):
                _regular(_safe_relative(job_dir, "05_ref.wav"))
                files += ["05_voice_ref.json", "05_ref.wav"]
    if stage == "mux":
        outputs = read_json(job_dir / "07_outputs.json")
        files += [outputs[key] for key in ("video", "audio", "srt_zh", "srt_bilingual") if outputs.get(key)]
        if (job_dir / "07_quality.json").exists(): files.append("07_quality.json")
        if (job_dir / "07_subtitle_timing.json").exists(): files.append("07_subtitle_timing.json")
    item = {"revision": digest(document), "revision_number": number(document),
            "generation": generation_fingerprint(job_dir, stage, options),
            "files": {rel: stamp(job_dir, rel) for rel in files}}
    if stage == "mux":
        item["outputs"] = {key: outputs.get(key) for key in ("video", "audio", "srt_zh", "srt_bilingual")}
    receipts["stages"][stage] = item
    atomic_json(job_dir / RECEIPTS, receipts)


def invalidate_receipts(job_dir: Path, from_stage: str) -> None:
    from yt2zh.schemas import STAGE_ORDER
    receipts = _receipt_data(job_dir)
    for stage in STAGE_ORDER[STAGE_ORDER.index(from_stage):]:
        receipts["stages"].pop(stage, None)
    if (job_dir / RECEIPTS).exists():
        atomic_json(job_dir / RECEIPTS, receipts)


def result_state(job_dir: Path, job_state: str = "done") -> dict:
    current = revision(job_dir)
    receipt = _receipt_data(job_dir)["stages"].get("mux")
    if not isinstance(receipt, dict): receipt = None
    exists = (job_dir / "07_outputs.json").exists()
    valid = _valid_receipt(job_dir, receipt)
    if not exists:
        state = "missing"
    elif not receipt:
        state = "unverified"
    elif not valid:
        state = "invalid"
    elif receipt.get("revision") != current:
        state = "stale"
    elif not stage_current(job_dir, "mux"):
        state = "stale"
    elif job_state != "done":
        state = "incomplete"
    else:
        state = "current"
    previous = None
    try:
        candidate = read_json(job_dir / PREVIOUS)
        if _valid_receipt(job_dir, candidate):
            previous = {key: candidate.get(key) for key in ("revision", "revision_number", "outputs")}
    except (ReviewError, OSError):
        pass
    return {"state": state, "latest_exportable": state == "current",
            "revision": receipt.get("revision") if receipt else None,
            "revision_number": receipt.get("revision_number") if receipt else None,
            "token": digest(receipt) if valid else None,
            "outputs": receipt.get("outputs") if valid else None, "previous": previous}


def snapshot_previous(job_dir: Path) -> None:
    """Keep a verifiable last output before destructive rerun. No hard links.

    Content is retained per receipt token; no automatic pruning (a file may be
    in use as another job's input). Storage UI never includes these backups.
    """
    receipt = _receipt_data(job_dir)["stages"].get("mux")
    if not _valid_receipt(job_dir, receipt):
        return
    token = digest(receipt)
    relative_dir = f".review-result-{token}"
    destination = _safe_relative(job_dir, relative_dir)
    if destination.exists():
        # A complete published backup can be reused; never overwrite arbitrary files.
        saved = read_json(destination / "receipt.json")
        if not _valid_receipt(job_dir, saved):
            raise ReviewError("REVIEW_BACKUP_INVALID", "旧结果备份已变化；拒绝开始覆盖")
        atomic_json(job_dir / PREVIOUS, saved)
        return
    temp = Path(tempfile.mkdtemp(prefix=".review-backup-", dir=job_dir))
    try:
        outputs = {}
        for kind, rel in receipt.get("outputs", {}).items():
            if not rel:
                outputs[kind] = None; continue
            if rel not in OUTPUT_NAMES:
                raise ReviewError("REVIEW_UNSAFE_PATH", "旧结果使用未知文件名，拒绝自动备份")
            shutil.copyfile(_safe_relative(job_dir, rel), temp / rel)
            outputs[kind] = f"{relative_dir}/{rel}"
        os.rename(temp, destination)
        saved = {"revision": receipt["revision"], "revision_number": receipt.get("revision_number", 1),
                 "outputs": outputs, "files": {rel: stamp(job_dir, rel) for rel in outputs.values() if rel}}
        atomic_json(destination / "receipt.json", saved)
        atomic_json(job_dir / PREVIOUS, saved)
    finally:
        # Only our unpublished temporary directory, never a user-supplied path.
        if temp.exists():
            for child in temp.iterdir():
                if child.is_file() and not child.is_symlink(): child.unlink()
            temp.rmdir()


def _current_alignment_details(job_dir: Path, document: dict, result: dict) -> dict:
    """Read derived text/metrics only from a verified current alignment receipt.

    A current mux receipt alone does not authenticate intermediate JSON. These
    fields never enter the translation revision or source/draft identity.
    """
    if result["state"] != "current":
        return {}
    receipt = _receipt_data(job_dir)["stages"].get("align")
    if (not isinstance(receipt, dict) or receipt.get("revision") != digest(document)
            or not stage_current(job_dir, "align")
            or not isinstance(receipt.get("files"), dict)
            or not {"06_aligned.json", "06_dubbed.wav"}.issubset(receipt.get("files", {}))
            or not _valid_receipt(job_dir, receipt)):
        return {}
    try:
        raw = read_json(_safe_relative(job_dir, "06_aligned.json"))
        aligned = raw.get("segments")
        source = document["segments"]
        duration = raw.get("duration")
        if type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0:
            return {}
        if not isinstance(aligned, list) or len(aligned) != len(source):
            return {}
        details = {}
        for original, rendered in zip(source, aligned):
            if (not isinstance(rendered, dict) or type(rendered.get("id")) is not int
                    or any(type(rendered.get(key)) not in (int, float) for key in ("start", "end"))
                    or any(rendered.get(key) != original.get(key) for key in ("id", "start", "end", "text", "speaker"))):
                return {}
            text = rendered.get("text_zh")
            if text is not None and (not isinstance(text, str) or len(text) > 20000 or "\x00" in text):
                return {}
            item = {"rendered_text_zh": text}
            for key in ("tts_duration", "align_ratio"):
                value = rendered.get(key)
                if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value <= 0):
                    return {}
                item[key] = value
            start, end = rendered.get("rendered_start"), rendered.get("rendered_end")
            if (start is not None or end is not None) and (
                type(start) not in (int, float) or type(end) not in (int, float)
                or not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start
                or end > duration + 0.001
            ):
                return {}
            item.update(rendered_start=start, rendered_end=end)
            flags = rendered.get("quality_flags", [])
            if (not isinstance(flags, list) or len(flags) > 64
                    or any(not isinstance(flag, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", flag) for flag in flags)):
                return {}
            item["quality_flags"] = list(dict.fromkeys(flags))
            details[rendered["id"]] = item
        # Detect ordinary changes while the bounded JSON was being read.
        return details if _valid_receipt(job_dir, receipt) else {}
    except (ReviewError, OSError, TypeError, ValueError):
        return {}


def get_review(job_dir: Path, job_state: str = "done") -> dict:
    document = load_document(job_dir)
    result = result_state(job_dir, job_state)
    actual = _current_alignment_details(job_dir, document, result)
    from yt2zh.review_timing import project
    from yt2zh import duration_review
    from yt2zh.text_review import analyze_segment
    timing = project(job_dir, document, actual)
    durations = duration_review.project(job_dir, document)
    segments = [{"id":seg["id"], "start":seg["start"], "end":seg["end"],
                 "text":seg["text"], "text_zh":seg.get("text_zh") or "",
                 "speaker":seg.get("speaker"),
                 "source_quality_flags": [flag for flag in seg.get("quality_flags", [])
                                          if flag in {"ASR_TIMING_ESTIMATED", "ASR_LOCAL_RECOVERED", "ASR_CONTEXT_DISAGREEMENT"}],
                 **({"asr_readings": seg["asr_readings"]} if seg.get("asr_readings") else {}),
                 "timing_evidence": timing.get(seg["id"]),
                 "duration_review": durations.get(seg["id"]),
                 "text_review": analyze_segment(seg["text"], seg.get("text_zh") or "", document.get("terms")),
                 **actual.get(seg["id"], {"rendered_text_zh": None, "tts_duration": None,
                                         "align_ratio": None, "quality_flags": [],
                                         "rendered_start": None, "rendered_end": None})}
                for seg in document["segments"]]
    source = None
    for path in sorted(job_dir.glob("01_source.*"), key=lambda p:p.suffix == ".wav"):
        if path.suffix.lower() in {".wav", ".mp4", ".mov", ".mkv", ".webm", ".m4a"}:
            try:
                _regular(path); source=path.name; break
            except (ReviewError, OSError):
                continue
    from yt2zh.context_coverage import verified_context_coverage
    coverage = verified_context_coverage(document.get("terms"), document["segments"])
    from yt2zh.source_review import current_source_identity, translation_matches_source
    source_revision = current_source_identity(job_dir)
    return {"schema_version": 1, "revision": digest(document), "revision_number": number(document),
            "segments": segments, "source_media": source, "result": result,
            "context_coverage": coverage,"source_revision":source_revision,
            "translation_source_revision":(document.get('_review',{}).get('source_revision') if isinstance(document.get('_review'),dict) else None),
            "source_current":translation_matches_source(job_dir,document)}


def save_review(job_dir: Path, base: str, edits: list[dict], job_state: str = "done") -> dict:
    document = load_document(job_dir)
    if digest(document) != base:
        raise ReviewError("REVIEW_CONFLICT", "译文已被其他操作修改。草稿未覆盖，请重新载入并核对冲突")
    from yt2zh.source_review import translation_matches_source
    if not translation_matches_source(job_dir,document):
        raise ReviewError('SOURCE_TRANSLATION_STALE','原文已修订，旧中文草稿保留；请先重新翻译再继续校对')
    ids = [seg["id"] for seg in document["segments"]]
    if [item["id"] for item in edits] != ids:
        raise ReviewError("REVIEW_SEGMENTS_CHANGED", "句段必须与当前版本一一对应且顺序不变", 422)
    if any(not isinstance(item.get("text_zh"), str) or not item["text_zh"].strip()
           or len(item["text_zh"]) > 20000 or "\x00" in item["text_zh"] for item in edits):
        raise ReviewError("REVIEW_INVALID_TEXT", "译文不能为空、过长或包含 NUL 字符", 422)
    if all(seg.get("text_zh", "") == item["text_zh"] for seg, item in zip(document["segments"], edits)):
        return get_review(job_dir, job_state)  # no-op does not stale outputs
    for seg, item in zip(document["segments"], edits):
        seg["text_zh"] = item["text_zh"]
    generation = document.get("_review", {}).get("generation") if isinstance(document.get("_review"), dict) else None
    source_revision = document.get("_review", {}).get("source_revision") if isinstance(document.get("_review"), dict) else None
    document["_review"] = {"schema": 1, "number": number(document) + 1, "commit": uuid.uuid4().hex,
                           "generation": generation}
    if source_revision is not None:
        document["_review"]["source_revision"] = source_revision
    atomic_json(job_dir / TRANSLATION, document)
    # No second commit point: result staleness is derived, even after a crash.
    return get_review(job_dir, job_state)


def save_legacy(job_dir: Path, segments: list, base: str | None) -> None:
    """Legacy clients may create an unmanaged artifact; managed edits need CAS."""
    path = job_dir / TRANSLATION
    document = read_json(path) if path.exists() else {"segments": []}
    if document.get("_review") and base is None:
        raise ReviewError("REVIEW_PRECONDITION_REQUIRED", "请升级客户端并使用带修订基准的校对保存接口", 428)
    if base is not None and digest(document) != base:
        raise ReviewError("REVIEW_CONFLICT", "译文已变化，拒绝覆盖")
    artifact = TranslationArtifact.model_validate(document)
    if document.get("_review"):
        before = [{k: v for k, v in seg.model_dump().items() if k != "text_zh"} for seg in artifact.segments]
        after = [{k: v for k, v in seg.model_dump().items() if k != "text_zh"} for seg in segments]
        if before != after:
            raise ReviewError("REVIEW_SEGMENTS_CHANGED", "管理中的译文只能修改中文文本", 422)
        save_review(job_dir, base, [{"id": seg.id, "text_zh": seg.text_zh} for seg in segments])
        return
    artifact.segments = segments
    new = artifact.model_dump()
    new["_review"] = {"schema": 1, "number": number(document)+1, "commit": uuid.uuid4().hex}
    atomic_json(path, new)
