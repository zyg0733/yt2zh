"""R7-03 review: executable contracts and regression tests."""
import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from yt2zh.schemas import JobOptions
from yt2zh.server import create_app

@pytest.fixture
def env(tmp_path):
    app = create_app(tmp_path / 'jobs', token='review-test')
    m = app.state.manager
    source = tmp_path / 'original.wav'; source.write_bytes(b'ORIGINAL')
    r = m.create(str(source), JobOptions(mock=True))
    r.status.state = 'done'; r.status.stages['translate']='done'; r._save()
    (r.job_dir/'01_source.wav').write_bytes(b'SOURCE')
    (r.job_dir/'04_translation.json').write_text(json.dumps({'terms':{'AI':'人工智能'},'summary':'summary','segments':[
        {'id':1,'start':0.0,'end':1.0,'text':'One','text_zh':'一'},
        {'id':2,'start':1.2,'end':2.4,'text':'Two','text_zh':'二'}]},ensure_ascii=False))
    (r.job_dir/'07_output.wav').write_bytes(b'OLD-RESULT')
    (r.job_dir/'07_outputs.json').write_text('{"audio":"07_output.wav"}')
    with TestClient(app,headers={'X-YT2ZH-Token':'review-test'}) as c:
        yield c,m,r,source

def test_review_route_has_revision_and_unverified_legacy_result(env):
    c,m,r,s=env
    resp=c.get(f'/jobs/{r.job_id}/review')
    assert resp.status_code==200
    assert len(resp.json()['revision'])==64
    assert resp.json()['result']['state']=='unverified'

def test_text_review_get_is_read_only_and_recomputes_only_saved_text(env,monkeypatch):
    c,m,r,s=env
    path=r.job_dir/'04_translation.json'
    raw=json.loads(path.read_text())
    raw['segments'][0].update(text='It is not 100 percent.',text_zh='它是90%。')
    raw['terms']={'glossary_origin':'automatic','terms':[{'en':'percent','zh':'百分比'}]}
    path.write_text(json.dumps(raw,ensure_ascii=False))
    before={p.name:p.read_bytes() for p in r.job_dir.iterdir() if p.is_file()}
    def forbidden(*a,**kw):raise AssertionError('read review must not resolve or call backends')
    monkeypatch.setattr('yt2zh.backends.factory.build_backends',forbidden)
    first=c.get(f'/jobs/{r.job_id}/review').json()
    report=first['segments'][0]['text_review']
    assert {x['code'] for x in report['issues']}=={'NUMBER_DIFFERENCE','NEGATION_CHECK'}
    assert report['scope']=='saved_translation'
    assert {p.name:p.read_bytes() for p in r.job_dir.iterdir() if p.is_file()}==before
    updated=c.put(f'/jobs/{r.job_id}/review',json={'base_revision':first['revision'],'edits':[
        {'id':1,'text_zh':'它不是100%。'},{'id':2,'text_zh':'二'}]})
    assert updated.status_code==200
    assert updated.json()['revision']!=first['revision']
    assert not updated.json()['segments'][0]['text_review']['issues']
    assert 'text_review' not in json.loads(path.read_text())['segments'][0]

@pytest.mark.parametrize('field,value',[('text','x'*20001),('text','source\0text'),
                                      ('text_zh','字'*20001),('text_zh','译\0文')])
