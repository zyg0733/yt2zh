"""Explicit S4 commits reuse shared operation/CAS/backup/unknown protections."""
from __future__ import annotations

from pathlib import Path
import json

import pytest

from yt2zh import reference_processing, reference_settings, review
from yt2zh.generation_identity import generation_fingerprint
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest, request_scope
from yt2zh.storage import StorageError
from yt2zh.schemas import JobOptions
from test_reference_processing_interfaces import RECIPE
from test_reference_settings import task, selected, tree


def preview(task):
    manager,runner,_=task
    arguments={**selected(task),"recipe":RECIPE}
    candidate=manager.preview_reference_processing(runner.job_id,**arguments)
    return arguments,candidate


def save(task):
    manager,runner,_=task
    arguments,candidate=preview(task)
    return manager.save_reference_processing(runner.job_id,**arguments,preview_token=candidate["token"])


def pending(runner,stage,state):
    journal=RequestJournal(runner.job_dir)
    key=digest([stage,state])
    with request_scope(runner,"reference-processing-test",stage):
        journal({"phase":"prepared","request_key":key,"role":"alignment" if stage=="align" else "tts",
                 "input_hash":digest("input"),"config_hash":digest("config")})
        journal({"phase":"sent","request_key":key})
        if state in ("unknown","received","completed"): journal({"phase":"unknown" if state=="unknown" else "received","request_key":key})
        if state=="completed": journal({"phase":"completed","request_key":key})
    return journal


def test_explicit_apply_and_undo_preserve_inputs_translation_and_original_exports(task,monkeypatch):
    manager,runner,source=task
    original=tree(runner.job_dir)
    stages=("transcribe","translate","synthesize","align","mux")
    before={stage:generation_fingerprint(runner.job_dir,stage,runner.options) for stage in stages}
    old_backends=runner.backends
    monkeypatch.setattr(manager,"backend_factory",lambda *a:pytest.fail("save constructed provider"))
    monkeypatch.setattr(manager,"start",lambda *a,**kw:pytest.fail("save started task"))
    result=save(task)
    assert runner.options.voice_ref_processing and result["processing"]
    assert runner.backends is old_backends and not manager.threads and not manager._pending_references
    for name,value in original.items():
        if name!="job.json": assert (runner.job_dir/name).read_bytes()==value
    assert list((runner.job_dir/".reference-history").glob("outputs-*/07_output.wav"))[0].read_bytes()==original["07_output.wav"]
    for stage in stages:
        now=generation_fingerprint(runner.job_dir,stage,runner.options)
        assert (now==before[stage]) == (stage in ("transcribe","translate"))
    processed=Path(result["voice_ref_path"])
    processed_bytes=processed.read_bytes()
    source.unlink()
    result=manager.undo_reference_processing(runner.job_id,expected_token=result["token"])
    assert result["processing"] is None and runner.options.voice_ref_processing is None
    assert Path(result["voice_ref_path"]).is_file() and Path(result["voice_ref_path"])!=processed
    assert processed.read_bytes()==processed_bytes
    assert runner.options.voice_ref_start_frame==0 and runner.options.voice_ref_end_frame==48000
    assert runner.options.voice_ref_text=="The chosen reference."
    for stage in ("transcribe","translate"):
        assert generation_fingerprint(runner.job_dir,stage,runner.options)==before[stage]
    for name in ("01_source.wav","03_transcript.json",review.TRANSLATION,"07_output.wav"):
        assert (runner.job_dir/name).read_bytes()==original[name]
    assert not manager.threads and not manager._pending_references


def test_processing_repeated_recipe_and_undo_noops_do_not_write(task):
    manager,runner,_=task
    arguments,candidate=preview(task)
    result=manager.save_reference_processing(runner.job_id,**arguments,preview_token=candidate["token"])
    arguments["expected_token"]=result["token"]
    repeated=manager.preview_reference_processing(runner.job_id,**arguments)
    before=tree(runner.job_dir)
    assert manager.save_reference_processing(runner.job_id,**arguments,preview_token=repeated["token"])==result
    assert tree(runner.job_dir)==before
    value=manager.undo_reference_processing(runner.job_id,expected_token=result["token"])
    before=tree(runner.job_dir)
    assert manager.undo_reference_processing(runner.job_id,expected_token=value["token"])==value
    assert tree(runner.job_dir)==before


