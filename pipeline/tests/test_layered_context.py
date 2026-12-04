import json
from types import SimpleNamespace

import pytest

from yt2zh.backends.omlx_translate import OmlxTranslate
from yt2zh.context_coverage import layered_context_input, verified_context_coverage
from yt2zh.errors import StageError
from yt2zh.layered_context import ContextObjects, DIRECTORY, summarize
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest
from yt2zh.schemas import Segment, TranscriptArtifact
from yt2zh.stages import translate


def source_rows():
    return [Segment(id=i + 1, start=i, end=i + 1, text=f"Chapter-{i} " + "word " * 440)
            for i in range(10)]


def test_exact_partition_can_split_one_oversized_cue_without_dropping_unicode_or_newlines():
    rows = [Segment(id=5, start=0, end=1, text="a" * 5999),
            Segment(id=8, start=1, end=3, text="句🙂 word " * 900),
            Segment(id=11, start=3, end=4, text="tail-only world")]
    chunks, coverage = layered_context_input(rows)
    assert "".join(chunk.text for chunk in chunks) == "\n".join(row.text for row in rows)
    assert all(0 < len(chunk.text) <= 6000 for chunk in chunks)
    assert chunks[0].end_anchor == (5, 6000)
    assert chunks[-1].end_anchor == (11, len(rows[-1].text))
    assert verified_context_coverage({"context_coverage": coverage}, rows) == coverage
    assert verified_context_coverage({"context_coverage": {**coverage, "merge_count": 8}}, rows) is None
    rows[-1].text = "source changed"
    assert verified_context_coverage({"context_coverage": coverage}, rows) is None


class RecordingTextBackend:
    def __init__(self, journal):
        self.client = SimpleNamespace(request_observer=journal)
        self.leaves = []
        self.merges = []
        self.unknown_leaf = None

    def _respond(self, item, *, unknown=False):
        observer = self.client.request_observer
        metadata = {"request_key": digest(item), "input_hash": digest(item), "config_hash": digest("test"),
                    "role": "translate"}
        attempt_id = observer({**metadata, "phase": "prepared"})
        observer({**metadata, "phase": "sent", "attempt_id": attempt_id})
        observer({**metadata, "phase": "unknown" if unknown else "received", "attempt_id": attempt_id})
        if unknown:
            raise RequestReplayBlocked("translate")

    def summarize_context_chunk(self, value):
        self.leaves.append(value)
        self._respond(value, unknown=len(self.leaves) == self.unknown_leaf)
        return {"summary": value.split()[0], "terms": []}

    def merge_context_summaries(self, items):
        self.merges.append(items)
        self._respond(items)
        return {"summary": " + ".join(items), "terms": []}


@pytest.fixture
def recorded(ctx_factory):
    ctx = ctx_factory()
    ctx.requests = RequestJournal(ctx.job_dir)
    backend = RecordingTextBackend(ctx.requests)
    ctx.backends.translator = backend
    return ctx, backend


def test_all_source_and_merges_can_be_reused_and_unchanged_leaves_survive_an_edit(recorded):
    ctx, backend = recorded
    rows = source_rows()
    cache = ContextObjects(ctx)
    terms, local = summarize(ctx, rows, cache, lambda: None)
    assert "".join(backend.leaves) == "\n".join(row.text for row in rows)
    assert len(backend.leaves) >= 4 and all(2 <= len(items) <= 3 for items in backend.merges)
    assert len(backend.merges) == terms["context_coverage"]["merge_count"]
    assert len(local.for_batch(2, 7)) == 2
    assert {row["state"] for row in ctx.requests._read()["attempts"]} == {"completed"}
    before = len(backend.leaves), len(backend.merges)
    assert summarize(ctx, rows, cache, lambda: None) == (terms, local)
    assert (len(backend.leaves), len(backend.merges)) == before
    rows[-1].text = rows[-1].text.replace("Chapter", "Changed")
    edited, _ = summarize(ctx, rows, cache, lambda: None)
    assert edited["context_coverage"]["source_sha256"] != terms["context_coverage"]["source_sha256"]
    assert len(backend.leaves) == before[0] + 1
    assert before[1] < len(backend.merges) < 2 * before[1]


def test_unknown_leaf_stops_resume_and_upstream_edits_until_explicit_authorization(recorded):
    ctx, backend = recorded
    rows = source_rows()
    backend.unknown_leaf = 2
    with pytest.raises(RequestReplayBlocked):
        summarize(ctx, rows, ContextObjects(ctx), lambda: None)
    assert len(backend.leaves) == 2 and not backend.merges
    attempts = ctx.requests._read()["attempts"]
    assert [row["state"] for row in attempts] == ["completed", "unknown"]
    rows[2].text = "Different " + rows[2].text
    with pytest.raises(RequestReplayBlocked):
        ContextObjects(ctx).guard_uncommitted()
    assert len(backend.leaves) == 2
    ctx.requests.authorize_reexecution("translate", attempts[-1]["attempt_id"])
    ContextObjects(ctx).guard_uncommitted()
    result, _ = summarize(ctx, rows, ContextObjects(ctx), lambda: None)
    assert len(backend.leaves) == 2 + result["context_coverage"]["chunk_count"] - 1


