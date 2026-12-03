"""Received abnormal inputs can shrink; unknown requests never become retries."""
import json
from array import array
import wave

import pytest

from yt2zh import asr_local_recovery as local, review, wavutil
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, _scope
from yt2zh.pcm_windows import PCMWindow, write_pcm_window
from yt2zh.schemas import Segment, Word
from yt2zh.stages import transcribe
from test_transcribe_windows import context, document


def loop(seconds):
    return [Segment(id=1, start=0, end=seconds, text="Oh, " * 160)]


def useful(seconds, text="The recovered complete spoken clause.", words=False):
    return [Segment(id=1, start=0, end=seconds, text=text,
        words=[Word(start=.1, end=seconds-.1, text=text)] if words else [])]


def cache_files(folder):
    return {p.name: p.read_bytes() for p in folder.glob("*.json")}


def wav_pcm(path):
    with wave.open(str(path), "rb") as stream:
        rate, frames = stream.getframerate(), stream.getnframes()
        return rate, frames, stream.readframes(frames)


@pytest.mark.parametrize('offset', [0, 313])
def test_recovery_prefers_nearby_complete_pause_and_keeps_padding_and_every_frame(tmp_path, offset):
    rate = 1000
    samples = array('h', [7000]) * (offset + 8000)
    samples[offset+4600:offset+4800] = array('h', [0]) * 200
    source = tmp_path / 'source.wav'; wavutil.write_wav(source, samples, rate)
    parent = PCMWindow(1, offset, offset+8000, rate, 7000, 7000, 'parent')
    parts = local._split(source, parent, lambda: False)
    assert len(parts) == 2
    first, second = parts
    assert first.start_frame == offset and first.end_frame == second.start_frame == offset+4700
    assert second.end_frame == parent.end_frame
    assert all(part.cut == 'bounded_local_recovery_quiet_valley_not_word_alignment' for part in parts)
    full = bytearray()
    for index, part in enumerate(parts):
        clip = tmp_path / f'child{index}.wav'; write_pcm_window(source, part, clip)
        unused_rate, frames, pcm = wav_pcm(clip)
        assert frames == part.end_frame-part.start_frame
        assert (pcm[-120:] if index == 0 else pcm[:120]) == b'\x00'*120
        full.extend(pcm)
    assert full == samples[offset:].tobytes()


@pytest.mark.parametrize('pause', [None, (3990, 4010), (6500, 8000)])
def test_recovery_does_not_treat_single_hop_or_distant_tail_as_safe_midpoint(tmp_path, pause):
    samples = array('h', [7000]) * 8000
    if pause:
        samples[pause[0]:pause[1]] = array('h', [0]) * (pause[1]-pause[0])
    source = tmp_path / 'source.wav'; wavutil.write_wav(source, samples, 1000)
    parts = local._split(source, PCMWindow(1, 0, 8000, 1000, 7000, 7000, 'parent'), lambda: False)
    assert parts[0].end_frame == parts[1].start_frame
    assert 3650 <= parts[0].end_frame <= 4350
    assert all(part.cut == 'bounded_local_recovery_energy_cut_not_word_alignment' for part in parts)
    assert sum(part.end_frame-part.start_frame for part in parts) == 8000


def test_recovery_keeps_complete_silence_without_manufacturing_speech(tmp_path):
    source = tmp_path / 'source.wav'; wavutil.write_wav(source, array('h', [0])*8000, 1000)
    parts = local._split(source, PCMWindow(1, 0, 8000, 1000, 0, 0, 'parent'), lambda: False)
    assert [(p.start_frame,p.end_frame) for p in parts] == [(0,4000),(4000,8000)]
    assert all(p.rms == p.peak == 0 for p in parts)


def recoverable(tmp_path, *, seconds=30, words=False):
    ctx, backend, canceled, events = context(tmp_path, seconds=seconds)
    observed = []
    def recognize(path, duration):
        if path.stem == "window_0001":
            return loop(duration)
        if path.stem.startswith("recovery-raw_"):
            operation = _scope.get()[1]
            depth, first, last = map(int, operation.split(":")[-3:])
            rate, frames, actual = wav_pcm(path)
            unused_rate, unused_frames, source = wav_pcm(ctx.job_dir / "01_source.wav")
            assert frames == last-first and actual == source[2*first:2*last]
            observed.append((depth, first, last, rate, actual))
            return useful(duration, words=words)
        return useful(duration)
    backend.local = recognize
    return ctx, backend, canceled, events, observed


