"""时长对齐分级策略单元测试（ARCHITECTURE §5）。"""

import pytest

from test_omlx_backends import fake_omlx
from yt2zh import wavutil
from yt2zh.backends.base import Backends
from yt2zh.backends.mock import MockASRBackend, MockTranslateBackend, MockTTSBackend
from yt2zh.schemas import Segment
from yt2zh.errors import StageError
from yt2zh.stages.align import align_segment

SR = wavutil.DEFAULT_SR


class NoRewriteTranslator(MockTranslateBackend):
    """rewrite_shorter 不缩短文本，用于测试变速降级路径。"""

    def rewrite_shorter(self, text_zh: str, max_chars: int) -> str:
        return text_zh


def _ctx(ctx_factory, translator=None):
    translator = translator or MockTranslateBackend()
    backends = Backends(
        asr=MockASRBackend(),
        translator=MockTranslateBackend(),
        tts=MockTTSBackend(),
        rewriter=translator,
    )
    return ctx_factory(backends=backends)


def _seg(duration: float, tts_duration: float, text_zh: str = "译文测试文本内容") -> Segment:
    return Segment(
        id=1,
        start=0.0,
        end=duration,
        text="Source sentence.",
        text_zh=text_zh,
        tts_path="05_audio/seg_0001.wav",
        tts_duration=tts_duration,
        tts_status="generated",
    )


def test_ratio_le_1_places_as_is(ctx_factory):
    ctx = _ctx(ctx_factory)
    seg = _seg(duration=4.0, tts_duration=2.0)
    samples = wavutil.sine(2.0)
    final, action = align_segment(ctx, seg, samples, SR, next_start=None)
    assert action == "none"
    assert len(final) == len(samples)  # 原样放置，尾部留白
    assert seg.align_ratio == 0.5


def test_ratio_up_to_115_atempo(ctx_factory):
    ctx = _ctx(ctx_factory)
    seg = _seg(duration=4.0, tts_duration=4.4)  # ratio = 1.1
    samples = wavutil.sine(4.4)
    final, action = align_segment(ctx, seg, samples, SR, next_start=None)
    assert action == "atempo"
    assert abs(wavutil.clip_seconds(final, SR) - 4.0) < 0.05


def test_ratio_over_115_rewrite_shorter_fixes(ctx_factory):
    ctx = _ctx(ctx_factory)  # MockTranslateBackend 支持截断重写
    seg = _seg(duration=4.0, tts_duration=8.0, text_zh="译文内容比较长需要压缩重写")
    samples = wavutil.sine(8.0)
    final, action = align_segment(ctx, seg, samples, SR, next_start=None)
    assert action == "rewrite"
    # 重写后重新合成，时长显著缩短
    assert seg.tts_duration < 8.0
    assert wavutil.clip_seconds(final, SR) <= 4.0 * 1.15 + 0.05


def test_rewrite_capped_at_2_attempts(ctx_factory):
    """重写最多 2 次后仍超限则进入变速路径（rubberband ≤1.3）。"""
    ctx = _ctx(ctx_factory, translator=NoRewriteTranslator())
    seg = _seg(duration=4.0, tts_duration=5.0)  # ratio = 1.25
    samples = wavutil.sine(5.0)
    final, action = align_segment(ctx, seg, samples, SR, next_start=None)
    assert action == "rubberband"
    assert abs(wavutil.clip_seconds(final, SR) - 4.0) < 0.05


def test_over_130_borrows_following_pause(ctx_factory):
    ctx = _ctx(ctx_factory, translator=NoRewriteTranslator())
    seg = _seg(duration=4.0, tts_duration=6.0)  # ratio = 1.5 > 1.3
    samples = wavutil.sine(6.0)
    # 后邻有 2s 停顿可借：available = 6s，need = 1.0
    final, action = align_segment(ctx, seg, samples, SR, next_start=seg.end + 2.0)
    assert action == "pad"
    assert abs(wavutil.clip_seconds(final, SR) - 6.0) < 0.1
    warns = [e for e in ctx_factory.events if e.get("level") == "warn"]
    assert any("侵占后邻停顿" in e["message"] for e in warns)


class FailingTTS(MockTTSBackend):
    """重合成永远失败，用于验证 rewrite 回滚语义。"""

    def synthesize(self, text, out_path, ref_audio, ref_text):
        raise RuntimeError("TTS 服务不可用")


def test_rewrite_resynth_failure_rolls_back_text(ctx_factory):
    """rewrite 后重合成失败 → seg.text_zh 保持旧值（字幕与音频一致），退回变速。"""
    backends = Backends(
        asr=MockASRBackend(),
        translator=MockTranslateBackend(),  # 支持截断重写，给出更短文本
        tts=FailingTTS(),
        rewriter=MockTranslateBackend(),
    )
    ctx = ctx_factory(backends=backends)
    original = "译文内容比较长需要压缩重写"
    seg = _seg(duration=4.0, tts_duration=8.0, text_zh=original)  # ratio=2.0
    samples = wavutil.sine(8.0)
    final, action = align_segment(ctx, seg, samples, SR, next_start=None)
    assert seg.text_zh == original  # 回滚：未被新文本污染
    assert seg.tts_duration == 8.0
    assert action in ("rubberband", "pad")  # 退回变速路径
    warns = [e for e in ctx_factory.events if e.get("level") == "warn"]
    assert any("重合成失败" in e["message"] for e in warns)


def test_rewrite_resynth_uses_persisted_voice_ref(ctx_factory):
    """rewrite 重合成复用 05_voice_ref.json 的克隆参考（避免音色突变）。"""
    import json

    from yt2zh.stages.align import load_voice_ref

    calls: list[tuple] = []

    class RecordingTTS(MockTTSBackend):
        def synthesize(self, text, out_path, ref_audio, ref_text):
            calls.append((ref_audio, ref_text))
            return super().synthesize(text, out_path, ref_audio, ref_text)

    backends = Backends(
        asr=MockASRBackend(),
        translator=MockTranslateBackend(),
        tts=RecordingTTS(),
        rewriter=MockTranslateBackend(),
    )
    import tempfile
    from pathlib import Path

    job_dir = Path(tempfile.mkdtemp())
    ctx = ctx_factory(backends=backends, job_dir=job_dir)
    (job_dir / "05_voice_ref.json").write_text(
        json.dumps({"ref_audio": "/tmp/ref.wav", "ref_text": "参考文本"}),
        encoding="utf-8",
    )
    # 直接走 load_voice_ref + align_segment
    ref_audio, ref_text = load_voice_ref(job_dir)
    assert str(ref_audio) == "/tmp/ref.wav" and ref_text == "参考文本"
    seg = _seg(duration=4.0, tts_duration=8.0, text_zh="译文内容比较长需要压缩重写")
    samples = wavutil.sine(8.0)
    final, action = align_segment(
        ctx, seg, samples, SR, None, ref_audio, ref_text
    )
    assert action == "rewrite"
    assert calls and calls[0] == (ref_audio, ref_text)  # 克隆参考被传递


