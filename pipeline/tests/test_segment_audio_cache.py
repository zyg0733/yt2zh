"""New-rule sentence cache and actual incremental synthesis; no model/network."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil

import pytest

from yt2zh import quality, wavutil, reference_audio
from yt2zh.backends.base import Backends
from yt2zh.backends.mock import MockTTSBackend, MockTranslateBackend
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.generation_identity import generation_fingerprint
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest, request_scope
from yt2zh.schemas import JobOptions, Segment, TranscriptArtifact, TranslationArtifact
from yt2zh.segment_audio_cache import AudioObjects, DIRECTORY, MANIFEST, synthesis_identity, reference_identity
from yt2zh.stages import synthesize


class CountingTTS(MockTTSBackend):
    def __init__(self):
        super().__init__(seconds_per_char=0.005, base_seconds=0.5)
        self.calls = []

    def synthesize(self, text, out_path, ref_audio, ref_text):
        self.calls.append(text)
        return super().synthesize(text, out_path, ref_audio, ref_text)


class ForbiddenASR:
    def transcribe(self, audio):
        pytest.fail("Main ASR is not part of sentence regeneration")

    def transcribe_reference(self, audio):
        pytest.fail("Explicit short reference must not be re-recognized")


def setup(ctx_factory, *, count=3, clone=False):
    options = JobOptions(mock=True, clone_voice=clone)
    tts = CountingTTS()
    ctx = ctx_factory(options=options, backends=Backends(
        asr=ForbiddenASR(), translator=MockTranslateBackend(), tts=tts))
    wavutil.write_wav(ctx.job_dir / "01_source.wav", wavutil.sine(8))
    segments = [Segment(id=i, start=(i-1)*0.04, end=i*0.04,
                        text=f"Source {i}", text_zh=f"译文第{i}句。") for i in range(1, count+1)]
    (ctx.job_dir / "03_transcript.json").write_text(TranscriptArtifact(segments=segments).model_dump_json())
    (ctx.job_dir / "04_translation.json").write_text(TranslationArtifact(segments=segments).model_dump_json())
    if clone:
        reference = ctx.job_dir / "selected.wav"
        wavutil.write_wav(reference, wavutil.sine(5))
        options.voice_ref_path = str(reference)
        options.voice_ref_text = "Complete explicit short reference text."
    return ctx, tts


def hashes(path):
    return {str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in path.rglob("*") if p.is_file()}


def revise_and_invalidate(ctx, ids):
    path = ctx.job_dir / "04_translation.json"
    data = json.loads(path.read_text())
    for row in data["segments"]:
        if row["id"] in ids:
            row["text_zh"] += "新版本。"
    path.write_text(json.dumps(data, ensure_ascii=False))
    shutil.rmtree(ctx.job_dir / "05_audio")
    for name in ("05_synthesis.json", "05_voice_ref.json", "05_ref.wav", MANIFEST):
        (ctx.job_dir / name).unlink(missing_ok=True)


@pytest.mark.parametrize("changed", [{93}, set(range(1,44))], ids=["one_of_147", "43_of_147"])
def test_real_stage_only_regenerates_changed_cues_after_new_baseline(ctx_factory, changed):
    ctx, tts = setup(ctx_factory, count=147)
    synthesize.run(ctx)
    assert len(tts.calls) == 147
    old_audio = hashes(ctx.job_dir / "05_audio")
    old_objects = hashes(ctx.job_dir / DIRECTORY)
    revise_and_invalidate(ctx, changed)
    synthesize.run(ctx)
    assert len(tts.calls) == 147 + len(changed)
    report = json.loads((ctx.job_dir / MANIFEST).read_text())
    assert report["generated"] == len(changed)
    assert report["cache_hits"] == 147-len(changed)
    new_audio = hashes(ctx.job_dir / "05_audio")
    for i in set(range(1,148))-changed:
        name = f"seg_{i:04d}.wav"
        assert new_audio[name] == old_audio[name]
    new_objects = hashes(ctx.job_dir / DIRECTORY)
    assert all(new_objects[name] == value for name,value in old_objects.items())
    assert all(x["tts_status"] == "generated" for x in report["segments"])


def test_unchanged_rerun_is_all_hits_without_new_requests(ctx_factory):
    ctx, tts = setup(ctx_factory)
    synthesize.run(ctx)
    before = hashes(ctx.job_dir / DIRECTORY)
    synthesize.run(ctx)
    assert len(tts.calls) == 3
    assert hashes(ctx.job_dir / DIRECTORY) == before
    assert json.loads((ctx.job_dir / MANIFEST).read_text())["cache_hits"] == 3


@pytest.mark.parametrize("change", ["model", "voice", "language", "temperature", "endpoint"])
def test_semantic_tts_config_changes_invalidate_every_cue(ctx_factory, change):
    ctx, tts = setup(ctx_factory)
    synthesize.run(ctx)
    role = ctx.options.services.roles["tts"]
    if change == "model": role.model_id += "-other"
    elif change == "voice": role.voice = "OtherVoice"
    elif change == "language": role.language = "Chinese"
    elif change == "temperature": role.temperature = 0.8
    else: ctx.options.services.profile("tts").base_url = "http://localhost:8123/v1"
    synthesize.run(ctx)
    assert len(tts.calls) == 6


def test_key_label_and_transport_changes_do_not_regenerate(ctx_factory, monkeypatch):
    ctx, tts = setup(ctx_factory)
    synthesize.run(ctx)
    profile = ctx.options.services.profile("tts")
    profile.name = "A renamed local service"
    profile.credential_env = "DIFFERENT_AUDIO_SECRET"
    profile.timeout = 100
    profile.audio_timeout = 150
    profile.concurrency = 3
    monkeypatch.setenv("DIFFERENT_AUDIO_SECRET", "synthetic-never-transmitted")
    synthesize.run(ctx)
    assert len(tts.calls) == 3
    assert "synthetic-never-transmitted" not in "".join(p.read_text() for p in (ctx.job_dir/DIRECTORY).glob("*.json"))


def test_reference_reuses_exact_processed_audio_and_text(ctx_factory):
    ctx, tts = setup(ctx_factory, clone=True)
    synthesize.run(ctx)
    original_ref = (ctx.job_dir / "05_ref.wav").read_bytes()
    old_objects = hashes(ctx.job_dir / DIRECTORY)
    revise_and_invalidate(ctx, {2})
    synthesize.run(ctx)
    assert len(tts.calls) == 4
    assert (ctx.job_dir / "05_ref.wav").read_bytes() == original_ref
    assert any("未重新识别" in x.get("message", "") for x in ctx_factory.events)
    assert all(hashes(ctx.job_dir/DIRECTORY)[k] == v for k,v in old_objects.items())


@pytest.mark.parametrize("change", ["audio", "text"])
def test_reference_content_change_invalidates_all_tts(ctx_factory, change):
    ctx, tts = setup(ctx_factory, clone=True)
    synthesize.run(ctx)
    if change == "audio":
        wavutil.write_wav(Path(ctx.options.voice_ref_path), wavutil.sine(5, freq=330))
    else: ctx.options.voice_ref_text += " Changed."
    synthesize.run(ctx)
    assert len(tts.calls) == 6


def test_explicit_range_changes_reference_identity_and_only_new_pcm_regenerates(ctx_factory):
    ctx, tts = setup(ctx_factory, clone=True)
    source = Path(ctx.options.voice_ref_path)
    wavutil.write_wav(source, wavutil.sine(5) + wavutil.sine(5, freq=550))
    ctx.options.voice_ref_start_frame, ctx.options.voice_ref_end_frame = 1, 64001
    first_identity = reference_identity(ctx)
    synthesize.run(ctx); first = (ctx.job_dir / "05_ref.wav").read_bytes()
    synthesize.run(ctx)
    assert len(tts.calls) == 3
    ctx.options.voice_ref_start_frame, ctx.options.voice_ref_end_frame = 80001, 144001
    assert reference_identity(ctx) != first_identity
    synthesize.run(ctx)
    assert len(tts.calls) == 6 and (ctx.job_dir / "05_ref.wav").read_bytes() != first
    ctx.options.voice_ref_start_frame, ctx.options.voice_ref_end_frame = 1, 64001
    synthesize.run(ctx)
    assert len(tts.calls) == 6 and (ctx.job_dir / "05_ref.wav").read_bytes() == first


def test_refreshed_preview_token_preserves_existing_semantic_cache(ctx_factory):
    ctx, tts = setup(ctx_factory, clone=True)
    source = Path(ctx.options.voice_ref_path)
    before = reference_identity(ctx)
    assert "selected_frame_range" not in before
    ctx.options.voice_ref_token = reference_audio.inspect_reference(str(source))["selection"]["token"]
    assert reference_identity(ctx) == before
    synthesize.run(ctx)
    source.write_bytes(source.read_bytes())
    refreshed = reference_audio.inspect_reference(str(source))["selection"]["token"]
    assert refreshed != ctx.options.voice_ref_token
    ctx.options.voice_ref_token = refreshed
    assert reference_identity(ctx) == before
    synthesize.run(ctx)
    assert len(tts.calls) == 3


def test_old_receipt_without_new_segment_key_is_never_promoted(ctx_factory):
    ctx, tts = setup(ctx_factory, count=1)
    audio = ctx.job_dir / "05_audio"; audio.mkdir()
    out = audio / "seg_0001.wav"
    wavutil.write_wav(out, wavutil.sine(0.5, freq=310))
    (ctx.job_dir / "05_voice_ref.json").write_text('{"ref_audio":null,"ref_text":null}')
    seg = Segment(id=1,start=0,end=1,text="Source 1",text_zh="译文第1句。",tts_status="generated")
    quality.cache_receipt(out, seg, seg.text_zh, generation_fingerprint(ctx.job_dir,"synthesize",ctx.options))
    synthesize.run(ctx)
    assert len(tts.calls) == 1
    assert json.loads((ctx.job_dir / MANIFEST).read_text())["generated"] == 1


@pytest.mark.parametrize("corrupt", ["wav", "receipt", "wav_symlink", "directory_symlink"])
def test_corrupt_object_fails_without_provider_or_overwrite(ctx_factory, tmp_path, corrupt):
    ctx, tts = setup(ctx_factory, count=1)
    synthesize.run(ctx)
    objects = ctx.job_dir / DIRECTORY
    wav = next(objects.glob("tts_*.wav"))
    receipt = next(objects.glob("tts_*.json"))
    if corrupt == "wav": wav.write_bytes(b"broken")
    elif corrupt == "receipt":
        data=json.loads(receipt.read_text());data["audio_sha256"]="0"*64;receipt.write_text(json.dumps(data))
    elif corrupt == "wav_symlink":
        external=tmp_path/"external.wav";external.write_bytes(wav.read_bytes());wav.unlink();wav.symlink_to(external)
    else:
        moved=tmp_path/"objects-external";objects.rename(moved);objects.symlink_to(moved,target_is_directory=True)
    before = hashes(ctx.job_dir / "05_audio")
    with pytest.raises(StageError): synthesize.run(ctx)
    assert len(tts.calls) == 1 and hashes(ctx.job_dir / "05_audio") == before


def test_unknown_request_cannot_be_marked_complete_by_cache_hit(ctx_factory):
    ctx, tts = setup(ctx_factory, count=1)
    synthesize.run(ctx)
    journal=RequestJournal(ctx.job_dir)
    event={"request_key":digest("request"),"role":"tts","input_hash":digest("input"),"config_hash":digest("config")}
    with request_scope(ctx,"segment:1","synthesize"):
        aid=journal({**event,"phase":"prepared"})
        journal({**event,"phase":"sent","attempt_id":aid})
        journal({**event,"phase":"unknown","attempt_id":aid})
    ledger=(ctx.job_dir/"request_attempts.json").read_bytes()
    with pytest.raises(RequestReplayBlocked): synthesize.run(ctx)
    assert len(tts.calls) == 1
    assert (ctx.job_dir/"request_attempts.json").read_bytes() == ledger


def test_unsent_prepared_record_is_not_relabelled_completed_by_cache_hit(ctx_factory):
    ctx,tts=setup(ctx_factory,count=1)
    synthesize.run(ctx)
    journal=RequestJournal(ctx.job_dir)
    with request_scope(ctx,"segment:1","synthesize"):
        journal({"request_key":digest("unsent"),"role":"tts","input_hash":digest("input"),
                 "config_hash":digest("config"),"phase":"prepared"})
    before=(ctx.job_dir/"request_attempts.json").read_bytes()
    synthesize.run(ctx)
    assert len(tts.calls)==1
    assert (ctx.job_dir/"request_attempts.json").read_bytes()==before


def test_canceled_object_publication_recovers_only_after_explicit_new_execution(ctx_factory, monkeypatch):
    ctx, tts = setup(ctx_factory, count=1)
    original_tts = tts.synthesize
    def varied_audio(text, out_path, ref_audio, ref_text):
        original_tts(text, out_path, ref_audio, ref_text)
        wavutil.write_wav(out_path, wavutil.sine(.5, freq=220 + 50 * len(tts.calls)))
    monkeypatch.setattr(tts, "synthesize", varied_audio)
    original_publish = AudioObjects._immutable_file
    def stop_after_audio(self, *args, **kwargs):
        original_publish(self, *args, **kwargs)
        raise JobCanceledError()
    monkeypatch.setattr(AudioObjects, "_immutable_file", stop_after_audio)
    with pytest.raises(JobCanceledError): synthesize.run(ctx)
    objects = AudioObjects(ctx.job_dir)
    identity = synthesis_identity(ctx, "译文第1句。", None, None)
    _, audio, receipt = objects.paths("tts", identity)
    old = audio.read_bytes()
    assert not receipt.exists() and objects.load("tts", identity) is None
    journal = RequestJournal(ctx.job_dir)
    with request_scope(ctx, "segment:1", "synthesize"):
        event = {"request_key":digest("partial"), "role":"tts", "input_hash":digest("input"),
                 "config_hash":digest("config")}
        attempt = journal({**event, "phase":"prepared"})
        journal({**event, "phase":"sent", "attempt_id":attempt})
        journal({**event, "phase":"unknown", "attempt_id":attempt})
    ledger = (ctx.job_dir/"request_attempts.json").read_bytes()
    monkeypatch.setattr(AudioObjects, "_immutable_file", original_publish)
    with pytest.raises(RequestReplayBlocked): synthesize.run(ctx)
    assert len(tts.calls) == 1 and audio.read_bytes() == old
    assert (ctx.job_dir/"request_attempts.json").read_bytes() == ledger
    journal.authorize_reexecution("synthesize", attempt)
    authorized_ledger = (ctx.job_dir/"request_attempts.json").read_bytes()
    synthesize.run(ctx)
    assert len(tts.calls) == 2 and audio.read_bytes() != old
    assert [path.read_bytes() for path in objects.path.glob("orphan_*_" + audio.name)] == [old]
    assert objects.load("tts", identity) is not None
    assert (ctx.job_dir/"request_attempts.json").read_bytes() == authorized_ledger


@pytest.mark.parametrize("partial", ["audio", "receipt"])
def test_new_valid_pcm_preserves_half_pair_before_publishing_replacement(tmp_path, partial):
    objects = AudioObjects(tmp_path)
    objects.path.mkdir()
    identity = {"test":"explicit-new-valid-result"}
    _, audio, receipt = objects.paths("tts", identity)
    path = audio if partial == "audio" else receipt
    old = b"incomplete old PCM" if partial == "audio" else b'{"interrupted receipt'
    path.write_bytes(old)
    source = tmp_path/"new.wav"; wavutil.write_wav(source, wavutil.sine(.5))
    result = objects.store("tts", identity, source, {"tts_status":"generated", "quality_flags":[]})
    assert audio.read_bytes() == source.read_bytes() and result["audio_sha256"]
    assert [p.read_bytes() for p in objects.path.glob("orphan_*_" + path.name)] == [old]
    assert objects.load("tts", identity) is not None


@pytest.mark.parametrize("invalid", ["pcm", "silent", "metadata", "receipt_size", "canceled"])
def test_invalid_or_canceled_new_result_does_not_move_partial_object(tmp_path, invalid):
    objects = AudioObjects(tmp_path); objects.path.mkdir()
    identity = {"test":"new-result"}
    if invalid == "receipt_size": identity["oversized"] = "x" * (128*1024)
    _, audio, receipt = objects.paths("tts", identity)
    audio.write_bytes(b"original partial must remain")
    source = tmp_path/"new.wav"
    wavutil.write_wav(source, wavutil.silence(.5) if invalid == "silent" else wavutil.sine(.5))
    if invalid == "pcm": source.write_bytes(b"not PCM")
    metadata = {"tts_status":"silence_fallback" if invalid == "metadata" else "generated",
                "quality_flags":[]}
    before = hashes(objects.path)
    with pytest.raises((StageError, JobCanceledError, ValueError, EOFError)):
        objects.store("tts", identity, source, metadata, lambda: invalid == "canceled")
    assert hashes(objects.path) == before and not receipt.exists()


@pytest.mark.parametrize("partial", ["audio", "receipt"])
def test_partial_link_is_never_quarantined_or_replaced(tmp_path, partial):
    objects = AudioObjects(tmp_path); objects.path.mkdir()
    identity = {"test":"unsafe-link"}
    _, audio, receipt = objects.paths("tts", identity)
    external = tmp_path/"outside"; external.write_bytes(b"keep external unchanged")
    path = audio if partial == "audio" else receipt
    path.symlink_to(external)
    source = tmp_path/"new.wav"; wavutil.write_wav(source, wavutil.sine(.5))
    with pytest.raises(StageError):
        objects.store("tts", identity, source, {"tts_status":"generated", "quality_flags":[]})
    assert path.is_symlink() and external.read_bytes() == b"keep external unchanged"
    assert not list(objects.path.glob("orphan_*"))


def test_failed_new_audio_does_not_destroy_existing_output(ctx_factory):
    ctx, _ = setup(ctx_factory,count=1)
    class Broken:
        def synthesize(self,text,out_path,ref_audio,ref_text):
            out_path.write_bytes(b"bad audio")
            raise ValueError("definite local failure")
    ctx.backends.tts=Broken()
    folder=ctx.job_dir/"05_audio";folder.mkdir()
    out=folder/"seg_0001.wav";wavutil.write_wav(out,wavutil.sine(1))
    before=out.read_bytes()
    with pytest.raises(StageError): synthesize.synthesize_segment(ctx,Segment(id=1,start=0,end=1,text="x",text_zh="新译文"),out,None,None)
    assert out.read_bytes() == before
    assert not list(folder.glob(".tts-new-*"))


def test_cancel_during_new_audio_does_not_destroy_existing_output(ctx_factory):
    ctx, _ = setup(ctx_factory,count=1)
    canceled=[False]
    ctx.is_canceled=lambda:canceled[0]
    class Canceled:
        def synthesize(self,text,out_path,ref_audio,ref_text):
            wavutil.write_wav(out_path,wavutil.sine(.5));canceled[0]=True
    ctx.backends.tts=Canceled()
    folder=ctx.job_dir/"05_audio";folder.mkdir()
    out=folder/"seg_0001.wav";wavutil.write_wav(out,wavutil.sine(1))
    before=out.read_bytes()
    with pytest.raises(JobCanceledError): synthesize.synthesize_segment(ctx,Segment(id=1,start=0,end=1,text="x",text_zh="新译文"),out,None,None)
    assert out.read_bytes() == before


def test_unverified_silent_placeholder_never_becomes_object(ctx_factory):
    ctx, _ = setup(ctx_factory,count=1)
    class Silent:
        def synthesize(self,text,out_path,ref_audio,ref_text):wavutil.write_wav(out_path,wavutil.silence(.5))
    ctx.backends.tts=Silent()
    synthesize.run(ctx)
    if (ctx.job_dir/DIRECTORY).exists():
        assert not list((ctx.job_dir/DIRECTORY).glob("tts_*.json"))
    assert "TTS_SILENT_AUDIO" in json.loads((ctx.job_dir/"05_synthesis.json").read_text())["segments"][0]["quality_flags"]


@pytest.mark.parametrize("change", ["reference", "backend_parameter", "nested_parameter"])
def test_mid_request_input_change_never_publishes_wrong_identity(ctx_factory, change):
    ctx, tts = setup(ctx_factory, count=2, clone=True)
    if change == "nested_parameter":tts.parameters={"temperature":0.1}
    original = tts.synthesize
    def mutate(text, out_path, ref_audio, ref_text):
        result=original(text,out_path,ref_audio,ref_text)
        if change == "reference":
            wavutil.write_wav(ref_audio,wavutil.sine(5,freq=440))
        elif change == "backend_parameter":tts.temperature=0.8
        else:tts.parameters["temperature"]=0.8
        return result
    tts.synthesize=mutate
    with pytest.raises(StageError): synthesize.run(ctx)
    assert len(tts.calls) == 1
    assert not list((ctx.job_dir/DIRECTORY).glob("tts_*.json"))
    assert not (ctx.job_dir/MANIFEST).exists()
    assert not (ctx.job_dir/"05_synthesis.json").exists()


def test_source_change_during_reference_preparation_is_not_cached(ctx_factory, monkeypatch):
    ctx, tts = setup(ctx_factory, clone=True)
    original=synthesize._extract_clone_reference
    def mutate(*args,**kwargs):
        result=original(*args,**kwargs)
        wavutil.write_wav(Path(ctx.options.voice_ref_path),wavutil.sine(5,freq=440))
        return result
    monkeypatch.setattr(synthesize,"_extract_clone_reference",mutate)
    with pytest.raises(StageError): synthesize.run(ctx)
    assert tts.calls == []
    assert not (ctx.job_dir/DIRECTORY).exists()


def storage_fixture(tmp_path):
    from types import SimpleNamespace
    from yt2zh.storage import StorageService
    root=tmp_path/"storage-jobs";job=root/"job1";job.mkdir(parents=True)
    (job/"job.json").write_text('{"job_id":"job1"}')
    (job/"05_audio").mkdir();(job/"05_audio/seg_0001.wav").write_bytes(b"cache")
    objects=job/DIRECTORY;objects.mkdir()
    (objects/("tts_"+"a"*64+".wav")).write_bytes(b"immutable-audio")
    (objects/("tts_"+"a"*64+".json")).write_bytes(b"immutable-receipt")
    runner=SimpleNamespace(job_id="job1",job_dir=job,status=SimpleNamespace(url="https://example.invalid/video"),options=JobOptions(mock=True))
    return StorageService(root,runner),job,objects


def test_cleanup_counts_but_never_deletes_immutable_audio_objects(tmp_path):
    storage,job,objects=storage_fixture(tmp_path)
    before=hashes(objects)
    plan=storage.plan()
    total=sum(p.stat().st_size for p in objects.iterdir())
    assert plan["cache_bytes"] == 5
    assert plan["retained_object_files"] == 2
    assert plan["retained_object_bytes"] == plan["retained_cache_bytes"] == total
    assert plan["managed_cache_bytes"] == total+5
    assert storage.cleanup(plan["plan_token"])["ok"]
    assert hashes(objects)==before
    assert storage.plan()["cache_bytes"] == 0
    assert storage.plan()["managed_cache_bytes"] == total


def test_cleanup_counts_and_preserves_quarantined_partial_object_bytes(tmp_path):
    storage, job, objects_path = storage_fixture(tmp_path)
    objects = AudioObjects(job)
    identity = {"test":"retained-interrupted-publication"}
    _, audio, _ = objects.paths("tts", identity)
    audio.write_bytes(b"old half-published WAV")
    source = tmp_path/"new.wav"; wavutil.write_wav(source, wavutil.sine(.5))
    objects.store("tts", identity, source, {"tts_status":"generated", "quality_flags":[]})
    before = hashes(objects_path)
    plan = storage.plan()
    assert plan["retained_object_files"] == 5
    assert plan["retained_object_bytes"] == sum(p.stat().st_size for p in objects_path.iterdir())
    assert storage.cleanup(plan["plan_token"])["ok"]
    assert hashes(objects_path) == before


def test_audio_object_change_invalidates_cleanup_plan_before_any_unlink(tmp_path):
    from yt2zh.storage import StorageError
    storage,job,objects=storage_fixture(tmp_path)
    plan=storage.plan()
    (objects/"unknown-retained.txt").write_bytes(b"preserve")
    with pytest.raises(StorageError) as error:storage.cleanup(plan["plan_token"])
    assert error.value.code=="STORAGE_PLAN_CHANGED"
    assert (job/"05_audio/seg_0001.wav").read_bytes()==b"cache"
    assert (objects/"unknown-retained.txt").read_bytes()==b"preserve"


def test_audio_object_directory_symlink_blocks_cleanup_without_traversal(tmp_path):
    from yt2zh.storage import StorageError
    storage,job,objects=storage_fixture(tmp_path)
    moved=tmp_path/"external-objects";objects.rename(moved);objects.symlink_to(moved,target_is_directory=True)
    before=hashes(moved)
    with pytest.raises(StorageError):storage.plan()
    assert hashes(moved)==before
    assert (job/"05_audio/seg_0001.wav").read_bytes()==b"cache"


def test_normal_core_cas_and_rerun_reuses_all_unchanged_objects(tmp_path):
    from yt2zh.backends.mock import MockASRBackend
    from yt2zh.task_core import TaskManager
    source=tmp_path/"source.wav";wavutil.write_wav(source,wavutil.sine(12))
    tts=CountingTTS()
    backends=Backends(asr=MockASRBackend(),translator=MockTranslateBackend(),tts=tts,
                      rewriter=MockTranslateBackend())
    with TaskManager(tmp_path/"jobs",backend_factory=lambda _options:backends) as manager:
        runner=manager.create(str(source),JobOptions(mock=True,clone_voice=False,output="wav"))
        manager.run_sync(runner,str(source))
        assert runner.status.state=="done"
        before=manager.get_review(runner.job_id)
        count=len(before["segments"])
        assert len(tts.calls)==count and before["result"]["state"]=="current"
        old_objects=hashes(runner.job_dir/DIRECTORY)
        edits=[{"id":row["id"],"text_zh":row["text_zh"]+("校订。" if pos==0 else "")}
               for pos,row in enumerate(before["segments"])]
        saved=manager.save_review(runner.job_id,before["revision"],edits)
        assert saved["revision"]!=before["revision"]
        assert saved["result"]["state"]=="stale"
        manager.run_sync(runner,str(source),"synthesize")
        assert runner.status.state=="done"
        assert len(tts.calls)==count+1
        report=json.loads((runner.job_dir/MANIFEST).read_text())
        assert report["generated"]==1 and report["cache_hits"]==count-1
        assert all(hashes(runner.job_dir/DIRECTORY)[k]==v for k,v in old_objects.items())
        assert manager.get_review(runner.job_id)["result"]["state"]=="current"
