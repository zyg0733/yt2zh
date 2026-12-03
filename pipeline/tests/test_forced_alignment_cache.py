"""Immutable known-text response objects; no actual model or network calls."""
from array import array
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from yt2zh import forced_alignment as alignment, wavutil
from yt2zh.alignment_contracts import AlignmentEvidenceError, AlignmentResult
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.providers import AlignmentBinding
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest
from yt2zh.schemas import JobOptions, Word
from test_forced_alignment_backend import loopback


class RecordedAligner:
    model = "known-aligner"
    protocol = "mlx_audio"
    language_policy_version = 1

    def __init__(self, journal):
        self.journal, self.calls, self.hook, self.failure = journal, [], None, None

    def align(self, audio, text, language):
        # Fresh temp names deliberately change wire keys. The cache operation
        # identity, not these transport details, must prevent a repeated POST.
        event = {"role": "alignment", "request_key": digest([audio.name,text,language]),
                 "input_hash": digest([audio.read_bytes().hex(),text,language]), "config_hash": digest(self.model)}
        attempt = self.journal({"phase":"prepared", **event})
        self.journal({"phase":"sent", "attempt_id":attempt, **event})
        self.calls.append((audio.read_bytes(), text, language))
        if self.failure == "unknown":
            self.journal({"phase":"unknown", "attempt_id":attempt, **event})
            error=StageError("NETWORK_FAILED", "synthetic lost response");error.execution_state="unknown"
            raise error
        self.journal({"phase":"received", "attempt_id":attempt, **event})
        words=(Word(start=.1,end=wavutil.wav_duration(audio)-.1,text=text),)
        raw={"words":[word.model_dump() for word in words],"provider_observation":"original"}
        if self.hook: self.hook(audio)
        if self.failure == "invalid":
            raise AlignmentEvidenceError("synthetic_bad_words",raw_response=raw)
        return AlignmentResult(words,raw)


def context(tmp_path):
    options=JobOptions()
    options.services.alignment=AlignmentBinding(provider_id=options.services.roles["asr"].provider_id,
                                                model_id="known-aligner")
    journal=RequestJournal(tmp_path);backend=RecordedAligner(journal)
    canceled={"value":False}
    ctx=SimpleNamespace(job_dir=tmp_path,options=options,backends=SimpleNamespace(aligner=backend),
                        requests=journal,is_canceled=lambda:canceled["value"],emit=lambda value:None)
    audio=tmp_path/"source.wav";wavutil.write_wav(audio,wavutil.sine(1))
    return ctx,audio,backend,canceled


def align(ctx,audio,*,text="Hello.",language="en",stage="mux"):
    return alignment.align_known_text_result(ctx,audio,text,language,stage=stage)


def object_path(ctx,key):
    return ctx.job_dir/alignment.OBJECTS/("align_"+key+".json")


def test_complete_raw_and_words_are_immutable_and_other_paths_stages_hit_without_post(tmp_path):
    ctx,audio,backend,_=context(tmp_path)
    first=align(ctx,audio);path=object_path(ctx,first.key);before=path.read_bytes()
    other=tmp_path/"other-name.wav"
    # Legitimate non-audio RIFF metadata must not invalidate the identical PCM.
    data=bytearray(audio.read_bytes()+b"JUNK\x04\x00\x00\x00info")
    data[4:8]=(len(data)-8).to_bytes(4,"little");other.write_bytes(data)
    ctx.revision="unrelated-revision";ctx.selected_cue=999
    second=align(ctx,other,stage="transcribe",language="English")
    assert not first.cache_hit and second.cache_hit and len(backend.calls)==1 and first.key==second.key
    assert first.words==second.words and path.read_bytes()==before
    value=json.loads(before);assert value["raw_response"]["provider_observation"]=="original"
    assert value["words"]==value["raw_response"]["words"]
    assert not list(path.parent.glob(".alignment-*"))
    assert path.stat().st_mode&0o777==0o600 and path.parent.stat().st_mode&0o777==0o700


def test_only_changed_pcm_or_known_text_produces_new_request(tmp_path):
    ctx,audio,backend,_=context(tmp_path)
    first=align(ctx,audio)
    second=align(ctx,audio,text="Another exact text.")
    wavutil.write_wav(audio,wavutil.sine(1,freq=330))
    third=align(ctx,audio)
    assert len({first.key,second.key,third.key})==3 and len(backend.calls)==3
    assert len(list((tmp_path/alignment.OBJECTS).glob("align_*.json")))==3


def test_language_aliases_share_wire_generation_but_another_language_does_not(tmp_path):
    ctx,audio,backend,_=context(tmp_path)
    first=align(ctx,audio,language="en")
    assert align(ctx,audio,language="english").key==first.key
    assert align(ctx,audio,language="zh").key!=first.key
    assert [call[2] for call in backend.calls]==["English","Chinese"]


