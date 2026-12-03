"""Offline regression must never promote a listening decision to an ASR pass."""
import importlib.util
import json
from pathlib import Path
import wave

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'tools/audio_regression.py'
spec = importlib.util.spec_from_file_location('audio_regression', SCRIPT)
regression = importlib.util.module_from_spec(spec)
spec.loader.exec_module(regression)


def fixture(tmp_path, *, observed='其实我不认为预训练本身是问题。', finish='stop'):
    audio = tmp_path / 'audio.wav'
    with wave.open(str(audio), 'wb') as stream:
        stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        stream.writeframes(b'\x10\x00' * 1600)
    raw = tmp_path / 'response.json'
    raw.write_text(json.dumps({'text': observed, 'finish_reason': finish}, ensure_ascii=False))
    case = {'id': '213', 'purpose': 'speech',
            'audio': {'path': audio.name, 'sha256': regression.sha256(audio)},
            'expected': {'text': '其实我不认为预训练本身是问题。', 'origin': 'user_listening_reference'},
            'observation': {'path': raw.name, 'sha256': regression.sha256(raw),
                            'audio_sha256': regression.sha256(audio)}}
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({'schema': 1, 'cases': [case]}))
    return audio, raw, case, manifest


def test_matching_is_only_hypothesis_comparison(tmp_path):
    _, _, case, path = fixture(tmp_path)
    result = regression.evaluate_manifest(path)
    assert result['status'] == 'checks_completed'
    assert result['inference_requests'] == 0
    assert result['cases'][0]['content']['status'] == 'hypothesis_match'
    assert result['cases'][0]['listening']['status'] == 'not_confirmed'
    assert result['cases'][0]['pcm']['frames'] == 1600


def test_user_confirmation_does_not_hide_misrecognition(tmp_path):
    _, _, case, path = fixture(tmp_path, observed='我认为预训练是问题')
    case['listening'] = {'audio_sha256': case['audio']['sha256'], 'verdict': 'clear_basic_content_correct'}
    path.write_text(json.dumps({'schema': 1, 'cases': [case]}))
    result = regression.evaluate_manifest(path)
    assert result['status'] == 'review_required'
    assert result['cases'][0]['listening']['status'] == 'user_confirmed'
    assert result['cases'][0]['content']['edit_distance'] > 0
    assert regression.main(['--manifest', str(path), '--output', str(tmp_path / 'result.json')]) == 2


@pytest.mark.parametrize('finish', ['length', 'unknown', None])
def test_matching_but_incomplete_is_not_accepted(tmp_path, finish):
    _, _, case, _ = fixture(tmp_path, finish=finish)
    assert regression.evaluate_case(tmp_path, case)['content']['status'] == 'incomplete_or_unknown_response'


def test_no_observation_is_not_a_pass(tmp_path):
    _, _, case, _ = fixture(tmp_path)
    del case['observation']
    assert regression.evaluate_case(tmp_path, case)['content']['status'] == 'not_run'


def test_keep_music_requires_user_decision_and_no_asr(tmp_path):
    _, _, case, _ = fixture(tmp_path)
    case['purpose'] = 'user_confirmed_keep_original'
    case.pop('expected'); case.pop('observation')
    with pytest.raises(ValueError, match='confirmation'):
        regression.evaluate_case(tmp_path, case)
    case['listening'] = {'audio_sha256': case['audio']['sha256'], 'verdict': 'keep_original_no_dubbing'}
    result = regression.evaluate_case(tmp_path, case)
    assert result['content']['status'] == 'not_run'
    assert result['listening']['status'] == 'user_confirmed'


def test_changed_audio_and_mismatched_confirmation_rejected(tmp_path):
    audio, _, case, _ = fixture(tmp_path)
    case['listening'] = {'audio_sha256': '0' * 64, 'verdict': 'clear_basic_content_correct'}
    with pytest.raises(ValueError, match='listening evidence'):
        regression.evaluate_case(tmp_path, case)
    case.pop('listening')
    audio.write_bytes(audio.read_bytes()[:-2])
    with pytest.raises(ValueError, match='changed regression input'):
        regression.evaluate_case(tmp_path, case)
    case['audio']['sha256'] = regression.sha256(audio)
    with pytest.raises(ValueError, match='declared frames'):
        regression.evaluate_case(tmp_path, case)


def test_changed_raw_and_symlink_rejected(tmp_path):
    audio, raw, case, _ = fixture(tmp_path)
    raw.write_text('{}')
    with pytest.raises(ValueError, match='changed regression input'):
        regression.evaluate_case(tmp_path, case)
    link = tmp_path / 'link.wav'; link.symlink_to(audio)
    case['audio']['path'] = link.name
    with pytest.raises(ValueError, match='symlink'):
        regression.evaluate_case(tmp_path, case)


def test_observation_from_another_audio_rejected(tmp_path):
    _, _, case, _ = fixture(tmp_path)
    case['observation']['audio_sha256'] = '0' * 64
    with pytest.raises(ValueError, match='observation must be bound'):
        regression.evaluate_case(tmp_path, case)


def test_matching_transcript_cannot_approve_zero_audio(tmp_path):
    audio, _, case, manifest = fixture(tmp_path)
    with wave.open(str(audio), 'wb') as stream:
        stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        stream.writeframes(b'\0\0' * 1600)
    case['audio']['sha256'] = regression.sha256(audio)
    case['observation']['audio_sha256'] = case['audio']['sha256']
    manifest.write_text(json.dumps({'schema': 1, 'cases': [case]}))
    result = regression.evaluate_manifest(manifest)
    assert result['status'] == 'review_required'
    assert result['cases'][0]['pcm']['all_zero']


def test_normalization_keeps_negation_numbers_and_handles_punctuation():
    assert regression.text_comparison('ＡI，2026！', 'ai 2026')['edit_distance'] == 0
    assert regression.text_comparison('不是2026', '是2025')['edit_distance'] == 2
    assert regression.text_comparison('中文', '')['character_error_rate'] == 1
    with pytest.raises(ValueError): regression.text_comparison('', '')
    with pytest.raises(ValueError): regression.text_comparison('x' * 4097, 'x')


def test_duplicate_ids_and_existing_report_rejected(tmp_path):
    _, _, case, path = fixture(tmp_path)
    path.write_text(json.dumps({'schema': 1, 'cases': [case, case]}))
    with pytest.raises(ValueError, match='duplicate'):
        regression.evaluate_manifest(path)
    path.write_text(json.dumps({'schema': 1, 'cases': [case]}))
    output = tmp_path / 'result.json'; output.write_text('original')
    with pytest.raises(FileExistsError):
        regression.main(['--manifest', str(path), '--output', str(output)])
    assert output.read_text() == 'original'
