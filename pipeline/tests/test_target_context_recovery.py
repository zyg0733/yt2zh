"""A durable native zero response permits one different bounded context input."""
from array import array
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from yt2zh import forced_alignment, review, subtitle_alignment as timing, wavutil
from yt2zh.alignment_contracts import AlignmentEvidenceError
from yt2zh.backends.forced_aligner import KnownTextAligner
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.providers import AlignmentBinding, ProviderProfile
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest
from yt2zh.schemas import AlignArtifact, JobOptions, Segment, SourceWindow, TranslationArtifact


class NativeReplies:
    model,protocol,language_policy_version="qwen3-forcedaligner-0.6b","managed_mlx",1
    resolution_policy="word_or_phrase"

    def __init__(self,ctx):
        self.ctx,self.calls,self.problem,self.hook=ctx,[],None,None
        self.client=SimpleNamespace(validate_configuration=lambda:None,timestamp_quantum_ms=80,
            provider="native_mlx",origin="http://127.0.0.1",base_url="http://127.0.0.1/v1")
        self.decoder=KnownTextAligner(self.model,client=self.client,protocol=self.protocol,resolution_policy=self.resolution_policy)

    def decode_response(self,*args):return self.decoder.decode_response(*args)

    def align(self,path,text,language):
        event={"role":"alignment","request_key":digest([path.name,text]),"input_hash":digest([path.read_bytes().hex(),text]),"config_hash":digest(self.model)}
        aid=self.ctx.requests({"phase":"prepared",**event});self.ctx.requests({"phase":"sent","attempt_id":aid,**event})
        self.calls.append((text,path.read_bytes()))
        if self.problem=="unknown" and text=="好的。":
            self.ctx.requests({"phase":"unknown","attempt_id":aid,**event})
            error=StageError("NETWORK_FAILED","synthetic unknown");error.execution_state="unknown";raise error
        self.ctx.requests({"phase":"received","attempt_id":aid,**event})
        duration=wavutil.wav_duration(path)
        context=" " in text
        if context:
            texts=text.split(" ");rows=[]
            for cue,value in enumerate(texts):
                letters=[x for x in value if x.isalnum()]
                for index,letter in enumerate(letters):
                    start=cue+.12+index*.15;end=start+.12
                    rows.append({"text":letter,"start_time":start,"end_time":end})
            if self.problem=="cross_cue":
                rows=[{"text":"".join(texts),"start_time":.1,"end_time":duration-.1}]
            elif self.problem=="outside":
                index=next(i for i,x in enumerate(rows) if x['text']=='好');rows[index]['start_time']=1-1/16000
            elif self.problem=="projection":
                rows[-1]['end_time']=duration+.04
        elif text in {"好的。","不错。","行了。"}:
            rows=[{"text":c,"start_time":0.,"end_time":0.} for c in text if c.isalnum()]
            if self.problem=="bool":rows[0]['start_time']=rows[0]['end_time']=True
            elif self.problem=="negative":rows[0]['start_time']=rows[0]['end_time']=-.08
            elif self.problem=="missing":rows.pop()
        else:rows=[{"text":text,"start_time":.1,"end_time":duration-.1}]
        raw={"items":rows,"text":text,"duration":duration,"language":language}
        if self.hook:self.hook(context)
        if self.problem in {"bool","negative","missing"} and not context and text=="好的。":
            raise AlignmentEvidenceError("invalid_word_text_or_duration",raw_response=raw)
        return self.decoder.decode_response(raw,text,duration)


