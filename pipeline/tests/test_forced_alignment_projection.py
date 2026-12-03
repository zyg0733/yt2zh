"""Literal Unicode display ranges, stage identities, and whole-PCM word axes."""
from types import SimpleNamespace
from dataclasses import asdict

import pytest

from yt2zh import review, wavutil, subtitle_alignment, word_timeline
from yt2zh.errors import StageError
from yt2zh.schemas import Word
from test_media_manifest import job


@pytest.mark.parametrize("text,tokens,expected", [
    ("你好，世界！", ["你", "好", "世界"], [(0,1),(1,2),(3,5)]),
    (" Hello, world! ", ["Hello", "world"], [(1,6),(8,13)]),
    ("😀你好", ["你", "好"], [(1,2),(2,3)]),
    ("Cafe\u0301!", ["Café"], [(0,5)]),
    ("\u1100\u1161", ["가"], [(0,2)]),
    ("ﬃ ß", ["f", "fi", "ss"], [(0,1),(2,3)]),
    ("1️⃣你好", ["1", "你", "好"], [(0,3),(3,4),(4,5)]),
    ("Hello ❤️ world!", ["Hello", "world"], [(0,5),(9,14)]),
])
def test_literal_scalar_ranges_follow_actual_captions_without_rewriting_tokens(text,tokens,expected):
    words=[Word(text=t,start=i*.2,end=(i+1)*.2) for i,t in enumerate(tokens)]
    before=[w.model_dump() for w in words]
    rows=word_timeline.words_to_cues(text,words,1,offset_seconds=10)
    assert [(r['text_start'],r['text_end']) for r in rows]==expected
    assert all(r['text']==text[r['text_start']:r['text_end']] for r in rows)
    assert rows[0]['start_ms']==10000 and rows[-1]['end_ms']==10000+len(words)*200
    assert before==[w.model_dump() for w in words]


@pytest.mark.parametrize("text,words", [
    ('hello',[Word(text='help',start=0,end=.5)]),
    ('hello world',[Word(text='hello',start=0,end=.5)]),
    ('ab',[Word(text='a',start=.2,end=.5),Word(text='b',start=.4,end=.8)]),
    ('a',[Word(text='a',start=.0001,end=.0002)]),
    ('a',[Word(text='a',start=0,end=0)]),
])
def test_partial_or_unrepresentable_word_evidence_is_not_a_display_axis(text,words):
    with pytest.raises(StageError):word_timeline.words_to_cues(text,words,1)


def test_punctuation_has_no_fabricated_display_duration_and_boundaries_do_not_overlap():
    rows=word_timeline.words_to_cues('你，好。',[
        Word(text='你',start=.01,end=.12),Word(text='，',start=.12,end=.12),
        Word(text='好',start=.12,end=.24),Word(text='。',start=.24,end=.24)],1)
    assert [r['text'] for r in rows]==['你','好']
    assert rows[0]['end_ms']==rows[1]['start_ms']==120


@pytest.mark.parametrize('change',['partial','outside','overlap','wrong_text','wrong_scalar','bool_time'])
def test_persisted_display_axis_is_complete_and_exact(change):
    captions=[dict(segment_id=1,start_ms=0,end_ms=1000,original='你好',translated='你好')]
    rows=word_timeline.words_to_cues('你好',[Word(text='你',start=.1,end=.4),Word(text='好',start=.4,end=.8)],1)
    assert word_timeline.valid_cues(rows,captions)
    if change=='partial':rows.pop()
    elif change=='outside':rows[1]['end_ms']=1001
    elif change=='overlap':rows[1]['start_ms']=399
    elif change=='wrong_text':rows[1]['text']='坏'
    elif change=='wrong_scalar':rows[1]['text_start']=0
    else:rows[0]['start_ms']=True
    assert not word_timeline.valid_cues(rows,captions)


def forced_fixture(ctx_factory, count=2):
    from test_subtitle_alignment import setup
    from yt2zh.alignment_contracts import AlignmentResult
    from yt2zh.providers import AlignmentBinding
    ctx,aligned=setup(ctx_factory,count)
    ctx.options.services.alignment=AlignmentBinding(provider_id='audio',model_id='known-text',protocol='omlx_known_text')
    ctx.options.forced_alignment='dubbed'
    calls=[]
    def run(path,text,language):
        calls.append((path.read_bytes(),text,language))
        words=(Word(text='你',start=.2,end=.5),Word(text='好',start=.5,end=.8))
        return AlignmentResult(words=words,raw_response={'items':[w.model_dump() for w in words]})
    ctx.backends.aligner=SimpleNamespace(model='known-text',protocol='omlx_known_text',align=run)
    return ctx,aligned,calls


