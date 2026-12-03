"""R7-04 executable output/quality contract regressions."""
import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from yt2zh.schemas import JobOptions
from yt2zh.server import create_app

def test_wav_is_an_explicit_output_profile():
    assert JobOptions(output='wav').output == 'wav'

def test_quality_endpoint_is_not_missing_for_registered_job(tmp_path):
    app=create_app(tmp_path/'jobs',token='q')
    r=app.state.manager.create('local.wav',JobOptions(mock=True))
    r.status.state='done';r._save()
    with TestClient(app,headers={'X-YT2ZH-Token':'q'}) as c:
        res=c.get(f'/jobs/{r.job_id}/quality')
        assert res.status_code == 200
        assert res.json()['status']=='unknown'
        assert res.json()['export_allowed'] is False

from array import array
from types import SimpleNamespace
import wave
from yt2zh import quality, review, wavutil, subtitles
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.schemas import Segment, AlignArtifact, MuxOutputsArtifact
from yt2zh.stages import synthesize, align, mux
from yt2zh.backends.mock import mock_backends


def segment(**kwargs):
    return Segment(**(dict(id=1,start=0.0,end=1.0,text='Hello',text_zh='你好',tts_status='generated') | kwargs))

def test_pcm_scan_reads_actual_frames(tmp_path):
    p=tmp_path/'tone.wav';wavutil.write_wav(p,wavutil.sine(1.0))
    value=quality.audio_stats(p)
    assert value['duration']==1.0 and value['peak']>0 and value['clipped_fraction']==0

def test_pcm_truncated_file_rejected(tmp_path):
    p=tmp_path/'a.wav';wavutil.write_wav(p,wavutil.sine(1));p.write_bytes(p.read_bytes()[:-40])
    with pytest.raises(ValueError):quality.audio_stats(p)

@pytest.mark.parametrize('seconds,expected',[(59.9996,'00:01:00,000'),(3599.9996,'01:00:00,000'),(0,'00:00:00,000')])
def test_millisecond_timestamp_carry(seconds,expected):
    assert subtitles.timestamp_ms(round(seconds*1000))==expected

def test_subtitles_use_actual_rendered_interval():
    cues,issues=subtitles.make_cues([segment(end=2,rendered_start=0.2,rendered_end=1.25)],2)
    assert (cues[0].start_ms,cues[0].end_ms)==(200,1250) and not issues

def test_subtitle_serials_do_not_have_gaps():
    cues,issues=subtitles.make_cues([segment(text_zh=' '),segment(id=2,start=1,end=2)],2)
    assert subtitles.serialize(cues,False).startswith('1\n00:00:01,000')
    assert any(i['severity']=='blocker' for i in issues)

@pytest.mark.parametrize('changes',[{'start':-1},{'end':float('nan')},{'start':float('inf')},{'end':0},{'start':2,'end':3}])
def test_invalid_or_outside_subtitle_windows_are_reported(changes):
    cues,issues=subtitles.make_cues([segment(**changes)],1)
    assert not cues and any(i['code']=='SUBTITLE_INVALID_INTERVAL' for i in issues)

def test_subtitle_overlap_is_bounded_in_integer_milliseconds():
    cues,issues=subtitles.make_cues([segment(end=1.2),segment(id=2,start=1,end=2)],1.8)
    assert [(c.start_ms,c.end_ms) for c in cues]==[(0,1200),(1200,1800)]
    assert subtitles.validate_srt(subtitles.serialize(cues,False),1.8)==2
    assert issues[0]['code']=='SUBTITLE_INTERVAL_ADJUSTED'

def test_subtitle_controls_blank_lines_and_markup_are_not_injected():
    cues,_=subtitles.make_cues([segment(text_zh='你好\x00\n\n<i>字幕</i>')],1)
    value=subtitles.serialize(cues,False,width=120)
    assert '\x00' not in value and '<i>' not in value and '&lt;i&gt;' in value
    assert subtitles.validate_srt(value,1)==1

def test_subtitle_wraps_chinese_without_splitting_combining_mark():
    value=subtitles.wrap_text('中文测试中文测试e\u0301更多文字',9)
    assert all(not line.startswith('\u0301') for line in value.splitlines())

