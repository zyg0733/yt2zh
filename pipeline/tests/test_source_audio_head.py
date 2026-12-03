"""Explicit source-bound intro decisions preserve raw text and complete PCM."""
from array import array
import hashlib
from pathlib import Path
from types import SimpleNamespace
import pytest
from pydantic import ValidationError

from yt2zh import generation_identity as identity,review,source_audio_head as head,wavutil
from yt2zh.errors import JobCanceledError,StageError
from yt2zh.schemas import (AlignArtifact,JobOptions,Segment,SourceAudioHead,SourceAudioTail,SourceWindow,StageResult,SynthesisArtifact)
from yt2zh.source_audio_tail import validate_source_audio_tail
from yt2zh.stages import align,mux

SR=wavutil.DEFAULT_SR


def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()


def setup(tmp_path,*,end=1.,seconds=4.,rate=SR,tail=False):
    media=tmp_path/'01_source.mp4';media.write_bytes(b'owned synthetic original source identity')
    wavutil.write_wav(tmp_path/'01_source.wav',wavutil.sine(seconds,freq=313,sr=rate),rate)
    value=SourceAudioHead(source_sha256=sha(media),end=end)
    options=JobOptions(mock=True,clone_voice=False,output='wav',source_audio_head=value,
        source_audio_tail=SourceAudioTail(source_sha256=sha(media),start=3) if tail else None)
    return tmp_path,media,options


def context(tmp_path,*,tail=False):
    job,media,options=setup(tmp_path,tail=tail)
    segment=Segment(id=1,start=1,end=2,text='Actual source sentence.',text_zh='真实中文。',
        rendered_start=1,rendered_end=2,source_window=SourceWindow(index=1,start=1,end=3),
        tts_path='05_audio/seg_0001.wav',tts_duration=1,tts_status='generated')
    (job/'05_audio').mkdir();wavutil.write_wav(job/segment.tts_path,wavutil.sine(1,freq=707),SR)
    review.atomic_json(job/'05_synthesis.json',SynthesisArtifact(segments=[segment]).model_dump())
    duration=3 if tail else 4
    wavutil.write_wav(job/'06_dubbed.wav',wavutil.sine(duration,freq=911),SR)
    review.atomic_json(job/'06_aligned.json',AlignArtifact(segments=[segment],duration=duration).model_dump())
    ctx=SimpleNamespace(job_dir=job,options=options,is_canceled=lambda:False,emit=lambda event:None)
    prepared=SimpleNamespace(stamps={name:align._input_stamp(job/name) for name in ('01_source.wav','05_synthesis.json',segment.tts_path)},
        source=job/'01_source.wav',source_audio_tail=validate_source_audio_tail(job,options,job/'01_source.wav'))
    result=StageResult(artifacts=['06_dubbed.wav','06_aligned.json'],summary='Complete rendered narration')
    return ctx,prepared,result


@pytest.mark.parametrize('updates',[{'source_sha256':'A'*64},{'source_sha256':b'a'*64},{'source_sha256':'a'*63},
    {'end':True},{'end':'1'},{'end':0},{'end':-1},{'end':float('nan')},{'end':float('inf')},
    {'kind':'automatic_music'},{'unsupported':'extra'}])
def test_head_input_is_strict_and_never_an_automatic_speech_classifier(updates):
    with pytest.raises(ValidationError):SourceAudioHead.model_validate({'source_sha256':'a'*64,'end':1,**updates})


@pytest.mark.parametrize('kind',['different_source','equal','overlap'])
def test_head_and_tail_must_be_same_source_and_disjoint(kind):
    value=SourceAudioHead(source_sha256='a'*64,end=1)
    tail=SourceAudioTail(source_sha256='b'*64 if kind=='different_source' else 'a'*64,start=2 if kind=='different_source' else 1 if kind=='equal' else .5)
    with pytest.raises(ValidationError):JobOptions(source_audio_head=value,source_audio_tail=tail)


def test_none_performs_no_filesystem_access_and_has_no_new_identity_field(tmp_path,monkeypatch):
    from yt2zh import source_audio_tail
    monkeypatch.setattr(source_audio_tail,'_job',lambda *args:pytest.fail('None accessed source'))
    opts=JobOptions(mock=True,clone_voice=False)
    assert head.validate_source_audio_head(tmp_path/'absent',opts) is None
    ctx=SimpleNamespace(job_dir=tmp_path/'absent',options=opts,is_canceled=lambda:False)
    segments=[Segment(id=1,start=0,end=1,text='Complete.')]
    assert head.filter_confirmed_head(ctx,segments)==(segments,None)
    assert not (tmp_path/'absent').exists() and 'source_audio_head' not in opts.model_dump()