def test_known_text_subtitles_keep_complete_audio_and_reuse_unchanged_cues(ctx_factory):
    ctx,aligned,calls=forced_fixture(ctx_factory)
    before={n:(ctx.job_dir/n).read_bytes() for n in ('04_translation.json','06_aligned.json','06_dubbed.wav')}
    cues,issues=subtitle_alignment.generate(ctx,aligned)
    assert not issues and len(calls)==2 and all(x[1:] == ('你好。','Chinese') for x in calls)
    report=review.read_json(ctx.job_dir/subtitle_alignment.REPORT)
    assert report['method']=='forced_alignment' and report['word_alignment']
    assert len(report['word_cues'])==4 and report['second_pass_cache']==dict(generated=2,hits=0)
    assert word_timeline.valid_cues(report['word_cues'],[asdict(c) for c in cues],translated=True)
    subtitle_alignment.generate(ctx,aligned)
    assert len(calls)==2 and review.read_json(ctx.job_dir/subtitle_alignment.REPORT)['second_pass_cache']==dict(generated=0,hits=2)
    assert before=={n:(ctx.job_dir/n).read_bytes() for n in before}
    rate,pcm=wavutil.read_wav(ctx.job_dir/'06_dubbed.wav');pcm[:rate]=wavutil.silence(.2)+wavutil.sine(.6,freq=600)+wavutil.silence(.2)
    wavutil.write_wav(ctx.job_dir/'06_dubbed.wav',pcm,rate)
    subtitle_alignment.generate(ctx,aligned)
    assert len(calls)==3 and review.read_json(ctx.job_dir/subtitle_alignment.REPORT)['second_pass_cache']==dict(generated=1,hits=1)


@pytest.mark.parametrize('change',['text','mode','language','model'])
def test_inflight_forced_alignment_changes_never_publish_mixed_report(ctx_factory,change):
    ctx,aligned,calls=forced_fixture(ctx_factory,1);original=ctx.backends.aligner.align
    def mutate(*args):
        result=original(*args)
        if change=='text':aligned.segments[0].text_zh='变更'
        elif change=='mode':ctx.options.forced_alignment=None
        elif change=='language':ctx.options.services.roles['tts'].language='en'
        else:ctx.backends.aligner.model='changed'
        return result
    ctx.backends.aligner.align=mutate
    with pytest.raises(StageError):subtitle_alignment.generate(ctx,aligned)
    assert not (ctx.job_dir/subtitle_alignment.REPORT).exists() and len(calls)==1


def test_auxiliary_config_invalidates_only_its_requested_stages_and_preserves_raw_asr_identity(tmp_path):
    from yt2zh.generation_identity import GENERATION_STAGES,generation_fingerprint,asr_cache_fingerprint
    from yt2zh.providers import AlignmentBinding
    from yt2zh.schemas import JobOptions
    wavutil.write_wav(tmp_path/'01_source.wav',wavutil.sine(1))
    options=JobOptions(mock=True,clone_voice=False)
    old={s:generation_fingerprint(tmp_path,s,options) for s in GENERATION_STAGES}
    options.services.alignment=AlignmentBinding(provider_id='audio',model_id='known-text')
    assert old=={s:generation_fingerprint(tmp_path,s,options) for s in GENERATION_STAGES}
    options.forced_alignment='dubbed'
    assert all(generation_fingerprint(tmp_path,s,options)==old[s] for s in GENERATION_STAGES if s!='mux')
    assert generation_fingerprint(tmp_path,'mux',options)!=old['mux']
    options.forced_alignment='source_and_dubbed'
    assert all(generation_fingerprint(tmp_path,s,options)!=old[s] for s in GENERATION_STAGES)
    assert asr_cache_fingerprint(tmp_path,options)==old['transcribe']