def test_load_voice_ref_missing_or_corrupt(tmp_path):
    from yt2zh.stages.align import load_voice_ref

    assert load_voice_ref(tmp_path) == (None, None)
    (tmp_path / "05_voice_ref.json").write_text("{bad", encoding="utf-8")
    assert load_voice_ref(tmp_path) == (None, None)


def test_over_130_no_pause_hard_cap(ctx_factory):
    ctx = _ctx(ctx_factory, translator=NoRewriteTranslator())
    seg = _seg(duration=4.0, tts_duration=8.0)  # ratio = 2.0
    samples = wavutil.sine(8.0)
    # 无停顿可借：available = 4s，need = 2.0 > 1.3 → 强制 1.3× 并截断到 4s
    final, action = align_segment(ctx, seg, samples, SR, next_start=seg.end)
    assert action == "pad"
    assert abs(wavutil.clip_seconds(final, SR) - 4.0) < 0.1
    errors = [e for e in ctx_factory.events if e.get("level") == "error"]
    assert any("超硬上限" in e["message"] for e in errors)


class DurationTranslator(MockTranslateBackend):
    supports_duration_rewrite = True

    def __init__(self, results=None):
        self.results = iter(results or ["压缩中文译文。"])
        self.calls = []

    def rewrite_for_duration(self, source_text, text_zh, target_syllables, terms):
        self.calls.append((source_text, text_zh, target_syllables, terms))
        return next(self.results)

    def rewrite_shorter(self, *args):
        raise AssertionError("独立时长模型不应走普通限字重写")


def test_duration_rewrite_calibrates_budget_from_samples_and_keeps_original_audio(ctx_factory):
    from yt2zh.backends.base import estimate_zh_syllables

    translator = DurationTranslator()
    ctx = _ctx(ctx_factory, translator)
    original = "译文内容比较长需要压缩重写"
    seg = _seg(4, 16, original)  # 故意陈旧的元数据不能决定音节预算
    audio = ctx.job_dir / seg.tts_path
    audio.parent.mkdir()
    wavutil.write_wav(audio, wavutil.sine(8))
    original_bytes = audio.read_bytes()
    terms = {"terms": [{"en": "Source", "zh": "原文"}], "summary": "保存摘要"}
    _, action = align_segment(ctx, seg, wavutil.sine(8), SR, None, terms=terms)
    assert action == "rewrite"
    assert translator.calls == [("Source sentence.", original, int(estimate_zh_syllables(original) * 4 / 8), terms)]
    assert audio.read_bytes() == original_bytes
    assert seg.tts_path.startswith("06_audio/")
    assert "ALIGN_REWRITTEN" in seg.quality_flags


def test_duration_retry_preserves_saved_semantics_and_recalibrates_actual_tts(ctx_factory):
    translator = DurationTranslator(["压缩中文译文。", "中文译文。"])

    class DurationTTS(MockTTSBackend):
        def __init__(self):
            self.durations = iter([6, 3])

        def synthesize(self, text, out_path, ref_audio, ref_text):
            wavutil.write_wav(out_path, wavutil.sine(next(self.durations)))
            return 99.0  # 后端估计值不能替代实际采样长度

    ctx = ctx_factory(backends=Backends(asr=MockASRBackend(), translator=MockTranslateBackend(), tts=DurationTTS(), rewriter=translator))
    saved = "译文内容比较长需要压缩重写"
    seg = _seg(4, 8, saved)
    _, action = align_segment(ctx, seg, wavutil.sine(8), SR, None)
    assert action == "rewrite" and seg.tts_duration == 3
    assert len(translator.calls) == 2
    assert all(call[1] == saved for call in translator.calls)
    assert translator.calls[1][2] == 4  # 6音节/6秒实测语速 × 4秒


def test_duration_rewrite_cancel_after_response_never_resynthesizes(ctx_factory):
    from yt2zh.errors import JobCanceledError

    canceled = False

    class CancelingTranslator(DurationTranslator):
        def rewrite_for_duration(self, *args):
            nonlocal canceled
            canceled = True
            return super().rewrite_for_duration(*args)

    ctx = _ctx(ctx_factory, CancelingTranslator())
    ctx.is_canceled = lambda: canceled
    seg = _seg(4, 8, "译文内容比较长需要压缩重写")
    original = seg.model_dump()
    with pytest.raises(JobCanceledError):
        align_segment(ctx, seg, wavutil.sine(8), SR, None)
    assert seg.text_zh == original["text_zh"] and seg.tts_path == original["tts_path"]
    assert not (ctx.job_dir / "06_audio").exists()


@pytest.mark.parametrize("silence", [False, True])
def test_duration_resynthesis_failure_retains_saved_text_and_samples(ctx_factory, silence):
    class BadTTS(MockTTSBackend):
        def synthesize(self, text, out_path, ref_audio, ref_text):
            if silence:
                wavutil.write_wav(out_path, wavutil.silence(1))
                return 1
            raise RuntimeError("合成失败")

    ctx = ctx_factory(backends=Backends(asr=MockASRBackend(), translator=MockTranslateBackend(), tts=BadTTS(), rewriter=DurationTranslator()))
    saved = "译文内容比较长需要压缩重写"
    seg = _seg(4, 8, saved)
    align_segment(ctx, seg, wavutil.sine(8), SR, None)
    assert seg.text_zh == saved and seg.tts_duration == 8 and seg.tts_path == "05_audio/seg_0001.wav"
    assert "ALIGN_REWRITE_FAILED" in seg.quality_flags


