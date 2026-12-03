import html
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from yt2zh import quality, review, subtitle_alignment, subtitles, wavutil
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.schemas import AlignArtifact, JobOptions, MuxOutputsArtifact, Segment, TranslationArtifact
from yt2zh.stages import mux


def test_subtitle_only_keeps_source_milliseconds_and_skips_audio(ctx_factory, monkeypatch):
    ctx = ctx_factory(options=JobOptions(output="srt"))
    segments = [Segment(id=1, start=.127, end=1.283, text="hello", text_zh="你好",
                        rendered_start=.425, rendered_end=1.121)]
    artifact = TranslationArtifact(segments=segments)
    review.new_translation(ctx.job_dir / "04_translation.json", artifact.model_dump())

    def forbidden(*args, **kwargs):
        pytest.fail("subtitle-only mux must not invoke audio or media probes")

    monkeypatch.setattr(quality, "audio_stats", forbidden)
    monkeypatch.setattr(quality, "probe_media", forbidden)
    monkeypatch.setattr(subtitle_alignment, "generate", forbidden)
    mux.run(ctx)
    out = mux.outputs_from_artifact(ctx.job_dir)
    assert out.audio is None and out.video is None
    assert (ctx.job_dir / out.srt_zh).read_text() == "1\n00:00:00,127 --> 00:00:01,283\n你好\n"
    report = review.read_json(ctx.job_dir / quality.REPORT)
    assert report["media"]["expected_duration"] == 1.283
    assert report["status"] == "pass"
    timing = review.read_json(ctx.job_dir / subtitle_alignment.REPORT)
    assert timing["method"] == "source_intervals" and not timing["word_alignment"]


def test_embedded_mp4_requires_source_video_before_audio_work(ctx_factory, monkeypatch):
    ctx = ctx_factory(options=JobOptions(output="mp4", embed_subtitles=True))
    monkeypatch.setattr(subtitle_alignment, "generate", lambda *a: pytest.fail("must reject before timing work"))
    with pytest.raises(StageError, match="需要源视频"):
        mux.run(ctx)
    assert not (ctx.job_dir / "07_outputs.json").exists()


def test_cancel_soft_mux_preserves_existing_output(tmp_path, monkeypatch):
    out = tmp_path / "output.mp4"
    out.write_bytes(b"PREVIOUS_MP4")
    cues = [subtitles.Cue(1, 0, 100, "hello", "你好")]
    for file, bilingual in ((mux.SRT_ZH, False), (mux.SRT_BILINGUAL, True)):
        (tmp_path / file).write_text(subtitles.serialize(cues, bilingual))
    monkeypatch.setattr(mux.shutil, "which", lambda _: "/fake/ffmpeg")
    cancel = False

    def encode(argv, timeout, canceled):
        nonlocal cancel
        assert "text2movsub,setts=time_base=1/1000" in argv and "language=zho" in argv
        candidate = out.parent / argv[-1]
        assert candidate != out
        candidate.write_bytes(b"CANDIDATE_MP4")
        cancel = True
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(mux, "_run_cancellable", encode)
    with pytest.raises(JobCanceledError):
        mux.run_ffmpeg_subtitle_mux(tmp_path / "source.mp4", tmp_path / "source.wav", out, .1,
                                   tmp_path / mux.SRT_ZH, cues, burn=False, is_canceled=lambda: cancel)
    assert out.read_bytes() == b"PREVIOUS_MP4"


@pytest.mark.parametrize("tracks,code", [
    ([], "SUBTITLE_EMBEDDED_MISSING"),
    ([dict(codec="mov_text", language="zho", title="中文", default=1, samples=3)],
     "SUBTITLE_EMBEDDED_MISSING"),
    ([dict(codec="mov_text", language="zho", title="中文", default=1, samples=3),
      dict(codec="mov_text", language="zho", title="原文与中文", default=0, samples=3)],
     "SUBTITLE_EMBEDDED_MISSING"),
    ([dict(codec="mov_text", language="zho", title="中文", default=1, samples=3),
      dict(codec="mov_text", language="mul", title="原文与中文", default=1, samples=3)],
     "SUBTITLE_EMBEDDED_MISSING"),
    ([dict(codec="mov_text", language="zho", title="中文", default=1, samples=3),
      dict(codec="mov_text", language="mul", title="原文与中文", default=0, samples=3, style_bytes=20)],
     "SUBTITLE_EMBEDDED_MISSING"),
    ([dict(codec="mov_text", language="zho", title="中文", default=1, samples=3),
      dict(codec="mov_text", language="mul", title="原文与中文", default=0, samples=None)],
     "SUBTITLE_EMBEDDED_UNVERIFIED"),
])
def test_soft_report_checks_both_subtitle_tracks(tmp_path, monkeypatch, tracks, code):
    tracks = [dict(style_bytes=68) | track for track in tracks]
    aligned = AlignArtifact(segments=[Segment(id=1, start=0, end=.5, text="hello", text_zh="你好",
                                              tts_status="generated")], duration=1)
    wavutil.write_wav(tmp_path / aligned.dubbed_path, wavutil.sine(1))
    for relative, bilingual in ((mux.SRT_ZH, False), (mux.SRT_BILINGUAL, True)):
        (tmp_path / relative).write_text(mux.build_srt(aligned.segments, bilingual))
    outputs = MuxOutputsArtifact(video="07_output.mp4", srt_zh=mux.SRT_ZH, srt_bilingual=mux.SRT_BILINGUAL)
    (tmp_path / outputs.video).write_bytes(b"MP4_WITH_NO_CAPTIONS")
    monkeypatch.setattr(quality, "probe_media", lambda _: (dict(has_audio=True, has_video=True, audio_duration=1,
        video_duration=1, audio_start=0., video_start=0., subtitle_streams=tracks), []))
    report = quality.generate_report(tmp_path, JobOptions(output="mp4", embed_subtitles=True), aligned, outputs)
    assert report["status"] == ("unknown" if code == "SUBTITLE_EMBEDDED_UNVERIFIED" else "blocked")
    assert report["issues"] == [{"code": code, "severity": quality.SEVERITIES[code], "stage": "mux",
                                 "segment_id": None}]