@pytest.mark.parametrize("words", [False, True])
def test_received_abnormal_parent_recovers_only_smaller_exact_pcm_and_keeps_original(tmp_path, words):
    ctx, backend, _, _, observed = recoverable(tmp_path, words=words)
    transcribe.run(ctx)
    result = document(tmp_path)
    folder = tmp_path / "03_asr_cache"
    parent = folder / "window_0001.json"
    assert json.loads(parent.read_text())["segments"][0]["text"] == "Oh, " * 160
    provenance = result["_asr_timing"]["local_recovery"]
    assert provenance["schema"] == 1 and len(provenance["roots"]) == 1
    assert len(observed) == 2
    assert observed[0][1] == 0 and observed[0][2] == observed[1][1]
    original_end = json.loads(parent.read_text())["binding"]["end_frame"]
    assert observed[1][2] == original_end
    assert all(depth == 1 and 0 < last-first < original_end for depth, first, last, _, _ in observed)
    assert result["segments"][0]["source_window"]["index"] == 1
    assert result["segments"][1]["source_window"]["index"] == 2
    for cue in result["segments"]:
        window = cue["source_window"]
        assert window["start"] <= cue["start"] < cue["end"] <= window["end"]
        assert ("ASR_LOCAL_RECOVERED" in cue["quality_flags"]) == (window["index"] <= 2)
        if cue["words"]:
            assert all(cue["start"] <= w["start"] < w["end"] <= cue["end"] for w in cue["words"])
    assert all(x.name.endswith(".json") for x in folder.iterdir())
    assert backend.sent.count("window_0001.wav") == backend.sent.count("01_source.wav") == 1


def test_successful_recovery_resume_is_stable_and_does_not_repost_any_request(tmp_path):
    ctx, backend, _, _, _ = recoverable(tmp_path)
    transcribe.run(ctx)
    transcript = (tmp_path / "03_transcript.json").read_bytes()
    before = cache_files(tmp_path / "03_asr_cache")
    sent = backend.sent[:]
    ctx.requests = backend.journal = RequestJournal(tmp_path)
    transcribe.run(ctx)
    assert backend.sent == sent
    assert (tmp_path / "03_transcript.json").read_bytes() == transcript
    after = cache_files(tmp_path / "03_asr_cache")
    assert all(after[name] == data for name, data in before.items() if name != "timing-summary.json")


def test_changed_split_policy_keeps_old_evidence_and_does_not_send_new_child_requests(tmp_path, monkeypatch):
    ctx, backend, _, _, _ = recoverable(tmp_path)
    review.atomic_json(tmp_path / 'job.json', {'options': ctx.options.model_dump()})
    transcribe.run(ctx)
    before = cache_files(tmp_path / '03_asr_cache'); sent = backend.sent[:]
    monkeypatch.setattr(local, 'LOCAL_SPLIT_POLICY', {**local.LOCAL_SPLIT_POLICY, 'version': 999})
    readonly = local.inspect_local_recoveries(tmp_path)
    assert readonly['items'][0]['current_binding'] is False
    with pytest.raises(StageError, match='不同分窗策略'):
        transcribe.run(ctx)
    assert backend.sent == sent
    assert cache_files(tmp_path / '03_asr_cache') == before


def test_changed_split_policy_cannot_hide_old_unknown_request(tmp_path, monkeypatch):
    ctx, backend, _, _, _ = recoverable(tmp_path)
    original = backend.local
    def missing(path, seconds):
        if path.stem.startswith('recovery-raw_'):
            raise StageError('NETWORK_FAILED', 'Unknown original child')
        return original(path, seconds)
    backend.local = missing
    with pytest.raises(RequestReplayBlocked):
        transcribe.run(ctx)
    before = cache_files(tmp_path / '03_asr_cache'); sent = backend.sent[:]
    monkeypatch.setattr(local, 'LOCAL_SPLIT_POLICY', {**local.LOCAL_SPLIT_POLICY, 'version': 999})
    backend.local = original
    with pytest.raises(RequestReplayBlocked):
        transcribe.run(ctx)
    assert backend.sent == sent
    assert cache_files(tmp_path / '03_asr_cache') == before


