"""Job 状态机测试：job.json 落盘、断点续跑、rerun(from_stage)、取消、失败。"""

import json

import pytest

from yt2zh import review
from yt2zh.backends.base import Backends
from yt2zh.backends.mock import (
    MockASRBackend,
    MockSeparatorBackend,
    MockTranslateBackend,
    MockTTSBackend,
)
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.job import JobRunner, STAGE_ARTIFACTS
from yt2zh.schemas import JobOptions, JobStatus, Segment

from conftest import make_test_wav


def _backends(with_separator: bool = False) -> Backends:
    return Backends(
        asr=MockASRBackend(),
        translator=MockTranslateBackend(),
        tts=MockTTSBackend(),
        separator=MockSeparatorBackend() if with_separator else None,
    )


def _make_runner(tmp_path, options=None, backends=None) -> tuple[JobRunner, str]:
    src = make_test_wav(tmp_path / "input.wav", seconds=8.0)
    opts = options or JobOptions(mock=True, output="m4a")
    runner = JobRunner(str(src), opts, backends or _backends(), tmp_path / "jobs")
    return runner, str(src)


def test_interrupted_transcription_cache_survives_resume_but_not_explicit_rerun(tmp_path, monkeypatch):
    from yt2zh.stages import transcribe
    runner, source = _make_runner(tmp_path)
    original = transcribe.run
    cache = runner.job_dir / "03_asr_cache" / "saved-window.json"
    observations = []
    def interrupted_then_complete(ctx):
        observations.append(cache.exists())
        if len(observations) == 1:
            cache.parent.mkdir()
            cache.write_text('{"saved":"received response"}')
            raise StageError("ASR_FAILED", "synthetic interruption after durable response", "transcribe")
        if len(observations) == 2:
            assert cache.read_text() == '{"saved":"received response"}'
        return original(ctx)
    monkeypatch.setattr(transcribe, "run", interrupted_then_complete)
    assert runner.run(source).state == "failed"
    assert runner.run(source).state == "done"
    assert cache.exists()
    assert runner.rerun(source, "transcribe").state == "done"
    assert observations == [False, True, False]


def test_full_run_done_and_job_json(tmp_path):
    runner, src = _make_runner(tmp_path)
    events: list[dict] = []
    runner.add_listener(events.append)
    status = runner.run(src)
    assert status.state == "done"
    assert status.stages["separate"] == "skipped"  # 默认关且无 separator
    assert all(
        status.stages[s] == "done"
        for s in ("download", "transcribe", "translate", "synthesize", "align", "mux")
    )
    # job.json 落盘且含 options 快照
    data = json.loads((runner.job_dir / "job.json").read_text(encoding="utf-8"))
    assert data["state"] == "done"
    assert data["options"]["mock"] is True
    JobStatus.model_validate(data)  # 状态可被契约模型解析
    # SSE 事件流含 stage/job
    types = [e["type"] for e in events]
    assert "stage" in types and "job" in types
    job_events = [e for e in events if e["type"] == "job"]
    assert job_events[-1]["state"] == "done"
    assert job_events[-1]["outputs"]["srt_bilingual"] == "07_bilingual.srt"


@pytest.mark.parametrize("duration,expected", [(0.5, "media_cpu"), (8.0, "inference"), (None, None)])
def test_alignment_admission_matches_actual_narration_and_never_waits_for_unusable_audio(tmp_path, duration, expected):
    from yt2zh.runtime import stage_admission, stage_model_bindings
    records = []
    class TTS(MockTTSBackend):
        def synthesize(self, text, out_path, ref_audio, ref_text):
            if duration is None:
                raise RuntimeError("synthetic unavailable TTS")
            wavutil.write_wav(out_path, wavutil.sine(duration))
            return duration
    from yt2zh import wavutil
    backends = _backends()
    backends.tts, backends.rewriter = TTS(), MockTranslateBackend()
    options = JobOptions(mock=False, clone_voice=False, output="wav")
    runner, source = _make_runner(tmp_path, options=options, backends=backends)
    class Lease:
        def release(self): pass
    class Scheduler:
        def acquire(self, **kwargs):
            records.append((runner.status.current_stage, kwargs))
            kwargs["on_acquired"]()
            return Lease()
    runner.scheduler = Scheduler()
    status = runner.run(source)
    admissions = [entry for stage, entry in records if stage == "align"]
    if expected is None:
        assert status.state == "failed" and status.error.code == "ALIGN_FAILED"
        assert admissions == [] and "均不可用" in status.error.message
        assert not (runner.job_dir / "06_dubbed.wav").exists()
        assert "ALIGN_FAILED" in (runner.job_dir / "job.log").read_text()
    else:
        assert status.state == "done", status.error
        assert len(admissions) == 1 and admissions[0]["resource"] == expected
        if expected == "media_cpu":
            assert stage_admission("align", options)[0] == 0
            assert stage_admission("align", options)[1]  # HTTP roles exist but this audio needs none.
            assert admissions[0]["memory_gb"] == 0.0
            assert admissions[0]["models"] == admissions[0]["model_bindings"] == []
        else:
            assert (admissions[0]["memory_gb"], admissions[0]["models"]) == stage_admission("align", options)
            assert admissions[0]["model_bindings"] == stage_model_bindings("align", options)


