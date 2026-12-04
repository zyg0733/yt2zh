"""阶段 4：translate — 术语库 + 上下文窗口 + 句数对齐校验（ARCHITECTURE §5）。

流程：单次或分层摘要与术语库 → 分批翻译（每批 ≤ BATCH_SIZE 句，
结合全文、所在分块和前后各 CONTEXT 句上下文，通过 terms["context"] 传给后端）→
句数对齐校验（不一致则逐句降级重试，仍失败则抛 TRANSLATE_FAILED）。

产物：04_translation.json（TranslationArtifact，含 terms 与 text_zh）。
"""

from __future__ import annotations

from yt2zh.review import ReviewError, new_translation
from yt2zh.generation_identity import generation_fingerprint
from yt2zh.errors import JobCanceledError, StageError, TranslationResponseMismatch
from yt2zh.request_state import propagate_unknown, request_scope
from yt2zh.schemas import Segment, StageResult, TranslationArtifact
from yt2zh.context_coverage import requires_layered_context, verified_context_coverage
from yt2zh.layered_context import ContextObjects, LocalContext, summarize
from yt2zh.translation_glossary import apply_manual_glossary, for_batch, source_key
from yt2zh.contextual_terminology import canonical_spelling, conflicts, cue_senses

BATCH_SIZE = 10
CONTEXT = 2


def _check_canceled(ctx) -> None:
    if ctx.is_canceled():
        raise JobCanceledError()


def _validate_translations(result: list[Segment], source: list[Segment]) -> list[Segment]:
    if len(result) != len(source):
        raise ValueError(f"句数不对齐：输入 {len(source)} 句，输出 {len(result)} 句")
    validated = []
    for translated, original in zip(result, source):
        if not isinstance(translated, Segment) or any(
            getattr(translated, key) != getattr(original, key)
            for key in ("id", "start", "end", "text")
        ):
            raise ValueError(f"第 {original.id} 句的编号、时间或原文被翻译后端改变")
        if not isinstance(translated.text_zh, str) or not translated.text_zh.strip():
            raise ValueError(f"第 {original.id} 句译文为空")
        # A translation backend owns text_zh only; retain the source lineage.
        segment = original.model_copy(deep=True)
        segment.text_zh = translated.text_zh.strip()
        validated.append(segment)
    return validated


def _context_terms(terms: dict, segments: list[Segment], lo: int, hi: int,
                   local: LocalContext | None = None) -> dict:
    """在 terms 中注入前后 CONTEXT 句上下文（契约允许 dict 自由扩展）。"""
    ctx = for_batch(terms, [segment.text for segment in segments[lo:hi]])
    ctx["context"] = {
        "prev": [s.text for s in segments[max(0, lo - CONTEXT) : lo]],
        "next": [s.text for s in segments[hi : hi + CONTEXT]],
    }
    if local is not None:
        ctx["context"]["local_summaries"] = local.for_batch(lo, hi)
    fixed = ctx.get("manual_terms", ctx.get("terms", []) if ctx.get("glossary_origin") == "manual" else [])
    topic = [entry["en"] for entry in terms.get("terms", [])
             if isinstance(entry, dict) and isinstance(entry.get("en"), str)]
    senses = {}
    local_terms = {}
    fixed_keys = {source_key(term["en"]) for term in fixed}
    for index in range(lo, hi):
        neighbors = segments[max(0, index - CONTEXT):index] + segments[index + 1:index + 1 + CONTEXT]
        cue = segments[index]
        advice = cue_senses(cue.text, [row.text for row in neighbors], fixed, topic)
        if advice:
            senses[str(cue.id)] = advice
        elif local is not None and (candidates := local.terms_for_cue(index, cue.text, fixed_keys)):
            local_terms[str(cue.id)] = candidates
    if senses:
        ctx["cue_senses"] = senses
    if local_terms:
        ctx["cue_term_candidates"] = local_terms
    return ctx


