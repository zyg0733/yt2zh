"""Source-bound tail confirmation resumes preserved PCM windows without ASR."""
import json
import os
import stat
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from yt2zh import review, transcription_recovery as recovery, wavutil
from yt2zh.backends.mock import mock_backends
from yt2zh.errors import StageError
from yt2zh.generation_identity import generation_fingerprint
from yt2zh.schemas import ErrorInfo, JobOptions, Segment, SourceAudioTail
from yt2zh.stages import transcribe
from yt2zh.task_core import TaskManager
from yt2zh.task_repository import TaskRepository
from yt2zh.server import create_app
from yt2zh.storage import StorageError
from test_transcribe_windows import JournalASR


def setup_job(manager):
    options = JobOptions(mock=True, clone_voice=False, asr_max_chars=83, translation_max_chars=177)
    runner = manager.create('https://www.youtube.com/watch?v=synthetic', options)
    job = runner.job_dir
    (job/'01_source.mp4').write_bytes(b'original fixture, hash only')
    wavutil.write_wav(job/'01_source.wav', wavutil.sine(30, sr=1000), 1000)
    last = len(transcribe.plan_pcm_windows(job/'01_source.wav').windows)
    def local(path, seconds):
        return [Segment(id=1, start=0, end=seconds,
                        text='Oh, '*160 if (path.stem.endswith(f'{last:04d}') or path.stem.startswith('recovery-raw_')) else 'Complete spoken statement.')]
    backend = JournalASR(runner.requests, local=local)
    ctx = SimpleNamespace(job_dir=job, options=options, requests=runner.requests,
                          backends=SimpleNamespace(asr=backend), emit=lambda event:None,
                          is_canceled=lambda:False, request_stage='transcribe')
    with pytest.raises(StageError, match='short_window_contiguous_repetition') as error:
        transcribe.run(ctx)
    runner.status.state = 'failed'
    runner.status.stages['download'] = 'done'
    runner.status.stages['separate'] = 'skipped'
    runner.status.stages['transcribe'] = 'failed'
    runner.status.error = ErrorInfo(code=error.value.code, message=error.value.message, stage='transcribe')
    runner._save()
    return runner, ctx, backend


@pytest.fixture()
def job(tmp_path):
    manager = TaskManager(tmp_path/'jobs', backend_factory=lambda options:mock_backends())
    runner, ctx, backend = setup_job(manager)
    yield manager, runner, ctx, backend
    manager.close()


def tree(folder):
    return {str(path.relative_to(folder)):path.read_bytes() for path in folder.rglob('*') if path.is_file()}


def diagnostic(manager, runner):
    result = manager.transcription_diagnostic(runner.job_id)
    assert result['recoverable_tail'], result
    return result


def confirm(manager, runner, monkeypatch):
    calls = []
    monkeypatch.setattr(manager, 'start', lambda *args, **kwargs:calls.append((args, kwargs)))
    d = diagnostic(manager, runner)
    result = manager.confirm_source_audio_tail(runner.job_id, d['diagnostic_token'], True)
    assert result is runner.status
    assert calls == [((runner, runner.status.url), {'from_stage':None, 'retry_unknown_requests':False})]
    return d


def test_diagnostic_is_pure_read_only_and_binds_exact_final_pcm_window(job, monkeypatch):
    manager, runner, ctx, backend = job
    before = tree(runner.job_dir)
    monkeypatch.setattr(manager, 'backend_factory', lambda *args:pytest.fail('created backends'))
    monkeypatch.setattr(manager, 'get', lambda *args:pytest.fail('query resolved runner'))
    result = TaskRepository(manager.jobs_root).transcription_diagnostic(runner.job_id)
    assert result['available'] and result['recoverable_tail']
    assert result['failure']['end'] == result['duration_seconds'] == 30
    assert result['failure']['reason'] == 'short_window_contiguous_repetition'
    assert result['prefix_window_count'] == result['failure']['window_index']-1
    assert result['source_audio_tail'] is None
    assert result['source_sha256'] == recovery.file_digest(runner.job_dir/'01_source.mp4')
    assert tree(runner.job_dir) == before


