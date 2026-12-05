"""Lazy project-owned audio workers; no model activation from inspection."""
from __future__ import annotations
import atexit
import json
import os
from pathlib import Path
import secrets
import select
import subprocess
import threading
import time

from yt2zh.audio_model import MODEL_IDS, inspect_model, verify_model
from yt2zh.model_discovery import LinkedSnapshot
from yt2zh.backends.omlx_client import OmlxClient, OmlxError
from yt2zh.errors import JobCanceledError
from yt2zh.managed_alignment import ManagedAlignmentProcess, runtime_python, _verify_runtime, _CALL_LOCK

_WORKERS={}
_WORKERS_LOCK=threading.Lock()


def inspect_audio(role,model_path=None):
    try:
        report = inspect_model(model_path, role=role)
    except LinkedSnapshot as error:
        return {"available": False, "role": role, "issue": "model_files", "error": str(error)}
    except (OSError, ValueError, TypeError):
        return {"available": False, "role": role, "issue": "model_files",
                "error": "未找到此角色的完整模型。可选择已下载目录，或手动获取模型后重新检查。"}
    try:
        runtime_python()
    except (OSError, ValueError, TypeError, OmlxError):
        return {"available": False, "role": role, "issue": "runtime",
                "error": "已找到音频模型，但当前版本缺少本机 MLX 音频运行环境。"}
    capabilities = {"chat": "unsupported", "asr": "declared" if role == "asr" else "unsupported",
                    "tts": "declared" if role == "tts" else "unsupported",
                    "voice_clone": "declared" if role == "tts" else "unsupported"}
    return {"available": True, **report, "capabilities": capabilities}


class ManagedAudioProcess(ManagedAlignmentProcess):
    def __init__(self,binding,role):
        super().__init__(binding);self.role=role

    def idle(self):
        if self.process is None or self.process.poll() is not None:return True
        import http.client
        from urllib.parse import urlsplit
        target=urlsplit(self.base_url);connection=http.client.HTTPConnection(target.hostname,target.port,timeout=1)
        try:
            connection.request('GET','/health',headers={'Authorization':'Bearer '+self.token})
            response=connection.getresponse();value=json.loads(response.read(8193))
            return (response.status==200 and isinstance(value,dict) and value.get('worker_protocol')=='yt2zh_audio_v1'
                and value.get('role')==self.role and value.get('model_id')==self.binding.model_id and value.get('busy') is False)
        except (OSError,ValueError,http.client.HTTPException):return False
        finally:connection.close()

    def start(self,check_cancel=lambda:None):
        with self._lock:
            check_cancel()
            if self.process is not None and self.process.poll() is None:return self.base_url,self.token
            self.close()
            try:verify_model(self.binding.local_model_path,self.binding.local_model_sha256,role=self.role)
            except (OSError,ValueError,TypeError):
                self.last_error='AUDIO_MODEL_CHANGED'
                raise OmlxError('本机音频模型缺失或变化，请重新检查目录',error_kind=self.last_error) from None
            interpreter=runtime_python();_verify_runtime(interpreter,full=True)
            source=str(Path(__file__).resolve().parents[1])
            bootstrap='import sys;sys.path.insert(0,'+repr(source)+');from yt2zh.audio_worker import main;raise SystemExit(main())'
            env={k:os.environ[k] for k in ('HOME','TMPDIR','LANG','LC_ALL') if k in os.environ}
            self.token=secrets.token_urlsafe(32)
            env.update(PATH='/usr/bin:/bin:/usr/sbin:/sbin',HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',
                HF_HUB_DISABLE_TELEMETRY='1',TOKENIZERS_PARALLELISM='false',YT2ZH_AUDIO_TOKEN=self.token)
            args=[str(interpreter),'-I','-B','-c',bootstrap,'--role',self.role,'--model-path',self.binding.local_model_path,
                  '--model-id',self.binding.model_id,'--model-sha256',self.binding.local_model_sha256,'--port','0','--parent-pid',str(os.getpid())]
            try:
                self.process=subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                    env=env,close_fds=True,bufsize=0)
                child=self.process
                def drain():
                    for line in iter(child.stderr.readline,b''):
                        try:row=json.loads(line[:4096])
                        except (ValueError,UnicodeError):continue
                        if not isinstance(row,dict) or row.get('event') not in {'audio_startup_failed','audio_model_load_failed','audio_inference_failed','audio_request_failed','audio_execution_finished'}:continue
                        from yt2zh.diagnostics import safe_audio_event
                        self._stderr.append(safe_audio_event(row))
                self._stderr_thread=threading.Thread(target=drain,name='yt2zh-audio-stderr',daemon=True);self._stderr_thread.start()
                deadline=time.monotonic()+45;raw=bytearray()
                while time.monotonic()<deadline:
                    check_cancel()
                    if child.poll() is not None:raise ValueError('child_exited')
                    if not select.select([child.stdout],[],[],.05)[0]:continue
                    block=os.read(child.stdout.fileno(),4097-len(raw))
                    if not block:raise ValueError('stdout_closed')
                    raw.extend(block)
                    if len(raw)>4096:raise ValueError('ready_too_large')
                    if b'\n' not in raw:continue
                    value=json.loads(bytes(raw).split(b'\n',1)[0])
                    from urllib.parse import urlsplit
                    target=urlsplit(value.get('base_url','')) if isinstance(value,dict) else None
                    if (target is None or value.get('event')!='ready' or value.get('worker_protocol')!='yt2zh_audio_v1'
                            or value.get('pid')!=child.pid or value.get('role')!=self.role or value.get('model_id')!=self.binding.model_id
                            or target.scheme!='http' or target.hostname!='127.0.0.1' or not target.port or target.path!='/v1'
                            or target.username is not None or target.password is not None or target.query or target.fragment):
                        raise ValueError('invalid_ready')
                    self.base_url=value['base_url'];self.last_error=None
                    return self.base_url,self.token
                raise ValueError('startup_timeout')
            except JobCanceledError:self.close();raise
            except (OSError,ValueError,TypeError,KeyError,UnicodeError):
                self.last_error='AUDIO_START_FAILED';self.close()
                raise OmlxError('本机音频进程启动失败，请导出诊断日志',error_kind=self.last_error) from None


