"""Actual WAV/ffmpeg output, report binding and HTTP/Swift contract tests."""
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient
from yt2zh import quality, review, wavutil
from yt2zh.schemas import JobOptions, Segment, AlignArtifact
from yt2zh.server import create_app
from yt2zh.stages import mux

@pytest.fixture
def finished(tmp_path):
    app=create_app(tmp_path/'jobs',token='quality-tests');m=app.state.manager
    source=tmp_path/'input.wav';wavutil.write_wav(source,wavutil.sine(2))
    r=m.create(str(source),JobOptions(mock=True,clone_voice=False,output='wav'))
    seg=Segment(id=1,start=0,end=2,text='hello',text_zh='你好',tts_status='generated',rendered_start=0,rendered_end=2)
    wavutil.write_wav(r.job_dir/'06_dubbed.wav',wavutil.sine(2))
    shutil.copyfile(source,r.job_dir/'01_source.wav')
    review.new_translation(r.job_dir/'04_translation.json',dict(segments=[seg.model_dump()]))
    aligned=AlignArtifact(segments=[seg],duration=2)
    (r.job_dir/'06_aligned.json').write_text(aligned.model_dump_json())
    ctx=SimpleNamespace(job_dir=r.job_dir,options=r.options,emit=lambda e:None,is_canceled=lambda:False)
    mux.run(ctx);review.record_stage(r.job_dir,'mux');r.status.state='done';r._save()
    with TestClient(app,headers={'X-YT2ZH-Token':'quality-tests'}) as c:yield c,m,r,ctx,aligned

def report(c,r):return c.get(f'/jobs/{r.job_id}/quality')
def payload(c,r):
    d=c.get(f'/jobs/{r.job_id}/review').json();q=report(c,r).json()
    return dict(revision=d['revision'],result_token=d['result']['token'],quality_token=q['report_token'])
def export(c,r,data):return c.post(f'/jobs/{r.job_id}/review/export-lease',json=data)
def release(c,r,response):c.delete(f'/jobs/{r.job_id}/storage/lease/{response.json()["lease_id"]}')
def redo(r,ctx,aligned):
    (r.job_dir/'06_aligned.json').write_text(aligned.model_dump_json())
    mux.run(ctx);review.record_stage(r.job_dir,'mux')

def test_real_wav_report_pass_and_export_lease(finished):
    c,m,r,ctx,a=finished;q=report(c,r)
    assert q.status_code==200 and q.headers['cache-control']=='no-store'
    assert q.json()['status']=='pass' and q.json()['media']['audio_duration']==2
    request=payload(c,r)
    res=export(c,r,request);assert res.status_code==200,res.text
    assert c.put(f'/jobs/{r.job_id}/review',json={'base_revision':request['revision'],'edits':[]}).status_code==409
    release(c,r,res)

def test_quality_auth_and_missing_job(finished):
    c,m,r,ctx,a=finished
    assert c.get(f'/jobs/{r.job_id}/quality',headers={'X-YT2ZH-Token':'bad'}).status_code==401
    assert c.get('/jobs/absent/quality').status_code==404

def test_active_quality_read_is_pure_but_export_remains_blocked(finished):
    c,m,r,ctx,a=finished
    request=payload(c,r)
    r.status.state='running';r._save()
    original=(r.job_dir/'job.json').read_bytes()
    response=report(c,r)
    assert response.status_code==200
    assert response.json()['status']=='unknown' and not response.json()['export_allowed']
    assert (r.job_dir/'job.json').read_bytes()==original
    denied=export(c,r,request)
    assert denied.status_code==409 and denied.json()['error']['code']=='JOB_BUSY'
    assert not m._read_leases.get(r.job_id)

@pytest.mark.parametrize('code',['TTS_SILENCE_FALLBACK','ALIGN_TRUNCATED','TTS_SILENT_AUDIO'])
def test_known_missing_speech_never_exports_even_with_ack(finished,code):
    c,m,r,ctx,a=finished;a.segments[0].quality_flags=[code]
    redo(r,ctx,a);q=report(c,r).json()
    assert q['status']=='blocked' and not q['export_allowed']
    res=export(c,r,payload(c,r)|dict(acknowledge_warnings=True))
    assert res.status_code==409 and res.json()['error']['code']=='OUTPUT_QUALITY_BLOCKED'
    assert not m._read_leases.get(r.job_id)

