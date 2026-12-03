"""Bounded acoustic windows, complete PCM and immutable synthesis regressions."""
from array import array
import hashlib
import json
import math
from types import SimpleNamespace

import pytest

from yt2zh import review, wavutil
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.backends.omlx_client import OmlxError
from yt2zh.request_state import RequestJournal, RequestReplayBlocked, digest as request_digest
from yt2zh.schemas import Segment, SourceWindow, SynthesisArtifact, TranslationArtifact
from yt2zh.stages import align, window_alignment as windows

SR = wavutil.DEFAULT_SR


def segment(identifier=1, window=(1, 0, 2), start=0, end=1):
    index, a, b = window
    return Segment(id=identifier, start=start, end=end, text="Complete source sentence.", text_zh="完整译文。",
                   source_window=SourceWindow(index=index, start=a, end=b), quality_flags=["ASR_TIMING_ESTIMATED"])


def prepare(ctx, specs, total):
    values = []
    folder = ctx.job_dir / "05_audio"; folder.mkdir()
    wavutil.write_wav(ctx.job_dir/"01_source.wav", wavutil.sine(total), SR)
    for identifier, (index, a, b, start, end, seconds) in enumerate(specs, 1):
        value = segment(identifier, (index, a, b), start, end)
        value.tts_path = f"05_audio/seg_{identifier:04d}.wav"
        value.tts_status = "generated"; value.tts_duration = seconds
        wavutil.write_wav(ctx.job_dir/value.tts_path, wavutil.sine(seconds, freq=200+identifier*23), SR)
        values.append(value)
    synthesis = SynthesisArtifact(segments=values)
    (ctx.job_dir/"05_synthesis.json").write_text(synthesis.model_dump_json())
    names = ["01_source.wav", "05_synthesis.json", *[s.tts_path for s in values]]
    prepared = SimpleNamespace(synthesis=synthesis, total=total,
        stamps={name: align._input_stamp(ctx.job_dir/name) for name in names},
        usable={s.id for s in values})
    before = {name: (ctx.job_dir/name).read_bytes() for name in names if name.startswith("05")}
    return prepared, windows.plan_windows(values, total), before


def assert_complete(ctx):
    artifact = json.loads((ctx.job_dir/"06_aligned.json").read_text())
    timing = artifact["_window_timing"]
    sr, timeline = wavutil.read_wav(ctx.job_dir/"06_dubbed.wav")
    assert sr == timing["sample_rate"] == SR and len(timeline) == timing["capacity_frames"]
    previous = 0
    for group in timing["groups"]:
        for placement in group["placements"]:
            a, b = placement["start_frame"], placement["end_frame"]
            _, clip = wavutil.read_wav(ctx.job_dir/placement["path"])
            assert previous <= a < b <= group["end_capacity_frame"]
            assert a >= group["start_frame"]
            assert len(clip) == placement["frames"] == b-a
            assert hashlib.sha256(clip.tobytes()).hexdigest() == placement["pcm_sha256"]
            assert timeline[a:b] == clip
            assert not any(timeline[previous:a])
            previous = b
    assert not any(timeline[previous:])
    assert all("ALIGN_WINDOW_REFLOW" in s["quality_flags"] for s in artifact["segments"])
    assert not any("ALIGN_TRUNCATED" in s["quality_flags"] for s in artifact["segments"])
    return artifact


def test_plan_unwindowed_keeps_existing_route_and_index_gaps_are_valid():
    assert windows.plan_windows([Segment(id=1, start=0, end=1, text="legacy")], 5) == []
    groups = windows.plan_windows([segment(), segment(2, (3, 3, 4), 3, 4)], 5)
    assert [g.index for g in groups] == [1, 3]
    assert groups[0].end_capacity == 2.25 and groups[1].end_capacity == 4.25


@pytest.mark.parametrize("kind", ["mixed", "different_bounds", "reappearing_index", "overlap", "too_long", "past_total", "crossing_segment", "ids", "reversed_time", "bad_method"])
def test_plan_rejects_invalid_or_mixed_window_provenance(kind):
    values = [segment(), segment(2, (2, 3, 4), 3, 4)]
    if kind == "mixed": values[1].source_window = None
    elif kind == "different_bounds": values[1] = segment(2, (1, 0, 3), 1, 2)
    elif kind == "reappearing_index": values += [segment(3, (1, 0, 2), 4, 4.5)]
    elif kind == "overlap": values[1] = segment(2, (2, 1.5, 4), 1.5, 4)
    elif kind == "too_long": values[0].source_window = SourceWindow(index=1, start=0, end=13)
    elif kind == "past_total": values[1].source_window = SourceWindow(index=2, start=3, end=11)
    elif kind == "crossing_segment": values[0].end = 2.01
    elif kind == "ids": values[1].id = 1
    elif kind == "reversed_time": values = [segment(1, start=1, end=1.5), segment(2, start=.2, end=.8)]
    else: values[0].source_window = SourceWindow.model_construct(index=1, start=0, end=2, method="forged")
    with pytest.raises(StageError) as failure: windows.plan_windows(values, 10)
    assert failure.value.code == "ALIGN_FAILED"


@pytest.mark.parametrize("total", [0, -1, math.inf, math.nan])
def test_plan_rejects_invalid_total(total):
    with pytest.raises(StageError): windows.plan_windows([segment()], total)


