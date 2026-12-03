"""Stable cue IDs are identities; ordered arrays determine downstream order.

All audio below is synthetic complete PCM. No model, service, App or UI runs.
"""
from __future__ import annotations

import hashlib

import pytest

from yt2zh import media_manifest, review, source_review, source_structure, subtitle_alignment, wavutil
from yt2zh.backends.base import Backends
from yt2zh.backends.mock import MockASRBackend, MockTTSBackend, MockTranslateBackend
from yt2zh.errors import StageError
from yt2zh.request_state import JOURNAL_NAME, RequestJournal, RequestReplayBlocked, digest, request_scope
from yt2zh.providers import AlignmentBinding
from yt2zh.schemas import JobOptions, Segment, SourceWindow, TranscriptArtifact, TranslationArtifact, Word
from yt2zh.segment_audio_cache import DIRECTORY, MANIFEST
from yt2zh.stages import align, mux, synthesize, translate, window_alignment
from yt2zh.task_core import TaskManager
from test_forced_alignment_cache import RecordedAligner


def _rows():
    first = SourceWindow(index=1, start=0, end=4)
    second = SourceWindow(index=2, start=6, end=8)
    return [
        Segment(id=4, start=0, end=2, text="Shared.", text_zh="共享句。", source_window=first),
        Segment(id=5, start=2, end=4, text="New.", text_zh="新增句。", source_window=first),
        Segment(id=2, start=6, end=8, text="Remaining.", text_zh="保留句。", source_window=second),
    ]


def _prepare_pcm(ctx, values):
    wavutil.write_wav(ctx.job_dir / "01_source.wav", wavutil.sine(9))
    (ctx.job_dir / "05_audio").mkdir(exist_ok=True)
    for value in values:
        value.tts_path = f"05_audio/seg_{value.id:04d}.wav"
        value.tts_status = "generated"
        value.tts_duration = .2
        wavutil.write_wav(ctx.job_dir / value.tts_path, wavutil.sine(.2))
    return {"segments": [row.model_dump() for row in values]}


@pytest.mark.parametrize("consumer", ["review", "align", "window"])
@pytest.mark.parametrize("bad_id", [0, -1, True, 4.0, "4", 2147483648, 5],
                         ids=["zero", "negative", "bool", "float", "string", "overflow", "duplicate"])
def test_downstream_rejects_non_integer_unbounded_or_duplicate_ids(ctx_factory, consumer, bad_id):
    ctx = ctx_factory()
    values = _rows()
    if consumer == "window":
        # Assignment deliberately avoids Pydantic's coercion of untrusted IDs.
        values[0] = values[0].model_copy(update={"id": bad_id})
        with pytest.raises(StageError) as error:
            window_alignment.plan_windows(values, 9)
        assert error.value.code == "ALIGN_FAILED"
        return
    document = _prepare_pcm(ctx, values)
    document["segments"][0]["id"] = bad_id
    name = review.TRANSLATION if consumer == "review" else "05_synthesis.json"
    review.atomic_json(ctx.job_dir / name, document)
    with pytest.raises(review.ReviewError if consumer == "review" else StageError) as error:
        review.load_document(ctx.job_dir) if consumer == "review" else align.prepare_admission(ctx)
    assert error.value.code == ("REVIEW_INVALID_DOCUMENT" if consumer == "review" else "ALIGN_FAILED")
    assert not (ctx.job_dir / "06_aligned.json").exists()


@pytest.mark.parametrize("consumer", ["review", "align", "window"])
def test_nonmonotonic_ids_do_not_allow_reversed_timeline(ctx_factory, consumer):
    ctx = ctx_factory()
    values = _rows()
    values[0].start, values[0].end = 2.5, 3
    if consumer == "window":
        with pytest.raises(StageError):
            window_alignment.plan_windows(values, 9)
    else:
        document = _prepare_pcm(ctx, values)
        name = review.TRANSLATION if consumer == "review" else "05_synthesis.json"
        review.atomic_json(ctx.job_dir / name, document)
        with pytest.raises(review.ReviewError if consumer == "review" else StageError):
            review.load_document(ctx.job_dir) if consumer == "review" else align.prepare_admission(ctx)


