"""Read-only, offline identity of explicitly installed native audio models."""
from __future__ import annotations
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import threading

from yt2zh.model_discovery import find_installed

MODEL_IDS = {'asr': 'qwen3-asr', 'tts': 'qwen3-tts-base'}
_NAMES = {'config.json', 'tokenizer.json', 'tokenizer_config.json', 'vocab.json', 'merges.txt',
          'special_tokens_map.json', 'preprocessor_config.json', 'processor_config.json',
          'generation_config.json', 'model.safetensors.index.json', 'chat_template.json',
          'chat_template.jinja', 'configuration.json'}
_CACHE, _LOCK = {}, threading.Lock()


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read(path, limit=32*1024**2, *, content=False):
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= limit:
        raise ValueError('音频模型含链接、非普通文件、空文件或超限文件')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if _stamp(os.fstat(fd)) != _stamp(before): raise ValueError('音频模型在检查时变化')
        sha, pieces, size = hashlib.sha256(), [], 0
        while block := os.read(fd, 1024*1024):
            size += len(block)
            if size > limit: raise ValueError('音频模型文件超限')
            sha.update(block)
            if content: pieces.append(block)
        if size != before.st_size or _stamp(os.fstat(fd)) != _stamp(before) or _stamp(path.lstat()) != _stamp(before):
            raise ValueError('音频模型在检查时变化')
        return {'size': size, 'sha256': sha.hexdigest()}, b''.join(pieces)
    finally: os.close(fd)


def _object(path):
    _, raw = _read(path, content=True)
    value = json.loads(raw, parse_constant=lambda value: (_ for _ in ()).throw(ValueError('非有限配置')))
    if not isinstance(value, dict) or value.get('model_file') or value.get('auto_map'):
        raise ValueError('音频模型配置无效或要求执行额外模型代码')
    return value


def _header(path):
    """Validate safetensors layout without importing MLX or reading tensor values."""
    descriptor=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        before=os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1:raise ValueError('模型权重不是安全普通文件')
        size=before.st_size
        with os.fdopen(descriptor,'rb',closefd=False) as stream:
            raw=stream.read(8)
            if len(raw)!=8:raise ValueError('权重头不完整')
            length=int.from_bytes(raw,'little')
            if not 0<length<=32*1024**2 or length+8>=size:raise ValueError('权重头或数据尺寸无效')
            def unique(pairs):
                value={}
                for key,item in pairs:
                    if key in value:raise ValueError('权重头有重复字段')
                    value[key]=item
                return value
            header=json.loads(stream.read(length),object_pairs_hook=unique)
        if not isinstance(header,dict) or not 1<=len(header)<=250000:raise ValueError('权重头无效')
        widths={'BOOL':1,'U8':1,'I8':1,'I16':2,'U16':2,'F16':2,'BF16':2,'I32':4,'U32':4,'F32':4,'I64':8,'U64':8,'F64':8,
                'F8_E4M3':1,'F8_E5M2':1,'F8E4M3':1,'F8E5M2':1}
        tensors={};intervals=[]
        for name,value in header.items():
            if name=='__metadata__':continue
            if not isinstance(name,str) or not name or not isinstance(value,dict):raise ValueError('权重项无效')
            dtype=value.get('dtype');shape=value.get('shape');offsets=value.get('data_offsets')
            if (dtype not in widths or not isinstance(shape,list) or len(shape)>32
                    or any(type(x) is not int or not 0<=x<=2**31 for x in shape)
                    or not isinstance(offsets,list) or len(offsets)!=2 or any(type(x) is not int for x in offsets)):
                raise ValueError('权重类型、维度或偏移无效')
            first,last=offsets
            if not 0<=first<last<=size-8-length or last-first!=math.prod(shape)*widths[dtype]:
                raise ValueError('权重声明尺寸与完整数据不一致')
            tensors[name]=last-first;intervals.append((first,last))
        cursor=0
        for first,last in sorted(intervals):
            if first!=cursor:raise ValueError('权重数据有重叠或未登记间隙')
            cursor=last
        if not tensors or cursor!=size-8-length:raise ValueError('权重数据缺失或含未登记尾部')
        if _stamp(os.fstat(descriptor))!=_stamp(before) or _stamp(path.lstat())!=_stamp(before):raise ValueError('权重在检查时变化')
        return tensors
    finally:os.close(descriptor)


def _weights(folder):
    names = {p.name for p in folder.iterdir() if p.name.endswith('.safetensors')}
    if not 1 <= len(names) <= 32: raise ValueError('音频模型权重不完整或数量超限')
    tensor_files={}
    for name in names:
        for tensor in _header(folder/name):
            if tensor in tensor_files:raise ValueError('权重分片含重复张量')
            tensor_files[tensor]=name
    index = folder/'model.safetensors.index.json'
    if index.exists() or index.is_symlink():
        mapping = _object(index).get('weight_map')
        if (not isinstance(mapping, dict) or not mapping or any(not isinstance(k,str) or not k for k in mapping)
                or any(not isinstance(v,str) or Path(v).name!=v or v not in names for v in mapping.values())
                or set(mapping.values()) != names or mapping!=tensor_files):
            raise ValueError('音频模型权重索引与实际文件不一致')
    return names,tensor_files