def test_validation_binds_original_media_and_exact_complete_pcm_frames_without_writes(tmp_path):
    job,media,opts=setup(tmp_path,end=1.2344,seconds=2.333,rate=1000)
    before={p.name:p.read_bytes() for p in job.iterdir()}
    value=head.validate_source_audio_head(job,opts)
    assert value['source_sha256']==sha(media) and value['source_audio_file_sha256']==sha(job/'01_source.wav')
    assert value['source_audio_sample_rate']==1000 and value['source_full_frames']==2333
    assert value['source_head_frames']==1234 and value['end']==1.234
    assert value['kind']=='user_confirmed_non_speech' and value['confirmation']=='explicit_user'
    assert before=={p.name:p.read_bytes() for p in job.iterdir()}


@pytest.mark.parametrize('bad',['wrong_media','zero_frame','past_end','huge_end','rounded_into_tail','truncated','invalid_wave','symlink'])
def test_invalid_source_or_frame_boundaries_are_rejected_without_rewriting_source(tmp_path,bad):
    job,media,opts=setup(tmp_path)
    if bad=='wrong_media':opts.source_audio_head.source_sha256='0'*64
    elif bad=='zero_frame':opts.source_audio_head.end=.000001
    elif bad=='past_end':opts.source_audio_head.end=4
    elif bad=='huge_end':opts.source_audio_head.end=1e308
    elif bad=='rounded_into_tail':
        opts.source_audio_head.end=1
        opts.source_audio_tail=SourceAudioTail(source_sha256=sha(media),start=1+1/(4*SR))
    elif bad=='truncated':
        p=job/'01_source.wav';p.write_bytes(p.read_bytes()[:-9])
    elif bad=='invalid_wave':(job/'01_source.wav').write_bytes(b'RIFF')
    else:
        p=job/'01_source.wav';p.rename(job/'outside.wav');p.symlink_to(job/'outside.wav')
    before={p.name:p.read_bytes() for p in job.iterdir() if p.is_file()}
    with pytest.raises(StageError) as caught:head.validate_source_audio_head(job,opts)
    assert caught.value.code=='SOURCE_AUDIO_HEAD_INVALID'
    assert before=={p.name:p.read_bytes() for p in job.iterdir() if p.is_file()}


def test_filter_only_excludes_whole_intro_cues_and_preserves_complete_raw_segments(tmp_path):
    job,media,opts=setup(tmp_path)
    raw=[Segment(id=20,start=0,end=1,text='Intro text.'),Segment(id=21,start=1,end=2,text='Complete speech.'),
         Segment(id=22,start=2,end=3,text='Another sentence.')]
    before=[s.model_dump() for s in raw]
    ctx=SimpleNamespace(job_dir=job,options=opts,is_canceled=lambda:False,emit=lambda event:None)
    values,metadata=head.filter_confirmed_head(ctx,raw)
    assert [s.id for s in values]==[1,2] and [s.text for s in values]==['Complete speech.','Another sentence.']
    assert [s.model_dump() for s in raw]==before
    assert metadata['excluded_segments']==[before[0]]
    assert metadata['policy']=='explicit_user_intro_filter_whole_cues_not_asr_rewrite'


@pytest.mark.parametrize('kind',['crossing','all_excluded'])
def test_crossing_or_empty_public_transcript_is_blocked(tmp_path,kind):
    job,media,opts=setup(tmp_path)
    raw=[Segment(id=1,start=.5,end=1.5 if kind=='crossing' else .8,text='Never clip these words.')]
    before=[s.model_dump() for s in raw]
    ctx=SimpleNamespace(job_dir=job,options=opts,is_canceled=lambda:False,emit=lambda event:None)
    with pytest.raises(StageError):head.filter_confirmed_head(ctx,raw)
    assert [s.model_dump() for s in raw]==before


@pytest.mark.parametrize('stage',identity.GENERATION_STAGES)
def test_head_decision_changes_published_generation_but_never_raw_asr_request_identity(tmp_path,stage):
    job,media,opts=setup(tmp_path)
    baseline=opts.model_copy(update={'source_audio_head':None})
    first=identity.generation_fingerprint(job,stage,baseline)
    assert identity.generation_fingerprint(job,stage,opts)!=first
    assert identity.asr_cache_fingerprint(job,opts)==identity.asr_cache_fingerprint(job,baseline)
    other=opts.model_copy(update={'source_audio_head':SourceAudioHead(source_sha256=sha(media),end=1.2)})
    assert identity.generation_fingerprint(job,stage,other)!=identity.generation_fingerprint(job,stage,opts)
    assert identity.asr_cache_fingerprint(job,other)==identity.asr_cache_fingerprint(job,baseline)


def test_none_generation_omits_intro_settings_for_old_identity(tmp_path,monkeypatch):
    job,media,opts=setup(tmp_path);opts.source_audio_head=None
    captured=[];original=identity._digest
    monkeypatch.setattr(identity,'_digest',lambda value:captured.append(value) or original(value))
    identity.generation_fingerprint(job,'transcribe',opts)
    assert 'source_audio_head' not in captured[-1]['settings']