@pytest.mark.parametrize("audited", [False, True])
def test_duration_align_loads_matching_saved_glossary_without_changing_synthesis(ctx_factory, audited):
    import json
    from yt2zh.backends.base import AuditedDurationText, DurationRewriteAudit
    from yt2zh.schemas import SynthesisArtifact, TranslationArtifact
    from yt2zh.stages.align import run

    raw, final = "压缩中文译文。", "通常，压缩中文译文。"
    adjustment = DurationRewriteAudit(raw, final, "通常")
    translator = DurationTranslator([AuditedDurationText(final, adjustment)]) if audited else DurationTranslator()
    ctx = _ctx(ctx_factory, translator)
    seg = _seg(4, 8, "译文内容比较长需要压缩重写")
    terms = {"summary": "保存摘要", "terms": [{"en": "Source", "zh": "原文"}]}
    source = ctx.job_dir / "01_source.wav"
    wavutil.write_wav(source, wavutil.sine(10))
    audio = ctx.job_dir / seg.tts_path
    audio.parent.mkdir()
    wavutil.write_wav(audio, wavutil.sine(8))
    original_audio = audio.read_bytes()
    synthesis_path = ctx.job_dir / "05_synthesis.json"
    synthesis_path.write_text(SynthesisArtifact(segments=[seg]).model_dump_json(), encoding="utf-8")
    original_synthesis = synthesis_path.read_bytes()
    translation_path = ctx.job_dir / "04_translation.json"
    translation_path.write_text(TranslationArtifact(segments=[seg], terms=terms).model_dump_json(), encoding="utf-8")
    result = run(ctx)
    assert translator.calls[0][3] == terms
    assert synthesis_path.read_bytes() == original_synthesis and audio.read_bytes() == original_audio
    assert "06_aligned.json" in result.artifacts
    artifact = json.loads((ctx.job_dir / "06_aligned.json").read_text())
    if audited:
        assert artifact["_duration_rewrite_adjustments"] == [
            {"segment_id": 1, "attempt": 1, "accepted": True, "text_adjustment": adjustment.as_dict()}]
        assert artifact["segments"][0]["text_zh"] == final
    else:
        assert "_duration_rewrite_adjustments" not in artifact


@pytest.mark.parametrize("change", ["missing", "corrupt", "symlink", "text_zh", "text", "id", "end", "count"])
def test_duration_terms_reject_missing_unsafe_or_unrelated_revision(tmp_path, change):
    from yt2zh.errors import StageError
    from yt2zh.schemas import TranslationArtifact
    from yt2zh.stages.align import load_duration_terms

    seg = _seg(4, 8)
    artifact = TranslationArtifact(segments=[seg.model_copy(deep=True)], terms={"summary": "摘要"})
    path = tmp_path / "04_translation.json"
    if change == "corrupt":
        path.write_text("{invalid", encoding="utf-8")
    elif change == "symlink":
        target = tmp_path / "other.json"
        target.write_text(artifact.model_dump_json(), encoding="utf-8")
        path.symlink_to(target)
    elif change != "missing":
        if change == "count": artifact.segments = []
        elif change in ("id", "end"): setattr(artifact.segments[0], change, 999)
        else: setattr(artifact.segments[0], change, "另一修订")
        path.write_text(artifact.model_dump_json(), encoding="utf-8")
    with pytest.raises(StageError) as exc:
        load_duration_terms(tmp_path, [seg])
    assert exc.value.code == "ALIGN_FAILED"


@pytest.mark.parametrize("kind,state,expected_calls", [
    ("model_unavailable", "rejected", 1),
    (None, "rejected", 3),
])
def test_determinate_model_rejection_stops_same_stage_rewrites_and_keeps_quality_blocked(
        ctx_factory, kind, state, expected_calls):
    import json
    from yt2zh.backends.omlx_client import OmlxError
    from yt2zh.schemas import SynthesisArtifact, TranslationArtifact
    from yt2zh.stages.align import run

    class Rejecting(DurationTranslator):
        def rewrite_for_duration(self, *args):
            self.calls.append(args)
            raise OmlxError("service rejected", status=400, execution_state=state, error_kind=kind)

    rewriter = Rejecting()
    ctx = _ctx(ctx_factory, rewriter)
    segments = [Segment(id=i+1, start=i*2, end=(i+1)*2, text="Source sentence.",
                        text_zh="中文配音内容比较长。", tts_duration=4, tts_status="generated",
                        tts_path=f"05_audio/seg_{i+1:04d}.wav") for i in range(3)]
    wavutil.write_wav(ctx.job_dir / "01_source.wav", wavutil.sine(6))
    (ctx.job_dir / "05_audio").mkdir()
    originals = {}
    for segment in segments:
        path = ctx.job_dir / segment.tts_path
        wavutil.write_wav(path, wavutil.sine(4))
        originals[segment.tts_path] = path.read_bytes()
    synthesis = ctx.job_dir / "05_synthesis.json"
    synthesis.write_text(SynthesisArtifact(segments=segments).model_dump_json())
    original_synthesis = synthesis.read_bytes()
    (ctx.job_dir / "04_translation.json").write_text(
        TranslationArtifact(segments=segments).model_dump_json())

    run(ctx)

    result = json.loads((ctx.job_dir / "06_aligned.json").read_text())
    assert len(rewriter.calls) == expected_calls
    for segment in result["segments"]:
        assert "ALIGN_REWRITE_FAILED" in segment["quality_flags"]
        assert "ALIGN_TRUNCATED" in segment["quality_flags"]
        assert segment["text_zh"] == "中文配音内容比较长。"
    assert synthesis.read_bytes() == original_synthesis
    assert all((ctx.job_dir / name).read_bytes() == content for name, content in originals.items())
    assert not (ctx.job_dir / "06_audio").exists()
    warnings = [event for event in ctx_factory.events if "本阶段停止后续改写" in event.get("message", "")]
    assert len(warnings) == (1 if kind else 0)
    # A new explicitly invoked stage probes once again, never carries a hidden
    # process-wide model-disable flag into another run.
    run(ctx)
    assert len(rewriter.calls) == 2 * expected_calls


def test_unknown_rewrite_is_never_converted_to_determinate_model_rejection(ctx_factory):
    from yt2zh.backends.omlx_client import OmlxError
    from yt2zh.errors import StageError
    class Unknown(DurationTranslator):
        def rewrite_for_duration(self, *args):
            self.calls.append(args)
            raise OmlxError("response lost", execution_state="unknown", error_kind="model_unavailable")
    rewriter = Unknown()
    ctx = _ctx(ctx_factory, rewriter)
    segment = _seg(2, 4)
    with pytest.raises(StageError) as error:
        align_segment(ctx, segment, wavutil.sine(4), SR, None)
    assert error.value.code == "REQUEST_RESULT_UNKNOWN"
    assert len(rewriter.calls) == 1
    assert getattr(ctx, "_duration_model_unavailable", None) is None
    assert not (ctx.job_dir / "06_audio").exists()