def worker_for(binding,role):
    key=(role,binding.local_model_path,binding.local_model_sha256,binding.model_id)
    with _WORKERS_LOCK:
        if key in _WORKERS:return _WORKERS[key]
        previous=tuple(_WORKERS.items())
    if any(not worker.idle() for _,worker in previous):
        raise OmlxError('本机音频模型仍在处理上一请求，尚未切换或卸载',error_kind='AUDIO_BUSY')
    for _,worker in previous:worker.close()
    with _WORKERS_LOCK:
        if tuple(_WORKERS.items())!=previous:
            raise OmlxError('本机音频进程状态已变化，请重试',error_kind='AUDIO_BUSY')
        _WORKERS.clear();_WORKERS[key]=ManagedAudioProcess(binding,role)
        return _WORKERS[key]



def has_native_workers():
    """Pure registry observation; no health queries, process start or models."""
    from yt2zh import managed_alignment as alignment
    with _WORKERS_LOCK:audio=bool(_WORKERS)
    with alignment._WORKERS_LOCK:aligners=bool(alignment._WORKERS)
    from yt2zh import managed_text
    with managed_text._WORKERS_LOCK:
        text = bool(managed_text._WORKERS)
    return audio or aligners or text


def release_idle_native_workers(is_canceled=lambda:False,on_wait=None):
    """Stage-slot owner reclaims idle processes before its memory admission.

    The caller must already own the scheduler's provisional inference slot.
    This preserves other stages' warm models between their HTTP requests. A
    busy/unknown native process is observed until idle, never force-stopped.
    """
    from yt2zh import managed_alignment as alignment
    reported=False
    while True:
        if is_canceled():raise JobCanceledError()
        acquired=_CALL_LOCK.acquire(timeout=.05)
        if acquired:
            try:
                with _WORKERS_LOCK:audio=tuple(_WORKERS.items())
                with alignment._WORKERS_LOCK:aligners=tuple(alignment._WORKERS.items())
                idle=True
                for _,worker in audio+aligners:
                    if is_canceled():raise JobCanceledError()
                    if not worker.idle():idle=False;break
                if idle:
                    if is_canceled():raise JobCanceledError()
                    with _WORKERS_LOCK:
                        if tuple(_WORKERS.items())!=audio:continue
                    with alignment._WORKERS_LOCK:
                        if tuple(alignment._WORKERS.items())!=aligners:continue
                    # Retain ownership until exit succeeds. A failed close must
                    # remain diagnosable and eligible for app shutdown cleanup.
                    for _,worker in audio+aligners:worker.close()
                    with _WORKERS_LOCK:
                        for key,worker in audio:
                            if _WORKERS.get(key) is worker:_WORKERS.pop(key)
                    with alignment._WORKERS_LOCK:
                        for key,worker in aligners:
                            if alignment._WORKERS.get(key) is worker:alignment._WORKERS.pop(key)
                    from yt2zh import managed_text
                    with managed_text._WORKERS_LOCK:
                        text_count = len(managed_text._WORKERS)
                    managed_text.close_text_workers()
                    return len(audio)+len(aligners)+text_count
            finally:_CALL_LOCK.release()
        if on_wait is not None and not reported:on_wait();reported=True
        time.sleep(.1)