@pytest.mark.parametrize("state",["received","completed"])
def test_received_or_completed_without_object_cannot_resend_even_from_other_stage(tmp_path,state):
    ctx,audio,backend,_=context(tmp_path)
    first=align(ctx,audio)
    if state=="completed":backend.journal.mark_stage_completed("mux")
    object_path(ctx,first.key).unlink()
    for path in (tmp_path/alignment.OBJECTS).glob("response_*.json"):path.unlink()
    with pytest.raises(RequestReplayBlocked):align(ctx,audio,stage="transcribe")
    assert len(backend.calls)==1


def test_unknown_stops_new_inputs_and_cache_hits_without_new_post(tmp_path):
    ctx,audio,backend,_=context(tmp_path)
    align(ctx,audio);backend.failure="unknown"
    with pytest.raises(RequestReplayBlocked):align(ctx,audio,text="A new input.")
    for text in ("Hello.","Different input."):
        with pytest.raises(RequestReplayBlocked):align(ctx,audio,text=text,stage="transcribe")
    assert len(backend.calls)==2


def test_cancel_after_received_keeps_raw_and_blocks_ordinary_resume(tmp_path):
    ctx,audio,backend,canceled=context(tmp_path)
    backend.hook=lambda audio:canceled.update(value=True)
    with pytest.raises(JobCanceledError):align(ctx,audio)
    assert len(list((tmp_path/alignment.OBJECTS).glob("response_*.json")))==1
    assert not list((tmp_path/alignment.OBJECTS).glob("align_*.json"))
    canceled["value"]=False
    with pytest.raises(RequestReplayBlocked):align(ctx,audio)
    assert len(backend.calls)==1


def test_invalid_service_words_retain_original_response_and_are_not_reposted(tmp_path):
    ctx,audio,backend,_=context(tmp_path);backend.failure="invalid"
    with pytest.raises(AlignmentEvidenceError) as failure:align(ctx,audio,stage="transcribe")
    assert failure.value.stage=="transcribe"
    raw=json.loads(next((tmp_path/alignment.OBJECTS).glob("response_*.json")).read_text())
    assert raw["status"]=="received_invalid_response" and raw["raw_response"]["provider_observation"]=="original"
    with pytest.raises(RequestReplayBlocked):align(ctx,audio)
    assert len(backend.calls)==1


@pytest.mark.parametrize("corruption",["json","digest","wrong_words","bool_time","symlink","hardlink"])
def test_bad_existing_object_never_triggers_new_request(tmp_path,corruption):
    ctx,audio,backend,_=context(tmp_path);first=align(ctx,audio);path=object_path(ctx,first.key)
    if corruption=="json":path.write_text("{")
    elif corruption in {"digest","wrong_words","bool_time"}:
        value=json.loads(path.read_text())
        if corruption=="digest":value["raw_sha256"]="0"*64
        else:
            value["words"][0]["text" if corruption=="wrong_words" else "start"]="wrong" if corruption=="wrong_words" else False
            value["payload_sha256"]=digest({"words":value["words"],"raw_response":value["raw_response"]})
        path.write_text(json.dumps(value))
    else:
        saved=tmp_path/"object-copy.json";saved.write_bytes(path.read_bytes());path.unlink()
        if corruption=="symlink":path.symlink_to(saved)
        else:__import__("os").link(saved,path)
    with pytest.raises(StageError):align(ctx,audio)
    assert len(backend.calls)==1


@pytest.mark.parametrize("change",["input","model","protocol","endpoint"])
def test_inflight_audio_or_configuration_change_preserves_raw_and_refuses_object(tmp_path,change):
    ctx,audio,backend,_=context(tmp_path)
    def mutate(snapshot):
        if change=="input":wavutil.write_wav(audio,wavutil.sine(1,freq=330))
        elif change=="model":backend.model="another"
        elif change=="protocol":backend.protocol="omlx_known_text"
        else:ctx.options.services.providers[0].base_url="http://localhost:8123/v1"
    backend.hook=mutate
    with pytest.raises(StageError):align(ctx,audio)
    assert len(backend.calls)==1
    assert len(list((tmp_path/alignment.OBJECTS).glob("response_*.json")))==1
    assert not list((tmp_path/alignment.OBJECTS).glob("align_*.json"))


