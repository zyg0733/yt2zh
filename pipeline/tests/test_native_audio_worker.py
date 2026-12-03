"""Real owned HTTP/thread boundaries with synthetic models, no MLX inference."""
import base64
from contextlib import contextmanager
import io
import json
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
from urllib import request,error
import wave
import numpy as np
import pytest

from yt2zh import audio_worker as worker
from yt2zh.audio_model import inspect_model, MODEL_IDS
from yt2zh.backends.omlx_client import OmlxClient
from test_native_audio_model import installed

TOKEN='test-native-audio-token-longer-than-32-characters'


def wav(seconds=1,rate=16000):
    buf=io.BytesIO()
    with wave.open(buf,'wb') as stream:
        stream.setnchannels(1);stream.setsampwidth(2);stream.setframerate(rate);stream.writeframes(b'\1\0'*int(seconds*rate))
    return buf.getvalue()


class FakeASR:
    _tokenizer=object();_feature_extractor=object()
    def __init__(self):self.calls=[];self.block=None;self.tokens=12
    def generate(self,path,**args):
        self.calls.append((threading.get_ident(),Path(path).read_bytes(),args,Path(path).stat().st_mode&0o777))
        if self.block:self.block[0].set();self.block[1].wait(timeout=3)
        return SimpleNamespace(text='Test original transcript.',segments=[{'text':'Test original transcript.','start':0,'end':1}],
            language=['English'],generation_tokens=self.tokens)


class FakeTTS:
    tokenizer=object();speaker_encoder=object();speech_tokenizer=SimpleNamespace(has_encoder=True,decoder=object())
    def __init__(self):self.calls=[];self.tokens=30;self.sample=np.array([.25,-.25]*1200,dtype=np.float32)
    def generate(self,**args):
        self.calls.append((threading.get_ident(),args,Path(args['ref_audio']).read_bytes()))
        yield SimpleNamespace(audio=self.sample,sample_rate=24000,token_count=self.tokens,samples=len(self.sample))


def engine(tmp_path,role):
    path=installed(tmp_path/role,role);info=inspect_model(path,role=role);model=FakeASR() if role=='asr' else FakeTTS()
    loaded=[]
    def load(path):loaded.append(threading.get_ident());return model
    value=worker.AudioEngine(path,role,expected_model_sha256=info['model_sha256'],loader=load,temporary_root=tmp_path)
    return value,model,loaded


def fields(**extra):return {'model':MODEL_IDS['asr'],'response_format':'verbose_json','word_timestamps':'false','max_tokens':'128',**extra}

def speech(**extra):return {'model':MODEL_IDS['tts'],'input':'你好。','voice':None,'ref_text':'Test reference.',
    'ref_audio':base64.b64encode(wav(.2)).decode(),'language':'Chinese','response_format':'wav','max_tokens':128,**extra}


def test_asr_preserves_text_chunk_evidence_without_claiming_word_times(tmp_path):
    value,model,loaded=engine(tmp_path,'asr')
    try:
        assert not value.loaded and not loaded
        result=value.transcribe(fields(language='en',prompt='Term hint'),wav())
        assert result['text']=='Test original transcript.' and result['duration']==1
        assert result['segments']==result['words']==[] and result['source_chunks'][0]['end']==1
        assert result['finish_reason']=='stop' and result['generation_tokens']==12
        assert model.calls[0][2]['language']=='English' and model.calls[0][2]['system_prompt']=='Term hint'
        assert model.calls[0][2]['min_chunk_duration']==1.0
        assert loaded==[model.calls[0][0]] and loaded[0]!=threading.get_ident() and model.calls[0][3]==0o600
        value.transcribe(fields(),wav());assert len(loaded)==1
        assert not list(tmp_path.glob('yt2zh-native-audio-*'))
    finally:value.close()


def test_asr_budget_exhaustion_is_reported_in_complete_raw(tmp_path):
    value,model,_=engine(tmp_path,'asr');model.tokens=128
    try:
        result=value.transcribe(fields(),wav());assert result['finish_reason']=='length' and result['text']
    finally:value.close()


