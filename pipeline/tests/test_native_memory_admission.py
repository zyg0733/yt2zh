"""Stage-owned cleanup before RAM admission; no native models are executed."""
import threading
import time
from types import SimpleNamespace
import pytest
from yt2zh import managed_audio as audio,managed_alignment as alignment
from yt2zh.errors import JobCanceledError
from yt2zh.runtime import ResourceScheduler,MemorySnapshot


def wait_for(predicate):
    until=time.monotonic()+3
    while time.monotonic()<until:
        if predicate():return True
        time.sleep(.01)
    return False


def binding():return {'model':'native-test','provider':'managed_mlx_audio','origin':'native-mlx-audio://local-audio/asr',
    'estimated_gb':6.,'provider_concurrency':1}


def scheduler(memory=lambda:MemorySnapshot(16,14,'test')):
    return ResourceScheduler({'inference':1},memory_provider=memory,max_memory_fraction=.78,reserve_gb=4.)


def test_cleanup_frees_existing_native_residency_before_full_footprint_check():
    available=[6.];current=scheduler(lambda:MemorySnapshot(16,available[0],'test'));calls=[]
    def prepare():
        snapshot=current.snapshot()  # callback cannot hold scheduler CV lock
        assert snapshot['resources']['inference']['active']==1
        assert snapshot['memory']['reserved_active_gb']==0 and snapshot['residency']['recent_models']==[]
        observed=[];thread=threading.Thread(target=lambda:observed.append(current.snapshot()));thread.start();thread.join(1)
        assert not thread.is_alive() and observed
        calls.append(1);available[0]=14.
    lease=current.acquire(job_id='next',resource='inference',is_canceled=lambda:False,memory_gb=6.,
        model_bindings=[binding()],before_memory_admission=prepare)
    try:
        assert calls==[1] and current.snapshot()['memory']['reserved_active_gb']==6.
        assert list(current._provider_active.values())==[[1]]
        assert current.snapshot()['residency']['recent_models'][0]['uses']==1
    finally:lease.release()
    assert current._provider_active=={} and current.snapshot()['resources']['inference']['active']==0


@pytest.mark.parametrize('kind',['failure','cancel'])
def test_failed_or_canceled_preparation_releases_provisional_slot_and_provider(kind):
    current=scheduler();canceled=[False]
    def prepare():
        if kind=='failure':raise RuntimeError('synthetic health error')
        canceled[0]=True
    with pytest.raises(RuntimeError if kind=='failure' else JobCanceledError):
        current.acquire(job_id='next',resource='inference',is_canceled=lambda:canceled[0],memory_gb=6.,
            model_bindings=[binding()],before_memory_admission=prepare)
    snapshot=current.snapshot()
    assert snapshot['resources']['inference']['active']==snapshot['resources']['inference']['waiting']==0
    assert snapshot['memory']['reserved_active_gb']==0 and snapshot['residency']['recent_models']==[]
    assert current._provider_active=={}
    current.acquire(job_id='after',resource='inference',is_canceled=lambda:False,model_bindings=[binding()]).release()


def test_stage_in_progress_keeps_warm_workers_between_http_windows():
    current=scheduler();previous=current.acquire(job_id='previous',resource='inference',is_canceled=lambda:False)
    called=threading.Event();granted=threading.Event();finish=threading.Event();errors=[]
    def next_stage():
        try:
            lease=current.acquire(job_id='next',resource='inference',is_canceled=lambda:False,
                before_memory_admission=called.set)
            granted.set();finish.wait(2);lease.release()
        except BaseException as error:errors.append(error)
    thread=threading.Thread(target=next_stage);thread.start()
    try:
        assert wait_for(lambda:current.snapshot()['resources']['inference']['waiting']==1)
        assert not called.is_set() and not granted.is_set()
        previous.release();assert called.wait(2) and granted.wait(2)
    finally:previous.release();finish.set();thread.join(3)
    assert not errors and not thread.is_alive()