def _prepared_input(ctx, segments, actual_durations=None, silent_ids=()):
    from yt2zh.schemas import SynthesisArtifact, TranslationArtifact
    wavutil.write_wav(ctx.job_dir / "01_source.wav", wavutil.sine(max(segment.end for segment in segments) + 1))
    (ctx.job_dir / "05_audio").mkdir(exist_ok=True)
    for segment in segments:
        duration = (actual_durations or {}).get(segment.id, segment.tts_duration or 1)
        samples = wavutil.silence(duration) if segment.id in silent_ids else wavutil.sine(duration)
        wavutil.write_wav(ctx.job_dir / segment.tts_path, samples)
    (ctx.job_dir / "05_synthesis.json").write_text(SynthesisArtifact(segments=segments).model_dump_json())
    (ctx.job_dir / "04_translation.json").write_text(TranslationArtifact(segments=segments).model_dump_json())


def test_measured_rewrite_losing_object_keeps_saved_audio_and_borrows_pause(ctx_factory):
    import json
    from yt2zh.backends.omlx_translate import OmlxTranslate
    from yt2zh.stages.align import run

    class RewriteClient:
        provider, service_name = "lmstudio", "fixture"
        calls = 0

        def chat_completions(self, *args, **kwargs):
            self.calls += 1
            return {"choices": [{"finish_reason": "stop", "message": {"content": "为何听？"}}]}

    client = RewriteClient()
    rewriter = OmlxTranslate("fixture", client=client, rewrite_model="fixture")
    ctx = _ctx(ctx_factory, rewriter)
    first = _seg(1.04, 1.36, "为何听我的？")
    first.text = "Why should you listen to me?"
    following = _seg(1, .8).model_copy(update={
        "id": 2, "start": 1.34, "end": 2.34, "tts_path": "05_audio/seg_0002.wav"})
    _prepared_input(ctx, [first, following])
    originals = {ctx.job_dir / name: (ctx.job_dir / name).read_bytes()
                 for name in ("04_translation.json", "05_synthesis.json", first.tts_path, following.tts_path)}
    run(ctx)
    aligned = json.loads((ctx.job_dir / "06_aligned.json").read_text())["segments"][0]
    assert aligned["text_zh"] == first.text_zh and aligned["tts_path"] == first.tts_path
    assert aligned["align_action"] == "pad" and first.end < aligned["rendered_end"] <= following.start
    assert {"ALIGN_REWRITE_FAILED", "ALIGN_BORROWED_PAUSE"} <= set(aligned["quality_flags"])
    assert "ALIGN_TRUNCATED" not in aligned["quality_flags"]
    assert client.calls == 1 and not (ctx.job_dir / "06_audio").exists()
    assert all(path.read_bytes() == data for path, data in originals.items())


@pytest.mark.parametrize("authorize", [False, True])
@pytest.mark.parametrize("prior_state", ["unknown", "received"])
def test_nonwindow_run_changed_glossary_payload_cannot_bypass_uncommitted_request(
        ctx_factory, tmp_path, fake_omlx, authorize, prior_state):
    """A loopback response cannot replay after provenance/payload changes."""
    import json
    import socket
    from test_duration_rewrite_response import observed_backend, respond_with
    from yt2zh.backends.omlx_client import OmlxError
    from yt2zh.request_state import RequestJournal, RequestReplayBlocked, request_scope
    from yt2zh.stages import align

    url, server = fake_omlx
    backend = observed_backend(tmp_path, url)
    ctx = _ctx(ctx_factory, backend)
    ctx.request_stage = "align"
    ctx._stretch_engine = "wave"
    segment = _seg(2, 4, text_zh="采用RLVR持续优化模型。")
    segment.text = "RLVR optimizes the model."
    _prepared_input(ctx, [segment])
    terms = {"terms": [{"en": "RLVR", "zh": "自动错误译名"}]}
    translation_path = tmp_path / "04_translation.json"
    translation = json.loads(translation_path.read_text())
    translation["terms"] = terms
    translation_path.write_text(json.dumps(translation, ensure_ascii=False))

    def disconnect(handler, body):
        handler.connection.shutdown(socket.SHUT_RDWR)
        handler.connection.close()

    if prior_state == "unknown":
        server.override = disconnect
    else:
        respond_with(server, "采用自动错误译名。")
    # The previous behavior treated an unmarked suggestion as fixed. Explicit
    # manual provenance reproduces exactly that old prompt without old code.
    with request_scope(ctx, "segment:1:rewrite:0", "align"):
        if prior_state == "unknown":
            with pytest.raises(OmlxError) as failure:
                backend.rewrite_for_duration(segment.text, segment.text_zh, 6,
                                             {**terms, "glossary_origin": "manual"})
            assert failure.value.execution_state == "unknown"
        else:
            backend.rewrite_for_duration(segment.text, segment.text_zh, 6,
                                         {**terms, "glossary_origin": "manual"})
    assert len(server.requests) == 1
    assert "自动错误译名" in json.loads(server.requests[0][2])["messages"][0]["content"]
    journal_path = tmp_path / "request_attempts.json"
    rows = json.loads(journal_path.read_text())["attempts"]
    assert [row["state"] for row in rows] == [prior_state]
    original = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    respond_with(server, "采用RLVR优化。")
    if authorize:
        RequestJournal(tmp_path).authorize_reexecution("align", rows[0]["attempt_id"])
    ctx.backends.rewriter = observed_backend(tmp_path, url)
    if not authorize:
        with pytest.raises(RequestReplayBlocked):
            align.run(ctx)
        assert len(server.requests) == 1
        assert all(path.read_bytes() == contents for path, contents in original.items())
        assert not (tmp_path / "06_dubbed.wav").exists()
    else:
        align.run(ctx)
        assert len(server.requests) == 2
        assert "自动错误译名" not in json.loads(server.requests[1][2])["messages"][0]["content"]
        attempts = json.loads(journal_path.read_text())["attempts"]
        assert [(row["state"], row.get("retry_authorized", False)) for row in attempts] == [
            (prior_state, True), ("received", False)]
        assert attempts[0]["input_hash"] != attempts[1]["input_hash"]
        assert attempts[0]["operation_hash"] == attempts[1]["operation_hash"]
        aligned = json.loads((tmp_path / "06_aligned.json").read_text())
        assert aligned["segments"][0]["text_zh"] == "采用RLVR优化。"
        assert aligned["segments"][0]["align_action"] == "rewrite"
        assert (tmp_path / "06_dubbed.wav").is_file()
        assert all(path.read_bytes() == contents for path, contents in original.items()
                   if path != journal_path)