@pytest.mark.parametrize('translated', [
    '我要聊的是强化学习人类反馈之后的发展方向。',
    '更准确地说，我觉得这应该叫“ChatGPT时代之后，我们该走向何方？”',
])
def test_same_video_subtitle_formats_preserve_terms_and_punctuation(translated):
    cue = subtitles.Cue(4, 7360, 9040, 'The original text remains on its own line.', translated)
    chinese = subtitles.serialize([cue], False).splitlines()
    bilingual = subtitles.serialize([cue], True).splitlines()
    assert chinese[:2] == bilingual[:2] == ['1', '00:00:07,360 --> 00:00:09,040']
    assert bilingual[2] == cue.original
    assert bilingual[3:] == chinese[2:]
    assert ''.join(chinese[2:]) == translated
    assert all(1 < len(line) <= 20 and line[0] not in '。？”，' and line[-1] != '“' for line in chinese[2:])
    if 'ChatGPT' in translated:
        assert any('ChatGPT' in line for line in chinese[2:])


def test_caption_wrap_prefers_a_clause_boundary():
    assert subtitles.wrap_text('第一段讲延迟，第二段谈成本。', 9) == '第一段讲延迟，\n第二段谈成本。'


@pytest.mark.parametrize(('translated', 'width', 'tokens'), [
    ('价格为$1,234.50%，模型GPT-4.1已经就绪。', 12, ('$1,234.50%', 'GPT-4.1')),
    ('我们使用全角型号ＧＰＴ－４，也验证了OpenAI。', 8, ('ＧＰＴ－４', 'OpenAI')),
    ('这是C++和C#，以及UTF-8的实际使用示例。', 8, ('C++', 'C#', 'UTF-8')),
    ('使用Go与Python，随后查看résumé。', 8, ('Python', 'résumé')),
    ('即使设定最窄行宽“ChatGPT”仍要完整。', 8, ('ChatGPT',)),
])
def test_caption_wrap_keeps_names_and_numbers_with_their_symbols(translated, width, tokens):
    lines = subtitles.wrap_text(translated, width).splitlines()
    assert ''.join(lines) == translated
    assert all(len(line) <= width for line in lines)
    assert all(any(token in line for line in lines) for token in tokens)


def test_caption_wrap_bounds_a_long_token_and_keeps_display_clusters():
    value = '前' + 'A' * 45 + '后'
    lines = subtitles.wrap_text(value, 8).splitlines()
    assert ''.join(lines) == value and all(len(line) <= 8 for line in lines)
    for cluster in ('e\u0301', '🇨🇳', '👩🏽\u200d💻', '❤️', '1️⃣'):
        value = cluster * 19
        lines = subtitles.wrap_text(value, 8).splitlines()
        assert ''.join(lines) == value
        assert all(line == cluster * line.count(cluster) and line.count(cluster) <= 8 for line in lines)


def test_long_translations_are_wrapped_by_configured_limit():
    cues,_=subtitles.make_cues([segment(text_zh='测试'*20)],1)
    text=subtitles.serialize(cues,False,8)
    assert all(len(line)<=8 for line in text.splitlines()[2:])
    assert subtitles.validate_srt(text,1)==1

@pytest.mark.parametrize('text',['','1\n00:00:00,000 --> 00:00:02,000\nx\n','2\n00:00:00,000 --> 00:00:01,000\nx\n','1\n00:00:60,000 --> 00:01:01,000\nx\n'])
def test_invalid_srt_rejected(text):
    with pytest.raises(ValueError):subtitles.validate_srt(text,1)

@pytest.mark.parametrize('width',[0,7,121])
def test_line_width_bounds(width):
    with pytest.raises(ValueError):JobOptions(max_chars_per_line=width)

def test_tts_failure_is_persistently_identified(ctx_factory):
    ctx=ctx_factory()
    calls=[]
    def fail(*a):calls.append(1);raise RuntimeError('backend failed')
    ctx.backends.tts.synthesize=fail
    seg=segment();path=ctx.job_dir/'out.wav'
    synthesize.synthesize_segment(ctx,seg,path,None,None)
    assert len(calls)==1 and seg.tts_status=='silence_fallback'
    assert 'TTS_SILENCE_FALLBACK' in seg.quality_flags and quality.audio_stats(path)['peak']==0
    quality.cache_receipt(path,seg,seg.text_zh)
    resumed=segment();quality.restore_cache(path,resumed,resumed.text_zh)
    assert resumed.tts_status=='silence_fallback' and 'TTS_SILENCE_FALLBACK' in resumed.quality_flags

def test_tts_cancel_is_not_converted_to_silence(ctx_factory):
    ctx=ctx_factory();calls=[]
    def cancel(*a):calls.append(1);raise JobCanceledError()
    ctx.backends.tts.synthesize=cancel;path=ctx.job_dir/'out.wav';seg=segment()
    with pytest.raises(JobCanceledError):synthesize.synthesize_segment(ctx,seg,path,None,None)
    assert calls==[1] and not path.exists() and 'TTS_SILENCE_FALLBACK' not in seg.quality_flags