def translate_segments(
    ctx, segments: list[Segment], terms: dict, max_chars: int, *, check_inputs=None,
    local: LocalContext | None = None,
) -> list[Segment]:
    """分批翻译 + 句数对齐校验（独立函数便于单测）。"""
    translator = ctx.backends.translator
    from yt2zh.translation_responses import TranslationResponses
    from yt2zh.translation_fidelity import fidelity_issues
    responses = (TranslationResponses(ctx)
                 if getattr(translator, 'supports_fidelity_correction', False)
                 and getattr(ctx, 'requests', None) is not None else None)
    check = check_inputs or (lambda: _check_canceled(ctx))
    out: list[Segment] = []
    n = len(segments)
    for lo in range(0, n, BATCH_SIZE):
        _check_canceled(ctx)
        if check_inputs is not None: check_inputs()
        hi = min(n, lo + BATCH_SIZE)
        batch = segments[lo:hi]
        batch_terms = _context_terms(terms, segments, lo, hi, local)
        response_received = False
        try:
            if responses is not None:
                result, _ = responses.obtain('batch',
                    dict(segments=[s.model_dump(mode='json') for s in batch], terms=batch_terms, max_chars=max_chars),
                    lambda: translator.translate([s.model_copy(deep=True) for s in batch], batch_terms, max_chars),
                    lambda value: _validate_translations(value, batch), check)
            else:
                with request_scope(ctx, f"batch:{lo}", "translate"):
                    result = translator.translate([seg.model_copy(deep=True) for seg in batch], batch_terms, max_chars)
            response_received = True
            _check_canceled(ctx)
            if check_inputs is not None: check_inputs()
            result = _validate_translations(result, batch)
        except JobCanceledError:
            raise
        except Exception as e:
            propagate_unknown(e, "translate")
            if isinstance(e, StageError) and e.code == "TRANSLATION_INPUT_CHANGED": raise
            _check_canceled(ctx)
            if check_inputs is not None: check_inputs()
            if not response_received and not isinstance(e, TranslationResponseMismatch):
                raise StageError("TRANSLATE_FAILED", "翻译请求失败；未自动重复提交", "translate") from e
            ctx.emit(
                {
                    "type": "log",
                    "level": "warn",
                    "message": f"批次 [{lo}:{hi}] 翻译结果校验失败（{e}），正在逐句降级校正；"
                               f"最多新增 {len(batch)} 个独立请求，每句最多一次，不重发原批次。",
                }
            )
            result = []
            for position, seg in enumerate(batch, start=lo):
                _check_canceled(ctx)
                if check_inputs is not None: check_inputs()
                single_terms = _context_terms(
                    terms, segments, position, position + 1, local
                )
                try:
                    with request_scope(ctx, f"correction:{position}", "translate"):
                        one = translator.translate([seg.model_copy(deep=True)], single_terms, max_chars)
                    _check_canceled(ctx)
                    if check_inputs is not None: check_inputs()
                    one = _validate_translations(one, [seg])
                    result.append(one[0])
                except JobCanceledError:
                    raise
                except Exception as e2:
                    propagate_unknown(e2, "translate")
                    if isinstance(e2, StageError) and e2.code == "TRANSLATION_INPUT_CHANGED": raise
                    _check_canceled(ctx)
                    if check_inputs is not None: check_inputs()
                    raise StageError(
                        "TRANSLATE_FAILED",
                        f"第 {seg.id} 句翻译失败：{e2}",
                        "translate",
                    ) from e2
        # Apply casing/spacing to machine output after the immutable response
        # cache has recorded it. User-edited subtitles never take this path.
        scoped = batch_terms.get("cue_senses", {})
        for draft in result:
            draft.text_zh = canonical_spelling(scoped.get(str(draft.id), []), draft.text_zh)
        if responses is not None:
            for position, (source, draft) in enumerate(zip(batch, result, strict=True), start=lo):
                fixed_terms = terms.get('manual_terms', terms.get('terms', []) if terms.get('glossary_origin') == 'manual' else [])
                differences = fidelity_issues(source.text, draft.text_zh or '', fixed_terms)
                senses = scoped.get(str(source.id), [])
                differences.extend(conflicts(senses, draft.text_zh or ""))
                if not differences:
                    continue
                single_terms = _context_terms(terms, segments, position, position + 1, local)
                try:
                    corrected, receipt = responses.obtain('fidelity',
                        dict(source=source.model_dump(mode='json'), draft=draft.model_dump(mode='json'),
                             differences=differences, terms=single_terms, max_chars=max_chars),
                        lambda: translator.correct_fidelity(source, single_terms, max_chars),
                        lambda value: _validate_translations(value, [source]), check)
                except Exception as error:
                    propagate_unknown(error, 'translate')
                    raise
                corrected_zh = canonical_spelling(senses, corrected[0].text_zh or '')
                accepted = not (fidelity_issues(source.text, corrected_zh, fixed_terms)
                                or conflicts(senses, corrected_zh))
                if accepted:
                    corrected[0].text_zh = corrected_zh
                    result[position - lo] = corrected[0]
                ctx.emit({'type': 'log', 'level': 'info' if accepted else 'warn',
                          'message': f'第{source.id}句初译差异：' + '；'.join(differences) +
                                     ('；已采用一次独立逐句纠正。' if accepted else '；一次纠正仍有差异，保留原稿待校对。') +
                                     f' 响应记录{receipt[:12]}'})
        out.extend(result)
        ctx.emit(
            {
                "type": "progress",
                "stage": "translate",
                "done": len(out),
                "total": n,
                "message": f"seg_{out[-1].id:04d}",
            }
        )
    return out