def fixture(tmp_path):
    options=JobOptions(clone_voice=False)
    options.services.providers.append(ProviderProfile(id='local-alignment', dialect='openai_compatible',
        base_url='http://127.0.0.1/v1', discovery='disabled'))
    options.services.alignment=AlignmentBinding(provider_id='local-alignment',
        model_id="qwen3-forcedaligner-0.6b",protocol="managed_mlx",local_model_path=str(tmp_path/'model'),
        local_model_sha256='a'*64,resolution_policy="word_or_phrase")
    options.forced_alignment="dubbed"
    source=[SourceWindow(index=1,start=0,end=3),SourceWindow(index=2,start=3,end=4)]
    texts=["开始的话。","好的。","不错。","其他。"]
    segments=[];placements=[];pcm=array('h')
    for i,text in enumerate(texts):
        segment=Segment(id=i+1,start=i,end=i+1,text=f'English {i}.',text_zh=text,
            rendered_start=i,rendered_end=i+1,source_window=source[0 if i<3 else 1],
            tts_path=f'05_audio/seg_{i+1:04d}.wav',tts_status='generated')
        segments.append(segment);pcm+=wavutil.sine(1,freq=200+i*30)
        placements.append({'id':i+1,'window_index':segment.source_window.index,'path':segment.tts_path,
            'frames':16000,'start_frame':i*16000,'end_frame':(i+1)*16000,'processed_input':{'text_zh':text}})
    aligned=AlignArtifact(segments=segments,duration=4,dubbed_path='06_dubbed.wav')
    window={'schema':1,'policy':'complete_pcm_per_source_window','sample_rate':16000,'placements':placements,
        'groups':[{'source_window':w.model_dump(),'start_frame':int(w.start*16000),
            'end_capacity_frame':int(w.end*16000),'placements':[p for p in placements if p['window_index']==w.index]} for w in source]}
    review.atomic_json(tmp_path/'06_aligned.json',{**aligned.model_dump(),'_window_timing':window})
    review.atomic_json(tmp_path/'04_translation.json',TranslationArtifact(segments=segments).model_dump())
    wavutil.write_wav(tmp_path/'06_dubbed.wav',pcm)
    canceled={'value':False}
    ctx=SimpleNamespace(job_dir=tmp_path,options=options,is_canceled=lambda:canceled['value'],emit=lambda x:None,
        requests=RequestJournal(tmp_path))
    backend=NativeReplies(ctx);ctx.backends=SimpleNamespace(aligner=backend)
    return ctx,aligned,backend,canceled


def protected(ctx):
    return {name:(ctx.job_dir/name).read_bytes() for name in ('04_translation.json','06_aligned.json','06_dubbed.wav')}


def test_same_window_short_failures_share_one_context_and_resume_has_zero_posts(tmp_path):
    ctx,aligned,backend,_=fixture(tmp_path);before=protected(ctx)
    cues,issues=timing.generate(ctx,aligned)
    assert len(cues)==4 and not issues
    assert [x[0] for x in backend.calls]==['开始的话。','好的。','开始的话。 好的。 不错。','不错。','其他。']
    report=review.read_json(tmp_path/timing.REPORT)
    second,third=report['segments'][1:3]
    assert second['context_alignment']['object_key']==third['context_alignment']['object_key']
    assert second['context_alignment']['cue_text_start']==len('开始的话。 ')
    assert second['context_alignment']['parent_failed_key']!=second['context_alignment']['object_key']
    assert second['timing_resolution']=='words' and second['grouped_tokens']==0
    assert second['context_alignment']['window_start_frame']==0 and second['context_alignment']['window_end_frame']==48000
    raw_before={p.name:p.read_bytes() for p in (tmp_path/forced_alignment.OBJECTS).glob('response_*.json')}
    timing.generate(ctx,aligned)
    assert len(backend.calls)==5
    assert raw_before=={p.name:p.read_bytes() for p in (tmp_path/forced_alignment.OBJECTS).glob('response_*.json')}
    assert protected(ctx)==before


