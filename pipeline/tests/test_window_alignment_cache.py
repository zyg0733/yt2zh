"""Window semantic reuse across revisions without replaying unrelated inference."""
import copy
import hashlib
import json
import shutil
from types import SimpleNamespace

import pytest

from yt2zh import review, wavutil, window_audio_cache as cache
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest, request_scope
from yt2zh.schemas import SynthesisArtifact, TranslationArtifact
from yt2zh.stages import align, window_alignment as windows
from test_window_alignment import prepare, assert_complete
from test_storage import env, plan, clean

SR = wavutil.DEFAULT_SR


def fixture(ctx_factory, monkeypatch, *, two=True):
    ctx = ctx_factory(); ctx.options.clone_voice = False
    specs = [(1, 0, 1, 0, 1, 2)]
    if two: specs += [(2, 2, 3, 2, 3, 2), (3, 4, 5, 4, 5, .5)]
    prepared, groups, unused = prepare(ctx, specs, 5 if two else 1)
    for value in prepared.synthesis.segments: value.text_zh = "甲" * 20
    calls = {"rewrite": [], "tts": []}
    def rewrite(source, text, budget, terms):
        calls["rewrite"].append((source, text, budget, copy.deepcopy(terms)))
        return "乙" * budget
    def synthesize(text, path, ref_audio, ref_text):
        calls["tts"].append(text)
        wavutil.write_wav(path, wavutil.sine(1.1), SR)
    ctx.backends.rewriter = SimpleNamespace(supports_duration_rewrite=True, rewrite_for_duration=rewrite,
        model="translate", rewrite_model="duration", temperature=.3, max_tokens=1000)
    ctx.backends.tts = SimpleNamespace(synthesize=synthesize, model="voice", parameters={"seed": 3})
    save(ctx, prepared.synthesis)
    monkeypatch.setattr(align, "_estimated_atempo", lambda ctx, pcm, factor, sr: wavutil.resample_speed(pcm, factor))
    monkeypatch.setattr(windows.shutil, "which", lambda tool: None)
    return ctx, calls


def save(ctx, synthesis, *, terms=None, summary="same context"):
    (ctx.job_dir / "05_synthesis.json").write_text(synthesis.model_dump_json())
    (ctx.job_dir / "04_translation.json").write_text(TranslationArtifact(
        segments=synthesis.segments, terms=terms or {"terms": []}, summary=summary).model_dump_json())


def run(ctx):
    align.prepare_admission(ctx)
    align.run(ctx)
    return assert_complete(ctx)


def reset(ctx):
    shutil.rmtree(ctx.job_dir / "06_audio", ignore_errors=True)
    for name in ("06_aligned.json", "06_dubbed.wav"):
        (ctx.job_dir / name).unlink(missing_ok=True)


def original(ctx):
    return SynthesisArtifact.model_validate_json((ctx.job_dir / "05_synthesis.json").read_text())


def receipts(ctx):
    return sorted((ctx.job_dir / cache.DIRECTORY).glob("window_*.json"))


def test_compact_source_and_reviewed_inputs_cannot_share_a_window_decision(ctx_factory, monkeypatch):
    ctx, calls = fixture(ctx_factory, monkeypatch, two=False)
    rewriter = ctx.backends.rewriter
    rewriter.client = SimpleNamespace(provider="managed_mlx_text", role="translate")
    run(ctx)
    source_receipt, = receipts(ctx)
    generation = json.loads(source_receipt.read_text())["identity"]["rewrite_generation"]
    assert "compact_translator" in generation and "input_mode" not in generation
    reset(ctx)
    rewriter.compact_reviewed_text = True
    run(ctx)
    assert len(calls["rewrite"]) == 2 and len(receipts(ctx)) == 2
    reviewed_receipt, = set(receipts(ctx)) - {source_receipt}
    reviewed_generation = json.loads(reviewed_receipt.read_text())["identity"]["rewrite_generation"]
    assert reviewed_generation == dict(generation, input_mode="saved_translation")
    reset(ctx)
    assert run(ctx)["_window_timing"]["rewrite_cache"]["hits"] == 1 and len(calls["rewrite"]) == 2