def test_default_off_candidate_is_zero_write_noop(task):
    manager,runner,_=task
    arguments={**selected(task),"recipe":{"version":1,"normalize_peak":False,"trim_edges":False}}
    before=tree(runner.job_dir)
    candidate=manager.preview_reference_processing(runner.job_id,**arguments)
    assert candidate["changes_audio"] is False
    manager.save_reference_processing(runner.job_id,**arguments,preview_token=candidate["token"])
    assert tree(runner.job_dir)==before and runner.options.voice_ref_processing is None


@pytest.mark.parametrize("change",["preview_token","text","selection","recipe","settings"])
def test_stale_or_changed_candidate_cannot_commit(task,change):
    manager,runner,_=task
    arguments,candidate=preview(task)
    token=candidate["token"]
    if change=="preview_token":token="0"*64
    elif change=="text":arguments["text"]="Another corresponding text."
    elif change=="selection":arguments["end_frame"]-=1
    elif change=="recipe":arguments["recipe"]={**RECIPE,"trim_edges":True}
    else:
        runner.options.review_before_tts=True;runner._save()
    before=tree(runner.job_dir)
    with pytest.raises(review.ReviewError):
        manager.save_reference_processing(runner.job_id,**arguments,preview_token=token)
    assert tree(runner.job_dir)==before and not manager._pending_references


def test_lost_save_response_reconciliation_never_replays_commit_with_old_settings_token(task):
    manager,runner,_=task
    arguments,candidate=preview(task)
    manager.save_reference_processing(runner.job_id,**arguments,preview_token=candidate["token"])
    before=tree(runner.job_dir)
    with pytest.raises(review.ReviewError) as caught:
        manager.save_reference_processing(runner.job_id,**arguments,preview_token=candidate["token"])
    assert caught.value.code=="REFERENCE_CONFLICT"
    assert manager.get_reference_settings(runner.job_id)["processing"]
    assert tree(runner.job_dir)==before


@pytest.mark.parametrize("action",["save","undo"])
@pytest.mark.parametrize("stage",["synthesize","align","mux"])
@pytest.mark.parametrize("state",["sent","unknown","received"])
def test_unresolved_requests_block_before_prepare_or_any_immutable_publish(task,monkeypatch,action,stage,state):
    manager,runner,_=task
    if action=="undo": save(task)
    arguments,candidate=preview(task)
    pending(runner,stage,state)
    before=tree(runner.job_dir)
    monkeypatch.setattr(reference_processing,"prepare_save" if action=="save" else "prepare_undo",
                        lambda *a,**kw:pytest.fail("unknown request reached preparation"))
    monkeypatch.setattr(RequestJournal,"authorize_reexecution",lambda *a,**kw:pytest.fail("reference authorized replay"))
    with pytest.raises(RequestReplayBlocked) as caught:
        if action=="save":manager.save_reference_processing(runner.job_id,**arguments,preview_token=candidate["token"])
        else:manager.undo_reference_processing(runner.job_id,expected_token=arguments["expected_token"])
    assert caught.value.stage==stage and tree(runner.job_dir)==before
    assert not manager._pending_references and not manager.threads


@pytest.mark.parametrize("action",["save","undo"])
@pytest.mark.parametrize("resolution",["completed","authorized"])
def test_resolved_requests_allow_explicit_commit_without_new_authorization(task,monkeypatch,action,resolution):
    manager,runner,_=task
    if action=="undo":save(task)
    arguments,candidate=preview(task)
    journal=pending(runner,"synthesize","completed" if resolution=="completed" else "unknown")
    if resolution=="authorized":journal.authorize_reexecution("synthesize")
    journal_bytes=(runner.job_dir/"request_attempts.json").read_bytes()
    monkeypatch.setattr(RequestJournal,"authorize_reexecution",lambda *a,**kw:pytest.fail("reference granted retry"))
    if action=="save":manager.save_reference_processing(runner.job_id,**arguments,preview_token=candidate["token"])
    else:manager.undo_reference_processing(runner.job_id,expected_token=arguments["expected_token"])
    assert (runner.job_dir/"request_attempts.json").read_bytes()==journal_bytes
    assert not manager.threads