def test_advisory_bounds_do_not_break_existing_http_or_cli_review(env,monkeypatch,field,value):
    import subprocess,sys
    c,m,r,s=env
    path=r.job_dir/'04_translation.json'
    raw=json.loads(path.read_text());raw['segments'][0][field]=value
    path.write_text(json.dumps(raw,ensure_ascii=False))
    before={str(p.relative_to(r.job_dir)):p.read_bytes() for p in r.job_dir.rglob('*') if p.is_file()}
    def forbidden(*args,**kwargs):raise AssertionError('advisory review must remain read only')
    monkeypatch.setattr('yt2zh.backends.factory.build_backends',forbidden)
    response=c.get(f'/jobs/{r.job_id}/review')
    assert response.status_code==200,response.text
    hints=response.json()['segments'][0]['text_review']
    assert hints['issues']==[] and '未分析' in hints['unavailable_reason']
    script="""import sys
sys.path.insert(0,sys.argv.pop(1))
def no_network(event,args):
 if event in {'socket.connect','socket.getaddrinfo'}:raise AssertionError('CLI review sent a request')
sys.addaudithook(no_network)
import yt2zh.backends.factory as factory
def forbidden(*a,**kw):raise AssertionError('CLI review constructed inference')
factory.build_backends=forbidden
from yt2zh.cli import main
raise SystemExit(main(sys.argv[1:]))
"""
    cli=subprocess.run([sys.executable,'-I','-B','-c',script,str(Path(__file__).resolve().parents[1]),
        'review','get',r.job_id,'--out',str(m.jobs_root)],capture_output=True,text=True,timeout=20)
    assert cli.returncode==0,cli.stderr
    body=json.loads(cli.stdout)
    assert body['segments'][0]['text_review']==hints
    assert {str(p.relative_to(r.job_dir)):p.read_bytes() for p in r.job_dir.rglob('*') if p.is_file()}==before

def test_review_save_preserves_source_and_marks_previous_result(env):
    c,m,r,s=env
    doc=c.get(f'/jobs/{r.job_id}/review').json()
    resp=c.put(f'/jobs/{r.job_id}/review',json={'base_revision':doc.get('revision','0'*64),'edits':[{'id':1,'text_zh':'第一'},{'id':2,'text_zh':'第二'}]})
    assert resp.status_code==200
    assert resp.json()['revision'] != doc['revision']
    assert resp.json()['result']['state']!='current'
    assert (r.job_dir/'07_output.wav').read_bytes()==b'OLD-RESULT'
    assert s.read_bytes()==b'ORIGINAL'

from yt2zh import review

def doc(c,r):
    resp=c.get(f'/jobs/{r.job_id}/review'); assert resp.status_code==200,resp.text
    return resp.json()

def edits(d, first='改写一'):
    return [{'id':seg['id'],'text_zh':first if idx==0 else seg['text_zh']} for idx,seg in enumerate(d['segments'])]

def save(c,r,d,items=None):
    return c.put(f'/jobs/{r.job_id}/review',json={'base_revision':d['revision'],'edits':items if items is not None else edits(d)})

def prime(r):
    review.record_stage(r.job_dir,'mux')

@pytest.mark.parametrize('method,path,body', [('get','review',None),('put','review',{'base_revision':'0'*64,'edits':[]}),('post','review/export-lease',{'revision':'0'*64,'result_token':'0'*64})])
def test_review_auth(env,method,path,body):
    c,m,r,s=env
    kw={'headers':{'X-YT2ZH-Token':'bad'}}
    if body is not None: kw['json']=body
    assert getattr(c,method)(f'/jobs/{r.job_id}/{path}',**kw).status_code==401

def test_missing_job(env):
    assert env[0].get('/jobs/missing/review').status_code==404

def test_no_translation_yet(env):
    c,m,r,s=env;(r.job_dir/'04_translation.json').unlink()
    assert c.get(f'/jobs/{r.job_id}/review').status_code==404

@pytest.mark.parametrize('bad', ['{', '{"segments":42}', '{"segments":[{"id":1,"start":NaN,"end":1,"text":"x"}]}'])
def test_bad_translation_is_not_overwritten(env,bad):
    c,m,r,s=env;path=r.job_dir/'04_translation.json';path.write_text(bad)
    assert c.get(f'/jobs/{r.job_id}/review').status_code==409
    assert path.read_text()==bad

def test_compare_and_swap_conflict_preserves_winner(env):
    c,m,r,s=env;original=doc(c,r)
    one=save(c,r,original);assert one.status_code==200
    second=save(c,r,original,edits(original,'另一个编辑器'))
    assert second.status_code==409 and second.json()['error']['code']=='REVIEW_CONFLICT'
    assert doc(c,r)['segments'][0]['text_zh']=='改写一'

def test_noop_does_not_change_revision_or_current_result(env):
    c,m,r,s=env;prime(r);d=doc(c,r)
    assert d['result']['state']=='current'
    p=save(c,r,d,[{'id':seg['id'],'text_zh':seg['text_zh']} for seg in d['segments']])
    assert p.json()['revision']==d['revision'] and p.json()['result']['latest_exportable']