def run(ctx) -> StageResult:
    _check_canceled(ctx)
    transcript_path = ctx.job_dir / "03_transcript.json"
    if not transcript_path.exists():
        raise StageError("TRANSLATE_FAILED", "缺少 03_transcript.json", "translate")
    if getattr(ctx, 'requests', None) is not None:
        from yt2zh.translation_responses import TranslationResponses
        TranslationResponses(ctx).complete_durable()
    context_objects = ContextObjects(ctx)
    context_objects.guard_uncommitted()
    from yt2zh.source_review import current_source_identity, load_effective_transcript
    generation = generation_fingerprint(ctx.job_dir, "translate", ctx.options)
    source_identity = current_source_identity(ctx.job_dir)
    transcript = load_effective_transcript(ctx.job_dir)

    def check_inputs():
        _check_canceled(ctx)
        try:
            unchanged = (current_source_identity(ctx.job_dir) == source_identity
                         and generation_fingerprint(ctx.job_dir, "translate", ctx.options) == generation)
        except (OSError, ValueError, StageError, ReviewError) as error:
            raise StageError("TRANSLATION_INPUT_CHANGED", "原文校订或生成配置在翻译期间发生变化，未发布译文", "translate") from error
        if not unchanged:
            raise StageError("TRANSLATION_INPUT_CHANGED", "原文校订或生成配置在翻译期间发生变化，未发布译文", "translate")

    check_inputs()

    translator = ctx.backends.translator
    ctx.emit({"type": "log", "level": "info", "message": "生成上下文摘要与术语库…"})
    check_inputs()
    local = None
    try:
        if requires_layered_context(transcript.segments):
            terms, local = summarize(ctx, transcript.segments, context_objects, check_inputs)
        else:
            with request_scope(ctx, "terms", "translate"):
                terms = translator.summarize_terms([segment.model_copy(deep=True) for segment in transcript.segments])
    except Exception as error:
        propagate_unknown(error, "translate")
        raise
    check_inputs()
    terms = apply_manual_glossary(terms, getattr(ctx.options, "manual_glossary", None))
    summary = str(terms.get("summary", ""))
    coverage = verified_context_coverage(terms, transcript.segments)
    if coverage is not None:
        partial = coverage["supplied_characters"] < coverage["total_characters"]
        ctx.emit({"type": "log", "level": "warn" if partial else "info",
                  "message": f"摘要输入覆盖 {coverage['supplied_characters']}/{coverage['total_characters']} 字符，"
                             f"完整包含 {coverage['complete_segments']}/{coverage['total_segments']} 个原文段；"
                             + ("摘要只依据前缀，不代表全文。逐批翻译仍处理全部句段。" if partial
                                else "摘要输入覆盖全部原文；不代表摘要或译文准确性已认证。")})
    validation = terms.get("glossary_validation")
    if isinstance(validation, dict) and validation.get("origin") == "automatic":
        omitted = sum(item.get("action") == "omitted" for item in validation.get("adjustments", []))
        ctx.emit({
            "type": "log", "level": "warn",
            "message": f"自动术语校验：{validation['candidate_count']} 条候选保留 {validation['accepted_count']} 条，"
                       f"未采用 {omitted} 条；原词规范和筛选原因随翻译结果保存，未追加模型请求。",
        })

    segments = translate_segments(
        ctx, transcript.segments, terms, ctx.options.translation_max_chars, check_inputs=check_inputs,
        local=local,
    )
    artifact = TranslationArtifact(terms=terms, summary=summary, segments=segments)
    out_path = ctx.job_dir / "04_translation.json"
    check_inputs()
    new_translation(out_path, artifact.model_dump(), generation, source_revision=source_identity)
    return StageResult(
        artifacts=["04_translation.json"], summary=f"翻译完成：{len(segments)} 句"
    )