@pytest.mark.parametrize("action",["save","undo"])
def test_playback_lease_blocks_processing_before_any_write(task,action):
    manager,runner,_=task
    if action=="undo":save(task)
    arguments,candidate=preview(task)
    lease=manager.acquire_read_lease(runner.job_id)
    before=tree(runner.job_dir)
    try:
        with pytest.raises(StorageError) as caught:
            if action=="save":manager.save_reference_processing(runner.job_id,**arguments,preview_token=candidate["token"])
            else:manager.undo_reference_processing(runner.job_id,expected_token=arguments["expected_token"])
        assert caught.value.code=="JOB_BUSY" and tree(runner.job_dir)==before
    finally:manager.release_read_lease(runner.job_id,lease["lease_id"])


@pytest.mark.parametrize("action",["save","undo","set"])
def test_persisted_options_must_equal_runner_options_even_with_fresh_token(task,monkeypatch,action):
    manager,runner,_=task
    if action=="undo":save(task)
    record=manager.repository.read(runner.job_id)
    record["options"]["review_before_tts"]=not runner.options.review_before_tts
    review.atomic_json(runner.job_dir/"job.json",record)
    arguments={**selected(task),"recipe":RECIPE}
    candidate=manager.preview_reference_processing(runner.job_id,**arguments)
    before=tree(runner.job_dir)
    with pytest.raises(review.ReviewError) as caught:
        if action=="save":manager.save_reference_processing(runner.job_id,**arguments,preview_token=candidate["token"])
        elif action=="undo":manager.undo_reference_processing(runner.job_id,expected_token=arguments["expected_token"])
        else:manager.replace_reference(runner.job_id,**{k:v for k,v in arguments.items() if k!="recipe"})
    assert caught.value.code=="REFERENCE_CONFLICT" and tree(runner.job_dir)==before


@pytest.mark.parametrize("action",["save","undo"])
@pytest.mark.parametrize("failure",["backup","save"])
def test_backup_or_configuration_failure_preserves_effective_config_and_old_outputs(task,monkeypatch,action,failure):
    manager,runner,_=task
    if action=="undo":save(task)
    arguments,candidate=preview(task)
    before=tree(runner.job_dir)
    old=runner.options.model_dump()
    def fail(*a,**kw):raise OSError("synthetic disk full")
    if failure=="backup":monkeypatch.setattr(reference_settings,"preserve_outputs",fail)
    else:monkeypatch.setattr(runner,"_save",fail)
    with pytest.raises(OSError):
        if action=="save":manager.save_reference_processing(runner.job_id,**arguments,preview_token=candidate["token"])
        else:manager.undo_reference_processing(runner.job_id,expected_token=arguments["expected_token"])
    assert runner.options.model_dump()==old
    for name,value in before.items():assert (runner.job_dir/name).read_bytes()==value
    assert not manager._pending_references


def test_token_rechecked_after_prepare_before_config_commit(task,monkeypatch):
    manager,runner,_=task
    arguments,candidate=preview(task)
    original=reference_processing.prepare_save
    def changed(*a,**kw):
        result=original(*a,**kw)
        runner.options.clone_voice=not runner.options.clone_voice
        runner._save()
        return result
    monkeypatch.setattr(reference_processing,"prepare_save",changed)
    with pytest.raises(review.ReviewError) as caught:
        manager.save_reference_processing(runner.job_id,**arguments,preview_token=candidate["token"])
    assert caught.value.code=="REFERENCE_CONFLICT"
    assert runner.options.voice_ref_processing is None and not manager._pending_references


