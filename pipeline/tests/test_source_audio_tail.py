"""Only explicit source-bound user confirmation may exclude a narration tail."""
import hashlib
import os
import stat
import wave

import pytest
from pydantic import ValidationError

from yt2zh import source_audio_tail, wavutil
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.generation_identity import GENERATION_STAGES, generation_fingerprint
from yt2zh.schemas import JobOptions, SourceAudioTail
from yt2zh.source_audio_tail import temporary_speech_source, validate_source_audio_tail


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def setup(tmp_path, *, seconds=2.333, start=1.2344):
    job = tmp_path/'job'
    job.mkdir()
    media = job/'01_source.mp4'
    # Hash-binding fixture only, not a claim of an encoded-video decode.
    media.write_bytes(b'Owned original-media identity fixture')
    pcm = job/'01_source.wav'
    wavutil.write_wav(pcm, wavutil.sine(seconds, sr=1000), 1000)
    options = JobOptions(mock=True, clone_voice=False,
                         source_audio_tail=SourceAudioTail(source_sha256=sha(media), start=start))
    return job, media, pcm, options


def test_none_keeps_old_source_path_without_validation_or_filesystem_access(tmp_path, monkeypatch):
    def unexpected_access(*args):
        raise AssertionError('None must not access task or source paths')
    monkeypatch.setattr(source_audio_tail, '_job', unexpected_access)
    job, pcm = tmp_path/'absent-job', tmp_path/'absent-source.wav'
    options = JobOptions()
    assert options.source_audio_tail is None
    assert validate_source_audio_tail(job, options, pcm) is None
    with temporary_speech_source(job, options, pcm) as result:
        assert result == (pcm, None)
    assert not job.exists() and not pcm.exists()


def test_readonly_validation_binds_media_hash_and_actual_complete_pcm_frames(tmp_path):
    job, media, pcm, options = setup(tmp_path)
    before = {path.name: path.read_bytes() for path in job.iterdir()}
    metadata = validate_source_audio_tail(job, options, pcm)
    assert metadata == {'schema': 1, 'kind': 'user_confirmed_non_speech', 'confirmation': 'explicit_user',
        'source_sha256': sha(media), 'source_media': media.name, 'source_wav_sha256': sha(pcm),
        'source_wav': pcm.name, 'requested_start': 1.2344, 'start': 1.234, 'end': 2.333,
        'full_frames': 2333, 'speech_frames': 1234, 'sr': 1000}
    assert {path.name:path.read_bytes() for path in job.iterdir()} == before
    assert not (job/'03_asr_cache').exists()


def test_prefix_is_complete_exact_pcm_and_cleanup_never_changes_originals(tmp_path):
    job, media, pcm, options = setup(tmp_path)
    before = media.read_bytes(), pcm.read_bytes()
    with wave.open(str(pcm), 'rb') as source:
        expected = source.readframes(1234)
    with temporary_speech_source(job, options, pcm) as (prefix, metadata):
        assert prefix.name == 'speech_source.wav' and prefix.parent.parent == job/'03_asr_cache'
        assert stat.S_IMODE(prefix.stat().st_mode) == 0o600
        assert stat.S_IMODE(prefix.parent.stat().st_mode) == 0o700
        with wave.open(str(prefix), 'rb') as speech:
            assert speech.getnchannels() == 1 and speech.getsampwidth() == 2
            assert speech.getframerate() == 1000 and speech.getnframes() == 1234
            assert speech.readframes(2000) == expected
        assert metadata['confirmation'] == 'explicit_user' and metadata['kind'] == 'user_confirmed_non_speech'
        first_path, first_bytes = prefix, prefix.read_bytes()
    assert not first_path.exists() and not first_path.parent.exists()
    with temporary_speech_source(job, options, pcm) as (second, metadata):
        assert second.parent != first_path.parent and second.name == first_path.name
        assert second.read_bytes() == first_bytes
    assert not list((job/'03_asr_cache').iterdir())
    assert (media.read_bytes(), pcm.read_bytes()) == before


def test_source_hash_mismatch_fails_without_creating_or_changing_files(tmp_path):
    job, media, pcm, options = setup(tmp_path)
    options.source_audio_tail.source_sha256 = '0'*64
    with pytest.raises(StageError, match='SHA256不匹配'):
        validate_source_audio_tail(job, options, pcm)
    assert sorted(path.name for path in job.iterdir()) == ['01_source.mp4', '01_source.wav']


@pytest.mark.parametrize('start', [0, 0.0001, 2.333, 2.334, 2.3327])
def test_out_of_bounds_or_zero_frame_prefix_is_rejected(tmp_path, start):
    job, media, pcm, options = setup(tmp_path, start=start)
    with pytest.raises(StageError, match='起点越界'):
        validate_source_audio_tail(job, options, pcm)


@pytest.mark.parametrize('updates', [
    {'source_sha256':'a'*63}, {'source_sha256':'a'*65}, {'source_sha256':'A'*64},
    {'source_sha256':'g'*64}, {'source_sha256':b'a'*64},
    {'start':-1}, {'start':float('nan')}, {'start':float('inf')}, {'start':'1'},
    {'start':True}, {'start':None}, {'kind':'automatic_no_text'}, {'end':2},
])
def test_schema_requires_lowercase_hash_finite_numeric_start_and_explicit_user_kind(updates):
    data = {'source_sha256':'a'*64, 'start':1}
    data.update(updates)
    with pytest.raises(ValidationError):
        SourceAudioTail.model_validate(data)