def test_resume_skips_completed_stages(tmp_path):
    runner, src = _make_runner(tmp_path)
    runner.run(src)
    events: list[dict] = []
    runner.add_listener(events.append)
    status = runner.run(src)  # 第二次运行：所有阶段产物齐备 → 全部跳过
    assert status.state == "done"
    running = [e for e in events if e["type"] == "stage" and e["status"] == "running"]
    assert running == []


def test_rerun_from_stage_invalidates_downstream(tmp_path):
    runner, src = _make_runner(tmp_path)
    runner.run(src)
    # 从 translate 重跑：translate/synthesize/align/mux 产物被清除并重跑
    status = runner.rerun(src, "translate")
    assert status.state == "done"
    for stage in ("download", "separate"):
        assert runner.status.stages[stage] in ("done", "skipped")
    for stage in ("translate", "synthesize", "align", "mux"):
        assert runner.status.stages[stage] == "done"


def test_resume_after_stage_failure(tmp_path):
    runner, src = _make_runner(tmp_path)
    runner.run(src)
    # 删除 align 产物模拟中断，重跑应只补齐 align/mux
    for rel in STAGE_ARTIFACTS["align"] + STAGE_ARTIFACTS["mux"]:
        (runner.job_dir / rel).unlink()
    runner.status.stages["align"] = "failed"
    runner.status.stages["mux"] = "pending"
    runner._save()
    status = runner.run(src)
    assert status.state == "done"
    assert (runner.job_dir / "06_dubbed.wav").exists()


def test_failure_marks_state_and_error(tmp_path):
    runner, src = _make_runner(tmp_path)
    runner.run(src)
    # 制造失败：删除输入后从 download 重跑
    bad_runner = JobRunner(
        "/nonexistent/path.wav", JobOptions(mock=True), _backends(), tmp_path / "jobs2"
    )
    status = bad_runner.run("/nonexistent/path.wav")
    assert status.state == "failed"
    assert status.error is not None
    assert status.error.code == "DOWNLOAD_FAILED"
    assert status.error.stage == "download"
    assert status.stages["download"] == "failed"


def test_separate_stage_runs_when_enabled(tmp_path):
    src = make_test_wav(tmp_path / "input.wav", seconds=6.0)
    opts = JobOptions(mock=True, separate_vocals=True, output="m4a")
    runner = JobRunner(str(src), opts, _backends(with_separator=True), tmp_path / "jobs")
    status = runner.run(str(src))
    assert status.state == "done"
    assert status.stages["separate"] == "done"
    assert (runner.job_dir / "02_vocals.wav").exists()
    assert (runner.job_dir / "02_accompaniment.wav").exists()


def test_artifacts_check_prevents_false_done(tmp_path):
    """job.json 标记 done 但产物被删 → 不算完成（重新执行该阶段）。"""
    runner, src = _make_runner(tmp_path)
    runner.run(src)
    (runner.job_dir / "03_transcript.json").unlink()
    assert not runner._stage_done("transcribe")
    assert runner._stage_done("download")


# ---------------------------------------------------------------------------
# 回归：cancel 后可 rerun（BLOCKER #2）
# ---------------------------------------------------------------------------


def test_cancel_then_rerun_succeeds(tmp_path):
    """cancel() 只 set 不清；run() 入口必须 clear，否则永远无法重跑。"""
    runner, src = _make_runner(tmp_path)
    runner.run(src)
    runner.cancel()
    assert runner.is_canceled()
    status = runner.rerun(src, "mux")
    assert status.state == "done"
    assert not runner.is_canceled()