def manifest_word_fixture(job):
    from yt2zh.alignment_contracts import AlignmentResult
    from yt2zh.providers import AlignmentBinding
    from yt2zh.stages import mux
    directory,options,source,rendered,aligned,outputs=job
    for seg in source:
        middle=(seg.start+seg.end)/2
        first,last=seg.text.split()
        seg.words=[Word(text=first,start=seg.start,end=middle),Word(text=last,start=middle,end=seg.end)]
    review.atomic_json(directory/'03_transcript.json',{'segments':[s.model_dump() for s in source]})
    options.forced_alignment='dubbed'
    options.services.alignment=AlignmentBinding(provider_id='audio',model_id='known-text',protocol='omlx_known_text')
    state=review.read_json(directory/'job.json');state['options']=options.model_dump();review.atomic_json(directory/'job.json',state)
    def run(path,text,language):
        duration=wavutil.wav_duration(path);tokens=[c for c in text if c.isalnum()]
        words=tuple(Word(text=c,start=(i+.2)*duration/(len(tokens)+1),end=(i+.9)*duration/(len(tokens)+1)) for i,c in enumerate(tokens))
        return AlignmentResult(words,{'words':[w.model_dump() for w in words]})
    ctx=SimpleNamespace(job_dir=directory,options=options,is_canceled=lambda:False,emit=lambda e:None,
                        backends=SimpleNamespace(aligner=SimpleNamespace(model='known-text',protocol='omlx_known_text',align=run)))
    mux.run(ctx)
    for stage in ('transcribe','synthesize','align','mux'):review.record_stage(directory,stage,options)
    return ctx,aligned


def test_media_word_axes_bind_actual_saved_audio_and_queries_remain_read_only(job):
    from yt2zh.media_manifest import build_media_manifest
    ctx,aligned=manifest_word_fixture(job)
    before={str(p.relative_to(ctx.job_dir)):p.read_bytes() for p in ctx.job_dir.rglob('*') if p.is_file()}
    manifest=build_media_manifest(ctx.job_dir,'done')
    assert len(manifest['word_cues']['source'])==4
    assert ''.join(w['text'] for w in manifest['word_cues']['dubbed']).startswith('实际口播1')
    assert word_timeline.valid_cues(manifest['word_cues']['source'],manifest['cues']['source'])
    assert word_timeline.valid_cues(manifest['word_cues']['dubbed'],manifest['cues']['rendered'],translated=True)
    assert before=={str(p.relative_to(ctx.job_dir)):p.read_bytes() for p in ctx.job_dir.rglob('*') if p.is_file()}


@pytest.mark.parametrize('status',['blocked','unknown'])
def test_unavailable_dubbed_quality_keeps_source_words_and_intact_source_playback(job,status):
    from yt2zh import media_manifest,quality
    from yt2zh.stages import mux
    ctx,aligned=manifest_word_fixture(job)
    if status=='blocked':
        aligned.segments[0].quality_flags=['ALIGN_TRUNCATED']
        review.atomic_json(ctx.job_dir/'06_aligned.json',aligned.model_dump())
        mux.run(ctx);review.record_stage(ctx.job_dir,'align',ctx.options);review.record_stage(ctx.job_dir,'mux',ctx.options)
    else:(ctx.job_dir/quality.REPORT).unlink()
    manifest=media_manifest.build_media_manifest(ctx.job_dir,'done')
    assert manifest['source_audio'] and manifest['dubbed_audio'] is None
    assert manifest['word_cues']['source'] and manifest['word_cues']['dubbed']==[]


def test_changed_word_metadata_during_projection_is_rejected_before_manifest_token(job,monkeypatch):
    from yt2zh import media_manifest
    ctx,aligned=manifest_word_fixture(job)
    report=ctx.job_dir/'03_source_alignment.json';review.atomic_json(report,{'schema':1})
    original=media_manifest._source_words
    def mutate(*args):
        result=original(*args);review.atomic_json(report,{'schema':2});return result
    monkeypatch.setattr(media_manifest,'_source_words',mutate)
    with pytest.raises(review.ReviewError) as error:media_manifest.build_media_manifest(ctx.job_dir,'done')
    assert error.value.code=='MEDIA_CHANGED'


