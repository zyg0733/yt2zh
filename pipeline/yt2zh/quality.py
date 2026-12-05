"""Output structural/signal checks. NOT speech accuracy or listening certification.

Reports are atomic, revision-bound and included in mux receipts. GET does not
re-probe or reinterpret media. Unavailable evidence stays unknown; warnings
require per-report consent; missing speech/truncation cannot be acknowledged away.
"""
from __future__ import annotations
from array import array
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import wave
from yt2zh.errors import JobCanceledError
from yt2zh import review
from yt2zh.schemas import AlignArtifact, MuxOutputsArtifact
from yt2zh import subtitles

REPORT = '07_quality.json'
POLICY = 'structural_signal_v1'
MAX_ISSUES = 1000
# Thresholds are engineering heuristics, not loudness compliance specifications.
CLIPPED_FRACTION_WARNING = 0.005
# In subtitle-stream order. The original language can vary by task.
SOFT_SUBTITLE_TRACKS = (('zho', '中文', 1), ('mul', '原文与中文', 0))
SEVERITIES = {
    'TTS_SILENCE_FALLBACK':'blocker', 'TTS_SILENT_AUDIO':'blocker',
    'TTS_CACHE_UNVERIFIED':'unknown', 'VOICE_REFERENCE_UNAVAILABLE':'warning',
    'ASR_TIMING_ESTIMATED':'warning',
    'ALIGNMENT_GROUPED_TOKENS':'warning',
    'ALIGNMENT_PHRASE_TIMING':'warning',
    'ALIGNMENT_TIMESTAMP_PROJECTED':'warning',
    'ASR_LOCAL_RECOVERED':'warning',
    'ASR_CONTEXT_DISAGREEMENT':'warning',
    'ALIGN_ESTIMATED_REFLOW':'warning',
    'ALIGN_WINDOW_REFLOW':'warning',
    'ALIGN_REWRITE_FAILED':'warning', 'ALIGN_REWRITTEN':'warning',
    'ALIGN_PITCH_SHIFT':'warning', 'ALIGN_BORROWED_PAUSE':'warning',
    'ALIGN_TRUNCATED':'blocker', 'SUBTITLE_INVALID_INTERVAL':'blocker',
    'SUBTITLE_EMPTY_TRANSLATION':'blocker', 'SUBTITLE_INTERVAL_ADJUSTED':'warning',
    'SUBTITLE_INVALID':'blocker', 'NO_SPEECH_SEGMENTS':'blocker',
    'SUBTITLE_EMBEDDED_MISSING':'blocker', 'SUBTITLE_EMBEDDED_UNVERIFIED':'unknown',
    'OUTPUT_FORMAT_FALLBACK':'warning', 'BACKGROUND_OMITTED':'warning',
    'MEDIA_INVALID':'blocker', 'MEDIA_MISSING_AUDIO':'blocker',
    'MEDIA_MISSING_VIDEO':'blocker', 'MEDIA_DURATION_MISMATCH':'blocker',
    'MEDIA_PROBE_UNAVAILABLE':'unknown', 'MEDIA_PROBE_TIMEOUT':'unknown',
    'MEDIA_TIMING_UNKNOWN':'unknown', 'MEDIA_START_OFFSET':'blocker', 'PCM_INVALID':'blocker',
    'PCM_SILENT':'blocker', 'PCM_POSSIBLE_CLIPPING':'warning',
}


def flag(seg, code: str) -> None:
    if code not in seg.quality_flags: seg.quality_flags.append(code)


def audio_stats(path: Path, is_canceled=None) -> dict:
    """Bounded-memory PCM16 scan. Reject truncated headers instead of trusting nframes."""
    review._regular(path)
    with wave.open(str(path), 'rb') as handle:
        rate, channels, width = handle.getframerate(), handle.getnchannels(), handle.getsampwidth()
        expected = handle.getnframes() * channels
        if width != 2 or channels < 1 or rate <= 0 or expected <= 0:
            raise ValueError('expected non-empty PCM16')
        count, squares, peak, clipped = 0, 0, 0, 0
        while chunk := handle.readframes(65536):
            if is_canceled is not None and is_canceled(): raise JobCanceledError()
            samples = array('h'); samples.frombytes(chunk)
            if sys.byteorder != 'little': samples.byteswap()
            count += len(samples)
            squares += sum(x*x for x in samples)
            peak = max(peak, max(map(abs, samples), default=0))
            clipped += sum(x >= 32767 or x <= -32768 for x in samples)
        if count != expected: raise ValueError('truncated PCM')
        return dict(duration=count / (channels*rate), sample_rate=rate, channels=channels,
                    rms=math.sqrt(squares/count), peak=peak, clipped_fraction=clipped/count)