def test_cancel_between_retries_stops_before_fallback(ctx_factory):
    ctx=ctx_factory();canceled=[False]
    ctx.is_canceled=lambda:canceled[0]
    def fail(*a):canceled[0]=True;raise RuntimeError('network')
    ctx.backends.tts.synthesize=fail;path=ctx.job_dir/'out.wav'
    with pytest.raises(JobCanceledError):synthesize.synthesize_segment(ctx,segment(),path,None,None)
    assert not path.exists()

def test_returned_tts_duration_does_not_override_actual_samples(ctx_factory):
    ctx=ctx_factory();path=ctx.job_dir/'out.wav'
    def backend(text,p,*a):wavutil.write_wav(p,wavutil.sine(0.25));return 100
    ctx.backends.tts.synthesize=backend;seg=segment()
    assert synthesize.synthesize_segment(ctx,seg,path,None,None)==0.25 and seg.tts_status=='generated'

def test_successful_silent_tts_is_not_clean(ctx_factory):
    ctx=ctx_factory();path=ctx.job_dir/'out.wav'
    def backend(text,p,*a):wavutil.write_wav(p,wavutil.silence(1));return 1
    ctx.backends.tts.synthesize=backend;seg=segment()
    synthesize.synthesize_segment(ctx,seg,path,None,None)
    assert 'TTS_SILENT_AUDIO' in seg.quality_flags

@pytest.mark.parametrize('change',['absent','changed_audio','changed_text','corrupt'])
def test_cache_without_matching_provenance_is_unverified(tmp_path,change):
    path=tmp_path/'s.wav';wavutil.write_wav(path,wavutil.sine(1));seg=segment()
    if change!='absent':quality.cache_receipt(path,seg,seg.text_zh)
    if change=='changed_audio':wavutil.write_wav(path,wavutil.sine(0.5))
    if change=='changed_text':seg.text_zh='不同'
    if change=='corrupt':path.with_suffix('.quality.json').write_text('{')
    quality.restore_cache(path,seg,seg.text_zh)
    assert seg.tts_status=='cached_unverified' and 'TTS_CACHE_UNVERIFIED' in seg.quality_flags

def test_align_hard_truncation_is_not_just_a_log(ctx_factory):
    ctx=ctx_factory();ctx.backends.rewriter.rewrite_shorter=lambda text,n:text
    seg=segment(tts_duration=4)
    rendered,_=align.align_segment(ctx,seg,wavutil.sine(4),16000,None)
    assert len(rendered)==16000 and 'ALIGN_TRUNCATED' in seg.quality_flags

def test_align_rewrite_exception_preserves_text_and_marks_warning(ctx_factory):
    ctx=ctx_factory()
    def fail(*a):raise RuntimeError('failed')
    ctx.backends.rewriter.rewrite_shorter=fail
    seg=segment(tts_duration=1.25)
    align.align_segment(ctx,seg,wavutil.sine(1.25),16000,None)
    assert seg.text_zh=='你好' and 'ALIGN_REWRITE_FAILED' in seg.quality_flags

def test_align_rewrite_cancel_is_not_swallowed(ctx_factory):
    ctx=ctx_factory()
    def cancel(*a):raise JobCanceledError()
    ctx.backends.rewriter.rewrite_shorter=cancel
    with pytest.raises(JobCanceledError):align.align_segment(ctx,segment(tts_duration=2),wavutil.sine(2),16000,None)

def test_pitch_changing_fallback_is_flagged(ctx_factory):
    ctx=ctx_factory();ctx._stretch_engine='wave';seg=segment(tts_duration=1.1)
    align.align_segment(ctx,seg,wavutil.sine(1.1),16000,None)
    assert 'ALIGN_PITCH_SHIFT' in seg.quality_flags

def test_align_records_actual_speech_window(ctx_factory):
    from yt2zh.schemas import SynthesisArtifact
    ctx=ctx_factory();seg=segment(tts_path='seg.wav',tts_duration=0.4)
    wavutil.write_wav(ctx.job_dir/'01_source.wav',wavutil.sine(2))
    wavutil.write_wav(ctx.job_dir/'seg.wav',wavutil.sine(0.4))
    (ctx.job_dir/'05_synthesis.json').write_text(SynthesisArtifact(segments=[seg]).model_dump_json())
    align.run(ctx)
    aligned=AlignArtifact.model_validate_json((ctx.job_dir/'06_aligned.json').read_text())
    assert aligned.segments[0].rendered_start==0 and aligned.segments[0].rendered_end==0.4