@pytest.mark.parametrize("consumer", ["review", "align", "window"])
def test_maximum_stable_id_is_valid_without_changing_array_order(ctx_factory, consumer):
    ctx = ctx_factory()
    values = _rows()
    values[1].id = 2147483647
    if consumer == "window":
        groups = window_alignment.plan_windows(values, 9)
        assert [row.id for group in groups for row in group.segments] == [4, 2147483647, 2]
    else:
        document = _prepare_pcm(ctx, values)
        name = review.TRANSLATION if consumer == "review" else "05_synthesis.json"
        review.atomic_json(ctx.job_dir / name, document)
        if consumer == "review":
            assert [row["id"] for row in review.load_document(ctx.job_dir)["segments"]] == [4, 2147483647, 2]
        else:
            assert align.prepare_admission(ctx) is False
            assert [row.id for row in ctx._align_preparation.synthesis.segments] == [4, 2147483647, 2]


@pytest.mark.parametrize("change", ["different_bounds", "crossing_parent", "mixed", "reappearing_index"])
def test_nonmonotonic_ids_preserve_real_window_validation(change):
    values = _rows()
    if change == "different_bounds":
        values[1].source_window = SourceWindow(index=1, start=0, end=4.1)
    elif change == "crossing_parent":
        values[1].end = 4.01
    elif change == "mixed":
        values[1].source_window = None
    else:
        values[2].source_window = SourceWindow(index=1, start=6, end=8)
    with pytest.raises(StageError) as error:
        window_alignment.plan_windows(values, 9)
    assert error.value.code == "ALIGN_FAILED"


class _CountingTTS(MockTTSBackend):
    def __init__(self):
        super().__init__(seconds_per_char=.005, base_seconds=.2)
        self.calls = []

    def synthesize(self, text, out_path, ref_audio, ref_text):
        self.calls.append(text)
        return super().synthesize(text, out_path, ref_audio, ref_text)


class _OrderedTranslator(MockTranslateBackend):
    def __init__(self):
        self.calls = []

    def translate(self, values, terms, max_chars):
        self.calls.append([row.id for row in values])
        names = {"Shared.": "共享句。", "Shared new.": "共享句。", "Shared": "共享句。",
                 "New.": "新增句。", "new.": "新增句。", "Remaining.": "保留句。"}
        return [row.model_copy(update={"text_zh": names[row.text]}) for row in values]


def _consumer_context(ctx_factory):
    tts, translator = _CountingTTS(), _OrderedTranslator()
    options = JobOptions(mock=True, clone_voice=False, output="wav")
    ctx = ctx_factory(options=options, backends=Backends(
        asr=None, translator=translator, tts=tts, rewriter=MockTranslateBackend()))
    review.atomic_json(ctx.job_dir / "job.json", {"job_id": "consumer-fixture", "state": "done",
                                               "options": options.model_dump()})
    wavutil.write_wav(ctx.job_dir / "01_source.wav", wavutil.sine(9))
    original = [Segment(id=1, start=0, end=4, text="Shared. New.", text_zh="共享句。",
                        source_window=SourceWindow(index=1, start=0, end=4)),
                _rows()[-1]]
    review.atomic_json(ctx.job_dir / "03_transcript.json", TranscriptArtifact(segments=original).model_dump())
    review.new_translation(ctx.job_dir / review.TRANSLATION, TranslationArtifact(segments=original).model_dump())
    synthesize.run(ctx)
    return ctx, tts, translator


def _translate_consumer_rows(ctx):
    # This independent translation producer isolates consumption of the new
    # ordered layout from source-operation validation, tested separately.
    rows = translate.translate_segments(ctx, _rows(), {}, ctx.options.translation_max_chars)
    review.new_translation(ctx.job_dir / review.TRANSLATION, TranslationArtifact(segments=rows).model_dump())
    review.record_stage(ctx.job_dir, "translate", ctx.options)
    return rows