@pytest.mark.parametrize("replacement",["directory","symlink"])
def test_directory_replacement_never_writes_or_unlinks_new_foreign_directory(tmp_path,replacement):
    ctx,audio,backend,_=context(tmp_path)
    folder=tmp_path/alignment.OBJECTS;old=tmp_path/"old-owned-alignment"
    def replace(snapshot):
        folder.rename(old)
        if replacement=="symlink":
            outside=tmp_path/"foreign";outside.mkdir();folder.symlink_to(outside,target_is_directory=True)
        else:folder.mkdir()
        (folder/snapshot.name).write_text("foreign-marker")
    backend.hook=replace
    with pytest.raises(StageError):align(ctx,audio)
    assert len(backend.calls)==1 and [p.read_text() for p in folder.iterdir()]==["foreign-marker"]
    assert list(old.glob("response_*.json")) and not list(old.glob("align_*.json"))
    assert not list(old.glob(".alignment-audio-*"))


@pytest.mark.parametrize("bad",["empty","truncated","symlink","hardlink"])
def test_bad_input_is_rejected_before_backend_call(tmp_path,bad):
    ctx,audio,backend,_=context(tmp_path)
    if bad=="empty":wavutil.write_wav(audio,array("h"))
    elif bad=="truncated":audio.write_bytes(audio.read_bytes()[:-3])
    else:
        saved=tmp_path/"saved.wav";audio.rename(saved)
        if bad=="symlink":audio.symlink_to(saved)
        else:__import__("os").link(saved,audio)
    with pytest.raises(StageError):align(ctx,audio)
    assert not backend.calls


def test_invalid_known_text_or_language_is_not_sent(tmp_path):
    ctx,audio,backend,_=context(tmp_path)
    for text,language in [("", "en"),("Hello", "auto"),("\0Hello", "en")]:
        with pytest.raises(StageError):align(ctx,audio,text=text,language=language)
    assert not backend.calls


def test_key_reference_display_name_and_timeouts_do_not_invalidate_generation(tmp_path):
    ctx,audio,backend,_=context(tmp_path);first=align(ctx,audio)
    profile=ctx.options.services.alignment_profile()
    profile.credential_env="SYNTHETIC_ROTATED_ALIGNMENT_KEY";profile.name="Changed display"
    profile.timeout=123;profile.audio_timeout=321;profile.max_upload_bytes=9999999
    assert align(ctx,audio).key==first.key and len(backend.calls)==1


def test_publication_failure_after_received_keeps_raw_and_never_resends(tmp_path,monkeypatch):
    ctx,audio,backend,_=context(tmp_path);publish=alignment._Folder.publish
    def fail_object(self,name,value,**kwargs):
        if name.startswith("align_"):raise OSError("synthetic fsync/publication failure")
        return publish(self,name,value,**kwargs)
    monkeypatch.setattr(alignment._Folder,"publish",fail_object)
    with pytest.raises(StageError):align(ctx,audio)
    assert list((tmp_path/alignment.OBJECTS).glob("response_*.json"))
    with pytest.raises(RequestReplayBlocked):align(ctx,audio)
    assert len(backend.calls)==1


def test_cancel_after_committed_object_resumes_from_valid_object_without_post(tmp_path,monkeypatch):
    ctx,audio,backend,canceled=context(tmp_path);publish=alignment._Folder.publish
    def cancel_after_object(self,name,value,**kwargs):
        result=publish(self,name,value,**kwargs)
        if name.startswith("align_"):canceled["value"]=True
        return result
    monkeypatch.setattr(alignment._Folder,"publish",cancel_after_object)
    with pytest.raises(JobCanceledError):align(ctx,audio)
    assert list((tmp_path/alignment.OBJECTS).glob("align_*.json"))
    canceled["value"]=False
    assert align(ctx,audio).cache_hit and len(backend.calls)==1


def test_cache_hit_rechecks_configuration_before_returning_words(tmp_path,monkeypatch):
    ctx,audio,backend,_=context(tmp_path);align(ctx,audio);read=alignment._Folder.read
    def changed(self,name):
        result=read(self,name);backend.model="new-actual-model";return result
    monkeypatch.setattr(alignment._Folder,"read",changed)
    with pytest.raises(StageError) as failure:align(ctx,audio)
    assert failure.value.code=="ALIGNMENT_CONFIGURATION_CHANGED" and len(backend.calls)==1


def test_invalid_received_response_only_reexecutes_after_explicit_journal_authorization(tmp_path):
    ctx,audio,backend,_=context(tmp_path);backend.failure="invalid"
    with pytest.raises(AlignmentEvidenceError):align(ctx,audio)
    backend.failure=None
    with pytest.raises(RequestReplayBlocked):align(ctx,audio)
    ctx.requests.authorize_reexecution("mux")
    result=align(ctx,audio)
    assert not result.cache_hit and len(backend.calls)==2
    assert len(list((tmp_path/alignment.OBJECTS).glob("response_*.json")))==2
    assert align(ctx,audio).cache_hit and len(backend.calls)==2