def test_two_overflows_reuse_after_unrelated_cue_edit_and_only_changed_group_rewrites(ctx_factory, monkeypatch):
    ctx, calls = fixture(ctx_factory, monkeypatch)
    first = run(ctx)
    assert first["_window_timing"]["rewrite_cache"] == {"schema": 1, "hits": 0, "generated": 2}
    before = {path.name: path.read_bytes() for path in (ctx.job_dir / cache.DIRECTORY).iterdir()}
    unchanged_05 = {path.name: path.read_bytes() for path in (ctx.job_dir / "05_audio").iterdir()}
    saved = original(ctx); saved.segments[2].text_zh = "无关句的新译文。"
    save(ctx, saved); reset(ctx)
    second = run(ctx)
    assert len(calls["rewrite"]) == len(calls["tts"]) == 2
    assert second["_window_timing"]["rewrite_cache"] == {"schema": 1, "hits": 2, "generated": 0}
    assert all((ctx.job_dir / cache.DIRECTORY / name).read_bytes() == content for name, content in before.items())
    assert all((ctx.job_dir / "05_audio" / name).read_bytes() == content for name, content in unchanged_05.items())
    saved.segments[0].text_zh = "丙" * 20
    save(ctx, saved); reset(ctx)
    third = run(ctx)
    assert len(calls["rewrite"]) == len(calls["tts"]) == 3
    assert third["_window_timing"]["rewrite_cache"] == {"schema": 1, "hits": 1, "generated": 1}
    assert calls["rewrite"][-1][1] == "丙" * 20
    assert third["_window_timing"]["groups"][1]["rewrite_cache"]["key"] == first["_window_timing"]["groups"][1]["rewrite_cache"]["key"]


@pytest.mark.parametrize("change", ["terms", "summary", "model", "max_tokens", "tts_parameters", "bounds", "source", "pcm", "quality", "endpoint", "role_model"])
def test_generation_inputs_invalidate_window_cache(ctx_factory, monkeypatch, change):
    ctx, calls = fixture(ctx_factory, monkeypatch, two=False)
    run(ctx); reset(ctx)
    saved = original(ctx)
    if change == "terms": save(ctx, saved, terms={"terms": [{"en": "Complete", "zh": "完整"}]})
    elif change == "summary": save(ctx, saved, summary="changed actual supplied context")
    elif change == "model": ctx.backends.rewriter.rewrite_model = "other"
    elif change == "max_tokens": ctx.backends.rewriter.max_tokens += 1
    elif change == "tts_parameters": ctx.backends.tts.parameters["seed"] += 1
    elif change == "endpoint": ctx.options.services.profile("rewrite").base_url = "http://localhost:9123/v1"
    elif change == "role_model": ctx.options.services.roles["rewrite"].model_id += "-changed"
    elif change == "bounds":
        saved.segments[0].source_window.end = .99; saved.segments[0].end = .99
        save(ctx, saved)
    elif change == "source": wavutil.write_wav(ctx.job_dir / "01_source.wav", wavutil.sine(1, freq=300), SR)
    elif change == "pcm": wavutil.write_wav(ctx.job_dir / saved.segments[0].tts_path, wavutil.sine(2, freq=300), SR)
    else:
        saved.segments[0].quality_flags.append("ASR_HALLUCINATION_SUSPECTED")
        save(ctx, saved)
    run(ctx)
    assert len(calls["rewrite"]) == len(calls["tts"]) == 2
    assert len(receipts(ctx)) == 2


def test_transport_and_key_configuration_does_not_invalidate_window_identity(ctx_factory, monkeypatch):
    ctx, calls = fixture(ctx_factory, monkeypatch, two=False)
    run(ctx); reset(ctx)
    ctx.backends.rewriter.client = SimpleNamespace(api_key="do-not-serialize", timeout=1, retries=99)
    ctx.backends.tts.client = SimpleNamespace(api_key="different", timeout=2)
    profile = ctx.options.services.profile("rewrite")
    profile.name = "different display name"
    profile.credential_env = "DIFFERENT_LOCAL_SECRET"
    profile.timeout = 999
    profile.concurrency = 3
    monkeypatch.setenv("DIFFERENT_LOCAL_SECRET", "never-serialized-local-test-only")
    run(ctx)
    assert len(calls["rewrite"]) == len(calls["tts"]) == 1
    assert b"do-not-serialize" not in receipts(ctx)[0].read_bytes()
    assert b"never-serialized-local-test-only" not in receipts(ctx)[0].read_bytes()