def test_unverified_tts_cache_cannot_export_even_with_current_report_confirmation(finished):
    c,m,r,ctx,a=finished
    a.segments[0].tts_status='cached_unverified'
    a.segments[0].quality_flags=['TTS_CACHE_UNVERIFIED']
    redo(r,ctx,a)
    value=report(c,r).json()
    assert value['status']=='unknown' and not value['export_allowed']
    response=export(c,r,payload(c,r)|dict(acknowledge_warnings=True))
    assert response.status_code==409 and response.json()['error']['code']=='OUTPUT_QUALITY_BLOCKED'
    assert not m._read_leases.get(r.job_id)

def test_warnings_need_explicit_current_report_consent(finished):
    c,m,r,ctx,a=finished;a.segments[0].quality_flags=['ALIGN_REWRITTEN'];redo(r,ctx,a)
    assert report(c,r).json()['status']=='warning'
    p=payload(c,r);assert export(c,r,p).json()['error']['code']=='OUTPUT_QUALITY_ACK_REQUIRED'
    assert export(c,r,p|dict(quality_token='f'*64,acknowledge_warnings=True)).json()['error']['code']=='OUTPUT_QUALITY_CHANGED'
    res=export(c,r,p|dict(acknowledge_warnings=True));assert res.status_code==200
    release(c,r,res);assert not m._read_leases.get(r.job_id)

def test_legacy_export_cannot_bypass_warnings(finished):
    c,m,r,ctx,a=finished;a.segments[0].quality_flags=['ALIGN_REWRITTEN'];redo(r,ctx,a)
    p=payload(c,r);p.pop('quality_token')
    assert export(c,r,p).json()['error']['code']=='OUTPUT_QUALITY_ACK_REQUIRED'

def test_legacy_export_accepts_verified_warning_free_output(finished):
    c,m,r,ctx,a=finished;p=payload(c,r);p.pop('quality_token')
    res=export(c,r,p);assert res.status_code==200;release(c,r,res)

@pytest.mark.parametrize('kind',['missing_report','malformed','schema','media_changed','subtitle_changed','translation_changed','loose_report'])
def test_changed_quality_evidence_is_unknown_and_nonexportable(finished,kind):
    c,m,r,ctx,a=finished
    if kind=='missing_report':(r.job_dir/quality.REPORT).unlink()
    if kind=='malformed':(r.job_dir/quality.REPORT).write_text('{')
    if kind=='schema':
        q=json.loads((r.job_dir/quality.REPORT).read_text());q['schema_version']=99
        review.atomic_json(r.job_dir/quality.REPORT,q)
    if kind=='media_changed':(r.job_dir/'07_output.wav').write_bytes(b'BROKEN')
    if kind=='subtitle_changed':(r.job_dir/'07_subtitles.zh.srt').write_text('OTHER')
    if kind=='translation_changed':
        p=r.job_dir/review.TRANSLATION;d=json.loads(p.read_text());d['segments'][0]['text_zh']='更改';review.atomic_json(p,d)
    if kind=='loose_report':
        p=r.job_dir/review.RECEIPTS;d=json.loads(p.read_text());d['stages']['mux']['files'].pop(quality.REPORT);review.atomic_json(p,d)
    q=report(c,r).json();assert q['status']=='unknown' and not q['export_allowed']

@pytest.mark.parametrize('bad',[{'acknowledge_warnings':'yes'},{'quality_token':'bad'},{'path':'/tmp/evil'},{'acknowledge_warnings':1}])
def test_export_request_validation(finished,bad):
    c,m,r,ctx,a=finished
    assert export(c,r,payload(c,r)|bad).status_code==422

def test_all_zero_dubbed_audio_is_blocked(finished):
    c,m,r,ctx,a=finished;wavutil.write_wav(r.job_dir/'06_dubbed.wav',wavutil.silence(2));redo(r,ctx,a)
    assert 'PCM_SILENT' in {x['code'] for x in report(c,r).json()['issues']}

def test_possible_clipping_is_warning_not_perceptual_claim(finished):
    from array import array
    c,m,r,ctx,a=finished;wavutil.write_wav(r.job_dir/'06_dubbed.wav',array('h',[32767,-32768])*16000);redo(r,ctx,a)
    q=report(c,r).json();assert q['status']=='warning'
    assert 'PCM_POSSIBLE_CLIPPING' in {x['code'] for x in q['issues']}

def test_explicit_wav_does_not_claim_fallback(finished,monkeypatch):
    c,m,r,ctx,a=finished
    monkeypatch.setattr(mux.shutil,'which',lambda _:None);redo(r,ctx,a)
    assert report(c,r).json()['status']=='pass'

