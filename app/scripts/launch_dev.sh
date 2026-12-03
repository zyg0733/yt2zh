#!/usr/bin/env bash
# Direct exec preserves developer environment (unlike assigning env to a prior build then `open`).
set -euo pipefail
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP="${YT2ZH_DEV_APP:-$APP_DIR/build/Build/Products/Debug/yt2zh.app}"
export YT2ZH_PYTHON="${YT2ZH_PYTHON:-$APP_DIR/.dev-venv/bin/python3}"
export YT2ZH_PYTHONPATH="${YT2ZH_PYTHONPATH:-$APP_DIR/../pipeline}"
[[ -x "$YT2ZH_PYTHON" ]] || { echo "Explicit dev Python missing: run setup_dev.sh" >&2;exit 2; }
[[ -x "$APP/Contents/MacOS/yt2zh" ]] || { echo "Build the Debug application first." >&2;exit 2; }
exec "$APP/Contents/MacOS/yt2zh" "$@"
