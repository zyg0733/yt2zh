"""Native audio transport/lifecycle retain stable durable identities."""
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from urllib import request
import wave
import pytest

from yt2zh import managed_audio as managed
from yt2zh.audio_model import inspect_model,MODEL_IDS
from yt2zh.backends.omlx_client import OmlxError
from yt2zh.errors import JobCanceledError
from yt2zh.request_state import RequestJournal,RequestReplayBlocked
from test_native_audio_model import installed
from test_native_audio_worker import wav


def binding(tmp_path,role):
    path=installed(tmp_path/role,role);value=inspect_model(path,role=role)
    return SimpleNamespace(local_model_path=str(path),local_model_sha256=value['model_sha256'],
        model_id=value['model_id'],max_tokens=128)


def client(value,role):return managed.NativeAudioClient(value,role,base_url='http://127.0.0.1/v1',api_key='',normalize_base_url=False)


def test_readonly_inspection_never_starts_process_or_claims_inference(tmp_path,monkeypatch):
    value=binding(tmp_path,'asr');monkeypatch.setattr(managed,'runtime_python',lambda:Path(sys.executable))
    monkeypatch.setattr(managed,'worker_for',lambda *a:pytest.fail('inspection activated worker'))
    result=managed.inspect_audio('asr',value.local_model_path)
    assert result['available'] and result['model_sha256']==value.local_model_sha256
    assert result['capabilities']=={'chat':'unsupported','asr':'declared','tts':'unsupported','voice_clone':'unsupported'}
    assert result['capability_status']=='declared_from_local_files_not_inference'


@pytest.mark.parametrize('role',['asr','tts'])
def test_only_role_endpoint_can_start_native_worker(tmp_path,monkeypatch,role):
    value=binding(tmp_path,role);monkeypatch.setattr(managed,'worker_for',lambda *a:pytest.fail('wrong endpoint started worker'))
    current=client(value,role)
    with pytest.raises(OmlxError):current.list_models()
    wrong='/audio/speech' if role=='asr' else '/audio/transcriptions'
    with pytest.raises(OmlxError):current._post_json(wrong,{})
    assert current.provider=='native_mlx_audio' and current.origin.endswith('/'+role)


@pytest.mark.parametrize('role',['asr','tts'])
def test_owned_child_ready_is_lazy_and_normal_close_terminates_it(tmp_path,monkeypatch,role):
    value=binding(tmp_path,role);monkeypatch.setattr(managed,'runtime_python',lambda:Path(sys.executable))
    monkeypatch.setattr(managed,'_verify_runtime',lambda *a,**kw:None)
    child=managed.ManagedAudioProcess(value,role)
    try:
        endpoint,token=child.start()
        req=request.Request(endpoint.removesuffix('/v1')+'/health',headers={'Authorization':'Bearer '+token})
        with request.urlopen(req,timeout=3) as response:health=json.load(response)
        assert health['model_loaded'] is False and health['role']==role and child.idle()
        assert child.start()==(endpoint,token);process=child.process
        assert token not in json.dumps(managed.audio_diagnostics())
    finally:child.close()
    assert process.poll() is not None


def test_busy_old_model_is_not_killed_when_switch_requested(tmp_path,monkeypatch):
    asr=binding(tmp_path,'asr');tts=binding(tmp_path,'tts');closed=[]
    old=SimpleNamespace(idle=lambda:False,close=lambda:closed.append(1))
    monkeypatch.setattr(managed,'_WORKERS',{('old',):old})
    with pytest.raises(OmlxError) as caught:managed.worker_for(tts,'tts')
    assert caught.value.error_kind=='AUDIO_BUSY' and not closed


def test_idle_old_audio_model_releases_before_switch(tmp_path,monkeypatch):
    value=binding(tmp_path,'tts');closed=[]
    old=SimpleNamespace(idle=lambda:True,close=lambda:closed.append(1))
    monkeypatch.setattr(managed,'_WORKERS',{('old',):old})
    created=managed.worker_for(value,'tts')
    assert closed==[1] and isinstance(created,managed.ManagedAudioProcess)
    assert managed.worker_for(value,'tts') is created


@pytest.mark.parametrize('role',['asr','tts'])
def test_real_transport_rewrites_ephemeral_port_token_but_durable_identity_stable(tmp_path,monkeypatch,role):
    value=binding(tmp_path,role);events=[];seen=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*a):pass
        def do_POST(self):
            seen.append((self.path,self.headers.get('Authorization'),self.rfile.read(int(self.headers['Content-Length']))))
            raw=b'{"text":"original","duration":1,"segments":[],"words":[]}' if role=='asr' else wav(.1,24000)
            self.send_response(200);self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    for n in range(2):
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        endpoint=f'http://127.0.0.1:{server.server_port}/v1'
        monkeypatch.setattr(managed,'worker_for',lambda *a:SimpleNamespace(start=lambda _: (endpoint,'ephemeral-'+str(n))))
        try:
            current=client(value,role);current.request_role=role;current.set_request_observer(lambda e:events.append(e) or None)
            if role=='asr':
                source=tmp_path/'source.wav';source.write_bytes(wav());assert current.audio_transcriptions(source,value.model_id,max_tokens=128)['text']=='original'
            else:
                dest=tmp_path/'output.wav';current.audio_speech('中文',value.model_id,None,dest,extra_fields={'ref_text':'reference'})
                assert json.loads(seen[-1][2])['max_tokens']==128 and dest.read_bytes()==wav(.1,24000)
        finally:server.shutdown();server.server_close();thread.join()
    assert seen[0][1]!=seen[1][1]
    prepared=[e for e in events if e['phase']=='prepared'];assert len(prepared)==2 and prepared[0]['request_key']==prepared[1]['request_key']


