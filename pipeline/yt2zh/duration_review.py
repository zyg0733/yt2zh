"""Read-only saved-sentence timing estimates and explicit pre-dubbing suggestions."""
from __future__ import annotations

import math

from yt2zh import quality, review
from yt2zh.backends.base import AuditedDurationText, estimate_zh_syllables
from yt2zh.duration_constraints import candidate_issues
from yt2zh.generation_identity import generation_fingerprint, saved_options
from yt2zh.request_state import RequestReplayBlocked, digest, propagate_unknown, request_scope
from yt2zh.stages.align import RUBBERBAND_MAX
from yt2zh.translation_glossary import term_in_text

SCHEMA = 1
CANDIDATE_POLICY_VERSION = 12
DIRECTORY = '04_duration_candidates'
# The 12 original, unedited Qwen3-TTS clips in the Nov 18 paired-SRT failure gave
# a median pairwise slope of .14813 s/unit and a median residual of .98555 s.
# Rounded defaults are advisory across voices; measured complete clips take priority.
START_SECONDS = 1.0
SECONDS_PER_UNIT = 0.15
MAX_SELECTED = 20


def assessment(segment, text, measured=None):
    available = float(segment['end']) - float(segment['start'])
    units = estimate_zh_syllables(text) if isinstance(text, str) and len(text) <= 20000 and '\0' not in text else 0
    seconds = measured if measured is not None else (START_SECONDS + units * SECONDS_PER_UNIT if units else None)
    if seconds is None:
        risk, advice = 'unavailable', '缺少可估算的发音文本，请核对保存的中文。'
    elif seconds > available * RUBBERBAND_MAX:
        risk, advice = 'over', '原句窗可能放不下完整配音。先删赘词，保留姓名、术语、数字和否定。关键信息仍放不下时，请保留原意，暂缓配音并核对原字幕时间。'
    elif seconds > available * .8:
        risk, advice = 'tight', '配音余量较小，可能需要加速。核对停顿和专名读法，合成后试听整句。'
    else:
        risk, advice = 'low', '当前句窗有余量，合成后核对实际语速和停顿。'
    if available < 1.1 and seconds is not None:
        advice += ' 极短句窗受起音和收尾影响，缩成单字也可能超时。'
    return dict(schema=SCHEMA, available_seconds=round(available, 3),
                estimated_seconds=round(seconds, 3) if seconds is not None else None,
                basis='measured' if measured is not None else 'estimated', risk=risk, suggestion=advice)


def _measured(job_dir, document, options):
    # The synthesis receipt covers the exact 04 revision, generation options, PCM files and
    # cache manifest. 06 alignment may contain truncated, resampled or rewritten narration.
    if not review.stage_current(job_dir, 'synthesize', options):
        return {}
    try:
        produced = review.read_json(review._safe_relative(job_dir, '05_synthesis.json'))['segments']
        manifest = review.read_json(review._safe_relative(job_dir, '05_synthesis_cache.json'))
        generation = generation_fingerprint(job_dir, 'synthesize', options)
        if not generation or manifest['generation'] != generation:
            return {}
        durations = {}
        for original, synth, entry in zip(document['segments'], produced, manifest['segments'], strict=True):
            path = f"05_audio/seg_{original['id']:04d}.wav"
            seconds = synth.get('tts_duration')
            if (original['id'] == synth['id'] == entry['id'] and synth.get('tts_path') == path
                    and original.get('text_zh') == synth.get('text_zh')
                    and synth.get('tts_status') == entry.get('tts_status') == 'generated'
                    and not any(quality.SEVERITIES.get(flag) in {'blocker', 'unknown', None}
                                for flag in synth['quality_flags'])
                    and type(seconds) in (int, float) and math.isfinite(seconds) and seconds > 0):
                durations[original['id']] = seconds
        return durations
    except (ValueError, KeyError, TypeError, OSError, review.ReviewError):
        return {}


def project(job_dir, document):
    try:
        options = saved_options(job_dir)
    except (OSError, TypeError, ValueError):
        return {}
    if options is None or options.output == 'srt':
        return {}
    measured = _measured(job_dir, document, options)
    return {seg['id']: assessment(seg, seg.get('text_zh') or '', measured.get(seg['id']))
            for seg in document['segments']}


