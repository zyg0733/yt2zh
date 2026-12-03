"""阶段 7：mux — SRT 导出（双语 + 纯中文）与混流。

产物：07_bilingual.srt、07_subtitles.zh.srt、07_output.mp4（有源视频且
ffmpeg 可用时）、M4A 或显式/回退 WAV + 07_outputs.json + 07_quality.json。
ffmpeg 混流封装为模块级函数，可注入替换以便测试。
"""

from __future__ import annotations

import html
import math
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from yt2zh import wavutil, quality, subtitles, review, subtitle_alignment
from yt2zh.errors import JobCanceledError, StageError
from yt2zh.schemas import (
    AlignArtifact,
    JobOutputs,
    MuxOutputsArtifact,
    Segment,
    StageResult,
    TranslationArtifact,
)
from yt2zh.stages.download import VIDEO_SUFFIXES, _run_cancellable


# 3GPP timed-text (tx3g) sample description. AVFoundation needs a default
# text box/style and font table even for plain, unstyled UTF-8 samples.
TX3G_STYLE = (
    "00000000" "01ff" "000000ff"  # display flags, centered/bottom, black background
    "0000000000000000"            # default text box
    "0000000000010010ffffffff"    # font ID 1, plain 16 pt, white RGBA
    "00000012667461620001000105417269616c"  # ftab: one entry, ID 1, Arial
)


def format_timestamp(seconds: float) -> str:
    """SRT 时间戳 HH:MM:SS,mmm。先整体舍入到毫秒再拆分，保证进位级联
    （如 59.9996s → 00:01:00,000，而非非法的 00:00:60,000）。"""
    total_ms = max(0, int(round(seconds * 1000)))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    m = (total_s // 60) % 60
    h = total_s // 3600
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def build_srt(segments: list[Segment], bilingual: bool, duration: float | None = None,
              max_chars_per_line: int = 20) -> str:
    cues, _ = subtitles.make_cues(segments, duration)
    return subtitles.serialize(cues, bilingual, max_chars_per_line)


def run_ffmpeg_mux(
    video: Path, dubbed: Path, out: Path, duration: float | None = None
) -> None:
    """ffmpeg 混流子进程封装：配音轨替换原音轨，可注入替换。

    时长收敛用显式 `-t <duration>`（配音轨时长），不用 `-shortest`
    （容器/流元数据时长不可靠，可能截断或拖长）。
    """
    exe = shutil.which("ffmpeg")
    if exe is None:
        raise StageError("MUX_FAILED", "未找到 ffmpeg", "mux")
    args = [
        exe,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(video),
        "-i",
        str(dubbed),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
    ]
    if duration is not None and duration > 0:
        args += ["-t", f"{duration:.3f}"]
    args.append(str(out))
    proc = subprocess.run(args, capture_output=True, text=True, timeout=1800)
    if proc.returncode != 0:
        raise StageError(
            "MUX_FAILED",
            f"ffmpeg 混流失败（code={proc.returncode}）：{proc.stderr.strip()[:500]}",
            "mux",
        )


def _video_size(video: Path, is_canceled) -> tuple[int, int]:
    exe = shutil.which("ffprobe")
    if exe is None:
        raise StageError("SUBTITLE_BURN_UNAVAILABLE", "字幕烧录需要 ffprobe 读取视频尺寸", "mux")
    try:
        result = _run_cancellable([exe, "-v", "error", "-protocol_whitelist", "file,pipe", "-select_streams", "v:0",
                                   "-show_entries", "stream=width,height:stream_side_data=rotation", "-of", "json",
                                   str(video.absolute())], 20, is_canceled)
        if result.returncode != 0 or len(result.stdout) > 8192:
            raise ValueError("invalid video geometry response")
        stream = json.loads(result.stdout)["streams"][0]
        width, height = stream["width"], stream["height"]
        if type(width) is not int or type(height) is not int or not (32 <= width <= 8192 and 32 <= height <= 8192):
            raise ValueError("unsupported video size")
        rotation = next((item["rotation"] for item in stream.get("side_data_list", []) if "rotation" in item), 0)
        if abs(float(rotation) % 180 - 90) < 1:
            width, height = height, width
        return width, height
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.TimeoutExpired):
        raise StageError("SUBTITLE_BURN_FAILED", "无法读取适合字幕烧录的视频尺寸", "mux") from None