@pytest.mark.parametrize("state,authorize,blocked", [
    ("sent", False, True), ("sent", True, False),
    ("unknown", False, True), ("unknown", True, False),
    ("completed", False, False),
])
def test_nonwindow_run_uncertain_guard_only_requires_explicit_retry_for_pending_attempt(
        ctx_factory, state, authorize, blocked):
    from yt2zh.request_state import RequestJournal, RequestReplayBlocked, request_scope
    from yt2zh.stages import align
    ctx = _ctx(ctx_factory)
    _prepared_input(ctx, [_seg(2, 1)])  # No model is required by this new input.
    journal = RequestJournal(ctx.job_dir)
    event = {"phase": "prepared", "request_key": "a" * 64, "input_hash": "b" * 64,
             "config_hash": "c" * 64, "role": "rewrite"}
    with request_scope(ctx, "segment:1:rewrite:0", "align"):
        attempt_id = journal(event)
        for phase in (["sent", "received", "completed"] if state == "completed"
                      else ["sent", "unknown"] if state == "unknown" else ["sent"]):
            journal({**event, "phase": phase})
    if authorize:
        journal.authorize_reexecution("align", attempt_id)
    original = journal.path.read_bytes()
    if blocked:
        with pytest.raises(RequestReplayBlocked):
            align.run(ctx)
        assert not (ctx.job_dir / "06_dubbed.wav").exists()
    else:
        align.run(ctx)
        assert (ctx.job_dir / "06_dubbed.wav").is_file()
    assert journal.path.read_bytes() == original


@pytest.mark.parametrize("prior_state,authorize", [("received", False), ("received", True), ("completed", False)])
def test_nonwindow_tts_received_operation_requires_explicit_retry_even_with_new_text(
        ctx_factory, prior_state, authorize):
    from yt2zh.request_state import RequestJournal, RequestReplayBlocked, request_scope, digest
    from yt2zh.stages import align
    ctx = _ctx(ctx_factory)
    _prepared_input(ctx, [_seg(2, 4)])
    ctx._stretch_engine = "wave"
    journal = RequestJournal(ctx.job_dir)
    key = digest("previous different TTS input")
    with request_scope(ctx, "segment:1:tts:0", "align"):
        attempt_id = journal({"phase": "prepared", "request_key": key,
                              "input_hash": key, "config_hash": key, "role": "tts"})
        for phase in ["sent", "received"] + (["completed"] if prior_state == "completed" else []):
            journal({"phase": phase, "request_key": key})
    if authorize:
        journal.authorize_reexecution("align", attempt_id)
    before = journal.path.read_bytes()
    calls = []
    original = ctx.backends.tts.synthesize
    def synthesize(*args):
        calls.append(args[0])
        return original(*args)
    ctx.backends.tts.synthesize = synthesize
    if prior_state == "received" and not authorize:
        with pytest.raises(RequestReplayBlocked): align.run(ctx)
        assert calls == [] and not (ctx.job_dir / "06_dubbed.wav").exists()
    else:
        align.run(ctx)
        assert len(calls) == 1 and (ctx.job_dir / "06_dubbed.wav").exists()
    assert journal.path.read_bytes() == before


@pytest.mark.parametrize("estimated,actual,needs_models", [(99, 1, False), (None, 1, False), (1, 8, True), (99, 4.6, False)])
def test_admission_uses_actual_pcm_duration_not_saved_estimate(ctx_factory, estimated, actual, needs_models):
    from yt2zh.stages.align import prepare_admission
    ctx = _ctx(ctx_factory, DurationTranslator())
    segment = _seg(4, estimated)
    _prepared_input(ctx, [segment], {1: actual})
    before = (ctx.job_dir / "05_synthesis.json").read_bytes()
    assert prepare_admission(ctx) is needs_models
    assert (ctx.job_dir / "05_synthesis.json").read_bytes() == before
    assert ctx.backends.rewriter.calls == []


@pytest.mark.parametrize("estimated,actual,enabled,needs_models", [
    (99, 1, True, False),
    (1, 2.6, True, False),
    (1, 3, True, True),
    (1, 3, False, False),
])
def test_window_admission_reserves_models_only_for_actual_local_overflow(
        ctx_factory, estimated, actual, enabled, needs_models):
    from yt2zh.schemas import SourceWindow
    from yt2zh.stages.align import prepare_admission
    ctx = _ctx(ctx_factory, DurationTranslator())
    segment = _seg(2, estimated)
    segment.source_window = SourceWindow(index=1, start=0, end=2)
    segment.quality_flags = ["ASR_TIMING_ESTIMATED"]
    _prepared_input(ctx, [segment], {1: actual})
    originals = {path: path.read_bytes() for path in ctx.job_dir.rglob("*") if path.is_file()}
    if not enabled:
        ctx.backends.rewriter = None
    assert prepare_admission(ctx) is needs_models
    assert ctx._align_preparation.window_groups[0].end_capacity == 2.25
    assert all(path.read_bytes() == raw for path, raw in originals.items())
    if enabled:
        assert ctx.backends.rewriter.calls == []


@pytest.mark.parametrize("status,silent,flags", [
    ("silence_fallback", True, []), ("generated", True, []),
    ("cached_unverified", False, []), ("unknown", False, []),
    ("generated", False, ["TTS_SILENCE_FALLBACK"]),
])
def test_all_unusable_narration_fails_before_any_model_or_render(ctx_factory, status, silent, flags):
    from yt2zh.stages.align import prepare_admission
    ctx = _ctx(ctx_factory, DurationTranslator())
    segment = _seg(4, 8)
    segment.tts_status, segment.quality_flags = status, flags
    _prepared_input(ctx, [segment], silent_ids=(1,) if silent else ())
    originals = {path: path.read_bytes() for path in [ctx.job_dir / "05_synthesis.json", ctx.job_dir / segment.tts_path]}
    with pytest.raises(StageError) as failure:
        prepare_admission(ctx)
    assert failure.value.code == "ALIGN_FAILED" and "均不可用" in failure.value.message
    assert ctx.backends.rewriter.calls == []
    assert not (ctx.job_dir / "06_audio").exists() and not (ctx.job_dir / "06_dubbed.wav").exists()
    assert all(path.read_bytes() == raw for path, raw in originals.items())


