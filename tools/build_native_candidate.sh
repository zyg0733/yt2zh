#!/usr/bin/env bash
# Explicit DEVELOPER build. Requires a reviewed hash lock; never resolves latest
# versions while building, never downloads models, never auto-publishes a release.
set -euo pipefail
if [[ "$#" -lt 1 || "$#" -gt 3 ]]; then
    echo 'Usage: build_native_candidate.sh reviewed-runtime.lock.json [alignment-runtime.lock.json] [build|ui|all]' >&2
    exit 2
fi
NATIVE_MODE="${3:-build}"
case "$NATIVE_MODE" in
    build|ui|all) ;;
    *) echo 'Invalid native mode: choose build, ui or all' >&2; exit 2 ;;
esac
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[[ "$(uname -s)" == Darwin && "$(uname -m)" == arm64 ]] || { echo 'NOT_RUN: native developer executor required'; exit 2; }
LOCK="$1"
[[ -f "$LOCK" ]] || { echo 'FAIL: reviewed supply lock missing'; exit 1; }
ALIGNMENT_LOCK="${2:-$ROOT/runtime/alignment.runtime.lock.json}"
[[ -f "$ALIGNMENT_LOCK" ]] || { echo 'FAIL: reviewed alignment supply lock missing'; exit 1; }
PY="${BUILD_PYTHON:-python3}"
OUT="${YT2ZH_BUILD_ROOT:-$ROOT/build/native}"
if ! OUT="$("$PY" -B - "$ROOT" "$OUT" <<'PY'
from pathlib import Path
import sys

try:
    root=Path(sys.argv[1]).resolve(strict=True)
    output=Path(sys.argv[2]).resolve(strict=False)
except (OSError,RuntimeError,ValueError) as exc:
    print('NOT_RUN: cannot resolve native output path: '+str(exc),file=sys.stderr)
    raise SystemExit(2)
output_roots=[root/name for name in ('tests_evidence','app/tests_evidence','build/native','native_evidence')]
if not any(output.is_relative_to(parent) for parent in output_roots):
    print('NOT_RUN: resolved native output must be within tests_evidence, app/tests_evidence, build/native or native_evidence under the project root',file=sys.stderr)
    raise SystemExit(2)
print(output)
PY
)"; then
    exit 2
fi
SCRIPT="$ROOT/tools/build_native_candidate.sh"
if [[ -z "${YT2ZH_COMPILER_CACHE_LEASE:-}" ]]; then
    exec "$PY" -B "$ROOT/tools/compiler_cache_retention.py" --root "$ROOT" run-native \
        --owner "$OUT" --derived-data "$OUT/development-evidence/DerivedData" \
        --derived-data "$ROOT/app/build" -- bash "$SCRIPT" "$@"
fi
"$PY" -B "$ROOT/tools/compiler_cache_retention.py" --root "$ROOT" verify-native-lease \
    --derived-data "$OUT/development-evidence/DerivedData" --derived-data "$ROOT/app/build" >/dev/null
if ! "$PY" -B "$ROOT/tools/build_retention.py" --check-limits --reserve-native-group; then
    echo 'NOT_RUN: build retention check failed; review retained outputs before building' >&2
    exit 2
fi
mkdir -p "$OUT"
[[ ! -e "$OUT/runtime" ]] || { echo 'FAIL: prior build output exists; use a new build root'; exit 1; }
[[ ! -e "$OUT/alignment-runtime" ]] || { echo 'FAIL: prior alignment build output exists; use a new build root'; exit 1; }
"$PY" "$ROOT/tools/runtime_supply.py" fetch --lock "$LOCK" --cache "$OUT/cache" --allow-network
"$PY" "$ROOT/tools/runtime_supply.py" build --lock "$LOCK" --cache "$OUT/cache" --output "$OUT/runtime"
"$PY" "$ROOT/tools/alignment_runtime_supply.py" fetch --lock "$ALIGNMENT_LOCK" --cache "$OUT/alignment-cache" --allow-network
"$PY" "$ROOT/tools/alignment_runtime_supply.py" build --lock "$ALIGNMENT_LOCK" --cache "$OUT/alignment-cache" --output "$OUT/alignment-runtime"
"$PY" "$ROOT/tools/stage_runtime.py" "$OUT/runtime" "$ROOT/app/yt2zh/Resources/python-runtime" \
    --package-source "$ROOT/pipeline/yt2zh" --alignment-source "$OUT/alignment-runtime"
# Build by default. UI execution requires an explicitly selected ui/all mode.
"$PY" "$ROOT/tools/native_development.py" --mode "$NATIVE_MODE" --python "$OUT/runtime/bin/python3" --output "$OUT/development-evidence"
CONFIG=Release BUILD_PYTHON="$PY" bash "$ROOT/app/scripts/build_app.sh" > "$OUT/release-build.log" 2>&1
"$PY" "$ROOT/tools/sign_native_candidate.py" --app "$ROOT/app/build/Build/Products/Release/yt2zh.app" \
    --source "$ROOT/pipeline/yt2zh" --output "$OUT/development-signing.json"
if [[ "$NATIVE_MODE" == build ]]; then
    echo 'Native build and ad-hoc developer signing completed; native UI NOT_RUN. Developer-ID signing, notarization and clean-install checks remain separate; no automatic publication.'
else
    echo "Native development mode $NATIVE_MODE and ad-hoc developer signing completed. Developer-ID signing, notarization and clean-install checks remain separate; no automatic publication."
fi
