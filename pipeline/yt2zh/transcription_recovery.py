"""Read-only evidence for explicit recovery of one failed final ASR window.

No runner, credentials, backend, network or writes. A repetition is not silence:
only the user's source-bound confirmation permits retaining that tail as audio.
"""
from __future__ import annotations

import re
import wave

from yt2zh import review, source_audio_tail
from yt2zh.errors import StageError
from yt2zh.generation_identity import (TRANSCRIPTION_PROCESSING_VERSION,
                                       asr_cache_fingerprint, file_digest)
from yt2zh.request_state import RequestJournal, digest
from yt2zh.schemas import JobOptions, Segment


def _fail(message):
    raise review.ReviewError('TRANSCRIPTION_RECOVERY_UNAVAILABLE', message)


def _path(job, relative):
    path = review._safe_relative(job, relative)
    if review._regular(path).st_nlink != 1:
        _fail('转写恢复文件必须是任务内独立普通文件')
    return path


def _json(job, relative):
    path = _path(job, relative)
    before = file_digest(path)
    data = review.read_json(path)
    if file_digest(path) != before:
        _fail('转写证据在读取期间发生变化，请重新检查')
    return data, before


def _cache(job, name, expected, duration):
    from yt2zh.stages.transcribe import _raw_valid
    data, sha = _json(job, '03_asr_cache/' + name)
    if (data.get('schema') != 1 or data.get('binding') != expected
            or not isinstance(data.get('segments'), list)
            or data.get('payload_sha256') != digest(data['segments'])):
        _fail('转写缓存的输入绑定或完整性校验不通过')
    raw = _raw_valid([Segment.model_validate(row) for row in data['segments']], duration)
    return raw, {'name': name, 'sha256': sha, 'binding': expected}


def _evidence(job_dir, options):
    """Validate the full, untrimmed PCM and every preserved response."""
    from yt2zh.stages.transcribe import MAX_SECONDS, check_asr_text_sanity
    job = source_audio_tail._job(job_dir)
    if options.source_audio_tail is not None:
        _fail('当前任务已配置尾段，不能叠加另一项尾段确认')
    media = source_audio_tail._original_media(job)
    source = _path(job, '02_vocals.wav' if (job/'02_vocals.wav').exists() else '01_source.wav')
    rate, frames = source_audio_tail._complete_pcm(source, None)
    media_hash, pcm_hash = file_digest(media), file_digest(source)
    generation = asr_cache_fingerprint(job, options)
    binding = {'generation': generation, 'source_sha256': pcm_hash,
               'sample_rate': rate, 'total_frames': frames}
    folder = review._safe_relative(job, '03_asr_cache')
    paths = sorted(folder.glob('window_*.json'))
    if not 2 <= len(paths) <= 5000:
        _fail('需要完整连续的前缀缓存和唯一末尾异常窗口')
    full, full_record = _cache(job, 'full.json', binding, frames/rate)
    if not full:
        _fail('缺少完整转写响应，不能验证恢复来源')
    records, pieces, previous = [], [], 0
    for index, path in enumerate(paths, 1):
        if path.name != f'window_{index:04d}.json':
            _fail('局部缓存不连续，不能跳过缺失窗口')
        data, _ = _json(job, '03_asr_cache/' + path.name)
        window = data.get('binding', {})
        if not isinstance(window, dict):
            _fail('局部缓存的输入绑定无效')
        start, end = window.get('start_frame'), window.get('end_frame')
        if (type(start) is not int or type(end) is not int or start != previous
                or not start < end <= frames or (end-start)/rate > MAX_SECONDS + 1e-6):
            _fail('局部缓存的PCM边界不连续或越界')
        expected = {**binding, 'window_index': index, 'start_frame': start, 'end_frame': end}
        raw, saved = _cache(job, path.name, expected, (end-start)/rate)
        reason = None
        try:
            check_asr_text_sanity(raw, (end-start)/rate)
        except StageError as error:
            if error.code != 'ASR_TIMING_EVIDENCE_INSUFFICIENT':
                raise
            match = re.search(r'\((short_window_[a-z_]+)\)', error.message)
            # The production error uses full-width parentheses.
            match = match or re.search(r'（(short_window_[a-z_]+)）', error.message)
            reason = match.group(1) if match else None
        if index == len(paths):
            if end != frames or reason is None:
                _fail('异常并非完整音轨最后一个窗口，不能按无对白尾段恢复')
            failure = {'window_index': index, 'start': start/rate,
                       'end': end/rate, 'reason': reason}
            speech_frames = start
        elif reason is not None:
            _fail('前缀仍有异常转写，不能仅跳过末尾')
        else:
            pieces.append((expected, raw))
        records.append(saved)
        previous = end
    if not any(raw for _, raw in pieces):
        _fail('前缀没有可恢复的转写文字')
    evidence = {'processing_version': TRANSCRIPTION_PROCESSING_VERSION,
                'generation': generation, 'source_media': media.name, 'source_sha256': media_hash,
                'source_wav': source.name, 'source_wav_sha256': pcm_hash,
                'sample_rate': rate, 'total_frames': frames, 'speech_frames': speech_frames,
                'full_response': full_record, 'windows': records, 'failure': failure}
    # Detect source/path substitutions while collecting the response set.
    if file_digest(media) != media_hash or file_digest(source) != pcm_hash:
        _fail('检查期间原始音轨发生变化')
    for saved in [full_record, *records]:
        if file_digest(_path(job, '03_asr_cache/' + saved['name'])) != saved['sha256']:
            _fail('检查期间原转写响应发生变化')
    return evidence, pieces


