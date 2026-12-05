"""Source revisions. Original ASR, source alignment and media stay immutable."""
from __future__ import annotations
import copy
from pathlib import Path
import re
import uuid
import os
import shutil
import tempfile

from yt2zh.schemas import TranscriptArtifact

NAME = '03_source_revision.json'
HISTORY = '.source-review-history'
_SHA = re.compile(r'[0-9a-f]{64}\Z')


def _base(job_dir: Path):
    from yt2zh import review
    from yt2zh.generation_identity import file_digest
    job_dir = Path(job_dir)
    if job_dir.is_symlink():
        raise review.ReviewError('SOURCE_REVISION_INVALID', '原文任务路径不安全')
    transcript = review._safe_relative(job_dir, '03_transcript.json')
    audio = review._safe_relative(job_dir, '01_source.wav')
    first = file_digest(transcript)
    sound = file_digest(audio)
    if first is None:
        raise review.ReviewError('SOURCE_REVIEW_NOT_READY', '原始转写或源音轨尚未就绪', 404)
    raw = review.read_json(transcript)
    subtitle = raw.get('subtitle_import')
    subtitle_sha = subtitle.get('sha256') if isinstance(subtitle, dict) else None
    if sound is None and (not isinstance(subtitle_sha, str) or not _SHA.fullmatch(subtitle_sha)):
        raise review.ReviewError('SOURCE_REVIEW_NOT_READY', '原始转写或原字幕尚未就绪', 404)
    try:
        artifact = TranscriptArtifact.model_validate(raw)
        if not artifact.segments or len(artifact.segments) > 50000:
            raise ValueError()
        previous = 0
        for raw_segment, segment in zip(raw['segments'], artifact.segments):
            if (type(raw_segment.get('id')) is not int or segment.id > 2147483647
                    or segment.id <= previous or not (0 <= segment.start < segment.end)
                    or not segment.start < float('inf') or not segment.end < float('inf')):
                raise ValueError()
            previous = segment.id
            if not _valid_text(segment.text):
                raise review.ReviewError('SOURCE_REVIEW_LIMIT', '本句原始识别超出原文编辑范围，原始数据保留；请使用原校对入口查看',422)
    except (ValueError, TypeError):
        raise review.ReviewError('SOURCE_REVISION_INVALID', '原始转写结构或时间范围无效') from None
    if first != file_digest(transcript) or sound != file_digest(audio):
        raise review.ReviewError('SOURCE_REVISION_BASE_CHANGED', '原始转写或音轨在读取期间变化，请重新载入')
    base = {'transcript_sha256': first}
    if sound is not None:
        base['source_audio_sha256'] = sound
    if isinstance(subtitle_sha, str) and _SHA.fullmatch(subtitle_sha):
        base['source_subtitle_sha256'] = subtitle_sha
    return artifact, base


def _validate_text_revision(artifact, base, data):
    if (set(data) != {'schema_version','base','revision_number','commit','previous_revision','edits'}
            or type(data['schema_version']) is not int or data['schema_version'] != 1 or data['base'] != base
            or type(data['revision_number']) is not int or data['revision_number'] < 1
            or not isinstance(data['commit'], str) or not re.fullmatch(r'[0-9a-f]{32}', data['commit'])
            or not isinstance(data['previous_revision'], str) or not _SHA.fullmatch(data['previous_revision'])
            or not isinstance(data['edits'], list)):
        raise ValueError()
    ids = {seg.id for seg in artifact.segments}; previous = 0
    for item in data['edits']:
        if (not isinstance(item, dict) or set(item) != {'id','text'} or type(item['id']) is not int
                or item['id'] not in ids or item['id'] <= previous or not _valid_text(item['text'])):
            raise ValueError()
        previous = item['id']


def _load(job_dir: Path):
    from yt2zh import review
    artifact, base = _base(job_dir)
    path = review._safe_relative(job_dir, NAME)
    if not path.exists() and not path.is_symlink():
        return artifact, base, None
    data = review.read_json(path)
    if data.get('base') != base:
        raise review.ReviewError('SOURCE_REVISION_BASE_CHANGED', '原始识别或音轨已经变化，旧原文修订未被自动套用')
    try:
        if data.get('schema_version') == 2:
            from yt2zh.source_structure import validate_revision
            validate_revision(job_dir, artifact, base, data)
        else:
            _validate_text_revision(artifact, base, data)
        saved = review.read_json(review._safe_relative(job_dir, f'{HISTORY}/{review.digest(data)}.json'))
        if saved != data:
            raise ValueError()
    except (ValueError, TypeError, KeyError, review.ReviewError):
        raise review.ReviewError('SOURCE_REVISION_INVALID', '原文修订或历史记录损坏；原文件保留，未自动恢复') from None
    return artifact, base, data