def test_edit_marks_all_final_outputs_stale_without_deleting(env):
    c,m,r,s=env;prime(r);d=doc(c,r)
    response=save(c,r,d).json()
    assert response['result']['state']=='stale'
    assert not response['result']['latest_exportable']
    assert response['revision_number']==2
    assert (r.job_dir/'07_output.wav').read_bytes()==b'OLD-RESULT'
    assert response['segments'][0]['rendered_text_zh'] is None

def test_restored_manager_derives_staleness_from_document(env):
    c,m,r,s=env;prime(r);save(c,r,doc(c,r))
    m.close()
    other=create_app(m.jobs_root,token='new')
    with TestClient(other,headers={'X-YT2ZH-Token':'new'}) as api:
        assert api.get(f'/jobs/{r.job_id}/review').json()['result']['state']=='stale'

@pytest.mark.parametrize('mutation', ['missing','duplicate','reordered','blank','nul','too_long','timestamp','source','path','id_bool'])
def test_only_valid_complete_text_edits_are_accepted(env,mutation):
    c,m,r,s=env;d=doc(c,r);items=edits(d)
    if mutation=='missing': items.pop()
    if mutation=='duplicate': items[1]['id']=1
    if mutation=='reordered': items.reverse()
    if mutation=='blank': items[0]['text_zh']=' \n '
    if mutation=='nul': items[0]['text_zh']='a\x00b'
    if mutation=='too_long': items[0]['text_zh']='字'*20001
    if mutation=='timestamp': items[0]['start']=3
    if mutation=='source': items[0]['text']='evil'
    if mutation=='path': items[0]['tts_path']='/tmp/wrong'
    if mutation=='id_bool': items[0]['id']=True
    resp=save(c,r,d,items);assert resp.status_code==422,resp.text
    assert doc(c,r)['revision']==d['revision']

def test_unicode_and_newlines_roundtrip_and_preserve_metadata(env):
    c,m,r,s=env;d=doc(c,r)
    response=save(c,r,d,edits(d,'一\n你好 👩🏽‍💻 café')).json()
    assert response['segments'][0]['text_zh']=='一\n你好 👩🏽‍💻 café'
    raw=json.loads((r.job_dir/review.TRANSLATION).read_text())
    assert raw['terms']=={'AI':'人工智能'} and raw['summary']=='summary'
    assert raw['segments'][0]['start']==0.0 and raw['segments'][0]['text']=='One'

def test_io_failure_leaves_original_and_no_temp(env,monkeypatch):
    c,m,r,s=env;d=doc(c,r);original=(r.job_dir/review.TRANSLATION).read_bytes()
    real=review.os.replace
    def fail(src,dst):
        if Path(dst)==r.job_dir/review.TRANSLATION: raise OSError('disk full')
        return real(src,dst)
    monkeypatch.setattr(review.os,'replace',fail)
    assert save(c,r,d).status_code==500
    assert (r.job_dir/review.TRANSLATION).read_bytes()==original
    assert not list(r.job_dir.glob('.review-write-*'))

@pytest.mark.parametrize('state',['running','queued'])
def test_active_job_not_editable(env,state):
    c,m,r,s=env;prime(r);d=doc(c,r);r.status.state=state;r._save()
    original=(r.job_dir/'job.json').read_bytes()
    assert save(c,r,d).status_code==409
    response=c.get(f'/jobs/{r.job_id}/review')
    assert response.status_code==200 and not response.json()['result']['latest_exportable']
    assert response.json()['revision']==d['revision']
    assert (r.job_dir/'job.json').read_bytes()==original