def test_ordered_nonmonotonic_ids_cross_all_consumers_and_reuse_actual_tts_objects(ctx_factory):
    ctx, tts, translator = _consumer_context(ctx_factory)
    originals = {name: (ctx.job_dir / name).read_bytes() for name in ("01_source.wav", "03_transcript.json")}
    old_audio = (ctx.job_dir / "05_audio/seg_0001.wav").read_bytes()
    old_objects = {path.name: path.read_bytes() for path in (ctx.job_dir / DIRECTORY).iterdir()}
    assert tts.calls == ["共享句。", "保留句。"]
    rows = _translate_consumer_rows(ctx)
    assert [row.id for row in rows] == [4, 5, 2]
    assert translator.calls == [[4, 5, 2]]
    assert [row["id"] for row in review.load_document(ctx.job_dir)["segments"]] == [4, 5, 2]
    synthesize.run(ctx)
    review.record_stage(ctx.job_dir, "synthesize", ctx.options)
    report = review.read_json(ctx.job_dir / MANIFEST)
    assert report["generated"] == 1 and report["cache_hits"] == 2
    assert [row["id"] for row in report["segments"]] == [4, 5, 2]
    assert tts.calls == ["共享句。", "保留句。", "新增句。"]
    assert (ctx.job_dir / "05_audio/seg_0004.wav").read_bytes() == old_audio
    assert all((ctx.job_dir / DIRECTORY / name).read_bytes() == data for name, data in old_objects.items())
    assert align.prepare_admission(ctx) is False
    align.run(ctx)
    review.record_stage(ctx.job_dir, "align", ctx.options)
    aligned = review.read_json(ctx.job_dir / "06_aligned.json")
    assert [row["id"] for row in aligned["segments"]] == [4, 5, 2]
    placements = aligned["_window_timing"]["placements"]
    assert [row["id"] for row in placements] == [4, 5, 2]
    assert [row["window_index"] for row in placements] == [1, 1, 2]
    mux.run(ctx)
    review.record_stage(ctx.job_dir, "mux", ctx.options)
    timing = subtitle_alignment.current_report(ctx.job_dir, review.revision(ctx.job_dir))
    assert timing is not None
    assert [row["segment_id"] for row in timing["cues"]] == [4, 5, 2]
    manifest = media_manifest.build_media_manifest(ctx.job_dir, "done")
    assert manifest["result_current"]
    assert [row["id"] for row in manifest["segments"]] == [4, 5, 2]
    for axis in ("source", "rendered", "subtitles"):
        assert [row["segment_id"] for row in manifest["cues"][axis]] == [4, 5, 2]
    srt = (ctx.job_dir / "07_subtitles.zh.srt").read_text()
    assert srt.index("共享句。") < srt.index("新增句。") < srt.index("保留句。")
    assert all((ctx.job_dir / name).read_bytes() == data for name, data in originals.items())


@pytest.mark.parametrize("state", ["sent", "unknown"])
@pytest.mark.parametrize("stage", ["synthesize", "align"])
def test_new_ids_and_cache_hits_do_not_authorize_old_unknown_requests(ctx_factory, stage, state):
    ctx, tts, unused = _consumer_context(ctx_factory)
    _translate_consumer_rows(ctx)
    if stage == "align":
        synthesize.run(ctx)
    before_calls = list(tts.calls)
    journal = RequestJournal(ctx.job_dir)
    event = {"request_key": digest("old-cue-wire"), "role": "tts",
             "input_hash": digest("old-cue-input"), "config_hash": digest("old-cue-config")}
    with request_scope(ctx, "segment:1", stage):
        attempt = journal({**event, "phase": "prepared"})
        journal({**event, "phase": "sent", "attempt_id": attempt})
        if state == "unknown":
            journal({**event, "phase": "unknown", "attempt_id": attempt})
    before = (ctx.job_dir / JOURNAL_NAME).read_bytes()
    ctx.requests = RequestJournal(ctx.job_dir)  # Exercise the persisted ledger.
    with pytest.raises(RequestReplayBlocked):
        synthesize.run(ctx) if stage == "synthesize" else align.run(ctx)
    assert tts.calls == before_calls
    assert (ctx.job_dir / JOURNAL_NAME).read_bytes() == before
    assert not (ctx.job_dir / "06_aligned.json").exists()