def test_saved_bad_parent_uses_original_bytes_then_new_independent_child_inputs(tmp_path):
    ctx, backend, _, _, _ = recoverable(tmp_path)
    original = backend.local
    def fail_first_child(path, seconds):
        if path.stem.startswith("recovery-raw_"):
            raise StageError("NETWORK_FAILED", "Dropped synthetic reply")
        return original(path, seconds)
    backend.local = fail_first_child
    with pytest.raises(RequestReplayBlocked):
        transcribe.run(ctx)
    parent = tmp_path / "03_asr_cache/window_0001.json"
    saved = parent.read_bytes(); sent = backend.sent[:]
    backend.local = original
    ctx.requests = backend.journal = RequestJournal(tmp_path)
    with pytest.raises(RequestReplayBlocked):
        transcribe.run(ctx)
    assert parent.read_bytes() == saved and backend.sent == sent
    assert backend.sent.count("window_0001.wav") == 1


def test_unknown_second_child_preserves_first_child_and_blocks_ordinary_resume(tmp_path):
    ctx, backend, _, _, observed = recoverable(tmp_path)
    original = backend.local
    def one_unknown(path, seconds):
        if path.stem.startswith("recovery-raw_") and len(observed) == 1:
            raise StageError("NETWORK_FAILED", "Second child response unknown")
        return original(path, seconds)
    backend.local = one_unknown
    with pytest.raises(RequestReplayBlocked):
        transcribe.run(ctx)
    folder = tmp_path / "03_asr_cache"
    successful = list(folder.glob("recovery-raw_*.json"))
    assert len(successful) == 1
    saved = successful[0].read_bytes(); sent = backend.sent[:]
    backend.local = original; ctx.requests = backend.journal = RequestJournal(tmp_path)
    with pytest.raises(RequestReplayBlocked):
        transcribe.run(ctx)
    assert backend.sent == sent and successful[0].read_bytes() == saved
    assert not (tmp_path / "03_transcript.json").exists()


def test_cancel_after_child_response_resumes_from_saved_child_without_resend(tmp_path):
    ctx, backend, canceled, _, observed = recoverable(tmp_path)
    original = backend.local
    def stop(path, seconds):
        result = original(path, seconds)
        if path.stem.startswith("recovery-raw_") and len(observed) == 1:
            canceled["value"] = True
        return result
    backend.local = stop
    with pytest.raises(JobCanceledError):
        transcribe.run(ctx)
    folder = tmp_path / "03_asr_cache"; first = next(folder.glob("recovery-raw_*.json"))
    saved = first.read_bytes(); first_name = first.with_suffix(".wav").name
    canceled["value"] = False; backend.local = original
    transcribe.run(ctx)
    assert backend.sent.count(first_name) == 1 and first.read_bytes() == saved
    assert (tmp_path / "03_transcript.json").exists()


@pytest.mark.parametrize("child_kind", ["repeated", "empty"])
def test_unusable_children_stop_at_bounded_depth_without_turning_parent_into_silence(tmp_path, child_kind):
    ctx, backend, _, _, _ = recoverable(tmp_path)
    def bad(path, seconds):
        if path.stem == "window_0001" or child_kind == "repeated":
            return loop(seconds)
        return []
    backend.local = bad
    with pytest.raises(StageError) as failure:
        transcribe.run(ctx)
    assert failure.value.code == "ASR_TIMING_EVIDENCE_INSUFFICIENT"
    child_sent = [name for name in backend.sent if name.startswith("recovery-raw_")]
    assert 1 <= len(child_sent) <= local.MAX_REQUESTS_PER_ROOT
    assert not (tmp_path / "03_transcript.json").exists()
    before = cache_files(tmp_path / "03_asr_cache"); sent = backend.sent[:]
    transcribe_cache = json.loads((tmp_path / "03_asr_cache/window_0001.json").read_text())
    assert transcribe_cache["segments"][0]["text"] == "Oh, " * 160
    with pytest.raises(StageError):
        transcribe.run(ctx)
    assert backend.sent == sent
    after = cache_files(tmp_path / "03_asr_cache")
    assert all(after[name] == value for name, value in before.items())


