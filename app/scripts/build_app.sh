#!/usr/bin/env bash
# Debug is source-only. Release fails closed without a verified runtime tree.
set -euo pipefail
SCRIPT="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
cd "$(dirname "$0")/.."
[[ "$(uname -s)" == Darwin ]] || { echo "NOT_RUN: Xcode build requires macOS" >&2; exit 2; }
CONFIG="${CONFIG:-Debug}"
[[ "$CONFIG" == Debug || "$CONFIG" == Release ]] || { echo "Invalid CONFIG" >&2; exit 2; }
for command in xcodegen xcodebuild; do command -v "$command" >/dev/null || { echo "Missing $command" >&2;exit 2; }; done
ROOT="$(cd .. && pwd)"
PY="${BUILD_PYTHON:-python3}"
if [[ -z "${YT2ZH_COMPILER_CACHE_LEASE:-}" ]]; then
    exec "$PY" -B "$ROOT/tools/compiler_cache_retention.py" --root "$ROOT" run-native \
        --owner "$ROOT/app/build" --derived-data "$ROOT/app/build" -- bash "$SCRIPT" "$@"
fi
"$PY" -B "$ROOT/tools/compiler_cache_retention.py" --root "$ROOT" verify-native-lease \
    --derived-data "$ROOT/app/build" >/dev/null
if [[ "$CONFIG" == Release ]]; then
    "${BUILD_PYTHON:-python3}" ../tools/runtime_bundle.py check yt2zh/Resources/python-runtime --native --source ../pipeline/yt2zh
    "${BUILD_PYTHON:-python3}" ../tools/alignment_runtime_supply.py check yt2zh/Resources/alignment-runtime --native --source ../pipeline/yt2zh
fi
xcodegen generate --spec project.yml
xcodebuild -project yt2zh.xcodeproj -scheme yt2zh -configuration "$CONFIG" \
    -derivedDataPath build ARCHS=arm64 ONLY_ACTIVE_ARCH=NO "CODE_SIGNING_ALLOWED=${CODE_SIGNING_ALLOWED:-NO}" build
APP="build/Build/Products/$CONFIG/yt2zh.app"
if [[ "$CONFIG" == Release ]]; then
    "${BUILD_PYTHON:-python3}" ../tools/runtime_bundle.py check "$APP/Contents/Resources/python-runtime" --native --source ../pipeline/yt2zh
    "${BUILD_PYTHON:-python3}" ../tools/alignment_runtime_supply.py check "$APP/Contents/Resources/alignment-runtime" --native --source ../pipeline/yt2zh
fi
echo "Built $APP. Signing/notarization are separate NOT_RUN gates."
