"""Select and remember the on-device text model for one alignment generation."""
from __future__ import annotations

from copy import copy
from dataclasses import replace
import re

from yt2zh import review
from yt2zh.errors import StageError
from yt2zh.generation_identity import generation_fingerprint
from yt2zh.runtime import SmallerModelFits, compact_rewrite_admission, stage_model_bindings


def acquire(ctx, acquire_lease, preferred_gb, models, bindings):
    alternative = compact_rewrite_admission(ctx.options, preferred_gb)
    if alternative is None:
        return acquire_lease(preferred_gb, models, bindings)
    # A resumed window must retain its model, request identity and cache key.
    # Route selection is local scheduling state. It never edits saved options.
    path = review._safe_relative(ctx.job_dir, "06_rewrite_route.json")
    generation = generation_fingerprint(ctx.job_dir, "align", ctx.options)
    saved = review.read_json(path) if path.exists() else {}
    if path.exists() and (set(saved) != {"role", "generation"}
                          or not isinstance(saved["generation"], str)
                          or not re.fullmatch(r"[0-9a-f]{64}", saved["generation"])
                          or saved["role"] not in ("rewrite", "translate")):
        raise StageError("ALIGN_FAILED", "已保存的本机缩译模型记录无效", "align")
    role = saved.get("role") if generation and saved.get("generation") == generation else None
    if role != "translate":
        try:
            reservation = {} if role == "rewrite" else {"alternative_memory_gb": alternative[0]}
            lease = acquire_lease(preferred_gb, models, bindings, **reservation)
            role = "rewrite"
        except SmallerModelFits:
            role = "translate"
    if role == "translate":
        compact_gb, compact_models = alternative
        actual_bindings = stage_model_bindings("align", ctx.options, roles=("translate", "tts"))
        lease = acquire_lease(compact_gb, compact_models, actual_bindings)
    try:
        if role == "translate":
            # Copy the already configured and observed client. Keep the worker's
            # model role for weight validation; journal this operation as rewrite.
            rewriter = copy(ctx.backends.translator)
            rewriter.client = copy(rewriter.client)
            rewriter.client.request_role = "rewrite"
            rewriter.rewrite_model = rewriter.model
            translation = review.read_json(review._safe_relative(ctx.job_dir, "04_translation.json"))
            rewriter.compact_reviewed_text = review.number(translation) != 1 or not translation.get("_review")
            ctx.backends = replace(ctx.backends, rewriter=rewriter)
            ctx.emit({"type": "log", "level": "info", "stage": "align",
                      "message": f"内存受限，使用本机主译模型 {rewriter.model} 自动缩译；"
                                 f"准入 {compact_gb:.1f} GiB，专用改写预计 {preferred_gb:.1f} GiB。"})
        if generation and saved != {"generation": generation, "role": role}:
            review.atomic_json(path, {"generation": generation, "role": role})
        return lease
    except BaseException:
        lease.release()
        raise