def test_smaller_second_level_recovers_received_bad_child_without_resending_it(tmp_path):
    ctx, backend, _, _, _ = recoverable(tmp_path)
    original = backend.local
    def second_level(path, seconds):
        if path.stem.startswith("recovery-raw_") and int(_scope.get()[1].split(":")[-3]) == 1:
            return loop(seconds)
        return original(path, seconds)
    backend.local = second_level
    transcribe.run(ctx)
    child_sent = [name for name in backend.sent if name.startswith("recovery-raw_")]
    assert len(child_sent) == 6 and len(set(child_sent)) == 6
    result = document(tmp_path)["_asr_timing"]["local_recovery"]["roots"][0]
    assert len(result["leaf_frames"]) == 4
    assert len([node for node in result["nodes"] if node["status"] == "received_unusable"]) == 2


@pytest.mark.parametrize("mutation", ["source", "generation", "backend_model", "backend_parameters"])
def test_inflight_input_change_stops_before_next_child_and_keeps_received_cache(tmp_path, mutation):
    ctx, backend, _, _, observed = recoverable(tmp_path)
    original = backend.local
    def mutate(path, seconds):
        result = original(path, seconds)
        if path.stem.startswith("recovery-raw_"):
            if mutation == "source":
                wavutil.write_wav(tmp_path / "01_source.wav", wavutil.sine(30, freq=300, sr=1000), 1000)
            elif mutation == "generation":
                ctx.options.asr_max_chars += 1
            elif mutation == "backend_model":
                backend.model = "different-inflight-model"
            else:
                backend.parameters["seed"] += 1
        return result
    backend.parameters = {"seed": 5}
    backend.local = mutate
    with pytest.raises(StageError, match="音轨或识别生成配置发生变化"):
        transcribe.run(ctx)
    assert len(observed) == 1
    assert len(list((tmp_path / "03_asr_cache").glob("recovery-raw_*.json"))) == 1
    assert not (tmp_path / "03_transcript.json").exists()


@pytest.mark.parametrize("target", ["parent", "saved_child"])
def test_received_evidence_change_stops_before_further_model_calls(tmp_path, target):
    ctx, backend, _, _, observed = recoverable(tmp_path)
    original = backend.local
    def mutate(path, seconds):
        result = original(path, seconds)
        if path.stem.startswith("recovery-raw_"):
            if target == "parent":
                parent = tmp_path / "03_asr_cache/window_0001.json"
                parent.write_bytes(parent.read_bytes() + b" ")
            elif len(observed) == 2:
                first = next((tmp_path / "03_asr_cache").glob("recovery-raw_*.json"))
                first.write_bytes(first.read_bytes() + b" ")
        return result
    backend.local = mutate
    with pytest.raises(StageError, match="已接收响应发生变化"):
        transcribe.run(ctx)
    assert len(observed) == (1 if target == "parent" else 2)
    assert not (tmp_path / "03_transcript.json").exists()


def test_parent_response_changed_while_parsing_cannot_bind_new_unvalidated_hash(tmp_path, monkeypatch):
    ctx, backend, _, _, _ = recoverable(tmp_path)
    original = local._raw
    def changed(path, *args):
        result = original(path, *args)
        if path.name == "window_0001.json":
            path.write_bytes(path.read_bytes() + b" ")
        return result
    monkeypatch.setattr(local, "_raw", changed)
    with pytest.raises(StageError, match="原响应在校验期间发生变化"):
        transcribe.run(ctx)
    assert not any(name.startswith("recovery-raw_") for name in backend.sent)
    assert not (tmp_path / "03_transcript.json").exists()


@pytest.mark.parametrize("corruption", ["digest", "link", "hardlink", "missing_budget", "budget_digest"])
def test_corrupt_child_or_budget_fails_without_additional_model_calls(tmp_path, corruption):
    ctx, backend, _, _, _ = recoverable(tmp_path)
    transcribe.run(ctx)
    folder = tmp_path / "03_asr_cache"; child = next(folder.glob("recovery-raw_*.json"))
    budget = next(folder.glob("recovery-budget_*.json"))
    if corruption == "digest":
        data = json.loads(child.read_text()); data["payload_sha256"] = "0" * 64; child.write_text(json.dumps(data))
    elif corruption in {"link", "hardlink"}:
        saved = tmp_path / "saved-child.json"; saved.write_bytes(child.read_bytes()); child.unlink()
        if corruption == "link": child.symlink_to(saved)
        else:
            import os
            os.link(saved, child)
    elif corruption == "missing_budget": budget.unlink()
    else:
        data = json.loads(budget.read_text()); data["payload_sha256"] = "0" * 64; budget.write_text(json.dumps(data))
    sent = backend.sent[:]
    with pytest.raises(StageError) as error:
        transcribe.run(ctx)
    assert error.value.code == "ASR_CACHE_INVALID" and backend.sent == sent


