#!/usr/bin/env python3
"""Offline, hash-bound audio regression. Never loads a model or sends a request.

Separate PCM integrity, an ASR hypothesis comparison and human listening. A
matching hypothesis is not semantic/voice certification; listening confirmation
never turns a different ASR hypothesis into an automated pass.
"""
from __future__ import annotations

import argparse
from array import array
import hashlib
import json
import math
from pathlib import Path
import sys
import unicodedata
import wave

MAX_FILE = 128 * 1024 * 1024
MAX_TEXT = 4096


def sha256(path: Path) -> str:
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def bound_file(base: Path, value: dict, limit: int) -> Path:
    if not isinstance(value, dict) or set(value) != {'path', 'sha256'}:
        raise ValueError('file binding requires path and sha256')
    name, digest = value['path'], value['sha256']
    if not isinstance(name, str) or not name or not isinstance(digest, str) or len(digest) != 64:
        raise ValueError('invalid file binding')
    path = Path(name)
    if not path.is_absolute():
        path = base / path
    if any(parent.is_symlink() for parent in (path, *path.parents)):
        raise ValueError('symlink input is not a fixed regression source')
    if not path.is_file() or not 0 < path.stat().st_size <= limit or sha256(path) != digest:
        raise ValueError('missing, oversized or changed regression input')
    return path


def pcm_evidence(path: Path) -> dict:
    digest = hashlib.sha256()
    frames = energy = peak = clipped = 0
    with wave.open(str(path), 'rb') as stream:
        rate, declared = stream.getframerate(), stream.getnframes()
        if (stream.getnchannels() != 1 or stream.getsampwidth() != 2
                or stream.getcomptype() != 'NONE' or not 8000 <= rate <= 96000 or declared <= 0):
            raise ValueError('requires nonempty mono PCM16 WAV')
        while data := stream.readframes(32768):
            if len(data) % 2:
                raise ValueError('partial PCM sample')
            digest.update(data)
            samples = array('h', data)
            if sys.byteorder != 'little':
                samples.byteswap()
            frames += len(samples)
            energy += sum(sample * sample for sample in samples)
            peak = max(peak, max(abs(sample) for sample in samples))
            clipped += sum(sample in (-32768, 32767) for sample in samples)
    if frames != declared:
        raise ValueError('WAV payload does not cover declared frames')
    return {'sample_rate': rate, 'frames': frames, 'duration_seconds': frames / rate,
            'pcm_sha256': digest.hexdigest(), 'rms': math.sqrt(energy / frames) / 32768,
            'peak': peak / 32768, 'full_scale_samples': clipped,
            'all_zero': peak == 0, 'scope': 'PCM_integrity_not_speech_or_voice_quality'}


def normalized(text: str) -> str:
    if not isinstance(text, str) or len(text) > MAX_TEXT or '\0' in text:
        raise ValueError('invalid or oversized comparison text')
    return ''.join(c for c in unicodedata.normalize('NFKC', text).casefold() if c.isalnum())


def text_comparison(expected: str, observed: str) -> dict:
    left, right = normalized(expected), normalized(observed)
    if not left:
        raise ValueError('an empty transcript is not a speech-content reference')
    previous = list(range(len(right) + 1))
    for row, a in enumerate(left, 1):
        current = [row]
        for col, b in enumerate(right, 1):
            current.append(min(current[-1] + 1, previous[col] + 1,
                               previous[col - 1] + (a != b)))
        previous = current
    distance = previous[-1]
    return {'status': 'hypothesis_match' if distance == 0 else 'text_difference_requires_review',
            'edit_distance': distance, 'reference_units': len(left), 'observed_units': len(right),
            'character_error_rate': distance / len(left),
            'normalization': 'NFKC_casefold_alphanumeric_no_semantic_rewriting',
            'scope': 'hypothesis_comparison_not_semantic_or_voice_certification'}


