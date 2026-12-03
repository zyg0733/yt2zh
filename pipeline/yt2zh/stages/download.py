"""阶段 1：download — yt-dlp 下载 / 本地文件导入 + 抽取音轨。

产物：01_source.mp4（视频输入时）、01_source.wav（16kHz 单声道音轨）。
yt-dlp / ffmpeg 调用封装为模块级子进程函数，测试时可 monkeypatch 注入替换。
"""

from __future__ import annotations

import shutil
import subprocess
import time
import json
import math
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Callable, Optional

from yt2zh.errors import JobCanceledError, StageError
from yt2zh.schemas import StageResult
from yt2zh import media_inspection, quality, review, source_presentation
from yt2zh.source_store import FetchedSource, SourceConstraints, SourceStore

AUDIO_SUFFIXES = media_inspection.AUDIO_SUFFIXES
VIDEO_SUFFIXES = media_inspection.VIDEO_SUFFIXES
MEDIA_SUFFIXES = media_inspection.MEDIA_SUFFIXES

# 契约 v2 §3：yt-dlp 过期/被网站拦截的 stderr 特征（小写子串匹配）。
# 命中时错误码为 YTDLP_OUTDATED（UI 显示「更新 yt-dlp」按钮），
# 其余下载错误保持 DOWNLOAD_FAILED。
_YTDLP_OUTDATED_MARKERS = (
    "http error 403",
    "sign in to confirm",  # "Sign in to confirm you're not a bot"
    "not a bot",
    "failed to extract",
    "unable to extract",
    # 收紧为完整短语：裸 "nsig" 容易误判（普通日志里也可能出现该词）
    "nsig extraction",
)


def _is_ytdlp_outdated(stderr: str) -> bool:
    """判断 yt-dlp 失败是否为「过期/被拦」类（extractor/sign/HTTP 403）。"""
    text = stderr.lower()
    return any(marker in text for marker in _YTDLP_OUTDATED_MARKERS)


def _run_cancellable(
    cmd: list[str],
    timeout: float,
    is_canceled: Optional[Callable[[], bool]] = None,
    on_stdout_line: Optional[Callable[[str], None]] = None,
) -> subprocess.CompletedProcess:
    """Popen + 轮询（0.5s）取消标志的子进程执行（审查 P7：取消响应）。

    触发取消：terminate → 等 5s → kill，抛 JobCanceledError（沿用 stage
    循环的协作式取消异常形态）。超时语义与 subprocess.run 一致
    （TimeoutExpired 上抛）。is_canceled 为 None 时退化为普通阻塞等待。
    """
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=on_stdout_line is None
    )
    deadline = time.monotonic() + timeout
    completed = False
    # communicate() drains both pipes while waiting. TimeoutExpired.output is
    # cumulative bytes, including lines already delivered on an earlier poll.
    # Frame only the new suffix and never expose arbitrary tool output as UI.
    consumed = 0
    pending = b""
    discarding_line = False

    def report_output(output, *, final=False):
        nonlocal consumed, pending, discarding_line
        if on_stdout_line is None:
            return
        data = output.encode("utf-8") if isinstance(output, str) else output or b""
        chunk = data[consumed:]
        consumed = len(data)
        for part in chunk.splitlines(keepends=True):
            complete = part.endswith((b"\n", b"\r"))
            if not discarding_line:
                if len(pending) + len(part) > 64 * 1024:
                    pending = b""
                    discarding_line = True
                else:
                    pending += part
            if complete:
                if not discarding_line:
                    on_stdout_line(pending.decode("utf-8", errors="replace").rstrip("\r\n"))
                pending = b""
                discarding_line = False
        if final and pending and not discarding_line:
            on_stdout_line(pending.decode("utf-8", errors="replace"))
            pending = b""

    try:
        while True:
            if is_canceled is not None and is_canceled():
                raise JobCanceledError()
            try:
                out, err = proc.communicate(timeout=0.5)
                completed = True
                report_output(out, final=True)
                decode = lambda value: value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
                return subprocess.CompletedProcess(cmd, proc.returncode, decode(out), decode(err))
            except subprocess.TimeoutExpired as exc:
                report_output(exc.output)
                if time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(cmd, timeout)
    finally:
        # A cancellation predicate may also fail (for example, low disk
        # space). Reap the child for every exit, not just a True predicate.
        if not completed:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            for name in ("stdout", "stderr"):
                stream = getattr(proc, name, None)
                if hasattr(stream, "close"):
                    stream.close()


