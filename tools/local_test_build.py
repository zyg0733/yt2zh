#!/usr/bin/env python3
"""Prepare an offline, source-bound local test App; never launch or publish it.

Without --execute this is a read-only plan. The explicit execution keeps all
commands and failures, runs one Debug gate and one Release build, and publishes
only a new Prepared candidate. Fixed/current/rollback Apps remain untouched.
"""
from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import alignment_runtime_supply as alignment_supply
import build_retention
import compiler_cache_retention as compiler_cache
import native_development as native
import runtime_bundle
import runtime_supply

ROOT = Path(__file__).resolve().parents[1]
IDENTITY_DIRS = ('app/yt2zh', 'app/UITests', 'app/Tests', 'app/scripts', 'pipeline/yt2zh',
                 'pipeline/tests', 'tools', 'verifier', 'runtime', '.github')
IDENTITY_SUFFIXES = {'.py', '.swift', '.sh', '.entitlements', '.yml', '.json'}
PACKAGED = ('app/yt2zh/Resources/python-runtime/', 'app/yt2zh/Resources/alignment-runtime/')


class PreparationError(ValueError):
    pass


def sha(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def read_object(path: Path) -> dict:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
        raise PreparationError('missing, linked or oversized metadata: ' + str(path))
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise PreparationError('metadata object required: ' + str(path))
    return value


def write_new(path: Path, value):
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')


def reject_links(path: Path):
    for item in (path, *path.parents):
        if item.is_symlink():
            raise PreparationError('linked input/output ancestor: ' + str(item))


def snapshot_map(root: Path) -> dict[str, str]:
    """Exact identity inputs plus ordinary production resources and license bytes."""
    paths = set()
    for folder in IDENTITY_DIRS:
        for path in (root / folder).rglob('*'):
            relative = path.relative_to(root).as_posix()
            if (relative.startswith(PACKAGED) or path.name in {'runtime-test-config.json', '.DS_Store', '.env.local'}
                    or '__pycache__' in path.parts):
                continue
            if path.is_symlink():
                raise PreparationError('source snapshot contains a link: ' + relative)
            if path.is_file() and path.suffix in IDENTITY_SUFFIXES:
                paths.add(path)
    for relative in ('app/project.yml', 'app/Package.swift', 'pipeline/pyproject.toml'):
        paths.add(root / relative)
    for folder in ('app/yt2zh', 'pipeline/yt2zh', 'runtime/licenses'):
        for path in (root / folder).rglob('*'):
            relative = path.relative_to(root).as_posix()
            if (relative.startswith(PACKAGED) or path.name in {'runtime-test-config.json', '.DS_Store', '.env.local'}
                    or '__pycache__' in path.parts or path.suffix == '.pyc'):
                continue
            if path.is_symlink():
                raise PreparationError('resource snapshot contains a link: ' + relative)
            if path.is_file(): paths.add(path)
    return {path.relative_to(root).as_posix(): sha(path) for path in sorted(paths)}


def copy_snapshot(root: Path, workspace: Path, mapping: dict[str, str], expected: str):
    workspace.mkdir()
    for relative, digest in mapping.items():
        source, target = root / relative, workspace / relative
        reject_links(source)
        if sha(source) != digest:
            raise PreparationError('source changed before copying: ' + relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        if sha(target) != digest or sha(source) != digest:
            raise PreparationError('source changed while copying: ' + relative)
    for name in ('python-runtime', 'alignment-runtime'):
        placeholder = workspace / 'app/yt2zh/Resources' / name
        placeholder.mkdir(parents=True)
        (placeholder / 'README.txt').write_text('Generated build placeholder; replaced only by verified staging.\n')
    if native.current_identity(workspace) != expected or snapshot_map(root) != mapping:
        raise PreparationError('snapshot identity differs from frozen source')


def controlled_environment(xcodegen: Path) -> dict[str, str]:
    environment = dict(os.environ)
    environment['PATH'] = str(xcodegen.parent) + ':/usr/bin:/bin:/usr/sbin:/sbin'
    environment['PYTHONDONTWRITEBYTECODE'] = '1'
    environment['PIP_NO_INDEX'] = '1'
    environment['UV_OFFLINE'] = '1'
    return environment


def tool_command(python: Path, workspace: Path, tool: str, *arguments) -> list[str]:
    bootstrap = ('import runpy,sys; sys.path.insert(0,' + repr(str(workspace / 'tools'))
                 + '); script=sys.argv[1]; sys.argv=sys.argv[1:]; runpy.run_path(script,run_name="__main__")')
    return [str(python), '-I', '-B', '-c', bootstrap, str(workspace / 'tools' / tool), *map(str, arguments)]


def run_command(name: str, arguments: list[str], cwd: Path, environment: dict,
                output: Path, steps: list[dict], timeout=600, pass_fds=()):
    log = output / (name + '.log')
    started = time.monotonic()
    with log.open('x') as stream:
        process = subprocess.Popen(arguments, cwd=cwd, env=environment, stdout=stream,
                                   stderr=subprocess.STDOUT, start_new_session=True, pass_fds=pass_fds)
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            code = 124
    steps.append({'name': name, 'argv': arguments, 'cwd': str(cwd), 'log': str(log),
                  'exit_code': code, 'seconds': round(time.monotonic() - started, 3)})
    if code:
        raise PreparationError(f'{name} failed with exit {code}; original log retained')


def rename_no_replace(source: Path, target: Path):
    library = ctypes.CDLL(None, use_errno=True)
    if sys.platform == 'darwin' and hasattr(library, 'renameatx_np'):
        function, flag = library.renameatx_np, 4
    elif sys.platform.startswith('linux') and hasattr(library, 'renameat2'):
        function, flag = library.renameat2, 1
    else:
        raise PreparationError('atomic no-clobber rename is unavailable')
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    source_fd, target_fd = os.open(source.parent, flags), os.open(target.parent, flags)
    try:
        if function(source_fd, os.fsencode(source.name), target_fd, os.fsencode(target.name), flag):
            code = ctypes.get_errno()
            if code in (errno.EEXIST, errno.ENOTEMPTY):
                raise PreparationError('prepared candidate already exists; both trees retained')
            raise OSError(code, os.strerror(code))
        os.fsync(source_fd)
        os.fsync(target_fd)
    finally:
        os.close(source_fd)
        os.close(target_fd)


def stamp_source_identity(app: Path, build: int, identity: str) -> dict:
    """Bind a verified private Release product before ad-hoc signing.

    Xcode does not reliably emit arbitrary INFOPLIST_KEY settings. This records
    the exact metadata edit; it does not create or upgrade any execution gate.
    """
    if (type(build) is not int or build < 1 or not isinstance(identity, str)
            or not re.fullmatch(r'[a-f0-9]{64}', identity)):
        raise PreparationError('positive build and frozen source SHA256 required for stamping')
    reject_links(app)
    contents = app / 'Contents'
    directory = os.open(contents, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    temporary = None
    def stamp(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)
    def directory_current():
        held, current = os.fstat(directory), contents.lstat()
        if (not stat.S_ISDIR(current.st_mode)
                or (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino)):
            raise PreparationError('private App Contents changed during source stamping')
    try:
        directory_current()
        fd = os.open('Info.plist', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > 2 * 1024 * 1024:
                raise PreparationError('private Info.plist must be a bounded independent regular file')
            raw = stream.read(2 * 1024 * 1024 + 1)
            if (len(raw) > 2 * 1024 * 1024 or stamp(os.fstat(stream.fileno())) != stamp(before)
                    or stamp(os.stat('Info.plist', dir_fd=directory, follow_symlinks=False)) != stamp(before)):
                raise PreparationError('private Info.plist changed while reading')
        info = plistlib.loads(raw)
        if (not isinstance(info, dict) or info.get('CFBundleIdentifier') != 'com.yt2zh.app'
                or info.get('CFBundleShortVersionString') != '0.7.0'
                or str(info.get('CFBundleVersion')) != str(build)):
            raise PreparationError('private Release version/bundle identity differs before source stamping')
        if 'YT2ZHSourceIdentity' in info and info['YT2ZHSourceIdentity'] != identity:
            raise PreparationError('private Release already has a different source identity')
        before_sha = hashlib.sha256(raw).hexdigest()
        changed = 'YT2ZHSourceIdentity' not in info
        after = raw
        if changed:
            info['YT2ZHSourceIdentity'] = identity
            after = plistlib.dumps(info, fmt=plistlib.FMT_BINARY if raw.startswith(b'bplist') else plistlib.FMT_XML,
                                  sort_keys=False)
            temporary = '.Info-source-' + uuid.uuid4().hex + '.plist'
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         stat.S_IMODE(before.st_mode), dir_fd=directory)
            with os.fdopen(fd, 'wb') as stream:
                os.fchmod(stream.fileno(), stat.S_IMODE(before.st_mode))
                stream.write(after)
                stream.flush()
                os.fsync(stream.fileno())
            directory_current()
            if stamp(os.stat('Info.plist', dir_fd=directory, follow_symlinks=False)) != stamp(before):
                raise PreparationError('private Info.plist changed before atomic source stamping')
            os.replace(temporary, 'Info.plist', src_dir_fd=directory, dst_dir_fd=directory)
            temporary = None
            os.fsync(directory)
        directory_current()
        fd = os.open('Info.plist', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            published = os.fstat(stream.fileno())
            actual = stream.read(2 * 1024 * 1024 + 1)
            if (not stat.S_ISREG(published.st_mode) or published.st_nlink != 1 or actual != after
                    or stamp(os.fstat(stream.fileno())) != stamp(published)):
                raise PreparationError('private Info.plist changed after source stamping')
        return {'operation': 'private_release_source_identity_before_signing', 'app': str(app),
                'field': 'YT2ZHSourceIdentity', 'value': identity, 'build': str(build),
                'changed': changed, 'before_sha256': before_sha,
                'after_sha256': hashlib.sha256(actual).hexdigest()}
    finally:
        if temporary is not None:
            try: os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError: pass
        os.close(directory)


def verify_package(app: Path, source: Path, build: int, identity: str, locks: dict) -> dict:
    with (app / 'Contents/Info.plist').open('rb') as stream: info = plistlib.load(stream)
    if (str(info.get('CFBundleVersion')) != str(build) or info.get('YT2ZHSourceIdentity') != identity
            or info.get('CFBundleIdentifier') != 'com.yt2zh.app'
            or info.get('CFBundleShortVersionString') != '0.7.0'):
        raise PreparationError('App version/source identity differs from frozen build')
    sidecar = app / 'Contents/Resources/python-runtime'
    alignment = app / 'Contents/Resources/alignment-runtime'
    runtime_bundle.check(sidecar)
    runtime_bundle.check_source(sidecar, source)
    alignment_supply.check(alignment, source)
    if (read_object(sidecar / 'build-provenance/runtime.lock.json') != locks['python']
            or read_object(alignment / 'build-provenance/alignment.runtime.lock.json') != locks['alignment']):
        raise PreparationError('packaged supply locks differ from frozen inputs')
    material = {}
    for name in ('sentencepiece-0.2.2', 'tokenizers-0.23.2'):
        packaged = alignment / 'licenses' / name / 'LICENSE'
        original = source.parents[1] / 'runtime/licenses' / name / 'LICENSE'
        if sha(packaged) != sha(original):
            raise PreparationError('packaged alignment license differs from frozen material')
        material[name] = sha(packaged)
    return {'app': str(app), 'build': str(build), 'source_identity': identity,
            'executable_sha256': sha(app / 'Contents/MacOS/yt2zh'),
            'info_sha256': sha(app / 'Contents/Info.plist'), 'alignment_license_sha256': material}


@compiler_cache.managed_entry
def prepare(root: Path, *, build: int, expected_source_identity: str, automated: Path,
            output: Path, cache: Path, alignment_source: Path, xcodegen: Path,
            python: Path, execute=False) -> dict:
    root = root.resolve(strict=True)
    if (type(build) is not int or build < 1 or not isinstance(expected_source_identity, str)
            or not re.fullmatch(r'[a-f0-9]{64}', expected_source_identity)):
        raise PreparationError('explicit positive build and SHA256 source identity required')
    for path in (output, cache, alignment_source, xcodegen, python, automated):
        if not path.is_absolute(): raise PreparationError('all build paths must be absolute')
        reject_links(path if path is output else path.parent)
    roots = [root / name for name in ('tests_evidence', 'app/tests_evidence', 'build/native', 'native_evidence')]
    output = output.resolve(strict=False)
    if not any(output != parent and output.is_relative_to(parent) for parent in roots):
        raise PreparationError('output must be a new child of an owned evidence/build root')
    if output.exists() or output.is_symlink(): raise PreparationError('new evidence output required')
    if not cache.is_dir() or cache.is_symlink() or not alignment_source.is_dir() or alignment_source.is_symlink():
        raise PreparationError('existing independent cache and sealed alignment input required')
    for tool in (python, xcodegen):
        if not tool.is_file() or not os.access(tool, os.X_OK): raise PreparationError('explicit executable missing')
    if any(str(xcodegen.resolve()).startswith(prefix) for prefix in ('/opt/homebrew/', '/usr/local/')):
        raise PreparationError('pinned XcodeGen must not come from Homebrew/user bin')
    if native.current_identity(root) != expected_source_identity:
        raise PreparationError('workspace differs from frozen source identity')
    configured = re.findall(r'^\s*CURRENT_PROJECT_VERSION:\s*["\']?([0-9]+)["\']?\s*$',
                            (root / 'app/project.yml').read_text(), re.MULTILINE)
    if configured != [str(build)]:
        raise PreparationError('project default build must match explicit build before freezing')
    gate = read_object(automated)
    checks = gate.get('checks')
    if (gate.get('status') != 'PASS_AUTOMATED_ONLY' or gate.get('mode') != 'full_automated'
            or gate.get('source_identity') != expected_source_identity or not isinstance(checks, list) or not checks
            or any(not isinstance(row, dict) or row.get('status') != 'PASS' for row in checks)):
        raise PreparationError('matching completed full automated gate required')
    lock = read_object(root / 'runtime/runtime.lock.json')
    alignment_lock = read_object(root / 'runtime/alignment.runtime.lock.json')
    runtime_supply.validate_lock(lock)
    alignment_supply.validate_lock(alignment_lock)
    prepared = root / 'TestBuild/Prepared' / f'yt2zh-build{build}.app'
    reject_links(prepared)
    if os.path.lexists(prepared): raise PreparationError('prepared build already exists')
    budget = build_retention.check_limits(root, reserve_native_groups=1)
    if budget['status'] != 'WITHIN_LIMITS': raise PreparationError('build retention budget exceeded')
    mapping = snapshot_map(root)
    report = {'schema_version': 1, 'status': 'PLAN_ONLY', 'scope': 'offline_local_test_build_preparation_not_publication',
              'build': str(build), 'source_identity': expected_source_identity, 'package': str(prepared),
              'source_snapshot_root': str(output / 'workspace'), 'source_snapshot_map': mapping,
              'automated_evidence': str(automated), 'automated_sha256': sha(automated),
              'output': str(output), 'cache': str(cache), 'alignment_input': str(alignment_source),
              'python': str(python), 'xcodegen': str(xcodegen), 'xcodegen_sha256': sha(xcodegen),
              'native_evidence': str(output / 'workspace/tests_evidence/native/result.json'),
              'signing_evidence': str(output / 'signing.json'), 'runtime': str(output / 'runtime'),
              'alignment_runtime': str(output / 'workspace/app/yt2zh/Resources/alignment-runtime'),
              'release_xcresult': str(output / 'Release.xcresult'),
              'steps': [], 'app_launch': 'NOT_RUN', 'native_ui': 'NOT_RUN', 'models': 'NOT_RUN',
              'network': 'NOT_RUN_OFFLINE_ONLY', 'publication': 'NOT_RUN', 'retention': budget}
    if not execute: return report
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        raise PreparationError('native macOS arm64 executor required')
    lock_fd = os.open(root / 'TestBuild', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if native.current_identity(root) != expected_source_identity or snapshot_map(root) != mapping:
            raise PreparationError('frozen inputs changed before execution')
        if build_retention.check_limits(root, reserve_native_groups=1)['status'] != 'WITHIN_LIMITS':
            raise PreparationError('build retention budget changed before execution')
        output.mkdir(parents=True)
        report['status'] = 'IN_PROGRESS'
        write_new(output / 'plan.json', report)
        environment = controlled_environment(xcodegen)
        workspace = output / 'workspace'
        cache_session = None
        try:
            copy_snapshot(root, workspace, mapping, expected_source_identity)
            source = workspace / 'pipeline/yt2zh'
            derived = workspace / 'tests_evidence/native/DerivedData'
            cache_session = compiler_cache.Session(root, output, 'native', native_roots=[derived],
                                                   authorized_workspaces=[workspace])
            environment = cache_session.environment(environment)
            def run(name, arguments, cwd=workspace, timeout=600):
                cache_session.checkpoint()
                try:
                    run_command(name, arguments, cwd, environment, output, report['steps'], timeout,
                                pass_fds=cache_session.pass_fds)
                except (OSError,ValueError,subprocess.SubprocessError):
                    if report['steps'] and (report['steps'][-1].get('exit_code') == 124
                                            or report['steps'][-1].get('exit_code', 0) < 0):
                        cache_session.uncertain = True
                    raise
                cache_session.checkpoint()
            run('cache_verify', tool_command(python, workspace, 'runtime_supply.py', 'fetch', '--lock',
                workspace / 'runtime/runtime.lock.json', '--cache', cache))
            run('runtime_build', tool_command(python, workspace, 'runtime_supply.py', 'build', '--lock',
                workspace / 'runtime/runtime.lock.json', '--cache', cache, '--output', output / 'runtime', '--source', source), timeout=2400)
            run('stage_runtimes', tool_command(python, workspace, 'stage_runtime.py', output / 'runtime',
                workspace / 'app/yt2zh/Resources/python-runtime', '--package-source', source,
                '--alignment-source', alignment_source), timeout=900)
            run('native_debug', tool_command(python, workspace, 'native_development.py', '--mode', 'build',
                '--output', workspace / 'tests_evidence/native'), timeout=900)
            native_report = read_object(Path(report['native_evidence']))
            if (native_report.get('status') != 'PASS_NATIVE_DEVELOPMENT_ONLY'
                    or native_report.get('source_identity') != expected_source_identity
                    or native_report.get('xcode_build') != 'PASS' or native_report.get('native_ui') != 'NOT_RUN'):
                raise PreparationError('actual native Debug report is missing or inconsistent')
            derived = workspace / 'tests_evidence/native/DerivedData'
            run('release_build', ['/usr/bin/xcodebuild', '-project', 'yt2zh.xcodeproj', '-scheme', 'yt2zh',
                '-configuration', 'Release', '-sdk', 'macosx', '-destination', 'platform=macOS,arch=arm64',
                'ARCHS=arm64', 'ONLY_ACTIVE_ARCH=NO', 'CODE_SIGNING_ALLOWED=NO',
                f'CURRENT_PROJECT_VERSION={build}', f'INFOPLIST_KEY_YT2ZHSourceIdentity={expected_source_identity}',
                '-derivedDataPath', str(derived), '-resultBundlePath', report['release_xcresult'],
                '-disableAutomaticPackageResolution', '-skipPackageUpdates', 'build'],
                cwd=workspace / 'app', timeout=900)
            product = derived / 'Build/Products/Release/yt2zh.app'
            report['info_source_stamp'] = stamp_source_identity(product, build, expected_source_identity)
            run('ad_hoc_sign', tool_command(python, workspace, 'sign_native_candidate.py', '--app', product,
                '--source', source, '--entitlements', workspace / 'app/yt2zh/yt2zh.entitlements',
                '--deno-entitlements', workspace / 'runtime/deno.entitlements', '--output', Path(report['signing_evidence'])), timeout=600)
            signing = read_object(Path(report['signing_evidence']))
            if signing.get('status') != 'PASS_ADHOC_DEVELOPMENT_ONLY' or signing.get('source_identity') != expected_source_identity:
                raise PreparationError('actual signing receipt is missing or inconsistent')
            locks = {'python': lock, 'alignment': alignment_lock}
            checks = [verify_package(product, source, build, expected_source_identity, locks)]
            if native.current_identity(root) != expected_source_identity or snapshot_map(root) != mapping:
                raise PreparationError('workspace source changed during preparation')
            if native.current_identity(workspace) != expected_source_identity:
                raise PreparationError('frozen snapshot changed during preparation')
            prepared.parent.mkdir(parents=True, exist_ok=True)
            staged = prepared.parent / f'.prepare-build{build}-{uuid.uuid4().hex}.app'
            report['staging_path'] = str(staged)
            shutil.copytree(product, staged, symlinks=True)
            run('prepared_stage_signature', ['/usr/bin/codesign', '--verify', '--deep', '--strict', '--verbose=2', str(staged)])
            checks.append(verify_package(staged, source, build, expected_source_identity, locks))
            rename_no_replace(staged, prepared)
            run('prepared_signature', ['/usr/bin/codesign', '--verify', '--deep', '--strict', '--verbose=2', str(prepared)])
            checks.append(verify_package(prepared, source, build, expected_source_identity, locks))
            if native.current_identity(root) != expected_source_identity or snapshot_map(root) != mapping:
                raise PreparationError('source changed before final preparation receipt')
            report.update(status='PASS_OFFLINE_NATIVE_AND_LOCAL_TEST_BUILD_PREPARED', package_checks=checks,
                          signing_sha256=sha(Path(report['signing_evidence'])),
                          native_evidence_sha256=sha(Path(report['native_evidence'])))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            report.update(status='FAIL', reason=str(error), failed_workspace_retained=True)
        if cache_session is not None:
            try:
                report['compiler_cache'] = cache_session.finish(success=report['status'].startswith('PASS'))
                if report['compiler_cache']['status'] == 'REVIEW_REQUIRED':
                    report.update(status='FAIL', reason='compiler cache retention requires review', failed_workspace_retained=True)
            except (OSError,ValueError,KeyError) as error:
                report.update(status='FAIL', reason='compiler cache cleanup failed: '+str(error), failed_workspace_retained=True)
        write_new(output / 'result.json', report)
        return report
    finally:
        os.close(lock_fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build', type=int, required=True)
    parser.add_argument('--expected-source-identity', required=True)
    for name in ('automated', 'output', 'cache', 'alignment-source', 'xcodegen', 'python'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args(argv)
    try:
        report = prepare(ROOT, **vars(args))
    except (OSError, ValueError) as error:
        print(json.dumps({'status': 'NOT_RUN', 'reason': str(error)}, ensure_ascii=False))
        return 2
    print(json.dumps(report, ensure_ascii=False))
    return 1 if report['status'] == 'FAIL' else 0


if __name__ == '__main__':
    raise SystemExit(main())
