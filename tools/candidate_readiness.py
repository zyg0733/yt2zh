#!/usr/bin/env python3
"""Bind development evidence to source identity; absent gates never pass.

This is an evidence consistency check, not cryptographic attestation. It does
not turn test counts or unchecked user-written reports into native execution.
"""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import native_development
import runtime_bundle
import runtime_supply
import alignment_runtime_supply


def _read_object(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError('missing or linked evidence file')
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError('evidence must be a JSON object')
    return value


def _digest(value: dict) -> str:
    return runtime_supply.hashlib.sha256(runtime_supply.canonical(value)).hexdigest()


def _runtime_gates(root: Path, runtime: Path | None, lock: Path | None,
                   expected: str, *, alignment: bool, reasons: list[str]) -> dict:
    gates = dict(supply_lock=False, runtime_files=False, runtime_native_evidence=False)
    label = 'alignment' if alignment else 'python'
    lock_name = 'alignment.runtime.lock.json' if alignment else 'runtime.lock.json'
    spec_name = 'alignment.runtime.spec.json' if alignment else 'runtime.spec.json'
    data = None
    try:
        if lock is None:
            raise ValueError('lock not supplied')
        data = _read_object(lock)
        validator = alignment_runtime_supply.validate_lock if alignment else runtime_supply.validate_lock
        validator(data)
        if data['spec'] != _read_object(root / 'runtime' / spec_name):
            raise ValueError('lock differs from committed specification')
        gates['supply_lock'] = True
    except (ValueError, OSError, KeyError, TypeError):
        reasons.append(f'{label}: missing or invalid supply lock')
    try:
        if runtime is None or runtime.is_symlink() or not runtime.is_dir():
            raise ValueError('runtime missing or linked')
        if alignment:
            alignment_runtime_supply.check(runtime, root / 'pipeline/yt2zh')
        else:
            runtime_bundle.check(runtime)
            runtime_bundle.check_source(runtime, root / 'pipeline/yt2zh')
        provenance = runtime / 'build-provenance'
        # The sealed files must belong to the exact independently validated
        # supply input, not merely to a valid but unrelated runtime manifest.
        if not gates['supply_lock'] or _read_object(provenance / lock_name) != data:
            raise ValueError('embedded supply lock differs')
        gates['runtime_files'] = True
    except (ValueError, OSError, KeyError, TypeError):
        reasons.append(f'{label}: runtime content/source/lock mismatch')
        return gates
    try:
        report = _read_object(provenance / 'native-build.json')
        statuses = {'ASSEMBLED_NATIVE_SMOKE', 'STAGED_NATIVE_SMOKE'} if alignment else {'ASSEMBLED_NATIVE_SMOKE'}
        if (report.get('status') not in statuses
                or report.get('native', {}).get('status') != 'PASS_NATIVE_SMOKE_ONLY'
                or report.get('lock_sha256') != _digest(data)):
            raise ValueError('native receipt is incomplete or has a different lock')
        if alignment:
            # Existing assembly/staging receipts bind the Python inventory;
            # they do not claim to execute Swift or certify the whole App.
            source = alignment_runtime_supply.source_inventory(root / 'pipeline/yt2zh')
            if (not source or _read_object(provenance / 'source-python.json') != source
                    or report.get('source_python_sha256') != _digest(source)
                    or type(report.get('source_python_files')) is not int
                    or report['source_python_files'] != len(source)
                    or ('source_identity' in report and report['source_identity'] != expected)):
                raise ValueError('native receipt has a different source identity')
            relocated_key = 'relocated_native' if report['status'] == 'ASSEMBLED_NATIVE_SMOKE' else 'supply_relocated_native'
            if report.get(relocated_key, {}).get('status') != 'PASS_NATIVE_SMOKE_ONLY':
                raise ValueError('native supply relocation evidence missing')
        elif report.get('source_identity') != expected:
            raise ValueError('native receipt has a different source identity')
        gates['runtime_native_evidence'] = True
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        reasons.append(f'{label}: missing or stale native evidence')
    return gates


def assess(root: Path, automated: dict, native: dict | None, runtime: Path | None, lock: Path | None,
           *, alignment_runtime: Path | None = None, alignment_lock: Path | None = None) -> dict:
    expected=native_development.current_identity(root)
    checks=automated.get('checks',[])
    auto_ok=bool(automated.get('status')=='PASS_AUTOMATED_ONLY' and automated.get('mode')=='full_automated'
                 and automated.get('source_identity')==expected and isinstance(checks,list) and checks
                 and all(isinstance(c,dict) and c.get('status')=='PASS' for c in checks))
    native_ok=bool(native and native.get('status')=='PASS_NATIVE_DEVELOPMENT_ONLY'
                   and native.get('source_identity')==expected
                   and native.get('selected_native_ui_test') is None)
    reasons=[];inventory_ok=True
    try: expected_ui_tests=max(7,len(native_development.declared_ui_test_identifiers(root)))
    except (OSError,ValueError):
        expected_ui_tests=7;inventory_ok=False;reasons.append('invalid native UI test inventory')
    gates={
        'automated': auto_ok,
        'native_build': bool(native_ok and native.get('xcode_build')=='PASS'),
        'native_ui': bool(native_ok and inventory_ok and native.get('native_ui')=='PASS'
                          and type(native.get('native_ui_tests')) is int and native['native_ui_tests']>=expected_ui_tests),
        'supply_lock':False,'runtime_files':False,'runtime_native_evidence':False}
    alignment_runtime = alignment_runtime or (runtime.parent / 'alignment-runtime' if runtime else None)
    alignment_lock = alignment_lock or root / 'runtime/alignment.runtime.lock.json'
    runtime_gates = {
        'python': _runtime_gates(root, runtime, lock, expected, alignment=False, reasons=reasons),
        'alignment': _runtime_gates(root, alignment_runtime, alignment_lock, expected, alignment=True, reasons=reasons),
    }
    for name in ('supply_lock', 'runtime_files', 'runtime_native_evidence'):
        gates[name] = all(value[name] for value in runtime_gates.values())
    # Code readiness is not identical to install readiness. Signing and release
    # notices remain explicit, and the tool never emits READY_FOR_ACCEPTANCE.
    ready=all(gates.values())
    return {'status':'CODE_GATES_PRESENT_NOT_INSTALL_ACCEPTANCE' if ready else 'DEVELOPMENT_BLOCKED',
            'source_identity':expected,'gates':gates,'runtime_gates':runtime_gates,'missing':[k for k,v in gates.items() if not v],
            'native_ui_expected_tests':expected_ui_tests,
            'reasons':reasons,'user_acceptance_requested':False,
            'remaining_release_evidence':['Developer-ID signed launch','notarization/clean install','license notices review']}


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--automated',type=Path,required=True);p.add_argument('--native',type=Path)
    p.add_argument('--runtime',type=Path);p.add_argument('--lock',type=Path)
    p.add_argument('--alignment-runtime',type=Path);p.add_argument('--alignment-lock',type=Path)
    p.add_argument('--output',type=Path,required=True);a=p.parse_args(argv)
    try:
        automated=json.loads(a.automated.read_text());native=json.loads(a.native.read_text()) if a.native else None
        report=assess(native_development.ROOT,automated,native,a.runtime,a.lock,
                      alignment_runtime=a.alignment_runtime,alignment_lock=a.alignment_lock)
        a.output.parent.mkdir(parents=True,exist_ok=True);a.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps(report,ensure_ascii=False));return 0 if not report['missing'] else 2
    except (OSError,ValueError,KeyError) as exc: print(json.dumps({'status':'FAIL','reason':str(exc)}));return 1
if __name__=='__main__': raise SystemExit(main())