def test_missing_received_child_cache_does_not_authorize_resubmitting_request(tmp_path):
    ctx, backend, _, _, _ = recoverable(tmp_path)
    transcribe.run(ctx)
    next((tmp_path / "03_asr_cache").glob("recovery-raw_*.json")).unlink()
    sent = backend.sent[:]
    with pytest.raises(RequestReplayBlocked):
        transcribe.run(ctx)
    assert backend.sent == sent


@pytest.mark.parametrize("committed", [False, True])
def test_missing_child_cache_blocks_logical_replay_even_when_wire_key_changes(tmp_path, committed):
    from yt2zh.request_state import digest
    ctx, backend, _, _, _ = recoverable(tmp_path)
    original_transcribe = backend.transcribe
    call_count = {"value":0}
    def varying_wire(path):
        call_count["value"] += 1
        nonce = call_count["value"]
        original_journal = backend.journal
        class Observer:
            def __call__(self,event):
                return original_journal({**event,"request_key":digest([nonce,event["request_key"]])})
        backend.journal = Observer()
        try:return original_transcribe(path)
        finally:backend.journal = original_journal
    backend.transcribe = varying_wire
    transcribe.run(ctx)
    if committed:
        backend.journal.mark_stage_completed("transcribe")
    next((tmp_path / "03_asr_cache").glob("recovery-raw_*.json")).unlink()
    count = call_count["value"]
    sent = backend.sent[:]
    with pytest.raises(RequestReplayBlocked):
        transcribe.run(ctx)
    assert call_count["value"] == count and backend.sent == sent


def test_recovery_budget_is_durable_across_resumes(tmp_path, monkeypatch):
    monkeypatch.setattr(local, "MAX_REQUESTS_PER_SOURCE", 1)
    ctx, backend, _, _, _ = recoverable(tmp_path)
    with pytest.raises(StageError, match="持久请求预算"):
        transcribe.run(ctx)
    assert len([name for name in backend.sent if name.startswith("recovery-raw_")]) == 1
    sent = backend.sent[:]
    with pytest.raises(StageError, match="持久请求预算"):
        transcribe.run(ctx)
    assert backend.sent == sent


def test_four_root_limit_cannot_be_reset_by_ordinary_resume(tmp_path):
    ctx, backend, _, _, _ = recoverable(tmp_path, seconds=70)
    original = backend.local
    backend.local = lambda path,seconds: original(path,seconds) if path.stem.startswith("recovery-raw_") else loop(seconds)
    with pytest.raises(StageError, match="窗口预算已用尽"):
        transcribe.run(ctx)
    budget = json.loads(next((tmp_path / "03_asr_cache").glob("recovery-budget_*.json")).read_text())
    assert len(budget["roots"]) == 4
    sent = backend.sent[:]
    with pytest.raises(StageError, match="窗口预算已用尽"):
        transcribe.run(ctx)
    assert backend.sent == sent


def test_complete_received_short_full_response_can_recover_without_original_resend(tmp_path):
    ctx, backend, _, _, _ = recoverable(tmp_path, seconds=11)
    backend.full = loop
    transcribe.run(ctx)
    assert len([name for name in backend.sent if name.startswith("recovery-raw_")]) == 2
    assert backend.sent.count("01_source.wav") == 1
    saved = (tmp_path / "03_asr_cache/full.json").read_bytes(); sent = backend.sent[:]
    transcribe.run(ctx)
    assert backend.sent == sent and (tmp_path / "03_asr_cache/full.json").read_bytes() == saved


