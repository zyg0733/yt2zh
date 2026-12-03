"""Explicit intro passthrough, bound to immutable source bytes and PCM frames.

This never classifies music or deletes received ASR/aligner evidence. Only whole
published cues inside the confirmed intro are excluded; crossing cues fail.
"""
from __future__ import annotations
import hashlib
import os
from pathlib import Path
import tempfile
import wave

from yt2zh import review, wavutil
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.generation_identity import file_digest


def validate_source_audio_head(job_dir, options, is_canceled=lambda:False):
    value = options.source_audio_head
    if value is None: return None
    from yt2zh.source_audio_tail import _job, _original_media, _complete_pcm, _stamp
    try:
        if is_canceled(): raise JobCanceledError()
        job = _job(job_dir)
        media = _original_media(job)
        audio = review._safe_relative(job, '01_source.wav')
        stamps = {p: _stamp(p) for p in (media, audio)}
        rate, frames = _complete_pcm(audio, is_canceled)
        boundary = round(value.end * rate)
        if (file_digest(media) != value.source_sha256 or not 0 < boundary < frames
                or options.source_audio_tail is not None and (
                    options.source_audio_tail.source_sha256 != value.source_sha256
                    or boundary >= round(options.source_audio_tail.start * rate))):
            raise ValueError('invalid intro boundary or source')
        result = {'source_sha256': value.source_sha256, 'start': 0.0, 'end': boundary/rate,
            'kind': value.kind, 'confirmation': 'explicit_user', 'source_audio_path': audio.name,
            'source_audio_file_sha256': file_digest(audio), 'source_audio_sample_rate': rate,
            'source_full_frames': frames, 'source_head_frames': boundary}
        if any(_stamp(p) != stamp for p, stamp in stamps.items()):
            raise ValueError('source changed')
        if is_canceled(): raise JobCanceledError()
        return result
    except JobCanceledError: raise
    except (OSError, ValueError, TypeError, EOFError, OverflowError, wave.Error, review.ReviewError, StageError):
        raise StageError('SOURCE_AUDIO_HEAD_INVALID', '已确认片头与完整原始媒体或PCM帧边界不匹配；未删除正文或覆盖原声', 'transcribe') from None


def filter_confirmed_head(ctx, segments):
    head = validate_source_audio_head(ctx.job_dir, ctx.options, ctx.is_canceled)
    if head is None: return segments, None
    tolerance = .5/head['source_audio_sample_rate']
    excluded, active = [], []
    for segment in segments:
        if segment.end <= head['end'] + tolerance:
            excluded.append(segment.model_dump())
        elif segment.start < head['end'] - tolerance:
            raise StageError('SOURCE_AUDIO_HEAD_INVALID', '句段跨越已确认片头边界，请先校对真实分段；没有裁剪文字', 'transcribe')
        else:
            active.append(segment.model_copy(update={'id': len(active)+1}))
    if not active:
        raise StageError('SOURCE_AUDIO_HEAD_INVALID', '片头确认覆盖全部识别正文，未发布空转写', 'transcribe')
    ctx.emit({'type': 'log', 'level': 'info', 'message':
        f"按用户明确确认：0–{head['end']:.3f}s保留片头原声，{len(excluded)}个识别段不翻译、不配音、不生成字幕；原响应保留"})
    return active, {**head, 'excluded_segments': excluded,
        'policy': 'explicit_user_intro_filter_whole_cues_not_asr_rewrite'}


def finalize_source_audio_head(ctx, prepared, result):
    from yt2zh.stages import align
    head = validate_source_audio_head(ctx.job_dir, ctx.options, ctx.is_canceled)
    if head is None: return result
    align._check_preparation(ctx, prepared)
    source = review._safe_relative(ctx.job_dir, '01_source.wav')
    target = review._safe_relative(ctx.job_dir, '06_dubbed.wav')
    document = review._safe_relative(ctx.job_dir, '06_aligned.json')
    stamps = {p: align._input_stamp(p) for p in (source, target, document)}
    sr, narration = wavutil.read_wav(target)
    source_sr, original = wavutil.read_wav(source)
    if source_sr != sr: original = wavutil.resample_speed(original, source_sr/sr)
    end = round(head['end'] * sr)
    artifact = review.read_json(document)
    if sr != wavutil.DEFAULT_SR or not 0 < end < len(narration) or end > len(original):
        raise StageError('ALIGN_FAILED', '片头与完整输出PCM帧数不匹配，未裁剪或覆盖', 'align')
    for segment in artifact['segments']:
        if (segment['start'] < head['end'] - .5/source_sr
                or segment.get('rendered_start') is None
                or round(segment['rendered_start'] * sr) < end):
            raise StageError('ALIGN_FAILED', '正文或配音越过已确认片头边界，未覆盖原声', 'align')
    narration[:end] = original[:end]
    digest = hashlib.sha256(original[:end].tobytes()).hexdigest()
    artifact['_source_audio_head'] = {**head, 'policy': 'original_source_pcm_intro_passthrough',
        'render_sample_rate': sr, 'render_head_frames': end, 'render_full_frames': len(narration),
        'head_pcm_sha256': digest, 'source_audio_resampled': source_sr != sr,
        'scope': 'explicit_user_confirmation_not_automatic_speech_detection'}
    fd, name = tempfile.mkstemp(prefix='.source-head-', suffix='.wav', dir=ctx.job_dir)
    os.close(fd); temporary = Path(name)
    try:
        wavutil.write_wav(temporary, narration, sr)
        align._check_preparation(ctx, prepared)
        if (head != validate_source_audio_head(ctx.job_dir, ctx.options, ctx.is_canceled)
                or any(align._input_stamp(p) != stamp for p, stamp in stamps.items())):
            raise StageError('ALIGN_FAILED', '片头源或生成配置在发布期间变化，未覆盖产物', 'align')
        if ctx.is_canceled(): raise JobCanceledError()
        review._safe_relative(ctx.job_dir, target.name)
        review._safe_relative(ctx.job_dir, document.name)
        os.replace(temporary, target)
        review.atomic_json(document, artifact)
    finally: temporary.unlink(missing_ok=True)
    ctx.emit({'type': 'log', 'level': 'info', 'message':
        f"按用户明确确认：0–{end/sr:.3f}s逐帧保留片头原声，无配音或字幕"})
    return result.model_copy(update={'summary': result.summary+'；用户确认的片头保留原声'})