def _valid_text(text):
    return (isinstance(text, str) and bool(text.strip()) and len(text) <= 20000 and '\0' not in text
            and not any(0xD800 <= ord(char) <= 0xDFFF for char in text))


def current_source_identity(job_dir: Path) -> str | None:
    from yt2zh import review
    # Existing tasks without a revision retain their original generation identity.
    path = review._safe_relative(Path(job_dir), NAME)
    if not path.exists() and not path.is_symlink():
        return None
    unused, base, data = _load(Path(job_dir))
    return review.digest(data)


def load_effective_transcript(job_dir: Path) -> TranscriptArtifact:
    from yt2zh import review
    path = review._safe_relative(Path(job_dir),NAME)
    if not path.exists() and not path.is_symlink():
        # Existing independent translate producers need only the published03.
        # Editing still requires full source-audio binding via _base.
        return TranscriptArtifact.model_validate(review.read_json(review._safe_relative(Path(job_dir),'03_transcript.json')))
    artifact, base, data = _load(Path(job_dir))
    from yt2zh.source_structure import rows_for, public_rows
    rows = public_rows(artifact, rows_for(artifact, data), base)
    originals = {segment.id: segment for segment in artifact.segments}
    result = artifact.model_copy(deep=True)
    result.segments = []
    for row in rows:
        segment = originals[row['origin_ids'][0]].model_copy(deep=True)
        segment.id, segment.start, segment.end, segment.text = row['id'], row['start'], row['end'], row['text']
        if row['changed']:
            segment.asr_readings = []
            segment.quality_flags = [flag for flag in segment.quality_flags if flag != 'ASR_CONTEXT_DISAGREEMENT']
        if row['changed'] or row['layout_changed']:
            segment.words = []
            segment.quality_flags = [flag for flag in segment.quality_flags if flag not in {
                'ALIGNMENT_PHRASE_TIMING', 'ALIGNMENT_GROUPED_TOKENS', 'ALIGNMENT_TIMESTAMP_PROJECTED'}]
            if 'ASR_TIMING_ESTIMATED' not in segment.quality_flags:
                segment.quality_flags.append('ASR_TIMING_ESTIMATED')
        result.segments.append(segment)
    return result


def translation_token(job_dir: Path) -> str | None:
    from yt2zh import review
    from yt2zh.generation_identity import file_digest
    path = review._safe_relative(Path(job_dir), review.TRANSLATION)
    if not path.exists() and not path.is_symlink():
        return None
    try:
        return review.digest(review.load_document(Path(job_dir)))
    except review.ReviewError:
        value = file_digest(path)
        if value is None: raise
        return value  # still protect malformed/partial old translation bytes via CAS


def translation_matches_source(job_dir: Path, document: dict) -> bool:
    metadata = document.get('_review', {})
    saved = metadata.get('source_revision') if isinstance(metadata, dict) else None
    return saved == current_source_identity(Path(job_dir))


def get_source_review(job_dir: Path, state: str = 'done') -> dict:
    from yt2zh import review
    job_dir = Path(job_dir)
    original, base, data = _load(job_dir)
    revision = review.digest(data if data else {'schema_version':1,'base':base})
    from yt2zh.source_structure import rows_for, public_rows, metadata
    token = translation_token(job_dir)
    translation_state = 'missing' if token is None else 'stale'
    if token is not None:
        try:
            document = review.load_document(job_dir)
            if translation_matches_source(job_dir,document) and review.stage_current(job_dir,'translate'):
                translation_state = 'current'
        except review.ReviewError:
            pass
    return {'schema_version':1,'revision':revision,'revision_number':data['revision_number'] if data else 0,
            **base, **metadata(job_dir, original, base, data),
            'segments':public_rows(original, rows_for(original, data), base),
            'translation_revision':token,'translation_state':translation_state,
            'can_retranslate':state in {'done','failed','canceled','awaiting_review'} and review.stage_current(job_dir,'transcribe')}


def check_base(job_dir, base_revision, base_translation_revision):
    from yt2zh import review
    value = get_source_review(Path(job_dir))
    if (not isinstance(base_revision,str) or not _SHA.fullmatch(base_revision)
            or base_translation_revision is not None and (not isinstance(base_translation_revision,str)
                                                         or not _SHA.fullmatch(base_translation_revision))
            or value['revision'] != base_revision or value['translation_revision'] != base_translation_revision):
        raise review.ReviewError('SOURCE_REVIEW_CONFLICT', '原文或中文版本已变化，未覆盖草稿，请重新载入核对')
    return value


