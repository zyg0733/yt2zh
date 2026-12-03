"""Known-text source words precede splitting; original ASR evidence is untouched."""
import json
from pathlib import Path

import pytest

from yt2zh import forced_alignment, wavutil
from yt2zh.alignment_contracts import AlignmentResult
from yt2zh.errors import StageError
from yt2zh.generation_identity import asr_cache_fingerprint, generation_fingerprint
from yt2zh.providers import AlignmentBinding
from yt2zh.schemas import Segment, Word
from yt2zh.stages import transcribe
from test_forced_alignment_cache import RecordedAligner
from test_transcribe_windows import context as window_context, document


def context(*args,**kwargs):
    result=window_context(*args,**kwargs)
    result[0].options.services.roles["asr"].language="en"
    return result


class SourceAligner(RecordedAligner):
    def align(self,audio,text,language):
        super().align(audio,text,language)
        assert text=="One. Two."
        words=(Word(start=.2,end=.8,text="One"),Word(start=1.2,end=1.8,text="Two"))
        return AlignmentResult(words,{"words":[word.model_dump() for word in words],"raw_text":text})


def enable(ctx):
    ctx.options.forced_alignment="source_and_dubbed"
    ctx.options.services.alignment=AlignmentBinding(provider_id=ctx.options.services.roles["asr"].provider_id,
                                                   model_id="known-aligner")
    aligner=SourceAligner(ctx.requests);ctx.backends.aligner=aligner
    return aligner


def whole(seconds):
    return [Segment(id=1,start=0,end=seconds,text="One. Two.")]


def raw_files(job):
    return {path.name:path.read_bytes() for path in (job/"03_asr_cache").glob("*.json")
            if path.name!="timing-summary.json"}


def test_enabling_source_alignment_reuses_old_raw_asr_binding_and_then_zero_post_resume(tmp_path):
    ctx,asr,_,_=context(tmp_path,seconds=8,full=whole)
    transcribe.run(ctx);original=raw_files(tmp_path)
    old_raw=asr_cache_fingerprint(tmp_path,ctx.options);old_stage=generation_fingerprint(tmp_path,"transcribe",ctx.options)
    aligner=enable(ctx)
    assert asr_cache_fingerprint(tmp_path,ctx.options)==old_raw
    assert generation_fingerprint(tmp_path,"transcribe",ctx.options)!=old_stage
    result=transcribe.run(ctx)
    assert asr.sent==["01_source.wav"] and len(aligner.calls)==1 and raw_files(tmp_path)==original
    assert result.artifacts==["03_transcript.json",forced_alignment.SOURCE_REPORT]
    data=document(tmp_path)
    assert [(seg["text"],seg["start"],seg["end"]) for seg in data["segments"]]==[("One.",.2,.8),("Two.",1.2,1.8)]
    assert all(seg["words"] and "ASR_TIMING_ESTIMATED" not in seg["quality_flags"] for seg in data["segments"])
    saved=(tmp_path/"03_transcript.json").read_bytes();report=(tmp_path/forced_alignment.SOURCE_REPORT).read_bytes()
    transcribe.run(ctx)
    assert asr.sent==["01_source.wav"] and len(aligner.calls)==1
    assert (tmp_path/"03_transcript.json").read_bytes()==saved
    assert (tmp_path/forced_alignment.SOURCE_REPORT).read_bytes()==report and raw_files(tmp_path)==original


def test_complete_pcm_window_is_used_instead_of_estimated_segment_slices(tmp_path):
    def estimated(seconds):
        return [Segment(id=1,start=.1,end=.2,text="One."),Segment(id=2,start=.2,end=.3,text="Two.")]
    ctx,asr,_,_=context(tmp_path,seconds=8,full=estimated);aligner=enable(ctx)
    transcribe.run(ctx)
    assert len(aligner.calls)==1 and len(aligner.calls[0][0])==44+8*1000*2
    assert aligner.calls[0][1:]==("One. Two.","English")
    assert [(row["start"],row["end"]) for row in document(tmp_path)["segments"]]==[(.2,.8),(1.2,1.8)]


