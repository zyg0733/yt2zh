#!/usr/bin/env bash
# Build the complete Mac app from a source checkout using its reviewed locks.
set -euo pipefail

usage() {
    echo '用法：BUILD_PYTHON=python3.13 bash app/scripts/build_local.sh'
    echo '在 Apple Silicon Mac 上构建供本机使用的 Release App。首次构建需要联网下载锁定的运行时依赖。'
}

if [[ "$#" == 1 && ( "$1" == --help || "$1" == -h ) ]]; then
    usage
    exit 0
fi
if [[ "$#" != 0 ]]; then usage >&2; exit 2; fi

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
if [[ "$(uname -s)" != Darwin || "$(uname -m)" != arm64 ]]; then
    echo '需要 Apple Silicon Mac，请用原生 arm64 终端运行。' >&2
    exit 2
fi
if ! xcodebuild -version >/dev/null; then
    echo '请安装并首次打开完整版 Xcode，在 Settings → Locations 选择 Command Line Tools。' >&2
    exit 2
fi
if ! command -v xcodegen >/dev/null; then
    echo '缺少 XcodeGen，请安装后重试（Homebrew 用户可执行 brew install xcodegen）。' >&2
    exit 2
fi
PY="${BUILD_PYTHON:-python3}"
if ! "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    echo '请用 BUILD_PYTHON 指定 Python 3.11 或更新版本的解释器。' >&2
    exit 2
fi
BUILD_PYTHON="$("$PY" -c 'import sys; print(sys.executable)')"
if ! "$BUILD_PYTHON" -B "$ROOT/tools/runtime_supply.py" --help >/dev/null; then
    echo '构建用 Python 需要 packaging 或带 vendored packaging 的 pip。' >&2
    exit 2
fi
export BUILD_PYTHON
bash "$ROOT/tools/build_native_candidate.sh" \
    "$ROOT/runtime/runtime.lock.json" "$ROOT/runtime/alignment.runtime.lock.json" build
printf '可以打开本机构建的 App：%s\n' "$ROOT/app/build/Build/Products/Release/yt2zh.app"