def test_pcm_placement_upgrade_reuses_accepted_rewrite_without_inference(ctx_factory, monkeypatch):
    from yt2zh import generation_identity
    ctx, calls = fixture(ctx_factory, monkeypatch)
    monkeypatch.setattr(generation_identity, "ALIGNMENT_PLACEMENT_VERSION", 0)
    first = run(ctx)
    before = {path: path.read_bytes() for folder in (cache.DIRECTORY, "05_audio")
              for path in (ctx.job_dir/folder).iterdir()}
    reset(ctx)
    monkeypatch.setattr(generation_identity, "ALIGNMENT_PLACEMENT_VERSION", 1)
    def unexpected(*args):
        pytest.fail("A PCM placement upgrade must reuse accepted rewrite/TTS objects")
    monkeypatch.setattr(ctx.backends.rewriter, "rewrite_for_duration", unexpected)
    monkeypatch.setattr(ctx.backends.tts, "synthesize", unexpected)
    second = run(ctx)
    assert len(calls["rewrite"]) == len(calls["tts"]) == 2
    assert second["_window_timing"]["rewrite_cache"] == {"schema": 1, "hits": 2, "generated": 0}
    assert [group["rewrite_cache"]["key"] for group in first["_window_timing"]["groups"]] == [
        group["rewrite_cache"]["key"] for group in second["_window_timing"]["groups"]]
    assert all(path.read_bytes() == content for path, content in before.items())


@pytest.mark.parametrize("state", ["sent", "unknown"])
def test_unresolved_alignment_blocks_before_any_cache_hit_or_new_request(ctx_factory, monkeypatch, state):
    ctx, calls = fixture(ctx_factory, monkeypatch)
    run(ctx); reset(ctx)
    ctx.requests = RequestJournal(ctx.job_dir)
    key = digest("other-window-uncertain")
    with request_scope(ctx, "other-window", "align"):
        ctx.requests({"phase": "prepared", "request_key": key, "input_hash": key, "config_hash": key, "role": "tts"})
        ctx.requests({"phase": "sent", "request_key": key})
        if state == "unknown": ctx.requests({"phase": state, "request_key": key})
    before = (ctx.job_dir / "request_attempts.json").read_bytes()
    with pytest.raises(RequestReplayBlocked): run(ctx)
    assert len(calls["rewrite"]) == len(calls["tts"]) == 2
    assert not (ctx.job_dir / "06_audio").exists()
    assert (ctx.job_dir / "request_attempts.json").read_bytes() == before


def _observe_window_requests(ctx):
    from test_window_alignment import journal_response
    ctx.requests = RequestJournal(ctx.job_dir)
    rewrite, tts = ctx.backends.rewriter.rewrite_for_duration, ctx.backends.tts.synthesize
    def observed_rewrite(source, text, budget, terms):
        result = rewrite(source, text, budget, terms)
        journal_response(ctx, ["rewrite", source, text, budget, terms])
        return result
    def observed_tts(text, path, ref_audio, ref_text):
        result = tts(text, path, ref_audio, ref_text)
        journal_response(ctx, ["tts", text], role="tts")
        return result
    ctx.backends.rewriter.rewrite_for_duration = observed_rewrite
    ctx.backends.tts.synthesize = observed_tts


