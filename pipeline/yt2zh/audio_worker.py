"""Owned offline Qwen3 ASR / Base voice-clone worker (one role per process)."""
from __future__ import annotations
import argparse
import base64
from concurrent.futures import Future
from contextlib import redirect_stdout
from email import policy
from email.parser import BytesParser
import errno
import io
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import signal
import sys
import tempfile
import threading
import time
import wave

from yt2zh.alignment_worker import (AlignmentHTTPServer, AlignmentRequestHandler,
    WorkerError, _validate_token, _watch_parent)
from yt2zh.audio_model import MODEL_IDS, inspect_model, verify_model

WORKER_PROTOCOL='yt2zh_audio_v1'
ASR_MIN_CHUNK_SECONDS=1.0
MAX_AUDIO_BYTES=100*1024**2
MAX_REQUEST_BYTES=MAX_AUDIO_BYTES+64*1024
MAX_TTS_BYTES=20*1024**2
MAX_TEXT=10000
LANGUAGES={'en':'English','english':'English','zh':'Chinese','chinese':'Chinese',
    'ja':'Japanese','japanese':'Japanese','ko':'Korean','korean':'Korean','de':'German','german':'German',
    'fr':'French','french':'French','ru':'Russian','russian':'Russian','pt':'Portuguese','portuguese':'Portuguese',
    'es':'Spanish','spanish':'Spanish','it':'Italian','italian':'Italian','yue':'Cantonese','cantonese':'Cantonese'}
_NETWORK_GUARD=False


def _asr_completion(chunks, duration, tokens, budget):
    """Check input coverage, never invent utterance times or edit model text.

    MLX Audio 0.4.8 returns a start/end pair for every processed 16 kHz
    input chunk, including chunks whose transcript is empty. Its explicitly
    selected 1 s minimum pads a short final input with zeros. Only that final,
    continuous chunk may extend to exactly its start + 1 s; record the padding
    separately without changing the original chunk metadata or input duration.
    Resampling may round two model-rate samples, not a speech-sized gap. A low
    token count alone does not prove that every input was visited.
    """
    tolerance = 2 / 16000
    coverage = 'complete'
    tail_padding = 0.0
    if not isinstance(chunks, list) or not chunks:
        coverage = 'missing'
    else:
        end = 0.0
        for index, chunk in enumerate(chunks):
            if not isinstance(chunk, dict):
                coverage = 'invalid'; break
            start, stop = chunk.get('start'), chunk.get('end')
            if any(type(v) not in (int, float) or not math.isfinite(v) for v in (start, stop)):
                coverage = 'invalid'; break
            if start < 0 or start >= duration or stop <= start:
                coverage = 'out_of_bounds'; break
            if start > end + tolerance:
                coverage = 'gap'; break
            if start < end - tolerance:
                coverage = 'overlap'; break
            padded_tail = (index == len(chunks)-1 and 0 < duration-start < ASR_MIN_CHUNK_SECONDS
                           and stop > duration
                           and math.isclose(stop-start,ASR_MIN_CHUNK_SECONDS,rel_tol=0,abs_tol=1e-9))
            if stop > duration + tolerance and not padded_tail:
                coverage = 'out_of_bounds'; break
            if padded_tail:
                tail_padding = stop-duration
                end = duration
            else:
                end = stop
        if coverage == 'complete' and abs(end - duration) > tolerance:
            coverage = 'incomplete'
    finish = 'length' if tokens >= budget else 'stop' if coverage == 'complete' else 'incomplete'
    return finish, {'input_coverage': coverage,
                    'chunk_count': len(chunks) if isinstance(chunks, list) else 0,
                    'tail_padding_seconds': tail_padding}


