"""Owned tree and mocked signing-order tests, never native execution evidence."""
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
import alignment_runtime_supply as alignment_supply
import native_development
import runtime_bundle
import sign_native_candidate
import source_manifest
import stage_runtime


def setup_stage(tmp_path, monkeypatch):
    runtime = tmp_path / 'supply'
    runtime.mkdir()
    (runtime / 'data').write_text('verified fixture')
    destination = tmp_path / 'Resources/alignment-runtime'
    destination.mkdir(parents=True)
    (destination / 'README.txt').write_text('original placeholder')
    source = tmp_path / 'source'
    source.mkdir()
    (source / '__init__.py').write_text('current source')
    monkeypatch.setattr(alignment_supply, 'check', lambda *args: {'status': 'TEST_FIXTURE_ONLY'})
    monkeypatch.setattr(alignment_supply, 'stage_runtime', lambda start, end, package: shutil.copytree(start, end))
    return runtime, destination, source


def test_alignment_stage_replaces_only_a_verified_destination(tmp_path, monkeypatch):
    runtime, destination, source = setup_stage(tmp_path, monkeypatch)
    (destination / 'unknown').write_text('retain')
    def check(path, *args):
        if path == destination:
            raise ValueError('unverified destination')
    monkeypatch.setattr(alignment_supply, 'check', check)
    with pytest.raises(ValueError, match='unverified'):
        stage_runtime.stage_alignment(runtime, destination, source)
    assert (destination / 'unknown').read_text() == 'retain'


def test_alignment_stage_copies_current_source_through_supply_stage(tmp_path, monkeypatch):
    runtime, destination, source = setup_stage(tmp_path, monkeypatch)
    calls = []
    def stage(start, end, package):
        calls.append((start, package))
        shutil.copytree(start, end)
    monkeypatch.setattr(alignment_supply, 'stage_runtime', stage)
    result = stage_runtime.stage_alignment(runtime, destination, source)
    assert calls == [(runtime, source)]
    assert (destination / 'data').read_text() == 'verified fixture'
    assert result['signing'] == 'NOT_RUN'
    assert not list(destination.parent.glob('.alignment-runtime-rollback-*'))


def test_alignment_stage_failed_copy_preserves_previous_tree(tmp_path, monkeypatch):
    runtime, destination, source = setup_stage(tmp_path, monkeypatch)
    def fail(*args):
        raise ValueError('source changed')
    monkeypatch.setattr(alignment_supply, 'stage_runtime', fail)
    with pytest.raises(ValueError, match='source changed'):
        stage_runtime.stage_alignment(runtime, destination, source)
    assert (destination / 'README.txt').read_text() == 'original placeholder'


def test_alignment_stage_publication_failure_restores_previous_tree(tmp_path, monkeypatch):
    runtime, destination, source = setup_stage(tmp_path, monkeypatch)
    replace = stage_runtime.os.replace
    def fail(start, end):
        if Path(start).name == 'new':
            raise OSError('publication failure')
        return replace(start, end)
    monkeypatch.setattr(stage_runtime.os, 'replace', fail)
    with pytest.raises(OSError, match='publication failure'):
        stage_runtime.stage_alignment(runtime, destination, source)
    assert (destination / 'README.txt').read_text() == 'original placeholder'


def test_alignment_stage_double_failure_retains_original_backup(tmp_path, monkeypatch):
    runtime, destination, source = setup_stage(tmp_path, monkeypatch)
    replace = stage_runtime.os.replace
    def fail(start, end):
        if Path(start) == destination:
            return replace(start, end)
        raise OSError('publication and rollback failure')
    monkeypatch.setattr(stage_runtime.os, 'replace', fail)
    with pytest.raises(ValueError, match='original runtime retained'):
        stage_runtime.stage_alignment(runtime, destination, source)
    backups = list(destination.parent.glob('.alignment-runtime-rollback-*'))
    assert len(backups) == 1
    assert (backups[0] / 'README.txt').read_text() == 'original placeholder'


def test_alignment_stage_overlap_never_invokes_supply(tmp_path, monkeypatch):
    runtime, destination, source = setup_stage(tmp_path, monkeypatch)
    monkeypatch.setattr(alignment_supply, 'check', lambda *args: pytest.fail('overlapping runtime was inspected'))
    with pytest.raises(ValueError, match='overlap'):
        stage_runtime.stage_alignment(runtime, runtime / 'nested', source)


def test_generated_alignment_runtime_never_changes_source_identity_or_inventory(tmp_path):
    for name in ('app/project.yml', 'app/Package.swift', 'pipeline/pyproject.toml', 'app/yt2zh/Main.swift'):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('project source')
    before_identity = native_development.current_identity(tmp_path)
    before_inventory = source_manifest.inventory(tmp_path)
    generated = tmp_path / 'app/yt2zh/Resources/alignment-runtime/lib/generated.py'
    generated.parent.mkdir(parents=True)
    generated.write_text('generated runtime dependency')
    assert native_development.current_identity(tmp_path) == before_identity
    assert source_manifest.inventory(tmp_path) == before_inventory
    generated.write_text('signature/staging output changed')
    assert native_development.current_identity(tmp_path) == before_identity