@pytest.mark.parametrize('chunks,reason',[
    (None,'missing'),([], 'missing'),([{'start':0,'end':.8}], 'incomplete'),
    ([{'start':.2,'end':1}], 'gap'),
    ([{'start':0,'end':.4},{'start':.5,'end':1}], 'gap'),
    ([{'start':0,'end':.6},{'start':.5,'end':1}], 'overlap'),
    ([{'start':0,'end':1.1}], 'out_of_bounds'),
    ([{'start':True,'end':1}], 'invalid'),
])
def test_asr_under_budget_does_not_claim_uncovered_audio_complete(tmp_path,chunks,reason):
    value,model,_=engine(tmp_path,'asr')
    def generate(*args,**kwargs):
        return SimpleNamespace(text='The raw repeated repeated text.',segments=chunks,
                               language=['English'],generation_tokens=7)
    model.generate=generate
    try:
        result=value.transcribe(fields(),wav())
        assert result['finish_reason']=='incomplete'
        assert result['completion']['input_coverage']==reason
        assert result['text']=='The raw repeated repeated text.' and result['source_chunks']==chunks
        assert result['segments']==result['words']==[]
    finally:value.close()


@pytest.mark.parametrize('end',[1,1-1/16000,1+1/16000])
def test_asr_input_chunk_coverage_accepts_sample_rounding_without_claiming_word_times(end):
    finish,proof=worker._asr_completion([{'start':0,'end':.5},{'start':.5,'end':end}],1,3,128)
    assert finish=='stop' and proof=={'input_coverage':'complete','chunk_count':2,'tail_padding_seconds':0.0}


@pytest.mark.parametrize('duration,start',[(.48,0),(.548,0),(.56,0),(1/16000,0),
    (1-1/16000,0),(1200.4,1200),(2400.7,2400)])
def test_asr_known_final_one_second_padding_preserves_real_input_coverage(duration,start):
    chunks=([{'start':0,'end':start}] if start else [])+[{'start':start,'end':start+1}]
    finish,proof=worker._asr_completion(chunks,duration,3,128)
    assert finish=='stop' and proof['input_coverage']=='complete'
    assert proof['tail_padding_seconds']==pytest.approx(start+1-duration)
    assert chunks[-1]['end']==start+1  # padded source metadata is never rewritten


@pytest.mark.parametrize('duration,chunks',[
    (.48,[{'start':0,'end':.8}]),  # arbitrary extension is not the selected 1 s minimum
    (.48,[{'start':0,'end':1.01}]),
    (.48,[{'start':0,'end':1+1/16000}]),  # even one extra processed frame is not known padding
    (.48,[{'start':-1/16000,'end':1-1/16000}]),
    (.48,[{'start':.1,'end':1.1}]),  # a padded endpoint cannot hide the missing beginning
    (1.48,[{'start':0,'end':1},{'start':.9,'end':1.9}]),
    (1.48,[{'start':0,'end':.9},{'start':1,'end':2}]),
    (1.48,[{'start':0,'end':1.48},{'start':1.48,'end':2.48}]),
    (1.48,[{'start':0,'end':1.48},{'start':1.49,'end':2.49}]),
    (.48,[{'start':0,'end':1},{'start':1,'end':2}]),  # padding only belongs to the final chunk
    (2.2,[{'start':0,'end':1},{'start':1,'end':2}]),  # the unexplained tail is still missing
    (1.2,[{'start':0,'end':2}]),  # source longer than the selected minimum has no padding
])
def test_asr_padding_does_not_relax_gap_overlap_or_outside_input_checks(duration,chunks):
    finish,proof=worker._asr_completion(chunks,duration,3,128)
    assert finish=='incomplete' and proof['input_coverage']!='complete'
    assert proof['tail_padding_seconds']==0.0


def test_asr_known_padding_does_not_override_generation_limit():
    finish,proof=worker._asr_completion([{'start':0,'end':1}],.48,128,128)
    assert finish=='length' and proof['input_coverage']=='complete'
    assert proof['tail_padding_seconds']==pytest.approx(.52)


@pytest.mark.parametrize('duration',[.48,.56])
def test_worker_reports_padding_without_changing_short_source_audio_or_raw_text(tmp_path,duration):
    value,model,_=engine(tmp_path,'asr')
    try:
        audio=wav(duration)
        result=value.transcribe(fields(),audio)
        assert model.calls[0][1]==audio and model.calls[0][2]['min_chunk_duration']==1.0
        assert result['duration']==duration and result['source_chunks'][0]['end']==1
        assert result['text']=='Test original transcript.' and result['finish_reason']=='stop'
        assert result['completion']['tail_padding_seconds']==pytest.approx(1-duration)
    finally:value.close()