def test_unavailable_encoder_fallback_requires_ack(finished,monkeypatch):
    c,m,r,ctx,a=finished;ctx.options.output='m4a'
    monkeypatch.setattr(mux.shutil,'which',lambda _:None);redo(r,ctx,a)
    q=report(c,r).json();assert q['status']=='warning' and q['media']['actual_format']=='wav'
    assert 'OUTPUT_FORMAT_FALLBACK' in {x['code'] for x in q['issues']}

def test_real_m4a_is_probed_for_stream_and_duration(finished):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):pytest.skip('ffmpeg/ffprobe not installed')
    c,m,r,ctx,a=finished;ctx.options.output='m4a';redo(r,ctx,a)
    q=report(c,r).json();assert q['status']=='pass',q
    assert q['media']['has_audio'] and abs(q['media']['audio_duration']-2)<0.12

def test_real_video_mux_is_probed(finished):
    exe=shutil.which('ffmpeg')
    if not exe or not shutil.which('ffprobe'):pytest.skip('ffmpeg/ffprobe not installed')
    c,m,r,ctx,a=finished;video=r.job_dir/'01_source.mp4'
    proc=subprocess.run([exe,'-v','error','-f','lavfi','-i','color=c=black:s=64x64:r=25:d=2',
                         '-c:v','mpeg4','-y',str(video)],capture_output=True,timeout=15)
    assert proc.returncode==0,proc.stderr
    ctx.options.output='mp4';redo(r,ctx,a)
    q=report(c,r).json();assert q['status']=='pass',q
    assert q['media']['has_audio'] and q['media']['has_video']

def test_missing_ffprobe_is_unknown_not_success(finished,monkeypatch):
    c,m,r,ctx,a=finished
    actual=quality.shutil.which
    monkeypatch.setattr(quality.shutil,'which',lambda name:None if name=='ffprobe' else actual(name))
    ctx.options.output='m4a';redo(r,ctx,a)
    q=report(c,r).json();assert q['status']=='unknown' and not q['export_allowed']

def test_short_actual_audio_stream_is_blocked(finished,monkeypatch):
    c,m,r,ctx,a=finished
    monkeypatch.setattr(quality,'probe_media',lambda p:(dict(has_audio=True,has_video=False,audio_duration=0.5),[]))
    redo(r,ctx,a);assert report(c,r).json()['status']=='blocked'

def test_report_write_failure_is_not_published_as_success(finished,monkeypatch):
    c,m,r,ctx,a=finished
    original=review.atomic_json
    def fail(p,v):
        if p.name==quality.REPORT:raise OSError('full')
        return original(p,v)
    monkeypatch.setattr(review,'atomic_json',fail)
    with pytest.raises(OSError):mux.run(ctx)
    # Ordinary file stamps changed; even though old receipt remains, no success.
    assert not quality.get_quality(r.job_dir)['export_allowed']

def test_quality_report_survives_cache_cleanup_and_manager_restore(finished):
    c,m,r,ctx,a=finished;before=report(c,r).json()
    plan=c.get(f'/jobs/{r.job_id}/storage').json()
    assert c.post(f'/jobs/{r.job_id}/storage/cleanup',json={'plan_token':plan['plan_token']}).status_code==200
    m.close()
    app=create_app(m.jobs_root,token='new')
    with TestClient(app,headers={'X-YT2ZH-Token':'new'}) as cc:
        after=report(cc,r).json();assert after['report_token']==before['report_token'] and after['status']=='pass'

def test_all_tts_failure_stops_before_alignment_and_never_exports(tmp_path):
    from yt2zh.job import JobRunner
    from yt2zh.backends.mock import mock_backends
    source=tmp_path/'input.wav';wavutil.write_wav(source,wavutil.sine(3))
    backends=mock_backends()
    def fail(*args):raise RuntimeError('TTS unavailable')
    backends.tts.synthesize=fail
    r=JobRunner(str(source),JobOptions(mock=True,clone_voice=False,output='wav'),backends,tmp_path/'jobs')
    status = r.run(str(source))
    assert status.state=='failed' and status.error.code=='ALIGN_FAILED'
    synthesis=json.loads((r.job_dir/'05_synthesis.json').read_text())
    assert synthesis['segments'] and all(segment['tts_status']=='silence_fallback' for segment in synthesis['segments'])
    assert all('TTS_SILENCE_FALLBACK' in segment['quality_flags'] for segment in synthesis['segments'])
    assert not (r.job_dir/'06_dubbed.wav').exists() and not (r.job_dir/'07_outputs.json').exists()
    q=quality.get_quality(r.job_dir)
    assert q['status']!='pass' and not q['export_allowed']
    assert 'ALIGN_FAILED' in (r.job_dir/'job.log').read_text()