def _validated_record(path, segment_id):
    record = review.read_json(path)
    identity = record.get('identity')
    if (not isinstance(identity, dict) or identity.get('segment_id') != segment_id
            or path.name != f'{segment_id}-{digest(identity)}.json'
            or not isinstance(record.get('text'), str) or not record['text'].strip()
            or len(record['text']) > 20000 or '\0' in record['text']
            or record.get('text_sha256') != digest(record['text'])):
        raise review.ReviewError('DURATION_CANDIDATE_INVALID', '候选和已保存修订或请求记录不匹配')
    audit = record.get('response_audit')
    if audit is not None and (not isinstance(audit, dict) or audit.get('adopted_text') != record['text']
            or not isinstance(audit.get('raw_text'), str) or len(audit['raw_text']) > 20000
            or record.get('response_audit_sha256') != digest(audit)):
        raise review.ReviewError('DURATION_CANDIDATE_INVALID', '候选的未完片段处理记录无效')
    return record


def _check_inputs(root, identity):
    if review.revision(root) != identity['revision'] or generation_fingerprint(root, 'synthesize') != identity['generation']:
        raise review.ReviewError('REVIEW_CONFLICT', '已保存译文或配音配置发生变化，请重新核对候选')


def _candidate(runner, seg, prompt, identity, existing_measure):
    """Commit one response before proceeding so partial batches can be resumed safely."""
    root = runner.job_dir
    _check_inputs(root, identity)
    key = digest(identity)
    operation = f"duration-candidate:segment:{seg['id']}"
    op_hash = digest(['translate', operation])
    relative = f"{DIRECTORY}/{seg['id']}-{key}.json"
    path = review._safe_relative(root, relative)
    role = identity['role']
    translator = runner.backends.rewriter if role == 'rewrite' else runner.backends.translator
    observer = getattr(getattr(translator, 'client', None), 'request_observer', None)
    journal = runner.requests
    if observer is not journal and not (runner.options.mock or runner.options.backend_mode == 'mock'):
        raise review.ReviewError('DURATION_AUDIT_UNAVAILABLE', '缩译服务缺少请求记录，未发送请求')
    attempts = journal._data['attempts']
    previous = [row for row in attempts if row['operation_hash'] == op_hash]
    if any(row['state'] in {'sent', 'unknown'} for row in previous):
        raise RequestReplayBlocked('translate')
    if path.exists():
        cached = _validated_record(path, seg['id'])
        attempt_id = cached.get('attempt_id')
        receipt = next((row for row in previous if row['attempt_id'] == attempt_id
                        and row['stage'] == 'translate' and row['role'] == role and row['state'] in {'received', 'completed'}), None)
        if (cached['identity'] != identity
                or (attempt_id is not None or observer is journal) and receipt is None):
            raise review.ReviewError('DURATION_CANDIDATE_INVALID', '候选和已保存修订或请求记录不匹配')
        if receipt and receipt['state'] == 'received':
            journal.mark_attempt_completed(attempt_id)
        text = cached['text']
    else:
        committed = [row for row in previous if row['state'] in {'received', 'completed'}]
        if committed:
            receipts = {}
            for earlier in path.parent.glob(f"{seg['id']}-*.json"):
                saved = _validated_record(review._safe_relative(root, str(earlier.relative_to(root))), seg['id'])
                receipts[saved.get('attempt_id')] = saved['identity']
            for row in committed:
                old = receipts.get(row['attempt_id'])
                if old is None:
                    # An unrelated translate stage may have advanced 'received' to 'completed'.
                    # Only our durable output permits another request on a changed revision.
                    raise RequestReplayBlocked('translate')
                if row['state'] == 'received':
                    journal.mark_attempt_completed(row['attempt_id'])
                # This endpoint is an explicit new suggestion on a new bound
                # identity. A compiler may ignore an edited neighbour, producing
                # identical wire bytes. Only a validated durable old response
                # permits that known reexecution; unknown/lost responses above
                # still block the entire segment across roles and revisions.
                if old != identity:
                    journal.authorize_reexecution('translate', row['attempt_id'], include_unknown=False)
        from yt2zh.backends.omlx_client import OmlxError
        from yt2zh.runtime import stage_admission, stage_model_bindings
        memory, models = stage_admission('translate', runner.options, roles=[role])
        with runner.scheduler.acquire(job_id=runner.job_id, resource='inference', is_canceled=runner.is_canceled,
                memory_gb=memory, models=models, priority=runner.options.priority,
                model_bindings=stage_model_bindings('translate', runner.options, roles=[role])):
            start = len(attempts)
            try:
                with request_scope(runner, operation, 'translate'):
                    if identity.get('source_fidelity_repair'):
                        text = translator.repair_duration(**prompt)
                    else:
                        text = translator.suggest_duration(**prompt)
            except OmlxError as error:
                propagate_unknown(error, 'translate')
                raise review.ReviewError('DURATION_PROVIDER_FAILED', '缩译服务未返回可用候选，请检查服务和请求记录', 502) from error
        new = attempts[start:]
        if (new or observer is journal) and (len(new) != 1 or new[0]['operation_hash'] != op_hash
                or new[0]['role'] != role or new[0]['stage'] != 'translate' or new[0]['state'] != 'received'):
            raise review.ReviewError('DURATION_AUDIT_UNAVAILABLE', '无法将缩译响应关联到本句请求')
        if not isinstance(text, str) or not text.strip() or len(text) > 20000 or '\0' in text:
            raise review.ReviewError('DURATION_PROVIDER_FAILED', '缩译服务返回的候选无效', 502)
        _check_inputs(root, identity)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path = review._safe_relative(root, relative)
        attempt_id = new[0]['attempt_id'] if new else None
        record = dict(identity=identity, text=text, text_sha256=digest(text), attempt_id=attempt_id)
        if isinstance(text, AuditedDurationText):
            record['response_audit'] = text.audit.as_dict()
            record['response_audit_sha256'] = digest(record['response_audit'])
        review.atomic_json(path, record)
        if attempt_id:
            journal.mark_attempt_completed(attempt_id)
    return _present(seg, text, prompt['fixed_terms'], existing_measure, prompt.get('context'))


