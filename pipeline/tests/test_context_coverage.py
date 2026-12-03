"""Summary-input coverage is exact provenance, never invented full coverage."""
import json

import pytest

from yt2zh.context_coverage import context_input, verified_context_coverage
from yt2zh.schemas import Segment, TranscriptArtifact
from yt2zh.backends.omlx_translate import OmlxTranslate
from yt2zh.stages import translate
from yt2zh import review


def rows():
    return [Segment(id=7, start=0, end=2, text="Alpha"),
            Segment(id=12, start=2, end=4, text="世界🙂尾部")]


@pytest.mark.parametrize("limit,expected,complete,partial", [
    (100, "Alpha\n世界🙂尾部", 2, None),
    (5, "Alpha", 1, None),
    (6, "Alpha\n", 1, None),
    (8, "Alpha\n世界", 1, 12),
    (1, "A", 0, 7),
])
def test_exact_prefix_including_newline_unicode_and_noncontiguous_ids(limit, expected, complete, partial):
    source, metadata = context_input(rows(), limit)
    assert source == expected
    assert metadata["complete_segments"] == complete
    assert metadata["partial_segment_id"] == partial
    assert metadata["total_characters"] == len("Alpha\n世界🙂尾部")
    assert metadata["supplied_characters"] == len(expected)
    assert verified_context_coverage({"context_coverage": metadata}, rows()) == metadata


@pytest.mark.parametrize("limit", [True, False, 0, -1, "10", 1.5])
def test_invalid_limits_rejected(limit):
    with pytest.raises(ValueError):
        context_input(rows(), limit)


@pytest.mark.parametrize("field,value", [
    ("total_characters", 999), ("supplied_characters", 99), ("schema_version", True),
    ("partial_segment_id", 9), ("source_sha256", "a" * 64),
    ("complete_segments", True), ("input_sha256", "b" * 64),
])
def test_untrusted_metadata_never_claims_coverage(field, value):
    _, metadata = context_input(rows(), 8)
    metadata[field] = value
    assert verified_context_coverage({"context_coverage": metadata}, rows()) is None


def test_source_edits_missing_and_extra_metadata_fail_closed():
    _, metadata = context_input(rows(), 8)
    changed = rows()
    changed[1].text = "different suffix"
    assert verified_context_coverage({"context_coverage": metadata}, changed) is None
    assert verified_context_coverage({}, rows()) is None
    metadata["asserted_full"] = True
    assert verified_context_coverage({"context_coverage": metadata}, rows()) is None


def test_summary_wire_is_bounded_and_coverage_is_not_model_supplied():
    class Client:
        provider = "lmstudio"
        service_name = "Synthetic local protocol"
        def chat_completions(self, messages, model, **kwargs):
            self.messages = messages
            return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"summary": "摘要", "terms": []})}}]}
    source = [Segment(id=1, start=0, end=3, text="a" * 11999), Segment(id=2, start=3, end=8, text="TAIL_NUMBER_100")]
    client = Client()
    backend = OmlxTranslate(client=client)
    terms = backend.summarize_terms(source)
    assert len(client.messages[-1]["content"]) == 12000
    assert "TAIL_NUMBER_100" not in client.messages[-1]["content"]
    assert terms["context_coverage"]["complete_segments"] == 1
    assert terms["context_coverage"]["total_segments"] == 2
    assert verified_context_coverage(terms, source) is not None


def test_review_exposes_only_source_verified_coverage_and_does_not_change_revision(tmp_path):
    segments = [row.model_copy(update={"text_zh": "译文"}).model_dump() for row in rows()]
    _, coverage = context_input(segments, 8)
    document = {"summary": "摘要", "terms": {"context_coverage": coverage}, "segments": segments}
    review.new_translation(tmp_path / "04_translation.json", document)
    before = (tmp_path / "04_translation.json").read_bytes()
    result = review.get_review(tmp_path)
    assert result["context_coverage"] == coverage
    assert (tmp_path / "04_translation.json").read_bytes() == before
    document["terms"]["context_coverage"]["supplied_characters"] = 99
    review.new_translation(tmp_path / "04_translation.json", document)
    assert review.get_review(tmp_path)["context_coverage"] is None


def test_partial_coverage_warns_but_all_segments_are_translated(ctx_factory):
    ctx = ctx_factory()
    segments = rows()
    artifact = TranscriptArtifact(segments=segments)
    (ctx.job_dir / "03_transcript.json").write_text(artifact.model_dump_json())
    original = ctx.backends.translator.summarize_terms
    def summarize(value):
        result = original(value)
        result["context_coverage"] = context_input(value, 8)[1]
        return result
    ctx.backends.translator.summarize_terms = summarize
    translate.run(ctx)
    document = review.load_document(ctx.job_dir)
    assert len(document["segments"]) == 2
    assert all(segment["text_zh"] for segment in document["segments"])
    assert any(event.get("level") == "warn" and "8/" in event.get("message", "")
               and "不代表全文" in event.get("message", "") for event in ctx_factory.events)