def test_confirm_preserves_options_original_caches_and_normal_resume_intent(job, monkeypatch):
    manager, runner, ctx, backend = job
    old = runner.options.model_dump()
    before = tree(runner.job_dir/'03_asr_cache')
    d = confirm(manager, runner, monkeypatch)
    saved = json.loads((runner.job_dir/'job.json').read_text())['options']
    assert {k:v for k,v in saved.items() if k!='source_audio_tail'} == {k:v for k,v in old.items() if k!='source_audio_tail'}
    assert saved['source_audio_tail']['prefix_cache_token'] == d['diagnostic_token']
    receipt = runner.job_dir/'03_asr_recoveries'/f"{d['diagnostic_token']}.json"
    assert receipt.is_file() and review.digest(json.loads(receipt.read_text())) == d['diagnostic_token']
    assert tree(runner.job_dir/'03_asr_cache') == before


def test_recovery_uses_exact_prefix_windows_zero_asr_no_replan_no_full_response(job, monkeypatch):
    manager, runner, ctx, backend = job
    before = tree(runner.job_dir/'03_asr_cache')
    ledger = (runner.job_dir/'request_attempts.json').read_bytes()
    old_generation = generation_fingerprint(runner.job_dir, 'transcribe', runner.options)
    d = confirm(manager, runner, monkeypatch)
    ctx.options = runner.options
    monkeypatch.setattr(backend, 'transcribe', lambda *args:pytest.fail('recovery sent ASR'))
    monkeypatch.setattr(transcribe, 'plan_pcm_windows', lambda *args:pytest.fail('recovery replanned windows'))
    transcribe.run(ctx)
    doc = json.loads((runner.job_dir/'03_transcript.json').read_text())
    timing = doc['_asr_timing']
    assert timing['recovery']['new_asr_requests'] == 0
    assert timing['recovery']['full_response_reused'] is False
    assert timing['recovery']['prefix_window_count'] == d['prefix_window_count']
    assert timing['speech_frames'] == round(d['failure']['start']*1000)
    assert all(row['end'] <= d['failure']['start'] for row in timing['windows'])
    assert all(segment['source_window']['end'] <= d['failure']['start'] for segment in doc['segments'])
    assert all('Oh' not in segment['text'] for segment in doc['segments'])
    assert old_generation != generation_fingerprint(runner.job_dir, 'transcribe', runner.options)
    assert (runner.job_dir/'request_attempts.json').read_bytes() == ledger
    assert all((runner.job_dir/'03_asr_cache'/name).read_bytes()==value for name,value in before.items())
    first = (runner.job_dir/'03_transcript.json').read_bytes()
    runner.requests.mark_stage_completed('transcribe')  # normal runner commit
    transcribe.run(ctx)
    assert (runner.job_dir/'03_transcript.json').read_bytes() == first


@pytest.mark.parametrize('mutation', ['options','state','ledger','raw','audio','source'])
def test_stale_diagnostic_refuses_mutation_without_options_or_cache_changes(job, monkeypatch, mutation):
    manager, runner, ctx, backend = job
    d = diagnostic(manager, runner)
    if mutation=='options':
        runner.options.asr_max_chars += 1; runner._save()
    elif mutation=='state':
        runner.status.state='canceled'; runner._save()
    elif mutation=='ledger':
        data=review.read_json(runner.job_dir/'request_attempts.json');data['attempts'][-1]['state']='unknown'
        review.atomic_json(runner.job_dir/'request_attempts.json',data)
    elif mutation=='raw':
        path=runner.job_dir/'03_asr_cache/window_0001.json';data=review.read_json(path)
        data['segments'][0]['text']='Other text';data['payload_sha256']=review.digest(data['segments']);review.atomic_json(path,data)
    else:
        path=runner.job_dir/('01_source.wav' if mutation=='audio' else '01_source.mp4')
        with path.open('ab') as stream:stream.write(b'changed')
    before = tree(runner.job_dir)
    monkeypatch.setattr(manager, 'start', lambda *args,**kwargs:pytest.fail('stale start'))
    with pytest.raises(review.ReviewError) as error:
        manager.confirm_source_audio_tail(runner.job_id,d['diagnostic_token'],True)
    assert error.value.code=='TRANSCRIPTION_DIAGNOSTIC_STALE'
    assert tree(runner.job_dir)==before