@pytest.mark.parametrize("state", ["received", "completed"])
def test_committed_window_objects_restore_without_replaying_received_operations(ctx_factory, monkeypatch, state):
    ctx, calls = fixture(ctx_factory, monkeypatch)
    _observe_window_requests(ctx)
    first = run(ctx)
    if state == "completed": ctx.requests.mark_stage_completed("align")
    assert {row["state"] for row in ctx.requests._read()["attempts"]} == {state}
    journal_before = ctx.requests.path.read_bytes()
    originals = {p: p.read_bytes() for p in (ctx.job_dir / cache.DIRECTORY).iterdir()}
    reset(ctx)
    restored = run(ctx)
    assert len(calls["rewrite"]) == len(calls["tts"]) == 2
    assert restored["_window_timing"]["placements"] == first["_window_timing"]["placements"]
    assert ctx.requests.path.read_bytes() == journal_before
    assert all(p.read_bytes() == data for p, data in originals.items())


@pytest.mark.parametrize("prior_state,authorize", [("received", False), ("received", True), ("completed", False)])
def test_window_new_origin_cannot_replay_received_operation_on_cache_miss(ctx_factory, monkeypatch, prior_state, authorize):
    ctx, calls = fixture(ctx_factory, monkeypatch, two=False)
    rewrite = ctx.backends.rewriter.rewrite_for_duration
    def new_candidate(source, text, budget, terms):
        result = rewrite(source, text, budget, terms)
        return result.replace("乙", "丙") if terms.get("glossary_origin") == "automatic" else result
    ctx.backends.rewriter.rewrite_for_duration = new_candidate
    _observe_window_requests(ctx)
    run(ctx)
    if prior_state == "completed": ctx.requests.mark_stage_completed("align")
    if authorize: ctx.requests.authorize_reexecution("align")
    reset(ctx)
    saved = SynthesisArtifact.model_validate(review.read_json(ctx.job_dir / "05_synthesis.json"))
    save(ctx, saved, terms={"glossary_origin": "automatic", "terms": []})
    originals = {p: p.read_bytes() for p in ctx.job_dir.rglob("*") if p.is_file()}
    if prior_state == "received" and not authorize:
        with pytest.raises(RequestReplayBlocked): run(ctx)
        assert len(calls["rewrite"]) == len(calls["tts"]) == 1
        assert all(p.read_bytes() == data for p, data in originals.items())
    else:
        run(ctx)
        assert len(calls["rewrite"]) == len(calls["tts"]) == 2
        rows = ctx.requests._read()["attempts"]
        assert rows[0]["input_hash"] != rows[2]["input_hash"]
        assert rows[0]["operation_hash"] == rows[2]["operation_hash"]
        assert len(receipts(ctx)) == 2


@pytest.mark.parametrize("authorize", [False, True])
def test_window_tts_received_operation_is_guarded_before_new_synthesis(ctx_factory, monkeypatch, authorize):
    from test_window_alignment import journal_response
    ctx, calls = fixture(ctx_factory, monkeypatch, two=False)
    ctx.requests = RequestJournal(ctx.job_dir)
    with request_scope(ctx, "window:1:segment:1:tts:1", "align"):
        journal_response(ctx, "previous different TTS input", role="tts")
    if authorize: ctx.requests.authorize_reexecution("align")
    before = ctx.requests.path.read_bytes()
    if not authorize:
        with pytest.raises(RequestReplayBlocked): run(ctx)
        assert len(calls["rewrite"]) == 1 and calls["tts"] == []
        assert not receipts(ctx) and not (ctx.job_dir / "06_dubbed.wav").exists()
    else:
        run(ctx)
        assert len(calls["rewrite"]) == len(calls["tts"]) == 1
    assert ctx.requests.path.read_bytes() == before