def test_partial_silence_never_requests_models_and_keeps_quality_blockers(ctx_factory):
    import json
    from yt2zh.stages.align import prepare_admission, run
    ctx = _ctx(ctx_factory, DurationTranslator())
    valid = _seg(4, 1)
    failed = Segment(id=2, start=4, end=5, text="Failed source.", text_zh="失败译文", tts_duration=8,
                     tts_status="silence_fallback", tts_path="05_audio/seg_0002.wav")
    _prepared_input(ctx, [valid, failed], silent_ids=(2,))
    assert not prepare_admission(ctx)
    run(ctx)
    artifact = json.loads((ctx.job_dir / "06_aligned.json").read_text())
    assert ctx.backends.rewriter.calls == [] and artifact["segments"][0]["tts_status"] == "generated"
    assert artifact["segments"][1]["tts_status"] == "silence_fallback"
    assert {"TTS_SILENCE_FALLBACK", "TTS_SILENT_AUDIO"} <= set(artifact["segments"][1]["quality_flags"])
    assert "ALIGN_REWRITTEN" not in artifact["segments"][1]["quality_flags"]


def test_prepared_alignment_scans_pcm_once_and_does_not_reuse_mutated_plan(ctx_factory, monkeypatch):
    from yt2zh import quality
    from yt2zh.stages.align import prepare_admission, run
    ctx = _ctx(ctx_factory, DurationTranslator())
    _prepared_input(ctx, [_seg(4, 1)])
    original = quality.audio_stats
    calls = []
    def measured(path, is_canceled=None):
        calls.append(path)
        return original(path, is_canceled)
    monkeypatch.setattr(quality, "audio_stats", measured)
    assert not prepare_admission(ctx)
    run(ctx)
    assert len(calls) == 1
    run(ctx)
    assert len(calls) == 2 and ctx._align_preparation is None


@pytest.mark.parametrize("changed", ["05_synthesis.json", "01_source.wav", "05_audio/seg_0001.wav"])
def test_waiting_alignment_rejects_changed_input_before_inference(ctx_factory, changed):
    from yt2zh.stages.align import prepare_admission, run
    ctx = _ctx(ctx_factory, DurationTranslator())
    _prepared_input(ctx, [_seg(4, 8)])
    assert prepare_admission(ctx)
    path = ctx.job_dir / changed
    path.write_bytes(path.read_bytes() + b"changed")
    with pytest.raises(StageError) as failure:
        run(ctx)
    assert "发生变化" in failure.value.message and ctx.backends.rewriter.calls == []
    assert not (ctx.job_dir / "06_dubbed.wav").exists()


def test_alignment_precheck_cancellation_leaves_inputs_and_outputs_untouched(ctx_factory, monkeypatch):
    from yt2zh import quality
    from yt2zh.errors import JobCanceledError
    from yt2zh.stages.align import prepare_admission
    ctx = _ctx(ctx_factory, DurationTranslator())
    _prepared_input(ctx, [_seg(4, 8)])
    before = (ctx.job_dir / "05_synthesis.json").read_bytes()
    def canceled(path, is_canceled):
        ctx.is_canceled = lambda: True
        assert ctx.is_canceled()
        raise JobCanceledError()
    monkeypatch.setattr(quality, "audio_stats", canceled)
    with pytest.raises(JobCanceledError):
        prepare_admission(ctx)
    assert (ctx.job_dir / "05_synthesis.json").read_bytes() == before
    assert ctx.backends.rewriter.calls == [] and ctx._align_preparation is None


@pytest.mark.parametrize("damage", ["missing", "truncated", "symlink", "outside"])
def test_alignment_precheck_rejects_bad_or_unsafe_narration(ctx_factory, damage):
    from yt2zh.stages.align import prepare_admission
    ctx = _ctx(ctx_factory, DurationTranslator())
    segment = _seg(4, 8)
    _prepared_input(ctx, [segment])
    path = ctx.job_dir / segment.tts_path
    if damage == "missing":
        path.unlink()
    elif damage == "truncated":
        path.write_bytes(path.read_bytes()[:-10])
    elif damage == "symlink":
        other = ctx.job_dir / "other.wav"
        other.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(other)
    else:
        segment.tts_path = "../outside.wav"
        from yt2zh.schemas import SynthesisArtifact
        (ctx.job_dir / "05_synthesis.json").write_text(SynthesisArtifact(segments=[segment]).model_dump_json())
    with pytest.raises(StageError) as failure:
        prepare_admission(ctx)
    assert failure.value.code == "ALIGN_FAILED" and ctx.backends.rewriter.calls == []


def _estimated_input(ctx, durations=(3, 2, 1), source_seconds=7):
    segments = [Segment(id=index + 1, start=index * 0.2, end=(index + 1) * 0.2,
                        text=f"Source {index + 1}.", text_zh="完整中文配音内容。", tts_duration=duration,
                        tts_status="generated", tts_path=f"05_audio/seg_{index + 1:04d}.wav",
                        quality_flags=["ASR_TIMING_ESTIMATED"]) for index, duration in enumerate(durations)]
    _prepared_input(ctx, segments)
    wavutil.write_wav(ctx.job_dir / "01_source.wav", wavutil.sine(source_seconds))
    return segments


def _assert_complete_reflow(ctx):
    import hashlib
    import json
    artifact = json.loads((ctx.job_dir / "06_aligned.json").read_text())
    timing = artifact["_estimated_timing"]
    sr, rendered = wavutil.read_wav(ctx.job_dir / "06_dubbed.wav")
    assert len(rendered) == timing["capacity_frames"] and sr == timing["sample_rate"]
    previous = 0
    for segment, placement in zip(artifact["segments"], timing["placements"]):
        start, end = placement["start_frame"], placement["end_frame"]
        _, complete = wavutil.read_wav(ctx.job_dir / placement["path"])
        assert previous <= start < end <= len(rendered)
        assert len(complete) == end - start == placement["frames"]
        assert hashlib.sha256(complete.tobytes()).hexdigest() == placement["pcm_sha256"]
        assert rendered[start:end] == complete  # All filtered PCM, never a prefix.
        assert segment["rendered_start"] == start / sr and segment["rendered_end"] == end / sr
        assert {"ASR_TIMING_ESTIMATED", "ALIGN_ESTIMATED_REFLOW"} <= set(segment["quality_flags"])
        assert not {"ALIGN_TRUNCATED", "ALIGN_REWRITE_FAILED"} & set(segment["quality_flags"])
        previous = end
    return artifact