def test_short_soft_anchors_share_only_own_window_and_05_is_immutable(ctx_factory):
    ctx = ctx_factory()
    prepared, groups, before = prepare(ctx, [(1, 0, 4, 0, .65, 1.36), (1, 0, 4, .65, 3, 2.4),
                                           (2, 6, 8, 6, 7, 1)], total=9)
    ctx.backends = None  # This stage must not need any model backend.
    windows.run_windowed(ctx, prepared, groups)
    artifact = assert_complete(ctx)
    assert artifact["segments"][2]["rendered_start"] == 6
    assert artifact["_window_timing"]["source_timing"] == "asr_pcm_window_not_word_alignment"
    assert all((ctx.job_dir/name).read_bytes() == raw for name, raw in before.items())
    assert not (ctx.job_dir/"06_audio").exists()


def test_future_window_pressure_never_pulls_earlier_window_backward(ctx_factory, tmp_path, monkeypatch):
    monkeypatch.setattr(align, "_estimated_atempo", lambda ctx, pcm, factor, sr: wavutil.resample_speed(pcm, factor))
    monkeypatch.setattr(windows.shutil, "which", lambda tool: None)
    first = []
    for index, late_seconds in enumerate((1, 4)):
        folder = tmp_path/f"variant-{index}"; folder.mkdir()
        ctx = ctx_factory(job_dir=folder)
        prepared, groups, unused = prepare(ctx, [(1, 0, 3, 1, 2, 1), (2, 5, 8, 5, 6, late_seconds)], 10)
        windows.run_windowed(ctx, prepared, groups)
        first.append(assert_complete(ctx)["segments"][0]["rendered_start"])
    assert first == [1, 1]


def test_next_window_caps_quarter_second_padding(ctx_factory, monkeypatch):
    monkeypatch.setattr(align, "_estimated_atempo", lambda ctx, pcm, factor, sr: wavutil.resample_speed(pcm, factor))
    ctx = ctx_factory()
    prepared, groups, unused = prepare(ctx, [(1, 0, 1, 0, 1, 1.2), (2, 1.1, 2, 1.1, 2, .5)], 3)
    assert groups[0].end_capacity == 1.1
    windows.run_windowed(ctx, prepared, groups)
    artifact = assert_complete(ctx)
    assert artifact["segments"][0]["rendered_end"] <= 1.1
    assert artifact["segments"][1]["rendered_start"] >= 1.1


def test_local_overflow_fails_even_when_whole_video_has_plenty_of_time(ctx_factory):
    ctx = ctx_factory()
    ctx.backends.rewriter = None
    prepared, groups, before = prepare(ctx, [(1, 0, 2, 0, 1, 1), (2, 5, 6, 5, 6, 2)], 20)
    with pytest.raises(StageError, match="源窗口 2.*1.3倍"):
        windows.run_windowed(ctx, prepared, groups)
    assert not (ctx.job_dir/"06_dubbed.wav").exists() and not (ctx.job_dir/"06_aligned.json").exists()
    assert not (ctx.job_dir/"06_audio").exists()
    assert all((ctx.job_dir/name).read_bytes() == raw for name, raw in before.items())


def test_filter_tail_is_recomputed_from_original_and_entire_output_is_placed(ctx_factory, monkeypatch):
    ctx = ctx_factory(); prepared, groups, before = prepare(ctx, [(1, 0, 1, 0, 1, 1.1)], 1)
    calls = []
    def filtered(ctx, original, factor, sr):
        calls.append((len(original), factor))
        return array('h', [3200]* (math.ceil(len(original)/factor)+150))
    monkeypatch.setattr(align, "_estimated_atempo", filtered)
    windows.run_windowed(ctx, prepared, groups)
    artifact = assert_complete(ctx); group = artifact["_window_timing"]["groups"][0]
    assert 1 < group["filter_passes"] <= 3
    assert len({count for count, unused in calls}) == 1
    assert calls[-1][1] > calls[0][1] and group["uniform_tempo"] <= 1.15
    assert all((ctx.job_dir/name).read_bytes() == raw for name, raw in before.items())


@pytest.mark.parametrize("seconds,limit", [(1.1, 1.15), (1.25, 1.3)])
def test_last_filter_pass_uses_remaining_locked_tier_capacity(ctx_factory, monkeypatch, seconds, limit):
    ctx = ctx_factory()
    prepared, groups, before = prepare(ctx, [
        (1, 0, 1, 0, .5, seconds/2), (1, 0, 1, .5, 1, seconds/2)], 1)
    ctx.backends = None  # Tail correction must never request new speech.
    calls = []
    def filtered(ctx, original, factor, sr, *unused):
        calls.append((len(original), factor))
        # A local filter's output length need not respond linearly to tiny
        # tempo increments. The complete tail fits at the existing tier cap.
        count = SR//2 + 50 if factor < limit else math.ceil(len(original)/factor)
        return array('h', [3200] * (count-1) + [1700])
    monkeypatch.setattr(windows.shutil, "which", lambda tool: "/owned/rubberband")
    monkeypatch.setattr(align, "_estimated_atempo", filtered)
    monkeypatch.setattr(align, "_estimated_rubberband", filtered)
    windows.run_windowed(ctx, prepared, groups)
    group = assert_complete(ctx)["_window_timing"]["groups"][0]
    assert group["filter_passes"] == 3 and group["uniform_tempo"] == limit
    assert group["tempo_limit"] == limit and len(calls) == 6
    assert all(factor <= limit for unused, factor in calls)
    assert len({count for count, unused in calls}) == 1
    assert all((ctx.job_dir/name).read_bytes() == raw for name, raw in before.items())
    for placement in group["placements"]:
        assert wavutil.read_wav(ctx.job_dir/placement["path"])[1][-1] == 1700