def install_offline_network_guard():
    global _NETWORK_GUARD
    if _NETWORK_GUARD:return
    def deny(event,args):
        blocked=event in {'socket.connect','socket.sendto','socket.sendmsg'}
        if event in {'socket.getaddrinfo','socket.gethostbyname','socket.gethostbyname_ex','socket.gethostbyaddr','socket.getnameinfo'}:
            value=args[0][0] if event=='socket.getnameinfo' else args[0]
            if isinstance(value,bytes):value=value.decode('ascii',errors='replace')
            blocked=not isinstance(value,str) or value.lower().rstrip('.') not in {'localhost','127.0.0.1','::1'}
        if blocked:raise PermissionError(errno.EPERM,'AUDIO_OFFLINE_NETWORK_BLOCKED')
    sys.addaudithook(deny);_NETWORK_GUARD=True


def _text(value,limit,*,required=True):
    if not isinstance(value,str) or len(value)>limit or '\0' in value or required and not value.strip():
        raise WorkerError('AUDIO_TEXT_INVALID','音频请求正文缺失或超过安全限制',422)
    return value


def _language(value):
    if value is None or value=='' or isinstance(value,str) and value.casefold()=='auto':return None
    language=LANGUAGES.get(str(value).strip().casefold())
    if language is None:raise WorkerError('AUDIO_LANGUAGE_UNSUPPORTED','本机音频模型不支持所选语言',422)
    return language


def _limit(value,default):
    if value is None:return default
    if type(value) is str and value.isascii() and value.isdigit() and len(value)<=5:value=int(value)
    if type(value) is not int or not 1<=value<=65536:raise WorkerError('AUDIO_BUDGET_INVALID','音频输出上限须为1–65536的整数',422)
    return value


def _wav(audio,maximum_seconds,*,reference=False):
    if not isinstance(audio,bytes) or not 0<len(audio)<=MAX_AUDIO_BYTES:
        raise WorkerError('AUDIO_INPUT_INVALID','需要完整有界PCM WAV音频',422)
    try:
        with wave.open(io.BytesIO(audio),'rb') as stream:
            rate,n,width,channels=stream.getframerate(),stream.getnframes(),stream.getsampwidth(),stream.getnchannels()
            if (not 8000<=rate<=192000 or width!=2 or channels not in ((1,2) if reference else (1,))
                    or n<=0 or n>maximum_seconds*rate or stream.getcomptype()!='NONE'):
                raise ValueError()
            pcm=stream.readframes(n)
            if len(pcm)!=n*channels*2:raise ValueError()
        return rate,n,pcm
    except (EOFError,OSError,wave.Error,ValueError,OverflowError):
        raise WorkerError('AUDIO_INPUT_INVALID','音轨不是完整PCM16 WAV，或超过允许时长；未裁剪音频',422) from None


def _multipart(content_type,body):
    if (not isinstance(content_type,str) or len(content_type)>256 or '\r' in content_type or '\n' in content_type
            or not content_type.lower().startswith('multipart/form-data;')):
        raise WorkerError('AUDIO_MULTIPART_INVALID','转写请求须为multipart/form-data',422)
    try:
        envelope=('Content-Type: '+content_type+'\r\nMIME-Version: 1.0\r\n\r\n').encode('ascii')
        message=BytesParser(policy=policy.default).parsebytes(envelope+body)
        if not message.is_multipart() or message.defects or not message.get_boundary() or len(message.get_boundary())>70:raise ValueError()
        parts=list(message.iter_parts())
        if not 2<=len(parts)<=12:raise ValueError()
        fields,seen,audio={},set(),None
        for part in parts:
            name=part.get_param('name',header='content-disposition')
            if (part.is_multipart() or part.defects or part.get_content_disposition()!='form-data'
                    or part.get('Content-Transfer-Encoding') is not None
                    or name not in {'file','model','language','prompt','response_format','max_tokens','word_timestamps','timestamp_granularities[]'}):raise ValueError()
            value=part.get_payload(decode=True)
            if not isinstance(value,bytes):raise ValueError()
            if name=='timestamp_granularities[]':
                gran=value.decode('ascii')
                if gran not in {'word','segment'} or (name,gran) in seen:raise ValueError()
                seen.add((name,gran));continue
            if name in seen:raise ValueError()
            seen.add(name)
            if name=='file':
                if not part.get_filename() or not 0<len(value)<=MAX_AUDIO_BYTES:raise ValueError()
                audio=value
            else:
                if part.get_filename() is not None or len(value)>MAX_TEXT*4:raise ValueError()
                fields[name]=value.decode('utf-8')
        if audio is None or 'model' not in fields:raise ValueError()
        return fields,audio
    except (ValueError,UnicodeError,TypeError,KeyError):
        raise WorkerError('AUDIO_MULTIPART_INVALID','转写请求字段缺失、重复或音频不完整',422) from None