class _TimedASR(MockASRBackend):
    def __init__(self):
        self.calls = 0

    def transcribe(self, audio):
        self.calls += 1
        return [Segment(id=1, start=.1, end=4, text="Shared new.", words=[
                    Word(text="Shared", start=.1, end=1), Word(text="new.", start=1.5, end=4)]),
                Segment(id=2, start=6, end=7, text="Remaining.", words=[
                    Word(text="Remaining.", start=6, end=7)])]


def _waiting_source_job(tmp_path):
    asr, translator, tts = _TimedASR(), _OrderedTranslator(), _CountingTTS()
    backends = Backends(asr=asr, translator=translator, tts=tts, rewriter=MockTranslateBackend())
    manager = TaskManager(tmp_path / "jobs", backend_factory=lambda _: backends)
    options = JobOptions(mock=True, clone_voice=False, output="wav", review_before_translate=True,
                         forced_alignment="source_and_dubbed")
    options.services.roles["asr"].language = "en"
    options.services.alignment = AlignmentBinding(provider_id=options.services.roles["asr"].provider_id,
                                                  model_id="known-aligner")
    source = tmp_path / "original.wav"
    wavutil.write_wav(source, wavutil.sine(9))
    runner = manager.create(str(source), options)
    aligner = RecordedAligner(runner.requests)
    runner.backends.aligner = aligner
    assert manager.run_sync(runner, str(source)).state == "awaiting_review", runner.status.error
    return manager, runner, asr, translator, tts, aligner


