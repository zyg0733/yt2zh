"""Execute distribution scripts with isolated tool doubles, never Apple services."""
from pathlib import Path
import os
import plistlib
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(sys.platform != 'darwin', reason='macOS distribution scripts use PlistBuddy')
DRIVER = r'''
uname() { echo Darwin; }
step() { echo "$1" >> "$TEST_LOG"; [[ "${FAIL_STEP:-}" != "$1" ]]; }
codesign() {
    case "$*" in
        *candidate.dmg*)
            case "$*" in *--force*) step dmg_signature ;; *) step dmg_signature_verify ;; esac ;;
        *payload*) step copy_signature ;;
        *) step app_signature ;;
    esac
}
spctl() {
    case "$*" in *candidate.dmg*) step dmg_gatekeeper ;;
    *) step app_gatekeeper ;; esac
}
xcrun() {
    if [[ "$1" == notarytool ]]; then
        step notary_submit
        case "${NOTARY_STATUS:-Accepted}" in
            malformed) echo not-a-plist ;;
            missing) printf '%s' '<plist version="1.0"><dict/></plist>' ;;
            *) printf '%s' "<plist version=\"1.0\"><dict><key>status</key><string>${NOTARY_STATUS:-Accepted}</string></dict></plist>" ;;
        esac
    elif [[ "$2" == staple ]]; then step staple
    else
        case "$*" in *candidate.dmg*) step dmg_ticket ;; *) step validate_ticket ;; esac
    fi
}
ditto() {
    step copy
    if [[ "$1" == -c ]]; then printf archive > "${@: -1}"
    else /bin/cp -R "$1" "$2"; fi
}
hdiutil() {
    if [[ "$1" == create ]]; then step image_create; printf image > "${@: -1}"
    else step image_verify; fi
}
build_python() { step runtime_check; }
link() {
    if [[ "${LATE_DESTINATION:-}" == yes ]]; then printf concurrent > "$2"; fi
    /bin/link "$1" "$2"
}
source "$0"
'''


def run_script(tmp_path, name='create_dmg.sh', *, changes=None):
    app = tmp_path / 'app'
    scripts = app / 'scripts'
    scripts.mkdir(parents=True)
    script = scripts / name
    script.write_bytes((ROOT / 'app/scripts' / name).read_bytes())
    bundle = app / 'build/Build/Products/Release/yt2zh.app'
    (bundle / 'Contents').mkdir(parents=True)
    (bundle / 'Contents/Info.plist').write_bytes(plistlib.dumps({'CFBundleShortVersionString': '0.7.0'}))
    log = tmp_path / 'calls.log'
    env = dict(os.environ, TEST_LOG=str(log), DEVELOPER_ID_APPLICATION='Developer ID Application: Test (TEST)',
               NOTARY_PROFILE='test-only-no-credential-access', BUILD_PYTHON='build_python')
    for key, value in (changes or {}).items():
        if value is None: env.pop(key, None)
        else: env[key] = value
    return app, script, log, env


def execute(script, env):
    return subprocess.run(['/bin/bash', '-c', DRIVER, str(script)], env=env,
                          capture_output=True, text=True, timeout=20)


@pytest.mark.parametrize('changes', [
    {'CONFIG': 'Debug'}, {'DEVELOPER_ID_APPLICATION': None}, {'NOTARY_PROFILE': None},
    {'DEVELOPER_ID_APPLICATION': '-'},
])
def test_distribution_requires_explicit_formal_configuration(tmp_path, changes):
    app, script, log, env = run_script(tmp_path, changes=changes)
    result = execute(script, env)
    assert result.returncode != 0
    assert not log.exists()
    assert not list((app / 'build').glob('dmg.*'))


@pytest.mark.parametrize('relative', [
    'build', 'build/Build', 'build/Build/Products', 'build/Build/Products/Release',
    'build/Build/Products/Release/yt2zh.app',
    'build/Build/Products/Release/yt2zh.app/Contents',
    'build/Build/Products/Release/yt2zh.app/Contents/Resources',
    'build/Build/Products/Release/yt2zh.app/Contents/Resources/python-runtime',
    'build/Build/Products/Release/yt2zh.app/Contents/Resources/alignment-runtime',
])
@pytest.mark.parametrize('broken', [False, True], ids=['existing-target', 'broken-target'])
def test_signing_rejects_linked_release_paths_before_any_tool(tmp_path, relative, broken):
    app, script, log, env = run_script(tmp_path, 'sign_notarize.sh')
    linked = app / relative
    linked.mkdir(parents=True, exist_ok=True)
    (linked / 'preserve-marker.txt').write_bytes(b'owned original fixture')
    external = tmp_path / 'outside-release-tree'
    linked.rename(external)
    target = tmp_path / 'missing-target' if broken else external
    linked.symlink_to(target, target_is_directory=True)
    original = {path.relative_to(external).as_posix(): path.read_bytes()
                for path in external.rglob('*') if path.is_file()}

    result = execute(script, env)

    assert result.returncode != 0
    assert '签名前拒绝链接路径' in result.stderr
    assert not log.exists()  # Includes runtime checks, signing and all Apple-service doubles.
    assert linked.is_symlink() and linked.readlink() == target
    assert {path.relative_to(external).as_posix(): path.read_bytes()
            for path in external.rglob('*') if path.is_file()} == original