class AudioEngine:
    def __init__(self,model_path,role,*,expected_model_sha256,model_id=None,loader=None,temporary_root=None):
        if role not in MODEL_IDS:raise WorkerError('AUDIO_ROLE_INVALID','本机音频角色无效')
        self.role=role;self.model_id=model_id or MODEL_IDS[role]
        if self.model_id!=MODEL_IDS[role]:raise WorkerError('AUDIO_MODEL_ID_INVALID','本机音频模型ID与角色不一致')
        self.info=verify_model(model_path,expected_model_sha256,role=role)
        self.model_path=Path(self.info['model_path']);self.expected_model_sha256=expected_model_sha256
        self._loader,self._model=loader,None
        self._reference_identity=None
        self._lock,self._thread_lock=threading.Lock(),threading.Lock()
        self._queue=queue.Queue();self._thread=None;self._closed=False
        self._temporary_root=temporary_root;self.completed=0;self.max_seconds=7200

    @property
    def loaded(self):return self._model is not None
    @property
    def busy(self):return self._lock.locked()

    def _verify(self):
        try:verify_model(self.model_path,self.expected_model_sha256,role=self.role)
        except (ValueError,OSError,TypeError):raise WorkerError('AUDIO_MODEL_CHANGED','已下载音频模型已变化，请重新检查目录',409) from None

    def _load(self):
        self._verify()
        os.environ.update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',HF_HUB_DISABLE_TELEMETRY='1')
        if self._loader:model=self._loader(self.model_path)
        else:
            install_offline_network_guard()
            if self.role=='asr':from mlx_audio.stt.utils import load_model
            else:from mlx_audio.tts.utils import load_model
            model=load_model(self.model_path)
        self._verify()
        if self.role=='asr':
            if not callable(getattr(model,'generate',None)) or getattr(model,'_tokenizer',None) is None or getattr(model,'_feature_extractor',None) is None:
                raise WorkerError('AUDIO_MODEL_COMPONENTS_MISSING','本机ASR缺少可用词表或音频处理器',422)
        else:
            codec=getattr(model,'speech_tokenizer',None)
            if (not callable(getattr(model,'generate',None)) or getattr(model,'tokenizer',None) is None
                    or getattr(model,'speaker_encoder',None) is None or codec is None
                    or not getattr(codec,'has_encoder',False) or getattr(codec,'decoder',None) is None):
                raise WorkerError('AUDIO_MODEL_COMPONENTS_MISSING','本机克隆模型缺少完整词表、说话人或语音编解码组件',422)
        return model

    def transcribe(self,fields,audio):
        if self.role!='asr':raise WorkerError('AUDIO_ROUTE_UNSUPPORTED','当前本机音频进程不接受转写请求',404)
        if set(fields)-{'model','language','prompt','response_format','max_tokens','word_timestamps'}:
            raise WorkerError('AUDIO_FIELDS_UNSUPPORTED','转写请求含未支持字段',422)
        if fields.get('model')!=self.model_id:raise WorkerError('AUDIO_MODEL_NOT_CONFIGURED','请求模型与当前本机音频配置不一致',404)
        if fields.get('response_format','verbose_json')!='verbose_json' or fields.get('word_timestamps','false') not in {'true','false'}:
            raise WorkerError('AUDIO_RESPONSE_FORMAT_UNSUPPORTED','本机转写仅支持verbose_json；不提供独立词时',422)
        payload={'language':_language(fields.get('language')),'max_tokens':_limit(fields.get('max_tokens'),16384)}
        if fields.get('prompt') is not None:payload['system_prompt']=_text(fields['prompt'],4096,required=False)
        rate,frames,_=_wav(audio,self.max_seconds)
        return self._submit(payload,audio,frames/rate)

    def speech(self,payload):
        if self.role!='tts':raise WorkerError('AUDIO_ROUTE_UNSUPPORTED','当前本机音频进程不接受配音请求',404)
        if not isinstance(payload,dict) or set(payload)-{'model','input','voice','response_format','language','temperature','ref_audio','ref_text','max_tokens'}:
            raise WorkerError('AUDIO_FIELDS_UNSUPPORTED','配音请求字段无效或含未支持参数',422)
        if payload.get('model')!=self.model_id:raise WorkerError('AUDIO_MODEL_NOT_CONFIGURED','请求模型与当前本机音频配置不一致',404)
        if payload.get('response_format','wav')!='wav' or payload.get('voice') is not None:
            raise WorkerError('AUDIO_RESPONSE_FORMAT_UNSUPPORTED','本机Base模型只支持带参考的WAV克隆配音',422)
        args={'text':_text(payload.get('input'),MAX_TEXT),'ref_text':_text(payload.get('ref_text'),MAX_TEXT),
              'lang_code':_language(payload.get('language')) or 'auto','max_tokens':_limit(payload.get('max_tokens'),4096)}
        temperature=payload.get('temperature',.9)
        if type(temperature) not in (float,int) or not math.isfinite(temperature) or not 0<=temperature<=2:
            raise WorkerError('AUDIO_TEMPERATURE_INVALID','配音温度必须为0–2的有限数',422)
        args['temperature']=temperature
        value=payload.get('ref_audio')
        try:
            if not isinstance(value,str) or not 0<len(value)<=14*1024**2*4//3+4096:raise ValueError()
            audio=base64.b64decode(value,validate=True)
        except (ValueError,TypeError):raise WorkerError('AUDIO_REFERENCE_REQUIRED','本机克隆需要完整参考音频和对应参考文本',422) from None
        _wav(audio,8,reference=True)
        return self._submit(args,audio,None)

    def _submit(self,payload,audio,duration):
        if not self._lock.acquire(blocking=False):raise WorkerError('AUDIO_BUSY','本机音频模型仍在处理上一请求，请等待完成',429)
        try:
            future=Future()
            with self._thread_lock:
                if self._closed:raise WorkerError('AUDIO_STOPPING','本机音频进程正在退出',429)
                if self._thread is None:
                    self._thread=threading.Thread(target=self._loop,name='yt2zh-mlx-audio',daemon=True);self._thread.start()
                self._queue.put((future,payload,audio,duration))
            return future.result()
        finally:self._lock.release()

    def _loop(self):
        try:
            while True:
                task=self._queue.get()
                if task is None:return
                future,args,audio,duration=task
                if not future.set_running_or_notify_cancel():continue
                started=time.monotonic()
                summary={'event':'audio_execution_finished','role':self.role,'outcome':'failed'}
                try:
                    result=self._infer(args,audio,duration)
                    if self.role=='asr':
                        summary.update(outcome={'stop':'complete','length':'output_limit','incomplete':'incomplete'}[result['finish_reason']],
                                       generation_tokens=result['generation_tokens'])
                    else:
                        with wave.open(io.BytesIO(result),'rb') as stream:
                            summary.update(outcome='complete',output_frames=stream.getnframes(),output_rate=stream.getframerate())
                    future.set_result(result)
                except WorkerError as error:
                    summary['code']=error.code
                    if error.code=='AUDIO_GENERATION_LIMIT':summary['outcome']='output_limit'
                    future.set_exception(WorkerError(error.code,error.message,error.status))
                except BaseException as error:
                    print(json.dumps({'event':'audio_inference_failed','error_type':type(error).__name__}),file=sys.stderr,flush=True)
                    summary['code']='AUDIO_INFERENCE_FAILED'
                    future.set_exception(WorkerError('AUDIO_INFERENCE_FAILED','本机音频推理失败，未自动重发',500))
                finally:
                    summary['elapsed_ms']=max(0,round((time.monotonic()-started)*1000))
                    print(json.dumps(summary),file=sys.stderr,flush=True)
        finally:
            self._model=None
            if self._loader is None:
                try:
                    import mlx.core as mx
                    mx.synchronize();mx.clear_cache()
                except Exception:pass

    def _infer(self,args,audio,duration):
        self._verify()
        with redirect_stdout(sys.stderr):
            if self._model is None:
                try:self._model=self._load()
                except WorkerError:raise
                except Exception as error:
                    print(json.dumps({'event':'audio_model_load_failed','error_type':type(error).__name__}),file=sys.stderr,flush=True)
                    raise WorkerError('AUDIO_MODEL_LOAD_FAILED','本机音频模型加载失败；未下载或修改模型',422) from None
            with tempfile.TemporaryDirectory(prefix='yt2zh-native-audio-',dir=self._temporary_root) as directory:
                path=Path(directory)/'input.wav'
                descriptor=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
                with os.fdopen(descriptor,'wb') as stream:stream.write(audio)
                if self.role=='asr':
                    result=self._model.generate(str(path),verbose=False,min_chunk_duration=ASR_MIN_CHUNK_SECONDS,**args)
                    text=getattr(result,'text',None)
                    if not isinstance(text,str) or len(text)>1000000 or '\0' in text:
                        raise WorkerError('AUDIO_ASR_RESULT_INVALID','本机转写响应无效，原请求未重发',500)
                    tokens=getattr(result,'generation_tokens',None)
                    if type(tokens) is not int or tokens<0:raise WorkerError('AUDIO_ASR_RESULT_INVALID','本机转写缺少完整生成计数',500)
                    chunks=getattr(result,'segments',None)
                    finish,completion=_asr_completion(chunks,duration,tokens,args['max_tokens'])
                    # These are input chunks, never utterance or word times.
                    result={'text':text,'duration':duration,'segments':[],'words':[],
                        'source_chunks':chunks,'language':getattr(result,'language',None),
                        'generation_tokens':tokens,'finish_reason':finish,'completion':completion,
                        'model':self.model_id,'worker_protocol':WORKER_PROTOCOL}
                    try:
                        encoded=json.dumps(result,allow_nan=False)
                        if len(encoded.encode())>4*1024**2:raise ValueError()
                        result=json.loads(encoded)
                    except (ValueError,TypeError):raise WorkerError('AUDIO_ASR_RESULT_INVALID','本机转写元数据无效',500) from None
                else:
                    reference_identity=hashlib.sha256(hashlib.sha256(audio).digest()+args['ref_text'].encode()).hexdigest()
                    if reference_identity!=self._reference_identity:
                        cache=getattr(self._model,'_icl_cache',None)
                        if isinstance(cache,dict):cache.clear()
                        self._reference_identity=reference_identity
                    result=self._tts_bytes(self._model.generate(ref_audio=str(path),verbose=False,stream=False,split_pattern=r'(?!)',**args),args['max_tokens'])
        self.completed+=1
        return result

    def _tts_bytes(self,results,budget):
        import numpy as np
        pieces=[];rate=None;size=0;token_total=0
        for item in results:
            sr=getattr(item,'sample_rate',None);tokens=getattr(item,'token_count',None)
            declared_samples=getattr(item,'samples',None)
            audio=np.asarray(item.audio,dtype=np.float32)
            if (type(sr) is not int or sr!=24000 or rate is not None and sr!=rate
                    or audio.ndim!=1 or not len(audio) or not np.isfinite(audio).all()
                    or type(tokens) is not int or tokens<0
                    or type(declared_samples) is not int or declared_samples!=len(audio)
                    or getattr(item,'is_streaming_chunk',False)):
                raise WorkerError('AUDIO_TTS_RESULT_INVALID','本机配音未返回完整有限音频',500)
            token_total+=tokens
            if token_total>=budget:raise WorkerError('AUDIO_GENERATION_LIMIT','本机配音达到生成上限，未将可能截断音频作为成品',500)
            rate=sr;size+=len(audio)
            if size>rate*600 or size*2>64*1024**2:raise WorkerError('AUDIO_TTS_RESULT_INVALID','本机配音结果超出安全限制',500)
            pieces.append((np.clip(audio,-1,1)*32767).astype('<i2').tobytes())
        if not pieces:raise WorkerError('AUDIO_TTS_RESULT_INVALID','本机配音没有返回音频',500)
        output=io.BytesIO()
        with wave.open(output,'wb') as stream:
            stream.setnchannels(1);stream.setsampwidth(2);stream.setframerate(rate)
            for piece in pieces:stream.writeframesraw(piece)
        return output.getvalue()

    def close(self):
        with self._thread_lock:
            if self._closed:return
            self._closed=True;thread=self._thread
            if thread:self._queue.put(None)
        if thread and thread is not threading.current_thread():thread.join(timeout=2)