def test_real_structure_commit_checkpoint_and_pipeline_preserve_source_evidence_and_tts_objects(tmp_path, monkeypatch):
    manager, runner, asr, translator, tts, aligner = _waiting_source_job(tmp_path)
    folder = runner.job_dir
    try:
        initial = manager.source_review_checkpoint(runner.job_id)
        original = source_review.get_source_review(folder)
        assert [row["id"] for row in original["segments"]] == [1, 2]
        # The production transcribe producer generated this report from complete
        # synthetic service words; it is never a hand-written success receipt.
        names = ["01_source.wav", "03_transcript.json", "03_source_alignment.json"]
        names += [str(path.relative_to(folder)) for path in (folder / "03_asr_cache").glob("*.json")]
        protected = {name: hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in names}
        original_words = source_review.load_effective_transcript(folder).segments[1].words
        assert original_words and not aligner.calls  # Source service words need no alignment request.
        manager.confirm_source_review_checkpoint(runner.job_id, initial["token"], True, synchronous=True)
        assert runner.status.state == "done", runner.status.error
        before_calls = (asr.calls, len(translator.calls), len(tts.calls), len(aligner.calls))
        old_audio = (folder / "05_audio/seg_0001.wav").read_bytes()
        old_objects = {path.name: path.read_bytes() for path in (folder / DIRECTORY).iterdir()}
        value = source_review.get_source_review(folder)
        # Reserve ID 3 in a real failed merge publication. It stays retired even
        # though the active layout remains [1,2], so the next split is [4,5,2].
        atomic = review.atomic_json
        with monkeypatch.context() as fault:
            def fail_history(path, data):
                if path.parent == folder / source_review.HISTORY:
                    raise OSError("synthetic history publication failure")
                return atomic(path, data)
            fault.setattr(review, "atomic_json", fail_history)
            with pytest.raises(OSError):
                manager.save_source_structure(runner.job_id, value["revision"], value["translation_revision"],
                                              value["max_segment_id"], [{"kind": "merge", "ids": [1, 2]}])
        reserved = source_review.get_source_review(folder)
        assert reserved["revision"] == value["revision"] and reserved["max_segment_id"] == 3
        assert [row["id"] for row in reserved["segments"]] == [1, 2]
        assert before_calls == (asr.calls, len(translator.calls), len(tts.calls), len(aligner.calls))
        operations = [{"kind": "split", "id": 1, "split_at": len("Shared"), "at": 2}]
        preview = manager.get_source_structure_preview(runner.job_id, reserved["revision"], reserved["translation_revision"],
                                                       reserved["max_segment_id"], operations)
        assert [row["id"] for row in preview["segments"]] == [4, 5, 2]
        assert preview["impact"]["model_requests"] == 0
        saved = manager.save_source_structure(runner.job_id, reserved["revision"], reserved["translation_revision"],
                                              reserved["max_segment_id"], operations)
        assert saved["revision"] != reserved["revision"]
        assert [row["id"] for row in saved["segments"]] == [4, 5, 2]
        effective = source_review.load_effective_transcript(folder)
        assert [row.words for row in effective.segments[:2]] == [[], []]
        assert effective.segments[2].words == original_words
        assert not manager.source_review_checkpoint(runner.job_id)["approved"]
        with pytest.raises(review.ReviewError) as stale:
            manager.confirm_source_review_checkpoint(runner.job_id, initial["token"], True, synchronous=True)
        assert stale.value.code == "SOURCE_CHECKPOINT_CONFLICT"
        assert manager.run_sync(runner, runner.status.url).state == "awaiting_review"
        assert before_calls == (asr.calls, len(translator.calls), len(tts.calls), len(aligner.calls))
        checkpoint = manager.source_review_checkpoint(runner.job_id)
        manager.confirm_source_review_checkpoint(runner.job_id, checkpoint["token"], True, synchronous=True)
        assert runner.status.state == "done", runner.status.error
        assert asr.calls == before_calls[0] == 1
        assert translator.calls == [[1, 2], [4, 5, 2]]
        assert len(tts.calls) == before_calls[2] + 1
        assert (folder / "05_audio/seg_0004.wav").read_bytes() == old_audio
        assert all((folder / DIRECTORY / name).read_bytes() == data for name, data in old_objects.items())
        manifest = review.read_json(folder / MANIFEST)
        assert manifest["generated"] == 1 and manifest["cache_hits"] == 2
        for name in ("04_translation.json", "05_synthesis.json", "06_aligned.json"):
            assert [row["id"] for row in review.read_json(folder / name)["segments"]] == [4, 5, 2]
        playback = media_manifest.build_media_manifest(folder, runner.status.state)
        assert playback["result_current"]
        for axis in ("source", "rendered", "subtitles"):
            assert [row["segment_id"] for row in playback["cues"][axis]] == [4, 5, 2]
        assert all(hashlib.sha256((folder / name).read_bytes()).hexdigest() == sha for name, sha in protected.items())
    finally:
        manager.close()


