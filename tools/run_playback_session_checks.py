#!/usr/bin/env python3
"""Execute muted production AVPlayer with synthetic media; no model requests or audible output."""
from __future__ import annotations
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time
import native_development
import compiler_cache_retention as compiler_cache

ROOT = Path(__file__).resolve().parents[1]


def reference_processing_fixture(output: Path) -> dict:
    """Exercise the production pure preview on explicitly synthetic, owned PCM."""
    from array import array
    import math
    import wave

    sys.path.insert(0, str(ROOT / 'pipeline'))
    try:
        from yt2zh import reference_audio, reference_processing, reference_settings
        from yt2zh.schemas import JobOptions
    finally:
        sys.path.pop(0)
    source = output / 'reference-processing-input.wav'
    rate = 24_000
    values = array('h', (0 if i < 14_400 or i >= 86_400 else
                        round(2000 * math.sin(2 * math.pi * 660 * i / rate)) for i in range(96_000)))
    if sys.byteorder != 'little': values.byteswap()
    with wave.open(str(source), 'wb') as audio:
        audio.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        audio.writeframes(values.tobytes())
    folder = output / 'reference-preview-owned-task'
    folder.mkdir()
    options = JobOptions(mock=True, output='wav', clone_voice=True, voice_ref_path=str(source),
                         voice_ref_text='Synthetic tone fixture, not speech.')
    record = {'job_id': folder.name, 'state': 'done', 'options': options.model_dump()}
    (folder / 'job.json').write_text(json.dumps(record, ensure_ascii=False) + '\n')

    def inventory():
        return {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_ino,
                         p.stat().st_mtime_ns, p.stat().st_ctime_ns) for p in folder.iterdir() if p.is_file()}
    before = inventory()
    source_before = hashlib.sha256(source.read_bytes()).hexdigest()
    selection = reference_audio.inspect_reference(str(source), start_frame=0, end_frame=96_000)
    candidate = reference_processing.preview(folder, record,
        expected_token=reference_settings.get_settings(folder, record)['token'], source=str(source),
        start_frame=0, end_frame=96_000, text=options.voice_ref_text,
        selection_token=selection['selection']['token'],
        recipe={'version': 1, 'normalize_peak': True, 'trim_edges': True})
    assert before == inventory() and hashlib.sha256(source.read_bytes()).hexdigest() == source_before
    assert candidate['changes_audio'] and candidate['removed_start_frames'] > 0 and candidate['removed_end_frames'] > 0
    target = output / 'reference-processing-preview.json'
    target.write_text(json.dumps(candidate, ensure_ascii=False, indent=2, allow_nan=False) + '\n')
    return {'scope': 'production_pure_DSP_with_owned_synthetic_tone_NOT_speech_or_models_or_UI',
            'preview_json_sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
            'original_input_sha256': source_before, 'task_bytes_and_stat_unchanged': True,
            'original': {k: v for k, v in candidate['original'].items() if k != 'wav_base64'},
            'processed': {k: v for k, v in candidate['processed'].items() if k != 'wav_base64'},
            'removed_start_frames': candidate['removed_start_frames'], 'removed_end_frames': candidate['removed_end_frames'],
            'gain_db': candidate['gain_db'], 'model_requests': 0}