def test_soft_mux_verifies_each_track_against_its_own_sidecar(tmp_path, monkeypatch):
    old = tmp_path / "07_output.mp4"
    old.write_bytes(b"previous")
    cues = [subtitles.Cue(1, 0, 100, "original", "中文")]
    zh = tmp_path / mux.SRT_ZH
    zh.write_text(subtitles.serialize(cues, False))
    (tmp_path / mux.SRT_BILINGUAL).write_text(subtitles.serialize(cues, True))
    monkeypatch.setattr(mux.shutil, "which", lambda _: "/fake/ffmpeg")

    def wrong_second_track(command, timeout, is_canceled):
        if "text2movsub,setts=time_base=1/1000" in command:
            Path(command[-1]).write_bytes(b"candidate")
        else:
            # Both tracks decode and have the right times, but both contain Chinese only.
            for i in (0, 1):
                Path(command[-1]).with_name(f"decoded-{i}.srt").write_bytes(zh.read_bytes())
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(mux, "_run_cancellable", wrong_second_track)
    with pytest.raises(StageError, match="文字或时间"):
        mux.run_ffmpeg_subtitle_mux(tmp_path / "v.mp4", tmp_path / "a.wav", old, .1, zh, cues, burn=False)
    assert old.read_bytes() == b"previous"


def test_real_soft_mux_preserves_video_and_extracts_two_distinct_captions(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe required to verify real MP4 subtitle tracks")
    video, audio, out = (tmp_path / name for name in ("source.mp4", "dubbed.wav", "07_output.mp4"))
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:r=10", "-t", "1",
                    "-c:v", "mpeg4", str(video)], check=True, timeout=20)
    wavutil.write_wav(audio, wavutil.sine(1))
    cues = [subtitles.Cue(1, 86, 401, r"Original & <html> \N", r"第一句 {\i1} &lt; 😀。"),
            subtitles.Cue(2, 401, 563, "Second", "第二句。"),
            subtitles.Cue(3, 700, 974, "Third", "第三句。")]
    sources = (tmp_path / mux.SRT_ZH, tmp_path / mux.SRT_BILINGUAL)
    for i, path in enumerate(sources):
        path.write_text(subtitles.serialize(cues, bilingual=bool(i)), encoding="utf-8")
    mux.run_ffmpeg_subtitle_mux(video, audio, out, 1, sources[0], cues, burn=False)
    media, issues = quality.probe_media(out)
    assert not issues and media['has_audio'] and media['has_video']
    tracks = media['subtitle_streams']
    assert [(t['codec'], t['language'], t['title'], t['default']) for t in tracks] == [
        ('mov_text', 'zho', '中文', 1), ('mov_text', 'mul', '原文与中文', 0)]
    assert all(t['style_bytes'] >= 48 for t in tracks)
    for i, path in enumerate(sources):
        # Read the actual length-prefixed text from the MP4 independently of
        # the production FFmpeg subtitle verification path.
        packets = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", f"s:{i}",
            "-show_packets", "-show_entries", "packet=pos,size,pts_time,duration_time",
            "-of", "json", str(out)], timeout=20))["packets"]
        actual = []
        with out.open("rb") as media_file:
            for packet in packets:
                media_file.seek(int(packet["pos"]))
                size = int.from_bytes(media_file.read(2), "big")
                if size:
                    assert size + 2 <= int(packet["size"])
                    start = round(float(packet["pts_time"]) * 1000)
                    end = start + round(float(packet["duration_time"]) * 1000)
                    actual.append((start, end, media_file.read(size).decode()))
        blocks = path.read_text().strip().split("\n\n")
        assert actual == [(cue.start_ms, cue.end_ms, html.unescape(block.split("\n", 2)[2]))
                          for cue, block in zip(cues, blocks)]
    hashes = [subprocess.check_output([ffmpeg, "-v", "error", "-i", str(path), "-map", "0:v:0",
                                       "-c", "copy", "-f", "hash", "-"], timeout=20) for path in (video, out)]
    assert hashes[0] == hashes[1]