def test_sparse_recovery_requires_actual_omission_comparison_and_recovers_missing_words(tmp_path):
    missing = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen"
    ctx, backend, _, _ = context(tmp_path, seconds=38,
        full=lambda seconds: useful(seconds, missing + ". Later end."))
    def sparse(path, seconds):
        if path.stem in {"window_0001", "window_0002"}:
            return []
        if path.stem.startswith("recovery-raw_"):
            return useful(seconds, missing + ".")
        return useful(seconds, "Later end.")
    backend.local = sparse
    transcribe.run(ctx)
    result = document(tmp_path)
    assert len(result["_asr_timing"]["local_recovery"]["roots"]) == 2
    assert result["_asr_timing"]["coarse_comparison"]["coarse_token_coverage"] >= .9
    assert all(json.loads((tmp_path / "03_asr_cache" / name).read_text())["segments"] == []
               for name in ("window_0001.json", "window_0002.json"))


def test_sparse_coarse_evidence_changed_after_first_child_stops_before_second(tmp_path):
    missing = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen"
    ctx, backend, _, _ = context(tmp_path, seconds=38,
        full=lambda seconds: useful(seconds, missing + ". Later end."))
    def sparse(path, seconds):
        if path.stem in {"window_0001", "window_0002"}:
            return []
        if path.stem.startswith("recovery-raw_"):
            coarse = tmp_path / "03_asr_cache/full.json"
            coarse.write_bytes(coarse.read_bytes() + b" ")
            return useful(seconds, missing + ".")
        return useful(seconds, "Later end.")
    backend.local = sparse
    with pytest.raises(StageError, match="已接收响应发生变化"):
        transcribe.run(ctx)
    assert len([name for name in backend.sent if name.startswith("recovery-raw_")]) == 1
    assert not (tmp_path / "03_transcript.json").exists()


def test_legal_empty_intro_does_not_trigger_recovery_or_extra_requests(tmp_path):
    ctx, backend, _, _ = context(tmp_path,
        full=lambda seconds: useful(seconds, "Later end."),
        local=lambda path,seconds: [] if path.stem == "window_0001" else useful(seconds, "Later end."))
    transcribe.run(ctx)
    assert not list((tmp_path / "03_asr_cache").glob("recovery-*.json"))
    assert "local_recovery" not in document(tmp_path)["_asr_timing"]