def cache_receipt(path: Path, seg, text: str, generation: str | None = None,
                  *, segment_key: str | None = None) -> None:
    value = {
        'schema':1, 'text_sha256':hashlib.sha256(text.encode()).hexdigest(),
        'generation':generation,
        'audio':review.stamp(path.parent, path.name),
        'tts_status':seg.tts_status, 'quality_flags':seg.quality_flags}
    if segment_key is not None:
        value['segment_key'] = segment_key
    review.atomic_json(path.with_suffix('.quality.json'), value)


def cache_current(path: Path, text: str, generation: str | None = None) -> bool:
    try:
        data = review.read_json(path.with_suffix('.quality.json'))
        return bool(data.get('schema') == 1 and data.get('generation') == generation
                    and data.get('text_sha256') == hashlib.sha256(text.encode()).hexdigest()
                    and data.get('audio') == review.stamp(path.parent, path.name)
                    and data.get('tts_status') in ('generated', 'silence_fallback')
                    and isinstance(data.get('quality_flags'), list)
                    and all(isinstance(code, str) and code in SEVERITIES for code in data['quality_flags']))
    except (OSError, ValueError, review.ReviewError):
        return False


def restore_cache(path: Path, seg, text: str, generation: str | None = None) -> None:
    try:
        data = review.read_json(path.with_suffix('.quality.json'))
        if (data.get('schema') != 1 or data.get('text_sha256') != hashlib.sha256(text.encode()).hexdigest()
                or data.get('generation') != generation
                or data.get('audio') != review.stamp(path.parent, path.name)
                or data.get('tts_status') not in ('generated','silence_fallback','cached_unverified')
                or not isinstance(data.get('quality_flags'), list)
                or any(not isinstance(x, str) or x not in SEVERITIES for x in data['quality_flags'])):
            raise ValueError('cache provenance mismatch')
        seg.tts_status = data['tts_status']
        for code in data['quality_flags']: flag(seg, code)
    except (OSError, ValueError, review.ReviewError):
        seg.tts_status = 'cached_unverified'; flag(seg, 'TTS_CACHE_UNVERIFIED')
    if seg.tts_status == 'silence_fallback': flag(seg, 'TTS_SILENCE_FALLBACK')


def _finite(value) -> float | None:
    try:
        number=float(value)
        return number if math.isfinite(number) else None
    except (ValueError,TypeError): return None


def _positive(value) -> float | None:
    try:
        result=float(value)
        return result if math.isfinite(result) and result > 0 else None
    except (ValueError, TypeError): return None