@pytest.mark.parametrize("state", ["sent", "unknown", "received"])
def test_structure_change_and_new_consent_never_replay_uncommitted_real_wire(tmp_path, monkeypatch, state):
    from yt2zh.backends import omlx_client

    manager, runner, asr, unused, tts, aligner = _waiting_source_job(tmp_path)
    try:
        connections = []
        def forbidden_transport(*args, **kwargs):
            connections.append((args, kwargs))
            pytest.fail("structure editing replayed provider transport")
        monkeypatch.setattr(omlx_client.http.client, "HTTPConnection", forbidden_transport)

        class WireSummary(_OrderedTranslator):
            def __init__(self):
                super().__init__()
                self.client = omlx_client.OmlxClient(base_url="http://127.0.0.1:9/v1", timeout=1)
                self.client.request_config_hash = runner.options.services.role_fingerprint("translate")

            def summarize_terms(self, segments):
                self.client._post_json("/chat/completions", {
                    "model": "source-structure-wire-fixture", "max_tokens": 128,
                    "messages": [{"role": "user", "content": "\n".join(row.text for row in segments)}]})
                return super().summarize_terms(segments)

        translator = WireSummary()
        runner.backends.translator = translator
        runner._bind_backend_cancellation()
        captured = []
        class PreparedCaptured(Exception):
            pass
        def capture(event):
            assert event["phase"] == "prepared"
            captured.append(dict(event))
            raise PreparedCaptured()
        translator.client.set_request_observer(capture)
        with request_scope(None, "terms", "translate"), pytest.raises(PreparedCaptured):
            translator.summarize_terms(source_review.load_effective_transcript(runner.job_dir).segments)
        assert len(captured) == 1 and not connections
        event = captured[0]
        with request_scope(None, "terms", "translate"):
            attempt = runner.requests(event)
        runner.requests({**event, "phase": "sent", "attempt_id": attempt})
        if state != "sent":
            runner.requests({**event, "phase": state, "attempt_id": attempt})
        before = (runner.job_dir / JOURNAL_NAME).read_bytes()
        runner.requests = RequestJournal(runner.job_dir)
        runner._bind_backend_cancellation()
        monkeypatch.setattr(runner.requests, "authorize_reexecution",
                            lambda *a, **k: pytest.fail("structure consent authorized replay"))
        value = manager.get_source_review(runner.job_id)
        saved = manager.save_source_structure(runner.job_id, value["revision"], value["translation_revision"],
            value["max_segment_id"], [{"kind": "split", "id": 1, "split_at": len("Shared"), "at": 2}])
        assert [row["id"] for row in saved["segments"]] == [3, 4, 2]
        assert (runner.job_dir / JOURNAL_NAME).read_bytes() == before
        checkpoint = manager.source_review_checkpoint(runner.job_id)
        manager.confirm_source_review_checkpoint(runner.job_id, checkpoint["token"], True, synchronous=True)
        assert runner.status.state == "failed" and runner.status.error.code == "REQUEST_RESULT_UNKNOWN"
        manager.confirm_source_review_checkpoint(runner.job_id, checkpoint["token"], True, synchronous=True)
        manager.run_sync(runner, runner.status.url)
        assert runner.status.state == "failed" and runner.status.error.code == "REQUEST_RESULT_UNKNOWN"
        assert not connections and not translator.calls and not tts.calls and not aligner.calls
        assert asr.calls == 1
        assert not (runner.job_dir / review.TRANSLATION).exists()
        assert (runner.job_dir / JOURNAL_NAME).read_bytes() == before
    finally:
        manager.close()


def _capture_old_audio_request(runner, monkeypatch, stage):
    """Persist an actual backend's wire identity without opening transport."""
    from yt2zh.backends import omlx_client
    from yt2zh.backends.omlx_tts import OmlxTTS
    from yt2zh.backends.omlx_translate import OmlxTranslate

    connections, events = [], []
    def forbidden_transport(*args, **kwargs):
        connections.append((args, kwargs))
        pytest.fail("received old audio request reached a provider")
    monkeypatch.setattr(omlx_client.http.client, "HTTPConnection", forbidden_transport)
    client = omlx_client.OmlxClient(base_url="http://127.0.0.1:9/v1", timeout=1)
    client.request_role = "tts" if stage == "synthesize" else "rewrite"
    client.request_config_hash = runner.options.services.role_fingerprint(client.request_role)
    class PreparedCaptured(Exception):
        pass
    def capture(event):
        assert event["phase"] == "prepared"
        events.append(dict(event))
        raise PreparedCaptured()
    client.set_request_observer(capture)
    operation = "segment:1" if stage == "synthesize" else "segment:1:rewrite:1"
    with request_scope(None, operation, stage), pytest.raises(PreparedCaptured):
        if stage == "synthesize":
            OmlxTTS(model="Qwen3-TTS-1.7B-CustomVoice-fixture", client=client).synthesize(
                "共享句。", runner.job_dir / "old-audio-never-written.wav", None, None)
        else:
            OmlxTranslate(model="structure-wire-fixture", client=client).rewrite_shorter("共享句。", 2)
    assert len(events) == 1 and not connections
    with request_scope(None, operation, stage):
        attempt = runner.requests(events[0])
    runner.requests({**events[0], "phase": "sent", "attempt_id": attempt})
    runner.requests({**events[0], "phase": "received", "attempt_id": attempt})
    return attempt, connections