def test_recovery_diagnostic_is_read_only_and_does_not_expose_raw_transcription(tmp_path, monkeypatch):
    ctx, backend, _, _, _ = recoverable(tmp_path)
    review.atomic_json(tmp_path / "job.json", {"options": ctx.options.model_dump()})
    transcribe.run(ctx)
    before = {str(p.relative_to(tmp_path)):p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    monkeypatch.setattr(backend, "transcribe", lambda *args:pytest.fail("read query submitted ASR"))
    report = local.inspect_local_recoveries(tmp_path)
    assert report["state"] == "recorded" and len(report["items"]) == 1
    item = report["items"][0]
    assert item["status"] == "recovered" and item["current_binding"]
    assert item["parent_window_index"] == 1 and item["start"] == 0 < item["end"]
    assert item["child_requests"] == 2 and item["uncertain_requests"] == 0
    assert item["can_automatically_retry"] is False
    assert "Oh, " not in json.dumps(report) and "The recovered complete" not in json.dumps(report)
    assert {str(p.relative_to(tmp_path)):p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before


def test_readonly_diagnostic_marks_changed_generation_stale_without_recovery(tmp_path):
    ctx, backend, _, _, _ = recoverable(tmp_path)
    review.atomic_json(tmp_path / "job.json", {"options": ctx.options.model_dump()})
    transcribe.run(ctx)
    ctx.options.asr_max_chars += 1
    review.atomic_json(tmp_path / "job.json", {"options": ctx.options.model_dump()})
    sent = backend.sent[:]
    report = local.inspect_local_recoveries(tmp_path)
    assert not report["items"][0]["current_binding"] and backend.sent == sent


@pytest.mark.parametrize("corrupt", ["token", "node", "linked"])
def test_readonly_diagnostic_rejects_invalid_or_linked_provenance(tmp_path, corrupt):
    ctx, backend, _, _, _ = recoverable(tmp_path)
    transcribe.run(ctx)
    path = next((tmp_path / "03_asr_cache").glob("recovery-result_*.json"))
    if corrupt == "linked":
        other = tmp_path / "old-diagnostic.json"; other.write_bytes(path.read_bytes()); path.unlink(); path.symlink_to(other)
    else:
        value = json.loads(path.read_text())
        if corrupt == "token": value["token"] = "0" * 64
        else: value["nodes"][0]["start_frame"] = -1
        path.write_text(json.dumps(value))
    sent = backend.sent[:]
    with pytest.raises(StageError) as failure:
        local.inspect_local_recoveries(tmp_path)
    assert failure.value.code == "ASR_CACHE_INVALID" and backend.sent == sent


def test_empty_recovery_diagnostic_creates_no_directory(tmp_path):
    assert local.inspect_local_recoveries(tmp_path) == {"schema": 1, "state": "none", "items": []}
    assert not list(tmp_path.iterdir())


def test_saved_abnormal_cache_without_received_ledger_cannot_authorize_child_calls(tmp_path, monkeypatch):
    ctx, backend, _, _, _ = recoverable(tmp_path)
    monkeypatch.setattr(local, "MAX_REQUESTS_PER_SOURCE", 0)
    with pytest.raises(StageError, match="持久请求预算"):
        transcribe.run(ctx)
    (tmp_path / "request_attempts.json").unlink()
    sent = backend.sent[:]
    with pytest.raises(StageError, match="完整接收的请求记录"):
        transcribe.run(ctx)
    assert backend.sent == sent


def test_unknown_unrelated_transcription_is_not_hidden_by_successful_cached_recovery(tmp_path):
    from yt2zh.request_state import digest, request_scope
    ctx, backend, _, _, _ = recoverable(tmp_path)
    transcribe.run(ctx)
    journal = backend.journal
    key = digest("another-unconfirmed-ASR-input")
    event = {"request_key": key, "role": "asr", "input_hash": key, "config_hash": key}
    with request_scope(ctx, "other-window", "transcribe"):
        identifier = journal({"phase": "prepared", **event})
        journal({"phase": "sent", "attempt_id": identifier, **event})
        journal({"phase": "unknown", "attempt_id": identifier, **event})
    saved = (tmp_path / "request_attempts.json").read_bytes(); sent = backend.sent[:]
    with pytest.raises(RequestReplayBlocked):
        transcribe.run(ctx)
    assert backend.sent == sent and (tmp_path / "request_attempts.json").read_bytes() == saved


def test_normal_runner_resume_reuses_partial_children_and_stops_at_review_before_tts(tmp_path):
    from yt2zh.backends.mock import mock_backends
    from yt2zh.job import JobRunner
    from yt2zh.schemas import JobOptions
    from test_transcribe_windows import JournalASR
    source = tmp_path / "existing-source.wav"
    wavutil.write_wav(source, wavutil.sine(30))
    options = JobOptions(mock=True, clone_voice=False, review_before_tts=True, output="wav")
    backends = mock_backends()
    runner = JobRunner(str(source), options, backends, tmp_path / "jobs")
    child_count = {"value": 0}
    def local_result(path, seconds):
        if path.stem == "window_0001":
            return loop(seconds)
        if path.stem.startswith("recovery-raw_"):
            child_count["value"] += 1
            if child_count["value"] == 1:
                runner.cancel()
        return useful(seconds)
    backend = JournalASR(runner.requests, local=local_result)
    backends.asr = backend
    assert runner.run(str(source)).state == "canceled"
    parent = runner.job_dir / "03_asr_cache/window_0001.json"
    child = next((runner.job_dir / "03_asr_cache").glob("recovery-raw_*.json"))
    before = {parent.name:parent.read_bytes(), child.name:child.read_bytes()}
    first_child_audio_name = child.with_suffix(".wav").name
    source_bytes = (runner.job_dir / "01_source.wav").read_bytes()
    resumed = JobRunner.from_existing(runner.job_dir, backends)
    backend.journal = resumed.requests
    status = resumed.run(str(source))
    assert status.state == "awaiting_review"
    assert status.stages["transcribe"] == status.stages["translate"] == "done"
    assert status.stages["synthesize"] == "pending"
    assert backend.sent.count("01_source.wav") == backend.sent.count("window_0001.wav") == 1
    assert backend.sent.count(first_child_audio_name) == 1
    assert all((runner.job_dir / "03_asr_cache" / name).read_bytes() == data for name, data in before.items())
    assert (runner.job_dir / "01_source.wav").read_bytes() == source_bytes
    assert all(row["state"] == "completed" for row in resumed.requests._read()["attempts"])
