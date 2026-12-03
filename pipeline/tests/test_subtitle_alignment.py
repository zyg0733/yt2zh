"""Actual PCM boundaries, strict target-ASR evidence and incremental reuse."""
from array import array
import json
from types import SimpleNamespace

import pytest

from yt2zh import review, subtitle_alignment as timing, wavutil
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest, request_scope
from yt2zh.schemas import AlignArtifact, Segment, TranslationArtifact, Word
from test_media_manifest import job

SR = 16000


def setup(ctx_factory, count=1):
    ctx = ctx_factory()
    clips, segments = array("h"), []
    for i in range(count):
        pcm = wavutil.silence(.2) + wavutil.sine(.6, freq=200+i*30) + wavutil.silence(.2)
        clips += pcm
        segments.append(Segment(id=i+1, start=i, end=i+1, text="Hello.", text_zh="你好。",
                                rendered_start=i, rendered_end=i+1))
    wavutil.write_wav(ctx.job_dir/"06_dubbed.wav", clips)
    aligned = AlignArtifact(segments=segments, dubbed_path="06_dubbed.wav", duration=count)
    review.atomic_json(ctx.job_dir/"06_aligned.json", aligned.model_dump())
    review.atomic_json(ctx.job_dir/"04_translation.json", TranslationArtifact(segments=segments).model_dump())
    return ctx, aligned


def word_backend(ctx, *, text="你好。", change=None):
    calls = []
    def run(path):
        calls.append(path.read_bytes())
        if change: change()
        return [Segment(id=1, start=0, end=1, text=text,
                        words=[Word(start=.2, end=.8, text=text)])]
    ctx.backends.asr = SimpleNamespace(model="external-words", max_tokens=256, transcribe_subtitles=run)
    ctx.options.realign_subtitles = True
    return calls


def test_acoustic_bounds_follow_actual_pcm_and_keep_complete_audio_unchanged(ctx_factory):
    ctx, aligned = setup(ctx_factory)
    before = (ctx.job_dir/"06_dubbed.wav").read_bytes()
    cues, issues = timing.generate(ctx, aligned)
    assert not issues and 110 <= cues[0].start_ms <= 130 and 870 <= cues[0].end_ms <= 890
    assert (ctx.job_dir/"06_dubbed.wav").read_bytes() == before
    report = review.read_json(ctx.job_dir/timing.REPORT)
    assert report["method"] == "conservative_pcm_activity" and not report["word_alignment"]
    assert report["cues"][0]["translated"] == "你好。" and report["second_pass_cache"] == {"generated":0,"hits":0}
    assert report["segments"][0]["placement_start_ms"] == 0 and report["segments"][0]["placement_end_ms"] == 1000


@pytest.mark.parametrize("pcm", [array("h", [0]*160), array("h", [1]*160)])
def test_no_detectable_activity_retains_full_placement_not_fake_word_timing(pcm):
    assert timing.activity_bounds(pcm, SR) == (0,160,"rendered_pcm")


def test_strict_second_pass_preserves_approved_text_and_reuses_per_cue_evidence(ctx_factory):
    ctx, aligned = setup(ctx_factory, 2)
    calls = word_backend(ctx)
    first, unused = timing.generate(ctx, aligned)
    assert len(calls) == 2 and [(c.start_ms,c.end_ms) for c in first] == [(200,800),(1200,1800)]
    old = {p.name:p.read_bytes() for p in (ctx.job_dir/timing.OBJECTS).iterdir()}
    second, unused = timing.generate(ctx, aligned)
    assert first == second and len(calls) == 2
    assert review.read_json(ctx.job_dir/timing.REPORT)["second_pass_cache"] == {"generated":0,"hits":2}
    assert old == {p.name:p.read_bytes() for p in (ctx.job_dir/timing.OBJECTS).iterdir()}