def test_filter_failure_cannot_upgrade_locked_mild_tier_or_crop(ctx_factory, monkeypatch):
    ctx = ctx_factory(); prepared, groups, unused = prepare(ctx, [(1, 0, 1, 0, 1, 1.1)], 1)
    factors = []
    def unchanged(ctx, original, factor, sr): factors.append(factor); return original
    monkeypatch.setattr(align, "_estimated_atempo", unchanged)
    with pytest.raises(StageError, match="未裁剪音频"): windows.run_windowed(ctx, prepared, groups)
    assert max(factors) <= 1.15 and len(factors) <= 3
    assert not (ctx.job_dir/"06_dubbed.wav").exists()


def test_high_tier_records_actual_rubberband_method(ctx_factory, monkeypatch):
    ctx = ctx_factory(); prepared, groups, unused = prepare(ctx, [(1, 0, 1, 0, 1, 1.25)], 1)
    monkeypatch.setattr(windows.shutil, "which", lambda tool: "/owned/rubberband")
    monkeypatch.setattr(align, "_estimated_rubberband", lambda ctx, pcm, factor, sr, executable: wavutil.resample_speed(pcm, factor))
    monkeypatch.setattr(align, "_estimated_atempo", lambda *args: pytest.fail("wrong filter"))
    windows.run_windowed(ctx, prepared, groups)
    group = assert_complete(ctx)["_window_timing"]["groups"][0]
    assert group["filter_method"] == "rubberband_cli" and group["stretch_tier"] == "rubberband"
    assert group["uniform_tempo"] <= group["tempo_limit"] == 1.3


def test_cancelled_filter_never_publishes_narration_or_changes_05(ctx_factory, monkeypatch):
    ctx = ctx_factory(); prepared, groups, before = prepare(ctx, [(1, 0, 1, 0, 1, 1.1)], 1)
    def canceled(*unused): raise JobCanceledError()
    monkeypatch.setattr(align, "_estimated_atempo", canceled)
    with pytest.raises(JobCanceledError): windows.run_windowed(ctx, prepared, groups)
    assert not (ctx.job_dir/"06_dubbed.wav").exists() and not (ctx.job_dir/"06_aligned.json").exists()
    assert all((ctx.job_dir/name).read_bytes() == raw for name, raw in before.items())


def test_input_change_during_filter_is_rejected_before_publication(ctx_factory, monkeypatch):
    ctx = ctx_factory(); prepared, groups, unused = prepare(ctx, [(1, 0, 1, 0, 1, 1.1)], 1)
    def changed(ctx, pcm, factor, sr):
        (ctx.job_dir/"05_synthesis.json").write_text('{}')
        return wavutil.resample_speed(pcm, factor)
    monkeypatch.setattr(align, "_estimated_atempo", changed)
    with pytest.raises(StageError, match="输入在检查"): windows.run_windowed(ctx, prepared, groups)
    assert not (ctx.job_dir/"06_dubbed.wav").exists()


@pytest.mark.parametrize("bad", ["TTS_CACHE_UNVERIFIED", "TTS_SILENCE_FALLBACK", "TTS_SILENT_AUDIO", "ALIGN_TRUNCATED"])
def test_mixed_bad_tts_flags_are_not_usable_window_cache(ctx_factory, bad):
    ctx = ctx_factory(); prepared, groups, unused = prepare(ctx, [(1, 0, 2, 0, 1, 1)], 2)
    prepared.synthesis.segments[0].quality_flags.append(bad)
    with pytest.raises(StageError, match="未验证缓存"): windows.run_windowed(ctx, prepared, groups)
    assert not (ctx.job_dir/"06_dubbed.wav").exists()


def test_real_local_atempo_places_all_filtered_pcm_without_models(ctx_factory):
    ctx = ctx_factory(); prepared, groups, before = prepare(ctx, [(1, 0, 1, 0, 1, 1.1)], 1)
    windows.run_windowed(ctx, prepared, groups)
    group = assert_complete(ctx)["_window_timing"]["groups"][0]
    assert group["filter_method"] == "ffmpeg_atempo" and group["uniform_tempo"] <= 1.15
    assert all((ctx.job_dir/name).read_bytes() == raw for name, raw in before.items())


def test_linked_final_output_is_not_followed(ctx_factory, tmp_path):
    ctx = ctx_factory(); prepared, groups, unused = prepare(ctx, [(1, 0, 2, 0, 1, 1)], 2)
    victim = tmp_path/"victim"; victim.write_bytes(b"unchanged")
    (ctx.job_dir/"06_dubbed.wav").symlink_to(victim)
    with pytest.raises(review.ReviewError): windows.run_windowed(ctx, prepared, groups)
    assert victim.read_bytes() == b"unchanged"