def test_estimated_timing_soft_anchors_preserve_complete_pcm_without_models(ctx_factory):
    from yt2zh.stages.align import prepare_admission, run
    ctx = _ctx(ctx_factory, DurationTranslator())
    segments = _estimated_input(ctx)
    originals = {path: path.read_bytes() for path in [ctx.job_dir / "05_synthesis.json", *[ctx.job_dir / segment.tts_path for segment in segments]]}
    assert not prepare_admission(ctx) and ctx._align_preparation.estimated_reflow
    run(ctx)
    artifact = _assert_complete_reflow(ctx)
    assert artifact["_estimated_timing"]["uniform_tempo"] == 1
    assert artifact["_estimated_timing"]["filter_method"] == "none"
    assert all(path.read_bytes() == raw for path, raw in originals.items())
    assert ctx.backends.rewriter.calls == [] and not (ctx.job_dir / "06_audio").exists()
    assert any("不代表与原声精确对齐" in event.get("message", "") for event in ctx_factory.events)


@pytest.mark.parametrize("condition", ["reliable_words", "unflagged", "mixed_tts", "total_over_cap"])
def test_estimated_reflow_never_applies_to_trusted_mixed_or_overbudget_input(ctx_factory, condition):
    from yt2zh.schemas import SynthesisArtifact, Word
    from yt2zh.stages.align import prepare_admission
    ctx = _ctx(ctx_factory, DurationTranslator())
    segments = _estimated_input(ctx, durations=(3, 2, 5) if condition == "total_over_cap" else (3, 2, 1))
    if condition == "reliable_words":
        segments[0].words = [Word(start=0, end=0.2, text=segments[0].text)]
    elif condition == "unflagged":
        segments[0].quality_flags = []
    elif condition == "mixed_tts":
        segments[1].tts_status = "silence_fallback"
    (ctx.job_dir / "05_synthesis.json").write_text(SynthesisArtifact(segments=segments).model_dump_json())
    assert prepare_admission(ctx)
    assert not ctx._align_preparation.estimated_reflow and ctx.backends.rewriter.calls == []


def test_estimated_atempo_corrects_filter_rounding_uniformly_without_discarding_tail(ctx_factory, monkeypatch):
    from yt2zh.stages import align
    ctx = _ctx(ctx_factory, DurationTranslator())
    _estimated_input(ctx, durations=(3, 3), source_seconds=5.5)
    factors = []
    def filter_output(ctx, samples, factor, sr):
        factors.append(factor)
        output = wavutil.resample_speed(samples, factor)
        if len(factors) <= 2:
            output.extend([3000] * 100)  # Simulate valid filter-tail rounding.
        return output
    monkeypatch.setattr(align, "_estimated_atempo", filter_output)
    assert not align.prepare_admission(ctx)
    align.run(ctx)
    artifact = _assert_complete_reflow(ctx)
    assert artifact["_estimated_timing"]["filter_passes"] == 2
    assert factors[0] == factors[1] < factors[2] == factors[3] <= align.ATEMPO_MAX
    assert ctx.backends.rewriter.calls == []


def test_estimated_filter_cannot_fit_fails_bounded_without_any_crop(ctx_factory, monkeypatch):
    from yt2zh.stages import align
    ctx = _ctx(ctx_factory, DurationTranslator())
    segments = _estimated_input(ctx, durations=(3, 3), source_seconds=5.5)
    original = {segment.tts_path: (ctx.job_dir / segment.tts_path).read_bytes() for segment in segments}
    factors = []
    def unchanged(ctx, samples, factor, sr):
        factors.append(factor)
        return samples
    monkeypatch.setattr(align, "_estimated_atempo", unchanged)
    with pytest.raises(StageError) as failure:
        align.run(ctx)
    assert "未裁剪音频" in failure.value.message
    assert len(factors) <= 6 and max(factors) <= align.ATEMPO_MAX
    assert not (ctx.job_dir / "06_dubbed.wav").exists() and not (ctx.job_dir / "06_aligned.json").exists()
    assert all((ctx.job_dir / name).read_bytes() == raw for name, raw in original.items())


@pytest.mark.parametrize("seconds,limit", [(1.1, 1.15), (1.25, 1.3)])
def test_estimated_last_filter_pass_uses_remaining_locked_tier_capacity(ctx_factory, monkeypatch, seconds, limit):
    from array import array
    import math
    from yt2zh.stages import align
    ctx = _ctx(ctx_factory, DurationTranslator())
    segments = _estimated_input(ctx, durations=(seconds/2, seconds/2), source_seconds=1)
    before = {name: (ctx.job_dir/name).read_bytes() for name in
              ["05_synthesis.json", *[segment.tts_path for segment in segments]]}
    calls = []
    def filtered(ctx, original, factor, sr):
        calls.append((len(original), factor))
        count = SR//2 + 50 if factor < limit else math.ceil(len(original)/factor)
        return array('h', [3200] * (count-1) + [1700])
    monkeypatch.setattr(align.shutil, "which", lambda tool: None)
    monkeypatch.setattr(align, "_estimated_atempo", filtered)
    assert not align.prepare_admission(ctx)
    align.run(ctx)
    timing = _assert_complete_reflow(ctx)["_estimated_timing"]
    assert timing["filter_passes"] == 3 and timing["uniform_tempo"] == limit
    assert timing["tempo_limit"] == limit and len(calls) == 6
    assert all(factor <= limit for unused, factor in calls)
    assert len({count for count, unused in calls}) == 1
    assert ctx.backends.rewriter.calls == []
    assert all((ctx.job_dir/name).read_bytes() == raw for name, raw in before.items())
    for placement in timing["placements"]:
        assert wavutil.read_wav(ctx.job_dir/placement["path"])[1][-1] == 1700


def test_estimated_filter_error_has_no_pitch_or_model_fallback(ctx_factory, monkeypatch):
    from yt2zh.stages import align, download
    ctx = _ctx(ctx_factory, DurationTranslator())
    _estimated_input(ctx, durations=(3, 3), source_seconds=5.5)
    def failed(*args, **kwargs):
        raise StageError("DOWNLOAD_FAILED", "synthetic ffmpeg failure", "download")
    monkeypatch.setattr(download, "run_ffmpeg", failed)
    with pytest.raises(StageError) as failure:
        align.run(ctx)
    assert failure.value.stage == "align" and "不变调变速失败" in failure.value.message
    assert ctx.backends.rewriter.calls == [] and not (ctx.job_dir / "06_dubbed.wav").exists()