def run_yt_dlp(
    args: list[str], is_canceled: Optional[Callable[[], bool]] = None,
    on_progress: Optional[Callable[[dict], None]] = None,
) -> None:
    """yt-dlp 子进程封装（应用内自更新/cookie/player_client 回退由真机配置注入）。"""
    exe = shutil.which("yt-dlp")
    if exe is None:
        raise StageError(
            "DOWNLOAD_FAILED", "未找到 yt-dlp，请先安装（brew install yt-dlp）", "download"
        )
    # Do not execute user yt-dlp configuration/plugins or remote JS components.
    # yt-dlp-ejs and Deno are supplied with the locked distribution.
    progress_args = []
    if on_progress is not None:
        # The locked yt-dlp supports JSON object traversal. Keep URLs, paths,
        # titles, cookies and arbitrary extractor fields out of these frames.
        progress_args = ["--newline", "--progress", "--progress-delta", "0.5",
                         "--progress-template", "download:YT2ZH_DOWNLOAD:%(progress.{status,downloaded_bytes,total_bytes,speed,eta})j\t%(info.{vcodec,acodec})j",
                         "--progress-template", "postprocess:YT2ZH_POSTPROCESS:%(progress.{status,postprocessor})j"]
    proc = _run_cancellable([exe, "--ignore-config", "--no-plugin-dirs", "--no-remote-components", *progress_args, *args], timeout=3600, is_canceled=is_canceled,
                            on_stdout_line=(lambda line: _report_ytdlp_progress(line, on_progress)) if on_progress is not None else None)
    if proc.returncode != 0:
        stderr = proc.stderr.strip()[:500]
        if _is_ytdlp_outdated(proc.stderr):
            raise StageError(
                "YTDLP_OUTDATED",
                f"yt-dlp 可能已过期或被网站拦截，请更新 yt-dlp 后重试"
                f"（code={proc.returncode}）：{stderr}",
                "download",
            )
        raise StageError(
            "DOWNLOAD_FAILED",
            f"yt-dlp 失败（code={proc.returncode}）：{stderr}",
            "download",
        )


def _progress(emit, message: str, done: int = 0, total: int = 0) -> None:
    # Units describe this sub-operation only; total=0 explicitly means unknown.
    emit({"type": "progress", "stage": "download", "done": done, "total": total, "message": message})


