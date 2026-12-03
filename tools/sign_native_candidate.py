#!/usr/bin/env python3
"""Sign and execute-check a developer App containing both sealed runtimes.

This is an explicit developer operation against a completed, idle build. It
never launches the App, loads models, submits notarization, or publishes files.
Developer ID signing remains a separate distribution gate.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import platform
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import alignment_runtime_supply as alignment_supply
import macho_runtime
import native_development
import runtime_bundle

ROOT = Path(__file__).resolve().parents[1]


def sign_candidate(app: Path, source: Path, entitlements: Path, deno_entitlements: Path) -> dict:
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        raise runtime_bundle.NativeUnavailable('developer candidate signing requires macOS arm64; NOT_RUN')
    if app.is_symlink() or not app.is_dir() or app.suffix != '.app':
        raise runtime_bundle.BundleError('developer candidate must be a real App directory')
    app = app.resolve(strict=True)
    source = source.resolve(strict=True)
    if not entitlements.is_file() or not deno_entitlements.is_file():
        raise runtime_bundle.BundleError('explicit application and Deno entitlements are required')
    runtime = app / 'Contents/Resources/python-runtime'
    alignment = app / 'Contents/Resources/alignment-runtime'
    executable = app / 'Contents/MacOS/yt2zh'
    if (runtime.is_symlink() or alignment.is_symlink() or executable.is_symlink()
            or not executable.is_file() or not runtime_bundle.is_macho(executable)):
        raise runtime_bundle.BundleError('candidate executable or runtime structure is invalid')
    identity = native_development.current_identity(ROOT)
    runtime_bundle.check(runtime)
    runtime_bundle.check_source(runtime, source)
    alignment_supply.check(alignment, source)
    # The same parser resolves all internal dependencies before any signature
    # changes. No file is accepted solely by its name or suffix.
    sidecar_signing = macho_runtime.normalize_dependencies(runtime, apply=True)
    alignment_signing = macho_runtime.normalize_dependencies(alignment, apply=True)
    subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', '--entitlements',
                    str(deno_entitlements), str(runtime / 'bin/deno')],
                   check=True, capture_output=True, timeout=60)
    runtime_bundle.seal(runtime)
    alignment_supply.seal(alignment)
    runtime_bundle.check_source(runtime, source)
    alignment_supply.check(alignment, source)
    subprocess.run(['/usr/bin/codesign', '--force', '--options', 'runtime', '--sign', '-',
                    '--entitlements', str(entitlements), str(app)],
                   check=True, capture_output=True, timeout=120)
    subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', '--verbose=2', str(app)],
                   check=True, capture_output=True, timeout=120)
    # Verify actual imports/MLX execution from the signed App resource paths.
    # These are runtime smoke checks, not model inference or native UI checks.
    sidecar_native = runtime_bundle.native_check(runtime)
    alignment_native = alignment_supply.native_check(alignment)
    runtime_bundle.check_source(runtime, source)
    alignment_supply.check(alignment, source)
    if native_development.current_identity(ROOT) != identity:
        raise runtime_bundle.BundleError('project sources changed during developer candidate signing')
    return {'schema': 1, 'status': 'PASS_ADHOC_DEVELOPMENT_ONLY', 'source_identity': identity,
            'app': str(app), 'signature': 'ADHOC_VERIFIED',
            'sidecar': {'signing': sidecar_signing, 'native': sidecar_native},
            'alignment': {'signing': alignment_signing, 'native': alignment_native},
            'app_launch': 'NOT_RUN', 'models': 'NOT_RUN', 'native_ui': 'NOT_RUN',
            'developer_id': 'NOT_RUN', 'notarization': 'NOT_RUN', 'clean_install': 'NOT_RUN'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app', type=Path, required=True)
    parser.add_argument('--source', type=Path, default=ROOT / 'pipeline/yt2zh')
    parser.add_argument('--entitlements', type=Path, default=ROOT / 'app/yt2zh/yt2zh.entitlements')
    parser.add_argument('--deno-entitlements', type=Path, default=ROOT / 'runtime/deno.entitlements')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    if args.output is not None and (args.output.exists() or args.output.is_symlink()):
        print(json.dumps({'status': 'FAIL', 'reason': 'signing evidence output already exists'}))
        return 1
    try:
        report = sign_candidate(args.app, args.source, args.entitlements, args.deno_entitlements)
        code = 0
    except runtime_bundle.NativeUnavailable as error:
        report, code = {'status': 'NOT_RUN', 'reason': str(error)}, 2
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        report, code = {'status': 'FAIL', 'reason': str(error)}, 1
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            diagnostic = error.stderr
            if isinstance(diagnostic, bytes):
                diagnostic = diagnostic.decode('utf-8', errors='replace')
            report['diagnostic'] = diagnostic[-4000:]
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open('x', encoding='utf-8') as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
    print(json.dumps(report, ensure_ascii=False))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