def test_model_change_is_blocked_before_transport_or_worker_start(tmp_path,monkeypatch):
    value=binding(tmp_path,'asr');(Path(value.local_model_path)/'vocab.json').write_text('{"changed":1}')
    monkeypatch.setattr(managed,'worker_for',lambda *a:pytest.fail('changed model started child'))
    source=tmp_path/'input.wav';source.write_bytes(wav())
    with pytest.raises(OmlxError) as caught:client(value,'asr').audio_transcriptions(source,value.model_id)
    assert caught.value.execution_state=='not_sent' and caught.value.error_kind=='AUDIO_MODEL_CHANGED'


def test_unknown_result_never_replays_through_a_new_worker_endpoint(tmp_path,monkeypatch):
    value=binding(tmp_path,'asr');seen=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*a):pass
        def do_POST(self):
            import socket
            self.rfile.read(int(self.headers['Content-Length']));seen.append(1)
            self.connection.shutdown(socket.SHUT_RDWR);self.connection.close()
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    endpoint=f'http://127.0.0.1:{server.server_port}/v1'
    monkeypatch.setattr(managed,'worker_for',lambda *a:SimpleNamespace(start=lambda _: (endpoint,'ephemeral')))
    current=client(value,'asr');current.request_role='asr';current.set_request_observer(RequestJournal(tmp_path))
    source=tmp_path/'input.wav';source.write_bytes(wav())
    try:
        with pytest.raises(OmlxError) as caught:current.audio_transcriptions(source,value.model_id)
        assert caught.value.execution_state=='unknown'
        with pytest.raises(RequestReplayBlocked):current.audio_transcriptions(source,value.model_id)
        assert seen==[1]
    finally:server.shutdown();server.server_close();thread.join()


def test_waiting_for_shared_gpu_lock_is_cancelable_without_starting_child(tmp_path,monkeypatch):
    value=binding(tmp_path,'asr');current=client(value,'asr');current.is_canceled=lambda:True
    monkeypatch.setattr(managed,'worker_for',lambda *a:pytest.fail('canceled call started child'))
    source=tmp_path/'input.wav';source.write_bytes(wav())
    with pytest.raises(JobCanceledError):current.audio_transcriptions(source,value.model_id)


def test_native_contract_upgrade_and_new_port_cannot_resend_unknown_payload(tmp_path,monkeypatch):
    """Runtime generation changes invalidate caches, not the durable wire guard."""
    value=binding(tmp_path,'asr');seen=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*a):pass
        def do_POST(self):
            import socket
            self.rfile.read(int(self.headers['Content-Length']))
            seen.append(self.server.server_port)
            self.connection.shutdown(socket.SHUT_RDWR);self.connection.close()
    servers=[ThreadingHTTPServer(('127.0.0.1',0),Handler) for _ in range(2)]
    threads=[threading.Thread(target=server.serve_forever,daemon=True) for server in servers]
    for thread in threads:thread.start()
    source=tmp_path/'input.wav';source.write_bytes(wav())
    try:
        for index,server in enumerate(servers):
            endpoint=f'http://127.0.0.1:{server.server_port}/v1'
            monkeypatch.setattr(managed,'worker_for',lambda *a:SimpleNamespace(start=lambda _: (endpoint,'ephemeral-'+str(index))))
            current=client(value,'asr');current.request_role='asr'
            from yt2zh.request_state import digest
            current.request_config_hash=digest({'native_worker':index+1})
            current.set_request_observer(RequestJournal(tmp_path))
            with pytest.raises(OmlxError if index==0 else RequestReplayBlocked):
                current.audio_transcriptions(source,value.model_id,max_tokens=128)
        assert seen==[servers[0].server_port]
        rows=RequestJournal(tmp_path)._data['attempts']
        assert len(rows)==1 and rows[0]['state']=='unknown' and not rows[0].get('retry_authorized',False)
    finally:
        for server in servers:server.shutdown();server.server_close()
        for thread in threads:thread.join()


def test_missing_runtime_does_not_request_another_model_download(tmp_path, monkeypatch):
    value = binding(tmp_path, "asr")

    def unavailable():
        raise OmlxError("synthetic runtime unavailable")

    monkeypatch.setattr(managed, "runtime_python", unavailable)
    assert managed.inspect_audio("asr", value.local_model_path)["issue"] == "runtime"
    assert managed.inspect_audio("asr", tmp_path / "missing")["issue"] == "model_files"