def test_real_admission_and_run_select_window_route_without_model_admission(ctx_factory):
    ctx = ctx_factory()
    unused, groups, before = prepare(ctx, [(1, 0, 4, 0, .65, 1.36), (1, 0, 4, .65, 3, 2),
                                         (3, 6, 8, 6, 7, 1)], 9)
    assert align.prepare_admission(ctx) is False
    assert ctx._align_preparation.window_groups and not ctx._align_preparation.estimated_reflow
    align.run(ctx)
    artifact = assert_complete(ctx)
    assert [g["source_window"]["index"] for g in artifact["_window_timing"]["groups"]] == [1, 3]
    assert all((ctx.job_dir/name).read_bytes() == raw for name, raw in before.items())


def test_real_admission_does_not_use_whole_video_slack_for_overflow(ctx_factory):
    ctx = ctx_factory()
    ctx.backends.rewriter = None
    prepare(ctx, [(1, 0, 1, 0, 1, 2)], 30)
    assert align.prepare_admission(ctx) is False
    with pytest.raises(StageError, match="局部1.3倍"):
        align.run(ctx)
    assert not (ctx.job_dir/"06_aligned.json").exists()


@pytest.mark.parametrize("path", [".", "05_audio", "/tmp/not-a-05-file.wav", "06_audio/old.wav"])
def test_non_original_or_directory_cache_paths_fail_clearly(ctx_factory, path):
    ctx = ctx_factory(); prepared, groups, before = prepare(ctx, [(1, 0, 2, 0, 1, 1)], 2)
    prepared.synthesis.segments[0].tts_path = path
    with pytest.raises(StageError, match="未验证缓存"): windows.run_windowed(ctx, prepared, groups)
    assert not (ctx.job_dir/"06_dubbed.wav").exists()
    assert all((ctx.job_dir/name).read_bytes() == raw for name, raw in before.items())


def rewrite_fixture(ctx_factory, monkeypatch, *, seconds=2, units=20):
    ctx = ctx_factory()
    ctx.options.clone_voice = False
    prepared, groups, unused = prepare(ctx, [(1, 0, 1, 0, 1, seconds)], 1)
    value = prepared.synthesis.segments[0]
    value.text_zh = "甲" * units
    (ctx.job_dir/"05_synthesis.json").write_text(prepared.synthesis.model_dump_json())
    prepared.stamps["05_synthesis.json"] = align._input_stamp(ctx.job_dir/"05_synthesis.json")
    (ctx.job_dir/"04_translation.json").write_text(TranslationArtifact(
        segments=prepared.synthesis.segments, terms={"terms": []}, summary="saved context").model_dump_json())
    monkeypatch.setattr(align, "_estimated_atempo", lambda ctx, pcm, factor, sr: wavutil.resample_speed(pcm, factor))
    monkeypatch.setattr(windows.shutil, "which", lambda tool: None)
    calls = {"rewrite": [], "tts": []}
    def rewrite(source, saved, budget, terms):
        calls["rewrite"].append((source, saved, budget, terms))
        return "乙" * budget
    def tts(text, path, ref_audio, ref_text):
        calls["tts"].append((text, path, ref_audio, ref_text))
        wavutil.write_wav(path, wavutil.sine(1.1), SR)
        return 999  # The actual WAV, not this estimate, controls admission.
    ctx.backends.rewriter = SimpleNamespace(supports_duration_rewrite=True, rewrite_for_duration=rewrite)
    ctx.backends.tts = SimpleNamespace(synthesize=tts)
    before = {name: (ctx.job_dir/name).read_bytes() for name in prepared.stamps}
    return ctx, prepared, groups, calls, before


def assert_immutable(ctx, before):
    assert all((ctx.job_dir/name).read_bytes() == raw for name, raw in before.items())


def test_duration_admission_uses_conservative_frames_and_rejects_bad_durations():
    value = segment(window=(1, 0, 1)); value.tts_duration = 1.3
    group = windows.WindowGroup(value.source_window, [value], 1)
    assert windows.needs_duration_rewrite([group], SR)  # One possible resample frame is admitted.
    value.tts_duration = 1.299
    assert not windows.needs_duration_rewrite([group], SR)
    value.tts_duration = math.nan
    with pytest.raises(StageError, match="实测配音时长"):
        windows.needs_duration_rewrite([group], SR)


def test_real_admission_reserves_only_overflow_rewrite_and_preserves_05(ctx_factory, monkeypatch):
    ctx, unused, unused_groups, calls, before = rewrite_fixture(ctx_factory, monkeypatch)
    assert align.prepare_admission(ctx) is True
    align.run(ctx)
    artifact = assert_complete(ctx)
    placement = artifact["_window_timing"]["placements"][0]
    assert len(calls["rewrite"]) == len(calls["tts"]) == 1
    assert placement["input_provenance"]["path"] == "05_audio/seg_0001.wav"
    assert placement["processed_input"]["path"] == "06_audio/seg_0001_rewrite_1.wav"
    assert placement["input_frames"] == placement["processed_input"]["frames"] == round(1.1*SR)
    assert placement["input_provenance"]["frames"] == 2*SR
    assert placement["rewrites"][0]["accepted"] is True
    assert "text_adjustment" not in placement["rewrites"][0]
    assert "ALIGN_REWRITTEN" in artifact["segments"][0]["quality_flags"]
    assert_immutable(ctx, before)


