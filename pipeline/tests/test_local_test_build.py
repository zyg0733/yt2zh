"""Modern offline preparation boundaries; native/build operations are explicit doubles."""
from pathlib import Path
import json
import os
import plistlib
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
import local_test_build as local


@pytest.fixture
def preparation(tmp_path, monkeypatch):
    root = (tmp_path / 'project').resolve()
    root.mkdir()
    files = {'app/project.yml': 'CURRENT_PROJECT_VERSION: "80"\n', 'app/Package.swift': '// fixture',
             'pipeline/pyproject.toml': '[project]\nname="fixture"\n',
             'app/yt2zh/Main.swift': '// frozen source', 'pipeline/yt2zh/__init__.py': '# frozen',
             'tools/native_development.py': '# mock invocation target',
             'app/yt2zh/Assets.xcassets/icon.bin': 'ordinary resource',
             'pipeline/yt2zh/resources/fixture.txt': 'ordinary package resource',
             'runtime/licenses/fixture/LICENSE': 'original license bytes'}
    for name, raw in files.items():
        path = root / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_text(raw)
    for name in ('runtime.lock.json', 'alignment.runtime.lock.json'):
        (root / 'runtime' / name).write_bytes((ROOT / 'runtime' / name).read_bytes())
    (root / 'TestBuild').mkdir()
    cache, alignment = root / 'cache', root / 'alignment-input'
    cache.mkdir(); alignment.mkdir()
    python = root / '.venv/bin/python'
    xcodegen = root / '.build-tools/pinned/bin/xcodegen'
    for path in (python, xcodegen):
        path.parent.mkdir(parents=True, exist_ok=True); path.write_text('#!/bin/sh\nexit 99\n'); path.chmod(0o755)
    identity = local.native.current_identity(root)
    gate = root / 'full.json'
    gate.write_text(json.dumps({'status': 'PASS_AUTOMATED_ONLY', 'mode': 'full_automated',
        'source_identity': identity, 'checks': [{'name': 'explicit fixture gate', 'status': 'PASS'}]}))
    monkeypatch.setattr(local.build_retention, 'check_limits', lambda *a, **k: {'status': 'WITHIN_LIMITS'})
    monkeypatch.setattr(local.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(local.platform, 'machine', lambda: 'arm64')
    arguments = dict(build=80, expected_source_identity=identity, automated=gate,
                     output=root / 'tests_evidence/prepare80', cache=cache, alignment_source=alignment,
                     xcodegen=xcodegen, python=python)
    return root, arguments


def tree_files(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob('*') if path.is_file()}


def test_plan_is_read_only_and_binds_complete_source_and_ordinary_resources(preparation, monkeypatch):
    root, args = preparation
    before = tree_files(root)
    monkeypatch.setattr(local, 'run_command', lambda *a, **k: pytest.fail('plan executed a tool'))
    value = local.prepare(root, **args)
    assert value['status'] == 'PLAN_ONLY' and value['steps'] == []
    assert 'app/yt2zh/Assets.xcassets/icon.bin' in value['source_snapshot_map']
    assert 'pipeline/yt2zh/resources/fixture.txt' in value['source_snapshot_map']
    assert 'runtime/licenses/fixture/LICENSE' in value['source_snapshot_map']
    assert before == tree_files(root) and not args['output'].exists()


@pytest.mark.parametrize('fault', ['identity', 'gate', 'relative_output', 'existing_output', 'project_build'])
def test_invalid_freeze_or_destination_stops_before_creating_evidence(preparation, monkeypatch, fault):
    root, args = preparation
    if fault == 'identity': args['expected_source_identity'] = '0' * 64
    elif fault == 'gate':
        value = json.loads(args['automated'].read_text()); value['mode'] = 'quick'; args['automated'].write_text(json.dumps(value))
    elif fault == 'relative_output': args['output'] = Path('tests_evidence/new')
    elif fault == 'existing_output': args['output'].mkdir(parents=True)
    else: args['build'] = 81
    before = tree_files(root)
    monkeypatch.setattr(local, 'run_command', lambda *a, **k: pytest.fail('invalid preflight executed'))
    with pytest.raises(local.PreparationError): local.prepare(root, **args, execute=True)
    assert before == tree_files(root)
    if fault != 'existing_output': assert not args['output'].exists()


def test_symlinked_output_and_exceeded_retention_are_zero_write(preparation, tmp_path, monkeypatch):
    root, args = preparation
    alias = root / 'tests_evidence'
    elsewhere = tmp_path / 'outside'; elsewhere.mkdir()
    alias.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(local.PreparationError): local.prepare(root, **args)
    assert list(elsewhere.iterdir()) == []
    alias.unlink()
    monkeypatch.setattr(local.build_retention, 'check_limits', lambda *a, **k: {'status': 'LIMIT_EXCEEDED'})
    with pytest.raises(local.PreparationError): local.prepare(root, **args, execute=True)
    assert not args['output'].exists()


def test_isolated_tool_bootstrap_imports_only_explicit_sibling_and_preserves_argv(tmp_path):
    workspace = tmp_path / 'work space'
    tools = workspace / 'tools'; tools.mkdir(parents=True)
    (tools / 'sibling.py').write_text('VALUE="explicit sibling"\n')
    (tools / 'probe.py').write_text('import json,sys,sibling\nprint(json.dumps([sibling.VALUE,sys.argv]))\n')
    argv = local.tool_command(Path(sys.executable), workspace, 'probe.py', '--mode', 'build')
    value = subprocess.run(argv, capture_output=True, text=True, timeout=10, env={'PATH': '/usr/bin:/bin'})
    assert value.returncode == 0, value.stderr
    payload = json.loads(value.stdout)
    assert payload == ['explicit sibling', [str(tools / 'probe.py'), '--mode', 'build']]
    assert argv[1:4] == ['-I', '-B', '-c']


def command_double(preparation, monkeypatch, *, fail=None):
    root, args = preparation
    calls = []
    def execute(name, arguments, cwd, environment, output, steps, timeout=600, *, pass_fds=()):
        claim = json.loads(environment[local.compiler_cache.LEASE_ENV])
        assert pass_fds == (claim['fd'],)
        held = os.fstat(claim['fd'])
        expected = (root / 'build/compiler-cache/groups' / claim['id'] / 'lease.lock').stat()
        assert (held.st_dev, held.st_ino) == (expected.st_dev, expected.st_ino)
        calls.append((name, arguments, cwd, dict(environment)))
        (output / (name + '.log')).write_text('Explicit subprocess double, NOT actual native execution.\n')
        steps.append({'name': name, 'argv': arguments, 'exit_code': 1 if name == fail else 0})
        if name == fail: raise local.PreparationError(name + ' injected failure')
        if name == 'native_debug':
            path = output / 'workspace/tests_evidence/native/result.json'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({'status': 'PASS_NATIVE_DEVELOPMENT_ONLY', 'source_identity': args['expected_source_identity'],
                                       'xcode_build': 'PASS', 'native_ui': 'NOT_RUN', 'test_double': True}))
        if name == 'release_build':
            app = Path(arguments[arguments.index('-derivedDataPath') + 1]) / 'Build/Products/Release/yt2zh.app'
            (app / 'Contents/MacOS').mkdir(parents=True)
            (app / 'Contents/MacOS/yt2zh').write_bytes(b'EXPLICIT MOCK EXECUTABLE')
            (app / 'Contents/Info.plist').write_bytes(plistlib.dumps({'CFBundleVersion': '80',
                'CFBundleShortVersionString': '0.7.0', 'CFBundleIdentifier': 'com.yt2zh.app'}, fmt=plistlib.FMT_BINARY))
        if name == 'ad_hoc_sign':
            product = output / 'workspace/tests_evidence/native/DerivedData/Build/Products/Release/yt2zh.app'
            assert plistlib.loads((product / 'Contents/Info.plist').read_bytes())['YT2ZHSourceIdentity'] == args['expected_source_identity']
            (output / 'signing.json').write_text(json.dumps({'status': 'PASS_ADHOC_DEVELOPMENT_ONLY',
                'source_identity': args['expected_source_identity'], 'test_double': True}))
    monkeypatch.setattr(local, 'run_command', execute)
    monkeypatch.setattr(local, 'verify_package', lambda app, *a: {'app': str(app), 'test_double': True})
    return calls


