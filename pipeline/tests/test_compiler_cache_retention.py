"""Cache-policy unit tests: tiny owned files/real flock; every subprocess mocked.

No compiler, Xcode, App, audio, network or actual project cache is used. Fake
module bytes and subprocess summaries are unit fixtures, not Swift gate evidence.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

PROJECT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT / 'tools'))
import compiler_cache_retention as cache
import build_retention


@pytest.fixture(autouse=True)
def no_real_process_or_project_registry(monkeypatch):
    monkeypatch.delenv(cache.LEASE_ENV, raising=False)
    original_home = cache._home

    def temporary_home(root):
        assert Path(root).resolve() != PROJECT, 'unit test attempted the real project registry'
        return original_home(root)

    def forbidden(*args, **kwargs):
        pytest.fail('cache unit test attempted an unmocked subprocess')

    monkeypatch.setattr(cache, '_home', temporary_home)
    monkeypatch.setattr(cache.subprocess, 'run', forbidden)
    monkeypatch.setattr(cache.subprocess, 'Popen', forbidden)


@pytest.fixture
def owned(tmp_path, monkeypatch):
    root = (tmp_path / 'project').resolve()
    root.mkdir()
    for name, data in {
        'app/project.yml': 'CURRENT_PROJECT_VERSION: "80"\n',
        'app/Package.swift': '// UNIT FIXTURE, NOT A BUILDABLE PACKAGE\n',
        'pipeline/pyproject.toml': '[project]\nname="cache-policy-fixture"\n',
        'app/yt2zh/Core/Fixture.swift': '// cache-policy source identity fixture\n',
    }.items():
        path = root / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_text(data)
    compiler = root / 'fake-toolchain/swift'
    compiler.parent.mkdir(); compiler.write_bytes(b'TEST FIXTURE, NOT AN EXECUTABLE COMPILER\n')
    monkeypatch.setenv('DEVELOPER_DIR', str(root / 'fake-toolchain'))
    monkeypatch.setenv('SDKROOT', str(root / 'fake-sdk'))
    monkeypatch.delenv('TOOLCHAINS', raising=False)
    monkeypatch.setattr(cache.shutil, 'which', lambda name: str(compiler) if name in ('swift', 'swiftc') else None)
    sessions = []

    def acquire(kind='swift', *, label='unit', native_roots=(), authorized_workspaces=(), workspace=None):
        session = cache.Session(workspace or root, root / 'tests_evidence' / label, kind,
            compiler=compiler if kind == 'swift' else None,
            context='cache-policy-unit-' + label if kind == 'swift' else None,
            native_roots=native_roots, authorized_workspaces=authorized_workspaces)
        sessions.append(session)
        return session

    yield SimpleNamespace(root=root, compiler=compiler, acquire=acquire)
    for session in reversed(sessions):
        if not session.closed:
            session.uncertain = True
            session.finish(success=False)


def put(path, data=b'UNIT CACHE FIXTURE, NOT COMPILED CODE\n'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def group_directories(root):
    directory = root / 'build/compiler-cache/groups'
    return set(directory.iterdir()) if directory.exists() else set()


def clear(owned):
    assert cache._cli(['--root', str(owned.root), 'clear', '--apply']) in (0, 2)


def test_check_and_clear_plan_do_not_register_or_touch_legacy_cache(owned):
    old = put(owned.root / 'tests_evidence/legacy/module-cache/old.pcm')
    before = old.read_bytes(), old.stat().st_ino
    assert cache.check_budget(owned.root)['groups'] == []
    assert cache._cli(['--root', str(owned.root), 'clear']) == 0
    assert not (owned.root / 'build/compiler-cache').exists()
    assert (old.read_bytes(), old.stat().st_ino) == before


@pytest.mark.parametrize('quota', ['active', 'tracked', 'bytes'])
def test_admission_refuses_before_new_group_or_core_output(owned, monkeypatch, quota):
    if quota == 'tracked': monkeypatch.setattr(cache, 'MAX_TRACKED', 1)
    if quota == 'bytes':
        monkeypatch.setattr(cache, 'MAX_BYTES', 48 * 1024)
        monkeypatch.setitem(cache.RESERVE, 'swift', 32 * 1024)
    first = owned.acquire(label='first')
    if quota == 'active': owned.acquire(label='second')
    if quota == 'bytes': put(first.module_cache / 'bounded.pcm', b'x' * (32 * 1024))
    before = group_directories(owned.root)
    with pytest.raises(cache.CacheError): owned.acquire(label='denied')
    output = owned.root / 'tests_evidence/denied-core'
    with pytest.raises(cache.CacheError):
        cache._cli(['--root', str(owned.root), 'run-core', '--filter', 'FixtureTests', '--output', str(output)])
    assert not output.exists() and group_directories(owned.root) == before
    assert cache.check_budget(owned.root)['groups']


def test_idle_clear_removes_only_independent_compiler_leaves(owned):
    session = owned.acquire()
    compiled = put(session.module_cache / 'nested/module.pcm')
    kept = [put(session.module_cache / name, name.encode()) for name in
            ('original.log', 'report.json', 'failure.dia', 'source.swift', 'unknown.data')]
    outside = put(owned.root / 'shared-original.pcm', b'shared original bytes')
    hardlink = session.module_cache / 'shared.pcm'; os.link(outside, hardlink)
    link = session.module_cache / 'linked.pcm'; link.symlink_to(outside)
    unchanged = {path: (path.read_bytes(), path.stat().st_ino) for path in [*kept, outside, hardlink]}
    session.finish(success=True)
    clear(owned)
    assert not compiled.exists() and link.is_symlink()
    assert {path: (path.read_bytes(), path.stat().st_ino) for path in unchanged} == unchanged
    assert outside.stat().st_nlink == hardlink.stat().st_nlink == 2
    assert cache.check_budget(owned.root)['groups'][0]['state'] == 'REVIEW_REQUIRED'


def test_active_uncertain_and_orphaned_groups_are_never_auto_reclaimed(owned):
    active = owned.acquire(label='active')
    protected = put(active.module_cache / 'active.pcm')
    clear(owned)
    assert protected.exists() and cache.check_budget(owned.root)['groups'][0]['state'] == 'ACTIVE'
    active.uncertain = True; active.finish(success=False)
    orphan = owned.acquire(label='orphan')
    orphan_data = put(orphan.module_cache / 'orphan.pcm')
    # Simulate process death: OS lock disappears without a normal finish record.
    os.close(orphan.fd); orphan.fd = None; orphan.closed = True
    clear(owned)
    report = cache.check_budget(owned.root)
    assert {group['state'] for group in report['groups']} == {'REVIEW_REQUIRED', 'ORPHANED'}
    assert report['active_groups'] == 2 and report['admission_bytes'] >= 2 * cache.RESERVE['swift']
    assert protected.exists() and orphan_data.exists()


def test_native_claims_are_disjoint_before_directories_and_on_registry_read(owned):
    first_root = owned.root / 'tests_evidence/native-a/DerivedData'
    first = owned.acquire('native', label='native-a', native_roots=[first_root])
    before = group_directories(owned.root)
    for conflicting in (first_root, first_root / cache.NATIVE_CACHES[0] / 'nested/DerivedData'):
        with pytest.raises(cache.CacheError):
            owned.acquire('native', label='conflict', native_roots=[conflicting])
    assert group_directories(owned.root) == before
    assert not any((first_root / relative).exists() for relative in cache.NATIVE_CACHES)
    second = owned.acquire('native', label='native-b',
                           native_roots=[owned.root / 'tests_evidence/native-b/DerivedData'])
    registry = owned.root / 'build/compiler-cache/registry.json'
    original = registry.read_bytes(); value = json.loads(original)
    value['groups'][second.identifier]['native_roots'] = value['groups'][first.identifier]['native_roots']
    value['groups'][second.identifier]['paths'] = value['groups'][first.identifier]['paths']
    try:
        registry.write_text(json.dumps(value))
        with pytest.raises(cache.CacheError): cache.check_budget(owned.root)
    finally: registry.write_bytes(original)


def test_unregistered_native_cache_refusal_creates_no_empty_group(owned):
    derived = owned.root / 'tests_evidence/legacy/DerivedData'
    old = put(derived / 'ModuleCache.noindex/old.pcm')
    before = old.read_bytes()
    with pytest.raises(cache.CacheError):
        owned.acquire('native', native_roots=[derived])
    assert not group_directories(owned.root) and old.read_bytes() == before
    assert not (owned.root / 'build/compiler-cache/registry.json').exists()


@pytest.mark.parametrize('fault', ['state', 'reservation', 'private_path'])
def test_invalid_registry_cannot_become_within_budget(owned, fault):
    first = owned.acquire(label='one')
    second = owned.acquire(label='two')
    payload = put(first.module_cache / 'original.pcm')
    registry = owned.root / 'build/compiler-cache/registry.json'
    original = registry.read_bytes(); value = json.loads(original)
    group = value['groups'][first.identifier]
    if fault == 'state': group['state'] = 'UNKNOWN'
    elif fault == 'reservation': group['reservation'] = True
    else: group['paths'] = value['groups'][second.identifier]['paths']
    try:
        registry.write_text(json.dumps(value))
        with pytest.raises(cache.CacheError): cache.check_budget(owned.root)
        assert payload.exists()
    finally: registry.write_bytes(original)


def test_packages_runtime_markers_and_linked_ancestors_cannot_be_registered(owned, tmp_path):
    base = owned.root / 'tests_evidence'
    for component in ('bundle.app', 'evidence.xcresult', '.failed-runtime-owned', '.runtime-rollback-owned'):
        with pytest.raises(cache.CacheError):
            owned.acquire('native', native_roots=[base / component / 'DerivedData'])
    for name in ('runtime-manifest.json', 'alignment-runtime-manifest.json'):
        sealed = base / name.replace('.json', '')
        marker = put(sealed / name, b'{"unit_original_marker":true}\n')
        before = marker.read_bytes()
        with pytest.raises(cache.CacheError):
            owned.acquire('native', native_roots=[sealed / 'DerivedData'])
        assert marker.read_bytes() == before
    elsewhere = tmp_path / 'outside'; elsewhere.mkdir()
    base.mkdir(exist_ok=True)
    alias = base / 'linked'; alias.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(cache.CacheError):
        owned.acquire('native', native_roots=[alias / 'DerivedData'])
    assert not group_directories(owned.root) and list(elsewhere.iterdir()) == []


def test_parent_lease_borrow_is_scoped_and_never_cleans_consumers_early(owned, monkeypatch):
    put(owned.root / 'tools/compiler_cache_retention.py', b'# canonical owner marker for unit test\n')
    workspace = owned.root / 'tests_evidence/preparation/workspace'; workspace.mkdir(parents=True)
    derived = workspace / 'tests_evidence/native/DerivedData'
    parent = owned.acquire('native', native_roots=[derived], authorized_workspaces=[workspace])
    payload = put(derived / 'ModuleCache.noindex/module.pcm')
    product = put(derived / 'Build/Products/consumer.marker', b'not a real build product')
    with pytest.raises(cache.CacheError):
        owned.acquire('native', workspace=workspace, native_roots=[derived])
    claim = json.loads(parent.environment()[cache.LEASE_ENV])
    alternate = os.open(owned.root / 'build/compiler-cache/groups' / parent.identifier / 'lease.lock', os.O_RDWR)
    try:
        for changed in ({**claim, 'token': '0' * 32}, {**claim, 'fd': alternate}):
            with monkeypatch.context() as context:
                context.setenv(cache.LEASE_ENV, json.dumps(changed))
                with pytest.raises((cache.CacheError, OSError)):
                    owned.acquire('native', workspace=workspace, native_roots=[derived])
        with monkeypatch.context() as context:
            context.setenv(cache.LEASE_ENV, json.dumps(claim))
            child = owned.acquire('native', workspace=workspace, native_roots=[derived])
            assert child.borrowed and child.root == owned.root
            assert child.finish(success=True)['status'] == 'BORROWED_PARENT_LEASE'
            os.fstat(parent.fd)
            clear(owned)
            assert payload.exists() and product.exists()
    finally: os.close(alternate)
    assert not (workspace / 'build/compiler-cache').exists()
    parent.finish(success=True)
    clear(owned)
    assert not payload.exists() and product.read_bytes() == b'not a real build product'


@pytest.mark.parametrize('scope', ['missing', 'mixed', 'empty', 'existing'])
def test_run_core_rejects_unselected_or_repeated_evidence_before_process(owned, scope):
    output = owned.root / 'tests_evidence/core'
    arguments = ['--root', str(owned.root), 'run-core', '--output', str(output)]
    if scope == 'mixed': arguments += ['--filter', 'A', '--full']
    elif scope == 'empty': arguments += ['--filter', '']
    elif scope == 'existing':
        put(output / 'result.json', b'original evidence\n')
        arguments += ['--filter', 'A']
    with pytest.raises((SystemExit, cache.CacheError)):
        cache._cli(arguments)
    assert not group_directories(owned.root)
    if scope == 'existing': assert (output / 'result.json').read_bytes() == b'original evidence\n'
    else: assert not output.exists()


@pytest.mark.parametrize('full', [False, True])
def test_run_core_uses_one_explicit_command_managed_cache_and_existing_identity(owned, monkeypatch, full):
    output = owned.root / 'tests_evidence/core'
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert kwargs['timeout'] == 120 and kwargs['pass_fds']
        for fd in kwargs['pass_fds']: os.fstat(fd)
        assert cache.check_budget(owned.root)['active_groups'] == 1
        scratch = Path(command[command.index('--scratch-path') + 1])
        put(scratch / 'owned-scratch.marker')
        module = command[command.index('-module-cache-path') + 2]
        assert command[command.index('-module-cache-path') + 1] == '-Xswiftc'
        assert '-fmodules-cache-path=' + module in command
        put(Path(module) / 'unit.pcm')
        return SimpleNamespace(returncode=0, stdout='Executed 2 tests, with 0 failures\n', stderr='')

    monkeypatch.setattr(cache.subprocess, 'run', run)
    arguments = ['--root', str(owned.root), 'run-core', '--output', str(output)]
    arguments += ['--full'] if full else ['--filter', 'FirstTests', '--filter', 'FirstTests', '--filter', 'SecondTests']
    assert cache._cli(arguments) == 0
    report = json.loads((output / 'result.json').read_text())
    assert len(calls) == 1 and report['tests'] == 2
    assert report['scope'] == 'SWIFT_CORE_ONLY_NOT_FULL_PROJECT_GATE'
    assert report['source_identity'] == report['source_identity_after']
    assert report['scratch_lifecycle'] == 'RETIRED_AFTER_CONFIRMED_EXIT'
    assert not Path(report['scratch']).exists() and 'Executed 2 tests' in (output / 'swift-core.log').read_text()
    if full: assert '--filter' not in calls[0] and report['selection'] == []
    else:
        assert report['selection'] == ['FirstTests', 'SecondTests']
        assert calls[0][calls[0].index('--filter') + 1] == '(?:FirstTests)|(?:SecondTests)'


@pytest.mark.parametrize('failure', ['timeout', 'checkpoint'])
def test_run_core_uncertainty_retains_scratch_and_always_records_evidence(owned, monkeypatch, failure):
    output = owned.root / 'tests_evidence/failed-core'
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        put(Path(command[command.index('--scratch-path') + 1]) / 'failure-site.marker')
        if failure == 'timeout':
            raise subprocess.TimeoutExpired(command, 120, output=b'partial stdout\n', stderr=b'partial stderr\n')
        return SimpleNamespace(returncode=0, stdout='Executed 1 test, with 0 failures\n', stderr='')

    monkeypatch.setattr(cache.subprocess, 'run', run)
    original = cache.Session.checkpoint
    checks = []

    def checkpoint(session):
        checks.append(True)
        if failure == 'checkpoint' and len(checks) == 2: raise cache.CacheError('injected post-command checkpoint error')
        return original(session)

    monkeypatch.setattr(cache.Session, 'checkpoint', checkpoint)
    assert cache._cli(['--root', str(owned.root), 'run-core', '--filter', 'FixtureTests', '--output', str(output)]) == 1
    report = json.loads((output / 'result.json').read_text())
    assert len(calls) == 1 and report['status'] == 'FAIL'
    assert report['compiler_cache']['status'] == 'REVIEW_REQUIRED'
    assert report['scratch_lifecycle'] == 'RETAINED_REVIEW_REQUIRED'
    assert (Path(report['scratch']) / 'failure-site.marker').exists()
    log = (output / 'swift-core.log').read_text()
    assert ('partial stdout' in log and 'partial stderr' in log) if failure == 'timeout' else 'Executed 1 test' in log
    assert cache.check_budget(owned.root)['groups'][0]['state'] == 'REVIEW_REQUIRED'


@pytest.mark.parametrize('payload', ['protected', 'pcm', 'sdkstat', 'product'])
def test_legacy_budget_counts_payload_not_empty_or_protected_records(owned, payload):
    derived = owned.root / 'tests_evidence/legacy/DerivedData'
    sdk = derived / ('SDKStatCaches.noindex' if payload == 'sdkstat' else 'ModuleCache.noindex')
    sdk.mkdir(parents=True)
    for name in ('report.json', 'error.dia', 'source.swift', 'unknown.data', 'Session.modulevalidation'):
        put(sdk / name, b'original protected or validation record')
    assert not build_retention._has_regenerable_payload(sdk)
    if payload in ('pcm', 'sdkstat'):
        put(sdk / ('tiny.pcm' if payload == 'pcm' else 'tiny.sdkstatcache'))
        assert build_retention._has_regenerable_payload(sdk)
    elif payload == 'product':
        products = derived / 'Build/Products'
        executable = put(products / 'Debug/fixture.app/Contents/MacOS/fixture', b'UNIT FIXTURE, NEVER EXECUTED')
        executable.chmod(0o700)
        assert build_retention._has_regenerable_payload(products)
    assert not (owned.root / 'build/compiler-cache').exists()


def test_review_archive_requires_terminal_receipt_exact_bytes_and_exclusive_access(owned, monkeypatch):
    owner = owned.root / 'tests_evidence/failed-native'
    derived = owner / 'DerivedData'
    original = owned.acquire('native', label='failed-native', native_roots=[derived])
    b = put(derived / 'CompilationCache.noindex/generic/v1.1/data.v1', bytes.fromhex('53ba7ada01000000') + b'data')
    a = put(derived / 'Index.noindex/DataStore/v5/records/AA/Header+Category.h-123AA', b'IDXRoriginal')
    preserved = put(derived / 'Build/Products/failure.dia')
    original.finish(success=False)
    group = original.identifier
    put(owner / 'result.json', json.dumps({'scope': 'native_development_NOT_user_acceptance', 'status': 'FAIL',
        'compiler_cache': {'id': group}, 'finished_at': 'test', 'steps': [
            {'name': 'xcode_build', 'status': 'FAIL', 'exit_code': 65}]}).encode())
    with pytest.raises(cache.CacheError, match='PID'):
        cache._archive_reviewed_native(owned.root, group, None)
    def missing(pid, signal):
        raise ProcessLookupError()
    monkeypatch.setattr(cache.os, 'kill', missing)
    monkeypatch.setattr(cache.subprocess, 'run', lambda *args, **kwargs: subprocess.CompletedProcess([], 0, b'p1', b''))
    with pytest.raises(cache.CacheError, match='occupancy'):
        cache._archive_reviewed_native(owned.root, group, None)
    monkeypatch.setattr(cache.subprocess, 'run', lambda *args, **kwargs: subprocess.CompletedProcess([], 1, b'', b''))
    plan = cache._archive_reviewed_native(owned.root, group, None)
    unknown = put(derived / 'Index.noindex/diagnostic.dia')
    with pytest.raises(cache.CacheError, match='unrecognized'):
        cache._archive_reviewed_native(owned.root, group, plan['token'])
    assert unknown.read_bytes()
    unknown.rename(owner / 'diagnostic.dia')
    hardlink = owner / 'duplicate'
    os.link(a, hardlink)
    with pytest.raises(cache.CacheError, match='shared'):
        cache._archive_reviewed_native(owned.root, group, plan['token'])
    hardlink.unlink()
    a.write_bytes(b'IDXRchanged')
    with pytest.raises(cache.CacheError, match='token'):
        cache._archive_reviewed_native(owned.root, group, plan['token'])
    plan = cache._archive_reviewed_native(owned.root, group, None)
    archive = Path(plan['archive'])
    previous = {p: (p.stat().st_ino, p.read_bytes()) for p in (a, b)}
    # Resume a partially completed same-filesystem move with the same plan.
    archive.mkdir(); (archive / 'plan.json').write_text(json.dumps({k: v for k, v in plan.items() if k not in ('status', 'token')}))
    (derived / 'Index.noindex').rename(archive / 'Index.noindex')
    done = cache._archive_reviewed_native(owned.root, group, plan['token'])
    assert done['status'] == 'RELEASED' and cache.check_budget(owned.root)['groups'] == []
    for path, identity in previous.items():
        moved = archive / path.relative_to(derived)
        assert not path.exists() and (moved.stat().st_ino, moved.read_bytes()) == identity
    assert preserved.exists() and (owner / 'diagnostic.dia').exists()


def test_successful_standalone_xcode_archive_binds_its_own_receipt(owned, monkeypatch):
    owner = owned.root / 'tests_evidence/standalone-native'
    derived = owner / 'DerivedData'
    session = owned.acquire('native', label='standalone-native', native_roots=[derived])
    leaf = put(derived / 'Index.noindex/DataStore/v5/records/AB/Header+Category.h-123AB', b'IDXRfixture')
    product = put(derived / 'Build/Products/Debug/example.app/Contents/MacOS/example', b'fixture')
    session.finish(success=True)
    cache._cli(['--root', str(owned.root), 'clear', '--apply'])
    receipt = {'scope': 'native_development_NOT_user_acceptance', 'status': 'PASS_NATIVE_DEVELOPMENT_ONLY',
               'xcode_build': 'PASS', 'finished_at': 'test',
               'compiler_cache': {'id': session.identifier, 'status': 'IDLE'},
               'steps': [{'name': 'xcode_build', 'status': 'PASS', 'exit_code': 0}]}
    record = put(owner / 'result.json', json.dumps(receipt).encode())
    put(owner / 'Build.xcresult/Info.plist')
    def exited(pid, signal):
        raise ProcessLookupError()
    monkeypatch.setattr(cache.os, 'kill', exited)
    monkeypatch.setattr(cache.subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 1, b'', b''))
    plan = cache._archive_reviewed_native(owned.root, session.identifier, None)
    receipt['steps'][0]['exit_code'] = 65
    record.write_text(json.dumps(receipt))
    with pytest.raises(cache.CacheError, match='standalone'):
        cache._archive_reviewed_native(owned.root, session.identifier, plan['token'])
    receipt['steps'][0]['exit_code'] = 0
    record.write_text(json.dumps(receipt))
    done = cache._archive_reviewed_native(owned.root, session.identifier, plan['token'])
    assert (Path(done['archive']) / leaf.relative_to(derived)).read_bytes() == b'IDXRfixture'
    assert product.read_bytes() == b'fixture'


def test_review_archive_follows_current_committed_parent_and_borrowed_child(owned, monkeypatch):
    root = owned.root
    owner = root / 'tests_evidence/prepare'
    workspace = owner / 'workspace'
    child = workspace / 'tests_evidence/native/result.json'
    derived = child.parent / 'DerivedData'
    workspace.mkdir(parents=True)
    session = owned.acquire('native', label='prepare', native_roots=[derived], authorized_workspaces=[workspace])
    data = put(derived / 'CompilationCache.noindex/generic/v1.1/data.v1', bytes.fromhex('53ba7ada01000000'))
    app_data = put(derived / 'Build/Products/Debug/unit.app/Contents/Info.plist')
    session.finish(success=True)
    clear(owned)
    def write(path, obj):
        return put(path, json.dumps(obj).encode())
    write(child, {'status': 'PASS_NATIVE_DEVELOPMENT_ONLY', 'source_identity': 'synthetic',
                  'compiler_cache': {'id': session.identifier, 'status': 'BORROWED_PARENT_LEASE'}})
    receipt = write(owner / 'result.json', {'scope': 'offline_local_test_build_preparation_not_publication',
        'status': 'PASS_OFFLINE_NATIVE_AND_LOCAL_TEST_BUILD_PREPARED', 'source_identity': 'synthetic',
        'compiler_cache': {'id': session.identifier, 'status': 'IDLE'}, 'native_evidence': str(child),
        'source_snapshot_root': str(workspace)})
    publication = {'scope': 'local_test_app_publication_only', 'status': 'PASS_LOCAL_TEST_BUILD',
        'metadata': 'COMMITTED', 'preparation_evidence': str(receipt), 'source_identity': 'synthetic',
        'evidence_sha256': {str(p.relative_to(root)): cache.hashlib.sha256(p.read_bytes()).hexdigest()
                            for p in [receipt, child]}}
    def missing(pid, signal):
        raise ProcessLookupError()
    monkeypatch.setattr(cache.os, 'kill', missing)
    monkeypatch.setattr(cache.subprocess, 'run', lambda *args, **kwargs: subprocess.CompletedProcess([], 1, b'', b''))
    metadata = write(root / 'TestBuild/build-info.json', dict(publication, metadata='NOT_COMMITTED'))
    with pytest.raises(cache.CacheError, match='receipts'):
        cache._archive_reviewed_native(root, session.identifier, None)
    write(metadata, publication)
    original_inode = data.stat().st_ino
    plan = cache._archive_reviewed_native(root, session.identifier, None)
    original = child.read_bytes()
    child.write_bytes(original + b' ')
    with pytest.raises(cache.CacheError, match='receipts'):
        cache._archive_reviewed_native(root, session.identifier, plan['token'])
    assert data.stat().st_ino == original_inode
    child.write_bytes(original)
    done = cache._archive_reviewed_native(root, session.identifier, plan['token'])
    assert done['status'] == 'RELEASED' and not data.exists() and app_data.exists()
    assert (Path(done['archive']) / data.relative_to(derived)).stat().st_ino == original_inode
    assert json.loads(metadata.read_bytes()) == publication


def test_postbuild_exit_requires_same_build_all_processes_and_quiet_group(owned, monkeypatch):
    root = owned.root
    owner = root / 'tests_evidence/launch'
    derived = root / 'tests_evidence/build/DerivedData'
    data_path = derived / 'CompilationCache.noindex/generic/lock'
    first = owned.acquire('native', label='build', native_roots=[derived])
    put(data_path, b'')
    first.finish(success=True)
    session = owned.acquire('native', label='launch', native_roots=[derived])
    assert session.identifier == first.identifier
    session.finish(success=False)
    def write(path, data):
        return put(path, json.dumps(data).encode())
    group = session.identifier
    product = put(derived / 'Build/Products/Debug/unit.app/Contents/MacOS/unit')
    put(derived.parent / 'Build.xcresult/Info.plist')
    build = {'scope': 'native_development_NOT_user_acceptance', 'status': 'PASS_NATIVE_DEVELOPMENT_ONLY',
        'xcode_build': 'PASS', 'finished_at': 'unit', 'compiler_cache': {'id': group, 'status': 'IDLE'}}
    write(derived.parent / 'result.json', build)
    write(owner / 'result.json', {'status': 'FAIL', 'executable': str(product), 'pid': 123, 'initial_child_pids': ['124'],
        'remaining_children': ['124'], 'app_exit_code': 0, 'quit_request': 'true',
        'events': [{'event': s} for s in ['sidecar_ready','sidecar_stopped','app_terminate']]})
    path = root / 'tests_evidence/followup/result.json'
    proof = {'raw':'../launch/result.json', 'ready':True, 'app_terminate':True, 'app_exit':0,
             'pids': {'123':'exited','124':'exited'}}
    def exited(pid, signal):
        raise ProcessLookupError()
    monkeypatch.setattr(cache.os, 'kill', exited)
    monkeypatch.setattr(cache.os, 'killpg', lambda pid, signal: None)
    monkeypatch.setattr(cache.subprocess, 'run', lambda *args, **kwargs: subprocess.CompletedProcess([], 1, b'', b''))
    write(path, proof)
    with pytest.raises(cache.CacheError, match='still present'):
        cache._archive_reviewed_native(root, group, None, path)
    monkeypatch.setattr(cache.os, 'killpg', exited)
    write(path, dict(proof, pids={'123':'exited'}))
    with pytest.raises(cache.CacheError, match='terminal evidence'):
        cache._archive_reviewed_native(root, group, None, path)
    write(path, proof)
    plan = cache._archive_reviewed_native(root, group, None, path)
    assert data_path.exists()
    done = cache._archive_reviewed_native(root, group, plan['token'], path)
    assert done['status'] == 'RELEASED' and product.exists() and not data_path.exists()


def test_review_swift_services_crash_requires_matching_termination_and_private_cache(owned, monkeypatch):
    session = owned.acquire()
    cache_root = Path(session.module_cache)
    pcm = put(cache_root / 'AABB/Foo-123ABC.pcm', bytes.fromhex('cffaedfe0c000001') + b'fixture')
    put(cache_root / 'Foundation-234ABC.swiftmodule', b'---\npath: fixture')
    put(cache_root / 'modules.timestamp', b'')
    session.uncertain = True
    closed = session.finish(success=False)
    group = session.identifier
    registry = cache._read(owned.root)['groups'][group]
    parent = registry['pid']
    child = parent + 99
    owner = Path(registry['owner'])
    exe = put(owner / 'scratch/services-checks')
    log = put(owner / 'services_behavior.log', b'Fatal error: unit test fixture')
    receipt = put(owner / 'result.json', json.dumps({
        'scope': 'Foundation_Combine_request_behavior_NOT_Xcode_or_UI', 'status': 'FAIL', 'behavior_status': 'FAIL',
        'compiler_cache': closed, 'started_at': '2026-01-01T01:00:00+00:00',
        'finished_at': '2026-01-01T01:03:00+00:00', 'steps': [
            {'name': 'services_compile', 'exit_code': 0, 'command': ['swiftc','-module-cache-path',str(cache_root),'-o',str(exe)]},
            {'name': 'services_behavior', 'exit_code': -5, 'command': [str(exe)], 'log': log.name}]}).encode())
    before = receipt.read_bytes()
    fake_home = owned.root.parent / 'fixture-home'
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: fake_home))
    uuid = '11111111-2222-3333-4444-555555555555'
    header = {'app_name': exe.name, 'slice_uuid': uuid}
    crash = {'pid': child, 'parentPid': parent, 'procName': exe.name,
             'procLaunch': '2026-01-01 01:01:00.0000 +0000', 'captureTime': '2026-01-01 01:02:00.0000 +0000',
             'termination': {'namespace': 'SIGNAL', 'code': 5}, 'exception': {'signal': 'SIGTRAP'},
             'usedImages':[{'name':exe.name,'uuid':uuid}]}
    proof = fake_home / 'Library/Logs/DiagnosticReports/services-checks-fixture.ips'
    def ips(**overrides):
        return put(proof, (json.dumps(header)+'\n'+json.dumps(dict(crash, **overrides))).encode())
    def process(argv, **kwargs):
        if argv[0] == '/usr/bin/dwarfdump':
            return subprocess.CompletedProcess(argv,0,f'UUID: {uuid} (arm64) {exe}\n','')
        assert argv[0] == '/usr/sbin/lsof'
        return subprocess.CompletedProcess(argv,1,b'',b'')
    monkeypatch.setattr(cache.subprocess, 'run', process)
    checked = []
    monkeypatch.setattr(cache, '_require_exited', lambda pid: checked.append(pid))
    review = lambda token=None: cache._archive_reviewed_native(owned.root,group,token,proof)
    ips(parentPid=child)
    with pytest.raises(cache.CacheError, match='termination'):
        review()
    ips(usedImages=[{'name':exe.name,'uuid':'not-the-binary'}])
    with pytest.raises(cache.CacheError, match='UUID'):
        review()
    ips()
    unknown = put(cache_root / 'unclassified.dia')
    with pytest.raises(cache.CacheError, match='unrecognized'):
        review()
    unknown.unlink()
    plan = review()
    assert set(checked) == {child,parent}
    with log.open('ab') as stream: stream.write(b' additional failure evidence')
    with pytest.raises(cache.CacheError, match='token'):
        review(plan['token'])
    plan = review()
    result = review(plan['token'])
    assert result['status']=='RELEASED' and result['verified_leaves']==3
    assert (Path(result['archive']) / 'module-cache'/pcm.relative_to(cache_root)).is_file()
    assert receipt.read_bytes()==before and exe.is_file() and log.is_file() and proof.is_file()