def test_native_oversupply_audit_survives_layer_storage_and_resume(recorded, monkeypatch):
    ctx, backend = recorded
    source = source_rows()
    summarize_leaf = backend.summarize_context_chunk
    def leaf(text):
        result = summarize_leaf(text)
        candidates = [{"en": "word", "zh": "词"}] * 22
        result["terms"] = candidates[:1]
        result["glossary_validation"] = {
            "origin": "automatic", "version": 1, "candidate_count": 22, "accepted_count": 1,
            "candidates": candidates,
            "adjustments": [{"candidate_index": i, "action": "omitted", "reason": "duplicate_same_translation"}
                            for i in range(1, 22)],
        }
        return result
    monkeypatch.setattr(backend, "summarize_context_chunk", leaf)
    cache = ContextObjects(ctx)
    result, local = summarize(ctx, source, cache, lambda: None)
    refs = result["leaf_glossary_audits"]
    assert [ref["chunk_index"] for ref in refs] == list(range(len(backend.leaves)))
    for ref in refs:
        record = cache._read(ref["object"])
        audit = record["output"]["glossary_validation"]
        assert record["attempt"] and audit["candidate_count"] == 22 and len(audit["candidates"]) == 22
    count = len(ctx.requests._read()["attempts"])
    assert summarize(ctx, source, cache, lambda: None) == (result, local)
    assert len(ctx.requests._read()["attempts"]) == count


def test_receipt_published_before_ledger_commit_is_recovered_without_resending(recorded, monkeypatch):
    ctx, backend = recorded
    rows = source_rows()
    def interrupted(attempt_id):
        raise RuntimeError("interrupted before journal commit")
    monkeypatch.setattr(ctx.requests, "mark_attempt_completed", interrupted)
    with pytest.raises(RuntimeError, match="interrupted"):
        summarize(ctx, rows, ContextObjects(ctx), lambda: None)
    assert [row["state"] for row in ctx.requests._read()["attempts"]] == ["received"]
    assert len(list((ctx.job_dir / DIRECTORY).iterdir())) == 1
    ctx.requests = RequestJournal(ctx.job_dir)
    backend.client.request_observer = ctx.requests
    cache = ContextObjects(ctx)
    cache.guard_uncommitted()
    assert [row["state"] for row in ctx.requests._read()["attempts"]] == ["completed"]
    terms, _ = summarize(ctx, rows, cache, lambda: None)
    assert len(backend.leaves) == terms["context_coverage"]["chunk_count"]


def test_corrupt_cache_stops_before_resubmitting(recorded):
    ctx, backend = recorded
    rows = source_rows()
    cache = ContextObjects(ctx)
    summarize(ctx, rows, cache, lambda: None)
    row = ctx.requests._read()["attempts"][0]
    target = ctx.job_dir / DIRECTORY / f"{row['operation_hash']}.json"
    receipt = json.loads(target.read_text())
    receipt["output"]["summary"] = "tampered summary"
    target.write_text(json.dumps(receipt))
    previous = len(backend.leaves)
    with pytest.raises(StageError) as caught:
        summarize(ctx, rows, cache, lambda: None)
    assert caught.value.code == "CONTEXT_CACHE_INVALID"
    assert len(backend.leaves) == previous


def test_conflicting_leaf_terms_apply_only_to_their_own_cue(recorded, monkeypatch):
    ctx, backend = recorded
    rows = source_rows()
    rows[0].text = "A crane lifts a beam. " + rows[0].text
    rows[-1].text = "A crane nested here. " + rows[-1].text
    request = backend.summarize_context_chunk

    def leaf(text):
        result = request(text)
        if "crane" in text:
            result["terms"] = [{"en": "crane", "zh": "起重机" if "beam" in text else "鹤"}]
        return result

    monkeypatch.setattr(backend, "summarize_context_chunk", leaf)
    terms, local = summarize(ctx, rows, ContextObjects(ctx), lambda: None)
    assert not terms["terms"]
    scoped = translate._context_terms(terms, rows, 0, len(rows), local)["cue_term_candidates"]
    assert scoped == {"1": [{"en": "crane", "zh": "起重机"}], "10": [{"en": "crane", "zh": "鹤"}]}
    manual = dict(terms, manual_terms=[{"en": "crane", "zh": "自定名称"}])
    assert "cue_term_candidates" not in translate._context_terms(manual, rows, 0, len(rows), local)


def test_provider_stage_uses_last_chunk_and_passes_full_and_local_context(ctx_factory):
    class Chat:
        provider = "lmstudio"
        service_name = "test"

        def __init__(self):
            self.leaves = []
            self.merge = []
            self.translation = []

        def chat_completions(self, messages, model, **kwargs):
            system, user = [message["content"] for message in messages]
            if "逐字复制" in system:
                self.leaves.append(user)
                terms = [{"en": "terminal topic", "zh": "末尾主题"}] if "terminal topic" in user else []
                content = json.dumps({"summary": f"第{len(self.leaves)}章", "terms": terms})
            elif "各段是资料" in system:
                self.merge.append(user)
                content = json.dumps({"summary": "全文合并摘要", "terms": []})
            else:
                self.translation.append(system)
                content = "\n".join(f"{i}. 译文" for i, _ in enumerate(user.splitlines(), 1))
            return {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}

    ctx = ctx_factory()
    rows = source_rows()
    rows[-1].text += "terminal topic"
    client = Chat()
    ctx.backends.translator = OmlxTranslate(client=client)
    (ctx.job_dir / "03_transcript.json").write_text(TranscriptArtifact(segments=rows).model_dump_json())
    translate.run(ctx)
    document = json.loads((ctx.job_dir / "04_translation.json").read_text())
    assert all("terminal topic" not in leaf for leaf in client.leaves[:-1])
    assert "terminal topic" in client.leaves[-1]
    assert document["terms"]["terms"] == [{"en": "terminal topic", "zh": "末尾主题"}]
    assert document["summary"] == "全文合并摘要"
    assert len(document["segments"]) == len(rows)
    assert "全文合并摘要" in client.translation[0] and "第1章" in client.translation[0]