def test_pcm_scan_cancellation_is_observed_between_chunks(tmp_path):
    p=tmp_path/'a.wav';wavutil.write_wav(p,wavutil.sine(1))
    with pytest.raises(JobCanceledError):quality.audio_stats(p,lambda:True)

def test_subtitle_html_entities_are_not_split_by_wrapping():
    cues,_=subtitles.make_cues([segment(text_zh='1234567<测试文字')],1)
    text=subtitles.serialize(cues,False,8)
    assert '&lt;' in text and '&l\nt;' not in text
    assert subtitles.validate_srt(text,1)==1

def test_tts_rejects_symlink_before_backend_write(ctx_factory,tmp_path):
    ctx=ctx_factory();original=tmp_path/'original';original.write_bytes(b'keep')
    link=ctx.job_dir/'out.wav';link.symlink_to(original)
    with pytest.raises(StageError):synthesize.synthesize_segment(ctx,segment(),link,None,None)
    assert original.read_bytes()==b'keep'

def test_cancel_from_stretch_engine_is_not_pitch_fallback(ctx_factory,monkeypatch):
    ctx=ctx_factory();ctx._stretch_engine='atempo'
    def cancel(*a,**k):raise JobCanceledError()
    monkeypatch.setattr(wavutil,'time_stretch',cancel)
    seg=segment(tts_duration=1.1)
    with pytest.raises(JobCanceledError):align.align_segment(ctx,seg,wavutil.sine(1.1),16000,None)
    assert 'ALIGN_PITCH_SHIFT' not in seg.quality_flags

def test_probe_timeout_is_unknown(tmp_path,monkeypatch):
    import subprocess
    p=tmp_path/'x.m4a';p.write_bytes(b'dummy')
    monkeypatch.setattr(quality.shutil,'which',lambda name:'/test/ffprobe')
    def timeout(*a,**k):raise subprocess.TimeoutExpired('ffprobe',20)
    monkeypatch.setattr(quality.subprocess,'run',timeout)
    assert quality.probe_media(p)==({},['MEDIA_PROBE_TIMEOUT'])

def test_probe_uses_fixed_fields_no_shell_or_metadata(tmp_path,monkeypatch):
    p=tmp_path/'a ; b.m4a';p.write_bytes(b'dummy')
    monkeypatch.setattr(quality.shutil,'which',lambda name:'/test/ffprobe')
    def run(args,**kwargs):
        assert args[-1]==str(p.resolve()) and kwargs.get('shell',False) is False
        assert 'file,pipe' in args and '-show_entries' in args and 'tags' not in ''.join(args)
        kwargs['stdout'].write(json.dumps({'streams':[{'codec_type':'audio','duration':'1','start_time':'0','channels':1,'sample_rate':'16000'}]}).encode())
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(quality.subprocess,'run',run)
    media,codes=quality.probe_media(p)
    assert media['audio_duration']==1 and media['audio_start']==0 and not codes

def test_probe_does_not_substitute_container_duration(tmp_path,monkeypatch):
    p=tmp_path/'a.m4a';p.write_bytes(b'dummy')
    monkeypatch.setattr(quality.shutil,'which',lambda name:'/test/ffprobe')
    def run(args,**kwargs):
        kwargs['stdout'].write(b'{"format":{"duration":"2"},"streams":[{"codec_type":"audio"}]}')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(quality.subprocess,'run',run)
    media,codes=quality.probe_media(p)
    assert media['audio_duration'] is None and media['audio_start'] is None

def test_probe_invalid_json_is_blocked(tmp_path,monkeypatch):
    p=tmp_path/'a.m4a';p.write_bytes(b'dummy')
    monkeypatch.setattr(quality.shutil,'which',lambda name:'/test/ffprobe')
    def run(args,**kwargs):kwargs['stdout'].write(b'bad json');return SimpleNamespace(returncode=0)
    monkeypatch.setattr(quality.subprocess,'run',run)
    assert quality.probe_media(p)==({},['MEDIA_INVALID'])

def test_tts_backend_downgrade_flags_are_preserved(ctx_factory):
    ctx=ctx_factory();path=ctx.job_dir/'a.wav'
    def run(text,p,*a):
        ctx.backends.tts.last_quality_flags=['VOICE_REFERENCE_UNAVAILABLE']
        wavutil.write_wav(p,wavutil.sine(0.5));return 0.5
    ctx.backends.tts.synthesize=run;seg=segment()
    synthesize.synthesize_segment(ctx,seg,path,None,None)
    assert 'VOICE_REFERENCE_UNAVAILABLE' in seg.quality_flags
