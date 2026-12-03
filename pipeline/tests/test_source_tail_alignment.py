"""Source-confirmed tail stays exact original PCM through every align route."""
from array import array
import hashlib
import json
from types import SimpleNamespace

import pytest

from yt2zh import review, wavutil
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.request_state import RequestJournal
from yt2zh.schemas import JobOptions, Segment, SourceAudioTail, SourceWindow, SynthesisArtifact, Word
from yt2zh.stages import align, transcribe
from yt2zh.stages.source_tail_audio import finalize_source_audio_tail
from tests.test_transcribe_windows import JournalASR

SR = wavutil.DEFAULT_SR


def source_options(folder, start, full_seconds, *, separate=False):
    media = folder/'01_source.mp4'; media.write_bytes(b'owned synthetic source media identity')
    wavutil.write_wav(folder/'01_source.wav', wavutil.sine(full_seconds, freq=317), SR)
    if separate:
        wavutil.write_wav(folder/'02_vocals.wav', wavutil.sine(full_seconds, freq=631), SR)
    return JobOptions(mock=True, clone_voice=False, separate_vocals=separate,
        source_audio_tail=SourceAudioTail(source_sha256=hashlib.sha256(media.read_bytes()).hexdigest(), start=start))


def alignment(ctx_factory, route='window', *, separate=False):
    ctx = ctx_factory()
    ctx.options = source_options(ctx.job_dir, 3, 5, separate=separate)
    window = SourceWindow(index=1, start=0, end=3) if route=='window' else None
    value = Segment(id=1, start=0, end=1, text='Complete sentence.', text_zh='完整句子。',
        source_window=window, tts_path='05_audio/seg_0001.wav', tts_duration=1, tts_status='generated',
        quality_flags=[] if route=='trusted' else ['ASR_TIMING_ESTIMATED'])
    if route=='trusted': value.words = [Word(start=0,end=1,text='Complete sentence.')]
    (ctx.job_dir/'05_audio').mkdir()
    wavutil.write_wav(ctx.job_dir/value.tts_path,wavutil.sine(1,freq=211),SR)
    (ctx.job_dir/'05_synthesis.json').write_text(SynthesisArtifact(segments=[value]).model_dump_json())
    before={p.name:p.read_bytes() for p in ctx.job_dir.glob('*.wav')}
    before['05_synthesis.json']=(ctx.job_dir/'05_synthesis.json').read_bytes()
    before[value.tts_path]=(ctx.job_dir/value.tts_path).read_bytes()
    ctx.backends = None
    return ctx,before


@pytest.mark.parametrize('route',['window','estimated','trusted'])
def test_all_alignment_routes_restore_complete_original_tail_without_new_cues(ctx_factory, route):
    ctx,before=alignment(ctx_factory,route)
    assert align.prepare_admission(ctx) is False
    assert ctx._align_preparation.total == 3
    result=align.run(ctx)
    artifact=review.read_json(ctx.job_dir/'06_aligned.json')
    sr,original=wavutil.read_wav(ctx.job_dir/'01_source.wav')
    actual_sr,rendered=wavutil.read_wav(ctx.job_dir/'06_dubbed.wav')
    tail=artifact['_source_audio_tail']
    assert actual_sr==sr==SR and len(rendered)==len(original)==5*SR
    assert rendered[3*SR:]==original[3*SR:]
    assert artifact['duration']==5 and len(artifact['segments'])==1
    assert artifact['segments'][0]['rendered_end']<=3
    assert tail['confirmation']=='explicit_user' and tail['kind']=='user_confirmed_non_speech'
    assert tail['source_audio_path']=='01_source.wav' and tail['render_speech_frames']==3*SR
    assert tail['render_tail_frames']==2*SR and tail['render_full_frames']==5*SR
    assert tail['tail_pcm_sha256']==hashlib.sha256(original[3*SR:].tobytes()).hexdigest()
    if route!='trusted':
        timing=artifact['_window_timing' if route=='window' else '_estimated_timing']
        assert timing['capacity_frames']==5*SR and timing['narration_capacity_frames']==3*SR
    for name,raw in before.items(): assert (ctx.job_dir/name).read_bytes()==raw
    assert '用户确认的尾段保留原声' in result.summary


def test_separated_vocals_are_asr_input_but_tail_is_original_music_pcm(ctx_factory):
    ctx,before=alignment(ctx_factory,separate=True)
    align.run(ctx)
    artifact=review.read_json(ctx.job_dir/'06_aligned.json');meta=artifact['_source_audio_tail']
    _,original=wavutil.read_wav(ctx.job_dir/'01_source.wav')
    _,vocals=wavutil.read_wav(ctx.job_dir/'02_vocals.wav')
    _,rendered=wavutil.read_wav(ctx.job_dir/'06_dubbed.wav')
    assert original[3*SR:]!=vocals[3*SR:]
    assert rendered[3*SR:]==original[3*SR:] and rendered[3*SR:]!=vocals[3*SR:]
    assert meta['asr_input_path']=='02_vocals.wav' and meta['source_audio_path']=='01_source.wav'
    assert meta['asr_input_file_sha256']==hashlib.sha256(before['02_vocals.wav']).hexdigest()
    assert meta['source_audio_file_sha256']==hashlib.sha256(before['01_source.wav']).hexdigest()


def test_mismatched_original_and_vocal_full_lengths_fail_instead_of_trimming(ctx_factory):
    ctx,unused=alignment(ctx_factory,separate=True)
    wavutil.write_wav(ctx.job_dir/'01_source.wav',wavutil.sine(6),SR)
    with pytest.raises(StageError,match='完整原声帧边界'):
        align.run(ctx)
    assert '_source_audio_tail' not in review.read_json(ctx.job_dir/'06_aligned.json')