class AudioHTTPServer(AlignmentHTTPServer):
    def __init__(self,engine,token,port=0):
        super().__init__(engine,token,port)
        self.RequestHandlerClass=AudioRequestHandler


class AudioRequestHandler(AlignmentRequestHandler):
    server_version='yt2zh-audio/1'
    def _handle(self,operation):
        try:self._authorize();operation()
        except WorkerError as error:self._send(error.status,{'error':{'code':error.code,'message':error.message,'type':'native_audio_error'}})
        except (BrokenPipeError,ConnectionResetError,TimeoutError):self.close_connection=True
        except Exception as error:
            print(json.dumps({'event':'audio_request_failed','error_type':type(error).__name__}),file=sys.stderr,flush=True)
            try:self._send(500,{'error':{'code':'AUDIO_WORKER_FAILED','message':'本机音频请求失败','type':'native_audio_error'}})
            except (OSError,TimeoutError):pass
    def do_GET(self):
        def operation():
            if self.path!='/health':raise WorkerError('NOT_FOUND','本机音频没有该只读接口',404)
            engine=self.server.engine
            self._send(200,{'status':'ok','worker_protocol':WORKER_PROTOCOL,'role':engine.role,
                'model_id':engine.model_id,'model_loaded':engine.loaded,'busy':engine.busy,'completed':engine.completed})
        self._handle(operation)
    def do_POST(self):
        def operation():
            engine=self.server.engine
            expected='/v1/audio/transcriptions' if engine.role=='asr' else '/v1/audio/speech'
            if self.path!=expected:raise WorkerError('NOT_FOUND','当前本机音频角色没有该接口',404)
            lengths=self.headers.get_all('Content-Length',[])
            if (self.headers.get('Transfer-Encoding') is not None or len(lengths)!=1 or not lengths[0].isascii()
                    or not lengths[0].isdigit() or len(lengths[0])>12):raise WorkerError('LENGTH_REQUIRED','需要唯一明确请求长度',411)
            length=int(lengths[0]);limit=MAX_REQUEST_BYTES if engine.role=='asr' else MAX_TTS_BYTES
            if not 0<length<=limit:raise WorkerError('REQUEST_TOO_LARGE','音频请求超过本机安全限制',413)
            if self.headers.get('Content-Encoding','identity')!='identity':raise WorkerError('ENCODING_UNSUPPORTED','本机音频不接受压缩请求',415)
            types=self.headers.get_all('Content-Type',[])
            if len(types)!=1:raise WorkerError('CONTENT_TYPE_INVALID','需要唯一请求内容类型',415)
            body=self.rfile.read(length)
            if len(body)!=length:raise WorkerError('AUDIO_INPUT_INVALID','音频请求未完整接收',422)
            if engine.role=='asr':
                fields,audio=_multipart(types[0],body);self._send(200,engine.transcribe(fields,audio))
            else:
                if types[0].split(';')[0].strip().lower()!='application/json':raise WorkerError('CONTENT_TYPE_INVALID','配音请求需要JSON',415)
                def unique(pairs):
                    result={}
                    for key,value in pairs:
                        if key in result:raise ValueError()
                        result[key]=value
                    return result
                try:payload=json.loads(body,object_pairs_hook=unique,parse_constant=lambda v:(_ for _ in ()).throw(ValueError()))
                except (ValueError,UnicodeError,RecursionError):raise WorkerError('JSON_INVALID','配音请求JSON无效',422) from None
                data=engine.speech(payload)
                self.send_response(200);self.send_header('Content-Type','audio/wav');self.send_header('Content-Length',str(len(data)))
                self.send_header('Cache-Control','no-store');self.send_header('Connection','close');self.end_headers();self.wfile.write(data);self.close_connection=True
        self._handle(operation)