def test_asr_empty_transcript_can_have_complete_audio_coverage(tmp_path):
    value,model,_=engine(tmp_path,'asr')
    model.generate=lambda *a,**kw:SimpleNamespace(text='',segments=[{'start':0,'end':1,'text':''}],generation_tokens=0)
    try:
        result=value.transcribe(fields(),wav())
        assert result['finish_reason']=='stop' and result['text']==''
    finally:value.close()


def test_clone_passes_full_reference_language_temperature_budget_and_all_chunks(tmp_path):
    value,model,loaded=engine(tmp_path,'tts')
    try:
        data=value.speech(speech(temperature=0))
        with wave.open(io.BytesIO(data),'rb') as stream:
            assert stream.getframerate()==24000 and stream.getnframes()==2400 and stream.getnchannels()==1
        args=model.calls[0][1]
        assert args['ref_text']=='Test reference.' and args['lang_code']=='Chinese'
        assert args['temperature']==0 and args['max_tokens']==128 and args['split_pattern']==r'(?!)'
        assert model.calls[0][2]==wav(.2) and model.calls[0][0]==loaded[0]!=threading.get_ident()
    finally:value.close()


@pytest.mark.parametrize('change',[{'voice':'Cherry'},{'ref_text':''},{'ref_audio':'bad!'},
    {'temperature':float('nan')},{'temperature':True},{'max_tokens':True},{'max_tokens':0},
    {'response_format':'mp3'},{'ref_audio':base64.b64encode(wav(8.01)).decode()},{'input':'\0bad'},
    {'model':MODEL_IDS['asr']},{'unsupported':1}])
def test_invalid_clone_never_loads_or_falls_back(tmp_path,change):
    value,model,loaded=engine(tmp_path,'tts')
    try:
        with pytest.raises(worker.WorkerError):value.speech(speech(**change))
        assert not loaded and not model.calls
    finally:value.close()


@pytest.mark.parametrize('change',[{'model':MODEL_IDS['tts']},{'max_tokens':'0'},{'max_tokens':'NaN'},
    {'language':'unrecognized'},{'response_format':'text'},{'word_timestamps':'bad'},{'unknown':'x'}])
def test_invalid_asr_never_loads(tmp_path,change):
    value,model,loaded=engine(tmp_path,'asr')
    try:
        with pytest.raises(worker.WorkerError):value.transcribe(fields(**change),wav())
        assert not loaded and not model.calls
    finally:value.close()


@pytest.mark.parametrize('role',['asr','tts'])
def test_role_route_and_components_are_not_inferred_from_model_name(tmp_path,role):
    value,model,loaded=engine(tmp_path,role)
    try:
        with pytest.raises(worker.WorkerError):value.speech(speech()) if role=='asr' else value.transcribe(fields(),wav())
        if role=='asr':model._tokenizer=None
        else:model.speech_tokenizer=SimpleNamespace(has_encoder=False,decoder=object())
        with pytest.raises(worker.WorkerError) as caught:value.transcribe(fields(),wav()) if role=='asr' else value.speech(speech())
        assert caught.value.code=='AUDIO_MODEL_COMPONENTS_MISSING' and not model.calls
    finally:value.close()


@pytest.mark.parametrize('broken',['nan','limit','empty'])
def test_invalid_tts_native_result_is_not_published(tmp_path,broken):
    value,model,_=engine(tmp_path,'tts')
    if broken=='nan':model.sample=np.array([np.nan],dtype=np.float32)
    if broken=='limit':model.tokens=128
    if broken=='empty':model.sample=np.array([],dtype=np.float32)
    try:
        with pytest.raises(worker.WorkerError) as caught:value.speech(speech())
        assert caught.value.status==500
    finally:value.close()


@pytest.mark.parametrize('samples,streaming',[(None,False),(True,False),(2401,False),(2400,True)])
def test_tts_sample_count_or_stream_fragment_cannot_be_published_as_complete(tmp_path,samples,streaming):
    value,model,_=engine(tmp_path,'tts')
    model.generate=lambda **args:iter([SimpleNamespace(audio=model.sample,sample_rate=24000,
        token_count=30,samples=samples,is_streaming_chunk=streaming)])
    try:
        with pytest.raises(worker.WorkerError) as caught:value.speech(speech())
        assert caught.value.code=='AUDIO_TTS_RESULT_INVALID' and value.completed==0
    finally:value.close()


def test_tts_all_complete_items_are_preserved_and_counted(tmp_path):
    value,model,_=engine(tmp_path,'tts')
    model.generate=lambda **args:iter([SimpleNamespace(audio=model.sample,sample_rate=24000,
        token_count=30,samples=len(model.sample)) for _ in range(2)])
    try:
        data=value.speech(speech())
        with wave.open(io.BytesIO(data),'rb') as stream:
            assert stream.getnframes()==4800
            expected=(model.sample*32767).astype('<i2').tobytes()*2
            assert stream.readframes(4800)==expected
    finally:value.close()