def _preserve_outputs(job_dir, *, history_name=HISTORY):
    """Preserve old bytes even when their old receipt is unverified/stale.

    This is a retention copy, never a new current/export receipt.
    """
    from yt2zh import review
    from yt2zh.generation_identity import file_digest
    names = sorted(review.OUTPUT_NAMES | {review.TRANSLATION,'07_outputs.json','07_quality.json','07_subtitle_timing.json'})
    files = {}
    for name in names:
        path = review._safe_relative(job_dir,name)
        if path.exists() or path.is_symlink():
            review._regular(path)
            files[name] = file_digest(path)
    if not files:
        return
    history = review._safe_relative(job_dir,history_name)
    history.mkdir(exist_ok=True)
    destination = review._safe_relative(job_dir,f'{history_name}/outputs-{review.digest(files)}')
    if destination.exists():
        if not destination.is_dir():
            raise review.ReviewError('SOURCE_REVISION_INVALID','旧成品保留位置不安全')
        saved = review.read_json(destination/'manifest.json')
        if saved.get('files') != files or any(file_digest(review._safe_relative(job_dir,f'{destination.relative_to(job_dir)}/{name}')) != value for name,value in files.items()):
            raise review.ReviewError('SOURCE_REVISION_INVALID','旧成品保留副本损坏，未提交原文修改')
        return
    staging = Path(tempfile.mkdtemp(prefix='.source-output-backup-',dir=history))
    # Failure retains only our owned partial tree; originals stay untouched.
    for name,value in files.items():
        shutil.copyfile(review._safe_relative(job_dir,name),staging/name,follow_symlinks=False)
        if file_digest(staging/name) != value or file_digest(job_dir/name) != value:
            raise review.ReviewError('SOURCE_REVISION_INVALID','旧成品保留校验失败，未提交原文修改')
    review.atomic_json(staging/'manifest.json',{'schema_version':1,'files':files,
        'scope':'retention_snapshot_NOT_current_or_export_certification'})
    os.rename(staging,destination)


def save_source_review(job_dir, base_revision, base_translation_revision, edits, state='done'):
    from yt2zh import review
    job_dir = Path(job_dir)
    value = check_base(job_dir,base_revision,base_translation_revision)
    if (not isinstance(edits,list) or len(edits)!=len(value['segments'])
            or any(not isinstance(item,dict) or set(item)!={'id','text'} or type(item['id']) is not int
                   or item['id'] != old['id'] or not _valid_text(item['text']) for old,item in zip(value['segments'],edits))):
        raise review.ReviewError('SOURCE_REVIEW_INVALID_EDIT', '正文保存必须匹配当前句段ID和顺序；结构或时间请使用结构修订入口',422)
    if all(item['text']==old['text'] for item,old in zip(edits,value['segments'])):
        return get_source_review(job_dir,state)
    unused, unused_base, active = _load(job_dir)
    if active and active['schema_version'] == 2:
        from yt2zh.source_structure import save
        operations = [{'kind':'text', **item} for item, old in zip(edits, value['segments']) if item['text'] != old['text']]
        return save(job_dir, base_revision, base_translation_revision, value['max_segment_id'], operations, state)
    # Old output bytes must be preserved before the only source commit point.
    review.snapshot_previous(job_dir)
    _preserve_outputs(job_dir)
    check_base(job_dir,base_revision,base_translation_revision)
    data={'schema_version':1,'base':{k:value[k] for k in ('transcript_sha256','source_audio_sha256','source_subtitle_sha256') if k in value},
          'revision_number':value['revision_number']+1,'commit':uuid.uuid4().hex,
          'previous_revision':value['revision'],
          'edits':[copy.deepcopy(item) for item,old in zip(edits,value['segments']) if item['text']!=old['original_text']]}
    history=review._safe_relative(job_dir,HISTORY)
    if history.exists() and not history.is_dir():
        raise review.ReviewError('SOURCE_REVISION_INVALID', '原文历史路径不是目录')
    history.mkdir(exist_ok=True)
    target=review._safe_relative(job_dir,f'{HISTORY}/{review.digest(data)}.json')
    if target.exists() or target.is_symlink():
        raise review.ReviewError('SOURCE_REVISION_INVALID', '原文历史目标已存在，未覆盖')
    review.atomic_json(target,data)
    check_base(job_dir,base_revision,base_translation_revision)
    review.atomic_json(review._safe_relative(job_dir,NAME),data)
    return get_source_review(job_dir,state)