def test_single_changed_short_cue_realigns_only_its_own_context_window(tmp_path):
    ctx,aligned,backend,_=fixture(tmp_path);timing.generate(ctx,aligned);initial=len(backend.calls)
    aligned.segments[1].text_zh='行了。'
    document=review.read_json(tmp_path/'06_aligned.json');document['segments'][1]['text_zh']='行了。'
    for p in document['_window_timing']['placements']+document['_window_timing']['groups'][0]['placements']:
        if p['id']==2:p['processed_input']['text_zh']='行了。'
    review.atomic_json(tmp_path/'06_aligned.json',document)
    review.atomic_json(tmp_path/'04_translation.json',TranslationArtifact(segments=aligned.segments).model_dump())
    rate,pcm=wavutil.read_wav(tmp_path/'06_dubbed.wav');pcm[16000:32000]=wavutil.sine(1,freq=470)
    wavutil.write_wav(tmp_path/'06_dubbed.wav',pcm,rate)
    timing.generate(ctx,aligned)
    assert [x[0] for x in backend.calls[initial:]]==['行了。','开始的话。 行了。 不错。']


@pytest.mark.parametrize('problem',['bool','negative','missing'])
def test_broad_invalid_reason_cannot_authorize_context_for_malformed_or_incomplete_raw(tmp_path,problem):
    ctx,aligned,backend,_=fixture(tmp_path);backend.problem=problem
    with pytest.raises(AlignmentEvidenceError) as caught:timing.generate(ctx,aligned)
    assert not hasattr(caught.value,'received_alignment_key')
    assert len(backend.calls)==2 and not (tmp_path/timing.REPORT).exists()
    assert '第 2 句' in str(caught.value)


def test_unknown_primary_never_authorizes_context_or_replays_received_work(tmp_path):
    ctx,aligned,backend,_=fixture(tmp_path);backend.problem='unknown'
    with pytest.raises(RequestReplayBlocked):timing.generate(ctx,aligned)
    calls=len(backend.calls)
    with pytest.raises(RequestReplayBlocked):timing.generate(ctx,aligned)
    assert len(backend.calls)==calls==2


@pytest.mark.parametrize('problem',['cross_cue','outside','projection'])
def test_context_does_not_split_units_clamp_boundaries_or_hide_projection(tmp_path,problem):
    ctx,aligned,backend,_=fixture(tmp_path);backend.problem=problem;before=protected(ctx)
    with pytest.raises(StageError) as caught:timing.generate(ctx,aligned)
    assert '第 2 句' in str(caught.value)
    assert len(backend.calls)==3 and not (tmp_path/timing.REPORT).exists() and protected(ctx)==before
    with pytest.raises(StageError):timing.generate(ctx,aligned)
    assert len(backend.calls)==3


def test_received_context_object_loss_blocks_without_reposting_context(tmp_path):
    ctx,aligned,backend,_=fixture(tmp_path);timing.generate(ctx,aligned)
    report=review.read_json(tmp_path/timing.REPORT);key=report['segments'][1]['context_alignment']['object_key']
    (tmp_path/forced_alignment.OBJECTS/f'align_{key}.json').unlink()
    with pytest.raises(RequestReplayBlocked):timing.generate(ctx,aligned)
    assert len(backend.calls)==5


def test_corrupt_parent_zero_response_never_authorizes_context(tmp_path):
    ctx,aligned,backend,_=fixture(tmp_path);timing.generate(ctx,aligned)
    report=review.read_json(tmp_path/timing.REPORT);key=report['segments'][1]['context_alignment']['parent_failed_key']
    path=next((tmp_path/forced_alignment.OBJECTS).glob('response_'+key+'_*'))
    data=review.read_json(path);data['raw_sha256']='0'*64;review.atomic_json(path,data)
    with pytest.raises(RequestReplayBlocked):timing.generate(ctx,aligned)
    assert len(backend.calls)==5


def test_changed_inflight_context_audio_does_not_publish_mixed_subtitles(tmp_path):
    ctx,aligned,backend,_=fixture(tmp_path)
    def mutate(context):
        if context:wavutil.write_wav(tmp_path/'06_dubbed.wav',wavutil.sine(4,freq=777))
    backend.hook=mutate
    with pytest.raises(StageError):timing.generate(ctx,aligned)
    assert len(backend.calls)==3 and not (tmp_path/timing.REPORT).exists()
