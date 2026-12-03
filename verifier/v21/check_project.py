#!/usr/bin/env python3
"""R7-05B development gate: existing v0.7 checks + executable Swift core tests.

Quick mode actually runs Swift tests but excludes the Python behavioral suite.
No mode claims Xcode, SwiftUI UI automation, real models or distribution passed.
"""
from __future__ import annotations
import argparse
import json
import os
import platform
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from native_development import current_identity


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--quick', action='store_true')
    parser.add_argument('--output', type=Path, default=ROOT / 'tests_evidence/r7-local')
    args = parser.parse_args(argv)
    output = args.output.resolve()
    if output.exists():
        print('FAIL: evidence output exists; select a fresh directory')
        return 1
    output.mkdir(parents=True)
    identity = current_identity(ROOT)
    checks = []

    def run(name, command, *, timeout=120):
        try:
            result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
            (output / (name + '.log')).write_text(result.stdout + result.stderr)
            code, text = result.returncode, result.stdout + result.stderr
        except (OSError, subprocess.TimeoutExpired) as error:
            code, text = 124, repr(error)
            (output / (name + '.log')).write_text(text)
        checks.append(dict(name=name, status='PASS' if code == 0 else 'FAIL', exit_code=code))
        print(f'{name}: exit={code}', flush=True)
        return code, text

    run('existing_source_checks', [sys.executable, str(ROOT / 'verifier/v21/source_checks.py'),
        '--quick', '--output', str(output / 'source-checks')])
    swift = shutil.which('swift')
    if swift:
        with tempfile.TemporaryDirectory(prefix='yt2zh-core-') as scratch:
            command = [swift, 'test', '--package-path', str(ROOT / 'app'), '--scratch-path', scratch,
                '--cache-path', str(Path(scratch) / 'package-cache')]
            if platform.system() == 'Darwin': command.append('--disable-sandbox')
            code, text = run('swift_core_tests', command)
        counts = re.findall(r'Executed (\d+) tests?, with (\d+) failures?', text)
        actual = max((int(a) for a, b in counts if int(b) == 0), default=0)
        checks.append(dict(name='swift_core_inventory', status='PASS' if code == 0 and actual == 197 else 'FAIL', tests=actual))
    else:
        checks.append(dict(name='swift_core_tests', status='NOT_RUN', reason='Swift toolchain absent'))

    if platform.system() == 'Darwin':
        code, _ = run('swift_request_lifecycle', [sys.executable, str(ROOT / 'tools/run_request_lifecycle_checks.py'),
            '--output', str(output / 'swift-request-lifecycle')])
        behavior_path = output / 'swift-request-lifecycle/result.json'
        behavior = json.loads(behavior_path.read_text()) if behavior_path.exists() else {}
        checks.append(dict(name='swift_request_lifecycle_evidence', status='PASS' if code == 0
            and behavior.get('status') == 'PASS_REQUEST_BEHAVIOR_ONLY'
            and behavior.get('source_identity') == identity and behavior.get('tests') == 73 else 'FAIL', tests=behavior.get('tests')))

    if not args.quick:
        run('python_full', [sys.executable, str(ROOT / 'tools/run_tests.py'),
                           '--output', str(output / 'python-full')], timeout=600)
        result_path = output / 'python-full/result.json'
        result = json.loads(result_path.read_text()) if result_path.exists() else {}
        expected = dict(tests=869, failures=0, errors=0, skipped=0)
        checks.append(dict(name='python_full_counts', status='PASS' if result.get('status') == 'PASS'
            and result.get('totals') == expected else 'FAIL', totals=result.get('totals')))
    else:
        checks.append(dict(name='python_full', status='NOT_RUN', reason='quick mode excludes Python behavior tests'))

    checks.append(dict(name='source_identity_unchanged', status='PASS' if current_identity(ROOT) == identity else 'FAIL'))
    failed = any(c['status'] == 'FAIL' for c in checks)
    missing_tool = not swift
    summary = dict(revision='R7-05B-dev', base_version='0.7.0', source_identity=identity,
        mode='quick_no_python_suite' if args.quick else 'full_automated',
        status='FAIL' if failed else 'PARTIAL' if missing_tool else 'PASS_QUICK_ONLY' if args.quick else 'PASS_AUTOMATED_ONLY',
        checks=checks, native_xcode_build='NOT_RUN', native_ui='NOT_RUN', real_omlx='NOT_RUN',
        real_sleep_wake='NOT_RUN', signing_notarization='NOT_RUN')
    (output / 'result.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print(json.dumps({k: summary[k] for k in ['revision', 'mode', 'status']}, ensure_ascii=False))
    return 1 if failed else 2 if missing_tool else 0


if __name__ == '__main__':
    raise SystemExit(main())