def test_long_source_uses_existing_received_windows_and_restores_exact_frame_offsets(tmp_path):
    ctx,asr,_,_=context(tmp_path,seconds=30,full=whole,local=lambda audio,seconds:whole(seconds))
    transcribe.run(ctx);raw=raw_files(tmp_path);asr_sent=asr.sent[:]
    aligner=enable(ctx);transcribe.run(ctx)
    data=document(tmp_path);windows=data["_asr_timing"]["windows"]
    keys={row["known_text_alignment"]["object_key"] for row in windows}
    assert len(aligner.calls)==len(keys) and len(windows)>=3 and asr.sent==asr_sent and raw_files(tmp_path)==raw
    assert len(keys)<len(windows)  # Identical PCM/text at another global offset reuses one object.
    by_window={row["index"]:row for row in windows}
    for segment in data["segments"]:
        window=by_window[segment["source_window"]["index"]]
        offset=window["start_frame"]/1000
        assert (segment["start"],segment["end"])==pytest.approx((offset+.2,offset+.8) if segment["text"]=="One." else (offset+1.2,offset+1.8))
        assert window["known_text_alignment"]["method"]=="known_text_forced_alignment"
    assert not list((tmp_path/"03_asr_cache").glob("*.wav"))


def test_existing_complete_service_words_are_preserved_without_calling_aligner(tmp_path):
    def timed(seconds):
        return [Segment(id=1,start=0,end=seconds,text="One. Two.",words=[
            Word(start=.2,end=.8,text="One."),Word(start=10,end=12,text="Two.")])]
    ctx,asr,_,_=context(tmp_path,seconds=30,full=timed);aligner=enable(ctx)
    transcribe.run(ctx)
    assert asr.sent==["01_source.wav"] and not aligner.calls
    report=json.loads((tmp_path/forced_alignment.SOURCE_REPORT).read_text())
    assert report["method"]=="service_words" and report["windows"][0]["object_key"] is None
    assert [(seg["start"],seg["end"]) for seg in document(tmp_path)["segments"]]==[(.2,.8),(10,12)]


def test_bounded_asr_recovery_leaves_are_the_actual_source_alignment_inputs(tmp_path):
    def repeated(seconds):return [Segment(id=1,start=0,end=seconds,text="Oh, "*160)]
    ctx,asr,_,_=context(tmp_path,seconds=8,full=repeated,local=lambda audio,seconds:whole(seconds))
    aligner=enable(ctx);transcribe.run(ctx)
    rows=document(tmp_path)["_asr_timing"]["windows"]
    assert len(rows)==2 and len(asr.sent)==3 and len(aligner.calls)==2
    assert [len(call[0]) for call in aligner.calls]==[44+(row["end_frame"]-row["start_frame"])*2 for row in rows]
    assert all("ASR_LOCAL_RECOVERED" in seg["quality_flags"] and "ASR_TIMING_ESTIMATED" not in seg["quality_flags"]
               for seg in document(tmp_path)["segments"])
    raw=raw_files(tmp_path);transcribe.run(ctx)
    assert len(asr.sent)==3 and len(aligner.calls)==2 and raw_files(tmp_path)==raw


@pytest.mark.parametrize("mode",[None,"dubbed"])
def test_disabled_or_target_only_mode_keeps_source_path_unchanged(tmp_path,mode):
    ctx,asr,_,_=context(tmp_path,seconds=8,full=whole);aligner=enable(ctx);ctx.options.forced_alignment=mode
    result=transcribe.run(ctx)
    assert not aligner.calls and asr.sent==["01_source.wav"]
    assert result.artifacts==["03_transcript.json"] and not (tmp_path/forced_alignment.SOURCE_REPORT).exists()
    assert all("ASR_TIMING_ESTIMATED" in seg["quality_flags"] for seg in document(tmp_path)["segments"])


def test_source_alignment_requires_explicit_language_instead_of_guessing(tmp_path):
    ctx,asr,_,_=context(tmp_path,seconds=8,full=whole);aligner=enable(ctx)
    ctx.options.services.roles["asr"].language=None
    with pytest.raises(StageError) as failure:transcribe.run(ctx)
    assert failure.value.code=="ALIGNMENT_INPUT_INVALID" and not aligner.calls
    assert asr.sent==["01_source.wav"] and (tmp_path/"03_asr_cache/full.json").exists()
    assert not (tmp_path/"03_transcript.json").exists()


def test_invalid_alignment_preserves_original_asr_and_prior_transcript(tmp_path):
    ctx,asr,_,_=context(tmp_path,seconds=8,full=whole)
    transcribe.run(ctx);raw=raw_files(tmp_path);previous=(tmp_path/"03_transcript.json").read_bytes()
    aligner=enable(ctx);aligner.failure="invalid"
    with pytest.raises(StageError):transcribe.run(ctx)
    assert asr.sent==["01_source.wav"] and len(aligner.calls)==1 and raw_files(tmp_path)==raw
    assert (tmp_path/"03_transcript.json").read_bytes()==previous
    assert not (tmp_path/forced_alignment.SOURCE_REPORT).exists()