def probe_media(path: Path) -> tuple[dict, list[str]]:
    review._regular(path)
    if path.suffix == '.wav':
        try:
            stats=audio_stats(path)
            return dict(audio_duration=stats['duration'],video_duration=None,
                        audio_start=0.0, video_start=None,
                        sample_rate=stats['sample_rate'],channels=stats['channels'],has_audio=True,has_video=False), []
        except (ValueError, OSError, EOFError, wave.Error): return {}, ['MEDIA_INVALID']
    exe=shutil.which('ffprobe')
    if not exe: return {}, ['MEDIA_PROBE_UNAVAILABLE']
    fields='format=duration,format_name:stream=codec_type,codec_name,nb_frames,start_time,duration,sample_rate,channels,width,height'
    if path.suffix == '.mp4':
        fields += ',extradata_size:stream_disposition=default:stream_tags=language,handler_name'
    args=[exe,'-v','error','-protocol_whitelist','file,pipe','-show_entries',fields,'-of','json',str(path.resolve())]
    # Only recognize our expected subtitle labels. Do not store arbitrary metadata.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        try:
            result=subprocess.run(args,stdout=stdout,stderr=stderr,timeout=20)
        except subprocess.TimeoutExpired: return {}, ['MEDIA_PROBE_TIMEOUT']
        except OSError: return {}, ['MEDIA_PROBE_UNAVAILABLE']
        if result.returncode != 0 or stdout.tell() > 2*1024*1024: return {}, ['MEDIA_INVALID']
        stdout.seek(0)
        try:
            data=json.load(stdout)
            streams=data['streams']
            if not isinstance(streams,list) or len(streams)>100: raise ValueError('streams')
            audio=next((s for s in streams if s.get('codec_type')=='audio'),None)
            video=next((s for s in streams if s.get('codec_type')=='video'),None)
            captions=[]
            for stream in streams:
                if stream.get('codec_type') != 'subtitle':
                    continue
                tags = stream.get('tags', {})
                caption = {'codec':stream.get('codec_name'), 'samples':_positive(stream.get('nb_frames')),
                           'style_bytes':stream.get('extradata_size'),
                           'default':stream.get('disposition', {}).get('default')}
                for language, title, _ in SOFT_SUBTITLE_TRACKS:
                    if tags.get('language') == language:
                        caption['language'] = language
                    if tags.get('handler_name') == title:
                        caption['title'] = title
                captions.append(caption)
            # Do not substitute container duration for a missing audio/video
            # duration: it can hide a truncated stream behind the other track.
            return dict(has_audio=audio is not None,has_video=video is not None,
                audio_duration=_positive(audio.get('duration')) if audio else None,
                video_duration=_positive(video.get('duration')) if video else None,
                audio_start=_finite(audio.get('start_time')) if audio else None,
                video_start=_finite(video.get('start_time')) if video else None,
                sample_rate=_positive(audio.get('sample_rate')) if audio else None,
                channels=_positive(audio.get('channels')) if audio else None,
                subtitle_streams=captions), []
        except (ValueError, KeyError, TypeError, AttributeError): return {}, ['MEDIA_INVALID']


def _status(issues: list[dict]) -> str:
    levels={i['severity'] for i in issues}
    if 'blocker' in levels: return 'blocked'
    if 'unknown' in levels: return 'unknown'
    return 'warning' if 'warning' in levels else 'pass'


def _verify_subtitle_files(job_dir: Path, expected: float, add, outputs: MuxOutputsArtifact,
                           *, cues=None, max_chars_per_line=20):
    cue_count = 0
    for key in ('srt_zh', 'srt_bilingual'):
        rel = getattr(outputs, key)
        try:
            if rel not in review.OUTPUT_NAMES:
                raise ValueError('invalid subtitle path')
            path = job_dir / rel
            if review._regular(path).st_size > review.MAX_JSON_BYTES:
                raise ValueError('subtitles too large')
            text = path.read_text(encoding='utf-8')
            count = subtitles.validate_srt(text, expected)
            if cues is not None and text != subtitles.serialize(cues, key == 'srt_bilingual', max_chars_per_line):
                raise ValueError('subtitle text or timing mismatch')
            cue_count = max(cue_count, count)
        except (OSError, ValueError, UnicodeError, review.ReviewError):
            add('SUBTITLE_INVALID')
    return cue_count


def generate_subtitle_report(job_dir: Path, options, cues: list[subtitles.Cue],
                             source_segments: int, issues: list[dict]) -> dict:
    """Qualify subtitle-only exports without consulting any audio or codec."""
    issues = list(issues)

    def add(code):
        item = dict(code=code, severity=SEVERITIES[code], stage='mux', segment_id=None)
        if item not in issues:
            issues.append(item)

    if not cues or len(cues) != source_segments:
        add('SUBTITLE_INVALID')
    expected = cues[-1].end_ms / 1000 if cues else 0
    outputs = MuxOutputsArtifact(srt_zh='07_subtitles.zh.srt', srt_bilingual='07_bilingual.srt')
    count = _verify_subtitle_files(job_dir, expected, add, outputs, cues=cues,
                                   max_chars_per_line=options.max_chars_per_line)
    files = {}
    for rel in (outputs.srt_zh, outputs.srt_bilingual):
        try:
            files[rel] = review.stamp(job_dir, rel)
        except (OSError, review.ReviewError):
            add('SUBTITLE_INVALID')
    report = dict(schema_version=1, policy=POLICY, revision=review.revision(job_dir), status=_status(issues),
                  issues=issues[:MAX_ISSUES], issue_count=len(issues), issues_truncated=len(issues)>MAX_ISSUES,
                  summary=dict(segments=source_segments, subtitle_cues=count, silence_fallbacks=0, truncated_segments=0),
                  media=dict(requested_format='srt', actual_format='srt', expected_duration=expected,
                             audio_duration=None, video_duration=None, has_audio=False, has_video=False,
                             subtitle_mode='subtitle_only'),
                  pcm={}, files=files, scope='structure_and_signal_not_semantic_or_perceptual')
    review.atomic_json(job_dir/REPORT, report)
    return report