def _format_bytes(value: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{value:.0f} B"
        value /= 1024


def _report_ytdlp_progress(line: str, emit: Callable[[dict], None]) -> None:
    """Decode only our bounded machine frames, never free-form website logs."""
    if len(line) > 64 * 1024:
        return
    if line.startswith("YT2ZH_POSTPROCESS:"):
        try:
            payload = json.loads(line.removeprefix("YT2ZH_POSTPROCESS:"))
        except (ValueError, TypeError):
            return
        if not isinstance(payload, dict) or payload.get("status") not in ("started", "processing", "finished"):
            return
        name = payload.get("postprocessor")
        message = "正在合并视频与音频轨" if name == "Merger" else "正在整理下载后的媒体"
        _progress(emit, message)
        return
    if not line.startswith("YT2ZH_DOWNLOAD:"):
        return
    try:
        raw, info = line.removeprefix("YT2ZH_DOWNLOAD:").split("\t", 1)
        payload, info = json.loads(raw), json.loads(info)
    except (ValueError, TypeError):
        return
    if not isinstance(payload, dict) or not isinstance(info, dict) or payload.get("status") not in ("downloading", "finished"):
        return
    done = payload.get("downloaded_bytes")
    if type(done) is not int or not 0 <= done <= 2**63 - 1:
        return
    video, audio = info.get("vcodec"), info.get("acodec")
    track = "视频轨" if isinstance(video, str) and video not in {"none", "NA", ""} and audio == "none" else "音频轨" if video == "none" and isinstance(audio, str) and audio not in {"none", "NA", ""} else "媒体轨"
    if payload["status"] == "finished":
        _progress(emit, f"当前{track}传输完成（{_format_bytes(done)}），正在准备后续处理")
        return
    exact_total = payload.get("total_bytes")
    total = exact_total if type(exact_total) is int and 0 < exact_total <= 2**63 - 1 and exact_total >= done else 0
    message = f"正在下载当前{track}：{_format_bytes(done)}"
    message += f" / {_format_bytes(total)}" if total else "（总大小未知）"
    speed, eta = payload.get("speed"), payload.get("eta")
    if type(speed) in {int, float} and 0 < speed <= 2**63 - 1 and math.isfinite(speed):
        message += f" · {_format_bytes(speed)}/s"
    if type(eta) in {int, float} and 0 <= eta <= 365 * 24 * 3600 and math.isfinite(eta):
        seconds = math.ceil(eta)
        message += f" · 当前轨预计剩余 {seconds // 60}:{seconds % 60:02d}"
    _progress(emit, message, done, total)


def run_ffmpeg(
    args: list[str], is_canceled: Optional[Callable[[], bool]] = None
) -> None:
    """ffmpeg 子进程封装（可注入替换以便测试）。"""
    exe = shutil.which("ffmpeg")
    if exe is None:
        raise StageError(
            "DOWNLOAD_FAILED", "未找到 ffmpeg，请先安装（brew install ffmpeg）", "download"
        )
    try:
        proc = _run_cancellable(
            [exe, "-hide_banner", "-nostdin", "-loglevel", "error", *args],
            timeout=1800,
            is_canceled=is_canceled,
        )
    except subprocess.TimeoutExpired:
        raise StageError("DOWNLOAD_FAILED", "媒体音轨转换超时，请检查文件或重试", "download") from None
    except OSError:
        raise StageError("DOWNLOAD_FAILED", "无法启动或读取媒体转换工具", "download") from None
    if proc.returncode != 0:
        raise StageError(
            "DOWNLOAD_FAILED",
            f"ffmpeg 无法处理媒体（code={proc.returncode}）",
            "download",
        )


def _is_url(source: str) -> bool:
    return source.startswith("http://") or source.startswith("https://")


def _local_input(path: Path) -> list[str]:
    return ["-protocol_whitelist", "file", "-format_whitelist", media_inspection.LOCAL_FORMATS, "-i", str(path)]


def _copy_local_file(source: Path, target: Path) -> None:
    try:
        shutil.copyfile(source, target)
    except OSError:
        raise StageError("DOWNLOAD_FAILED", "无法复制媒体输入，请检查读取权限和磁盘空间", "download") from None


def _extract_audio(ctx, video: Path, wav_out: Path) -> None:
    ctx.emit({"type": "log", "level": "info", "message": f"抽取音轨：{video.name}"})
    run_ffmpeg(
        ["-y", *_local_input(video), "-vn", "-ac", "1", "-ar", "16000", str(wav_out)],
        is_canceled=ctx.is_canceled,
    )


def _pick_downloaded(job_dir: Path) -> Path | None:
    """在 yt-dlp 产物中挑出最终媒体文件。

    排除 .wav（抽取后的音轨）与 yt-dlp 中间文件（.part/.ytdl/.fXXX 分段等）：
    要求文件名恰为 01_source.<media后缀>。
    """
    candidates = sorted(
        p
        for p in job_dir.glob("01_source.*")
        if p.stem == "01_source" and p.suffix.lower() in MEDIA_SUFFIXES - {".wav"}
    )
    return candidates[0] if candidates else None


def _fetch_shared_source(staging, url, constraints, is_canceled, on_progress=None):
    selector = constraints.format_selector
    if constraints.max_height is not None:
        # Apply the cap to each alternative/track, not only the last branch.
        selector = "/".join("+".join(part + f"[height<=?{constraints.max_height}]" for part in alternative.split("+")) for alternative in selector.split("/"))
    if constraints.audio_language is not None:
        selector = "/".join("+".join(part + f"[language={constraints.audio_language}]" if part.startswith("ba") else part for part in alternative.split("+")) for alternative in selector.split("/"))
    # Capture the short presentation fields in the same extraction. A full
    # info.json can include megabytes of subtitle formats and signed URLs.
    info_path = staging / "source-display.json"
    fields = "%(.{id,title,duration,format_id,ext,vcodec,acodec,width,height,language,thumbnail})j"
    run_yt_dlp(["-f", selector, "--no-playlist", "--no-continue", "--no-simulate",
                "--print-to-file", "before_dl:" + fields, str(info_path),
                "--retries", "3", "-o", str(staging / "01_source.%(ext)s"), url],
               is_canceled=is_canceled, on_progress=on_progress)
    path = _pick_downloaded(staging)
    if path is None:
        raise StageError("DOWNLOAD_FAILED", "yt-dlp 未产出完整媒体文件", "download")
    info = source_presentation.read_download_fields(staging)
    metadata = {}
    for key in ("id", "format_id", "ext", "vcodec", "acodec", "language"):
        if text := source_presentation.clean_title(info.get(key)):
            metadata[key] = text
    for key in ("width", "height"):
        value = info.get(key)
        if type(value) is int and 0 < value <= 65536:
            metadata[key] = value
    cover = source_presentation.youtube_cover(url, info, is_canceled)
    if cover is None:
        cover = source_presentation.video_frame(path, info.get("duration"))
    metadata.update(source_presentation.make_record(info.get("title"), info.get("duration"), cover))
    try:
        tool_version = version("yt-dlp")
    except PackageNotFoundError:
        tool_version = "unknown"
    return FetchedSource(path, metadata, tool_version)


def _validate_shared_source(path, constraints, is_canceled):
    return SourceStore._default_validator(path, constraints, is_canceled)


def _normalize_local_wav(
    src: Path, wav_out: Path, is_canceled: Optional[Callable[[], bool]] = None
) -> None:
    """本地 .wav 归一化为 16kHz 单声道 16-bit PCM。

    有 ffmpeg 时走 ffmpeg；无 ffmpeg 时用 stdlib wave 校验格式，
    不符（如 44.1k/立体声/24bit）则报清晰错误，避免下游静默炸掉。
    """
    import shutil as _shutil
    import wave

    if _shutil.which("ffmpeg"):
        run_ffmpeg(
            ["-y", *_local_input(src), "-ac", "1", "-ar", "16000", str(wav_out)],
            is_canceled=is_canceled,
        )
        return
    try:
        with wave.open(str(src), "rb") as wf:
            ok = (
                wf.getframerate() == 16000
                and wf.getnchannels() == 1
                and wf.getsampwidth() == 2
            )
            detail = (
                f"{wf.getframerate()}Hz/{wf.getnchannels()}声道/"
                f"{wf.getsampwidth() * 8}bit"
            )
    except (OSError, wave.Error, EOFError):
        raise StageError(
            "DOWNLOAD_FAILED", "本地 WAV 无法解析，请检查文件是否损坏", "download"
        ) from None
    if not ok:
        raise StageError(
            "DOWNLOAD_FAILED",
            f"本地 wav 格式不符（{detail}），需要 16000Hz/单声道/16bit；"
            "安装 ffmpeg 后可自动归一化（brew install ffmpeg）",
            "download",
        )
    _copy_local_file(src, wav_out)


def run(ctx, source: str) -> StageResult:
    """source 为 YouTube URL 或本地音视频文件路径。"""
    job_dir = ctx.job_dir
    wav_out = job_dir / "01_source.wav"
    artifacts: list[str] = []

    if _is_url(source):
        store = SourceStore()
        def cancel_or_space():
            if ctx.is_canceled():
                return True
            if shutil.disk_usage(store.root).free < 8 * 1024 * 1024:
                raise StageError("MEDIA_DISK_INSUFFICIENT", "下载暂存空间不足，已停止下载", "download")
            return False
        def fetch(staging, url, constraints, is_canceled):
            return _fetch_shared_source(staging, url, constraints, is_canceled, on_progress=ctx.emit)
        asset = store.acquire(source, fetcher=fetch, validator=_validate_shared_source,
                              refresh=ctx.options.refresh_source, is_canceled=cancel_or_space,
                              on_progress=lambda message: _progress(ctx.emit, message))
        video = job_dir / ("01_source" + asset.path.suffix)
        reference_id = "job:" + str(job_dir.resolve())
        _progress(ctx.emit, "正在将已校验缓存复制到当前任务")
        store.materialize(asset, video.absolute(), reference_id=reference_id, owner_path=job_dir.absolute(), is_canceled=ctx.is_canceled)
        provenance = {"schema_version": 1, "content_hash": asset.content_hash, "request_key": asset.request_key, "source_store": str(store.root), "reference_id": reference_id, "cache_hit": asset.cache_hit, "manifest": asset.manifest}
        temporary = job_dir / ".01_source_store.json.tmp"
        temporary.write_text(json.dumps(provenance, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(job_dir / "01_source_store.json")
        artifacts.append("01_source_store.json")
        ctx.emit({"type": "log", "level": "info", "message": "使用已校验本地素材" if asset.cache_hit else "完整素材已保存，后续任务可本地复用"})
        artifacts.append(video.name)
        presentation = source_presentation.manifest_record(asset.manifest, source)
        if "cover_jpeg" not in presentation:
            presentation.update(source_presentation.make_record(None, None, source_presentation.video_frame(video, asset.manifest["media"].get("duration_seconds"))))
        _progress(ctx.emit, "正在从本地素材抽取转写音轨")
        _extract_audio(ctx, video, wav_out)
    else:
        _progress(ctx.emit, "正在检查本地媒体与可用空间")
        try:
            p = media_inspection.resolve_source(source)
            source_stamp = media_inspection._signature(p)
            report = media_inspection.inspect_local_media(str(p), ctx.options.output, job_dir, ctx.is_canceled)
            media_inspection.require_disk_space(report)
        except StageError as exc:
            if exc.code == "MEDIA_INVALID_SOURCE":
                raise StageError("DOWNLOAD_FAILED", exc.message, "download") from None
            raise
        except OSError:
            raise StageError("MEDIA_INPUT_CHANGED", "媒体在检查期间发生变化，请重新导入", "download") from None
        # Metadata is read again at execution; the UI preview is not trusted.
        ctx.options.output = report["effective_output"]
        suffix = p.suffix.lower()
        presentation = source_presentation.make_record(p.name, report.get("duration_seconds"))
        if report["has_video"]:
            _progress(ctx.emit, "正在复制本地视频")
            video = job_dir / f"01_source{suffix if suffix in VIDEO_SUFFIXES else '.mp4'}"
            _copy_local_file(p, video)
            artifacts.append(video.name)
            presentation.update(source_presentation.make_record(None, None, source_presentation.video_frame(video, report.get("duration_seconds"))))
            _progress(ctx.emit, "正在从本地素材抽取转写音轨")
            _extract_audio(ctx, video, wav_out)
        elif suffix == ".wav":
            _progress(ctx.emit, "正在准备本地转写音轨")
            _normalize_local_wav(p, wav_out, is_canceled=ctx.is_canceled)
        else:
            _progress(ctx.emit, "正在转换本地转写音轨")
            run_ffmpeg(
                ["-y", *_local_input(p), "-ac", "1", "-ar", "16000", str(wav_out)],
                is_canceled=ctx.is_canceled,
            )
        try:
            unchanged = media_inspection._signature(p) == source_stamp
        except OSError:
            unchanged = False
        if not unchanged:
            raise StageError("MEDIA_INPUT_CHANGED", "媒体在导入期间发生变化，请重新导入", "download")
        ctx.emit({"type": "log", "level": "info", "message": f"导入本地文件：{p.name}"})

    if not wav_out.exists():
        raise StageError("DOWNLOAD_FAILED", "未能产出 01_source.wav", "download")
    _progress(ctx.emit, "正在检查转写音轨是否完整且包含声音")
    try:
        signal_info = quality.audio_stats(wav_out, ctx.is_canceled)
    except JobCanceledError:
        raise
    except Exception:
        raise StageError("DOWNLOAD_FAILED", "输入音轨无法解码、为空或已截断", "download") from None
    if signal_info["peak"] == 0:
        raise StageError("MEDIA_SILENT_AUDIO", "输入音轨完全静音，无法进行转写", "download")
    if ctx.is_canceled():
        raise JobCanceledError()
    if presentation:
        try:
            review.atomic_json(job_dir / source_presentation.RECORD, presentation)
        except (OSError, review.ReviewError):
            pass  # Decorative metadata must never turn a successful import into a failed job.
    artifacts.append("01_source.wav")
    return StageResult(artifacts=artifacts, summary=f"音轨就绪：{wav_out.name}")