def _present(segment, candidate, fixed_terms, measured, context=None):
    saved = segment['text_zh']
    issues = candidate_issues(segment['text'], saved, candidate, fixed_terms)
    if context:
        missing = [phrase for phrase in context.get('saved_phrases', []) if phrase not in candidate]
        if missing:
            issues.append('候选改换了原译中的具体名词或属性，请核对：' + '、'.join(missing))
    if candidate != saved and issues:
        candidate = saved
        issues.append('已保留原译，请人工核对以上差异后再修改。')
    elif (estimate_zh_syllables(candidate) >= estimate_zh_syllables(saved)
          and not (candidate != saved and candidate_issues(segment['text'], saved, saved, fixed_terms))):
        candidate = saved
        issues.append('候选没有减少估计发音量。需要更短时，请保留关键信息并核对句窗。')
    report = assessment(segment, candidate, measured if candidate == saved else None)
    return dict(segment_id=segment['id'], original_text=saved, text_zh=candidate, assessment=report, issues=issues)


def suggest(runner, base_revision, segment_ids):
    from yt2zh.source_review import translation_matches_source
    root = runner.job_dir
    document = review.load_document(root)
    if review.digest(document) != base_revision:
        raise review.ReviewError('REVIEW_CONFLICT', '保存版本已经变化，请重新载入校对结果')
    if runner.options.output == 'srt':
        raise review.ReviewError('DURATION_REQUIRES_DUBBING', '仅字幕任务没有配音候选')
    if not translation_matches_source(root, document):
        raise review.ReviewError('SOURCE_TRANSLATION_STALE', '原文已修订，请先重新翻译再生成候选')
    segments = document['segments']
    positions = {seg['id']: index for index, seg in enumerate(segments)}
    if (not isinstance(segment_ids, list) or not 1 <= len(segment_ids) <= MAX_SELECTED
            or any(type(i) is not int or i not in positions for i in segment_ids)
            or len(set(segment_ids)) != len(segment_ids)):
        raise review.ReviewError('DURATION_INVALID_SEGMENTS', '一次请选择 1–20 个不同的现有句段', 422)
    role = 'rewrite' if (runner.options.services.roles['rewrite'] is not None
            and callable(getattr(runner.backends.rewriter, 'suggest_duration', None))) else 'translate'
    backend = runner.backends.rewriter if role == 'rewrite' else runner.backends.translator
    if not callable(getattr(backend, 'suggest_duration', None)):
        raise review.ReviewError('DURATION_PROVIDER_UNAVAILABLE', '当前服务不支持生成缩译候选')
    selected = [segments[positions[i]] for i in segment_ids]
    if any(assessment(seg, seg.get('text_zh'))['risk'] == 'unavailable' or not seg['text'].strip()
           or len(seg['text']) > 20000 or '\0' in seg['text'] for seg in selected):
        raise review.ReviewError('DURATION_TEXT_UNAVAILABLE', '当前保存的原文或译文不适合生成配音候选', 422)
    measured = _measured(root, document, runner.options)
    generation = generation_fingerprint(root, 'synthesize', runner.options)
    terms = document.get('terms', {})
    glossary = terms.get('manual_terms', terms.get('terms', []) if terms.get('glossary_origin') == 'manual' else [])
    fixed = {term.en: term.zh for term in runner.options.manual_glossary or []}
    if isinstance(glossary, list):
        for item in glossary:
            if isinstance(item, dict) and all(isinstance(item.get(k), str) and item[k].strip() for k in ('en', 'zh')):
                fixed.setdefault(item['en'], item['zh'])
    output = []
    for seg in selected:
        index = positions[seg['id']]
        available = round(seg['end'] - seg['start'], 3)
        prompt = dict(source_text=seg['text'], text_zh=seg['text_zh'], available_seconds=available,
                      target_units=max(1, math.floor(min(10000, (available * RUBBERBAND_MAX - START_SECONDS) / SECONDS_PER_UNIT))),
                      fixed_terms=[dict(en=en, zh=zh) for en, zh in fixed.items() if term_in_text(en, seg['text'])],
                      context={where: {'原文': segments[j]['text'][:512], '已保存中文': (segments[j].get('text_zh') or '')[:512]}
                               for where, j in [('上句', index-1), ('下句', index+1)] if 0 <= j < len(segments)})
        from yt2zh.translation_fidelity import saved_content_phrases, source_content_mappings
        prompt['context']['saved_phrases'] = saved_content_phrases(seg['text'], seg['text_zh'], terms.get('terms', []))
        prompt['context']['source_pairs'] = source_content_mappings(seg['text'], seg['text_zh'], terms.get('terms', []))
        identity = dict(schema=SCHEMA, candidate_policy=CANDIDATE_POLICY_VERSION, revision=base_revision, generation=generation,
                        role=role, provider_role=runner.options.services.role_fingerprint(role), segment_id=seg['id'],
                        prompt_sha256=digest(prompt))
        first = _candidate(runner, seg, prompt, identity, measured.get(seg['id']))
        if (getattr(backend, 'supports_duration_feedback', False)
                and getattr(runner.backends.translator, 'supports_fidelity_correction', False)
                and runner.options.services.profile('translate').deployment == 'local'
                and (first['issues'] or first['assessment']['risk'] == 'over')):
            # One feedback pass follows a known, durable response. Both use the
            # same segment operation, so any unknown/lost second result blocks
            # subsequent requests across revisions and role changes as before.
            record = _validated_record(review._safe_relative(root, f"{DIRECTORY}/{seg['id']}-{digest(identity)}.json"), seg['id'])
            from yt2zh.translation_fidelity import duration_feedback, feedback_target
            feedback = duration_feedback(estimate_zh_syllables(record['text']), prompt['target_units'], prompt['context']['saved_phrases'])
            target = feedback_target(prompt['target_units'], estimate_zh_syllables(record['text']),
                                     first['assessment']['risk'] == 'over')
            repaired_prompt = dict(prompt, target_units=target, feedback=feedback)
            repaired_identity = dict(identity, feedback_policy=1, feedback_of=record['text_sha256'],
                                     source_fidelity_repair=True, role='translate',
                                     provider_role=runner.options.services.role_fingerprint('translate'),
                                     prompt_sha256=digest(repaired_prompt))
            second = _candidate(runner, seg, repaired_prompt, repaired_identity, measured.get(seg['id']))
            usable = [candidate for candidate in (first, second) if not candidate['issues']
                      and candidate['text_zh'] != seg['text_zh']]
            output.append(min(reversed(usable), key=lambda c: estimate_zh_syllables(c['text_zh'])) if usable else second)
        else:
            output.append(first)
    return dict(revision=base_revision, candidates=output)