def test_export_requires_current_result_and_matches_token(env):
    from yt2zh import wavutil, quality
    from yt2zh.schemas import Segment, AlignArtifact, MuxOutputsArtifact
    from yt2zh.stages.mux import build_srt
    c,m,r,s=env
    segment = Segment(id=1,start=0,end=2.4,text="One Two",text_zh="一二",tts_status="generated")
    wavutil.write_wav(r.job_dir/"06_dubbed.wav",wavutil.sine(2.4))
    wavutil.write_wav(r.job_dir/"07_output.wav",wavutil.sine(2.4))
    outputs=MuxOutputsArtifact(audio="07_output.wav",srt_zh="07_subtitles.zh.srt",srt_bilingual="07_bilingual.srt")
    (r.job_dir/"07_outputs.json").write_text(outputs.model_dump_json())
    for name,bilingual in [(outputs.srt_zh,False),(outputs.srt_bilingual,True)]:
        (r.job_dir/name).write_text(build_srt([segment],bilingual))
    r.options.output="wav"
    quality.generate_report(r.job_dir,r.options,AlignArtifact(segments=[segment],duration=2.4),outputs)
    prime(r);d=doc(c,r)
    url=f'/jobs/{r.job_id}/review/export-lease'
    payload={'revision':d['revision'],'result_token':d['result']['token']}
    lease=c.post(url,json=payload);assert lease.status_code==200
    assert save(c,r,d).status_code==409
    c.delete(f'/jobs/{r.job_id}/storage/lease/{lease.json()["lease_id"]}')
    assert save(c,r,d).status_code==200
    assert c.post(url,json=payload).json()['error']['code']=='REVIEW_RESULT_NOT_CURRENT'
    assert not m._read_leases.get(r.job_id)

@pytest.mark.parametrize('change',['overwrite','missing','bad_receipt','unknown_schema','symlink'])
def test_changed_or_unknown_result_never_exports_as_latest(env,change,tmp_path):
    c,m,r,s=env;prime(r);d=doc(c,r)
    path=r.job_dir/'07_output.wav'
    if change=='overwrite': path.write_bytes(b'OTHER')
    if change=='missing': path.unlink()
    if change=='bad_receipt': (r.job_dir/review.RECEIPTS).write_text('{')
    if change=='unknown_schema': (r.job_dir/review.RECEIPTS).write_text('{"schema":99,"stages":{}}')
    if change=='symlink': path.unlink();path.symlink_to(s)
    current=doc(c,r);assert not current['result']['latest_exportable']
    res=c.post(f'/jobs/{r.job_id}/review/export-lease',json={'revision':d['revision'],'result_token':d['result']['token']})
    assert res.status_code==409

def test_legacy_client_cannot_overwrite_managed_revision_without_base(env):
    c,m,r,s=env;save(c,r,doc(c,r));d=doc(c,r)
    legacy=[dict(seg) for seg in d['segments']]
    resp=c.put(f'/jobs/{r.job_id}/artifacts/translate',json={'segments':legacy})
    assert resp.status_code==428 and doc(c,r)['revision']==d['revision']

def test_external_translation_modification_changes_cas(env):
    c,m,r,s=env;d=doc(c,r);path=r.job_dir/review.TRANSLATION
    data=json.loads(path.read_text());data['summary']='modified outside';path.write_text(json.dumps(data))
    assert save(c,r,d).status_code==409

def test_reverting_text_still_has_new_revision_preventing_ABA(env):
    c,m,r,s=env;d=doc(c,r);edited=save(c,r,d).json()
    reverted=save(c,r,edited,[{'id':seg['id'],'text_zh':seg['text_zh']} for seg in d['segments']]).json()
    assert reverted['revision']!=d['revision'] and reverted['revision_number']==3

def test_previous_snapshot_survives_partial_rerun_and_cache_cleanup(env):
    c,m,r,s=env;prime(r);d=doc(c,r);save(c,r,d)
    review.snapshot_previous(r.job_dir)
    (r.job_dir/'07_output.wav').unlink();(r.job_dir/'07_outputs.json').unlink()
    previous=doc(c,r)['result']['previous']
    assert previous['revision']==d['revision']
    output=r.job_dir/previous['outputs']['audio']
    assert output.read_bytes()==b'OLD-RESULT'
    plan=c.get(f'/jobs/{r.job_id}/storage').json()
    assert c.post(f'/jobs/{r.job_id}/storage/cleanup',json={'plan_token':plan['plan_token']}).status_code==200
    assert output.read_bytes()==b'OLD-RESULT'