def main(argv=None):
    parser=argparse.ArgumentParser(description='yt2zh owned offline native audio worker')
    parser.add_argument('--role',choices=tuple(MODEL_IDS),required=True)
    parser.add_argument('--model-path',type=Path,required=True);parser.add_argument('--model-sha256',required=True)
    parser.add_argument('--model-id');parser.add_argument('--port',type=int,default=0);parser.add_argument('--parent-pid',type=int)
    args=parser.parse_args(argv)
    try:
        token=_validate_token(os.environ.pop('YT2ZH_AUDIO_TOKEN',''))
        if not 0<=args.port<=65535 or args.parent_pid is not None and (args.parent_pid<=1 or args.parent_pid!=os.getppid()):
            raise WorkerError('AUDIO_PARENT_INVALID','本机音频端口或父进程身份无效')
        install_offline_network_guard()
        engine=AudioEngine(args.model_path,args.role,expected_model_sha256=args.model_sha256,model_id=args.model_id)
        server=AudioHTTPServer(engine,token,args.port)
        print(json.dumps({'event':'ready','worker_protocol':WORKER_PROTOCOL,'pid':os.getpid(),'role':engine.role,
            'model_id':engine.model_id,'model_loaded':False,'base_url':f'http://127.0.0.1:{server.server_port}/v1'}),flush=True)
        stopped=threading.Event()
        if args.parent_pid:threading.Thread(target=_watch_parent,args=(server,args.parent_pid,stopped),daemon=True).start()
        handlers={}
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM,signal.SIGINT):
                handlers[sig]=signal.signal(sig,lambda *args:threading.Thread(target=server.shutdown,daemon=True).start())
        try:server.serve_forever(poll_interval=.25)
        finally:
            stopped.set();server.server_close()
            for sig,previous in handlers.items():signal.signal(sig,previous)
        return 0
    except WorkerError as error:
        print(json.dumps({'event':'audio_startup_failed','code':error.code}),file=sys.stderr,flush=True);return 2
    except Exception as error:
        print(json.dumps({'event':'audio_startup_failed','code':'AUDIO_START_FAILED','error_type':type(error).__name__}),file=sys.stderr,flush=True);return 2


if __name__=='__main__':raise SystemExit(main())