def test_cancel_before_thread_enters_run_is_not_lost(tmp_path):
    """排队/线程竞态：run() 不得把用户已经发出的取消信号清掉。"""
    runner, src = _make_runner(tmp_path)
    runner.cancel()  # 跑之前取消
    status = runner.run(src)
    assert status.state == "canceled"
    assert runner.is_canceled()


class CancelDuringTranscribeASR(MockASRBackend):
    """transcribe 中途触发取消并抛 JobCanceledError（模拟协作式取消）。"""

    def __init__(self, runner_holder):
        self._holder = runner_holder

    def transcribe(self, audio):
        self._holder[0].cancel()
        raise JobCanceledError()


def test_cancel_resets_running_stage_to_pending(tmp_path):
    """取消分支：running 中的阶段回置 pending，便于续跑/重跑。"""
    src = str(make_test_wav(tmp_path / "input.wav", seconds=6.0))
    holder: list[JobRunner] = []
    runner = JobRunner(src, JobOptions(mock=True), _backends(), tmp_path / "jobs")
    holder.append(runner)
    runner.backends = Backends(
        asr=CancelDuringTranscribeASR(holder),
        translator=MockTranslateBackend(),
        tts=MockTTSBackend(),
    )
    status = runner.run(src)
    assert status.state == "canceled"
    assert status.stages["transcribe"] == "pending"  # 不留在 running
    assert status.current_stage is None


# ---------------------------------------------------------------------------
# 回归：StageError 无 stage 时不谎报 mux failed（#17）
# ---------------------------------------------------------------------------


class StageErrorNoStageTranslator(MockTranslateBackend):
    def summarize_terms(self, segments):
        raise StageError("TRANSLATE_FAILED", "无 stage 的结构性失败")  # stage=None


def test_stage_error_without_stage_emits_no_fake_mux_failure(tmp_path):
    backends = Backends(
        asr=MockASRBackend(),
        translator=StageErrorNoStageTranslator(),
        tts=MockTTSBackend(),
    )
    runner, src = _make_runner(tmp_path, backends=backends)
    events: list[dict] = []
    runner.add_listener(events.append)
    status = runner.run(src)
    assert status.state == "failed"
    assert status.error is not None
    assert status.error.code == "TRANSLATE_FAILED"
    assert status.error.stage is None
    failed_stage_events = [
        e for e in events if e["type"] == "stage" and e["status"] == "failed"
    ]
    assert failed_stage_events == []  # 不谎报 mux failed
    assert all(v != "failed" for v in status.stages.values())


# ---------------------------------------------------------------------------
# 回归：错误码统一（#1）：transcribe 产物缺失 → ASR_FAILED 而非 TRANSCRIBE_FAILED
# ---------------------------------------------------------------------------


def test_missing_artifacts_error_code_matches_stage_internal(tmp_path, monkeypatch):
    runner, src = _make_runner(tmp_path)

    from yt2zh.stages import transcribe

    def _run_no_artifact(ctx):
        from yt2zh.schemas import StageResult

        return StageResult(artifacts=[], summary="空")  # 不落盘产物

    monkeypatch.setattr(transcribe, "run", _run_no_artifact)
    status = runner.run(src)
    assert status.state == "failed"
    assert status.error is not None
    assert status.error.code == "ASR_FAILED"
    assert status.error.stage == "transcribe"


# ---------------------------------------------------------------------------
# 回归：_invalidate_from 清理残留产物（#17）
# ---------------------------------------------------------------------------


def test_invalidate_from_cleans_leftover_artifacts(tmp_path):
    runner, src = _make_runner(tmp_path)
    runner.run(src)
    assert (runner.job_dir / "05_voice_ref.json").exists()
    assert any((runner.job_dir / "05_audio").glob("*.wav"))
    runner._invalidate_from("synthesize")
    assert not (runner.job_dir / "05_synthesis.json").exists()
    assert not (runner.job_dir / "05_voice_ref.json").exists()
    assert not list((runner.job_dir / "05_audio").glob("*.wav"))
    assert not (runner.job_dir / "06_aligned.json").exists()
    assert not list(runner.job_dir.glob("07_output.*"))
    assert not (runner.job_dir / "07_bilingual.srt").exists()
    # 上游产物不动
    assert (runner.job_dir / "01_source.wav").exists()
    assert (runner.job_dir / "04_translation.json").exists()

    # download 残留（01_source.mp4 等）
    (runner.job_dir / "01_source.mp4").write_bytes(b"fake")
    runner._invalidate_from("download")
    assert not (runner.job_dir / "01_source.mp4").exists()
    assert not (runner.job_dir / "01_source.wav").exists()