def test_backup_failure_prevents_old_result_deletion(env,monkeypatch):
    c,m,r,s=env;prime(r)
    monkeypatch.setattr(review.shutil,'copyfile',lambda *_: (_ for _ in ()).throw(OSError('disk full')))
    state=r.rerun(str(s),'synthesize')
    assert state.state=='failed' and state.error.code=='REVIEW_PREPARE_FAILED'
    assert (r.job_dir/'07_output.wav').read_bytes()==b'OLD-RESULT'
    assert not doc(c,r)['result']['latest_exportable']

def test_new_machine_translation_has_new_generation_even_equal_content(env):
    c,m,r,s=env;path=r.job_dir/review.TRANSLATION
    raw=json.loads(path.read_text());review.new_translation(path,raw);a=review.revision(r.job_dir)
    review.new_translation(path,raw);assert review.revision(r.job_dir)!=a

def test_mock_edit_then_mux_rerun_rebuilds_and_marks_current(tmp_path):
    from conftest import make_test_wav
    src=make_test_wav(tmp_path/'input.wav',seconds=3)
    app=create_app(tmp_path/'jobs',token='r')
    m=app.state.manager;r=m.create(str(src),JobOptions(mock=True,output='m4a'))
    assert r.run(str(src)).state=='done'
    first=review.get_review(r.job_dir);assert first['result']['state']=='current'
    new=review.save_review(r.job_dir,first['revision'],edits(first,'新的人工修订'))
    assert new['result']['state']=='stale'
    events=[];r.add_listener(events.append)
    assert r.rerun(str(src),'mux').state=='done'
    stages=[e['stage'] for e in events if e.get('type')=='stage' and e.get('status')=='running']
    assert stages==['synthesize','align','mux']
    final=review.get_review(r.job_dir)
    assert final['result']['state']=='current' and final['revision']==new['revision']
    assert final['result']['previous']['revision']==first['revision']
    synth=json.loads((r.job_dir/'05_synthesis.json').read_text())
    assert synth['segments'][0]['text_zh']=='新的人工修订'
    assert src.exists()

def test_queue_published_before_backup_and_cancel_not_eaten(env,monkeypatch):
    import threading
    c,m,r,s=env
    entered=threading.Event();leave=threading.Event()
    original=review.snapshot_previous
    def slow(path): entered.set();leave.wait(3);original(path)
    monkeypatch.setattr(review,'snapshot_previous',slow)
    res=c.post(f'/jobs/{r.job_id}/rerun',json={'from_stage':'synthesize'})
    assert res.status_code==200 and entered.wait(1)
    assert c.get(f'/jobs/{r.job_id}').json()['state']=='queued'
    c.post(f'/jobs/{r.job_id}/cancel');leave.set();m.threads[r.job_id].join(5)
    assert r.status.state=='canceled'

def test_review_response_is_private_no_store(env):
    c,m,r,s=env
    assert c.get(f'/jobs/{r.job_id}/review').headers['cache-control']=='no-store'

def test_oversized_commit_fails_before_replacing_file(env,monkeypatch):
    c,m,r,s=env;d=doc(c,r);raw=(r.job_dir/review.TRANSLATION).read_bytes()
    # Read succeeds, serialized expanded edit exceeds the chosen test limit.
    monkeypatch.setattr(review,'MAX_JSON_BYTES',len(raw)+100)
    assert save(c,r,d,edits(d,'字'*1000)).status_code==413
    assert (r.job_dir/review.TRANSLATION).read_bytes()==raw