@pytest.mark.parametrize("stage", ["synthesize", "align"])
def test_structure_barrier_preserves_received_audio_until_explicit_retry(tmp_path, monkeypatch, stage):
    manager, runner, asr, translator, tts, aligner = _waiting_source_job(tmp_path)
    folder = runner.job_dir
    try:
        first = manager.source_review_checkpoint(runner.job_id)
        manager.confirm_source_review_checkpoint(runner.job_id, first["token"], True, synchronous=True)
        assert runner.status.state == "done", runner.status.error
        attempt, connections = _capture_old_audio_request(runner, monkeypatch, stage)
        original_translation = (folder / review.TRANSLATION).read_bytes()
        old_calls = (asr.calls, len(translator.calls), len(tts.calls), len(aligner.calls))
        value = manager.get_source_review(runner.job_id)
        manager.save_source_structure(runner.job_id, value["revision"], value["translation_revision"],
            value["max_segment_id"], [{"kind": "split", "id": 1, "split_at": len("Shared"), "at": 2}])
        active = review.read_json(folder / source_review.NAME)
        assert attempt in active["request_barrier"]
        assert [row["id"] for row in active["segments"]] == [3, 4, 2]
        # Editing remains available while old work is unresolved; every new
        # structure generation must carry that same unresolved attempt.
        current = manager.get_source_review(runner.job_id)
        manager.save_source_structure(runner.job_id, current["revision"], current["translation_revision"],
            current["max_segment_id"], [{"kind": "retime", "id": 3, "start": .1, "end": 1.9}])
        assert attempt in review.read_json(folder / source_review.NAME)["request_barrier"]
        # Source confirmation is still available; its barrier runs after consent.
        assert manager.run_sync(runner, runner.status.url).state == "awaiting_review"
        before = (folder / JOURNAL_NAME).read_bytes()
        runner.requests = RequestJournal(folder)
        checkpoint = manager.source_review_checkpoint(runner.job_id)
        with monkeypatch.context() as guard:
            guard.setattr(runner.requests, "authorize_reexecution",
                          lambda *a, **k: pytest.fail("ordinary source consent authorized received audio"))
            manager.confirm_source_review_checkpoint(runner.job_id, checkpoint["token"], True, synchronous=True)
            assert runner.status.state == "failed" and runner.status.error.code == "REQUEST_RESULT_UNKNOWN"
            assert runner.status.error.stage == stage
            manager.confirm_source_review_checkpoint(runner.job_id, checkpoint["token"], True, synchronous=True)
            manager.run_sync(runner, runner.status.url)
        assert old_calls == (asr.calls, len(translator.calls), len(tts.calls), len(aligner.calls))
        assert not connections and (folder / JOURNAL_NAME).read_bytes() == before
        assert (folder / review.TRANSLATION).read_bytes() == original_translation
        # The ordinary rerun entrance still cannot authorize received work.
        blocked = manager.run_sync(runner, runner.status.url, "translate", retry_unknown_requests=False)
        assert blocked.state == "failed" and blocked.error.code == "REQUEST_RESULT_UNKNOWN"
        pending = next(row for row in runner.requests._data["attempts"] if row["attempt_id"] == attempt)
        assert pending["state"] == "received" and not pending.get("retry_authorized", False)
        assert old_calls == (asr.calls, len(translator.calls), len(tts.calls), len(aligner.calls))
        # Only the existing explicit retry option opens this generation barrier.
        done = manager.run_sync(runner, runner.status.url, "translate", retry_unknown_requests=True)
        assert done.state == "done", done.error
        authorized = next(row for row in runner.requests._data["attempts"] if row["attempt_id"] == attempt)
        assert authorized["retry_authorized"]
        assert asr.calls == old_calls[0] and translator.calls[-1] == [3, 4, 2]
        assert not connections
    finally:
        manager.close()