def test_window_alignment_persists_each_raw_and_restored_text_before_stripping(ctx_factory, monkeypatch):
    from yt2zh.backends.base import AuditedDurationText, DurationRewriteAudit
    ctx, prepared, groups, calls, before = rewrite_fixture(ctx_factory, monkeypatch)
    raw = "乙" * 8
    final = "通常，" + raw
    audit = DurationRewriteAudit(raw, final, "通常")
    ctx.backends.rewriter.rewrite_for_duration = lambda *args: AuditedDurationText(final, audit)
    windows.run_windowed(ctx, prepared, groups)
    artifact = assert_complete(ctx)
    record = artifact["_window_timing"]["placements"][0]["rewrites"][0]
    assert record["accepted"] is True
    assert record["text_adjustment"] == audit.as_dict()
    assert record["text_zh"] == artifact["segments"][0]["text_zh"] == final
    assert calls["tts"][0][0] == final and type(calls["tts"][0][0]) is str
    assert artifact["_window_timing"]["placements"][0]["processed_input"]["text_zh"] == final
    assert_immutable(ctx, before)


def test_window_alignment_persists_term_spelling_audit_and_uses_only_adopted_text(ctx_factory,monkeypatch):
    from yt2zh.backends.base import AuditedDurationText,DurationRewriteAudit,DurationTermRestoration
    ctx,prepared,groups,calls,before=rewrite_fixture(ctx_factory,monkeypatch)
    raw,final='LLM的新结果。','大型语言模型的新结果。'
    audit=DurationRewriteAudit(raw,final,reason='restored_fixed_term_spellings',
        restored_terms=(DurationTermRestoration('LLMs','LLM','大型语言模型'),))
    ctx.backends.rewriter.rewrite_for_duration=lambda *args:AuditedDurationText(final,audit)
    windows.run_windowed(ctx,prepared,groups)
    artifact=assert_complete(ctx)
    record=artifact['_window_timing']['placements'][0]['rewrites'][0]
    assert record['accepted'] and record['text_adjustment']==audit.as_dict()
    assert calls['tts'][0][0]==artifact['segments'][0]['text_zh']==final
    assert type(calls['tts'][0][0]) is str
    assert_immutable(ctx,before)


def test_real_short_window_budget_10_shortens_longest_cue_not_name(ctx_factory, monkeypatch):
    ctx = ctx_factory(); ctx.options.clone_voice = False
    prepared, groups, unused = prepare(ctx, [(6, 38.12, 45, 38.12, 39.5, 2.24),
        (6, 38.12, 45, 39.5, 41, 3.44), (6, 38.12, 45, 41, 45, 4.32)], 45)
    for value, text in zip(prepared.synthesis.segments, ["姓名", "强化学习之后的下一步", "甲"*20]):
        value.text_zh = text
    (ctx.job_dir/"05_synthesis.json").write_text(prepared.synthesis.model_dump_json())
    prepared.stamps["05_synthesis.json"] = align._input_stamp(ctx.job_dir/"05_synthesis.json")
    (ctx.job_dir/"04_translation.json").write_text(TranslationArtifact(segments=prepared.synthesis.segments).model_dump_json())
    before = {name: (ctx.job_dir/name).read_bytes() for name in prepared.stamps}
    calls = []
    def rewrite(source, saved, budget, terms): calls.append((saved, budget)); return "乙"*budget
    def tts(text, path, ref_audio, ref_text): wavutil.write_wav(path, wavutil.sine(3.2), SR)
    ctx.backends.rewriter = SimpleNamespace(supports_duration_rewrite=True, rewrite_for_duration=rewrite)
    ctx.backends.tts = SimpleNamespace(synthesize=tts)
    monkeypatch.setattr(align, "_estimated_atempo", lambda ctx, pcm, factor, sr: wavutil.resample_speed(pcm, factor))
    monkeypatch.setattr(windows.shutil, "which", lambda tool: None)
    windows.run_windowed(ctx, prepared, groups)
    artifact = assert_complete(ctx)
    assert calls == [("甲"*20, 10)]
    assert artifact["segments"][0]["text_zh"] == "姓名"
    assert artifact["_window_timing"]["groups"][0]["original_input_seconds"] == 10
    assert artifact["_window_timing"]["groups"][0]["input_seconds"] == 8.88
    logs = [event["message"] for event in ctx_factory.events if event["type"] == "log"]
    assert any("局部配音 10.000s" in line and "窗口容量 6.880s" in line for line in logs)
    assert any("seg_0003 第1次" in line and "改写预算 10" in line for line in logs)
    assert any("实测候选 3.200s" in line and "原配音 4.320s" in line
               and "窗口配音现为 8.880s" in line and "reason=accepted" in line for line in logs)
    assert_immutable(ctx, before)