def test_review_payloads_compile_decode_and_edit_in_swift(env,tmp_path):
    import shutil,subprocess
    c,m,r,s=env;prime(r);d=doc(c,r)
    compiler=shutil.which('swiftc');assert compiler, 'Swift compiler required for this cross-language gate'
    response=tmp_path/'review.json';response.write_text(json.dumps(d,ensure_ascii=False))
    root=Path(__file__).resolve().parents[2]
    main=tmp_path/'main.swift';binary=tmp_path/'review-smoke'
    main.write_text('''import Foundation
@main struct Smoke {
 static func main() throws {
   let data=try Data(contentsOf:URL(fileURLWithPath:CommandLine.arguments[1]))
   let doc=try JSONDecoder().decode(ReviewDocument.self,from:data)
   precondition(doc.isSupported && doc.canExportLatest)
   precondition(doc.result.outputs?["audio"] == "07_output.wav")
   var state=ReviewEditorState();try state.install(doc)
   state.update(id:1,text:"跨语言改写")
   let request=state.beginSave()!
   let out=try JSONEncoder().encode(request)
   FileHandle.standardOutput.write(out)
 }
}''')
    args=[compiler,'-swift-version','6','-module-cache-path',str(tmp_path/'swift-module-cache'),'-parse-as-library',str(root/'app/yt2zh/Core/ReviewContracts.swift'),str(root/'app/yt2zh/Core/ReviewEditing.swift'),str(root/'app/yt2zh/Core/SourceReview.swift'),str(root/'app/yt2zh/Core/SourceStructure.swift'),str(main),'-o',str(binary)]
    compiled=subprocess.run(args,capture_output=True,text=True,timeout=45)
    assert compiled.returncode==0,compiled.stderr
    executed=subprocess.run([str(binary),str(response)],capture_output=True,text=True,timeout=10)
    assert executed.returncode==0,executed.stderr
    patch=json.loads(executed.stdout)
    resp=c.put(f'/jobs/{r.job_id}/review',json=patch)
    assert resp.status_code==200 and resp.json()['segments'][0]['text_zh']=='跨语言改写'
    assert resp.json()['result']['state']=='stale'

def test_alignment_rewrite_does_not_overwrite_synthesis_audio(tmp_path):
    from array import array
    from yt2zh.stages.align import align_segment
    from yt2zh.backends.mock import MockTTSBackend
    from yt2zh.schemas import Segment
    from yt2zh import wavutil
    from types import SimpleNamespace
    path=tmp_path/'05_audio/seg_0001.wav';path.parent.mkdir()
    wavutil.write_wav(path,array('h',[1]*32000),16000);original=path.read_bytes()
    ctx=SimpleNamespace(job_dir=tmp_path,backends=SimpleNamespace(tts=MockTTSBackend(),
        rewriter=SimpleNamespace(supports_duration_rewrite=True,
                                 rewrite_for_duration=lambda source,text,budget,terms:'短')),
        emit=lambda e:None,is_canceled=lambda:False)
    seg=Segment(id=1,start=0,end=1,text='source',text_zh='需要重写的长句',tts_path='05_audio/seg_0001.wav',tts_duration=2)
    # Helper may call its pure stretching fallback, but the old synthesis file must be immutable.
    align_segment(ctx,seg,array('h',[1]*32000),16000,None)
    assert path.read_bytes()==original
    assert seg.tts_path.startswith('06_audio/')

def test_cleanup_recognizes_alignment_rewrite_cache_but_not_unknown(env):
    c,m,r,s=env;folder=r.job_dir/'06_audio';folder.mkdir()
    cache=folder/'seg_0001_rewrite_1.wav';cache.write_bytes(b'cache')
    unknown=folder/'recording.wav';unknown.write_bytes(b'private')
    p=c.get(f'/jobs/{r.job_id}/storage').json()
    assert c.post(f'/jobs/{r.job_id}/storage/cleanup',json={'plan_token':p['plan_token']}).json()['ok']
    assert not cache.exists() and unknown.read_bytes()==b'private'

def test_two_simultaneous_editors_only_one_can_commit(env):
    import concurrent.futures,threading
    c,m,r,s=env;d=doc(c,r);barrier=threading.Barrier(2)
    def apply(text):
        barrier.wait()
        try:
            m.save_review(r.job_id,d['revision'],edits(d,text));return 'saved'
        except Exception as err:return getattr(err,'code',type(err).__name__)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(apply,['A','B']))
    assert results.count('saved')==1
    assert all(value in ['saved','JOB_BUSY','REVIEW_CONFLICT'] for value in results)