@pytest.mark.parametrize("corruption", ["receipt", "pcm", "frames", "member", "silent", "quality", "history", "link", "hardlink"])
def test_corrupt_complete_cache_fails_closed_without_inference(ctx_factory, monkeypatch, corruption, tmp_path):
    ctx, calls = fixture(ctx_factory, monkeypatch, two=False)
    run(ctx); reset(ctx)
    path = receipts(ctx)[0]
    value = json.loads(path.read_text())
    entry = value["members"][0]
    audio = next(iter(entry["accepted_audio"].values()))
    wave = ctx.job_dir / cache.DIRECTORY / audio["object"]
    if corruption == "receipt": path.write_text("{")
    elif corruption == "pcm": wave.write_bytes(b"broken WAV")
    elif corruption == "link":
        original_path = tmp_path / "saved-audio"; wave.rename(original_path); wave.symlink_to(original_path)
    elif corruption == "hardlink":
        import os
        os.link(wave, tmp_path / "extra-link")
    else:
        if corruption == "frames": audio["frames"] += 1
        elif corruption == "member": entry["segment"]["text"] = "forged source"
        elif corruption == "quality": entry["segment"]["quality_flags"].append("TTS_SILENT_AUDIO")
        elif corruption == "history": entry["history"][0]["before"]["frames"] += 1
        else:
            wavutil.write_wav(wave, wavutil.silence(1.1), SR)
            audio["file_sha256"] = hashlib.sha256(wave.read_bytes()).hexdigest()
        path.write_text(json.dumps(value))
    with pytest.raises(StageError, match="缓存.*校验失败"): run(ctx)
    assert len(calls["rewrite"]) == len(calls["tts"]) == 1
    assert not (ctx.job_dir / "06_audio").exists()


def test_partial_audio_without_decision_is_not_promoted_and_can_finish_on_explicit_new_run(ctx_factory, monkeypatch):
    ctx, calls = fixture(ctx_factory, monkeypatch, two=False)
    run(ctx); reset(ctx)
    receipts(ctx)[0].unlink()
    retained = {p.name: p.read_bytes() for p in (ctx.job_dir / cache.DIRECTORY).iterdir()}
    run(ctx)
    assert len(calls["rewrite"]) == len(calls["tts"]) == 2
    assert all((ctx.job_dir / cache.DIRECTORY / name).read_bytes() == content for name, content in retained.items())
    assert len(receipts(ctx)) == 1


def test_two_accepted_candidates_restore_entire_history_not_just_final_pcm(ctx_factory, monkeypatch):
    ctx, calls = fixture(ctx_factory, monkeypatch, two=False)
    lengths = iter([1.5, 1.1])
    def synthesize(text, path, ref_audio, ref_text):
        calls["tts"].append(text); wavutil.write_wav(path, wavutil.sine(next(lengths)), SR)
    ctx.backends.tts.synthesize = synthesize
    first = run(ctx); reset(ctx)
    second = run(ctx)
    assert len(calls["rewrite"]) == len(calls["tts"]) == 2
    a = first["_window_timing"]["placements"][0]
    b = second["_window_timing"]["placements"][0]
    assert a["rewrites"] == b["rewrites"] and len(a["rewrites"]) == 2
    assert all((ctx.job_dir / record["after"]["path"]).is_file() for record in b["rewrites"])


def test_cancellation_before_cache_publication_never_commits_decision(ctx_factory, monkeypatch):
    ctx, calls = fixture(ctx_factory, monkeypatch, two=False)
    real_store = cache.WindowObjects.store
    def cancel_store(objects, *args):
        objects.ctx.is_canceled = lambda: True
        return real_store(objects, *args)
    monkeypatch.setattr(cache.WindowObjects, "store", cancel_store)
    with pytest.raises(JobCanceledError): run(ctx)
    assert not receipts(ctx) and not (ctx.job_dir / "06_aligned.json").exists()


@pytest.mark.parametrize("change", ["audio", "text"])
def test_actual_clone_reference_contents_invalidate_window_decision(ctx_factory, monkeypatch, change):
    from yt2zh import reference_audio
    ctx, calls = fixture(ctx_factory, monkeypatch, two=False)
    ctx.options.clone_voice = True
    ref = ctx.job_dir / "05_ref.wav"
    wavutil.write_wav(ref, wavutil.sine(1.5), SR)
    manifest = ctx.job_dir / "05_voice_ref.json"
    manifest.write_text(json.dumps({"ref_text": "Reference speech."}))
    monkeypatch.setattr(reference_audio, "task_reference", lambda job_dir: {
        "state": "current", "audio": "05_ref.wav", "text": json.loads(manifest.read_text())["ref_text"]})
    run(ctx); reset(ctx); run(ctx); reset(ctx)
    assert len(calls["rewrite"]) == 1
    if change == "audio": wavutil.write_wav(ref, wavutil.sine(1.5, freq=333), SR)
    else: manifest.write_text(json.dumps({"ref_text": "Changed reference."}))
    run(ctx)
    assert len(calls["rewrite"]) == len(calls["tts"]) == 2