def test_estimated_reflow_cancellation_never_publishes_output(ctx_factory, monkeypatch):
    from yt2zh.errors import JobCanceledError
    from yt2zh.stages import align
    ctx = _ctx(ctx_factory, DurationTranslator())
    _estimated_input(ctx, durations=(3, 3), source_seconds=5.5)
    def canceled(ctx, samples, factor, sr):
        ctx.is_canceled = lambda: True
        return samples
    monkeypatch.setattr(align, "_estimated_atempo", canceled)
    with pytest.raises(JobCanceledError):
        align.run(ctx)
    assert not (ctx.job_dir / "06_aligned.json").exists() and not (ctx.job_dir / "06_dubbed.wav").exists()


def test_estimated_reflow_real_atempo_keeps_every_filtered_sample(ctx_factory):
    import shutil
    from yt2zh.stages import align
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg unavailable")
    ctx = _ctx(ctx_factory, DurationTranslator())
    _estimated_input(ctx, durations=(3, 3), source_seconds=5.8)
    align.run(ctx)
    artifact = _assert_complete_reflow(ctx)
    assert 1 < artifact["_estimated_timing"]["uniform_atempo"] <= align.ATEMPO_MAX
    assert artifact["_estimated_timing"]["source_timing"] == "estimated_not_word_alignment"
    assert ctx.backends.rewriter.calls == []


@pytest.mark.parametrize("seconds,tier,limit", [(5.3, "atempo", 1.15), (5.0, "rubberband", 1.3)])
def test_estimated_reflow_locks_existing_tempo_tier_and_records_actual_filter(ctx_factory, monkeypatch, seconds, tier, limit):
    from yt2zh.stages import align
    ctx = _ctx(ctx_factory, DurationTranslator())
    _estimated_input(ctx, durations=(3, 3), source_seconds=seconds)
    original_which = align.shutil.which
    monkeypatch.setattr(align.shutil, "which", lambda tool: None if tool == "rubberband" else original_which(tool))
    monkeypatch.setattr(align, "_estimated_atempo", lambda ctx, samples, factor, sr: wavutil.resample_speed(samples, factor))
    assert not align.prepare_admission(ctx)
    align.run(ctx)
    timing = _assert_complete_reflow(ctx)["_estimated_timing"]
    assert timing["stretch_tier"] == tier and timing["tempo_limit"] == limit
    assert timing["filter_method"] == "ffmpeg_atempo"
    assert timing["uniform_atempo"] == timing["uniform_tempo"] <= limit
    assert all(item["filter_method"] == "ffmpeg_atempo" and item["stretch_tier"] == tier for item in timing["placements"])
    assert ctx.backends.rewriter.calls == []


def test_estimated_rubberband_tier_preserves_existing_hard_limit_on_filter_error(ctx_factory, monkeypatch):
    from yt2zh.stages import align
    ctx = _ctx(ctx_factory, DurationTranslator())
    _estimated_input(ctx, durations=(3, 3), source_seconds=5)
    original_which = align.shutil.which
    monkeypatch.setattr(align.shutil, "which", lambda tool: None if tool == "rubberband" else original_which(tool))
    factors = []
    def unchanged(ctx, samples, factor, sr):
        factors.append(factor)
        return samples
    monkeypatch.setattr(align, "_estimated_atempo", unchanged)
    with pytest.raises(StageError) as failure:
        align.run(ctx)
    assert "未裁剪音频" in failure.value.message
    assert factors[0] > align.ATEMPO_MAX and max(factors) == align.RUBBERBAND_MAX
    assert len(factors) <= 6 and not (ctx.job_dir / "06_dubbed.wav").exists()


@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
def test_estimated_rubberband_cli_selection_is_truthful_and_cancelable(ctx_factory, monkeypatch, outcome):
    import subprocess
    from yt2zh.errors import JobCanceledError
    from yt2zh.stages import align, download
    ctx = _ctx(ctx_factory, DurationTranslator())
    _estimated_input(ctx, durations=(3, 3), source_seconds=5)
    original_which = align.shutil.which
    monkeypatch.setattr(align.shutil, "which", lambda tool: "/synthetic/rubberband" if tool == "rubberband" else original_which(tool))
    commands = []
    def synthetic_cli(args, timeout, is_canceled):
        commands.append(args)
        assert timeout == 300 and is_canceled is ctx.is_canceled
        if outcome == "cancel": raise JobCanceledError()
        if outcome == "failure": return subprocess.CompletedProcess(args, 1, "", "")
        sr, samples = wavutil.read_wav(args[-2])
        wavutil.write_wav(args[-1], wavutil.resample_speed(samples, 1 / float(args[2])), sr)
        return subprocess.CompletedProcess(args, 0, "", "")
    monkeypatch.setattr(download, "_run_cancellable", synthetic_cli)
    monkeypatch.setattr(align, "_estimated_atempo", lambda *args: pytest.fail("selected rubberband must not silently use a different filter"))
    if outcome == "success":
        align.run(ctx)
        timing = _assert_complete_reflow(ctx)["_estimated_timing"]
        assert timing["stretch_tier"] == "rubberband" and timing["filter_method"] == "rubberband_cli"
        assert "uniform_atempo" not in timing and 1.15 < timing["uniform_tempo"] <= 1.3
    else:
        with pytest.raises(JobCanceledError if outcome == "cancel" else StageError):
            align.run(ctx)
        assert not (ctx.job_dir / "06_dubbed.wav").exists()
    assert commands and all(args[0] == "/synthetic/rubberband" and args[1] == "--time" for args in commands)
    assert ctx.backends.rewriter.calls == []


def test_estimated_existing_rubberband_tier_real_ffmpeg_fallback_has_no_cut(ctx_factory, monkeypatch):
    import shutil
    from yt2zh.stages import align
    if shutil.which("ffmpeg") is None: pytest.skip("ffmpeg unavailable")
    ctx = _ctx(ctx_factory, DurationTranslator())
    _estimated_input(ctx, durations=(3, 3), source_seconds=5)
    original_which = align.shutil.which
    monkeypatch.setattr(align.shutil, "which", lambda tool: None if tool == "rubberband" else original_which(tool))
    assert not align.prepare_admission(ctx)
    align.run(ctx)
    artifact = _assert_complete_reflow(ctx)
    timing = artifact["_estimated_timing"]
    assert timing["stretch_tier"] == "rubberband" and timing["filter_method"] == "ffmpeg_atempo"
    assert 1.15 < timing["uniform_tempo"] <= align.RUBBERBAND_MAX
    assert all(segment["align_action"] == "rubberband" for segment in artifact["segments"])