@pytest.mark.parametrize("mutation",["changed","missing","hardlink"])
def test_raw_asr_change_during_alignment_blocks_publishing_new_source_words(tmp_path,mutation):
    ctx,asr,_,_=context(tmp_path,seconds=8,full=whole);aligner=enable(ctx)
    def change(audio):
        path=tmp_path/"03_asr_cache/full.json"
        if mutation=="changed":path.write_text("{}")
        elif mutation=="missing":path.unlink()
        else:__import__("os").link(path,tmp_path/"linked-response.json")
    aligner.hook=change
    with pytest.raises(StageError) as failure:transcribe.run(ctx)
    assert failure.value.code=="ASR_CACHE_INVALID" and len(aligner.calls)==1
    assert not (tmp_path/"03_transcript.json").exists()


def test_literal_working_words_restore_punctuation_emoji_and_merged_compatibility_scalar():
    text='“One.” Two—ﬀ 👋 e\u0301.'
    observed=[Word(start=.1,end=.5,text="One"),Word(start=.6,end=1,text="Two"),
              Word(start=1.1,end=1.3,text="f"),Word(start=1.4,end=1.6,text="f"),
              Word(start=1.7,end=2,text="é")]
    original=[word.model_dump() for word in observed]
    words=transcribe._source_surface_words(text,observed)
    assert "".join(word.text for word in words).replace(" ","")==text.replace(" ","")
    assert [word.model_dump() for word in observed]==original
    assert len(words)==4 and words[2].start==1.1 and words[2].end==1.6
    pieces=transcribe.split_segments([Segment(id=1,start=.1,end=2,text=text,words=words)],100)
    assert all(piece.words and "ASR_TIMING_ESTIMATED" not in piece.quality_flags for piece in pieces)


def test_zero_duration_service_punctuation_retains_lexical_times_without_estimation():
    text="One. Two."
    words=transcribe._source_surface_words(text,[Word(start=.2,end=.8,text="One"),
        Word(start=.8,end=.8,text="."),Word(start=1.2,end=1.8,text="Two"),Word(start=1.8,end=1.8,text=".")])
    assert [(word.text,word.start,word.end) for word in words]==[("One.",.2,.8),("Two.",1.2,1.8)]


def test_confirmed_tail_prefix_alignment_uses_old_complete_windows_without_asr_or_tail_upload(tmp_path,monkeypatch):
    from test_transcription_recovery import setup_job,confirm
    from yt2zh.backends.mock import mock_backends
    from yt2zh.task_core import TaskManager
    def factory(options):
        options.services.roles["asr"].language="en"
        return mock_backends()
    manager=TaskManager(tmp_path/"jobs",backend_factory=factory)
    try:
        runner,ctx,asr=setup_job(manager)
        evidence=confirm(manager,runner,monkeypatch);ctx.options=runner.options
        raw=raw_files(runner.job_dir);sent=asr.sent[:]
        enable(ctx);aligner=RecordedAligner(runner.requests);ctx.backends.aligner=aligner
        runner._save()
        monkeypatch.setattr(asr,"transcribe",lambda *args:pytest.fail("prefix recovery repeated ASR"))
        monkeypatch.setattr(transcribe,"plan_pcm_windows",lambda *args:pytest.fail("prefix recovery replanned PCM"))
        transcribe.run(ctx)
        report=json.loads((runner.job_dir/forced_alignment.SOURCE_REPORT).read_text())
        assert report["recognized_frames"]==round(evidence["failure"]["start"]*1000)
        assert report["full_source_frames"]==30000 and report["recognized_frames"]<30000
        assert all(row["end_frame"]<=report["recognized_frames"] for row in report["windows"])
        assert all(segment["end"]<=evidence["failure"]["start"] for segment in report["segments"])
        assert asr.sent==sent and raw_files(runner.job_dir)==raw and aligner.calls
        count=len(aligner.calls);first=(runner.job_dir/forced_alignment.SOURCE_REPORT).read_bytes()
        transcribe.run(ctx)
        assert len(aligner.calls)==count and (runner.job_dir/forced_alignment.SOURCE_REPORT).read_bytes()==first
    finally:manager.close()