@pytest.mark.parametrize('role,limit',[('asr',False),('asr',True),('tts',False),('tts',True)])
def test_worker_emits_one_bounded_terminal_diagnostic_without_content(tmp_path,capsys,role,limit):
    value,model,_=engine(tmp_path,role)
    if limit:model.tokens=128
    try:
        if role=='tts' and limit:
            with pytest.raises(worker.WorkerError):value.speech(speech())
        else:value.transcribe(fields(),wav()) if role=='asr' else value.speech(speech())
    finally:value.close()
    rows=[json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith('{')]
    terminal=[row for row in rows if row.get('event')=='audio_execution_finished']
    assert len(terminal)==1 and terminal[0]['role']==role
    assert terminal[0]['outcome']==('output_limit' if limit else 'complete')
    assert type(terminal[0]['elapsed_ms']) is int and terminal[0]['elapsed_ms']>=0
    if role=='tts' and not limit:assert terminal[0]['output_frames']==2400 and terminal[0]['output_rate']==24000
    assert not {'text','ref_text','ref_audio','model_path','token'} & terminal[0].keys()


def test_busy_refusal_and_health_do_not_wait_for_native_inference(tmp_path):
    value,model,_=engine(tmp_path,'asr');started,release=threading.Event(),threading.Event();model.block=started,release
    result=[];thread=threading.Thread(target=lambda:result.append(value.transcribe(fields(),wav())));thread.start()
    try:
        assert started.wait(2) and value.busy and value.loaded
        with pytest.raises(worker.WorkerError) as caught:value.transcribe(fields(),wav())
        assert caught.value.status==429 and len(model.calls)==1
    finally:release.set();thread.join(3);value.close()


@contextmanager
def http(tmp_path,role):
    value,model,_=engine(tmp_path,role);server=worker.AudioHTTPServer(value,TOKEN)
    thread=threading.Thread(target=lambda:server.serve_forever(poll_interval=.01),daemon=True);thread.start()
    try:yield value,model,server,f'http://127.0.0.1:{server.server_port}/v1'
    finally:server.shutdown();server.server_close();thread.join(2)


@pytest.mark.parametrize('role',['asr','tts'])
def test_real_loopback_omlx_client_roundtrip_and_role_isolation(tmp_path,role):
    with http(tmp_path,role) as (value,model,server,url):
        client=OmlxClient(base_url=url,api_key=TOKEN,normalize_base_url=False)
        if role=='asr':
            source=tmp_path/'input.wav';source.write_bytes(wav())
            result=client.audio_transcriptions(source,MODEL_IDS[role],max_tokens=128)
            assert result['text'] and result['words']==[]
        else:
            dest=tmp_path/'out.wav';args=speech();client.audio_speech(args.pop('input'),args.pop('model'),args.pop('voice'),dest,extra_fields=args)
            assert dest.read_bytes()[:4]==b'RIFF'
        assert value.completed==1
        wrong='/audio/speech' if role=='asr' else '/audio/transcriptions'
        with pytest.raises(error.HTTPError) as caught:
            request.urlopen(request.Request(url+wrong,b'{}',{'Authorization':'Bearer '+TOKEN,'Content-Type':'application/json'}))
        assert caught.value.code==404 and len(model.calls)==1


@pytest.mark.parametrize('change',[{'Authorization':'Bearer wrong'},{'Origin':'https://invalid.example'},{'Host':'remote.invalid'}])
def test_unauthorized_http_cannot_load_model(tmp_path,change):
    with http(tmp_path,'asr') as (value,model,server,url):
        headers={'Authorization':'Bearer '+TOKEN,**change}
        with pytest.raises(error.HTTPError):request.urlopen(request.Request(url.removesuffix('/v1')+'/health',headers=headers))
        assert not value.loaded and not model.calls


