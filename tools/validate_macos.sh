#!/usr/bin/env bash
# Developer gate, never a request for user acceptance. Always writes status.
set -euo pipefail
if [[ "$#" -ne 1 ]]; then
    echo 'Usage: validate_macos.sh build|ui|all (explicit mode required)' >&2
    exit 2
fi
case "$1" in
    build|ui|all) MODE="$1" ;;
    *) echo 'Invalid native mode: choose build, ui or all' >&2; exit 2 ;;
esac
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BASE="${YT2ZH_NATIVE_EVIDENCE:-$ROOT/native_evidence}"
mkdir -p "$BASE"
OUT="$BASE/run-$(date +%Y%m%dT%H%M%S)-$$"
ARGS=(--mode "$MODE" --output "$OUT")
if [[ -n "${YT2ZH_PYTHON:-}" ]]; then ARGS+=(--python "$YT2ZH_PYTHON"); fi
if [[ -n "${YT2ZH_PYTHONPATH:-}" ]]; then ARGS+=(--pythonpath "$YT2ZH_PYTHONPATH"); fi
exec "${BUILD_PYTHON:-python3}" "$ROOT/tools/native_development.py" "${ARGS[@]}"