@pytest.mark.parametrize('actual_seconds,accepted',[(1.25,True),(1.3005,False)])
def test_near_hard_cap_budget_has_headroom_but_measured_pcm_still_decides(ctx_factory,monkeypatch,actual_seconds,accepted):
    ctx,prepared,groups,calls,before=rewrite_fixture(ctx_factory,monkeypatch,seconds=1.301,units=55)
    def tts(text,path,ref_audio,ref_text):
        calls['tts'].append(text)
        wavutil.write_wav(path,wavutil.sine(actual_seconds),SR)
        return 1.0  # A claimed short duration never replaces measured frames.
    ctx.backends.tts.synthesize=tts
    if accepted:
        windows.run_windowed(ctx,prepared,groups)
        artifact=assert_complete(ctx)
        group=artifact['_window_timing']['groups'][0]
        assert 1.15 < group['input_seconds'] <= 1.3
        assert len(calls['rewrite'])==len(calls['tts'])==1
    else:
        with pytest.raises(StageError,match='仍超过局部1.3倍'):
            windows.run_windowed(ctx,prepared,groups)
        assert len(calls['rewrite'])==len(calls['tts'])==align.MAX_REWRITE==2
        budgets=[row[2] for row in calls['rewrite']]
        assert budgets[1] <= budgets[0]-math.ceil(budgets[0]*.2)
        assert not (ctx.job_dir/'06_aligned.json').exists()
        assert not (ctx.job_dir/'06_dubbed.wav').exists()
    # At this slight overflow the old 1.3 target gave 54 units; targeting
    # the existing 1.15 preference now asks 47, without increasing retries.
    assert calls['rewrite'][0][2]==47
    assert 1.301 * calls['rewrite'][0][2]/55 < align.ATEMPO_MAX
    assert align.RUBBERBAND_MAX==1.3
    assert_immutable(ctx,before)


@pytest.mark.parametrize("role", ["rewrite", "tts"])
def test_unknown_rewrite_or_tts_stops_without_second_wire_or_05_change(ctx_factory, monkeypatch, role):
    ctx, prepared, groups, calls, before = rewrite_fixture(ctx_factory, monkeypatch)
    original = getattr(ctx.backends, "rewriter" if role == "rewrite" else "tts")
    def unknown(*args):
        calls[role].append(args)
        raise OmlxError("uncertain", execution_state="unknown")
    if role == "rewrite": original.rewrite_for_duration = unknown
    else: original.synthesize = unknown
    with pytest.raises(RequestReplayBlocked): windows.run_windowed(ctx, prepared, groups)
    assert len(calls[role]) == 1 and len(calls["rewrite"]) == 1
    assert any("reason=unknown_result" in event.get("message", "") for event in ctx_factory.events)
    assert not (ctx.job_dir/"06_aligned.json").exists()
    assert_immutable(ctx, before)


def journal_response(ctx, operation_key, role="rewrite", final="received"):
    key = request_digest(operation_key)
    ctx.requests({"phase": "prepared", "request_key": key, "input_hash": key,
                  "config_hash": key, "role": role})
    ctx.requests({"phase": "sent", "request_key": key})
    ctx.requests({"phase": final, "request_key": key})


def test_received_invalid_response_uses_one_different_tighter_budget_not_replay(ctx_factory, monkeypatch):
    ctx, prepared, groups, calls, before = rewrite_fixture(ctx_factory, monkeypatch)
    ctx.requests = RequestJournal(ctx.job_dir)
    def rewrite(source, saved, budget, terms):
        calls["rewrite"].append((source, saved, budget, terms))
        journal_response(ctx, ["rewrite", budget])
        if len(calls["rewrite"]) == 1:
            raise OmlxError("时长译文明显偏离目标音节预算，raw_body=SECRET_SENTINEL", execution_state="invalid_response")
        return "乙"*budget
    ctx.backends.rewriter.rewrite_for_duration = rewrite
    windows.run_windowed(ctx, prepared, groups)
    assert_complete(ctx)
    budgets = [row[2] for row in calls["rewrite"]]
    assert len(budgets) == 2 and budgets[1] < budgets[0]
    rows = ctx.requests._read()["attempts"]
    assert len(rows) == 2 and len({r["operation_hash"] for r in rows}) == 2
    assert all(r["state"] == "received" for r in rows)
    logs = [event["message"] for event in ctx_factory.events if event["type"] == "log"]
    assert any("reason=budget_out_of_range" in line for line in logs)
    assert all("SECRET_SENTINEL" not in line and "raw_body" not in line for line in logs)
    # Reusing an already-mutated preparation is rejected before any model call.
    with pytest.raises(StageError): windows.run_windowed(ctx, prepared, groups)
    assert len(calls["rewrite"]) == 2
    assert_immutable(ctx, before)


@pytest.mark.parametrize("state", ["sent", "unknown"])
def test_journal_unknown_overrules_invalid_response_and_stops_wire_retry(ctx_factory, monkeypatch, state):
    ctx, prepared, groups, calls, before = rewrite_fixture(ctx_factory, monkeypatch)
    ctx.requests = RequestJournal(ctx.job_dir)
    def failed(source, saved, budget, terms):
        calls["rewrite"].append(budget)
        journal_response(ctx, ["rewrite", budget], final=state)
        raise OmlxError("not a complete validated response", execution_state="invalid_response")
    ctx.backends.rewriter.rewrite_for_duration = failed
    with pytest.raises(RequestReplayBlocked): windows.run_windowed(ctx, prepared, groups)
    assert len(calls["rewrite"]) == 1 and calls["tts"] == []
    assert_immutable(ctx, before)


@pytest.mark.parametrize("error", [OmlxError("unavailable", execution_state="rejected", error_kind="model_unavailable"),
                                   OmlxError("cannot connect"), ValueError("unclassified")])
def test_determinate_unavailable_or_unclassified_error_is_not_retried(ctx_factory, monkeypatch, error):
    ctx, prepared, groups, calls, before = rewrite_fixture(ctx_factory, monkeypatch)
    def failed(*args): calls["rewrite"].append(args); raise error
    ctx.backends.rewriter.rewrite_for_duration = failed
    with pytest.raises(StageError): windows.run_windowed(ctx, prepared, groups)
    assert len(calls["rewrite"]) == 1 and calls["tts"] == []
    assert_immutable(ctx, before)