def _verify_soft_subtitles(exe: str, candidate: Path, plain_tracks: list[Path], is_canceled) -> None:
    if is_canceled is not None and is_canceled():
        raise JobCanceledError()
    decoded = [candidate.parent / f"decoded-{i}.srt" for i in range(len(plain_tracks))]
    # Unwrap the actual tx3g packets. A normal mov_text -> ASS -> SRT transcode
    # interprets literal backslashes and layout tags a second time.
    command = [exe, "-hide_banner", "-nostdin", "-loglevel", "error", "-n", "-protocol_whitelist", "file,pipe",
               "-c:s", "subrip", "-i", str(candidate.absolute())]
    for i, path in enumerate(decoded):
        command += ["-map", f"0:s:{i}", "-c:s", "copy", "-bsf:s", "mov2textsub,noise=drop=not(size)",
                    "-f", "srt", str(path.absolute())]
    try:
        result = _run_cancellable(command, 1800, is_canceled)
        if result.returncode != 0:
            raise ValueError("unable to decode subtitle tracks")
        for expected, actual in zip(plain_tracks, decoded):
            with expected.open("rb") as source, actual.open("rb") as extracted:
                # FFmpeg adds one blank line after the last SRT block.
                if any(line != extracted.readline() for line in source) or extracted.read(2) not in (b"", b"\n"):
                    raise ValueError("embedded subtitle differs from sidecar")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise StageError("SUBTITLE_EMBED_FAILED", "MP4 字幕轨的文字或时间未通过与外挂字幕的逐条核对，已保留旧成品", "mux") from None