def test_failed_regeneration_keeps_previous_verified_outputs(tmp_path, monkeypatch):
    from conftest import make_test_wav
    src=make_test_wav(tmp_path/'input.wav',seconds=2)
    app=create_app(tmp_path/'jobs',token='r');m=app.state.manager
    r=m.create(str(src),JobOptions(mock=True,output='m4a'))
    assert r.run(str(src)).state=='done'
    first=review.get_review(r.job_dir)
    audio=r.job_dir/first['result']['outputs']['audio'];old=audio.read_bytes()
    changed=review.save_review(r.job_dir,first['revision'],edits(first,'用户保存的修订'))
    def broken(*a,**kw): raise RuntimeError('injected model failure')
    # Inject a whole-stage failure. A single TTS backend exception deliberately
    # uses the existing silence fallback; version freshness is not a quality claim.
    from yt2zh.job import _STAGE_MODULES
    monkeypatch.setattr(_STAGE_MODULES['synthesize'],'run',broken)
    assert r.rerun(str(src),'synthesize').state=='failed'
    current=review.get_review(r.job_dir,r.status.state)
    assert current['revision']==changed['revision'] and not current['result']['latest_exportable']
    previous=current['result']['previous']
    assert previous['revision']==first['revision']
    assert (r.job_dir/previous['outputs']['audio']).read_bytes()==old


def test_cancel_during_backup_does_not_unlink_old_outputs(env, monkeypatch):
    c,m,r,s=env;prime(r)
    def cancel(path): r.cancel()
    monkeypatch.setattr(review,'snapshot_previous',cancel)
    assert r.rerun(str(s),'synthesize').state=='canceled'
    assert (r.job_dir/'07_output.wav').read_bytes()==b'OLD-RESULT'
    assert not review.get_review(r.job_dir,'canceled')['result']['latest_exportable']


def aligned_current(r):
    source = review.load_document(r.job_dir)
    segments = []
    for original in source['segments']:
        segment = dict(original)
        segment.update(text_zh='实际配音' + original['text_zh'], tts_duration=1.4,
                       align_ratio=1.4 / (original['end'] - original['start']),
                       rendered_start=original['start'], rendered_end=original['end'],
                       quality_flags=['ALIGN_REWRITTEN', 'ASR_TIMING_ESTIMATED'])
        segments.append(segment)
    review.atomic_json(r.job_dir / '06_aligned.json', {'segments': segments, 'duration': 2.4})
    (r.job_dir / '06_dubbed.wav').write_bytes(b'SYNTHETIC-ALIGNMENT')
    review.record_stage(r.job_dir, 'align')
    prime(r)
    return segments


def test_current_alignment_details_are_read_only_and_revision_unchanged(env):
    c,m,r,s = env
    before = (r.job_dir / review.TRANSLATION).read_bytes()
    original_revision = review.revision(r.job_dir)
    expected = aligned_current(r)
    current = doc(c,r)
    assert current['result']['state'] == 'current'
    assert current['revision'] == original_revision
    assert (r.job_dir / review.TRANSLATION).read_bytes() == before
    for actual, rendered in zip(current['segments'], expected):
        assert actual['rendered_text_zh'] == rendered['text_zh']
        for key in ('tts_duration', 'align_ratio', 'rendered_start', 'rendered_end', 'quality_flags'):
            assert actual[key] == rendered[key]
    assert save(c,r,current).status_code == 200  # CAS still uses translation only.
    after = doc(c,r)
    assert after['result']['state'] == 'stale'
    assert all(segment['tts_duration'] is None and not segment['quality_flags']
               and segment['rendered_text_zh'] is None for segment in after['segments'])


@pytest.mark.parametrize('change', ['no_align_receipt', 'old_align_revision', 'changed_json',
                                   'changed_pcm', 'symlink', 'incomplete', 'stale'])
def test_alignment_details_require_current_unchanged_stage_receipt(env, change):
    c,m,r,s = env
    aligned_current(r)
    if change in ('no_align_receipt', 'old_align_revision'):
        receipts = review.read_json(r.job_dir / review.RECEIPTS)
        if change == 'no_align_receipt': receipts['stages'].pop('align')
        else: receipts['stages']['align']['revision'] = '0' * 64
        review.atomic_json(r.job_dir / review.RECEIPTS, receipts)
    elif change == 'changed_json':
        value = review.read_json(r.job_dir / '06_aligned.json')
        value['segments'][0]['tts_duration'] = 99
        review.atomic_json(r.job_dir / '06_aligned.json', value)
    elif change == 'changed_pcm': (r.job_dir / '06_dubbed.wav').write_bytes(b'EXTERNAL-CHANGE')
    elif change == 'symlink':
        path = r.job_dir / '06_aligned.json'; path.unlink(); path.symlink_to(r.job_dir / review.TRANSLATION)
    elif change == 'incomplete': r.status.state = 'failed'; r._save()
    elif change == 'stale': save(c,r,doc(c,r))
    current = doc(c,r)
    for segment in current['segments']:
        assert segment['rendered_text_zh'] is None and segment['tts_duration'] is None
        assert segment['align_ratio'] is None and segment['quality_flags'] == []
        assert segment['rendered_start'] is None and segment['rendered_end'] is None