def test_mock_sequence_builds_each_configuration_once_and_never_mutates_active_resources(preparation, monkeypatch):
    root, args = preparation
    calls = command_double(preparation, monkeypatch)
    resources = root / 'app/yt2zh/Resources/python-runtime'
    resources.mkdir(parents=True); (resources / 'unchanged-marker').write_bytes(b'ACTIVE RESOURCE')
    before = tree_files(resources)
    result = local.prepare(root, **args, execute=True)
    assert result['status'] == 'PASS_OFFLINE_NATIVE_AND_LOCAL_TEST_BUILD_PREPARED'
    names = [call[0] for call in calls]
    assert names == ['cache_verify', 'runtime_build', 'stage_runtimes', 'native_debug', 'release_build',
                     'ad_hoc_sign', 'prepared_stage_signature', 'prepared_signature']
    native_command = next(call[1] for call in calls if call[0] == 'native_debug')
    assert native_command[-4:] == ['--mode', 'build', '--output', str(args['output'] / 'workspace/tests_evidence/native')]
    release = next(call[1] for call in calls if call[0] == 'release_build')
    assert release.count('Release') == 1 and 'CURRENT_PROJECT_VERSION=80' in release
    assert '-resultBundlePath' in release and release[-1] == 'build'
    assert '--allow-network' not in [argument for call in calls for argument in call[1]]
    assert before == tree_files(resources)
    for _, _, _, environment in calls:
        assert environment.get('HOME') == os.environ.get('HOME')
        assert environment['PATH'] == str(args['xcodegen'].parent) + ':/usr/bin:/bin:/usr/sbin:/sbin'
    assert result['native_evidence'] == str(args['output'] / 'workspace/tests_evidence/native/result.json')
    assert Path(result['package']).is_dir() and not (root / 'TestBuild/yt2zh.app').exists()
    assert local.native.current_identity(Path(result['source_snapshot_root'])) == args['expected_source_identity']
    stamp = result['info_source_stamp']
    assert stamp['changed'] and stamp['before_sha256'] != stamp['after_sha256']
    info = Path(result['package']) / 'Contents/Info.plist'
    before = info.read_bytes()
    already_bound = local.stamp_source_identity(Path(result['package']), 80, args['expected_source_identity'])
    assert not already_bound['changed'] and already_bound['before_sha256'] == already_bound['after_sha256']
    assert info.read_bytes() == before and info.read_bytes().startswith(b'bplist')