@pytest.mark.parametrize("changed",["external-source","new-processed-object"])
def test_final_validation_after_output_backup_rejects_changed_candidate_without_config_commit(task,monkeypatch,changed):
    manager,runner,source=task
    arguments,candidate=preview(task)
    original=reference_settings.preserve_outputs
    old_options=runner.options.model_dump()
    job_bytes=(runner.job_dir/"job.json").read_bytes()
    output_bytes=(runner.job_dir/"07_output.wav").read_bytes()
    def preserve(folder):
        original(folder)
        if changed=="external-source":
            # Valid WAV with changed PCM: rejection must use the selection token.
            from yt2zh import wavutil
            wavutil.write_wav(source,wavutil.sine(10,freq=731))
        else:
            processed=folder/".reference-inputs"/(candidate["processed"]["wav_sha256"]+".wav")
            data=bytearray(processed.read_bytes());data[-1]^=1;processed.write_bytes(data)
    monkeypatch.setattr(reference_settings,"preserve_outputs",preserve)
    with pytest.raises(review.ReviewError) as caught:
        manager.save_reference_processing(runner.job_id,**arguments,preview_token=candidate["token"])
    assert caught.value.code==("REFERENCE_SELECTION_CHANGED" if changed=="external-source" else "REFERENCE_PROCESSING_INVALID")
    assert runner.options.model_dump()==old_options
    assert (runner.job_dir/"job.json").read_bytes()==job_bytes
    assert (runner.job_dir/"07_output.wav").read_bytes()==output_bytes
    assert not manager._pending_references


def test_ordinary_reference_replacement_clears_processing_even_for_same_active_pcm(task):
    manager,runner,_=task
    result=save(task)
    processed=Path(result["voice_ref_path"])
    before=processed.read_bytes()
    value=manager.replace_reference(runner.job_id,expected_token=result["token"],source=str(processed),
        start_frame=0,end_frame=result["voice_ref_end_frame"],text=result["voice_ref_text"],selection_token=result["voice_ref_token"])
    assert value["processing"] is None and runner.options.voice_ref_processing is None
    assert processed.read_bytes()==before and not manager.threads


def test_new_job_rejects_private_processing_pointer_before_backend_or_job_write(task,monkeypatch):
    manager,runner,source=task
    options=JobOptions(mock=True,voice_ref_path=str(source),voice_ref_start_frame=0,
                       voice_ref_end_frame=48000,voice_ref_token="a"*64,voice_ref_processing="b"*64)
    before=tree(manager.jobs_root)
    monkeypatch.setattr(manager,"backend_factory",lambda *a:pytest.fail("new private pointer constructed backend"))
    with pytest.raises(review.ReviewError) as caught:manager.create(str(source),options)
    assert caught.value.code=="REFERENCE_PROCESSING_INVALID"
    assert tree(manager.jobs_root)==before and len(manager.jobs)==1


@pytest.mark.parametrize("field,value",[("voice_ref_processing",None),("voice_ref_processing","a"*64),
    ("voice_ref_path","/synthetic/other.wav"),("voice_ref_text","changed"),("voice_ref_start_frame",1),
    ("voice_ref_end_frame",47999),("voice_ref_token","a"*64),("clone_voice",False)])
def test_generic_options_cannot_change_processing_pointer_or_bound_reference(task,monkeypatch,field,value):
    manager,runner,_=task
    save(task)
    options=runner.options.model_copy(deep=True,update={field:value})
    before=tree(runner.job_dir)
    monkeypatch.setattr(manager,"prepare",lambda *a:pytest.fail("private pointer change reached preparation"))
    monkeypatch.setattr(manager,"backend_factory",lambda *a:pytest.fail("private pointer change constructed backend"))
    with pytest.raises(review.ReviewError) as caught:manager.update_options(runner.job_id,options)
    assert caught.value.code=="REFERENCE_PROCESSING_INVALID" and tree(runner.job_dir)==before