def close_audio_workers():
    with _WORKERS_LOCK:
        values=list(_WORKERS.values());_WORKERS.clear()
    for value in values:value.close()


def audio_diagnostics():
    with _WORKERS_LOCK:values=list(_WORKERS.values())
    return [{'role':v.role,'state':'running' if v.process is not None and v.process.poll() is None else 'stopped',
             'exit_code':v.last_exit_code,'error_code':v.last_error,'events':list(v._stderr)} for v in values]


atexit.register(close_audio_workers)


class NativeAudioClient(OmlxClient):
    provider='native_mlx_audio'
    service_name='App本机音频'
    def __init__(self,binding,role,**params):
        if role not in MODEL_IDS or binding.model_id!=MODEL_IDS[role]:raise OmlxError('本机音频角色与模型ID不匹配')
        super().__init__(**params);self.binding,self.role=binding,role
    @property
    def origin(self):return 'native-mlx-audio://local-audio/'+self.role
    def validate_configuration(self):
        try:verify_model(self.binding.local_model_path,self.binding.local_model_sha256,role=self.role)
        except (OSError,ValueError,TypeError):raise OmlxError('本机音频模型缺失或变化，请重新检查目录',error_kind='AUDIO_MODEL_CHANGED') from None
    def _prepare_upload(self,path):
        # Native worker consumes existing full PCM; never transparently lossy-transcode.
        self._check_cancel();return Path(path)
    def audio_speech(self,text,model,voice,out_path,extra_fields=None):
        fields=dict(extra_fields or {});fields['max_tokens']=self.binding.max_tokens
        return super().audio_speech(text,model,voice,out_path,extra_fields=fields)
    def _inspect_http_error(self,request,status):return True
    def _http_error_hint(self,raw):
        try:code=json.loads(raw).get('error',{}).get('code')
        except (ValueError,TypeError,AttributeError):return None
        return {'AUDIO_MODEL_LOAD_FAILED':'本机音频模型加载失败，请导出诊断日志',
            'AUDIO_MODEL_COMPONENTS_MISSING':'本机音频模型缺少完整编码器或词表组件',
            'AUDIO_BUSY':'本机音频仍在处理上一请求，请等待完成',
            'AUDIO_INFERENCE_FAILED':'本机音频推理失败；没有自动重发',
            'AUDIO_GENERATION_LIMIT':'本机配音达到生成上限，未采用可能截断的音频',
            'AUDIO_MODEL_CHANGED':'本机音频模型已变化，请重新检查目录'}.get(code)
    def _open(self,request,read_timeout=None,max_bytes=4*1024**2):
        expected='/v1/audio/transcriptions' if self.role=='asr' else '/v1/audio/speech'
        if request.get_method()!='POST' or request.selector!=expected:
            raise OmlxError('本机音频传输仅允许当前角色的明确推理请求')
        while not _CALL_LOCK.acquire(timeout=.05):self._check_cancel()
        try:
            started = time.monotonic()
            self._check_cancel();self.validate_configuration()
            from yt2zh.managed_text import close_text_workers
            close_text_workers()
            endpoint,token=worker_for(self.binding,self.role).start(self._check_cancel)
            from urllib.parse import urlsplit
            import urllib.request
            selected=urlsplit(endpoint);self._scheme,self._host,self._port=selected.scheme,selected.hostname,selected.port
            actual=urllib.request.Request(endpoint+request.selector.removeprefix('/v1'),data=request.data,
                headers={k:v for k,v in request.header_items() if k.lower() not in {'authorization','host'}},method='POST')
            actual.add_header('Authorization','Bearer '+token)
            actual.native_model = {"model_id": self.binding.model_id,
                                   "weights_sha256": self.binding.local_model_sha256}
            actual.native_setup_ms = (time.monotonic() - started) * 1000
            if hasattr(request,'inference_input_hash'):actual.inference_input_hash=request.inference_input_hash
            return super()._open(actual,read_timeout=read_timeout,max_bytes=max_bytes)
        finally:_CALL_LOCK.release()