@pytest.mark.parametrize('mutation', ['unknown','missing','middle_loop','not_last','wrong_generation','corrupt_digest','symlink'])
def test_diagnostic_never_offers_unsafe_or_incomplete_prefix(job, mutation):
    manager, runner, ctx, backend = job
    path=runner.job_dir/'03_asr_cache/window_0001.json'
    if mutation=='unknown':
        path=runner.job_dir/'request_attempts.json';data=review.read_json(path);data['attempts'][-1]['state']='unknown'
    elif mutation=='missing':
        path.unlink();data=None
    elif mutation=='symlink':
        other=runner.job_dir/'copied.json';other.write_bytes(path.read_bytes());path.unlink();path.symlink_to(other);data=None
    else:
        data=review.read_json(path)
        if mutation=='middle_loop':
            data['segments'][0]['text']='Oh, '*160;data['payload_sha256']=review.digest(data['segments'])
        elif mutation=='not_last':
            path=sorted((runner.job_dir/'03_asr_cache').glob('window_*.json'))[-1]
            data=review.read_json(path);data['binding']['end_frame']-=1
        elif mutation=='wrong_generation':data['binding']['generation']='0'*64
        elif mutation=='corrupt_digest':data['payload_sha256']='0'*64
    if data is not None:review.atomic_json(path,data)
    before=tree(runner.job_dir)
    result=manager.transcription_diagnostic(runner.job_id)
    assert result['recoverable_tail'] is False and result['diagnostic_token'] is None
    assert tree(runner.job_dir)==before


@pytest.mark.parametrize('mutation', ['receipt','cache','options','source','ledger','tail_start','tail_hash'])
def test_execution_revalidates_receipt_and_never_falls_back_to_asr(job, monkeypatch, mutation):
    manager, runner, ctx, backend = job
    d=confirm(manager,runner,monkeypatch);ctx.options=runner.options
    if mutation=='receipt':
        p=runner.job_dir/'03_asr_recoveries'/f"{d['diagnostic_token']}.json";data=review.read_json(p);data['confirmed_non_speech']=False;review.atomic_json(p,data)
    elif mutation=='cache':
        (runner.job_dir/'03_asr_cache/window_0001.json').unlink()
    elif mutation=='options':runner.options.services.roles['asr'].model_id='different-asr'
    elif mutation=='source':
        with (runner.job_dir/'01_source.wav').open('ab') as stream:stream.write(b'changed')
    elif mutation=='ledger':
        p=runner.job_dir/'request_attempts.json';data=review.read_json(p);data['attempts'][-1]['state']='unknown';review.atomic_json(p,data)
    elif mutation=='tail_start':runner.options.source_audio_tail.start-=1
    else:runner.options.source_audio_tail.source_sha256='0'*64
    before=tree(runner.job_dir)
    monkeypatch.setattr(backend,'transcribe',lambda *args:pytest.fail('recovery sent ASR'))
    with pytest.raises(StageError) as error:transcribe.run(ctx)
    assert error.value.code=='ASR_RECOVERY_INVALID'
    assert tree(runner.job_dir)==before