@pytest.mark.parametrize('linked', ['media', 'pcm', 'job', 'cache'])
def test_symbolic_paths_are_rejected_without_following_or_deleting_external_inputs(tmp_path, linked):
    job, media, pcm, options = setup(tmp_path)
    external = tmp_path/'external'
    external.mkdir()
    outside = external/'owned-input'
    outside.write_bytes((media if linked=='media' else pcm).read_bytes())
    if linked in ('media','pcm'):
        selected = media if linked=='media' else pcm
        selected.unlink(); selected.symlink_to(outside)
    elif linked=='job':
        alias = tmp_path/'job-alias'; alias.symlink_to(job, target_is_directory=True)
        job, pcm = alias, alias/pcm.name
    else:
        (job/'03_asr_cache').symlink_to(external, target_is_directory=True)
    before = outside.read_bytes()
    with pytest.raises(StageError):
        with temporary_speech_source(job, options, pcm):
            pytest.fail('Unsafe source/cache was accepted')
    assert outside.read_bytes() == before
    assert sorted(path.name for path in external.iterdir()) == ['owned-input']


def test_ambiguous_original_media_is_not_guessed_from_matching_one_hash(tmp_path):
    job, media, pcm, options = setup(tmp_path)
    (job/'01_source.mov').write_bytes(b'Other original source')
    with pytest.raises(StageError, match='唯一原始媒体'):
        validate_source_audio_tail(job, options, pcm)


def test_audio_only_original_wav_can_be_hash_bound(tmp_path):
    job, media, pcm, options = setup(tmp_path)
    media.unlink()
    options.source_audio_tail.source_sha256 = sha(pcm)
    result = validate_source_audio_tail(job, options, pcm)
    assert result['source_media']=='01_source.wav' and result['source_sha256']==sha(pcm)


def test_truncated_full_pcm_is_rejected_even_when_prefix_would_be_readable(tmp_path):
    job, media, pcm, options = setup(tmp_path)
    pcm.write_bytes(pcm.read_bytes()[:-2])
    with pytest.raises(StageError, match='完整PCM已截断'):
        validate_source_audio_tail(job, options, pcm)


def test_cancel_during_bounded_prefix_copy_cleans_only_own_partial_file(tmp_path):
    job, media, pcm, options = setup(tmp_path, seconds=200, start=180)
    before = sha(media), sha(pcm)
    def canceled():
        return any(path.stat().st_size>65536 for path in (job/'03_asr_cache').glob('.speech-prefix-*/speech_source.wav'))
    with pytest.raises(JobCanceledError):
        with temporary_speech_source(job, options, pcm, is_canceled=canceled):
            pytest.fail('Partial prefix should not be exposed')
    assert (sha(media),sha(pcm))==before
    assert not list((job/'03_asr_cache').iterdir())


def test_cancel_before_validation_creates_no_cache(tmp_path):
    job, media, pcm, options = setup(tmp_path)
    with pytest.raises(JobCanceledError):
        validate_source_audio_tail(job, options, pcm, is_canceled=lambda:True)
    assert not (job/'03_asr_cache').exists()


def test_source_change_while_prefix_is_used_is_detected_and_owned_temp_cleaned(tmp_path):
    job, media, pcm, options = setup(tmp_path)
    with pytest.raises(StageError, match='源文件发生变化'):
        with temporary_speech_source(job, options, pcm) as (prefix, metadata):
            media.write_bytes(b'An out-of-band edit made by this isolated test')
    assert not prefix.exists() and not prefix.parent.exists()


def test_external_pcm_is_rejected_even_when_its_audio_bytes_match(tmp_path):
    job, media, pcm, options = setup(tmp_path)
    external = tmp_path/'other-task.wav'
    external.write_bytes(pcm.read_bytes())
    with pytest.raises(StageError, match='不在当前任务内'):
        validate_source_audio_tail(job, options, external)
    assert external.read_bytes() == pcm.read_bytes() and not (job/'03_asr_cache').exists()


def test_cleanup_preserves_a_substituted_prefix_and_does_not_delete_unknown_tree(tmp_path):
    job, media, pcm, options = setup(tmp_path)
    with temporary_speech_source(job, options, pcm) as (prefix, metadata):
        foreign = prefix.parent/'foreign.tmp'
        foreign.write_bytes(b'Owned by a different isolated test actor')
        os.replace(foreign, prefix)
    assert prefix.read_bytes() == b'Owned by a different isolated test actor'
    assert prefix.parent.is_dir()


def test_cleanup_removes_only_its_own_prefix_and_keeps_other_files(tmp_path):
    job, media, pcm, options = setup(tmp_path)
    with temporary_speech_source(job, options, pcm) as (prefix, metadata):
        other = prefix.parent/'retain-evidence.txt'
        other.write_bytes(b'Unrelated isolated evidence')
    assert not prefix.exists() and other.read_bytes() == b'Unrelated isolated evidence'


@pytest.mark.parametrize('stage', GENERATION_STAGES)
def test_tail_configuration_is_part_of_every_generation_identity(tmp_path, stage):
    job, media, pcm, options = setup(tmp_path)
    default = options.model_copy(deep=True)
    default.source_audio_tail = None
    without = generation_fingerprint(job, stage, default)
    with_tail = generation_fingerprint(job, stage, options)
    assert with_tail != without
    options.source_audio_tail.start = 1.5
    assert generation_fingerprint(job, stage, options) != with_tail