def test_partial_tts_failure_can_render_diagnostics_but_never_becomes_exportable(tmp_path):
    from yt2zh.job import JobRunner
    from yt2zh.backends.mock import mock_backends
    source=tmp_path/'input.wav';wavutil.write_wav(source,wavutil.sine(12))
    backends=mock_backends(); good=backends.tts.synthesize
    attempts=[]
    def partial(*args):
        attempts.append(args[0])
        if len(attempts)==1:raise RuntimeError('one synthetic TTS failure')
        return good(*args)
    backends.tts.synthesize=partial
    runner=JobRunner(str(source),JobOptions(mock=True,clone_voice=False,output='wav',asr_max_chars=20),backends,tmp_path/'jobs')
    assert runner.run(str(source)).state=='done'
    q=quality.get_quality(runner.job_dir)
    assert q['status']=='blocked' and not q['export_allowed']
    assert q['summary']['silence_fallbacks']==1
    assert 'TTS_SILENCE_FALLBACK' in {issue['code'] for issue in q['issues']}
    with pytest.raises(review.ReviewError) as failure:
        quality.guard_export(runner.job_dir,'done',q['report_token'],True)
    assert failure.value.code=='OUTPUT_QUALITY_BLOCKED'


def test_python_quality_payload_compiles_decodes_and_acks_in_swift(finished,tmp_path):
    compiler=shutil.which('swiftc')
    if not compiler:pytest.skip('Swift not installed')
    c,m,r,ctx,a=finished;a.segments[0].quality_flags=['ALIGN_REWRITTEN'];redo(r,ctx,a)
    root=Path(__file__).resolve().parents[2]
    data=tmp_path/'q.json';data.write_text(json.dumps(report(c,r).json()))
    main=tmp_path/'main.swift';main.write_text('''import Foundation
precondition(OutputFormat(rawValue: "wav") == .wav)
let data = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1]))
let report = try JSONDecoder().decode(OutputQualityReport.self, from: data)
guard let revision = report.revision, report.canOfferExport(revision: revision),
      !report.permitsExport(revision: revision, acknowledgementToken: nil),
      report.permitsExport(revision: revision, acknowledgementToken: report.reportToken) else { fatalError("invalid quality consent") }
let request = ReviewExportRequest(revision: revision, resultToken: CommandLine.arguments[2], qualityToken: report.reportToken, acknowledgeWarnings: true)
print(String(data: try JSONEncoder().encode(request), encoding: .utf8)!)
''')
    exe=tmp_path/'quality-contract'
    res=subprocess.run([compiler,'-swift-version','6','-module-cache-path',str(tmp_path/'swift-module-cache'),str(root/'app/yt2zh/Core/ProviderConfiguration.swift'),str(root/'app/yt2zh/Core/ManagedAlignmentConfiguration.swift'),str(root/'app/yt2zh/Core/ManagedAudioConfiguration.swift'),str(root/'app/yt2zh/Core/TranscriptionRecovery.swift'),str(root/'app/yt2zh/Models/Contract.swift'),str(root/'app/yt2zh/Models/RuntimeContracts.swift'),str(root/'app/yt2zh/Core/ReviewContracts.swift'),str(root/'app/yt2zh/Core/SourceReview.swift'),str(root/'app/yt2zh/Core/SourceStructure.swift'),str(root/'app/yt2zh/Core/ReviewEditing.swift'),
        str(root/'app/yt2zh/Core/VoiceReferenceContracts.swift'),str(root/'app/yt2zh/Core/ReferenceProcessing.swift'),str(root/'app/yt2zh/Core/OutputQualityContracts.swift'),str(main),'-o',str(exe)],capture_output=True,text=True,timeout=45)
    assert res.returncode==0,res.stderr
    res=subprocess.run([str(exe),str(data),payload(c,r)['result_token']],capture_output=True,text=True,timeout=10)
    assert res.returncode==0,res.stderr
    result=export(c,r,json.loads(res.stdout));assert result.status_code==200,result.text
    release(c,r,result)

