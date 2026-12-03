"""Explicit user-confirmed non-speech tail, bound to original source bytes.

This is not VAD, ASR no_text, music detection or an arbitrary-range editor.
The full source remains immutable. Only a temporary narration prefix is made.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import stat
import tempfile
import wave

from yt2zh import review
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.generation_identity import file_digest
from yt2zh.media_inspection import MEDIA_SUFFIXES
from yt2zh.schemas import SourceAudioTail


def _cancel(is_canceled):
    if is_canceled is not None and is_canceled():
        raise JobCanceledError()


def _fail(message):
    raise StageError('SOURCE_AUDIO_TAIL_INVALID', message)


def _job(job_dir):
    job = Path(job_dir).absolute()
    for path in (job, *job.parents):
        if path.is_symlink():
            _fail('人工确认尾段的任务路径包含符号链接，未读取或更改源素材')
    if not job.is_dir():
        _fail('人工确认尾段缺少有效任务目录')
    return job


def _stamp(path):
    info = review._regular(path)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _selected_pcm(job, source_wav):
    path = Path(source_wav).absolute()
    try:
        relative = path.relative_to(job)
    except ValueError:
        _fail('人工确认尾段的完整PCM不在当前任务内')
    return review._safe_relative(job, relative.as_posix())


def _original_media(job):
    candidates = [path for path in job.glob('01_source.*') if path.suffix.lower() in MEDIA_SUFFIXES]
    compressed = [path for path in candidates if path.suffix.lower() != '.wav']
    candidates = compressed or candidates
    if len(candidates) != 1:
        _fail('人工确认尾段无法绑定唯一原始媒体，未猜测或选择另一素材')
    return review._safe_relative(job, candidates[0].name)


def _complete_pcm(path, is_canceled):
    with wave.open(str(path), 'rb') as source:
        rate, frames = source.getframerate(), source.getnframes()
        if (source.getnchannels() != 1 or source.getsampwidth() != 2 or rate <= 0
                or frames <= 0 or source.getcomptype() != 'NONE'):
            _fail('人工确认尾段需要完整、非空的单声道PCM16音轨')
        remaining = frames
        while remaining:
            _cancel(is_canceled)
            raw = source.readframes(min(65536, remaining))
            if not raw or len(raw) % 2 or len(raw)//2 > remaining:
                _fail('人工确认尾段的完整PCM已截断，未创建配音前缀')
            remaining -= len(raw)//2
    return rate, frames


def _validated(job_dir, options, source_wav, is_canceled):
    configured = options.source_audio_tail
    if configured is None:
        return None
    _cancel(is_canceled)
    try:
        tail = SourceAudioTail.model_validate(configured.model_dump() if isinstance(configured, SourceAudioTail) else configured)
        job = _job(job_dir)
        pcm = _selected_pcm(job, source_wav)
        media = _original_media(job)
        stamps = {path: _stamp(path) for path in {media, pcm}}
        source_hash = file_digest(media)
        _cancel(is_canceled)
        if source_hash != tail.source_sha256:
            _fail('人工确认尾段与实际源媒体SHA256不匹配，未跳过任何音频')
        rate, full_frames = _complete_pcm(pcm, is_canceled)
        speech_frames = round(tail.start * rate)
        if not 0 <= tail.start < full_frames/rate or not 0 < speech_frames < full_frames:
            _fail('人工确认尾段起点越界或不能保留有效的语音前缀')
        pcm_hash = file_digest(pcm)
        _cancel(is_canceled)
        if any(_stamp(path) != expected for path, expected in stamps.items()):
            _fail('人工确认尾段校验期间源文件发生变化，未跳过任何音频')
        metadata = {'schema': 1, 'kind': tail.kind, 'confirmation': 'explicit_user',
                    'source_sha256': source_hash, 'source_media': media.name,
                    'source_wav_sha256': pcm_hash, 'source_wav': pcm.relative_to(job).as_posix(),
                    'requested_start': tail.start, 'start': speech_frames/rate, 'end': full_frames/rate,
                    'full_frames': full_frames, 'speech_frames': speech_frames, 'sr': rate}
        return job, pcm, metadata, stamps
    except (JobCanceledError, StageError):
        raise
    except (OSError, ValueError, TypeError, EOFError, wave.Error, review.ReviewError):
        _fail('人工确认尾段的配置、源路径或完整PCM无效，未跳过任何音频')


def validate_source_audio_tail(job_dir, options, source_wav, *, is_canceled=None):
    """Read-only validation. None config returns None without filesystem I/O."""
    result = _validated(job_dir, options, source_wav, is_canceled)
    return result[2] if result is not None else None


def _recheck(job, stamps, is_canceled):
    _cancel(is_canceled)
    try:
        _job(job)
        if any(_stamp(review._safe_relative(job, path.relative_to(job).as_posix())) != expected
               for path, expected in stamps.items()):
            _fail('创建或使用配音前缀期间源文件发生变化，未确认新结果')
    except (OSError, ValueError, review.ReviewError):
        _fail('创建或使用配音前缀期间源路径发生变化，未确认新结果')


@contextmanager
def temporary_speech_source(job_dir, options, source_wav, *, is_canceled=None):
    """Yield (prefix_path, metadata); keep full media/PCM unchanged.

    The private directory is unique, while the inner filename is stable because
    multipart inference identity includes the basename. Ordinary resume must
    not evade a prior unknown request by changing a temporary filename.
    """
    validated = _validated(job_dir, options, source_wav, is_canceled)
    if validated is None:
        yield Path(source_wav), None
        return
    job, pcm, metadata, stamps = validated
    try:
        folder = review._safe_relative(job, '03_asr_cache')
        if folder.exists() and not folder.is_dir():
            _fail('配音前缀缓存路径不是安全目录')
        folder.mkdir(mode=0o700, exist_ok=True)
        private = Path(tempfile.mkdtemp(prefix='.speech-prefix-', dir=folder))
    except (OSError, ValueError, review.ReviewError):
        _fail('配音前缀缓存路径不安全或不可写，未提交推理')
    private_identity = (private.stat().st_dev, private.stat().st_ino)
    prefix = private/'speech_source.wav'
    identity = None
    try:
        _recheck(job, stamps, is_canceled)
        descriptor = os.open(prefix, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
        info = os.fstat(descriptor)
        identity = info.st_dev, info.st_ino
        with os.fdopen(descriptor, 'wb') as destination:
            with wave.open(str(pcm), 'rb') as source, wave.open(destination, 'wb') as target:
                if (source.getnchannels() != 1 or source.getsampwidth() != 2
                        or source.getframerate() != metadata['sr'] or source.getnframes() != metadata['full_frames']):
                    _fail('完整PCM格式在创建配音前缀前发生变化')
                target.setparams((1, 2, metadata['sr'], 0, 'NONE', 'not compressed'))
                remaining = metadata['speech_frames']
                while remaining:
                    _cancel(is_canceled)
                    raw = source.readframes(min(65536, remaining))
                    if not raw or len(raw)%2 or len(raw)//2 > remaining:
                        _fail('创建配音前缀时PCM不完整，未提交推理')
                    target.writeframesraw(raw)
                    remaining -= len(raw)//2
            destination.flush(); os.fsync(destination.fileno())
        _recheck(job, stamps, is_canceled)
        yield prefix, metadata
        _recheck(job, stamps, is_canceled)
    finally:
        # Never recursively clean a caller's tree or a substituted path.
        try:
            current = private.lstat()
            if stat.S_ISDIR(current.st_mode) and (current.st_dev, current.st_ino) == private_identity:
                if prefix.exists() or prefix.is_symlink():
                    current_file = prefix.lstat()
                    if stat.S_ISREG(current_file.st_mode) and (current_file.st_dev, current_file.st_ino) == identity:
                        prefix.unlink()
                try: private.rmdir()
                except OSError: pass
        except FileNotFoundError:
            pass