def test_generation_config_changed_during_tts_cannot_commit_a_window_decision(ctx_factory, monkeypatch):
    ctx, calls = fixture(ctx_factory, monkeypatch, two=False)
    original_synthesize = ctx.backends.tts.synthesize
    def changed(*args):
        original_synthesize(*args)
        ctx.backends.tts.parameters["seed"] = 999
    ctx.backends.tts.synthesize = changed
    with pytest.raises(StageError, match="配置在执行期间变化"): run(ctx)
    assert not receipts(ctx) and not (ctx.job_dir / "06_aligned.json").exists()
    assert len(calls["rewrite"]) == len(calls["tts"]) == 1


@pytest.mark.parametrize("moment", ["load", "restore", "filter"])
def test_generation_config_changed_during_cache_hit_cannot_publish(ctx_factory, monkeypatch, moment):
    ctx, calls = fixture(ctx_factory, monkeypatch, two=False)
    run(ctx); reset(ctx)
    if moment in {"load", "restore"}:
        original_call = getattr(cache.WindowObjects, moment)
        def changed(objects, *args):
            result = original_call(objects, *args)
            ctx.backends.rewriter.max_tokens += 1
            return result
        monkeypatch.setattr(cache.WindowObjects, moment, changed)
    else:
        def changed(ctx, pcm, factor, sr):
            ctx.backends.rewriter.max_tokens += 1
            return wavutil.resample_speed(pcm, factor)
        monkeypatch.setattr(align, "_estimated_atempo", changed)
    with pytest.raises(StageError, match="配置在执行期间变化"): run(ctx)
    assert not (ctx.job_dir / "06_aligned.json").exists() and not (ctx.job_dir / "06_dubbed.wav").exists()
    assert len(calls["rewrite"]) == len(calls["tts"]) == 1


def test_window_object_directory_link_fails_before_request(ctx_factory, monkeypatch, tmp_path):
    ctx, calls = fixture(ctx_factory, monkeypatch, two=False)
    outside = tmp_path / "outside"; outside.mkdir()
    (ctx.job_dir / cache.DIRECTORY).symlink_to(outside, target_is_directory=True)
    with pytest.raises(StageError, match="缓存.*校验失败"): run(ctx)
    assert not calls["rewrite"] and not calls["tts"] and not list(outside.iterdir())


def test_storage_preserves_immutable_window_objects_and_binds_them_to_cleanup_token(env):
    client, manager, runner, source = env
    folder = runner.job_dir / cache.DIRECTORY; folder.mkdir()
    pcm, receipt = folder / "pcm_any.wav", folder / "window_any.json"
    pcm.write_bytes(b"immutable audio"); receipt.write_bytes(b"immutable decision")
    initial = plan(client, runner)
    assert initial["retained_object_files"] == 2
    assert initial["retained_object_bytes"] == len(pcm.read_bytes()) + len(receipt.read_bytes())
    receipt.write_bytes(b"updated decision changes token")
    stale = clean(client, runner, initial["plan_token"])
    assert stale.status_code == 409 and (runner.job_dir / "05_audio/seg_0001.wav").exists()
    assert clean(client, runner).json()["ok"]
    assert pcm.read_bytes() == b"immutable audio" and receipt.read_bytes() == b"updated decision changes token"


def test_storage_rejects_window_object_links_before_deleting_other_cache(env):
    client, manager, runner, source = env
    folder = runner.job_dir / cache.DIRECTORY; folder.mkdir()
    (folder / "pcm_unsafe.wav").symlink_to(source)
    response = client.get(f"/jobs/{runner.job_id}/storage")
    assert response.status_code == 409
    assert (runner.job_dir / "05_audio/seg_0001.wav").read_bytes() == b"cache"