def test_child_ready_does_not_import_mlx_or_load_model_and_parent_pipe_ends_it(tmp_path):
    path=installed(tmp_path/'asr','asr');info=inspect_model(path,role='asr')
    import os,select
    env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1]),'YT2ZH_AUDIO_TOKEN':TOKEN}
    child=subprocess.Popen([sys.executable,'-B','-m','yt2zh.audio_worker','--role','asr','--model-path',str(path),
        '--model-sha256',info['model_sha256'],'--parent-pid',str(os.getpid())],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env)
    try:
        assert select.select([child.stdout],[],[],5)[0]
        ready=json.loads(child.stdout.readline());assert ready['worker_protocol']=='yt2zh_audio_v1' and ready['model_loaded'] is False and ready['role']=='asr'
        child.stdin.close();assert child.wait(timeout=5)==0
    finally:
        if child.poll() is None:child.terminate();child.wait(timeout=5)
        child.stdout.close();child.stderr.close()


def form(parts):
    chunks=[]
    for name,payload in parts:
        filename='; filename="input.wav"' if name=='file' else ''
        chunks.append(b'--test-boundary\r\n'+('Content-Disposition: form-data; name="'+name+'"'+filename+'\r\n\r\n').encode()+payload+b'\r\n')
    return b''.join(chunks)+b'--test-boundary--\r\n'


@pytest.mark.parametrize('change',['duplicate_model','duplicate_file','unsupported','missing_file','duplicate_granularity'])
def test_multipart_ambiguity_is_rejected_before_native_execution(change):
    parts=[('model',MODEL_IDS['asr'].encode()),('file',wav())]
    if change=='duplicate_model':parts.append(parts[0])
    if change=='duplicate_file':parts.append(parts[1])
    if change=='unsupported':parts.append(('text',b'not an ASR hint'))
    if change=='missing_file':parts.pop()
    if change=='duplicate_granularity':parts += [('timestamp_granularities[]',b'word')]*2
    with pytest.raises(worker.WorkerError):worker._multipart('multipart/form-data; boundary=test-boundary',form(parts))


def test_distinct_supported_granularities_do_not_fabricate_word_response():
    fields,audio=worker._multipart('multipart/form-data; boundary=test-boundary',form([
        ('model',MODEL_IDS['asr'].encode()),('timestamp_granularities[]',b'word'),('timestamp_granularities[]',b'segment'),('file',wav())]))
    assert fields=={'model':MODEL_IDS['asr']} and audio==wav()


def test_json_duplicate_model_is_not_last_value_wins(tmp_path):
    with http(tmp_path,'tts') as (value,model,server,url):
        raw=json.dumps(speech()).encode();raw=b'{"model":"other",'+raw[1:]
        with pytest.raises(error.HTTPError) as caught:
            request.urlopen(request.Request(url+'/audio/speech',raw,{'Authorization':'Bearer '+TOKEN,'Content-Type':'application/json'}))
        assert caught.value.code==422 and not model.calls and not value.loaded


def test_python_offline_guard_rejects_connect_and_external_dns_without_real_network(monkeypatch):
    handlers=[];monkeypatch.setattr(worker,'_NETWORK_GUARD',False)
    monkeypatch.setattr(worker.sys,'addaudithook',handlers.append)
    worker.install_offline_network_guard();worker.install_offline_network_guard();assert len(handlers)==1
    for event,args in [('socket.connect',(None,('example.invalid',443))),('socket.sendto',(None,b'bytes',('example.invalid',53))),
                       ('socket.getaddrinfo',('example.invalid',443)),('socket.gethostbyname',(b'example.invalid',))]:
        with pytest.raises(PermissionError):handlers[0](event,args)
    handlers[0]('socket.bind',(None,('127.0.0.1',0)));handlers[0]('socket.gethostbyname',('localhost',))


def test_reference_cache_uses_complete_audio_and_text_even_when_weak_signature_collides(tmp_path):
    value,model,_=engine(tmp_path,'tts');model._icl_cache={};states=[]
    original=model.generate
    def generate(**args):
        states.append((threading.get_ident(),dict(model._icl_cache)))
        model._icl_cache['weak_same_length_and_sum']='cached-reference'
        yield from original(**args)
    model.generate=generate
    first=wav(.2)
    second=bytearray(first);second[44:48]=b'\2\0\0\0'  # same length and PCM sum as two 1 samples
    try:
        value.speech(speech(ref_audio=base64.b64encode(first).decode()))
        value.speech(speech(ref_audio=base64.b64encode(first).decode()))
        value.speech(speech(ref_audio=base64.b64encode(second).decode()))
        value.speech(speech(ref_audio=base64.b64encode(second).decode(),ref_text='Corrected reference.'))
        assert [state for _,state in states]==[{}, {'weak_same_length_and_sum':'cached-reference'}, {}, {}]
        assert len({thread for thread,_ in states})==1
    finally:value.close()