def test_absolute_audio_limit_rejects_sparse_huge_input_without_loading_or_uploading(tmp_path):
    ctx,audio,backend,_=context(tmp_path)
    with audio.open("r+b") as stream:stream.truncate(alignment.MAX_PCM_BYTES+1)
    with pytest.raises(StageError):align(ctx,audio)
    assert not backend.calls and not (tmp_path/alignment.OBJECTS).exists()


def wire_context(loopback):
    backend,audio,requests,response,job=loopback
    ctx,_,_,_=context(job)
    ctx.options.services.alignment.model_id=backend.model
    ctx.options.services.alignment_profile().base_url=backend.client.base_url
    ctx.backends.aligner=backend
    return ctx,audio,requests,backend


@pytest.mark.parametrize("missing",["observer","role","job"])
def test_real_loopback_adapter_cannot_post_without_current_task_alignment_journal(loopback,missing):
    ctx,audio,requests,backend=wire_context(loopback)
    if missing=="role":
        backend.client.set_request_observer(ctx.requests);backend.client.request_role="asr"
    elif missing=="job":
        other=ctx.job_dir/"other";other.mkdir();backend.client.set_request_observer(RequestJournal(other))
    with pytest.raises(StageError) as failure:align(ctx,audio,text="Hello")
    assert failure.value.code=="REQUEST_STATE_INVALID" and requests==[]


def test_actual_loopback_helper_commits_received_words_and_cache_hit_sends_zero_posts(loopback):
    ctx,audio,requests,backend=wire_context(loopback)
    backend.client.set_request_observer(ctx.requests)
    first=align(ctx,audio,text="Hello");second=align(ctx,audio,text="Hello")
    assert not first.cache_hit and second.cache_hit and len(requests)==1
    assert requests[0]["fields"]["text"]==b"Hello" and requests[0]["fields"]["language"]==b"English"
    rows=RequestJournal(ctx.job_dir)._read()["attempts"]
    assert len(rows)==1 and rows[0]["role"]=="alignment" and rows[0]["stage"]=="mux" and rows[0]["state"]=="received"


def bound_stamp(path):
    info=path.stat()
    return info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns


def test_caller_audio_binding_rejects_replaced_same_pcm_before_even_a_valid_cache_hit(tmp_path):
    ctx,audio,backend,_=context(tmp_path);first=align(ctx,audio)
    expected=bound_stamp(audio);data=audio.read_bytes();audio.rename(tmp_path/"old-source.wav");audio.write_bytes(data)
    with pytest.raises(StageError) as failure:
        alignment.align_known_text_result(ctx,audio,"Hello.","en",stage="mux",expected_audio_stamp=expected)
    assert failure.value.code=="ALIGNMENT_CONFIGURATION_CHANGED" and len(backend.calls)==1
    assert object_path(ctx,first.key).exists()


@pytest.mark.parametrize("phase",["before_helper","after_pcm"])
def test_caller_job_binding_rejects_real_directory_replacement_before_cache_creation_or_post(tmp_path,monkeypatch,phase):
    job=tmp_path/"job";job.mkdir();ctx,audio,backend,_=context(job)
    expected_audio=bound_stamp(audio);expected_job=bound_stamp(job)[:2]
    old=tmp_path/"old-job"
    def replace():
        job.rename(old);job.mkdir();wavutil.write_wav(job/"source.wav",wavutil.sine(1,freq=660))
    if phase=="before_helper":replace()
    else:
        read_pcm=alignment._pcm
        def replace_after_read(*args):
            result=read_pcm(*args);replace();return result
        monkeypatch.setattr(alignment,"_pcm",replace_after_read)
    with pytest.raises(StageError) as failure:
        alignment.align_known_text_result(ctx,audio,"Hello.","en",stage="mux",
            expected_audio_stamp=expected_audio,expected_job_identity=expected_job)
    assert failure.value.code=="ALIGNMENT_CONFIGURATION_CHANGED" and not backend.calls
    assert not (job/alignment.OBJECTS).exists() and not (old/alignment.OBJECTS).exists()
    assert not (job/"request_attempts.json").exists()


def test_exact_caller_bindings_are_checks_not_generation_identity_or_extra_requests(tmp_path):
    ctx,audio,backend,_=context(tmp_path)
    kwargs=dict(stage="mux",expected_audio_stamp=bound_stamp(audio),expected_job_identity=bound_stamp(tmp_path)[:2])
    first=alignment.align_known_text_result(ctx,audio,"Hello.","en",**kwargs)
    assert alignment.align_known_text(ctx,audio,"Hello.","en",**kwargs)==list(first.words)
    assert align(ctx,audio).key==first.key and len(backend.calls)==1