def test_native_failure_preserves_original_logs_and_stops_before_release_or_candidate(preparation, monkeypatch):
    root, args = preparation
    calls = command_double(preparation, monkeypatch, fail='native_debug')
    result = local.prepare(root, **args, execute=True)
    assert result['status'] == 'FAIL' and result['failed_workspace_retained']
    assert [call[0] for call in calls][-1] == 'native_debug'
    assert (args['output'] / 'native_debug.log').exists() and not Path(result['package']).exists()
    assert json.loads((args['output'] / 'result.json').read_text())['status'] == 'FAIL'
    with pytest.raises(local.PreparationError): local.prepare(root, **args, execute=True)


def test_copy_detects_source_change_and_retains_failed_workspace(preparation, monkeypatch):
    root, args = preparation
    original = local.shutil.copy2
    def changed(source, target, *a, **k):
        result = original(source, target, *a, **k)
        if source == root / 'app/yt2zh/Main.swift': source.write_text('// changed during snapshot')
        return result
    monkeypatch.setattr(local.shutil, 'copy2', changed)
    monkeypatch.setattr(local, 'run_command', lambda *a, **k: pytest.fail('changed snapshot executed native tool'))
    result = local.prepare(root, **args, execute=True)
    assert result['status'] == 'FAIL' and 'source changed' in result['reason']
    assert (args['output'] / 'workspace').is_dir()


def test_prepared_no_clobber_preserves_new_empty_target(tmp_path):
    source, target = tmp_path / 'stage.app', tmp_path / 'prepared.app'
    source.mkdir(); (source / 'original').write_bytes(b'signed candidate')
    target.mkdir()
    with pytest.raises(local.PreparationError): local.rename_no_replace(source, target)
    assert (source / 'original').read_bytes() == b'signed candidate' and list(target.iterdir()) == []


@pytest.mark.parametrize('field,value', [('CFBundleIdentifier', 'com.yt2zh.dev'),
    ('CFBundleShortVersionString', '0.6.0'), ('CFBundleVersion', '79'), ('YT2ZHSourceIdentity', 'b' * 64)])
def test_source_stamp_rejects_wrong_release_or_existing_source_identity(tmp_path, field, value):
    app = tmp_path / 'bad.app'; (app / 'Contents').mkdir(parents=True)
    info = {'CFBundleVersion': '80', 'CFBundleShortVersionString': '0.7.0',
            'CFBundleIdentifier': 'com.yt2zh.app', 'YT2ZHSourceIdentity': 'a' * 64}
    info[field] = value
    (app / 'Contents/Info.plist').write_bytes(plistlib.dumps(info))
    before = (app / 'Contents/Info.plist').read_bytes()
    with pytest.raises(local.PreparationError): local.stamp_source_identity(app, 80, 'a' * 64)
    with pytest.raises(local.PreparationError): local.verify_package(app, tmp_path / 'source', 80, 'a' * 64, {})
    assert (app / 'Contents/Info.plist').read_bytes() == before
    assert [path.name for path in (app / 'Contents').iterdir()] == ['Info.plist']
