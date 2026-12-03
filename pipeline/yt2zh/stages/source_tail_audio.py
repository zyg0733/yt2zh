"""Restore an explicitly user-confirmed non-speech tail at its source position.

No ASR inference, silence classification, trimming, TTS writes or new cue is
performed here. Narration must already fit completely before the boundary.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile

from yt2zh import review, wavutil
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.source_audio_tail import validate_source_audio_tail


def finalize_source_audio_tail(ctx, prepared, result):
    from yt2zh.stages import align

    expected = prepared.source_audio_tail
    if expected is None:
        return result
    align._check_preparation(ctx, prepared)
    actual = validate_source_audio_tail(ctx.job_dir, ctx.options, prepared.source,
                                        is_canceled=ctx.is_canceled)
    if actual != expected:
        raise StageError('ALIGN_FAILED', '用户确认的原声尾段或源音频在对齐期间发生变化', 'align')
    source = review._safe_relative(ctx.job_dir, '01_source.wav')
    target = review._safe_relative(ctx.job_dir, '06_dubbed.wav')
    document_path = review._safe_relative(ctx.job_dir, '06_aligned.json')
    source_stamp = align._input_stamp(source)
    output_stamps = {path: align._input_stamp(path) for path in (target, document_path)}
    artifact = review.read_json(document_path)
    sr, narration = wavutil.read_wav(target)
    source_sr, original = wavutil.read_wav(source)
    if source_sr != sr:
        original = wavutil.resample_speed(original, source_sr / sr)
    speech_frames = round(expected['start'] * sr)
    if (sr != wavutil.DEFAULT_SR or speech_frames <= 0 or speech_frames >= len(original)
            or len(narration) != speech_frames
            or abs(len(original)/sr - expected['end']) > 1/sr + 1/source_sr):
        raise StageError('ALIGN_FAILED', '配音前段与完整原声帧边界不一致，未拼接或裁剪音频', 'align')
    for segment in artifact['segments']:
        end = segment.get('rendered_end')
        if (segment['end'] > speech_frames/sr + 1e-6 or end is None
                or round(end * sr) > speech_frames):
            raise StageError('ALIGN_FAILED', '配音或字幕越过用户确认的原声尾段起点，未覆盖原声', 'align')
    tail = original[speech_frames:]
    tail_digest = hashlib.sha256(tail.tobytes()).hexdigest()
    full_digest = hashlib.sha256(original.tobytes()).hexdigest()
    narration.extend(tail)
    if hashlib.sha256(narration[speech_frames:].tobytes()).hexdigest() != tail_digest:
        raise StageError('ALIGN_FAILED', '完整原声尾段校验失败，未发布音轨', 'align')
    artifact['duration'] = len(narration)/sr
    for key in ('_window_timing', '_estimated_timing'):
        if key in artifact:
            timing = artifact[key]
            if timing['capacity_frames'] != speech_frames:
                raise StageError('ALIGN_FAILED', '配音排布容量与原声尾段起点不一致', 'align')
            timing['narration_capacity_frames'] = speech_frames
            timing['capacity_frames'] = len(narration)
    artifact['_source_audio_tail'] = {
        **expected, 'confirmation': 'explicit_user', 'policy': 'original_source_pcm_tail_passthrough',
        'asr_input_path': expected['source_wav'],
        'asr_input_file_sha256': expected['source_wav_sha256'],
        'source_audio_path': '01_source.wav', 'source_audio_sample_rate': source_sr,
        'render_sample_rate': sr, 'render_speech_frames': speech_frames,
        'render_full_frames': len(narration), 'render_tail_frames': len(tail),
        'render_start': speech_frames/sr, 'render_end': len(narration)/sr,
        'source_canonical_pcm_sha256': full_digest, 'tail_pcm_sha256': tail_digest,
        'source_audio_file_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
        'source_audio_resampled': source_sr != sr,
        'scope': 'explicit_user_confirmation_not_automatic_speech_detection',
    }
    if ctx.is_canceled():
        raise JobCanceledError()
    descriptor, name = tempfile.mkstemp(prefix='.source-tail-', suffix='.wav', dir=ctx.job_dir)
    os.close(descriptor)
    temporary = Path(name)
    try:
        wavutil.write_wav(temporary, narration, sr)
        align._check_preparation(ctx, prepared)
        if align._input_stamp(source) != source_stamp or any(
                align._input_stamp(path) != stamp for path, stamp in output_stamps.items()):
            raise StageError('ALIGN_FAILED', '原声音轨或对齐产物在拼接期间发生变化，未覆盖产物', 'align')
        review._safe_relative(ctx.job_dir, '06_dubbed.wav')
        review._safe_relative(ctx.job_dir, '06_aligned.json')
        if ctx.is_canceled(): raise JobCanceledError()
        os.replace(temporary, target)
        review.atomic_json(document_path, artifact)
    finally:
        temporary.unlink(missing_ok=True)
    ctx.emit({'type': 'log', 'level': 'info', 'message':
              f"按用户明确确认：{speech_frames/sr:.3f}–{len(narration)/sr:.3f}s保留完整原声尾段，无新增配音或字幕"})
    return result.model_copy(update={'summary': result.summary + '；用户确认的尾段保留原声'})