def _ledger(job):
    path = _path(job, 'request_attempts.json')
    before = file_digest(path)
    rows = RequestJournal(job)._data['attempts']  # constructor is read-only
    if file_digest(path) != before:
        _fail('检查期间推理账本发生变化')
    if any(row['state'] in {'sent', 'unknown', 'prepared'} for row in rows):
        _fail('存在结果尚未确认的推理请求，尾段确认不能授权重新发送')
    return rows, before


def _require_operations(evidence, rows):
    operations = [digest(['transcribe', 'default'])]
    operations.extend(digest(['transcribe', f"pcm_window:{w['binding']['window_index']}:"
        f"{w['binding']['start_frame']}:{w['binding']['end_frame']}"]) for w in evidence['windows'])
    for operation in operations:
        matching = [row for row in rows if row['operation_hash'] == operation
                    and row['role'] == 'asr' and row['stage'] == 'transcribe']
        if not matching or matching[-1]['state'] not in {'received', 'completed'}:
            _fail('局部响应缺少对应已接收的请求记录')


def inspect(job_dir, record):
    """Return a public diagnostic plus an immutable receipt candidate, no writes."""
    result = {'schema_version': 1, 'available': False, 'diagnostic_token': None,
              'source_sha256': None, 'duration_seconds': None, 'failure': None,
              'recoverable_tail': False, 'prefix_window_count': 0,
              'source_audio_tail': (record.get('options') or {}).get('source_audio_tail'),
              'message': '当前没有可确认恢复的末尾转写窗口'}
    try:
        error = record.get('error') or {}
        if (record.get('state') != 'failed' or error.get('stage') != 'transcribe'
                or error.get('code') != 'ASR_TIMING_EVIDENCE_INSUFFICIENT'):
            return result, None
        job = source_audio_tail._job(job_dir)
        actual, job_hash = _json(job, 'job.json')
        if actual != record:
            _fail('任务状态已改变，请重新检查')
        options = JobOptions.model_validate(record['options'])
        evidence, _ = _evidence(job, options)
        rows, ledger_hash = _ledger(job)
        _require_operations(evidence, rows)
        receipt = {'schema_version': 1, 'job_id': record['job_id'], 'evidence': evidence,
                   'confirmed_non_speech': True,
                   'diagnostic_binding': {'job_sha256': job_hash,
                       'options_sha256': digest(record['options']), 'ledger_sha256': ledger_hash},
                   'ledger_attempts': rows}
        import json
        if len(json.dumps(receipt, ensure_ascii=False).encode('utf-8')) > review.MAX_JSON_BYTES:
            _fail('恢复凭据超出有界大小，未创建不可读取的凭据')
        if file_digest(_path(job, 'job.json')) != job_hash:
            _fail('任务状态已改变，请重新检查')
        result.update(available=True, diagnostic_token=digest(receipt),
                      source_sha256=evidence['source_sha256'],
                      duration_seconds=evidence['total_frames']/evidence['sample_rate'],
                      failure=evidence['failure'], recoverable_tail=True,
                      prefix_window_count=len(evidence['windows'])-1,
                      message='末尾窗口转写异常；试听确认只有音乐或喝彩、没有需要翻译的对白后，可保留尾段原声并继续。')
        return result, receipt
    except (StageError, review.ReviewError, OSError, ValueError, KeyError, TypeError, wave.Error) as error:
        result['message'] = ('恢复证据尚不完整或已变化，未跳过任何音频' if not hasattr(error, 'message')
                             else error.message)
        return result, None


def validate_recovery(job_dir, options):
    """Revalidate at execution, including original raw bytes and old ASR identity."""
    tail = options.source_audio_tail
    if tail is None or tail.prefix_cache_token is None:
        return None
    try:
        job = source_audio_tail._job(job_dir)
        receipt, _ = _json(job, f'03_asr_recoveries/{tail.prefix_cache_token}.json')
        if (digest(receipt) != tail.prefix_cache_token or receipt.get('schema_version') != 1
                or receipt.get('job_id') != job.name or receipt.get('confirmed_non_speech') is not True):
            _fail('尾段恢复凭据与当前任务不一致')
        old_options = options.model_copy(deep=True)
        old_options.source_audio_tail = None
        evidence, pieces = _evidence(job, old_options)
        if (receipt.get('evidence') != evidence or tail.source_sha256 != evidence['source_sha256']
                or tail.start != evidence['speech_frames']/evidence['sample_rate']):
            _fail('恢复时音轨、识别配置或原响应已改变')
        rows, _ = _ledger(job)
        _require_operations(evidence, rows)
        by_id = {row['attempt_id']: row for row in rows}
        for old in receipt['ledger_attempts']:
            current = by_id.get(old['attempt_id'])
            # Normal stage commit may mark received -> completed. Never patch it.
            allowed = {old['state'], 'completed'} if old['state'] == 'received' else {old['state']}
            if (current is None or current['state'] not in allowed
                    or {k:v for k,v in current.items() if k not in {'state', 'updated_at'}}
                       != {k:v for k,v in old.items() if k not in {'state', 'updated_at'}}):
                _fail('恢复请求账本不再对应原接收记录')
        return receipt, pieces
    except (StageError, review.ReviewError, OSError, ValueError, KeyError, TypeError, wave.Error) as error:
        raise StageError('ASR_RECOVERY_INVALID', '尾段恢复凭据或缓存校验失败，未重新提交ASR请求', 'transcribe') from error