def test_only_changed_clip_calls_target_asr_again(ctx_factory):
    ctx, aligned = setup(ctx_factory, 2)
    calls = word_backend(ctx)
    timing.generate(ctx, aligned)
    unused, pcm = wavutil.read_wav(ctx.job_dir/"06_dubbed.wav")
    pcm[:SR] = wavutil.silence(.2) + wavutil.sine(.6, freq=400) + wavutil.silence(.2)
    wavutil.write_wav(ctx.job_dir/"06_dubbed.wav", pcm)
    timing.generate(ctx, aligned)
    assert len(calls) == 3
    assert review.read_json(ctx.job_dir/timing.REPORT)["second_pass_cache"] == {"generated":1,"hits":1}


@pytest.mark.parametrize("problem", ["missing", "wrong_text", "overlap", "past_end"])
def test_incomplete_or_different_second_pass_never_overwrites_translation(ctx_factory, problem):
    ctx, aligned = setup(ctx_factory)
    calls = word_backend(ctx)
    def bad(path):
        calls.append(path.read_bytes())
        if problem == "missing": return [Segment(id=1,start=0,end=1,text="你好。")]
        if problem == "wrong_text": return [Segment(id=1,start=0,end=1,text="再见",words=[Word(start=.2,end=.8,text="再见")])]
        if problem == "overlap": return [Segment(id=1,start=0,end=1,text="你好",words=[Word(start=.2,end=.7,text="你"),Word(start=.5,end=.8,text="好")])]
        return [Segment(id=1,start=0,end=1,text="你好",words=[Word(start=.2,end=1.2,text="你好")])]
    ctx.backends.asr.transcribe_subtitles = bad
    before = (ctx.job_dir/"04_translation.json").read_bytes()
    with pytest.raises(StageError): timing.generate(ctx, aligned)
    assert len(calls) == 1 and not (ctx.job_dir/timing.REPORT).exists()
    assert (ctx.job_dir/"04_translation.json").read_bytes() == before
    assert not list((ctx.job_dir/timing.OBJECTS).glob("asr_*.json"))


@pytest.mark.parametrize("state", ["sent", "unknown"])
def test_unknown_request_blocks_even_a_valid_subtitle_cache(ctx_factory,state):
    ctx, aligned = setup(ctx_factory)
    calls = word_backend(ctx); timing.generate(ctx, aligned)
    (ctx.job_dir/timing.REPORT).unlink()
    journal = RequestJournal(ctx.job_dir); key=digest("different-unknown-cue")
    with request_scope(ctx,"other-cue","mux"):
        aid=journal({"phase":"prepared","request_key":key,"role":"asr","input_hash":key,"config_hash":key})
        journal({"phase":"sent","attempt_id":aid,"request_key":key})
        if state == "unknown": journal({"phase":"unknown","attempt_id":aid,"request_key":key})
    before=(ctx.job_dir/"request_attempts.json").read_bytes()
    with pytest.raises(RequestReplayBlocked): timing.generate(ctx, aligned)
    assert len(calls)==1 and not (ctx.job_dir/timing.REPORT).exists()
    assert (ctx.job_dir/"request_attempts.json").read_bytes()==before


@pytest.mark.parametrize("change", ["mode", "model", "revision", "alignment"])
def test_inflight_changes_cannot_publish_mixed_timing(ctx_factory, change):
    ctx, aligned = setup(ctx_factory, 2)
    def mutate():
        if change=="mode": ctx.options.realign_subtitles=False
        elif change=="model": ctx.backends.asr.model="changed-service-model"
        elif change=="revision":
            value=review.read_json(ctx.job_dir/"04_translation.json");value["segments"][0]["text_zh"]="改变";review.atomic_json(ctx.job_dir/"04_translation.json",value)
        else: aligned.segments[0].text_zh="改变"
    word_backend(ctx, change=mutate)
    with pytest.raises(StageError): timing.generate(ctx, aligned)
    assert not (ctx.job_dir/timing.REPORT).exists()