def test_synthesize_done_requires_all_seg_wavs(tmp_path):
    """synthesize 齐备检查：05_synthesis.json 的 tts_path 逐个验存在。"""
    runner, src = _make_runner(tmp_path)
    runner.run(src)
    assert runner._stage_done("synthesize")
    seg_wav = next((runner.job_dir / "05_audio").glob("*.wav"))
    seg_wav.unlink()
    assert not runner._stage_done("synthesize")


# ---------------------------------------------------------------------------
# 回归：from_existing 重启恢复（#11 支撑）
# ---------------------------------------------------------------------------


def test_from_existing_restores_status_and_options(tmp_path):
    runner, src = _make_runner(tmp_path)
    runner.run(src)
    restored = JobRunner.from_existing(runner.job_dir, _backends())
    assert restored.job_id == runner.job_id
    assert restored.status.state == "done"
    assert restored.options.mock is True
    assert not restored.is_canceled()
    # 恢复后续跑：产物齐备全部跳过
    status = restored.run(src)
    assert status.state == "done"


@pytest.mark.parametrize("missing_stage", ["download", "transcribe", "translate"])
def test_resume_rebuilt_upstream_replaces_downstream_and_preserves_previous(tmp_path, missing_stage):
    """Missing upstream output cannot leave old translation/audio marked current."""
    class ChangingASR:
        text = "Old source."
        calls = 0

        def transcribe(self, audio):
            # Clone-reference recognition is separate work; this assertion
            # counts only full-source transcription requests.
            self.calls += int(audio.name in ("01_source.wav", "02_vocals.wav"))
            return [Segment(id=1, start=0.5, end=4.0, text=self.text)]

    class ChangingTranslator(MockTranslateBackend):
        text = "旧内容"

        def translate(self, segments, terms, max_chars):
            result = [segment.model_copy(deep=True) for segment in segments]
            for segment in result:
                segment.text_zh = self.text
            return result

    asr = ChangingASR()
    translator = ChangingTranslator()
    runner, src = _make_runner(
        tmp_path, options=JobOptions(mock=True, output="wav"),
        backends=Backends(asr=asr, translator=translator, tts=MockTTSBackend()),
    )
    assert runner.run(src).state == "done"
    old_revision = review.revision(runner.job_dir)
    old_output = (runner.job_dir / "07_output.wav").read_bytes()
    old_tts = (runner.job_dir / "05_audio/seg_0001.wav").read_bytes()
    original_asr_calls = asr.calls

    (runner.job_dir / STAGE_ARTIFACTS[missing_stage][0]).unlink()
    asr.text = "New source."
    translator.text = "新内容"
    assert runner.run(src).state == "done"
    document = review.load_document(runner.job_dir)
    assert document["segments"][0]["text_zh"] == "新内容"
    if missing_stage == "download":
        assert document["segments"][0]["text"] == "New source."
        assert asr.calls > original_asr_calls
    else:
        # Missing derived JSON can be reconstructed from a durable, bound ASR
        # response. Ordinary resume must not resend a completed request.
        assert document["segments"][0]["text"] == "Old source."
        assert asr.calls == original_asr_calls
    assert (runner.job_dir / "05_audio/seg_0001.wav").read_bytes() != old_tts
    result = review.result_state(runner.job_dir, runner.status.state)
    assert result["state"] == "current"
    assert result["previous"]["revision"] == old_revision
    previous_audio = runner.job_dir / result["previous"]["outputs"]["audio"]
    assert previous_audio.read_bytes() == old_output


def test_cancel_after_final_stage_returns_never_publishes_done(tmp_path, monkeypatch):
    """A cancel during the final stage must survive its cooperative boundary."""
    from yt2zh.stages import mux

    runner, src = _make_runner(tmp_path, options=JobOptions(mock=True, output="wav"))
    events = []
    runner.add_listener(events.append)
    original = mux.run

    def cancel_after_output(ctx):
        result = original(ctx)
        runner.cancel()
        return result

    monkeypatch.setattr(mux, "run", cancel_after_output)
    status = runner.run(src)
    assert status.state == "canceled"
    assert status.stages["mux"] == "pending"
    assert not any(event.get("type") == "job" and event.get("state") == "done" for event in events)
    assert not review.result_state(runner.job_dir, status.state)["latest_exportable"]
    assert json.loads(runner.status_path.read_text())["state"] == "canceled"

    monkeypatch.setattr(mux, "run", original)
    assert runner.rerun(src, "mux").state == "done"