def run_ffmpeg_subtitle_mux(video: Path, audio: Path, out: Path, duration: float, subtitle: Path,
                            cues: list[subtitles.Cue], *, burn: bool, is_canceled=None) -> None:
    """Write a checked MP4 in a private staging folder before replacing the output."""
    exe = shutil.which("ffmpeg")
    if exe is None or not cues:
        raise StageError("MUX_FAILED", "内嵌或烧录字幕需要 ffmpeg 和有效中文字幕", "mux")
    failure = "SUBTITLE_BURN_FAILED" if burn else "SUBTITLE_EMBED_FAILED"
    with tempfile.TemporaryDirectory(prefix=".subtitle-mux-", dir=out.parent) as name:
        folder = Path(name)
        candidate = folder / "output.mp4"
        inputs = ["-protocol_whitelist", "file,pipe", "-i", str(video.absolute()),
                  "-protocol_whitelist", "file,pipe", "-i", str(audio.absolute())]
        if burn:
            from yt2zh.subtitle_burn import write_overlay
            width, height = _video_size(video, is_canceled)
            raster_width = min(1920, width)
            overlay_height = min(height, max(24, round(height * .46)))
            raster_height = max(24, min(960, round(overlay_height * raster_width / width)))
            playlist = write_overlay(cues, folder, raster_width, raster_height, duration, is_canceled)
            inputs += ["-protocol_whitelist", "file,pipe", "-f", "concat", "-safe", "0", "-i", str(playlist.absolute())]
            video_options = ["-filter_complex",
                             f"[2:v]scale={width}:{overlay_height},format=rgba[caption];"
                             "[0:v:0][caption]overlay=x=(W-w)/2:y=H-h:format=auto,"
                             "pad=ceil(iw/2)*2:ceil(ih/2)*2,format=yuv420p[v]",
                             "-map", "[v]", "-c:v", "h264_videotoolbox", "-allow_sw", "1",
                             "-b:v", str(max(2_500_000, min(18_000_000, width * height * 4)))]
        else:
            sidecars = (subtitle, subtitle.with_name(SRT_BILINGUAL))
            plain_tracks = []
            # Raw SubRip PTS and durations are integer milliseconds.
            video_options = ["-map", "0:v:0", "-c:v", "copy", "-c:s", "copy",
                             "-bsf:s", "text2movsub,setts=time_base=1/1000"]
            for i, (sidecar, (language, title, default)) in enumerate(zip(sidecars, quality.SOFT_SUBTITLE_TRACKS)):
                # SRT escapes <, > and & for display. MP4 timed text carries
                # literal UTF-8, so remove exactly the sidecar's escaping layer.
                plain = folder / f"plain-{i}.srt"
                with sidecar.open(encoding="utf-8") as source, plain.open("x", encoding="utf-8") as target:
                    for line in source:
                        target.write(html.unescape(line))
                plain_tracks.append(plain)
                track = folder / f"track-{i}.ffconcat"
                # Only the fixed private filename enters the concat script.
                # Copying the demuxed SRT text avoids ASS/HTML interpretation.
                track.write_text(f"ffconcat version 1.0\nstream\nstream_codec mov_text\n"
                                 f"stream_extradata {TX3G_STYLE}\nfile {plain.name}\n", encoding="ascii")
                inputs += ["-protocol_whitelist", "file,pipe", "-f", "concat", "-safe", "1", "-i", str(track.absolute())]
                video_options += ["-map", f"{i + 2}:s:0", f"-metadata:s:s:{i}", f"language={language}",
                                  f"-metadata:s:s:{i}", f"handler_name={title}",
                                  f"-disposition:s:{i}", "default" if default else "0"]
        command = [exe, "-hide_banner", "-nostdin", "-loglevel", "error", "-n", *inputs, *video_options,
                   "-map", "1:a:0", "-c:a", "aac", "-t", f"{duration:.3f}", "-movflags", "+faststart", str(candidate)]
        try:
            result = _run_cancellable(command, 1800, is_canceled)
        except (OSError, subprocess.TimeoutExpired):
            raise StageError(failure, "视频字幕封装超时或无法启动", "mux") from None
        if result.returncode != 0 or not candidate.is_file() or candidate.stat().st_size == 0:
            raise StageError(failure, f"视频字幕封装失败（ffmpeg code={result.returncode}）", "mux")
        if not burn:
            _verify_soft_subtitles(exe, candidate, plain_tracks, is_canceled)
        if is_canceled is not None and is_canceled():
            raise JobCanceledError()
        os.replace(candidate, out)


SRT_ZH = "07_subtitles.zh.srt"
SRT_BILINGUAL = "07_bilingual.srt"