def generate_report(job_dir: Path, options, aligned: AlignArtifact, outputs: MuxOutputsArtifact,
                    extra_issues: list[dict] | None = None, is_canceled=None) -> dict:
    if is_canceled is not None and is_canceled(): raise JobCanceledError()
    issues=[]
    def add(code, seg=None, stage='mux'):
        item=dict(code=code,severity=SEVERITIES.get(code,'unknown'),stage=stage,segment_id=seg.id if seg else None)
        if seg is not None:
            item.update(start=seg.rendered_start if seg.rendered_start is not None else seg.start,
                        end=seg.rendered_end if seg.rendered_end is not None else seg.end)
        if item not in issues: issues.append(item)
    for issue in extra_issues or []:
        if issue not in issues: issues.append(issue)
    if not aligned.segments: add('NO_SPEECH_SEGMENTS')
    for seg in aligned.segments:
        if seg.tts_status == 'silence_fallback': flag(seg,'TTS_SILENCE_FALLBACK')
        elif seg.tts_status != 'generated': flag(seg,'TTS_CACHE_UNVERIFIED')
        for code in seg.quality_flags:
            add(code,seg, 'synthesize' if code.startswith(('TTS','VOICE')) else 'align')
    try:
        stats=audio_stats(review._safe_relative(job_dir, aligned.dubbed_path), is_canceled)
        expected=stats['duration']
        if stats['peak']==0: add('PCM_SILENT')
        if stats['clipped_fraction'] >= CLIPPED_FRACTION_WARNING: add('PCM_POSSIBLE_CLIPPING')
        mixed=job_dir/'07_mixed.wav'
        if mixed.exists():
            mixed_stats=audio_stats(mixed,is_canceled)
            if mixed_stats['clipped_fraction'] >= CLIPPED_FRACTION_WARNING: add('PCM_POSSIBLE_CLIPPING')
    except (ValueError,OSError,EOFError,wave.Error,review.ReviewError):
        stats={};expected=_positive(aligned.duration) or 0;add('PCM_INVALID')
    media={};actual=None
    rel=outputs.video or outputs.audio
    if rel not in review.OUTPUT_NAMES: add('MEDIA_INVALID')
    else:
        actual=Path(rel).suffix.removeprefix('.')
        try: media, codes=probe_media(job_dir/rel)
        except (OSError,review.ReviewError): media,codes={},['MEDIA_INVALID']
        for code in codes: add(code)
        if not codes:
            if not media.get('has_audio'): add('MEDIA_MISSING_AUDIO')
            if outputs.video and not media.get('has_video'): add('MEDIA_MISSING_VIDEO')
            if getattr(options, 'embed_subtitles', False):
                tracks = media.get('subtitle_streams', [])
                labels = tuple((t.get('language'), t.get('title'), t.get('default')) for t in tracks)
                if labels != SOFT_SUBTITLE_TRACKS or any(t.get('codec') != 'mov_text'
                        or type(t.get('style_bytes')) is not int or t['style_bytes'] < 48 for t in tracks):
                    add('SUBTITLE_EMBEDDED_MISSING')
                elif any(t.get('samples') is None for t in tracks):
                    add('SUBTITLE_EMBEDDED_UNVERIFIED')
            for kind in ('audio','video') if outputs.video else ('audio',):
                origin=media.get(kind+'_start')
                if origin is None: add('MEDIA_TIMING_UNKNOWN')
                elif abs(origin) > 0.12: add('MEDIA_START_OFFSET')
                duration=media.get(kind+'_duration')
                if duration is None: add('MEDIA_TIMING_UNKNOWN')
                elif abs(duration-expected)>max(0.12, min(0.5, expected*0.01)):
                    add('MEDIA_DURATION_MISMATCH')
    if actual != options.output: add('OUTPUT_FORMAT_FALLBACK')
    cue_count=_verify_subtitle_files(job_dir, expected, add, outputs)
    media['subtitle_mode'] = ('burned' if getattr(options, 'burn_subtitles', False) else
                              'soft' if getattr(options, 'embed_subtitles', False) else 'sidecar')
    try: revision=review.revision(job_dir)
    except (OSError,review.ReviewError): revision=None
    files={}
    for rel in outputs.model_dump().values():
        if rel in review.OUTPUT_NAMES:
            try: files[rel]=review.stamp(job_dir,rel)
            except (OSError,review.ReviewError): add('MEDIA_INVALID')
    status=_status(issues)
    report=dict(schema_version=1,policy=POLICY,revision=revision,status=status,
        issues=issues[:MAX_ISSUES],issue_count=len(issues),issues_truncated=len(issues)>MAX_ISSUES,
        summary=dict(segments=len(aligned.segments),subtitle_cues=cue_count,
            silence_fallbacks=sum(s.tts_status=='silence_fallback' for s in aligned.segments),
            truncated_segments=sum('ALIGN_TRUNCATED' in s.quality_flags for s in aligned.segments)),
        media=dict(requested_format=options.output,actual_format=actual,expected_duration=expected,**media),
        pcm=stats,files=files,scope='structure_and_signal_not_semantic_or_perceptual')
    if is_canceled is not None and is_canceled(): raise JobCanceledError()
    review.atomic_json(job_dir/REPORT,report)
    return report