def test_provider_timing_error_is_at_mux_not_transcribe(ctx_factory):
    from yt2zh.timing_evidence import TimingEvidenceUnavailable
    ctx, aligned = setup(ctx_factory); word_backend(ctx)
    def missing(path): raise TimingEvidenceUnavailable("words_unavailable")
    ctx.backends.asr.transcribe_subtitles=missing
    with pytest.raises(StageError) as error: timing.generate(ctx, aligned)
    assert error.value.code=="ASR_TIMING_UNAVAILABLE" and error.value.stage=="mux"


@pytest.mark.parametrize("kind", ["corrupt", "link", "hardlink"])
def test_corrupt_or_linked_immutable_subtitle_object_does_not_trigger_asr(ctx_factory,kind,tmp_path):
    ctx, aligned = setup(ctx_factory); calls=word_backend(ctx);timing.generate(ctx,aligned)
    receipt=next((ctx.job_dir/timing.OBJECTS).glob('asr_*.json'))
    if kind=="corrupt": receipt.write_text('{}')
    elif kind=="link":
        outside=tmp_path/'outside.json';outside.write_bytes(receipt.read_bytes());receipt.unlink();receipt.symlink_to(outside)
    else:
        import os
        os.link(receipt,tmp_path/'outside-link.json')
    with pytest.raises(StageError): timing.generate(ctx,aligned)
    assert len(calls)==1


def test_cancelled_target_asr_does_not_publish_report_or_object(ctx_factory):
    ctx,aligned=setup(ctx_factory);word_backend(ctx)
    def canceled(path): raise JobCanceledError()
    ctx.backends.asr.transcribe_subtitles=canceled
    with pytest.raises(JobCanceledError):timing.generate(ctx,aligned)
    assert not (ctx.job_dir/timing.REPORT).exists() and not list((ctx.job_dir/timing.OBJECTS).glob('asr_*.json'))


def test_current_report_requires_a_valid_mux_receipt(ctx_factory):
    ctx,aligned=setup(ctx_factory);timing.generate(ctx,aligned)
    assert timing.current_report(ctx.job_dir,review.revision(ctx.job_dir)) is None


def test_current_subtitle_axis_is_receipt_bound_and_whole_audition_axis_is_preserved(job):
    from yt2zh import media_manifest
    directory,options,source,rendered,aligned,outputs=job
    ctx=SimpleNamespace(job_dir=directory,options=options,backends=SimpleNamespace(),is_canceled=lambda:False,emit=lambda event:None)
    timing.generate(ctx,aligned)
    review.record_stage(directory,'mux',options)
    before={p.name:p.read_bytes() for p in directory.iterdir() if p.is_file()}
    document=review.get_review(directory)
    manifest=media_manifest.build_media_manifest(directory,'done')
    assert manifest['cues']['subtitles'] == timing.current_report(directory,document['revision'])['cues']
    assert [cue['start_ms'] for cue in manifest['cues']['rendered']] == [round(seg.rendered_start*1000) for seg in rendered]
    assert all(item['timing_evidence']['subtitle_source'] in {'acoustic_activity','rendered_pcm'} for item in document['segments'])
    assert before=={p.name:p.read_bytes() for p in directory.iterdir() if p.is_file()}
    (directory/timing.REPORT).write_text('{}')
    assert timing.current_report(directory,document['revision']) is None
    assert review.result_state(directory)['state']=='invalid'


@pytest.mark.parametrize('kind', ['service_words','service_segment','pcm_window_estimated','audio_duration_estimated'])
def test_source_evidence_is_visible_without_pretending_current_dubbed_output(kind):
    from yt2zh.review_timing import source_evidence
    from yt2zh.schemas import SourceWindow
    seg=Segment(id=1,start=0,end=1,text='Hello')
    if kind=='service_words':seg.words=[Word(start=.1,end=.9,text='Hello')]
    elif kind=='pcm_window_estimated':seg.source_window=SourceWindow(index=1,start=0,end=1)
    elif kind=='audio_duration_estimated':seg.quality_flags=['ASR_TIMING_ESTIMATED']
    value=source_evidence(seg.model_dump())
    assert value['source_kind']==kind and value['subtitle_source']=='unavailable'
    assert value['original_tts_duration'] is None and value['rendered_duration'] is None