def evaluate_case(base: Path, case: dict) -> dict:
    allowed = {'id', 'audio', 'purpose', 'expected', 'observation', 'listening'}
    if not isinstance(case, dict) or set(case) - allowed:
        raise ValueError('unknown case fields')
    if not isinstance(case.get('id'), str) or not case['id'] or len(case['id']) > 100:
        raise ValueError('invalid case id')
    if case.get('purpose') not in {'speech', 'user_confirmed_keep_original'}:
        raise ValueError('invalid case purpose')
    path = bound_file(base, case.get('audio'), MAX_FILE)
    result = {'id': case['id'], 'purpose': case['purpose'],
              'audio_sha256': case['audio']['sha256'], 'pcm': pcm_evidence(path),
              'content': {'status': 'not_run'}, 'listening': {'status': 'not_confirmed'}}
    expected = case.get('expected')
    if expected is not None:
        if (not isinstance(expected, dict) or set(expected) != {'text', 'origin'}
                or expected['origin'] not in {'reviewed_transcript', 'user_listening_reference'}):
            raise ValueError('expected text must declare its provenance')
        if not normalized(expected['text']):
            raise ValueError('empty expected text')
        result['expected_origin'] = expected['origin']
    observation = case.get('observation')
    if observation is not None:
        if case['purpose'] != 'speech' or expected is None:
            raise ValueError('ASR comparison requires a speech reference')
        if (not isinstance(observation, dict) or set(observation) != {'path', 'sha256', 'audio_sha256'}
                or observation['audio_sha256'] != result['audio_sha256']):
            raise ValueError('observation must be bound to this audio')
        raw_path = bound_file(base, {key: observation[key] for key in ('path', 'sha256')}, 4 * 1024 * 1024)
        raw_bytes = raw_path.read_bytes()
        if hashlib.sha256(raw_bytes).hexdigest() != observation['sha256']:
            raise ValueError('observation changed during evaluation')
        raw = json.loads(raw_bytes)
        if not isinstance(raw, dict):
            raise ValueError('ASR response must be an object')
        if raw.get('finish_reason') != 'stop' or raw.get('incomplete') is True:
            result['content'] = {'status': 'incomplete_or_unknown_response'}
        else:
            result['content'] = text_comparison(expected['text'], raw.get('text'))
        result['observation_sha256'] = observation['sha256']
    listening = case.get('listening')
    if listening is not None:
        if (not isinstance(listening, dict) or set(listening) != {'audio_sha256', 'verdict'}
                or listening['audio_sha256'] != result['audio_sha256']
                or listening['verdict'] not in {'clear_basic_content_correct', 'keep_original_no_dubbing'}
                or (case['purpose'] == 'user_confirmed_keep_original') != (listening['verdict'] == 'keep_original_no_dubbing')):
            raise ValueError('listening evidence must match this audio and purpose')
        result['listening'] = {'status': 'user_confirmed', **listening}
    if case['purpose'] == 'user_confirmed_keep_original' and listening is None:
        raise ValueError('keep-original case requires explicit user confirmation')
    if sha256(path) != result['audio_sha256']:
        raise ValueError('audio changed during evaluation')
    return result


def evaluate_manifest(path: Path) -> dict:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError('invalid manifest')
    manifest_hash = sha256(path)
    value = json.loads(path.read_text())
    if (not isinstance(value, dict) or set(value) != {'schema', 'cases'} or type(value['schema']) is not int or value['schema'] != 1
            or not isinstance(value['cases'], list) or not 1 <= len(value['cases']) <= 100):
        raise ValueError('invalid manifest schema')
    results = [evaluate_case(path.parent, case) for case in value['cases']]
    if len({r['id'] for r in results}) != len(results):
        raise ValueError('duplicate case id')
    if sha256(path) != manifest_hash:
        raise ValueError('manifest changed during evaluation')
    review = [r['id'] for r in results if r['purpose'] == 'speech' and
              (r['content']['status'] != 'hypothesis_match' or r['pcm']['all_zero'])]
    return {'schema': 1, 'status': 'review_required' if review else 'checks_completed',
            'scope': 'offline_regression_not_inference_or_semantic_certification',
            'observation_binding': 'manifest_declares_audio_provenance_not_remote_attestation',
            'manifest_sha256': manifest_hash, 'tool_sha256': sha256(Path(__file__)),
            'inference_requests': 0, 'review_case_ids': review, 'cases': results}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    result = evaluate_manifest(args.manifest)
    # Do not overwrite previous evidence. A review-required exit is distinct
    # from malformed input (exception) and from a completed text comparison.
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    print(json.dumps({'status': result['status'], 'cases': len(result['cases']),
                      'review_case_ids': result['review_case_ids']}, ensure_ascii=False))
    return 2 if result['review_case_ids'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