def _write_subtitle_files(ctx, cues):
    outputs = MuxOutputsArtifact(srt_zh=SRT_ZH, srt_bilingual=SRT_BILINGUAL)
    for relative, bilingual in ((SRT_ZH, False), (SRT_BILINGUAL, True)):
        path = review._safe_relative(ctx.job_dir, relative)
        content = subtitles.serialize(cues, bilingual, ctx.options.max_chars_per_line)
        fd, temporary = tempfile.mkstemp(prefix=".srt-", dir=ctx.job_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
    return outputs


def _run_subtitle_only(ctx):
    document = review.load_document(ctx.job_dir)
    artifact = TranslationArtifact.model_validate(document)
    cues, issues = subtitle_alignment.generate_source_intervals(ctx, artifact.segments, review.digest(document))
    outputs = _write_subtitle_files(ctx, cues)
    review.atomic_json(review._safe_relative(ctx.job_dir, "07_outputs.json"), outputs.model_dump())
    report = quality.generate_subtitle_report(ctx.job_dir, ctx.options, cues, len(artifact.segments), issues)
    ctx.emit({"type": "log", "level": "info" if report["status"] == "pass" else "warn",
              "message": f"字幕结构检查：{report['status']}"})
    return StageResult(artifacts=[SRT_BILINGUAL, SRT_ZH, subtitle_alignment.REPORT, "07_outputs.json", quality.REPORT],
                       summary="中文字幕与双语字幕导出完成")


# 背景音（伴奏轨）混入时的音量衰减（审查 B5：保留背景音但让位于配音）
ACCOMPANIMENT_VOLUME = 0.35

# 混音产物（相对 job_dir）：配音轨 + 伴奏轨 amix 结果
MIXED_WAV_NAME = "07_mixed.wav"


def run_ffmpeg_mix(
    dubbed: Path, accompaniment: Path, out: Path, volume: float = ACCOMPANIMENT_VOLUME,
    *, accompaniment_end: float | None = None, accompaniment_start: float | None = None,
) -> None:
    """ffmpeg 混流子进程封装：配音轨 + 伴奏轨（降 volume）amix 混合为 wav。

    amix duration=first：输出时长以配音轨为准；normalize=0 防止 amix
    默认的按输入数衰减。可注入替换以便测试。
    """
    if accompaniment_end is not None and (isinstance(accompaniment_end, bool)
            or not math.isfinite(accompaniment_end) or accompaniment_end < 0):
        raise ValueError("背景音结束位置必须是有限非负秒数")
    if accompaniment_start is not None and (isinstance(accompaniment_start, bool)
            or not math.isfinite(accompaniment_start) or accompaniment_start < 0
            or accompaniment_end is not None and accompaniment_start >= accompaniment_end):
        raise ValueError("背景音开始位置必须是有效的有限非负秒数")
    background = f"[1:a]volume={volume}"
    if accompaniment_start is not None:
        first = round(accompaniment_start * 16000)
        background += f",aresample=16000,atrim=start_sample={first}"
        if accompaniment_end is not None:
            background += f":end_sample={round(accompaniment_end*16000)}"
        background += f",asetpts=PTS-STARTPTS,adelay={first}S:all=1,apad"
    elif accompaniment_end is not None:
        # The original audio is already present in the reviewed tail. Mixing
        # the separated accompaniment there again would double its background.
        background += f",aresample=16000,atrim=end_sample={round(accompaniment_end*16000)},apad"
    exe = shutil.which("ffmpeg")
    if exe is None:
        raise StageError("MUX_FAILED", "未找到 ffmpeg", "mux")
    args = [
        exe,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(dubbed),
        "-i",
        str(accompaniment),
        "-filter_complex",
        background + "[bg];"
        "[0:a][bg]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]",
        "-map",
        "[a]",
        "-ac",
        "1",
        "-ar",
        "16000",
        str(out),
    ]
    proc = subprocess.run(args, capture_output=True, text=True, timeout=1800)
    if proc.returncode != 0:
        raise StageError(
            "MUX_FAILED",
            f"ffmpeg 背景音混合失败（code={proc.returncode}）："
            f"{proc.stderr.strip()[:500]}",
            "mux",
        )


def run_ffmpeg_m4a(dubbed: Path, out: Path) -> None:
    """ffmpeg 音频封装：配音轨编码为 AAC/m4a，可注入替换。"""
    exe = shutil.which("ffmpeg")
    if exe is None:
        raise StageError("MUX_FAILED", "未找到 ffmpeg", "mux")
    proc = subprocess.run(
        [
            exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(dubbed),
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=1800,
    )
    if proc.returncode != 0:
        raise StageError(
            "MUX_FAILED",
            f"ffmpeg 音频编码失败（code={proc.returncode}）：{proc.stderr.strip()[:500]}",
            "mux",
        )


def run(ctx) -> StageResult:
    if ctx.options.output == "srt":
        return _run_subtitle_only(ctx)
    soft = bool(getattr(ctx.options, "embed_subtitles", False))
    burn = bool(getattr(ctx.options, "burn_subtitles", False))
    has_ffmpeg = shutil.which("ffmpeg") is not None
    source_videos = sorted(path for path in ctx.job_dir.glob("01_source.*")
                           if path.suffix.lower() in VIDEO_SUFFIXES)
    if soft or burn:
        if ctx.options.output != "mp4" or soft and burn:
            raise StageError("MUX_FAILED", "只能为 MP4 选择一种字幕内嵌方式", "mux")
        if not source_videos or not has_ffmpeg:
            raise StageError("MUX_FAILED", "MP4 字幕封装需要源视频和 ffmpeg", "mux")
    aligned_path = ctx.job_dir / "06_aligned.json"
    if not aligned_path.exists():
        raise StageError("MUX_FAILED", "缺少 06_aligned.json", "mux")
    aligned_data = review.read_json(aligned_path)
    aligned = AlignArtifact.model_validate(aligned_data)
    dubbed = review._safe_relative(ctx.job_dir, aligned.dubbed_path)
    if not dubbed.exists():
        raise StageError("MUX_FAILED", f"缺少 {aligned.dubbed_path}", "mux")

    # SRT 导出
    # A separate axis follows audible activity in each complete placed clip.
    # Optional ASR mode requires real word evidence and never rewrites text.
    cues, quality_issues = subtitle_alignment.generate(ctx, aligned)
    outputs = _write_subtitle_files(ctx, cues)
    artifacts = [SRT_BILINGUAL, SRT_ZH, subtitle_alignment.REPORT]

    # 混流：有源视频 + mp4 输出 + ffmpeg 可用 → 07_output.mp4；
    # m4a 输出 + ffmpeg 可用 → 07_output.m4a（AAC）；否则 wav 兜底 + warn
    # 背景音混流（审查 B5）：存在伴奏轨且 ffmpeg 可用时，配音轨 + 伴奏轨
    # （降 volume）amix 混合，后续所有输出路径（mp4/m4a/wav）都用混合结果
    audio_track = dubbed
    accompaniment = ctx.job_dir / "02_accompaniment.wav"
    if accompaniment.exists():
        if has_ffmpeg:
            mixed = ctx.job_dir / MIXED_WAV_NAME
            head_start = None
            if ctx.options.source_audio_head is not None:
                head = aligned_data.get('_source_audio_head', {})
                if (not isinstance(head, dict) or head.get('confirmation') != 'explicit_user'
                        or head.get('source_sha256') != ctx.options.source_audio_head.source_sha256
                        or type(head.get('render_head_frames')) is not int or head['render_head_frames'] <= 0
                        or head.get('render_sample_rate') != 16000):
                    raise StageError('MUX_FAILED', '缺少已确认片头的实际PCM帧边界，未重复混入背景音', 'mux')
                head_start = head['render_head_frames'] / 16000
            if ctx.options.source_audio_tail is not None:
                tail = aligned_data.get("_source_audio_tail", {})
                if (not isinstance(tail, dict) or tail.get("confirmation") != "explicit_user"
                        or tail.get("source_sha256") != ctx.options.source_audio_tail.source_sha256
                        or type(tail.get("render_speech_frames")) is not int
                        or tail["render_speech_frames"] <= 0
                        or tail.get("render_sample_rate") != 16000):
                    raise StageError("MUX_FAILED", "缺少已确认原声尾段的实际帧边界，未重复混入背景音", "mux")
                params = {'accompaniment_end': tail['render_speech_frames'] / 16000}
                if head_start is not None: params['accompaniment_start'] = head_start
                run_ffmpeg_mix(dubbed, accompaniment, mixed, **params)
            else:
                if head_start is None: run_ffmpeg_mix(dubbed, accompaniment, mixed)
                else: run_ffmpeg_mix(dubbed, accompaniment, mixed, accompaniment_start=head_start)
            audio_track = mixed
            artifacts.append(MIXED_WAV_NAME)
            ctx.emit(
                {
                    "type": "log",
                    "level": "info",
                    "message": f"混入背景音：{accompaniment.name}"
                    f"（volume={ACCOMPANIMENT_VOLUME}）",
                }
            )
        else:
            quality_issues.append(dict(code="BACKGROUND_OMITTED", severity="warning", stage="mux", segment_id=None))
            ctx.emit(
                {
                    "type": "log",
                    "level": "warn",
                    "message": "ffmpeg 不可用，无法混入背景音（02_accompaniment.wav 被忽略）",
                }
            )

    muxed = False
    if ctx.options.output == "wav":
        out_wav = ctx.job_dir / "07_output.wav"
        shutil.copyfile(audio_track, out_wav)
        outputs.audio = "07_output.wav"
        artifacts.append("07_output.wav")
        muxed = True
    elif ctx.options.output == "mp4" and source_videos and has_ffmpeg:
        out_mp4 = review._safe_relative(ctx.job_dir, "07_output.mp4")
        duration = wavutil.wav_duration(audio_track)
        if soft or burn:
            video = review._safe_relative(ctx.job_dir, source_videos[0].name)
            run_ffmpeg_subtitle_mux(video, audio_track, out_mp4, duration, ctx.job_dir / SRT_ZH, cues,
                                    burn=burn, is_canceled=getattr(ctx, "is_canceled", None))
        else:
            run_ffmpeg_mux(source_videos[0], audio_track, out_mp4, duration=duration)
        outputs.video = "07_output.mp4"
        artifacts.append("07_output.mp4")
        muxed = True
    elif ctx.options.output == "m4a" and has_ffmpeg:
        out_m4a = ctx.job_dir / "07_output.m4a"
        run_ffmpeg_m4a(audio_track, out_m4a)
        outputs.audio = "07_output.m4a"
        artifacts.append("07_output.m4a")
        muxed = True
    if not muxed:
        # 无法产出预期格式时必须 warn（不得静默降级）
        if ctx.options.output == "mp4":
            reason = "无源视频" if not source_videos else "ffmpeg 不可用"
        else:
            reason = "ffmpeg 不可用"
        ctx.emit(
            {
                "type": "log",
                "level": "warn",
                "message": (
                    f"{reason}，无法产出 {ctx.options.output} 格式，"
                    "回退输出音频 07_output.wav"
                ),
            }
        )
        out_wav = ctx.job_dir / "07_output.wav"
        shutil.copyfile(audio_track, out_wav)
        outputs.audio = "07_output.wav"
        artifacts.append("07_output.wav")

    review.atomic_json(review._safe_relative(ctx.job_dir, "07_outputs.json"), outputs.model_dump())
    artifacts.append("07_outputs.json")
    report = quality.generate_report(ctx.job_dir, ctx.options, aligned, outputs, quality_issues,
                                     getattr(ctx, "is_canceled", None))
    artifacts.append(quality.REPORT)
    ctx.emit({"type":"log", "level":"info" if report["status"] == "pass" else "warn",
              "message":f"输出结构/信号检查：{report['status']}；不代表语义或听感认证"})
    return StageResult(artifacts=artifacts, summary="混流与字幕导出完成；请检查输出质量状态")


def outputs_from_artifact(job_dir: Path) -> JobOutputs:
    """读取 07_outputs.json 转为契约 JobOutputs（供 job/server 使用）。"""
    p = job_dir / "07_outputs.json"
    if not p.exists():
        return JobOutputs()
    art = MuxOutputsArtifact.model_validate_json(p.read_text(encoding="utf-8"))
    return JobOutputs(
        video=art.video,
        audio=art.audio,
        srt_zh=art.srt_zh,
        srt_bilingual=art.srt_bilingual,
    )
