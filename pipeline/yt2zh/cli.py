"""yt2zh CLI：独立命令行入口，也是 sidecar 启动入口。

用法：
  python -m yt2zh.cli run <url_or_file> [--mock] [--out DIR] [--separate]
  python -m yt2zh.cli serve [--port 0]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from yt2zh import __version__
from yt2zh.schemas import GGUF_QUANTIZATIONS
from yt2zh.backends.factory import build_backends as default_backends

def is_mock_enabled(options):
    return bool(options.mock or options.backend_mode == "mock" or os.environ.get("YT2ZH_MOCK") == "1")


def _prepend_subprocess_paths(environ=None) -> list[str]:
    """把已知引擎目录前置到 PATH（去重、仅存在的目录），返回最终 PATH 列表。

    动机（审查 B1）：DMG 双击/launchd 启动的 GUI 进程拿到的是极简 PATH
    （/usr/bin:/bin 之类），download/mux/engine 全靠 shutil.which 探测
    yt-dlp/ffmpeg，PATH 缺失会导致首个任务必失败、managed 判定失效、
    自愈更新通道同步死亡。这里覆盖四类位置：

    - ``sys.prefix/bin``：随包/venv 内安装的 yt-dlp（pip 托管更新目标）；
    - ``~/.yt2zh/bin``：App 托管下载的 standalone yt-dlp（engine.py
      MANAGED_BIN_DIR，公证 bundle 之外的自更新通道）；
    - ``/opt/homebrew/bin``、``/usr/local/bin``：Homebrew 装的 ffmpeg/yt-dlp。
    """
    env = os.environ if environ is None else environ
    from yt2zh.release_mode import is_bundled, bundled_path
    if is_bundled(env):
        merged = bundled_path()
        env["PATH"] = os.pathsep.join(merged)
        return merged
    candidates = [
        str(Path(sys.prefix) / "bin"),
        str(Path.home() / ".yt2zh" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    current = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    extra = [d for d in candidates if os.path.isdir(d) and d not in current]
    merged = extra + current
    env["PATH"] = os.pathsep.join(merged)
    return merged


def _print_event(event: dict) -> None:
    t = event.get("type")
    if t == "stage":
        print(f"[stage] {event['stage']}: {event['status']}", flush=True)
    elif t == "progress":
        print(
            f"[progress] {event['stage']} {event['done']}/{event['total']} "
            f"{event.get('message') or ''}",
            flush=True,
        )
    elif t == "log":
        print(f"[{event['level']}] {event['message']}", flush=True)
    elif t == "job":
        print(f"[job] state={event['state']} outputs={event.get('outputs')}", flush=True)


def _resolve_backend(cli_value: str | None) -> str:
    """Use the configured role bindings. A simulation must be explicit."""
    value = cli_value or os.environ.get("YT2ZH_BACKEND") or "omlx"
    if value not in ("omlx", "embedded", "mock"):
        raise ValueError("未知执行后端；不会回退演示数据")
    return value


def cmd_run(args: argparse.Namespace) -> int:
    from yt2zh.cli_commands import dispatch
    args.command = "run"
    return dispatch(args)


def cmd_serve(args: argparse.Namespace) -> int:
    from yt2zh.server import serve
    serve(host="127.0.0.1", port=args.port, jobs_root=Path(args.out).expanduser())
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="yt2zh", description="YouTube → 中文配音")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="跑完整 pipeline")
    run.add_argument("source", help="YouTube URL、本地音视频或待翻译的 SRT 文件")
    run.add_argument("--mock", action="store_true", help="使用 mock 后端（无模型）")
    run.add_argument(
        "--backend",
        choices=["omlx", "mock"],
        default=None,
        help=(
            "新任务默认使用 App 内置模型完成识别、主译、时长改写和配音。omlx 是按角色配置执行的历史参数值；"
            "mock=显式假数据演示。"
            "默认读环境变量 YT2ZH_BACKEND；各角色可独立选择 native 或 external；演示须显式 --mock"
        ),
    )
    run.add_argument("--out", default=str(Path.home() / ".yt2zh" / "jobs"), help="与App共用的任务根目录")
    run.add_argument("--separate", action="store_true", help="开启人声分离")
    run.add_argument(
        "--quality", choices=["default", "high"], default="default", help="质量档"
    )
    run.add_argument(
        "--output", choices=["mp4", "m4a", "wav", "srt"], help="输出格式；SRT 仅生成字幕"
    )
    run.add_argument("--subtitle-input", dest="subtitle_input_path", help="为视频或音频导入已有 SRT，沿用字幕时间")
    subtitle_mode = run.add_mutually_exclusive_group()
    subtitle_mode.add_argument("--embed-subtitles", action="store_true", help="MP4 内嵌中文（默认）及原文与中文双语字幕轨")
    subtitle_mode.add_argument("--burn-subtitles", action="store_true", help="将中文字幕烧录到 MP4 画面")
    run.add_argument("--max-chars", type=int, default=20, help="字幕单行最大字数")
    run.add_argument("--asr-max-chars", type=int, default=160,
                     help="原文分段字符目标，含空格与标点，非词数（默认160；完整句可至3倍目标，极长句按词切分）")
    run.add_argument("--translation-max-chars", type=int, default=20, help="翻译分段长度")
    run.add_argument("--source-language", help="ASR源语言；方言须支持此字段")
    run.add_argument("--asr-prompt", help="ASR术语提示；方言须支持此字段")
    run.add_argument("--no-clone", action="store_true", help="使用显式配置的普通音色")
    run.add_argument("--refresh-source", action="store_true", help="显式重新获取网络源；现有引用保持")
    run.add_argument("--review-before-tts", action="store_true", help="主译完成后等待明确校对确认，再生成配音")
    run.add_argument("--review-before-translate", action="store_true", help="识别或导入原文后等待校订及明确确认，再开始翻译")
    run.add_argument("--forced-alignment", choices=["dubbed", "source_and_dubbed"], help="使用App自带本机MLX服务对齐实际正文与音频")
    run.add_argument("--alignment-model-path", help="已下载ForcedAligner绝对目录；省略时查找已知本地模型目录")
    run.add_argument("--alignment-source-language", help="仅供源音对齐的语言（例如en），不改变ASR请求或已有转写缓存")
    run.add_argument("--alignment-resolution", choices=["strict_words", "word_groups", "word_or_phrase"], help="独立词/相邻词组/允许标记短语定位；新建本机对齐默认允许短语并报告警告")
    run.add_argument("--asr-model", help="oMLX ASR 模型 ID（新任务默认 Qwen3-ASR-1.7B-8bit）")
    run.add_argument("--asr-execution", choices=["native", "external"], help="转写执行位置；无配置新任务默认native，显式--asr-model/--omlx-base-url选择external")
    run.add_argument("--tts-execution", choices=["native", "external"], help="配音执行位置；无配置新任务默认native，显式--tts-model/--omlx-base-url选择external")
    run.add_argument("--native-asr-model-path", help="已下载Qwen3-ASR目录；不下载或转换权重")
    run.add_argument("--native-tts-model-path", help="已下载Qwen3-TTS Base含完整speech_tokenizer的目录")
    run.add_argument("--omlx-base-url", help="音频服务地址；默认读 OMLX_BASE_URL 或 localhost:8000/v1")
    for role, title in (("translate", "主译"), ("rewrite", "时长改写")):
        run.add_argument(f"--{role}-execution", choices=["native", "external"], help=f"{title}默认使用 App 内置 MLX，已有外部模型或地址可显式选择 external")
        run.add_argument(f"--native-{role}-model-path", help=f"已下载的{title} Index safetensors 模型目录")
    run.add_argument("--lmstudio-base-url", help="文本服务地址；默认读 LMSTUDIO_BASE_URL 或 localhost:1234/v1")
    run.add_argument("--translate-model", help="主翻译模型实际 ID（本机默认 index-translate-9b）")
    run.add_argument("--tts-model", help="oMLX TTS 模型实际 ID（默认 Qwen3-TTS-12Hz-1.7B-Base-8bit）")
    run.add_argument("--rewrite-model", help="时长翻译模型实际 ID（本机默认 index-homura-9b；空字符串明确禁用时长改写）")
    run.add_argument("--translate-quantization", type=str.upper, choices=sorted(GGUF_QUANTIZATIONS), help="外部 LM Studio 主译的 GGUF 量化提示，用于估算内存")
    run.add_argument("--rewrite-quantization", type=str.upper, choices=sorted(GGUF_QUANTIZATIONS), help="外部 LM Studio 时长改写的 GGUF 量化提示，用于估算内存")
    run.add_argument("--voice-ref-path", help="克隆参考 WAV 路径；未指定时从任务音轨提取")
    run.add_argument("--voice-ref-text", help="参考 WAV 对应的原语言文本；缺失时转写最终短片段")
    run.add_argument("--voice-ref-start-frame", type=int, help="参考选区开始帧（含），与结束帧同时提供")
    run.add_argument("--voice-ref-end-frame", type=int, help="参考选区结束帧（不含），检查时限制最多8秒")
    run.add_argument("--voice-ref-token", help="reference inspect 返回的 selection.token，合成前校验文件未变")
    run.add_argument(
        "--job-id",
        default=None,
        help="恢复已有任务（<out>/<job-id>/job.json），配合 --rerun-from 使用",
    )
    run.add_argument(
        "--rerun-from",
        default=None,
        choices=[
            "download",
            "separate",
            "transcribe",
            "translate",
            "synthesize",
            "align",
            "mux",
        ],
        help="从指定阶段重跑（断点续跑/产物编辑后）",
    )
    run.add_argument("--config", help="显式v2任务配置JSON，含独立四角色services")
    run.add_argument("--retry-unknown", action="store_true", help="显式重新执行结果未知请求，可能重复计费")
    run.set_defaults(func=cmd_run)

    srv = sub.add_parser("serve", help="启动 FastAPI sidecar")
    srv.add_argument("--port", type=int, default=0, help="0 = 系统分配动态端口")
    srv.add_argument("--out", default=str(Path.home() / ".yt2zh" / "jobs"))
    srv.set_defaults(func=cmd_serve)
    from yt2zh.cli_commands import add_commands
    add_commands(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    # run/serve 两个入口都依赖子进程（yt-dlp/ffmpeg）：在任何参数解析前
    # 先补齐 PATH（GUI 双击启动时 PATH 极简，见 _prepend_subprocess_paths）
    _prepend_subprocess_paths()
    args = build_parser().parse_args(argv)
    from yt2zh.cli_commands import dispatch
    return dispatch(args)


if __name__ == "__main__":
    sys.exit(main())