def test_verified_received_alignment_object_can_complete_a_captured_structure_barrier(tmp_path):
    from test_forced_alignment_cache import context, align as known_align, object_path

    ctx, audio, backend, unused = context(tmp_path)
    first = known_align(ctx, audio, text="Hello world.")
    attempt = ctx.requests._data["attempts"][-1]["attempt_id"]
    assert ctx.requests._data["attempts"][-1]["state"] == "received"
    object_bytes = object_path(ctx, first.key).read_bytes()
    wavutil.write_wav(tmp_path / "01_source.wav", wavutil.sine(1))
    review.atomic_json(tmp_path / "03_transcript.json", TranscriptArtifact(segments=[
        Segment(id=1, start=0, end=1, text="Hello world.")]).model_dump())
    value = source_review.get_source_review(tmp_path)
    source_structure.save(tmp_path, value["revision"], value["translation_revision"], value["max_segment_id"],
                          [{"kind": "split", "id": 1, "split_at": len("Hello"), "at": .5}])
    with pytest.raises(RequestReplayBlocked):
        source_structure.assert_request_barrier(tmp_path)
    # The old exact-PCM/text object remains locally recoverable. A consumer can
    # mark this exact attempt complete only after its full receipt validates.
    recovered = known_align(ctx, audio, text="Hello world.")
    assert recovered.cache_hit and recovered.words == first.words and len(backend.calls) == 1
    assert object_path(ctx, first.key).read_bytes() == object_bytes
    ctx.requests.mark_attempt_completed(attempt)
    before = (tmp_path / JOURNAL_NAME).read_bytes()
    source_structure.assert_request_barrier(tmp_path)
    assert (tmp_path / JOURNAL_NAME).read_bytes() == before
    assert ctx.requests._data["attempts"][-1]["state"] == "completed"


def test_original_layout_received_object_recovery_keeps_existing_semantics(tmp_path):
    from test_forced_alignment_cache import context, align as known_align, object_path

    ctx, audio, backend, unused = context(tmp_path)
    first = known_align(ctx, audio)
    assert ctx.requests._data["attempts"][-1]["state"] == "received"
    before = (tmp_path / JOURNAL_NAME).read_bytes()
    original = object_path(ctx, first.key).read_bytes()
    source_structure.assert_request_barrier(tmp_path)
    repeated = known_align(ctx, audio)
    assert repeated.cache_hit and repeated.key == first.key and len(backend.calls) == 1
    assert object_path(ctx, first.key).read_bytes() == original
    assert (tmp_path / JOURNAL_NAME).read_bytes() == before


@pytest.mark.parametrize("stage", ["synthesize", "align"])
def test_missing_captured_request_cannot_be_forgotten_by_another_structure_save(tmp_path, monkeypatch, stage):
    manager, runner, asr, translator, tts, aligner = _waiting_source_job(tmp_path)
    folder = runner.job_dir
    try:
        attempt, connections = _capture_old_audio_request(runner, monkeypatch, stage)
        value = manager.get_source_review(runner.job_id)
        manager.save_source_structure(runner.job_id, value["revision"], value["translation_revision"],
            value["max_segment_id"], [{"kind": "split", "id": 1, "split_at": len("Shared"), "at": 2}])
        assert attempt in review.read_json(folder / source_review.NAME)["request_barrier"]
        journal = review.read_json(folder / JOURNAL_NAME)
        journal["attempts"] = [row for row in journal["attempts"] if row["attempt_id"] != attempt]
        review.atomic_json(folder / JOURNAL_NAME, journal)
        before = {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*") if path.is_file()}
        with pytest.raises(review.ReviewError) as missing:
            source_structure.assert_request_barrier(folder)
        assert missing.value.code == "SOURCE_REVISION_INVALID"
        current = manager.get_source_review(runner.job_id)
        with pytest.raises(review.ReviewError) as save:
            manager.save_source_structure(runner.job_id, current["revision"], current["translation_revision"],
                current["max_segment_id"], [{"kind": "retime", "id": 3, "start": .1, "end": 1.9}])
        assert save.value.code == "SOURCE_REVISION_INVALID"
        assert {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*") if path.is_file()} == before
        assert asr.calls == 1 and not translator.calls and not tts.calls and not aligner.calls and not connections
        assert not (folder / review.TRANSLATION).exists()
    finally:
        manager.close()