@pytest.mark.parametrize("bad", ["same_duration", "silent", "missing", "invalid"])
def test_received_bad_tts_never_commits_or_overwrites_05(ctx_factory, monkeypatch, bad):
    ctx, prepared, groups, calls, before = rewrite_fixture(ctx_factory, monkeypatch)
    def invalid(text, path, ref_audio, ref_text):
        calls["tts"].append(text)
        if bad == "missing": path.unlink()
        elif bad == "invalid": path.write_bytes(b"bad WAV")
        else: wavutil.write_wav(path, wavutil.silence(.5) if bad == "silent" else wavutil.sine(2), SR)
    ctx.backends.tts.synthesize = invalid
    with pytest.raises(StageError, match="有界时长改写"): windows.run_windowed(ctx, prepared, groups)
    assert len(calls["rewrite"]) == len(calls["tts"]) == 2
    assert calls["rewrite"][1][2] < calls["rewrite"][0][2]
    value = prepared.synthesis.segments[0]
    assert value.text_zh == "甲"*20 and value.tts_path.startswith("05_audio/")
    assert not list((ctx.job_dir/"06_audio").glob("seg_*.wav"))
    assert not (ctx.job_dir/"06_dubbed.wav").exists()
    logs = [event["message"] for event in ctx_factory.events if event["type"] == "log"]
    reason = "audio_not_shorter" if bad == "same_duration" else "silent_audio" if bad == "silent" else "invalid_audio"
    assert any("reason="+reason in line for line in logs)
    assert any("reason=window_still_overflow" in line for line in logs)
    assert_immutable(ctx, before)


def test_existing_rewrite_cache_is_not_overwritten_or_sent_again(ctx_factory, monkeypatch):
    ctx, prepared, groups, calls, before = rewrite_fixture(ctx_factory, monkeypatch)
    folder = ctx.job_dir/"06_audio"; folder.mkdir()
    candidate = folder/"seg_0001_rewrite_1.wav"; candidate.write_bytes(b"existing")
    with pytest.raises(StageError, match="缓存已存在"): windows.run_windowed(ctx, prepared, groups)
    assert candidate.read_bytes() == b"existing" and calls["rewrite"] == calls["tts"] == []
    assert_immutable(ctx, before)


@pytest.mark.parametrize("change", ["cancel", "terms", "accepted_audio"])
def test_waiting_rewrite_and_new_audio_inputs_remain_guarded(ctx_factory, monkeypatch, change):
    ctx, prepared, groups, calls, before = rewrite_fixture(ctx_factory, monkeypatch)
    original = ctx.backends.tts.synthesize
    def changed(*args):
        original(*args)
        if change == "cancel": ctx.is_canceled = lambda: True
        elif change == "terms": (ctx.job_dir/"04_translation.json").write_text('{}')
    ctx.backends.tts.synthesize = changed
    if change == "accepted_audio":
        def filter_changed(ctx, pcm, factor, sr):
            path = ctx.job_dir/"06_audio/seg_0001_rewrite_1.wav"
            wavutil.write_wav(path, wavutil.sine(.5), SR)
            return wavutil.resample_speed(pcm, factor)
        monkeypatch.setattr(align, "_estimated_atempo", filter_changed)
    with pytest.raises((JobCanceledError, StageError)): windows.run_windowed(ctx, prepared, groups)
    assert not (ctx.job_dir/"06_dubbed.wav").exists()
    assert_immutable(ctx, before)


def test_clone_rewrite_requires_current_reference_instead_of_preset_fallback(ctx_factory, monkeypatch):
    ctx, prepared, groups, calls, before = rewrite_fixture(ctx_factory, monkeypatch)
    ctx.options.clone_voice = True
    with pytest.raises(StageError, match="参考音频"): windows.run_windowed(ctx, prepared, groups)
    assert calls["rewrite"] == calls["tts"] == []
    assert_immutable(ctx, before)


@pytest.mark.parametrize("change", [None, "05_ref.wav", "05_voice_ref.json"])
def test_clone_rewrite_reuses_bound_reference_and_preserves_tts_quality(ctx_factory, monkeypatch, change):
    from yt2zh import reference_audio
    ctx, prepared, groups, calls, before = rewrite_fixture(ctx_factory, monkeypatch)
    ctx.options.clone_voice = True
    reference = ctx.job_dir/"05_ref.wav"
    wavutil.write_wav(reference, wavutil.sine(1), SR)
    (ctx.job_dir/"05_voice_ref.json").write_text(json.dumps({"ref_audio": str(reference), "ref_text": "actual reference"}))
    # Receipt/current-reference validation has its own real-file test suite;
    # this test checks use and lifetime across this rewrite/TTS transaction.
    monkeypatch.setattr(reference_audio, "task_reference", lambda root: {
        "state": "current", "audio": "05_ref.wav", "text": "actual reference"})
    original = ctx.backends.tts.synthesize
    ctx.backends.tts.last_quality_flags = ["VOICE_REFERENCE_UNAVAILABLE", "UNRECOGNIZED_FLAG"]
    def synthesize(*args):
        original(*args)
        if change: (ctx.job_dir/change).write_bytes(b"changed")
    ctx.backends.tts.synthesize = synthesize
    if change:
        with pytest.raises(StageError, match="输入在检查"): windows.run_windowed(ctx, prepared, groups)
        assert not (ctx.job_dir/"06_aligned.json").exists()
    else:
        windows.run_windowed(ctx, prepared, groups)
        artifact = assert_complete(ctx)
        assert calls["tts"][0][2:] == (reference, "actual reference")
        assert "VOICE_REFERENCE_UNAVAILABLE" in artifact["segments"][0]["quality_flags"]
        assert "UNRECOGNIZED_FLAG" not in artifact["segments"][0]["quality_flags"]
        assert calls["rewrite"][0][3]["summary"] == "saved context"
    assert_immutable(ctx, before)