def test_window_metrics_distinguish_raw_candidate_and_final_audio(ctx_factory,monkeypatch):
    from test_window_alignment_cache import fixture,run
    from yt2zh.review_timing import project
    ctx,calls=fixture(ctx_factory,monkeypatch)
    run(ctx);review.record_stage(ctx.job_dir,'align',ctx.options)
    document=review.load_document(ctx.job_dir)
    values=project(ctx.job_dir,document,{1: {'current':True}})
    assert values[1]['original_tts_duration']==2
    assert values[1]['alignment_input_duration']==1.1
    assert values[1]['rendered_duration']==1.1
    assert values[1]['window_original_duration']==2 and values[1]['window_alignment_duration']==1.1
    assert values[1]['capacity_seconds']==1.25 and values[1]['rewrite_count']==1


def test_secondary_asr_uses_inference_admission_and_upload_disclosure():
    from yt2zh.runtime import stage_resource,stage_model_bindings,preflight
    from yt2zh.schemas import JobOptions
    options=JobOptions(realign_subtitles=True)
    options.services.roles['asr'].timestamp_mode='word'
    assert stage_resource('mux',options)=='inference'
    assert [item['role'] for item in stage_model_bindings('mux',options)]==['asr']
    assert next(row for row in options.services.upload_summary(realign_subtitles=True) if row['role']=='asr')['data_types']==['source_audio','dubbed_audio']


def test_nonwindow_review_final_duration_uses_actual_placement_after_tempo(ctx_factory):
    from yt2zh.review_timing import project
    ctx,aligned=setup(ctx_factory)
    aligned.segments[0].tts_duration=1.15
    review.atomic_json(ctx.job_dir/'06_aligned.json',aligned.model_dump())
    review.record_stage(ctx.job_dir,'align',ctx.options)
    values=project(ctx.job_dir,review.load_document(ctx.job_dir),{1:{'current':True}})
    assert values[1]['rendered_duration']==1
    assert values[1]['original_tts_duration'] is None


def test_word_punctuation_can_have_zero_duration_without_losing_lexical_time(ctx_factory):
    ctx,aligned=setup(ctx_factory);word_backend(ctx)
    ctx.backends.asr.transcribe_subtitles=lambda path:[Segment(id=1,start=0,end=1,text='你好。',words=[
        Word(start=.2,end=.8,text='你好'),Word(start=.8,end=.8,text='。')])]
    cues,unused=timing.generate(ctx,aligned)
    assert (cues[0].start_ms,cues[0].end_ms)==(200,800)


def test_sub_millisecond_placement_hash_uses_complete_exact_pcm_frames(ctx_factory):
    import hashlib
    ctx,aligned=setup(ctx_factory)
    aligned.segments[0].rendered_start=1/SR
    aligned.segments[0].rendered_end=15999/SR
    review.atomic_json(ctx.job_dir/'06_aligned.json',aligned.model_dump())
    timing.generate(ctx,aligned)
    row=review.read_json(ctx.job_dir/timing.REPORT)['segments'][0]
    unused,pcm=wavutil.read_wav(ctx.job_dir/'06_dubbed.wav')
    assert (row['placement_start_frame'],row['placement_end_frame'])==(1,15999)
    assert row['complete_pcm_sha256']==hashlib.sha256(pcm[1:15999].tobytes()).hexdigest()