def test_priority_selection_happens_before_nonpreemptive_cleanup_slot():
    current=scheduler();hold=current.acquire(job_id='old',resource='inference',is_canceled=lambda:False)
    order=[];release=threading.Event();threads=[];errors=[]
    def run(name,priority):
        try:
            lease=current.acquire(job_id=name,resource='inference',is_canceled=lambda:False,priority=priority,
                before_memory_admission=lambda:order.append(name))
            if name=='high':release.wait(2)
            lease.release()
        except BaseException as error:errors.append(error)
    for name,priority in [('low','low'),('high','high')]:
        thread=threading.Thread(target=run,args=(name,priority));thread.start();threads.append(thread)
    try:
        assert wait_for(lambda:current.snapshot()['resources']['inference']['waiting']==2)
        assert not order;hold.release();assert wait_for(lambda:order==['high'])
        release.set()
    finally:
        hold.release();release.set()
        for thread in threads:thread.join(3)
    assert order==['high','low'] and not errors


@pytest.mark.parametrize('critical',['cap','pressure'])
def test_cleanup_never_relaxes_memory_cap_reserve_or_pressure(critical):
    current=scheduler(lambda:MemorySnapshot(16,1 if critical=='pressure' else 14,'test'))
    canceled=[False];prepared=[]
    def on_wait(info):
        assert info.reason in {'等待统一内存预算','等待内存压力下降'}
        canceled[0]=True
    with pytest.raises(JobCanceledError):
        current.acquire(job_id='blocked',resource='inference',is_canceled=lambda:canceled[0],
            memory_gb=11 if critical=='cap' else 1,before_memory_admission=lambda:prepared.append(1),on_wait=on_wait)
    assert prepared==[1] and current.snapshot()['resources']['inference']['active']==0
    assert current.snapshot()['memory']['reserved_active_gb']==0


def test_registry_locks_are_not_held_while_checking_health_or_exiting(monkeypatch):
    closed=[]
    def inspect_locks():
        for lock in (audio._WORKERS_LOCK,alignment._WORKERS_LOCK):
            assert lock.acquire(blocking=False);lock.release()
        return True
    a=SimpleNamespace(idle=inspect_locks,close=lambda:(inspect_locks(),closed.append('audio')))
    b=SimpleNamespace(idle=inspect_locks,close=lambda:(inspect_locks(),closed.append('alignment')))
    monkeypatch.setattr(audio,'_WORKERS',{'audio':a});monkeypatch.setattr(alignment,'_WORKERS',{'align':b})
    assert audio.release_idle_native_workers()==2
    assert closed==['audio','alignment'] and audio._WORKERS==alignment._WORKERS=={}


def test_non_idle_native_worker_is_not_killed_and_wait_is_cancelable(monkeypatch):
    closed=[];canceled=[False];observed=[]
    worker=SimpleNamespace(idle=lambda:False,close=lambda:closed.append(1))
    monkeypatch.setattr(audio,'_WORKERS',{'old':worker});monkeypatch.setattr(alignment,'_WORKERS',{})
    def waiting():observed.append(1);canceled[0]=True
    with pytest.raises(JobCanceledError):audio.release_idle_native_workers(lambda:canceled[0],waiting)
    assert not closed and audio._WORKERS=={'old':worker} and observed==[1]
    assert audio._CALL_LOCK.acquire(blocking=False);audio._CALL_LOCK.release()


def test_shared_call_lock_protects_inflight_native_transport(monkeypatch):
    closed=[];canceled=[False]
    monkeypatch.setattr(audio,'_WORKERS',{'old':SimpleNamespace(idle=lambda:True,close=lambda:closed.append(1))})
    monkeypatch.setattr(alignment,'_WORKERS',{})
    audio._CALL_LOCK.acquire()
    try:
        with pytest.raises(JobCanceledError):audio.release_idle_native_workers(lambda:canceled[0],lambda:canceled.__setitem__(0,True))
    finally:audio._CALL_LOCK.release()
    assert not closed


def test_job_calls_preparation_once_per_inference_stage_and_never_on_cached_resume(tmp_path,monkeypatch):
    from test_job import _make_runner
    runner,source=_make_runner(tmp_path);runner.scheduler=scheduler(lambda:MemorySnapshot(64,48,'test'))
    prepared=[]
    monkeypatch.setattr(audio,'has_native_workers',lambda:True)
    monkeypatch.setattr(audio,'release_idle_native_workers',lambda *a,**kw:prepared.append(runner.status.current_stage))
    assert runner.run(source).state=='done'
    assert prepared==['transcribe','translate','synthesize']
    before=list(prepared);assert runner.run(source).state=='done' and prepared==before
    assert runner.rerun(source,'mux').state=='done' and prepared==before


