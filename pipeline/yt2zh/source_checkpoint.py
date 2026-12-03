"""Pure source-consent snapshot. Queries never recover or execute a task."""
from pathlib import Path

from yt2zh import review
from yt2zh.generation_identity import generation_fingerprint
from yt2zh.schemas import JobOptions, SourceReviewCheckpoint
from yt2zh.source_review import get_source_review


def checkpoint(job_dir: Path, record: dict) -> dict:
    raw = record.get("options")
    if not isinstance(raw, dict) or raw.get("config_version") != 2 or "services" not in raw:
        raise review.ReviewError("CONFIG_VERSION_UNSUPPORTED", "需要当前版本任务配置，不能为查询迁移旧任务", 422)
    options = JobOptions.model_validate(raw)
    result = {"schema_version": 1, "kind": "source", "state": record.get("state"),
              "enabled": options.review_before_translate, "available": False,
              "token": None, "source_revision": None, "source_revision_number": None,
              "glossary_token": None, "approved": False, "can_continue": False}
    if not options.review_before_translate or not review.stage_current(job_dir, "transcribe", options):
        return result
    source = get_source_review(job_dir, record.get("state"))
    # The glossary editor's CAS token includes state and downstream text. It
    # cannot be consent identity: queued/running/translation would change it.
    glossary_token = review.digest({"version": 1, "job_id": record["job_id"],
                                    "entries": [term.model_dump() for term in (options.manual_glossary or [])]})
    token = review.digest({"version": 1, "kind": "source", "job_id": record["job_id"],
                           "source_revision": source["revision"], "glossary_token": glossary_token,
                           "translation_generation": generation_fingerprint(job_dir, "translate", options)})
    if get_source_review(job_dir, record.get("state"))["revision"] != source["revision"]:
        raise review.ReviewError("SOURCE_REVIEW_CONFLICT", "原文读取期间已变化，请刷新后确认")
    saved = record.get("source_review_checkpoint")
    consent = SourceReviewCheckpoint.model_validate(saved) if saved is not None else None
    result.update(available=True, token=token, source_revision=source["revision"],
                  source_revision_number=source["revision_number"], glossary_token=glossary_token,
                  approved=bool(consent and consent.approved and consent.token == token),
                  can_continue=record.get("state") == "awaiting_review"
                  and record.get("review_checkpoint_kind") == "source")
    return result


def pending(report: dict, *, approved=False) -> SourceReviewCheckpoint:
    return SourceReviewCheckpoint(token=report["token"], source_revision=report["source_revision"],
                                  source_revision_number=report["source_revision_number"],
                                  glossary_token=report["glossary_token"], approved=approved)