def test_changed_asr_pcm_with_intact_source_video_cannot_publish_stale_source_words(job,monkeypatch):
    from yt2zh import media_manifest
    ctx,aligned=manifest_word_fixture(job)
    (ctx.job_dir/'01_source.mp4').write_bytes(b'synthetic_file_identity_only_not_decode_evidence')
    for stage in ('transcribe','synthesize','align','mux'):review.record_stage(ctx.job_dir,stage,ctx.options)
    original=media_manifest._source_words
    def mutate(*args):
        result=original(*args)
        assert result
        with (ctx.job_dir/'01_source.wav').open('r+b') as out:
            out.seek(100);out.write(b'\x01\x00')
        return result
    monkeypatch.setattr(media_manifest,'_source_words',mutate)
    with pytest.raises(review.ReviewError) as error:media_manifest.build_media_manifest(ctx.job_dir,'done')
    assert error.value.code=='MEDIA_CHANGED'


def test_normal_runner_reuses_raw_asr_when_only_enabling_source_alignment(tmp_path):
    from test_generation_identity import _job
    from yt2zh.alignment_contracts import AlignmentResult
    from yt2zh.providers import AlignmentBinding
    runner,source,calls=_job(tmp_path)
    raw={p.name:p.read_bytes() for p in (runner.job_dir/'03_asr_cache').glob('*.json')}
    assert raw
    previous_asr=calls['asr']
    runner.options.services.alignment=AlignmentBinding(provider_id='audio',model_id='known-text',protocol='omlx_known_text')
    runner.options.forced_alignment='source_and_dubbed'
    def align(path,text,language):
        duration=wavutil.wav_duration(path)
        return AlignmentResult((Word(text=text,start=0,end=duration),),{'words':[dict(text=text,start=0,end=duration)]})
    runner.backends.aligner=SimpleNamespace(model='known-text',protocol='omlx_known_text',align=align)
    runner._save()
    assert runner.run(str(source)).state=='done'
    assert calls['asr']==previous_asr
    assert raw=={p.name:p.read_bytes() for p in (runner.job_dir/'03_asr_cache').glob('*.json')}
    assert runner._stage_done('transcribe')
    receipt=review._receipt_data(runner.job_dir)['stages']['transcribe']
    assert '03_source_alignment.json' in receipt['files']
    (runner.job_dir/'03_source_alignment.json').unlink()
    assert not runner._stage_done('transcribe')


def test_replaced_job_parent_cannot_delete_external_matching_temporary_name(ctx_factory,tmp_path):
    directory=tmp_path/'job';directory.mkdir()
    ctx,aligned,calls=forced_fixture(lambda:ctx_factory(job_dir=directory),1)
    original=ctx.backends.aligner.align
    outside=tmp_path/'external';outside.mkdir()
    moved=tmp_path/'owned-before-replacement'
    protected=[]
    def replace_parent(*args):
        result=original(*args)
        names=[p.name for p in ctx.job_dir.glob('.forced-subtitle-*.wav')]
        assert len(names)==1
        ctx.job_dir.rename(moved)
        (outside/names[0]).write_bytes(b'EXTERNAL_USER_FILE_KEEP')
        protected.append(outside/names[0])
        ctx.job_dir.symlink_to(outside,target_is_directory=True)
        return result
    ctx.backends.aligner.align=replace_parent
    with pytest.raises(StageError):subtitle_alignment.generate(ctx,aligned)
    assert protected[0].read_bytes()==b'EXTERNAL_USER_FILE_KEEP'
    assert not list(moved.glob('.forced-subtitle-*.wav'))
    assert list((moved/'07_alignment_objects').glob('response_*.json'))


def test_replaced_input_before_inner_alignment_cannot_submit_a_different_pcm(ctx_factory,tmp_path,monkeypatch):
    from yt2zh import forced_alignment
    directory=tmp_path/'job';directory.mkdir()
    ctx,aligned,calls=forced_fixture(lambda:ctx_factory(job_dir=directory),1)
    old=forced_alignment.align_known_text_result
    moved=tmp_path/'owned-original'
    def replace_before_inner(context,audio,*args,**kwargs):
        context.job_dir.rename(moved);context.job_dir.mkdir()
        wavutil.write_wav(audio,wavutil.sine(1,freq=900))
        return old(context,audio,*args,**kwargs)
    monkeypatch.setattr(forced_alignment,'align_known_text_result',replace_before_inner)
    with pytest.raises(StageError):subtitle_alignment.generate(ctx,aligned)
    assert not calls
    assert not (ctx.job_dir/'07_alignment_objects').exists()
    assert not list(moved.glob('.forced-subtitle-*.wav'))