def test_native_cleanup_remains_exclusive_when_general_inference_limit_is_two():
    current=ResourceScheduler({'inference':2},memory_provider=lambda:MemorySnapshot(64,48,'test'))
    previous=current.acquire(job_id='other-live-stage',resource='inference',is_canceled=lambda:False)
    called=threading.Event();finished=threading.Event();errors=[]
    def run():
        try:
            lease=current.acquire(job_id='native-next',resource='inference',is_canceled=lambda:False,
                before_memory_admission=called.set)
            lease.release();finished.set()
        except BaseException as error:errors.append(error)
    thread=threading.Thread(target=run);thread.start()
    try:
        assert wait_for(lambda:current.snapshot()['resources']['inference']['waiting']==1)
        assert not called.is_set()
        previous.release();assert finished.wait(2)
    finally:previous.release();thread.join(3)
    assert not errors


def test_failed_native_exit_retains_registry_ownership(monkeypatch):
    def fail():raise RuntimeError('synthetic exit failure')
    worker=SimpleNamespace(idle=lambda:True,close=fail)
    monkeypatch.setattr(audio,'_WORKERS',{'old':worker});monkeypatch.setattr(alignment,'_WORKERS',{})
    with pytest.raises(RuntimeError):audio.release_idle_native_workers()
    assert audio._WORKERS=={'old':worker}
    assert audio._CALL_LOCK.acquire(blocking=False);audio._CALL_LOCK.release()


def test_worker_registered_after_external_stage_queued_is_reclaimed_before_memory_wait():
    free=[6.];exists=[False];closed=[];current=scheduler(lambda:MemorySnapshot(16,free[0],'test'))
    first=current.acquire(job_id='native-stage-not-yet-posted',resource='inference',is_canceled=lambda:False)
    done=threading.Event();errors=[]
    def cleanup():closed.append(1);exists[0]=False;free[0]=14.
    def external():
        try:
            lease=current.acquire(job_id='queued-external',resource='inference',is_canceled=lambda:False,
                memory_gb=6.,before_memory_admission=cleanup,memory_preparation_needed=lambda:exists[0])
            lease.release();done.set()
        except BaseException as error:errors.append(error)
    thread=threading.Thread(target=external);thread.start()
    try:
        assert wait_for(lambda:current.snapshot()['resources']['inference']['waiting']==1)
        assert not closed
        exists[0]=True  # native worker appears only after external acquire() queued
        first.release();assert done.wait(2)
    finally:first.release();thread.join(3)
    assert closed==[1] and not errors


def test_no_native_pool_predicate_preserves_parallel_http_slots():
    current=ResourceScheduler({'inference':2},memory_provider=lambda:MemorySnapshot(64,48,'test'));called=[]
    first=current.acquire(job_id='external-one',resource='inference',is_canceled=lambda:False)
    second=current.acquire(job_id='external-two',resource='inference',is_canceled=lambda:False,
        before_memory_admission=lambda:called.append(1),memory_preparation_needed=lambda:False)
    try:assert current.snapshot()['resources']['inference']['active']==2 and not called
    finally:first.release();second.release()


def test_smaller_reservation_waits_for_owned_cleanup_and_never_claims_large_model():
    from yt2zh.runtime import SmallerModelFits

    available = [6.]
    current = scheduler(lambda: MemorySnapshot(16, available[0], "test"))
    prepared = []
    def release_worker():
        prepared.append(True)
        available[0] = 11.  # 7 available after the 4 GiB reserve.
    with pytest.raises(SmallerModelFits):
        current.acquire(job_id="align", resource="inference", is_canceled=lambda: False,
                        memory_gb=8., alternative_memory_gb=6., model_bindings=[binding()],
                        before_memory_admission=release_worker)
    assert prepared == [True] and current._provider_active == {}
    assert current.snapshot()["residency"]["recent_models"] == []
    assert current.snapshot()["memory"]["reserved_active_gb"] == 0.
    with current.acquire(job_id="align", resource="inference", is_canceled=lambda: False,
                         memory_gb=6., model_bindings=[binding()]):
        assert current.snapshot()["memory"]["reserved_active_gb"] == 6.
    available[0] = 14.
    with current.acquire(job_id="align", resource="inference", is_canceled=lambda: False,
                         memory_gb=8., alternative_memory_gb=6.):
        assert current.snapshot()["memory"]["reserved_active_gb"] == 8.