def test_generic_options_cannot_enable_processing_pointer(task,monkeypatch):
    manager,runner,source=task
    options=runner.options.model_copy(deep=True,update={"voice_ref_processing":"a"*64,
        "voice_ref_path":str(source),"voice_ref_start_frame":0,"voice_ref_end_frame":48000,"voice_ref_token":"b"*64})
    before=tree(runner.job_dir)
    with pytest.raises(review.ReviewError) as caught:manager.update_options(runner.job_id,options)
    assert caught.value.code=="REFERENCE_PROCESSING_INVALID" and tree(runner.job_dir)==before


def test_generic_tts_service_change_preserves_processing_pointer_and_description(task,monkeypatch):
    manager,runner,_=task
    result=save(task)
    options=runner.options.model_copy(deep=True)
    options.services.roles["tts"].model_id="synthetic-next-tts"
    prepared=[]
    monkeypatch.setattr(manager,"prepare",lambda source,value:prepared.append(value) or value)
    monkeypatch.setattr(manager,"backend_factory",lambda value:runner.backends)
    manager.update_options(runner.job_id,options)
    assert prepared==[options] and runner.options.voice_ref_processing
    assert manager.get_reference_settings(runner.job_id)["processing"]==result["processing"]
    assert runner.options.services.roles["tts"].model_id=="synthetic-next-tts"


@pytest.mark.parametrize("state",["sent","unknown","received"])
def test_ordinary_reference_replacement_cannot_clear_processing_past_unresolved_mux(task,state):
    manager,runner,_=task
    save(task)
    arguments=selected(task)
    pending(runner,"mux",state)
    before=tree(runner.job_dir)
    with pytest.raises(RequestReplayBlocked):manager.replace_reference(runner.job_id,**arguments)
    assert runner.options.voice_ref_processing and tree(runner.job_dir)==before


@pytest.mark.parametrize("busy",["export","other-maintenance"])
def test_processing_pending_source_refuses_conflicting_replacement_or_maintenance(task,busy):
    manager,runner,source=task
    if busy=="other-maintenance":
        other=manager.create(str(source),JobOptions(mock=True))
        other.status.state="done";other._save()
        copied=other.job_dir/"01_source.wav";copied.write_bytes(source.read_bytes())
        arguments={**selected(task,copied),"recipe":RECIPE}
        candidate=manager.preview_reference_processing(runner.job_id,**arguments)
        manager._maintenance.add(other.job_id)
    else:
        arguments,candidate=preview(task)
        manager._export_destinations["synthetic"]=source.resolve()
    before=tree(manager.jobs_root)
    try:
        with pytest.raises(StorageError) as caught:
            manager.save_reference_processing(runner.job_id,**arguments,preview_token=candidate["token"])
        assert caught.value.code=="JOB_BUSY" and tree(manager.jobs_root)==before
        assert not manager._pending_references
    finally:
        manager._export_destinations.pop("synthetic",None)
        if busy=="other-maintenance":manager._maintenance.discard(other.job_id)


def test_pending_reference_protects_other_task_source_during_immutable_preparation(task,monkeypatch):
    manager,runner,source=task
    other=manager.create(str(source),JobOptions(mock=True))
    other.status.state="done";other._save()
    copied=other.job_dir/"01_source.wav";copied.write_bytes(source.read_bytes())
    arguments={**selected(task,copied),"recipe":RECIPE}
    candidate=manager.preview_reference_processing(runner.job_id,**arguments)
    original=reference_processing.prepare_save
    observed=[]
    def prepare(*a,**kw):
        assert manager._pending_references[runner.job_id]==copied.resolve()
        with pytest.raises(StorageError) as caught:manager.delete_record(other.job_id,keep_files=False)
        observed.append(caught.value.code)
        return original(*a,**kw)
    monkeypatch.setattr(reference_processing,"prepare_save",prepare)
    manager.save_reference_processing(runner.job_id,**arguments,preview_token=candidate["token"])
    assert observed==["STORAGE_SOURCE_IN_USE"] and copied.is_file()
    assert not manager._pending_references