@pytest.mark.parametrize('failure', [
    'app_signature', 'validate_ticket', 'app_gatekeeper', 'copy', 'copy_signature',
    'image_create', 'image_verify', 'dmg_signature', 'dmg_signature_verify',
    'notary_submit', 'staple', 'dmg_ticket', 'dmg_gatekeeper',
])
def test_dmg_failure_never_publishes_or_removes_other_work(tmp_path, failure):
    app, script, log, env = run_script(tmp_path, changes={'FAIL_STEP': failure})
    unrelated = app / 'build/dmg-staging'
    unrelated.mkdir(); (unrelated / 'keep').write_text('keep')
    result = execute(script, env)
    assert result.returncode != 0, result.stdout + result.stderr
    assert failure in log.read_text().splitlines()
    assert not (app / 'build/yt2zh-0.7.0.dmg').exists()
    assert (unrelated / 'keep').read_text() == 'keep'
    assert '已验证签名' not in result.stdout


@pytest.mark.parametrize('status', ['Invalid', 'In Progress', 'malformed', 'missing'])
@pytest.mark.parametrize('name', ['create_dmg.sh', 'sign_notarize.sh'])
def test_notary_exit_zero_without_acceptance_is_not_success(tmp_path, status, name):
    app, script, log, env = run_script(tmp_path, name, changes={'NOTARY_STATUS': status})
    result = execute(script, env)
    assert result.returncode != 0, result.stdout + result.stderr
    calls = log.read_text().splitlines()
    assert 'notary_submit' in calls and 'staple' not in calls
    assert list((app / 'build').glob('*/notary-result.plist'))


@pytest.mark.parametrize('kind', ['file', 'symlink', 'directory', 'late'])
def test_existing_or_racing_dmg_is_preserved(tmp_path, kind):
    app, script, log, env = run_script(tmp_path, changes={'LATE_DESTINATION': 'yes'} if kind == 'late' else {})
    destination = app / 'build/yt2zh-0.7.0.dmg'
    if kind == 'file': destination.write_bytes(b'old')
    elif kind == 'symlink': destination.symlink_to('missing-target')
    elif kind == 'directory': destination.mkdir()
    result = execute(script, env)
    assert result.returncode != 0
    if kind == 'symlink': assert destination.is_symlink()
    elif kind == 'directory': assert not list(destination.iterdir())
    else: assert destination.read_bytes() == (b'concurrent' if kind == 'late' else b'old')


def test_success_publishes_once_after_all_distribution_checks(tmp_path):
    app, script, log, env = run_script(tmp_path)
    result = execute(script, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (app / 'build/yt2zh-0.7.0.dmg').read_bytes() == b'image'
    assert not list((app / 'build').glob('dmg.*'))
    calls = log.read_text().splitlines()
    assert calls[-3:] == ['staple', 'dmg_ticket', 'dmg_gatekeeper']
    assert calls.index('notary_submit') > calls.index('image_verify')


def test_signing_retains_notary_response_and_checks_stapled_app(tmp_path):
    app, script, log, env = run_script(tmp_path, 'sign_notarize.sh')
    old = app / 'build/yt2zh-Release-notarize.zip'; old.write_bytes(b'old')
    result = execute(script, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert old.read_bytes() == b'old'
    assert list((app / 'build').glob('notarize.*/notary-result.plist'))
    assert log.read_text().splitlines()[-3:] == ['staple', 'validate_ticket', 'app_gatekeeper']


@pytest.mark.parametrize('version', [None, '', '../escape', '0.7.0$(echo bad)'])
def test_invalid_version_does_not_use_fallback_or_start_tools(tmp_path, version):
    app, script, log, env = run_script(tmp_path)
    info = app / 'build/Build/Products/Release/yt2zh.app/Contents/Info.plist'
    info.write_bytes(plistlib.dumps({} if version is None else {'CFBundleShortVersionString': version}))
    result = execute(script, env)
    assert result.returncode != 0
    assert not log.exists()
    assert not list((app / 'build').glob('dmg.*'))
