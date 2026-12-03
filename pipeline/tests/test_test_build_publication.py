"""Publication transactions over owned synthetic Apps; native tools are explicit doubles."""
from pathlib import Path
import hashlib
import json
import os
import plistlib
import shutil
import sys
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
import publish_test_build as publisher


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def bytes_tree(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob('*') if path.is_file()}


def make_app(path, build, identity, source):
    (path / 'Contents/MacOS').mkdir(parents=True)
    (path / 'Contents/MacOS/yt2zh').write_bytes(('synthetic executable ' + str(build)).encode())
    (path / 'Contents/Info.plist').write_bytes(plistlib.dumps({'CFBundleIdentifier': 'com.yt2zh.app',
        'CFBundleVersion': str(build), 'CFBundleShortVersionString': '0.7.0', 'YT2ZHSourceIdentity': identity}))
    for name in ('python-runtime', 'alignment-runtime'):
        package = path / 'Contents/Resources' / name / 'lib/python3.13/site-packages/yt2zh'
        package.mkdir(parents=True)
        (package / '__init__.py').write_text(source)


@pytest.fixture
def publication(tmp_path, monkeypatch):
    root = (tmp_path / 'project').resolve()
    root.mkdir()
    files = {'app/project.yml': 'CURRENT_PROJECT_VERSION: "80"', 'app/Package.swift': '// source',
             'pipeline/pyproject.toml': '[project]\nname="synthetic"', 'app/yt2zh/App.swift': '// frozen Swift',
             'pipeline/yt2zh/__init__.py': '# current source', 'pipeline/tests/test_fixture.py': '# inventory fixture',
             'runtime/licenses/material/LICENSE': 'original material'}
    for relative, value in files.items():
        path = root / relative; path.parent.mkdir(parents=True, exist_ok=True); path.write_text(value)
    identity = publisher.native.current_identity(root)
    evidence = root / 'tests_evidence'
    automatic = evidence / 'automated/result.json'
    checks = [{'name': name, 'status': 'PASS'} for name in
        ('existing_source_checks', 'swift_core_tests', 'swift_core_inventory', 'swift_request_lifecycle',
         'swift_request_lifecycle_evidence', 'python_full', 'python_full_counts', 'source_identity_unchanged')]
    totals = {'tests': 1, 'failures': 0, 'errors': 0, 'skipped': 0}
    for row in checks:
        if row['name'] == 'python_full_counts': row['totals'] = totals
        if row['name'] in ('swift_core_inventory', 'swift_request_lifecycle_evidence'): row['tests'] = 1
    write_json(automatic, {'status': 'PASS_AUTOMATED_ONLY', 'mode': 'full_automated', 'source_identity': identity, 'checks': checks})
    write_json(automatic.parent / 'python-full/result.json', {'status': 'PASS', 'ok': True, 'scope': 'full_python_suite',
        'totals': totals, 'results': [{'file': 'test_fixture.py', 'exit_code': 0}]})
    (automatic.parent / 'python-full/test_fixture.xml').write_text(
        '<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="fixture"/></testsuite></testsuites>')
    prepared_report = evidence / 'prepare/result.json'
    workspace = prepared_report.parent / 'workspace'
    mapping = publisher.preparation.snapshot_map(root)
    for relative in mapping:
        target = workspace / relative; target.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(root / relative, target)
    native_output = workspace / 'tests_evidence/native'
    native_path = native_output / 'result.json'
    write_json(native_path, {'status': 'PASS_NATIVE_DEVELOPMENT_ONLY', 'scope': 'native_development_NOT_user_acceptance',
        'source_identity': identity, 'xcode_build': 'PASS', 'native_ui': 'NOT_RUN',
        'steps': [{'name': name, 'exit_code': 0} for name in ('toolchain', 'xcodegen', 'xcode_build')]})
    (native_output / 'xcode_build.log').write_text('synthetic native command double\n** BUILD SUCCEEDED **\n')
    (native_output / 'Build.xcresult').mkdir()
    product = native_output / 'DerivedData/Build/Products/Release/yt2zh.app'
    prepared = root / 'TestBuild/Prepared/yt2zh-build80.app'
    target = root / 'TestBuild/yt2zh.app'
    previous = root / 'TestBuild/yt2zh-previous-build78-retained.app'
    for path, build, source_identity, source in ((product, 80, identity, '# current source'),
            (prepared, 80, identity, '# current source'), (target, 79, '9' * 64, '# old source'),
            (previous, 78, '8' * 64, '# older source')):
        make_app(path, build, source_identity, source)
    signing_path = prepared_report.parent / 'signing.json'
    write_json(signing_path, {'status': 'PASS_ADHOC_DEVELOPMENT_ONLY', 'signature': 'ADHOC_VERIFIED',
        'source_identity': identity, 'app': str(product), 'sidecar': {'native': {'status': 'PASS_NATIVE_SMOKE_ONLY', 'macho_files': 1}},
        'alignment': {'native': {'status': 'PASS_NATIVE_SMOKE_ONLY', 'macho_files': 1}}})
    release_log = prepared_report.parent / 'release_build.log'
    release_log.write_text('synthetic Release command double\n** BUILD SUCCEEDED **\n')
    release_bundle = prepared_report.parent / 'Release.xcresult'
    release_bundle.mkdir()
    executable = publisher._sha(prepared / 'Contents/MacOS/yt2zh')
    write_json(prepared_report, {'status': 'PASS_OFFLINE_NATIVE_AND_LOCAL_TEST_BUILD_PREPARED', 'build': '80',
        'source_identity': identity, 'package': str(prepared), 'source_snapshot_root': str(workspace), 'source_snapshot_map': mapping,
        'automated_evidence': str(automatic), 'automated_sha256': publisher._sha(automatic),
        'native_evidence': str(native_path), 'native_evidence_sha256': publisher._sha(native_path),
        'signing_evidence': str(signing_path), 'signing_sha256': publisher._sha(signing_path), 'release_xcresult': str(release_bundle),
        'app_launch': 'NOT_RUN', 'native_ui': 'NOT_RUN', 'models': 'NOT_RUN',
        'package_checks': [{'app': str(path), 'executable_sha256': executable} for path in (product, prepared)],
        'steps': [{'name': 'release_build', 'exit_code': 0, 'log': str(release_log), 'argv': ['/usr/bin/xcodebuild',
            '-configuration', 'Release', '-derivedDataPath', str(native_output / 'DerivedData'), '-resultBundlePath', str(release_bundle)]}]})
    sources = publisher._python_sources(root / 'pipeline/yt2zh')
    driver = evidence / 'package/driver.py'; driver.parent.mkdir(); driver.write_text('# synthetic driver')
    packaged = driver.parent / 'result.json'
    write_json(packaged, {'status': publisher.PACKAGED_STATUS, 'package': str(prepared), 'build': '80',
        'source_identity': identity, 'source_identity_after': identity, 'production_source_map': sources,
        'production_python_files': len(sources), 'runtimes': {name: str(prepared / 'Contents/Resources' / name)
            for name in ('python-runtime', 'alignment-runtime')}, 'checks': [{'name': 'synthetic', 'status': 'PASS'}],
        'commands': [{'argv': [str(prepared / 'Contents/Resources/python-runtime/bin/python3'), '-I', '-B', str(driver)], 'exit_code': 0}],
        'model_requests': 0, 'app_launch': 'NOT_RUN', 'native_ui': 'NOT_RUN_USER_DEFERRED',
        'driver_path': str(driver), 'driver_sha256': publisher._sha(driver)})
    old_sources = publisher._python_sources(target / 'Contents/Resources/python-runtime/lib/python3.13/site-packages/yt2zh')
    prior = {'status': 'PASS_LOCAL_TEST_BUILD', 'metadata': 'COMMITTED', 'fixed_app_replaced': True, 'package': str(target),
        'build': '79', 'source_identity': '9' * 64, 'previous_package': str(previous),
        'executable_sha256': publisher._sha(target / 'Contents/MacOS/yt2zh'), 'production_python_files': len(old_sources),
        'production_python_inventory_sha256': hashlib.sha256(json.dumps(old_sources, sort_keys=True).encode()).hexdigest()}
    write_json(root / 'TestBuild/build-info.json', prior)
    calls = {'budget': 0, 'swap': 0, 'verify': [], 'process': 0}
    def budget(*args, **kwargs): calls['budget'] += 1; return {'status': 'WITHIN_LIMITS'}
    monkeypatch.setattr(publisher.build_retention, 'check_limits', budget)
    monkeypatch.setattr(publisher.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(publisher.platform, 'machine', lambda: 'arm64')
    monkeypatch.setattr(publisher.subprocess, 'run', lambda *a, **k: pytest.fail('native process was not replaced by an explicit test double'))
    def verify(root, app, build, expected_identity, sources, expected_executable, output, label, *, current):
        calls['verify'].append(label)
        info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
        assert info['CFBundleVersion'] == build and info['YT2ZHSourceIdentity'] == expected_identity
        assert publisher._sha(app / 'Contents/MacOS/yt2zh') == expected_executable
        assert publisher._python_sources(app / 'Contents/Resources/python-runtime/lib/python3.13/site-packages/yt2zh') == sources
        return {'label': label, 'app': str(app), 'signature_exit_code': 0, 'executable_sha256': expected_executable}
    monkeypatch.setattr(publisher, '_verify_package', verify)
    def processes(report):
        calls['process'] += 1
        report['process_checks'].append({'matching_app_processes': [], 'scope': 'explicit test double'})
        return False
    monkeypatch.setattr(publisher, '_process_check', processes)
    def exchange(fd, first, second):
        calls['swap'] += 1
        base = root / 'TestBuild'; temporary = base / ('.test-exchange-' + uuid.uuid4().hex)
        os.rename(base / first, temporary); os.rename(base / second, base / first); os.rename(temporary, base / second)
    monkeypatch.setattr(publisher, '_swap', exchange)
    arguments = dict(prepared_report=prepared_report, automated=automatic, packaged_evidence=packaged,
                     output=evidence / 'publish80')
    return root, arguments, calls, prior


def test_plan_is_read_only_and_never_checks_processes_or_signatures(publication):
    root, arguments, calls, _ = publication
    before = bytes_tree(root)
    report = publisher.publish(root, **arguments)
    assert report['status'] == 'PLAN_ONLY' and not arguments['output'].exists()
    assert before == bytes_tree(root) and calls['budget'] == 1 and calls['verify'] == [] and calls['process'] == 0


@pytest.mark.parametrize('fault', ['source', 'full_gate', 'release_binding', 'package_driver'])
def test_evidence_mismatch_is_rejected_before_any_publication_write(publication, fault):
    root, arguments, calls, _ = publication
    if fault == 'source': (root / 'pipeline/yt2zh/__init__.py').write_text('# changed')
    elif fault == 'full_gate':
        data = json.loads(arguments['automated'].read_text()); data['mode'] = 'quick'; write_json(arguments['automated'], data)
    elif fault == 'release_binding':
        data = json.loads(arguments['prepared_report'].read_text()); data['steps'][0]['argv'][2] = 'Debug'; write_json(arguments['prepared_report'], data)
    else:
        (arguments['packaged_evidence'].parent / 'driver.py').write_text('# changed')
    before = bytes_tree(root)
    with pytest.raises(publisher.PublicationError): publisher.publish(root, **arguments, execute=True)
    assert before == bytes_tree(root) and calls['swap'] == calls['process'] == 0 and not arguments['output'].exists()


def test_success_backs_up_previous_then_commits_metadata_last(publication, monkeypatch):
    root, arguments, calls, prior = publication
    original_commit = publisher._commit_metadata
    target = root / 'TestBuild/yt2zh.app'
    old_tree = publisher._tree(target)
    previous = Path(prior['previous_package'])
    previous_tree = publisher._tree(previous)
    def commit(path, report, fd):
        assert json.loads(path.read_text()) == prior
        assert plistlib.loads((target / 'Contents/Info.plist').read_bytes())['CFBundleVersion'] == '80'
        assert publisher._tree(Path(report['previous_package'])) == old_tree
        assert publisher._tree(Path(report['swapped_previous_package'])) == old_tree
        assert publisher._tree(previous) == previous_tree
        original_commit(path, report, fd)
    monkeypatch.setattr(publisher, '_commit_metadata', commit)
    report = publisher.publish(root, **arguments, execute=True)
    assert report['status'] == 'PASS_LOCAL_TEST_BUILD' and report['metadata'] == 'COMMITTED'
    assert json.loads((root / 'TestBuild/build-info.json').read_text()) == report
    assert calls['budget'] == 1 and calls['swap'] == 1 and calls['process'] == 2
    assert any(row['label'] == 'backup79' for row in report['package_checks'])
    assert previous.exists() and Path(report['prepared_package']).exists() and Path(report['swapped_previous_package']).exists()


@pytest.mark.parametrize('when', [1, 2])
def test_running_app_before_either_boundary_never_exchanges(publication, monkeypatch, when):
    root, arguments, calls, prior = publication
    old_tree = publisher._tree(root / 'TestBuild/yt2zh.app')
    def running(report):
        calls['process'] += 1
        return calls['process'] == when
    monkeypatch.setattr(publisher, '_process_check', running)
    report = publisher.publish(root, **arguments, execute=True)
    assert report['status'] == 'FAIL' and not report['fixed_app_replaced'] and calls['swap'] == 0
    assert publisher._tree(root / 'TestBuild/yt2zh.app') == old_tree
    assert json.loads((root / 'TestBuild/build-info.json').read_text()) == prior


def test_backup_copy_failure_preserves_current_metadata_and_partial_scene(publication, monkeypatch):
    root, arguments, calls, prior = publication
    copy = publisher.shutil.copytree
    old_tree = publisher._tree(root / 'TestBuild/yt2zh.app')
    def fail_backup(source, destination, *args, **kwargs):
        if Path(destination).name.startswith('yt2zh-previous-build79-'):
            Path(destination).mkdir(); (Path(destination) / 'partial').write_text('retained')
            raise OSError('synthetic backup failure')
        return copy(source, destination, *args, **kwargs)
    monkeypatch.setattr(publisher.shutil, 'copytree', fail_backup)
    report = publisher.publish(root, **arguments, execute=True)
    assert report['status'] == 'FAIL' and calls['swap'] == 0
    assert publisher._tree(root / 'TestBuild/yt2zh.app') == old_tree
    assert json.loads((root / 'TestBuild/build-info.json').read_text()) == prior
    assert (Path(report['previous_package']) / 'partial').read_text() == 'retained'


def test_post_exchange_verification_failure_safely_swaps_back(publication, monkeypatch):
    root, arguments, calls, prior = publication
    original = publisher._verify_package
    old_tree = publisher._tree(root / 'TestBuild/yt2zh.app')
    def fail_published(*args, **kwargs):
        if args[-1] == 'published80': raise publisher.PublicationError('synthetic published verification failure')
        return original(*args, **kwargs)
    monkeypatch.setattr(publisher, '_verify_package', fail_published)
    report = publisher.publish(root, **arguments, execute=True)
    assert report['status'] == 'FAIL' and report['rollback'] == 'SWAPPED_BACK_VERIFIED_79'
    assert not report['fixed_app_replaced'] and calls['swap'] == 2
    assert publisher._tree(root / 'TestBuild/yt2zh.app') == old_tree
    assert json.loads((root / 'TestBuild/build-info.json').read_text()) == prior


def test_metadata_commit_failure_before_replace_rolls_back(publication, monkeypatch):
    root, arguments, calls, prior = publication
    monkeypatch.setattr(publisher, '_commit_metadata', lambda *args: (_ for _ in ()).throw(OSError('synthetic metadata failure')))
    report = publisher.publish(root, **arguments, execute=True)
    assert report['rollback'] == 'SWAPPED_BACK_VERIFIED_79' and calls['swap'] == 2
    assert json.loads((root / 'TestBuild/build-info.json').read_text()) == prior


def test_uncertain_metadata_after_replace_never_blindly_rolls_back(publication, monkeypatch):
    root, arguments, calls, _ = publication
    commit = publisher._commit_metadata
    def uncertain(path, report, fd):
        commit(path, report, fd)
        raise OSError('synthetic durability uncertainty after metadata replace')
    monkeypatch.setattr(publisher, '_commit_metadata', uncertain)
    report = publisher.publish(root, **arguments, execute=True)
    assert report['status'] == 'FAIL' and report['rollback'] == 'DEFERRED_PRESERVED_ALL_PACKAGES' and calls['swap'] == 1
    assert report['fixed_app_replaced'] and Path(report['previous_package']).exists()
    assert plistlib.loads((root / 'TestBuild/yt2zh.app/Contents/Info.plist').read_bytes())['CFBundleVersion'] == '80'


def test_concurrent_writer_and_existing_outputs_are_zero_write(publication, monkeypatch):
    root, arguments, _, _ = publication
    original = publisher.fcntl.flock
    monkeypatch.setattr(publisher.fcntl, 'flock', lambda *a: (_ for _ in ()).throw(BlockingIOError('owned')))
    before = bytes_tree(root)
    with pytest.raises(publisher.PublicationError): publisher.publish(root, **arguments, execute=True)
    assert before == bytes_tree(root) and not arguments['output'].exists()
    monkeypatch.setattr(publisher.fcntl, 'flock', original)
    arguments['output'].mkdir()
    with pytest.raises(publisher.PublicationError): publisher.publish(root, **arguments, execute=True)


def test_app_tree_rejects_external_and_unresolved_links_without_following(publication, tmp_path):
    root, _, _, _ = publication
    app = root / 'TestBuild/Prepared/yt2zh-build80.app'
    outside = tmp_path / 'outside'; outside.write_text('protected')
    link = app / 'outside'
    link.symlink_to(outside)
    with pytest.raises(publisher.PublicationError): publisher._tree(app)
    link.unlink(); link.symlink_to(tmp_path / 'absent')
    with pytest.raises(publisher.PublicationError): publisher._tree(app)
    assert outside.read_text() == 'protected'