def test_failed_window_keeps_measured_accepted_attempts_visible_without_publishing(ctx_factory, monkeypatch):
    ctx, prepared, groups, calls, before = rewrite_fixture(ctx_factory, monkeypatch)
    def shorter_but_not_fit(text, path, ref_audio, ref_text):
        seconds = 1.7 if not calls["tts"] else 1.6
        calls["tts"].append(seconds)
        wavutil.write_wav(path, wavutil.sine(seconds), SR)
    ctx.backends.tts.synthesize = shorter_but_not_fit
    with pytest.raises(StageError, match="有界时长改写"): windows.run_windowed(ctx, prepared, groups)
    logs = [event["message"] for event in ctx_factory.events if event["type"] == "log"]
    assert len(calls["rewrite"]) == len(calls["tts"]) == 2
    assert any("第1次" in line and "实测候选 1.700s" in line and "原配音 2.000s" in line
               and "reason=accepted" in line for line in logs)
    assert any("第2次" in line and "实测候选 1.600s" in line and "原配音 1.700s" in line
               and "reason=accepted" in line for line in logs)
    assert any("仍为 1.600s" in line and "上限 1.300s" in line
               and "reason=window_still_overflow" in line for line in logs)
    assert not (ctx.job_dir/"06_aligned.json").exists()
    assert_immutable(ctx, before)


def test_refinement_crosses_prior_tolerance_and_duplicate_valid_candidate_never_reposts_tts(ctx_factory, monkeypatch):
    ctx, prepared, groups, calls, before = rewrite_fixture(ctx_factory, monkeypatch, seconds=1.35, units=52)
    def repeated(source, saved, budget, terms):
        calls['rewrite'].append(budget)
        # Forty units is a valid complete response for both 43 and 34 budgets.
        # A different rewrite scope must not replay the same known TTS input.
        assert max(1,budget-max(2,math.ceil(budget*.2))) <= 40 <= budget+max(2,math.ceil(budget*.2))
        return '乙'*40
    def unchanged(text,path,ref_audio,ref_text):
        calls['tts'].append(text)
        wavutil.write_wav(path,wavutil.sine(1.35),SR)
    ctx.backends.rewriter.rewrite_for_duration = repeated
    ctx.backends.tts.synthesize = unchanged
    with pytest.raises(StageError,match='有界时长改写'):windows.run_windowed(ctx,prepared,groups)
    assert calls['rewrite'] == [43,34]
    assert 34+max(2,math.ceil(34*.2)) < 43
    assert len(calls['tts'])==1
    assert any('reason=duplicate_received_candidate' in e.get('message','') for e in ctx_factory.events)
    assert not (ctx.job_dir/'06_dubbed.wav').exists()
    assert_immutable(ctx,before)


def test_refinement_keeps_accepted_current_text_pcm_and_second_complete_candidate(ctx_factory,monkeypatch):
    ctx,prepared,groups,calls,before=rewrite_fixture(ctx_factory,monkeypatch)
    def measured(text,path,ref_audio,ref_text):
        calls['tts'].append(text)
        wavutil.write_wav(path,wavutil.sine(1.5 if len(calls['tts'])==1 else 1.1),SR)
    ctx.backends.tts.synthesize=measured
    windows.run_windowed(ctx,prepared,groups)
    artifact=assert_complete(ctx);placement=artifact['_window_timing']['placements'][0]
    assert [row[2] for row in calls['rewrite']]==[11,8]
    assert calls['rewrite'][0][1]=='甲'*20 and calls['rewrite'][1][1]=='乙'*11
    assert [r['accepted'] for r in placement['rewrites']]==[True,True]
    assert placement['rewrites'][1]['before']['frames']==round(1.5*SR)
    assert placement['processed_input']['path']=='06_audio/seg_0001_rewrite_2.wav'
    assert placement['input_provenance']['path']=='05_audio/seg_0001.wav'
    assert artifact['segments'][0]['text_zh']=='乙'*8
    assert_immutable(ctx,before)


def test_minimum_positive_budget_does_not_repeat_when_it_cannot_tighten(ctx_factory,monkeypatch):
    ctx,prepared,groups,calls,before=rewrite_fixture(ctx_factory,monkeypatch,units=2)
    def unchanged(text,path,ref_audio,ref_text):
        calls['tts'].append(text);wavutil.write_wav(path,wavutil.sine(2),SR)
    ctx.backends.tts.synthesize=unchanged
    with pytest.raises(StageError,match='有界时长改写'):windows.run_windowed(ctx,prepared,groups)
    assert [row[2] for row in calls['rewrite']]==[1]
    assert len(calls['tts'])==1
    assert_immutable(ctx,before)