def test_finalizer_keeps_intro_at_original_frames_and_never_changes_05_or_later_pcm(tmp_path):
    ctx,prepared,result=context(tmp_path)
    _,original=wavutil.read_wav(tmp_path/'01_source.wav');_,before=wavutil.read_wav(tmp_path/'06_dubbed.wav')
    protected={p:p.read_bytes() for p in [tmp_path/'01_source.wav',tmp_path/'05_synthesis.json',tmp_path/'05_audio/seg_0001.wav']}
    head.finalize_source_audio_head(ctx,prepared,result)
    rate,after=wavutil.read_wav(tmp_path/'06_dubbed.wav');doc=review.read_json(tmp_path/'06_aligned.json')
    assert rate==SR and len(after)==len(before)==4*SR
    assert after[:SR]==original[:SR] and after[SR:]==before[SR:]
    assert doc['_source_audio_head']['render_head_frames']==SR
    assert doc['_source_audio_head']['head_pcm_sha256']==hashlib.sha256(original[:SR].tobytes()).hexdigest()
    assert doc['segments'][0]['rendered_start']==1 and doc['segments'][0]['rendered_end']==2
    assert all(p.read_bytes()==data for p,data in protected.items())


@pytest.mark.parametrize('bad',['source_start','rendered_start','short_narration','changed_source','cancel'])
def test_finalizer_never_overwrites_intro_with_crossing_or_changed_inputs(tmp_path,monkeypatch,bad):
    ctx,prepared,result=context(tmp_path)
    if bad in {'source_start','rendered_start'}:
        path=tmp_path/'06_aligned.json';doc=review.read_json(path)
        doc['segments'][0]['start' if bad=='source_start' else 'rendered_start']=.9
        review.atomic_json(path,doc)
    if bad=='short_narration':wavutil.write_wav(tmp_path/'06_dubbed.wav',wavutil.sine(.5),SR)
    if bad=='cancel':ctx.is_canceled=lambda:True
    before={name:(tmp_path/name).read_bytes() for name in ['06_dubbed.wav','06_aligned.json','05_audio/seg_0001.wav']}
    if bad=='changed_source':
        write=wavutil.write_wav
        def mutate(path,pcm,sr):
            write(path,pcm,sr)
            if path.name.startswith('.source-head-'):write(tmp_path/'01_source.wav',wavutil.sine(4,freq=1001),SR)
        monkeypatch.setattr(wavutil,'write_wav',mutate)
    with pytest.raises((StageError,JobCanceledError)):head.finalize_source_audio_head(ctx,prepared,result)
    assert all((tmp_path/name).read_bytes()==raw for name,raw in before.items())
    assert not list(tmp_path.glob('.source-head-*'))


def test_head_and_tail_finalize_in_original_positions_and_mux_only_mixes_middle(tmp_path,monkeypatch):
    ctx,prepared,result=context(tmp_path,tail=True)
    _,original=wavutil.read_wav(tmp_path/'01_source.wav');_,narration=wavutil.read_wav(tmp_path/'06_dubbed.wav')
    before=(tmp_path/'05_audio/seg_0001.wav').read_bytes()
    align._finish_source_tail(ctx,prepared,result)
    _,final=wavutil.read_wav(tmp_path/'06_dubbed.wav')
    assert len(final)==4*SR and final[:SR]==original[:SR] and final[SR:3*SR]==narration[SR:] and final[3*SR:]==original[3*SR:]
    wavutil.write_wav(tmp_path/'02_accompaniment.wav',wavutil.sine(4,freq=599),SR)
    calls=[]
    monkeypatch.setattr(mux.shutil,'which',lambda name:'/fake/ffmpeg' if name=='ffmpeg' else None)
    def mix(dubbed,bgm,out,**kwargs):calls.append(kwargs);out.write_bytes(dubbed.read_bytes())
    monkeypatch.setattr(mux,'run_ffmpeg_mix',mix)
    mux.run(ctx)
    assert calls==[{'accompaniment_end':3.,'accompaniment_start':1.}]
    assert (tmp_path/'05_audio/seg_0001.wav').read_bytes()==before


def test_background_filter_has_exact_pcm_sample_bounds_delay_and_no_double_intro_or_tail(tmp_path,monkeypatch):
    captured=[]
    monkeypatch.setattr(mux.shutil,'which',lambda name:'/fake/ffmpeg')
    monkeypatch.setattr(mux.subprocess,'run',lambda argv,**kwargs:captured.append(argv) or SimpleNamespace(returncode=0,stderr=''))
    mux.run_ffmpeg_mix(tmp_path/'dubbed.wav',tmp_path/'bgm.wav',tmp_path/'out.wav',accompaniment_start=1.234,accompaniment_end=3.456)
    value=captured[0][captured[0].index('-filter_complex')+1]
    assert 'aresample=16000,atrim=start_sample=19744:end_sample=55296,asetpts=PTS-STARTPTS,adelay=19744S:all=1,apad' in value
    assert 'amix=inputs=2:duration=first:dropout_transition=0:normalize=0' in value