def inspect_model(model_path=None, *, role):
    if role not in MODEL_IDS: raise ValueError('音频模型角色无效')
    if not model_path:
        return find_installed(role, lambda path: inspect_model(path, role=role))
    path = Path(model_path)
    if (not path.is_absolute() or any(p in {'.','..'} for p in str(path).split('/'))
            or any(ord(c)<32 or ord(c)==127 for c in str(path))):
        raise ValueError('请选择已下载音频模型的绝对目录')
    root = path.lstat()
    if not stat.S_ISDIR(root.st_mode): raise ValueError('音频模型目录不存在或是链接')
    path = path.resolve(strict=True)
    config = _object(path/'config.json')
    if config.get('model_type') != ('qwen3_asr' if role=='asr' else 'qwen3_tts'):
        raise ValueError('所选模型与音频角色不一致')
    if role=='asr' and (not isinstance(config.get('thinker_config'),dict) or config['thinker_config'].get('model_type')!='qwen3_asr'):
        raise ValueError('所选目录不是Qwen3 ASR；强制对齐器不能用作转写模型')
    if role=='tts' and (config.get('tts_model_type')!='base' or not config.get('speaker_encoder_config')):
        raise ValueError('本机配音只接受带说话人编码器的Qwen3-TTS Base克隆模型')
    for name in ('tokenizer_config.json','preprocessor_config.json'):
        _object(path/name)
    if not (path/'tokenizer.json').exists() and not all((path/n).exists() for n in ('vocab.json','merges.txt')):
        raise ValueError('音频模型缺少完整BPE词表')
    folders = [path]
    if role=='tts':
        codec = path/'speech_tokenizer'
        if not stat.S_ISDIR(codec.lstat().st_mode): raise ValueError('缺少完整语音编码器目录')
        value = _object(codec/'config.json')
        if (value.get('model_type')!='qwen3_tts_tokenizer_12hz' or not value.get('encoder_config') or not value.get('decoder_config')
                or value.get('input_sample_rate')!=24000 or value.get('output_sample_rate')!=24000):
            raise ValueError('克隆模型缺少24kHz完整语音编码器或解码器')
        folders.append(codec)
    names, weights = set(), set()
    for folder in folders:
        prefix = '' if folder==path else 'speech_tokenizer/'
        found,tensors = _weights(folder)
        required=('encoder.','decoder.') if prefix else ('audio_tower.','model.') if role=='asr' else ('speaker_encoder.','talker.')
        if any(not any(name.startswith(component) for name in tensors) for component in required):
            raise ValueError('音频模型缺少真实编码器、解码器或说话人权重')
        weights.update(prefix+n for n in found)
        names.update(prefix+n for n in found)
        for n in _NAMES:
            f=folder/n
            if f.exists() or f.is_symlink():
                names.add(prefix+n)
                if n.endswith('.json'): _object(f)
    if len(names)>128: raise ValueError('音频模型文件数量超限')
    stamps = tuple((n,_stamp((path/n).lstat())) for n in sorted(names))
    directories = tuple((str(p.relative_to(path)),_stamp(p.lstat())) for p in folders)
    key=(role,str(path),directories,stamps)
    with _LOCK:
        if key in _CACHE: return json.loads(json.dumps(_CACHE[key]))
    files=[]
    for name in sorted(names):
        metadata,_=_read(path/name,8*1024**3 if name in weights else 32*1024**2)
        files.append({'name':name,**metadata})
    if (stamps != tuple((n,_stamp((path/n).lstat())) for n in sorted(names))
            or directories != tuple((str(p.relative_to(path)),_stamp(p.lstat())) for p in folders)):
        raise ValueError('音频模型在检查时变化')
    sha=hashlib.sha256(json.dumps(files,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    result={'role':role,'model_path':str(path),'model_id':MODEL_IDS[role],'model_sha256':sha,'files':files,
            'capabilities':{'asr':'declared','word_timestamps':'unsupported'} if role=='asr'
                else {'tts':'declared','voice_clone':'declared','preset_voice':'unsupported'},
            'capability_status':'declared_from_local_files_not_inference'}
    with _LOCK:
        if len(_CACHE)>=8:_CACHE.clear()
        _CACHE[key]=result
    return json.loads(json.dumps(result))


def verify_model(model_path, expected_sha256, *, role):
    if not isinstance(expected_sha256,str) or len(expected_sha256)!=64:
        raise ValueError('音频模型指纹无效')
    result=inspect_model(model_path,role=role)
    if result['model_sha256']!=expected_sha256: raise ValueError('音频模型已变化，请重新检查目录')
    return result
