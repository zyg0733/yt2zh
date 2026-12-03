"""Bounded re-segmentation of complete, received abnormal ASR responses.

The failed parent response is immutable. Every smaller PCM interval is a new
input with its own durable request identity and raw response. This is never a
transport retry, a speech detector, or permission to discard music/noise.
"""
from __future__ import annotations

from array import array
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import wave

from yt2zh import review
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.generation_identity import asr_cache_fingerprint, file_digest
from yt2zh.pcm_windows import PCMWindow, pcm_stamp, write_pcm_window
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest

LOCAL_RECOVERY_VERSION = 1
LOCAL_SPLIT_POLICY = {"version": 2, "method": "quiet_plateau_then_bounded_energy",
                      "minimum_quiet_seconds": .12, "maximum_search_seconds": 1.0,
                      "maximum_search_fraction": .25, "analysis_hop_seconds": .02}
MAX_DEPTH = 2
MAX_REQUESTS_PER_ROOT = 6
MAX_REQUESTS_PER_SOURCE = 24
MAX_ROOTS = 4
MIN_CHILD_SECONDS = 1.0
_REASONS = frozenset({"short_window_character_explosion", "short_window_unit_rate_explosion",
                      "short_window_contiguous_repetition", "coarse_content_gap"})
_SHA = re.compile(r"[0-9a-f]{64}\Z")


def _fail(message):
    raise StageError("ASR_TIMING_EVIDENCE_INSUFFICIENT", message, "transcribe")


def _cancel(ctx):
    if ctx.is_canceled():
        raise JobCanceledError()


def _regular(path, maximum=16 * 1024 * 1024):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > maximum:
        raise StageError("ASR_CACHE_INVALID", "局部恢复证据含链接、非普通或超限文件，未自动请求", "transcribe")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read(path):
    before = _regular(path)
    try:
        value = review.read_json(path)
    except review.ReviewError:
        raise StageError("ASR_CACHE_INVALID", "局部恢复证据不是完整安全的JSON对象", "transcribe") from None
    if not isinstance(value, dict):
        raise StageError("ASR_CACHE_INVALID", "局部恢复证据不是JSON对象", "transcribe")
    if _regular(path) != before:
        raise StageError("ASR_CACHE_INVALID", "局部恢复证据在读取期间发生变化", "transcribe")
    return value


def _rows(ctx):
    rows = RequestJournal(ctx.job_dir)._data["attempts"]
    if any(row["stage"] == "transcribe" and row["state"] in {"sent", "unknown"}
           and not row.get("retry_authorized", False) for row in rows):
        raise RequestReplayBlocked("transcribe")
    return rows


def _backend_signature(ctx):
    """Freeze explicit non-secret generation fields, never a client repr/key."""
    backend = ctx.backends.asr
    actual = {name: getattr(backend, name, None) for name in
              ("model", "language", "prompt", "max_tokens", "timestamp_mode", "parameters")}
    client = getattr(backend, "client", None)
    actual["endpoint"] = getattr(client, "base_url", None)
    actual["backend"] = type(backend).__module__ + "." + type(backend).__qualname__
    # A nested mutable dictionary must not mutate the captured expectation.
    return json.loads(json.dumps(actual, ensure_ascii=False, sort_keys=True, allow_nan=False))


def _received(ctx, operation):
    rows = [row for row in _rows(ctx) if row["stage"] == "transcribe" and row["role"] == "asr"
            and row["operation_hash"] == digest(["transcribe", operation])]
    if not rows or rows[-1]["state"] not in {"received", "completed"}:
        _fail("异常原响应缺少已完整接收的请求记录，未启动局部恢复")


def assert_operation_sendable(ctx, operation):
    """Wire hashes may vary with multipart names; logical work must not replay."""
    matching = [row for row in _rows(ctx) if row["stage"] == "transcribe" and row["role"] == "asr"
                and row["operation_hash"] == digest(["transcribe", operation])]
    if (matching and matching[-1]["state"] in {"sent", "unknown", "received", "completed"}
            and not matching[-1].get("retry_authorized", False)):
        raise RequestReplayBlocked("transcribe")


def _raw(path, binding, duration):
    from yt2zh.schemas import Segment
    from yt2zh.stages.transcribe import _raw_valid
    try:
        value = _read(path)
        if (value.get("schema") != 1 or value.get("binding") != binding
                or not isinstance(value.get("segments"), list)
                or value.get("payload_sha256") != digest(value["segments"])):
            raise ValueError("invalid binding")
        return _raw_valid([Segment.model_validate(item) for item in value["segments"]], duration)
    except (ValueError, TypeError, KeyError, review.ReviewError):
        raise StageError("ASR_CACHE_INVALID", "局部恢复原响应的输入绑定、结构或摘要不匹配", "transcribe") from None