def get_quality(job_dir: Path, job_state: str = 'done') -> dict:
    unknown=dict(schema_version=1,status='unknown',export_allowed=False,requires_acknowledgement=False,
                 report_token=None,revision=None,issues=[],summary={},media={},issue_count=0,
                 issues_truncated=False,scope='structure_and_signal_not_semantic_or_perceptual')
    try:
        data=review.read_json(job_dir/REPORT)
        if (data.get('schema_version')!=1 or data.get('policy')!=POLICY
            or data.get('status') not in ('pass','warning','blocked','unknown')
            or not isinstance(data.get('issues'),list) or not isinstance(data.get('files'),dict)
            or not data['files'] or len(data['issues'])>MAX_ISSUES): return unknown
        for issue in data['issues']:
            if (not isinstance(issue,dict) or issue.get('code') not in SEVERITIES
                    or issue.get('severity') != SEVERITIES[issue['code']]): return unknown
        if not data.get('issues_truncated') and _status(data['issues']) != data['status']: return unknown
        if any(rel not in review.OUTPUT_NAMES or review.stamp(job_dir,rel)!=old for rel,old in data['files'].items()): return unknown
        if data.get('revision') != review.revision(job_dir): return unknown
        result=review.result_state(job_dir,job_state)
        # Verify the report is part of the successful mux receipt, not a loose
        # editable side file injected next to an old generation.
        receipt=review._receipt_data(job_dir)['stages'].get('mux',{})
        if (REPORT not in receipt.get('files',{}) or result['state']!='current'): return unknown
        return {key:data[key] for key in ('schema_version','status','revision','issues','summary','media',
                'issue_count','issues_truncated','scope')} | dict(report_token=review.digest(data),
                export_allowed=data['status'] in ('pass','warning'),requires_acknowledgement=data['status']=='warning')
    except (OSError,review.ReviewError,TypeError,KeyError,ValueError): return unknown


def guard_export(job_dir: Path, job_state: str, token: str | None, acknowledge: bool) -> None:
    report=get_quality(job_dir,job_state)
    if not report['export_allowed']:
        raise review.ReviewError('OUTPUT_QUALITY_BLOCKED','输出存在阻断问题或质量证据不可用；请检查报告并重新生成')
    # V7 compatibility: old clients may export only a checked, warning-free
    # current result. They cannot acknowledge a warning without its token.
    if token is not None and token!=report['report_token']:
        raise review.ReviewError('OUTPUT_QUALITY_CHANGED','质量报告已变化，请刷新后重新确认')
    if report['requires_acknowledgement'] and (token!=report['report_token'] or not acknowledge):
        raise review.ReviewError('OUTPUT_QUALITY_ACK_REQUIRED','存在降级警告；请检查当前报告并明确确认后导出')