@pytest.fixture
def target_asr_server():
    from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
    import threading,socket
    state=SimpleNamespace(requests=[],drop=False)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            body=self.rfile.read(int(self.headers['Content-Length']))
            state.requests.append((self.path,body,self.headers.get('Authorization')))
            if state.drop:
                self.connection.shutdown(socket.SHUT_RDWR);self.connection.close();return
            payload=json.dumps({'text':'你好。','duration':1,'words':[{'word':'你好。','start':.2,'end':.8}]}).encode()
            self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(payload)));self.end_headers();self.wfile.write(payload)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:yield state,f'http://127.0.0.1:{server.server_port}/v1'
    finally:server.shutdown();server.server_close();thread.join(5)


def actual_client(ctx,endpoint):
    from yt2zh.backends.omlx_asr import OmlxASR
    from yt2zh.backends.omlx_client import OmlxClient
    client=OmlxClient(base_url=endpoint,api_key='',timeout=2,audio_timeout=2)
    client.request_role='asr';ctx.requests=RequestJournal(ctx.job_dir);client.set_request_observer(ctx.requests)
    ctx.backends.asr=OmlxASR(model='word-service-fixture',client=client,language='en',prompt='source-only')
    ctx.options.realign_subtitles=True
    return client


def test_real_loopback_second_pass_uses_words_no_source_prompt_and_cache(ctx_factory,target_asr_server):
    state,endpoint=target_asr_server;ctx,aligned=setup(ctx_factory);actual_client(ctx,endpoint)
    timing.generate(ctx,aligned)
    assert len(state.requests)==1
    path,body,authorization=state.requests[0]
    assert path=='/v1/audio/transcriptions' and authorization is None
    assert b'word_timestamps' in body and b'\r\n\r\ntrue\r\n' in body
    assert b'name="language"' not in body and b'name="prompt"' not in body and b'source-only' not in body
    rows=RequestJournal(ctx.job_dir)._data['attempts'];assert len(rows)==1 and rows[0]['stage']=='mux' and rows[0]['state']=='received'
    timing.generate(ctx,aligned)
    assert len(state.requests)==1 and review.read_json(ctx.job_dir/timing.REPORT)['second_pass_cache']['hits']==1


def test_real_loopback_unknown_result_never_reposts(ctx_factory,target_asr_server):
    state,endpoint=target_asr_server;state.drop=True
    ctx,aligned=setup(ctx_factory);actual_client(ctx,endpoint)
    with pytest.raises(RequestReplayBlocked) as first:timing.generate(ctx,aligned)
    assert first.value.stage=='mux'
    rows=RequestJournal(ctx.job_dir)._data['attempts'];assert rows[-1]['state']=='unknown'
    with pytest.raises(RequestReplayBlocked):timing.generate(ctx,aligned)
    assert len(state.requests)==1 and not (ctx.job_dir/timing.REPORT).exists()


def test_received_response_lost_before_cache_publication_cannot_repost_under_new_filename(ctx_factory,target_asr_server,monkeypatch):
    state,endpoint=target_asr_server;ctx,aligned=setup(ctx_factory);actual_client(ctx,endpoint)
    def crash(*args):raise OSError('owned publication fault')
    monkeypatch.setattr(timing,'_publish_object',crash)
    with pytest.raises(OSError):timing.generate(ctx,aligned)
    assert RequestJournal(ctx.job_dir)._data['attempts'][-1]['state']=='received'
    with pytest.raises(RequestReplayBlocked):timing.generate(ctx,aligned)
    assert len(state.requests)==1


def test_object_directory_replaced_during_asr_never_writes_through_link(ctx_factory,tmp_path):
    ctx,aligned=setup(ctx_factory)
    outside=tmp_path/'outside-cache';outside.mkdir()
    def mutate():
        folder=ctx.job_dir/timing.OBJECTS
        folder.rename(ctx.job_dir/'retained-original-cache')
        folder.symlink_to(outside,target_is_directory=True)
    word_backend(ctx,change=mutate)
    with pytest.raises(StageError):timing.generate(ctx,aligned)
    assert not list(outside.iterdir()) and not (ctx.job_dir/timing.REPORT).exists()