@pytest.mark.parametrize('media,code',[
    ({'has_audio':False,'has_video':False},'MEDIA_MISSING_AUDIO'),
    ({'has_audio':True,'has_video':False,'audio_duration':2,'audio_start':1},'MEDIA_START_OFFSET'),
    ({'has_audio':True,'has_video':False,'audio_duration':None,'audio_start':0},'MEDIA_TIMING_UNKNOWN')])
def test_stream_checks_cannot_be_hidden_by_container(finished,monkeypatch,media,code):
    c,m,r,ctx,a=finished
    monkeypatch.setattr(quality,'probe_media',lambda p:(media,[]));redo(r,ctx,a)
    q=report(c,r).json()
    assert not q['export_allowed'] and code in {i['code'] for i in q['issues']}

def test_report_does_not_include_private_media_text(finished):
    c,m,r,ctx,a=finished;secret='PRIVATE_REVIEW_TEXT_4321'
    a.segments[0].text=secret;a.segments[0].text_zh=secret;redo(r,ctx,a)
    assert secret not in (r.job_dir/quality.REPORT).read_text()
    assert str(r.job_dir) not in json.dumps(report(c,r).json())

def test_current_revision_alone_is_not_quality_authorization(finished):
    c,m,r,ctx,a=finished;(r.job_dir/quality.REPORT).unlink()
    review.record_stage(r.job_dir,'mux')
    d=c.get(f'/jobs/{r.job_id}/review').json()
    assert d['result']['state']=='current'
    res=export(c,r,dict(revision=d['revision'],result_token=d['result']['token']))
    assert res.status_code==409 and res.json()['error']['code']=='OUTPUT_QUALITY_BLOCKED'

def test_cancel_quality_check_leaves_no_new_report(finished,monkeypatch):
    from yt2zh.errors import JobCanceledError
    c,m,r,ctx,a=finished;old=(r.job_dir/quality.REPORT).read_bytes()
    generate_report=quality.generate_report
    def cancel_at_quality(*args,**kwargs):
        ctx.is_canceled=lambda:True
        return generate_report(*args[:5],ctx.is_canceled,**kwargs)
    monkeypatch.setattr(quality,'generate_report',cancel_at_quality)
    with pytest.raises(JobCanceledError):mux.run(ctx)
    assert (r.job_dir/quality.REPORT).read_bytes()==old
    assert not quality.get_quality(r.job_dir)['export_allowed']

@pytest.mark.parametrize("duration,remaining_truncation", [(4, True), (12, False)])
def test_tts_failure_then_repair_clears_blocker_and_cache_flags(tmp_path,duration,remaining_truncation):
    from yt2zh.job import JobRunner
    from yt2zh.backends.mock import mock_backends
    from yt2zh.schemas import Word
    source=tmp_path/'source.wav';wavutil.write_wav(source,wavutil.sine(duration))
    backends=mock_backends();good=backends.tts.synthesize
    class TrustedASR:
        def transcribe(self, audio):
            boundary=0.2 if remaining_truncation else 4.0
            return [Segment(id=1,start=0,end=boundary,text='First source.',
                            words=[Word(start=0,end=boundary,text='First source.')]),
                    Segment(id=2,start=boundary,end=duration,text='Second source.',
                            words=[Word(start=boundary,end=duration,text='Second source.')])]
    backends.asr=TrustedASR()
    def fail(*a):raise RuntimeError('offline')
    backends.tts.synthesize=fail
    # Trustworthy synthetic word times make the 0.2s window a real hard
    # constraint. Estimated-only reflow must not erase this truncation blocker.
    options=JobOptions(mock=True,clone_voice=False,output='wav',asr_max_chars=20)
    r=JobRunner(str(source),options,backends,tmp_path/'jobs')
    status=r.run(str(source))
    assert status.state=='failed' and status.error.code=='ALIGN_FAILED'
    assert not quality.get_quality(r.job_dir)['export_allowed']
    assert not (r.job_dir/'06_dubbed.wav').exists()
    backends.tts.synthesize=good
    assert r.rerun(str(source),'synthesize').state=='done'
    q=quality.get_quality(r.job_dir)
    assert q['summary']['silence_fallbacks']==0
    if remaining_truncation:
        # A repaired TTS backend does not erase a real, separate Align failure.
        assert q['status']=='blocked' and q['summary']['truncated_segments']>0
    else:
        assert q['status'] in ('pass','warning')
    assert not {'TTS_SILENCE_FALLBACK','TTS_SILENT_AUDIO'} & {x['code'] for x in q['issues']}