@pytest.mark.parametrize('field, value', [('id', True), ('text', 'Other source'),
    ('tts_duration', 0), ('tts_duration', True), ('align_ratio', -1),
    ('quality_flags', ['<script>']), ('quality_flags', 'ALIGN_REWRITTEN'),
    ('rendered_start', -1), ('rendered_end', None), ('rendered_end', 100), ('start', False)])
def test_malformed_current_alignment_does_not_supply_read_only_evidence(env, field, value):
    c,m,r,s = env
    aligned_current(r)
    raw = review.read_json(r.job_dir / '06_aligned.json')
    raw['segments'][0][field] = value
    review.atomic_json(r.job_dir / '06_aligned.json', raw)
    review.record_stage(r.job_dir, 'align')  # Simulated producer receipt, not a real gate.
    review.record_stage(r.job_dir, 'mux')  # Bind current generation while testing malformed derived fields.
    current = doc(c,r)
    assert current['result']['state'] == 'current'
    assert all(segment['rendered_text_zh'] is None and segment['tts_duration'] is None
               and not segment['quality_flags'] for segment in current['segments'])


def test_synthesis_receipt_contains_only_fixed_task_owned_reference(env, tmp_path):
    c,m,r,s = env
    review.atomic_json(r.job_dir / '05_synthesis.json', {'segments': []})
    review.atomic_json(r.job_dir / '05_synthesis_cache.json', {
        'schema': 1, 'segments': [], 'generated': 0, 'cache_hits': 0,
        'scope': 'synthetic_reference_receipt_fixture_no_tts_execution',
    })
    reference = r.job_dir / '05_voice_ref.json'
    audio = r.job_dir / '05_ref.wav'; audio.write_bytes(b'TASK-OWNED-REFERENCE')
    review.atomic_json(reference, {'ref_audio': str(audio), 'ref_text': '同一段参考文本'})
    review.record_stage(r.job_dir, 'synthesize')
    files = review.read_json(r.job_dir / review.RECEIPTS)['stages']['synthesize']['files']
    assert {'05_synthesis.json', '05_synthesis_cache.json', '05_voice_ref.json', '05_ref.wav'} == set(files)
    external = tmp_path / 'private-reference.wav'; external.write_bytes(b'PRIVATE')
    review.atomic_json(reference, {'ref_audio': str(external), 'ref_text': '外部参考'})
    review.record_stage(r.job_dir, 'synthesize')
    files = review.read_json(r.job_dir / review.RECEIPTS)['stages']['synthesize']['files']
    assert set(files) == {'05_synthesis.json', '05_synthesis_cache.json'} and external.read_bytes() == b'PRIVATE'


def test_synthesis_without_reference_records_no_audio_receipt(env):
    c,m,r,s = env
    review.atomic_json(r.job_dir / '05_synthesis.json', {'segments': []})
    review.atomic_json(r.job_dir / '05_synthesis_cache.json', {
        'schema': 1, 'segments': [], 'generated': 0, 'cache_hits': 0,
        'scope': 'synthetic_reference_receipt_fixture_no_tts_execution',
    })
    review.atomic_json(r.job_dir / '05_voice_ref.json', {'ref_audio': None, 'ref_text': None})
    review.record_stage(r.job_dir, 'synthesize')
    files = review.read_json(r.job_dir / review.RECEIPTS)['stages']['synthesize']['files']
    assert set(files) == {'05_synthesis.json', '05_synthesis_cache.json', '05_voice_ref.json'}