def test_source_segment_crossing_user_boundary_fails_before_any_output(ctx_factory):
    ctx,unused=alignment(ctx_factory)
    doc=review.read_json(ctx.job_dir/'05_synthesis.json');doc['segments'][0]['end']=3.1
    review.atomic_json(ctx.job_dir/'05_synthesis.json',doc)
    with pytest.raises(StageError): align.prepare_admission(ctx)
    assert not (ctx.job_dir/'06_dubbed.wav').exists()


def test_trusted_narration_cannot_be_cropped_at_the_confirmed_tail_boundary(ctx_factory,monkeypatch):
    ctx,before=alignment(ctx_factory,'trusted')
    monkeypatch.setattr(align,'align_segment',lambda ctx,seg,samples,*args:(wavutil.sine(3.1),'none'))
    with pytest.raises(StageError,match='越过用户确认'):
        align.run(ctx)
    assert not (ctx.job_dir/'06_dubbed.wav').exists()
    assert (ctx.job_dir/'05_audio/seg_0001.wav').read_bytes()==before['05_audio/seg_0001.wav']


@pytest.mark.parametrize('bad',['narration_frames','rendered_end','cancel','changed_source'])
def test_finalizer_rejects_invalid_or_changed_inputs_without_replacing_narration(ctx_factory,monkeypatch,bad):
    ctx,unused=alignment(ctx_factory)
    align.prepare_admission(ctx);prepared=ctx._align_preparation
    # Exercise finalizer independently after a local narration-only route.
    from yt2zh.stages.window_alignment import run_windowed
    result=run_windowed(ctx,prepared,prepared.window_groups)
    if bad=='narration_frames': wavutil.write_wav(ctx.job_dir/'06_dubbed.wav',wavutil.sine(3.01),SR)
    elif bad=='rendered_end':
        doc=review.read_json(ctx.job_dir/'06_aligned.json');doc['segments'][0]['rendered_end']=3.01
        review.atomic_json(ctx.job_dir/'06_aligned.json',doc)
    elif bad=='cancel': ctx.is_canceled=lambda:True
    before={name:(ctx.job_dir/name).read_bytes() for name in ('06_dubbed.wav','06_aligned.json')}
    if bad=='changed_source':
        write=wavutil.write_wav
        def mutate(path,pcm,sr):
            write(path,pcm,sr)
            if path.name.startswith('.source-tail-'):write(ctx.job_dir/'01_source.wav',wavutil.sine(5,freq=999),sr)
        monkeypatch.setattr(wavutil,'write_wav',mutate)
    with pytest.raises((StageError,JobCanceledError)):
        finalize_source_audio_tail(ctx,prepared,result)
    assert all((ctx.job_dir/name).read_bytes()==raw for name,raw in before.items())


def test_asr_uses_only_prefix_and_binds_complete_source_and_prefix_hashes(tmp_path):
    options=source_options(tmp_path,30,35)
    journal=RequestJournal(tmp_path)
    seen=[]
    def local(audio,seconds):
        seen.append((audio.name,seconds))
        return [Segment(id=1,start=0,end=seconds,text='A complete sentence. Another sentence.')]
    backend=JournalASR(journal,local=local)
    events=[]
    ctx=SimpleNamespace(job_dir=tmp_path,options=options,requests=journal,
        backends=SimpleNamespace(asr=backend),emit=events.append,is_canceled=lambda:False)
    original=(tmp_path/'01_source.wav').read_bytes()
    transcribe.run(ctx)
    doc=review.read_json(tmp_path/'03_transcript.json');timing=doc['_asr_timing']
    assert seen[0]==('speech_source.wav',30)
    assert all(seconds<=30 for unused,seconds in seen)
    assert max(s['end'] for s in doc['segments'])<=30
    assert timing['total_frames']==timing['speech_frames']==30*SR
    assert timing['full_source_frames']==35*SR
    tail=timing['source_audio_tail'];assert tail['confirmation']=='explicit_user'
    assert tail['source_sha256']==options.source_audio_tail.source_sha256
    cache=review.read_json(tmp_path/'03_asr_cache/full.json')
    assert cache['binding']['source_sha256']==tail['speech_source_sha256']
    assert cache['binding']['source_audio_tail']==tail
    assert review.read_json(tmp_path/'03_asr_cache/timing-summary.json')['source_audio_tail']==tail
    assert (tmp_path/'01_source.wav').read_bytes()==original
    assert not list((tmp_path/'03_asr_cache').glob('.speech-prefix-*'))
    sent=backend.sent[:];old=(tmp_path/'03_transcript.json').read_bytes()
    transcribe.run(ctx)
    assert backend.sent==sent and (tmp_path/'03_transcript.json').read_bytes()==old


def test_unknown_prefix_request_remains_unknown_across_new_temporary_directories(tmp_path):
    options=source_options(tmp_path,3,5);journal=RequestJournal(tmp_path)
    def uncertain(audio,seconds): raise StageError('NETWORK_FAILED','owned uncertain result')
    backend=JournalASR(journal,local=uncertain)
    ctx=SimpleNamespace(job_dir=tmp_path,options=options,requests=journal,
        backends=SimpleNamespace(asr=backend),emit=lambda event:None,is_canceled=lambda:False)
    for unused in range(2):
        with pytest.raises(StageError) as error:transcribe.run(ctx)
        assert error.value.code=='REQUEST_RESULT_UNKNOWN'
    assert backend.sent==['speech_source.wav']
    assert not (tmp_path/'03_transcript.json').exists()
    assert not list((tmp_path/'03_asr_cache').glob('.speech-prefix-*'))