@compiler_cache.managed_entry
def run(output: Path) -> tuple[dict, int]:
    if not output.is_absolute() or output.exists():
        raise ValueError('a new absolute evidence directory is required')
    output.mkdir(parents=True)
    identity = native_development.current_identity(ROOT)
    result = {'schema': 1, 'scope': 'synthetic_local_AVPlayer_NOT_models_or_native_UI',
              'source_identity': identity, 'started_at': datetime.now(timezone.utc).isoformat(),
              'platform': platform.system() + ' ' + platform.machine(), 'steps': []}

    cache_session = None

    def finish(status: str, code: int, reason: str | None = None) -> tuple[dict, int]:
        if cache_session is not None:
            try:
                result["compiler_cache"] = cache_session.finish(success=code == 0)
                if result["compiler_cache"]["status"] == "REVIEW_REQUIRED":
                    result["behavior_status"] = status
                    status, code = "FAIL", 1
                    result["reason"] = "compiler cache retention requires review"
            except (OSError, ValueError, KeyError) as error:
                status, code = "FAIL", 1
                result["compiler_cache"] = {"status": "REVIEW_REQUIRED", "reason": str(error)}
        result['status'] = status
        if reason: result['reason'] = reason
        result['finished_at'] = datetime.now(timezone.utc).isoformat()
        (output / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        return result, code

    def execute(name: str, command: list[str], timeout: int = 120) -> bool:
        started = time.monotonic()
        try:
            if cache_session is not None: cache_session.checkpoint()
            value = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
                                   pass_fds=cache_session.pass_fds if cache_session else ())
            text = value.stdout.decode('utf-8', errors='replace'); code = value.returncode
            if cache_session is not None and code < 0: cache_session.uncertain = True
        except subprocess.TimeoutExpired as error:
            if cache_session is not None: cache_session.uncertain = True
            text = (error.stdout or b'').decode('utf-8', errors='replace'); code = 124
        (output / (name + '.log')).write_text(text)
        result['steps'].append({'name': name, 'command': command, 'exit_code': code,
                                'seconds': round(time.monotonic() - started, 3), 'log': name + '.log'})
        if cache_session is not None: cache_session.checkpoint()
        return code == 0

    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        return finish('NOT_RUN', 2, 'requires actual macOS arm64 AVFoundation')
    swift = shutil.which('swiftc')
    ffmpeg = ROOT / 'app/yt2zh/Resources/python-runtime/bin/ffmpeg'
    if not swift or not ffmpeg.is_file() or not os.access(ffmpeg, os.X_OK):
        return finish('NOT_RUN', 2, 'requires Swift compiler and bundled FFmpeg; no user-bin fallback')
    cache_session = compiler_cache.Session(ROOT, output, 'swift', compiler=swift, context='arm64-apple-macosx15.0-playback')
    result['ffmpeg_sha256'] = hashlib.sha256(ffmpeg.read_bytes()).hexdigest()
    source = output / 'source.mp4'; dubbed = output / 'dubbed.wav'
    if not execute('source', [str(ffmpeg), '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i', 'testsrc2=duration=4:size=320x180:rate=30', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=4', '-c:v', 'h264_videotoolbox', '-allow_sw', '1', '-c:a', 'aac', '-shortest', '-n', str(source)]):
        return finish('FAIL', 1, 'synthetic H264/AAC encoding failed; evidence retained')
    if not execute('dubbed', [str(ffmpeg), '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i', 'sine=frequency=880:duration=4', '-c:a', 'pcm_s16le', '-n', str(dubbed)]):
        return finish('FAIL', 1, 'synthetic PCM encoding failed')
    try:
        result['reference_processing_fixture'] = reference_processing_fixture(output)
    except Exception as error:
        return finish('FAIL', 1, 'production reference DSP fixture failed: ' + type(error).__name__ + ': ' + str(error))
    sources = [str(path) for folder in ('Core', 'Models') for path in sorted((ROOT / 'app/yt2zh' / folder).glob('*.swift'))]
    executable = output / 'playback-checks'
    command = [swift, '-swift-version', '6', '-target', 'arm64-apple-macosx15.0', '-module-cache-path', str(cache_session.module_cache)] + sources + [str(ROOT / 'app/yt2zh/Services/SidecarClient.swift'), str(ROOT / 'app/yt2zh/Services/PlaybackSession.swift'), str(ROOT / 'app/yt2zh/Services/ReferencePreviewFiles.swift'), str(ROOT / 'tools/playback_session_checks.swift'), '-o', str(executable)]
    if not execute('compile', command): return finish('FAIL', 1, 'production playback compilation failed')
    if not execute('behavior', [str(executable), str(output)], 60): return finish('FAIL', 1, 'actual AVPlayer behavior failed')
    report = json.loads((output / 'playback-report.json').read_text())
    result['behavior'] = report
    result['audio_output_muted'] = report.get('audio_output_muted') is True
    if not result['audio_output_muted'] or report.get('reference_processing_AB', {}).get('audio_output_muted') is not True:
        return finish('FAIL', 1, 'playback checks did not confirm muted output throughout playback and reference A/B')
    result['media'] = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in [source, dubbed]}
    if report.get('status') != 'PASS': return finish('FAIL', 1, 'experiment did not report PASS')
    if native_development.current_identity(ROOT) != identity: return finish('FAIL', 1, 'sources changed during playback checks')
    return finish('PASS', 0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    report, code = run(args.output)
    print(json.dumps(report, ensure_ascii=False))
    return code


if __name__ == '__main__': raise SystemExit(main())