def test_live_read_lease_blocks_confirmation_without_writes(job, monkeypatch):
    manager,runner,ctx,backend=job
    d=diagnostic(manager,runner)
    lease=manager.acquire_read_lease(runner.job_id)
    before=tree(runner.job_dir)
    try:
        with pytest.raises(StorageError) as error:
            manager.confirm_source_audio_tail(runner.job_id,d['diagnostic_token'],True)
        assert error.value.code=='JOB_BUSY'
        assert tree(runner.job_dir)==before
    finally:manager.release_read_lease(runner.job_id,lease['lease_id'])


def test_normal_runner_generation_invalidation_preserves_valid_recovery_and_commits_ledger(job,monkeypatch):
    manager,runner,ctx,backend=job
    before=tree(runner.job_dir/'03_asr_cache')
    confirm(manager,runner,monkeypatch)
    monkeypatch.setattr(review,'generation_changed',lambda job,stage,options:stage=='transcribe')
    monkeypatch.setattr(runner.backends.asr,'transcribe',lambda *args:pytest.fail('runner sent ASR'))
    import yt2zh.job as job_module
    monkeypatch.setattr(job_module._STAGE_MODULES['translate'],'run',lambda ctx:(_ for _ in ()).throw(StageError('TEST_STOP','bounded test stop','translate')))
    result=runner.run(runner.status.url)
    assert result.stages['transcribe']=='done'
    assert result.error.code=='TEST_STOP'
    assert all((runner.job_dir/'03_asr_cache'/name).read_bytes()==value for name,value in before.items())
    rows=review.read_json(runner.job_dir/'request_attempts.json')['attempts']
    assert all(row['state']=='completed' for row in rows)
    assert len(rows)==len(backend.sent)
    # A later resume still uses the retained bytes; it must not add a retry
    # authorization to already committed ASR attempts just to invalidate output.
    (runner.job_dir/'03_transcript.json').unlink()
    result=runner.run(runner.status.url)
    assert result.stages['transcribe']=='done'
    current=review.read_json(runner.job_dir/'request_attempts.json')['attempts']
    assert current==rows


def test_start_failure_rolls_back_options_without_removing_recovery_evidence(job,monkeypatch):
    manager,runner,ctx,backend=job
    d=diagnostic(manager,runner)
    old=runner.options.model_dump()
    caches=tree(runner.job_dir/'03_asr_cache')
    def fail_start(*args,**kwargs):raise RuntimeError('synthetic thread start failure')
    monkeypatch.setattr(manager,'start',fail_start)
    with pytest.raises(RuntimeError,match='thread start'):
        manager.confirm_source_audio_tail(runner.job_id,d['diagnostic_token'],True)
    assert runner.options.model_dump()==old
    assert review.read_json(runner.job_dir/'job.json')['options']==old
    assert tree(runner.job_dir/'03_asr_cache')==caches
    assert list((runner.job_dir/'03_asr_recoveries').glob('*.json'))


def test_receipt_directory_is_fsynced_before_options_commit(job,monkeypatch):
    manager,runner,ctx,backend=job
    original_fsync,original_save=os.fsync,runner._save
    durable=[]
    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            folder=runner.job_dir/'03_asr_recoveries'
            if folder.exists() and os.fstat(fd).st_ino==folder.stat().st_ino:
                durable.append(True)
        return original_fsync(fd)
    def save():
        assert durable, 'options referenced receipt before directory fsync'
        original_save()
    monkeypatch.setattr(os,'fsync',fsync)
    monkeypatch.setattr(runner,'_save',save)
    confirm(manager,runner,monkeypatch)
    assert durable==[True]