def setup_signing(tmp_path, monkeypatch):
    app = tmp_path / 'Owned.app'
    executable = app / 'Contents/MacOS/yt2zh'
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b'\xcf\xfa\xed\xfe')
    for name in ('python-runtime', 'alignment-runtime'):
        (app / 'Contents/Resources' / name).mkdir(parents=True)
    source = tmp_path / 'source'
    source.mkdir()
    app_entitlements = tmp_path / 'app.entitlements'
    deno_entitlements = tmp_path / 'deno.entitlements'
    app_entitlements.write_text('<plist/>')
    deno_entitlements.write_text('<plist/>')
    events = []
    monkeypatch.setattr(sign_native_candidate.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(sign_native_candidate.platform, 'machine', lambda: 'arm64')
    monkeypatch.setattr(native_development, 'current_identity', lambda root: 'owned-source-fixture')
    monkeypatch.setattr(runtime_bundle, 'check', lambda *args: {})
    monkeypatch.setattr(runtime_bundle, 'check_source', lambda *args: None)
    monkeypatch.setattr(alignment_supply, 'check', lambda *args: {})
    def sign_inner(path, apply=False):
        events.append('sign-inner-' + path.name)
        return {'status': 'MOCK_NOT_NATIVE_EVIDENCE'}
    monkeypatch.setattr(sign_native_candidate.macho_runtime, 'normalize_dependencies', sign_inner)
    monkeypatch.setattr(runtime_bundle, 'seal', lambda path: events.append('seal-' + path.name))
    monkeypatch.setattr(alignment_supply, 'seal', lambda path: events.append('seal-' + path.name))
    def native(path):
        events.append('native-' + path.name)
        return {'status': 'MOCK_NOT_NATIVE_EVIDENCE'}
    monkeypatch.setattr(runtime_bundle, 'native_check', native)
    monkeypatch.setattr(alignment_supply, 'native_check', native)
    def run(command, **kwargs):
        events.append('verify-app' if '--verify' in command else 'sign-app' if command[-1] == str(app) else 'sign-deno')
    monkeypatch.setattr(sign_native_candidate.subprocess, 'run', run)
    return app, source, app_entitlements, deno_entitlements, events


def test_candidate_signing_seals_both_runtimes_before_app_and_checks_after_signature(tmp_path, monkeypatch):
    app, source, app_entitlements, deno_entitlements, events = setup_signing(tmp_path, monkeypatch)
    result = sign_native_candidate.sign_candidate(app, source, app_entitlements, deno_entitlements)
    assert events == ['sign-inner-python-runtime', 'sign-inner-alignment-runtime', 'sign-deno',
                      'seal-python-runtime', 'seal-alignment-runtime', 'sign-app', 'verify-app',
                      'native-python-runtime', 'native-alignment-runtime']
    assert result['app_launch'] == result['models'] == result['native_ui'] == 'NOT_RUN'
    assert result['developer_id'] == result['notarization'] == 'NOT_RUN'


def test_invalid_alignment_supply_stops_before_any_signing(tmp_path, monkeypatch):
    app, source, app_entitlements, deno_entitlements, events = setup_signing(tmp_path, monkeypatch)
    def fail(*args):
        raise ValueError('invalid alignment supply')
    monkeypatch.setattr(alignment_supply, 'check', fail)
    with pytest.raises(ValueError, match='invalid alignment supply'):
        sign_native_candidate.sign_candidate(app, source, app_entitlements, deno_entitlements)
    assert not events


def test_failed_app_signature_does_not_claim_signed_runtime_execution(tmp_path, monkeypatch):
    app, source, app_entitlements, deno_entitlements, events = setup_signing(tmp_path, monkeypatch)
    def fail(command, **kwargs):
        if '--verify' in command:
            raise subprocess.CalledProcessError(1, command)
    monkeypatch.setattr(sign_native_candidate.subprocess, 'run', fail)
    with pytest.raises(subprocess.CalledProcessError):
        sign_native_candidate.sign_candidate(app, source, app_entitlements, deno_entitlements)
    assert not any(event.startswith('native-') for event in events)


def test_candidate_signing_on_other_platforms_does_not_touch_app(tmp_path, monkeypatch):
    monkeypatch.setattr(sign_native_candidate.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sign_native_candidate.subprocess, 'run', lambda *args, **kwargs: pytest.fail('native tool attempted'))
    with pytest.raises(runtime_bundle.NativeUnavailable):
        sign_native_candidate.sign_candidate(tmp_path / 'Missing.app', tmp_path, tmp_path, tmp_path)
