"""Bounded source summaries with durable per-request objects and a merge tree."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from yt2zh.context_coverage import (LAYERED_CONTEXT_VERSION, LAYERED_MERGE_FAN_IN,
                                    NATIVE_GLOSSARY_CANDIDATES, layered_context_input)
from yt2zh.errors import StageError
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest, request_scope
from yt2zh.translation_glossary import source_key, term_in_text

DIRECTORY = "04_context_objects"
# Covers 64 original candidates, 20 accepted terms and JSON control escapes.
MAX_RECEIPT_BYTES = 320 * 1024
_SHA = re.compile(r"[a-f0-9]{64}\Z")
_ATTEMPT = re.compile(r"[a-f0-9]{32}\Z")
_JOINER = re.compile(r"(?<=[^\W\d_])[-\u2010\u2011](?=[^\W\d_])")
_ATTEMPT_FIELDS = ("attempt_id", "request_key", "input_hash", "config_hash")


def _cache_error():
    return StageError("CONTEXT_CACHE_INVALID", "分层摘要缓存或推理记录校验失败，已保留原文件。", "translate")


def _valid_term(term):
    return (isinstance(term, dict) and set(term) == {"en", "zh"}
            and all(isinstance(text, str) and text.strip() and len(text) <= 256 for text in term.values()))


def _summary_payload(value, kind):
    if not isinstance(value, dict):
        raise ValueError("上下文摘要响应不是对象")
    summary, terms = value.get("summary"), value.get("terms")
    if (not isinstance(summary, str) or not summary.strip() or len(summary) > 2048
            or not isinstance(terms, list) or len(terms) > 20 or (kind == "merge" and terms)
            or not all(_valid_term(term) for term in terms)):
        raise ValueError("上下文摘要响应无效")
    result = {"summary": summary.strip(), "terms": terms}
    audit = value.get("glossary_validation")
    if (kind == "leaf" and isinstance(audit, dict) and isinstance(audit.get("candidates"), list)
            and len(audit["candidates"]) > 20):
        candidates, changes = audit["candidates"], audit.get("adjustments")
        if (set(audit) != {"origin", "version", "candidate_count", "accepted_count", "candidates", "adjustments"}
                or audit["origin"] != "automatic" or type(audit["version"]) is not int or audit["version"] != 1
                or type(audit["candidate_count"]) is not int or audit["candidate_count"] != len(candidates)
                or type(audit["accepted_count"]) is not int or audit["accepted_count"] != len(terms)
                or len(candidates) > NATIVE_GLOSSARY_CANDIDATES or not all(_valid_term(term) for term in candidates)
                or not isinstance(changes, list) or not 0 < len(changes) <= len(candidates)
                or any(not isinstance(change, dict) or set(change) != {"candidate_index", "action", "reason"}
                       or type(change["candidate_index"]) is not int or not 0 <= change["candidate_index"] < len(candidates)
                       or change["action"] not in ("omitted", "source_spelling_normalized")
                       or not isinstance(change["reason"], str) or not 0 < len(change["reason"]) <= 64
                       for change in changes)):
            raise ValueError("上下文术语候选审计无效")
        result["glossary_validation"] = audit
    return result


def _operation(identity):
    return "context:" + digest(identity)


def _operation_hash(identity):
    return digest(["translate", _operation(identity)])


def _attempt_evidence(row):
    return {field: row[field] for field in _ATTEMPT_FIELDS}


class ContextObjects:
    def __init__(self, ctx):
        self.ctx = ctx
        self.path = Path(ctx.job_dir) / DIRECTORY
        self.translator = ctx.backends.translator
        self.observer = getattr(getattr(self.translator, "client", None), "request_observer", None)
        self.journal = getattr(ctx, "requests", None)
        if self.journal is None and isinstance(self.observer, RequestJournal):
            self.journal = self.observer

    def _rows(self):
        journal = self.journal if self.journal is not None else RequestJournal(self.ctx.job_dir)
        return journal._data["attempts"]

    def _read(self, key):
        if (self.path.parent.is_symlink() or self.path.is_symlink()
                or (self.path.exists() and not self.path.is_dir())):
            raise _cache_error()
        folder = None
        try:
            folder = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            fd = os.open(f"{key}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_RECEIPT_BYTES:
                    raise ValueError("invalid context object file")
                data = handle.read(MAX_RECEIPT_BYTES + 1)
                if len(data) != info.st_size:
                    raise ValueError("changed context object size")
            record = json.loads(data)
            if not isinstance(record, dict) or set(record) != {"identity", "output", "output_hash", "attempt"}:
                raise ValueError("invalid context receipt")
            identity = record["identity"]
            if (not isinstance(identity, dict) or identity.get("kind") not in ("leaf", "merge")
                    or type(identity.get("schema")) is not int or identity["schema"] != 1
                    or key != _operation_hash(identity)
                    or record["output_hash"] != digest(record["output"])
                    or record["output"] != _summary_payload(record["output"], identity["kind"])):
                raise ValueError("context object has different identity or content")
            attempt = record["attempt"]
            if attempt is not None and (not isinstance(attempt, dict) or set(attempt) != set(_ATTEMPT_FIELDS)
                    or not all(isinstance(attempt[name], str) for name in _ATTEMPT_FIELDS)
                    or not _ATTEMPT.fullmatch(attempt["attempt_id"])
                    or any(not _SHA.fullmatch(attempt[name]) for name in _ATTEMPT_FIELDS[1:])):
                raise ValueError("invalid attempt binding")
            return record
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, RecursionError):
            raise _cache_error() from None
        finally:
            if folder is not None:
                os.close(folder)

    @staticmethod
    def _matching_attempt(record, row, key):
        return (row["stage"] == row["role"] == "translate" and row["operation_hash"] == key
                and row["state"] in {"received", "completed"} and record["attempt"] == _attempt_evidence(row))

    def guard_uncommitted(self):
        """A source edit cannot make uncertain prior POSTs eligible for replay."""
        pending = [row for row in self._rows() if row["stage"] == "translate"
                   and row["state"] in {"sent", "unknown", "received"} and not row.get("retry_authorized", False)]
        if any(row["state"] != "received" for row in pending):
            raise RequestReplayBlocked("translate")
        for row in pending:
            key = row["operation_hash"]
            receipt = self._read(key)
            if receipt is None or not self._matching_attempt(receipt, row, key):
                raise RequestReplayBlocked("translate")
        if self.journal is not None:
            for row in pending:
                self.journal.mark_attempt_completed(row["attempt_id"])

    def _publish(self, key, record):
        temporary = None
        try:
            if self.path.parent.is_symlink() or self.path.is_symlink():
                raise ValueError("unsafe context receipt path")
            if not self.path.exists():
                self.path.mkdir(mode=0o700)
                root = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(root)
                finally:
                    os.close(root)
            fd, temporary = tempfile.mkstemp(prefix=".context-", dir=self.path)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle, ensure_ascii=False, sort_keys=True, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            if self.path.is_symlink():
                raise ValueError("unsafe context receipt path")
            os.link(temporary, self.path / f"{key}.json", follow_symlinks=False)
            os.unlink(temporary)
            temporary = None
            folder = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
        except (OSError, ValueError, TypeError):
            raise _cache_error() from None
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)

    def obtain(self, kind, inputs, request, check_inputs):
        check_inputs()
        identity = {"schema": 1, "rule": LAYERED_CONTEXT_VERSION, "kind": kind,
                    "provider": self.ctx.options.services.role_fingerprint("translate"),
                    "backend": f"{type(self.translator).__module__}.{type(self.translator).__qualname__}",
                    "inputs": inputs}
        key = _operation_hash(identity)
        prior = self._rows()
        cached = self._read(key)
        if cached is not None:
            if cached["identity"] != identity or (cached["attempt"] is not None and not any(
                    self._matching_attempt(cached, row, key) for row in prior)):
                raise _cache_error()
            if self.observer is not None and cached["attempt"] is None:
                raise _cache_error()
            return key, cached["output"], True

        known = {row["attempt_id"] for row in prior}
        with request_scope(self.ctx, _operation(identity), "translate"):
            result = _summary_payload(request(), kind)
        check_inputs()
        new = [row for row in self._rows() if row["attempt_id"] not in known]
        if (new and (len(new) != 1 or new[0]["state"] != "received" or new[0]["operation_hash"] != key
                     or new[0]["stage"] != "translate" or new[0]["role"] != "translate")) or (
                         self.observer is not None and not new):
            raise _cache_error()
        attempt = _attempt_evidence(new[0]) if new else None
        self._publish(key, {"identity": identity, "output": result, "output_hash": digest(result), "attempt": attempt})
        if attempt is not None and self.journal is not None:
            self.journal.mark_attempt_completed(attempt["attempt_id"])
        return key, result, False


def _merge_glossaries(leaf_results):
    candidates = defaultdict(list)
    for leaf in leaf_results:
        for term in leaf["terms"]:
            key = " ".join(_JOINER.sub(" ", term["en"]).split()).casefold()
            candidates[key].append(term)
    consistent = [matches for matches in candidates.values() if len({term["zh"] for term in matches}) == 1]
    # Ties retain source encounter order. Conflicts stay optional and omitted.
    consistent.sort(key=len, reverse=True)
    return [matches[0] for matches in consistent[:20]]


@dataclass(frozen=True)
class LocalContext:
    start_rows: tuple[int, ...]
    end_rows: tuple[int, ...]
    summaries: tuple[str, ...]
    # Retain chapter-specific meanings the global merge could not use.
    local_terms: tuple[tuple[tuple[str, str], ...], ...] = ()

    def for_batch(self, lo, hi):
        start = bisect_right(self.end_rows, lo)
        end = bisect_left(self.start_rows, hi)
        if end - start > 2:
            return [self.summaries[start], self.summaries[end - 1]]
        return list(self.summaries[start:end])

    def terms_for_cue(self, row, source, fixed):
        start = bisect_right(self.end_rows, row)
        end = bisect_left(self.start_rows, row + 1)
        if end - start != 1 or not self.local_terms:
            return []
        return [{"en": en, "zh": zh} for en, zh in self.local_terms[start]
                if source_key(en) not in fixed and term_in_text(en, source)][:3]


def summarize(ctx, segments, cache: ContextObjects, check_inputs):
    leaf_request = getattr(cache.translator, "summarize_context_chunk", None)
    merge_request = getattr(cache.translator, "merge_context_summaries", None)
    if not callable(leaf_request) or not callable(merge_request):
        raise StageError("CONTEXT_UNSUPPORTED", "当前翻译后端不支持全文分层摘要。", "translate")
    chunks, coverage = layered_context_input(segments)
    nodes = []
    cached_count = 0
    for chunk in chunks:
        key, result, reused = cache.obtain("leaf", {
            "start_anchor": list(chunk.start_anchor), "end_anchor": list(chunk.end_anchor),
            "text": digest(chunk.text),
        }, lambda: leaf_request(chunk.text), check_inputs)
        nodes.append((key, result))
        cached_count += reused

    leaves = [result for _, result in nodes]
    # Full candidate records stay in their hash-checked leaf receipts; the
    # translation document points to each receipt in source order.
    leaf_audits = [{"chunk_index": index, "object": key}
                   for index, (key, result) in enumerate(nodes) if "glossary_validation" in result]
    while len(nodes) > 1:
        combined = []
        for start in range(0, len(nodes), LAYERED_MERGE_FAN_IN):
            children = nodes[start:start + LAYERED_MERGE_FAN_IN]
            if len(children) == 1:
                combined.append(children[0])
                continue
            child_summaries = [result["summary"] for _, result in children]
            key, result, reused = cache.obtain("merge", {
                "children": [[key, digest(result["summary"])] for key, result in children],
            }, lambda: merge_request(child_summaries), check_inputs)
            combined.append((key, result))
            cached_count += reused
        nodes = combined

    ctx.emit({"type": "log", "level": "info",
              "message": f"分层摘要：{coverage['chunk_count']} 个原文块，{coverage['merge_count']} 次合并，"
                         f"复用 {cached_count} 个摘要结果。"})
    terms = {"summary": nodes[0][1]["summary"], "terms": _merge_glossaries(leaves),
             "glossary_origin": "automatic", "context_coverage": coverage}
    if leaf_audits:
        terms["leaf_glossary_audits"] = leaf_audits
    shared = {source_key(term["en"]) for term in terms["terms"]}
    local_terms = tuple(tuple((term["en"], term["zh"]) for term in leaf["terms"]
                              if source_key(term["en"]) not in shared) for leaf in leaves)
    return (terms,
            LocalContext(tuple(chunk.start_row for chunk in chunks), tuple(chunk.end_row for chunk in chunks),
                         tuple(result["summary"] for result in leaves), local_terms))