def reason_from_error(error):
    if not isinstance(error, StageError) or error.code != "ASR_TIMING_EVIDENCE_INSUFFICIENT":
        return None
    return next((reason for reason in _REASONS if reason != "coarse_content_gap"
                 and reason in error.message), None)


@dataclass(frozen=True)
class RecoveredLeaf:
    window: PCMWindow
    segments: list
    cache_hit: bool
    cache_name: str | None
    depth: int


@dataclass(frozen=True)
class RecoveryResult:
    leaves: tuple[RecoveredLeaf, ...]
    provenance: dict


def _split(source, window, canceled):
    """Partition every frame, preferring a pause with quiet context on both sides.

    No overlapping padding is submitted: without trusted word timing, duplicated
    audio could create duplicated text. Quiet samples stay in the two children.
    This measures PCM energy, not voice activity or a known word boundary.
    """
    if (type(window.start_frame) is not int or type(window.end_frame) is not int
            or type(window.sample_rate) is not int or window.sample_rate <= 0
            or not 0 <= window.start_frame < window.end_frame):
        _fail("局部恢复输入PCM帧范围无效")
    with wave.open(str(source), "rb") as stream:
        if (stream.getnchannels() != 1 or stream.getsampwidth() != 2
                or stream.getframerate() != window.sample_rate or stream.getcomptype() != "NONE"):
            _fail("局部恢复输入PCM格式发生变化")
        if window.end_frame > stream.getnframes():
            _fail("局部恢复输入PCM帧范围越界")
        stream.setpos(window.start_frame)
        count = window.end_frame - window.start_frame
        raw = stream.readframes(count)
    if len(raw) != count * 2:
        _fail("局部恢复输入PCM不完整")
    samples = array("h"); samples.frombytes(raw)
    if sys.byteorder != "little":
        samples.byteswap()
    minimum = max(1, round(window.sample_rate * MIN_CHILD_SECONDS))
    if count < 2 * minimum:
        return ()
    hop = max(1, round(window.sample_rate * LOCAL_SPLIT_POLICY["analysis_hop_seconds"]))
    middle = count // 2
    # Scan complete hops, so an isolated zero crossing cannot masquerade as a
    # pause. The bounded search allows an actual nearby pause to win over a
    # quieter single hop in the middle of a spoken word.
    energies = []
    for first in range(0, count, hop):
        if canceled():
            raise JobCanceledError()
        last = min(count, first + hop)
        selected = samples[first:last]
        energies.append((first, last, sum(value * value for value in selected) / len(selected)))
    levels = sorted(math.sqrt(row[2]) for row in energies)
    quiet = max(64.0, min(256.0, 2 * levels[len(levels) // 10]))
    quiet_length = max(2, round(window.sample_rate * LOCAL_SPLIT_POLICY["minimum_quiet_seconds"]))
    padding = quiet_length // 2
    search = min(round(window.sample_rate * LOCAL_SPLIT_POLICY["maximum_search_seconds"]),
                 round(count * LOCAL_SPLIT_POLICY["maximum_search_fraction"]))
    quiet_lower, quiet_upper = max(minimum, middle-search), min(count-minimum, middle+search)
    valleys, run = [], []

    def finish_run():
        if run and run[-1][1] - run[0][0] >= quiet_length:
            first, last = run[0][0], run[-1][1]
            point = min(quiet_upper, max(quiet_lower, (first + last) // 2))
            if first + padding <= point <= last - padding:
                valleys.append((abs(point-middle), -(last-first), point))

    for row in energies:
        if row[2] <= quiet * quiet:
            run.append(row)
        else:
            finish_run(); run = []
    finish_run()
    radius = max(hop, round(window.sample_rate * .35))
    lower, upper = max(minimum, middle-radius), min(count-minimum, middle+radius)
    candidates = []
    for position in range(lower, upper+1, hop):
        if canceled():
            raise JobCanceledError()
        selected = samples[max(0, position-hop//2):min(count, position+hop//2+1)]
        candidates.append((sum(value * value for value in selected)/len(selected), abs(position-middle), position))
    cut = min(valleys)[2] if valleys else min(candidates)[2] if candidates else middle
    reason = ("bounded_local_recovery_quiet_valley_not_word_alignment" if valleys else
              "bounded_local_recovery_energy_cut_not_word_alignment")
    result = []
    for first, last in ((0, cut), (cut, count)):
        selected = samples[first:last]
        result.append(PCMWindow(window.index, window.start_frame+first, window.start_frame+last,
            window.sample_rate, math.sqrt(sum(value*value for value in selected)/len(selected)),
            max(map(abs, selected)), reason))
    return tuple(result)


def recover_window(ctx, source, plan, window, directory, base_binding, root_binding,
                   cache, operation, reason, recognize, *, coarse_evidence=None):
    """Recover one parent only after verified receipt; max 6 new child requests.

    A source-wide durable budget caps the sum at 24 child requests and four
    roots, including interrupted attempts. Cached siblings are preserved and
    reused; missing/corrupt response files cannot authorize a resend.
    """
    if reason not in _REASONS:
        _fail("异常类型没有明确局部恢复策略，原响应保留")
    _cancel(ctx); _received(ctx, operation)
    source = Path(source); directory = Path(directory)
    if directory.is_symlink() or directory != ctx.job_dir / "03_asr_cache":
        raise StageError("ASR_CACHE_INVALID", "局部恢复目录不安全", "transcribe")
    expected_stamp = plan.stamp
    expected_backend = _backend_signature(ctx)
    protected = []

    def check_inputs():
        _cancel(ctx); _rows(ctx)
        if (pcm_stamp(source) != expected_stamp or file_digest(source) != base_binding["source_sha256"]
                or asr_cache_fingerprint(ctx.job_dir, ctx.options) != base_binding["generation"]
                or _backend_signature(ctx) != expected_backend):
            _fail("局部恢复期间音轨或识别生成配置发生变化，未继续请求或发布")
        if any(file_digest(path) != value for path, value in protected):
            raise StageError("ASR_CACHE_INVALID", "局部恢复的已接收响应发生变化，未继续请求或发布", "transcribe")

    check_inputs()
    root_stamp, root_sha = _regular(cache), file_digest(cache)
    original = _raw(cache, root_binding, window.end-window.start)
    if _regular(cache) != root_stamp or file_digest(cache) != root_sha:
        raise StageError("ASR_CACHE_INVALID", "局部恢复原响应在校验期间发生变化", "transcribe")
    protected.append((cache, root_sha))
    if reason == "coarse_content_gap":
        if (original or not isinstance(coarse_evidence, dict)
                or coarse_evidence.get("status") != "insufficient_coarse_content_coverage_near_empty_windows"
                or coarse_evidence.get("coarse_cache_sha256") != file_digest(directory / "full.json")):
            _fail("稀疏输出缺少实际全文/局部响应对照证据，未启动探测")
        _regular(directory / "full.json")
        protected.append((directory / "full.json", coarse_evidence["coarse_cache_sha256"]))
    else:
        from yt2zh.stages.transcribe import check_asr_text_sanity
        try:
            check_asr_text_sanity(original, window.end-window.start)
        except StageError as error:
            if reason_from_error(error) != reason:
                raise
        else:
            _fail("原响应未通过同一异常判据，未启动局部恢复")
    identity = {"schema": LOCAL_RECOVERY_VERSION, "source": base_binding,
                "root_cache": cache.name, "root_cache_sha256": root_sha,
                "root_binding": root_binding, "reason": reason,
                "backend_generation_sha256": digest(expected_backend),
                "coarse_evidence": coarse_evidence, "max_depth": MAX_DEPTH,
                "min_child_seconds": MIN_CHILD_SECONDS, "max_requests": MAX_REQUESTS_PER_ROOT,
                "split_policy": dict(LOCAL_SPLIT_POLICY)}
    token = digest(identity)
    children, operations = {}, {}

    def prepare(parent, depth):
        if depth > MAX_DEPTH:
            return
        parts = _split(source, parent, ctx.is_canceled)
        children[(parent.start_frame, parent.end_frame)] = parts
        for child in parts:
            key = (child.start_frame, child.end_frame)
            operations[key] = f"local_asr_recovery:{token}:{depth}:{child.start_frame}:{child.end_frame}"
            prepare(child, depth+1)
    prepare(window, 1)
    if not children.get((window.start_frame, window.end_frame)):
        _fail("异常窗口已过短，无法继续有界切分；请试听并校对，原响应保留")
    hashes = sorted(digest(["transcribe", value]) for value in operations.values())
    if not 1 <= len(hashes) <= MAX_REQUESTS_PER_ROOT:
        _fail("局部恢复计划超过请求上限")
    budget = directory / f"recovery-budget_{digest(base_binding)}.json"
    if budget.exists() or budget.is_symlink():
        saved = _read(budget)
        payload = {key: saved.get(key) for key in ("schema", "binding", "roots")}
        if (set(saved) != {"schema", "binding", "roots", "payload_sha256"}
                or saved["schema"] != LOCAL_RECOVERY_VERSION or type(saved["schema"]) is not int
                or saved["binding"] != base_binding or not isinstance(saved["roots"], dict)
                or len(saved["roots"]) > MAX_ROOTS or saved["payload_sha256"] != digest(payload)):
            raise StageError("ASR_CACHE_INVALID", "局部恢复预算记录无效，未继续请求", "transcribe")
    else:
        # A lost budget must not silently replenish already dispatched work.
        if any(directory.glob("recovery-raw_*.json")) or any(directory.glob("recovery-result_*.json")):
            raise StageError("ASR_CACHE_INVALID", "局部恢复预算缺失但已有子响应，未补写或重发", "transcribe")
        payload = {"schema": LOCAL_RECOVERY_VERSION, "binding": base_binding, "roots": {}}
    root_record = {"cache_sha256": root_sha, "operations": hashes}
    for key, record in payload["roots"].items():
        if (not isinstance(key, str) or not _SHA.fullmatch(key) or not isinstance(record, dict)
                or set(record) != {"cache_sha256", "operations"}
                or not isinstance(record["cache_sha256"], str) or not _SHA.fullmatch(record["cache_sha256"])
                or not isinstance(record["operations"], list) or not 1 <= len(record["operations"]) <= MAX_REQUESTS_PER_ROOT
                or any(not isinstance(value, str) or not _SHA.fullmatch(value) for value in record["operations"])
                or record["operations"] != sorted(set(record["operations"]))):
            raise StageError("ASR_CACHE_INVALID", "局部恢复预算条目无效", "transcribe")
    if token in payload["roots"] and payload["roots"][token] != root_record:
        raise StageError("ASR_CACHE_INVALID", "局部恢复计划与原预算不一致", "transcribe")
    if token not in payload["roots"]:
        if any(record["cache_sha256"] == root_sha for record in payload["roots"].values()):
            raise StageError("ASR_CACHE_INVALID", "该原响应已有不同分窗策略的恢复记录，未自动追加或重发请求", "transcribe")
        if len(payload["roots"]) >= MAX_ROOTS:
            _fail("本素材局部恢复窗口预算已用尽，请校对问题片段，未追加请求")
        payload["roots"][token] = root_record
        check_inputs()
        review.atomic_json(budget, {**payload, "payload_sha256": digest(payload)})
    all_hashes = {value for item in payload["roots"].values() for value in item["operations"]}
    trace, leaves = [], []

    def fail_detail(detail):
        _fail(f"局部恢复窗口 {window.index}（{window.start:.3f}–{window.end:.3f}s，{reason}）{detail}；"
              "原始和已收到子响应均保留，未将无文字视为无对白，未自动重发未知请求")

    def walk(parent, depth, parent_sha):
        parts = children.get((parent.start_frame, parent.end_frame), ())
        if not parts:
            fail_detail("已达到最小分窗/深度上限仍缺少可信结果")
        for child in parts:
            check_inputs()
            key = (child.start_frame, child.end_frame)
            op = operations[key]
            child_binding = {**base_binding, "window_index": window.index,
                "start_frame": child.start_frame, "end_frame": child.end_frame,
                "local_recovery": {"schema": LOCAL_RECOVERY_VERSION, "root": token,
                    "depth": depth, "parent_response_sha256": parent_sha}}
            name = "recovery-raw_" + digest(child_binding)
            response, audio = directory / (name + ".json"), directory / (name + ".wav")
            node = {"depth": depth, "start_frame": child.start_frame, "end_frame": child.end_frame,
                    "binding": child_binding, "cache": response.name, "status": "pending"}
            trace.append(node)
            if child.peak == 0:
                node.update(status="digital_zero_pcm", cache=None, pcm_evidence="all_samples_zero")
                leaves.append(RecoveredLeaf(child, [], False, None, depth))
                continue
            existing = response.exists() or response.is_symlink()
            if existing:
                before = _regular(response), file_digest(response)
                _raw(response, child_binding, child.end-child.start)
                if (_regular(response), file_digest(response)) != before:
                    raise StageError("ASR_CACHE_INVALID", "已保存子响应在校验期间发生变化", "transcribe")
                protected.append((response, before[1]))
            else:
                rows = _rows(ctx)
                used = [row for row in rows if row["stage"] == "transcribe" and row["role"] == "asr"
                        and row["operation_hash"] in all_hashes]
                used_here = [row for row in used if row["operation_hash"] in hashes]
                if len(used) >= MAX_REQUESTS_PER_SOURCE or len(used_here) >= MAX_REQUESTS_PER_ROOT:
                    fail_detail("已达到持久请求预算上限")
            temporary, stamp = None, None
            reason_child = None
            try:
                if audio.exists() or audio.is_symlink():
                    _regular(audio)
                fd, tmp = tempfile.mkstemp(prefix=".asr-recovery-", suffix=".wav", dir=directory)
                os.close(fd); temporary = Path(tmp)
                write_pcm_window(source, child, temporary, ctx.is_canceled)
                check_inputs()
                with temporary.open("rb") as stream:
                    os.fsync(stream.fileno())
                temporary.replace(audio); temporary = None; stamp = pcm_stamp(audio)
                try:
                    result, hit = recognize(ctx, audio, response, child_binding, op, child.end-child.start)
                    if not result:
                        reason_child = "received_no_text_without_speech_classification"
                except StageError as error:
                    reason_child = reason_from_error(error)
                    if reason_child is None:
                        raise
                    result, hit = [], existing
                check_inputs(); _received(ctx, op)
                response_stamp, response_sha = _regular(response), file_digest(response)
                received_raw = _raw(response, child_binding, child.end-child.start)
                if _regular(response) != response_stamp or file_digest(response) != response_sha:
                    raise StageError("ASR_CACHE_INVALID", "子响应在校验期间发生变化", "transcribe")
                if reason_child is None:
                    from yt2zh.timing_evidence import sanitize_partial_words
                    received_working = sanitize_partial_words(received_raw, child.end-child.start)
                    if [segment.model_dump() for segment in received_working] != [segment.model_dump() for segment in result]:
                        raise StageError("ASR_CACHE_INVALID", "子响应与已校验工作副本不一致", "transcribe")
                elif reason_child == "received_no_text_without_speech_classification":
                    if received_raw:
                        raise StageError("ASR_CACHE_INVALID", "无文字子响应在校验期间发生变化", "transcribe")
                else:
                    from yt2zh.stages.transcribe import check_asr_text_sanity
                    try:
                        check_asr_text_sanity(received_raw, child.end-child.start)
                    except StageError as error:
                        if reason_from_error(error) != reason_child:
                            raise StageError("ASR_CACHE_INVALID", "异常子响应的判据发生变化", "transcribe") from error
                    else:
                        raise StageError("ASR_CACHE_INVALID", "异常子响应未通过同一恢复判据", "transcribe")
                protected.append((response, response_sha))
                node["response_sha256"] = response_sha
                if reason_child is not None:
                    node.update(status="received_unusable", reason=reason_child)
                    if depth >= MAX_DEPTH:
                        fail_detail("在最大深度仍重复、超量或没有文字")
                    walk(child, depth+1, response_sha)
                else:
                    node["status"] = "recognized"
                    leaves.append(RecoveredLeaf(child, result, hit, response.name, depth))
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
                if stamp is not None and audio.exists() and not audio.is_symlink() and pcm_stamp(audio) == stamp:
                    audio.unlink()

    diagnostic = directory / f"recovery-result_{token}.json"
    try:
        ctx.emit({"type": "log", "level": "warn", "stage": "transcribe", "message":
            f"窗口 {window.index} 已收到异常响应，保留原文并按更小PCM范围有界恢复（每窗最多6次、最多2层）；不是原请求重发或无对白判断"})
        walk(window, 1, root_sha)
        check_inputs()
        if any(file_digest(path) != value for path, value in protected):
            raise StageError("ASR_CACHE_INVALID", "局部恢复响应证据发生变化，未发布", "transcribe")
        result = {"schema": LOCAL_RECOVERY_VERSION, "identity": identity, "token": token,
                  "status": "recovered", "nodes": trace,
                  "leaf_frames": [[leaf.window.start_frame, leaf.window.end_frame] for leaf in leaves],
                  "timing_evidence": "actual_child_pcm_windows_not_word_alignment"}
        review.atomic_json(diagnostic, result)
        return RecoveryResult(tuple(leaves), result)
    except BaseException as error:
        if not isinstance(error, JobCanceledError):
            safe_code = error.code if isinstance(error, StageError) else "LOCAL_RECOVERY_FAILED"
            review.atomic_json(diagnostic, {"schema": LOCAL_RECOVERY_VERSION, "identity": identity,
                "token": token, "status": "stopped", "error_code": safe_code, "nodes": trace})
        raise


def inspect_local_recoveries(job_dir):
    """Read-only diagnostic inventory; never constructs a runner or backend.

    A recorded recovery is not automatically current or permission to replay.
    Public facts expose frame ranges, outcomes and request counts, not raw text
    or credentials. Source-generation and the unchanged full-response binding
    are verified separately from whether a recovery previously succeeded.
    """
    job = Path(job_dir)
    directory = review._safe_relative(job, "03_asr_cache")
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise StageError("ASR_CACHE_INVALID", "局部恢复目录不安全", "transcribe")
    if not directory.exists():
        return {"schema": LOCAL_RECOVERY_VERSION, "state": "none", "items": []}
    paths = sorted(directory.glob("recovery-result_*.json"))
    if len(paths) > MAX_ROOTS * 4:
        raise StageError("ASR_CACHE_INVALID", "局部恢复记录数量超限", "transcribe")
    rows = RequestJournal(job)._data["attempts"]
    current_generation = asr_cache_fingerprint(job)
    full = _read(directory / "full.json") if paths else None
    items = []
    for path in paths:
        value = _read(path)
        identity, token = value.get("identity"), value.get("token")
        if (type(value.get("schema")) is not int or value["schema"] != LOCAL_RECOVERY_VERSION
                or not isinstance(identity, dict) or not isinstance(token, str) or not _SHA.fullmatch(token)
                or digest(identity) != token or path.name != f"recovery-result_{token}.json"
                or value.get("status") not in {"recovered", "stopped"}
                or not isinstance(value.get("nodes"), list) or len(value["nodes"]) > MAX_REQUESTS_PER_ROOT):
            raise StageError("ASR_CACHE_INVALID", "局部恢复诊断身份或结构无效", "transcribe")
        binding = identity.get("root_binding")
        source_binding = identity.get("source")
        if (not isinstance(binding, dict) or not isinstance(source_binding, dict)
                or type(binding.get("sample_rate")) is not int or binding["sample_rate"] <= 0
                or type(binding.get("total_frames")) is not int or binding["total_frames"] <= 0):
            raise StageError("ASR_CACHE_INVALID", "局部恢复诊断的PCM绑定无效", "transcribe")
        first, last = binding.get("start_frame", 0), binding.get("end_frame", binding["total_frames"])
        if type(first) is not int or type(last) is not int or not 0 <= first < last <= binding["total_frames"]:
            raise StageError("ASR_CACHE_INVALID", "局部恢复诊断帧边界无效", "transcribe")
        operations = []
        for node in value["nodes"]:
            if (not isinstance(node, dict) or type(node.get("depth")) is not int
                    or not 1 <= node["depth"] <= MAX_DEPTH
                    or type(node.get("start_frame")) is not int or type(node.get("end_frame")) is not int
                    or not first <= node["start_frame"] < node["end_frame"] <= last):
                raise StageError("ASR_CACHE_INVALID", "局部恢复诊断子窗口无效", "transcribe")
            operations.append(digest(["transcribe", f"local_asr_recovery:{token}:{node['depth']}:"
                                      f"{node['start_frame']}:{node['end_frame']}"]))
        matching = [row for row in rows if row["stage"] == "transcribe" and row["role"] == "asr"
                    and row["operation_hash"] in operations]
        current = (identity.get("split_policy") == LOCAL_SPLIT_POLICY
                   and current_generation is not None and source_binding.get("generation") == current_generation
                   and isinstance(full, dict) and full.get("binding") == source_binding)
        items.append({"token": token, "status": value["status"], "current_binding": current,
            "parent_window_index": binding.get("window_index", 1),
            "start": first/binding["sample_rate"], "end": last/binding["sample_rate"],
            "reason": identity.get("reason"), "child_requests": len(matching),
            "uncertain_requests": sum(row["state"] in {"sent", "unknown"} for row in matching),
            "error_code": value.get("error_code"), "evidence": "03_asr_cache/" + path.name,
            "can_automatically_retry": False,
            "guidance": "试听并校对问题片段；结果未知时先核对服务执行结果，不自动重发。"})
    return {"schema": LOCAL_RECOVERY_VERSION, "state": "recorded" if items else "none", "items": items}