@pytest.mark.parametrize("outcome", ["done", "canceled", "failed"])
def test_terminal_event_is_published_only_after_status_is_persisted(tmp_path, monkeypatch, outcome):
    """A client may close/restart the sidecar as soon as it receives a terminal event."""
    from yt2zh.stages import download

    runner, src = _make_runner(tmp_path, options=JobOptions(mock=True, output="wav"))
    persisted = []

    def observe(event):
        if event.get("type") == "job":
            persisted.append(json.loads(runner.status_path.read_text())["state"])

    runner.add_listener(observe)
    if outcome == "canceled":
        runner.cancel()
    elif outcome == "failed":
        def fail(ctx, source):
            raise StageError("DOWNLOAD_FAILED", "injected download failure", "download")
        monkeypatch.setattr(download, "run", fail)

    assert runner.run(src).state == outcome
    assert persisted == [outcome]


@pytest.mark.parametrize("interruption", ["cancel", "backup_failure"])
def test_resume_upstream_preparation_keeps_existing_outputs_on_interruption(tmp_path, monkeypatch, interruption):
    runner, src = _make_runner(tmp_path, options=JobOptions(mock=True, output="wav"))
    assert runner.run(src).state == "done"
    preserved = {
        relative: (runner.job_dir / relative).read_bytes()
        for relative in ("04_translation.json", "05_audio/seg_0001.wav", "06_dubbed.wav", "07_output.wav", "07_outputs.json")
    }
    (runner.job_dir / "03_transcript.json").unlink()

    def interrupt(job_dir):
        if interruption == "cancel":
            runner.cancel()
        else:
            raise OSError("backup disk failure")

    monkeypatch.setattr(review, "snapshot_previous", interrupt)
    status = runner.run(src)
    assert status.state == ("canceled" if interruption == "cancel" else "failed")
    assert {relative: (runner.job_dir / relative).read_bytes() for relative in preserved} == preserved
    assert not review.result_state(runner.job_dir, status.state)["latest_exportable"]


def test_cancel_on_last_stage_done_event_prevents_job_done(tmp_path):
    runner, src = _make_runner(tmp_path, options=JobOptions(mock=True, output="wav"))
    terminals = []

    def cancel_at_final_boundary(event):
        if event.get("type") == "stage" and event.get("stage") == "mux" and event.get("status") == "done":
            runner.cancel()
        elif event.get("type") == "job":
            terminals.append(event["state"])

    runner.add_listener(cancel_at_final_boundary)
    assert runner.run(src).state == "canceled"
    assert terminals == ["canceled"]


@pytest.mark.parametrize("cache_directory,from_stage", [("05_audio", "synthesize"), ("06_audio", "align")])
def test_invalidate_refuses_linked_cache_before_deleting_any_artifact(tmp_path, cache_directory, from_stage):
    runner, src = _make_runner(tmp_path)
    external = tmp_path / "external-audio"
    external.mkdir()
    protected = external / "seg_0001.wav"
    protected.write_bytes(b"external media must survive")
    (runner.job_dir / cache_directory).symlink_to(external, target_is_directory=True)
    artifact = runner.job_dir / STAGE_ARTIFACTS[from_stage][0]
    artifact.write_bytes(b"existing stage output")
    outputs = runner.job_dir / "07_outputs.json"
    outputs.write_bytes(b"existing final output")
    stages = runner.status.stages.copy()

    with pytest.raises(review.ReviewError, match="符号链接"):
        runner._invalidate_from(from_stage)
    assert protected.read_bytes() == b"external media must survive"
    assert artifact.read_bytes() == b"existing stage output"
    assert outputs.read_bytes() == b"existing final output"
    assert runner.status.stages == stages


def test_invalidate_refuses_linked_jobs_root(tmp_path):
    runner, src = _make_runner(tmp_path)
    cache = runner.job_dir / "05_audio"
    cache.mkdir()
    protected = cache / "seg_0001.wav"
    protected.write_bytes(b"media behind a linked task root")
    moved_root = tmp_path / "moved-jobs"
    runner.jobs_root.rename(moved_root)
    runner.jobs_root.symlink_to(moved_root, target_is_directory=True)

    with pytest.raises(review.ReviewError, match="符号链接"):
        runner._invalidate_from("synthesize")
    assert protected.read_bytes() == b"media behind a linked task root"