@pytest.mark.parametrize('mutation',['source','cache','source_symlink','cache_symlink'])
def test_mid_aggregation_change_refuses_transcript_publication_without_asr(job,monkeypatch,mutation):
    manager,runner,ctx,backend=job
    confirm(manager,runner,monkeypatch)
    ctx.options=runner.options
    original_group=transcribe.group_estimated_window_segments
    def changed_group(*args,**kwargs):
        result=original_group(*args,**kwargs)
        if mutation=='source':
            with (runner.job_dir/'01_source.wav').open('ab') as stream:stream.write(b'changed during aggregation')
        elif mutation=='cache':
            path=runner.job_dir/'03_asr_cache/window_0001.json'
            data=review.read_json(path)
            data['segments'][0]['text']='Changed during aggregation.'
            data['payload_sha256']=review.digest(data['segments'])
            review.atomic_json(path,data)
        else:
            path=runner.job_dir/('01_source.wav' if mutation=='source_symlink' else '03_asr_cache/window_0001.json')
            replacement=runner.job_dir/'external-replacement'
            replacement.write_bytes(path.read_bytes())
            path.unlink();path.symlink_to(replacement)
        return result
    monkeypatch.setattr(transcribe,'group_estimated_window_segments',changed_group)
    monkeypatch.setattr(backend,'transcribe',lambda *args:pytest.fail('recovery sent ASR'))
    with pytest.raises(StageError) as error:transcribe.run(ctx)
    assert error.value.code=='ASR_RECOVERY_INVALID'
    assert not (runner.job_dir/'03_transcript.json').exists()
    assert not (runner.job_dir/'03_asr_cache/timing-summary.json').exists()


def test_changed_text_service_can_be_updated_separately_without_invalidating_asr_cache(job,monkeypatch):
    manager,runner,ctx,backend=job
    before=generation_fingerprint(runner.job_dir,'transcribe',runner.options)
    provider=runner.options.services.profile('translate')
    provider.base_url='http://localhost:1235/v1'
    runner._save()
    assert generation_fingerprint(runner.job_dir,'transcribe',runner.options)==before
    confirm(manager,runner,monkeypatch)
    assert runner.options.services.profile('translate').base_url=='http://localhost:1235/v1'
    assert recovery.validate_recovery(runner.job_dir,runner.options) is not None


@pytest.mark.parametrize('value',[False,1,'true',None])
def test_http_confirmation_requires_strict_true(tmp_path,value):
    app=create_app(tmp_path/'jobs',token='test-token');client=TestClient(app)
    try:
        response=client.post('/jobs/test/source-audio-tail',headers={'X-YT2ZH-Token':'test-token'},
                             json={'diagnostic_token':'a'*64,'confirm_non_speech':value})
        assert response.status_code==422
    finally:client.close();app.state.manager.close()


def test_http_readonly_diagnostic_and_confirmation_delegate_same_core(tmp_path,monkeypatch):
    app=create_app(tmp_path/'jobs',token='test-token');client=TestClient(app)
    client.headers['X-YT2ZH-Token']='test-token'
    manager=app.state.manager
    runner,ctx,backend=setup_job(manager)
    calls=[]
    monkeypatch.setattr(manager,'start',lambda *args,**kwargs:calls.append(kwargs))
    try:
        response=client.get(f'/jobs/{runner.job_id}/transcription-diagnostic')
        assert response.status_code==200 and response.headers['cache-control']=='no-store'
        d=response.json();assert d['recoverable_tail']
        response=client.post(f'/jobs/{runner.job_id}/source-audio-tail',json={'diagnostic_token':d['diagnostic_token'],'confirm_non_speech':True})
        assert response.status_code==200 and response.json()['job_id']==runner.job_id
        assert calls==[{'from_stage':None,'retry_unknown_requests':False}]
    finally:client.close();manager.close()


def test_plain_tail_identity_keeps_none_token_out_of_fingerprint(tmp_path):
    options=JobOptions(source_audio_tail=SourceAudioTail(source_sha256='a'*64,start=2))
    assert 'prefix_cache_token' not in options.source_audio_tail.model_dump(exclude_none=True)
    before=generation_fingerprint(tmp_path,'transcribe',options)
    options.source_audio_tail.prefix_cache_token='b'*64
    assert generation_fingerprint(tmp_path,'transcribe',options)!=before
