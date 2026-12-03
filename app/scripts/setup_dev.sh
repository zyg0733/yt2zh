#!/usr/bin/env bash
# Explicit developer environment. Never writes a venv into App Resources.
set -euo pipefail
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
[[ "$(uname -s)" == Darwin ]] || { echo "NOT_RUN: macOS development setup" >&2; exit 2; }
EXTRAS="server,dev"
if [[ "${1:-}" == --embedded ]]; then EXTRAS="server,dev,asr,translate,tts,separate"; shift; fi
[[ "$#" == 0 ]] || { echo "Unsupported argument; this script never downloads model weights." >&2; exit 2; }
command -v uv >/dev/null || { echo "Install uv explicitly, then rerun." >&2; exit 2; }
# Running this setup script is the explicit request to create/install dev dependencies.
uv venv --python "${YT2ZH_DEV_PYTHON_VERSION:-3.12}" "$APP_DIR/.dev-venv"
uv pip install --python "$APP_DIR/.dev-venv/bin/python3" "$APP_DIR/../pipeline[$EXTRAS]"
echo "Developer environment only; not portable, signed or release-ready."
echo "Run app/scripts/launch_dev.sh after an unsigned Debug build."
echo "ffmpeg/ffprobe/yt-dlp/deno and XcodeGen must be installed separately; no brew upgrade is run."
