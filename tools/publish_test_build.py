#!/usr/bin/env python3
"""Publish a verified local test App. Planning is read-only; never launch it.

This checks evidence consistency and actual package bytes, not cryptographic
attestation of a remote executor. Formal distribution and native UI stay separate.
"""
from __future__ import annotations

import argparse
import ctypes
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET

if __name__ == '__main__':
    sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import alignment_runtime_supply as alignment_supply
import build_retention
import local_test_build as preparation
import native_development as native
import runtime_bundle
import runtime_supply

ROOT = Path(__file__).resolve().parents[1]
SHA = re.compile(r'[0-9a-f]{64}\Z')
EVIDENCE_ROOTS = ('tests_evidence', 'app/tests_evidence', 'build/native', 'native_evidence')
PACKAGED_STATUS = 'PASS_PACKAGED_CORE_CLI_HTTP_PRODUCTION_SWIFT_CLIENT_NOT_APP_UI'


class PublicationError(ValueError):
    pass


def _require(condition, message):
    if not condition:
        raise PublicationError(message)


def _sha(path: Path) -> str:
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def _owned(root: Path, path: Path, *, exists=True) -> Path:
    _require(path.is_absolute(), 'absolute owned paths required')
    path = Path(os.path.abspath(path))
    _require(path != root and path.is_relative_to(root), 'path outside the project root')
    cursor = root
    for part in path.relative_to(root).parts:
        cursor /= part
        _require(not cursor.is_symlink(), 'linked path or ancestor: ' + str(cursor))
    _require(not exists or path.exists(), 'missing path: ' + str(path))
    return path


def _read(root: Path, path: Path) -> dict:
    path = _owned(root, path)
    _require(path.is_file() and path.stat().st_size <= 32 * 1024 * 1024, 'invalid or oversized evidence')
    value = json.loads(path.read_text())
    _require(isinstance(value, dict), 'evidence object required')
    return value


def _write_new(path: Path, value: dict):
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())


def _python_sources(directory: Path) -> dict[str, str]:
    result = {}
    for path in sorted(directory.rglob('*.py')):
        _require(not path.is_symlink(), 'linked packaged Python source')
        if '__pycache__' not in path.parts:
            result[path.relative_to(directory).as_posix()] = _sha(path)
    _require(bool(result), 'empty production Python inventory')
    return result


def _tree(directory: Path) -> dict:
    """Content/mode tree; copied files may legitimately have different inodes."""
    result = {}
    def visit(path):
        info = path.lstat()
        relative = path.relative_to(directory).as_posix()
        if stat.S_ISLNK(info.st_mode):
            try:
                resolved = path.resolve(strict=True)
            except (OSError, RuntimeError) as error:
                raise PublicationError('unresolved link in App package') from error
            _require(resolved.is_relative_to(directory), 'external link in App package')
            result[relative] = ['symlink', os.readlink(path)]
        elif stat.S_ISREG(info.st_mode):
            result[relative] = ['file', stat.S_IMODE(info.st_mode), info.st_size, _sha(path)]
        elif stat.S_ISDIR(info.st_mode):
            result[relative] = ['directory', stat.S_IMODE(info.st_mode)]
            for child in sorted(path.iterdir()):
                visit(child)
        else:
            raise PublicationError('special file in App package')
    visit(directory)
    return result


def _tree_digest(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _file_state(path: Path) -> tuple:
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _directory_current(directory: Path, fd: int):
    current, held = directory.lstat(), os.fstat(fd)
    _require(stat.S_ISDIR(current.st_mode) and stat.S_ISDIR(held.st_mode)
             and (current.st_dev, current.st_ino) == (held.st_dev, held.st_ino), 'publication directory changed')


def _validate_automated(root: Path, path: Path, identity: str) -> tuple[dict, dict]:
    auto = _read(root, path)
    checks = auto.get('checks')
    _require(auto.get('status') == 'PASS_AUTOMATED_ONLY' and auto.get('mode') == 'full_automated'
             and auto.get('source_identity') == identity and isinstance(checks, list) and bool(checks),
             'matching full automated gate required')
    _require(all(isinstance(row, dict) and row.get('status') == 'PASS' for row in checks), 'automated check did not pass')
    by_name = {row.get('name'): row for row in checks}
    required = {'existing_source_checks', 'swift_core_tests', 'swift_core_inventory', 'swift_request_lifecycle',
                'swift_request_lifecycle_evidence', 'python_full', 'python_full_counts', 'source_identity_unchanged'}
    _require(len(by_name) == len(checks) and required <= set(by_name), 'full automated checks missing or duplicated')
    full = _read(root, path.parent / 'python-full/result.json')
    totals = full.get('totals')
    _require(isinstance(totals, dict) and set(totals) == {'tests', 'failures', 'errors', 'skipped'}
             and type(totals['tests']) is int and totals['tests'] > 0
             and all(type(totals[key]) is int and totals[key] == 0 for key in ('failures', 'errors', 'skipped')),
             'complete zero-failure/error/skip Python execution required')
    _require(full.get('status') == 'PASS' and full.get('ok') is True and full.get('scope') == 'full_python_suite'
             and totals == by_name['python_full_counts'].get('totals'), 'Python execution and gate counts differ')
    rows = full.get('results')
    expected_files = {item.name for item in (root / 'pipeline/tests').glob('test_*.py')}
    _require(isinstance(rows, list) and bool(rows) and len(rows) == len(expected_files)
             and {row.get('file') for row in rows} == expected_files
             and all(row.get('exit_code') == 0 for row in rows), 'Python per-file execution is incomplete')
    observed = dict.fromkeys(totals, 0)
    for name in expected_files:
        xml_path = _owned(root, path.parent / 'python-full' / Path(name).with_suffix('.xml'))
        try:
            suites = list(ET.parse(xml_path).getroot().iter('testsuite'))
        except ET.ParseError as error:
            raise PublicationError('Python XML is invalid') from error
        _require(bool(suites), 'Python XML suite missing')
        for suite in suites:
            _require(int(suite.get('tests', '-1')) == len(suite.findall('testcase')), 'Python XML cases incomplete')
            for key in observed:
                observed[key] += int(suite.get(key, '-1'))
    _require(observed == totals, 'Python XML and report counts differ')
    counts = {'python': totals['tests'], 'swift_core': by_name['swift_core_inventory'].get('tests'),
              'swift_behavior': by_name['swift_request_lifecycle_evidence'].get('tests')}
    _require(all(type(value) is int and value > 0 for value in counts.values()), 'actual Swift inventories missing')
    return auto, counts


def _validate_native(root: Path, path: Path, identity: str) -> dict:
    report = _read(root, path)
    _require(report.get('status') == 'PASS_NATIVE_DEVELOPMENT_ONLY'
             and report.get('scope') == 'native_development_NOT_user_acceptance'
             and report.get('source_identity') == identity and report.get('xcode_build') == 'PASS'
             and report.get('native_ui') == 'NOT_RUN' and report.get('selected_native_ui_test') is None,
             'actual matching Debug native build required; UI remains deferred')
    steps = report.get('steps')
    _require(isinstance(steps, list) and bool(steps) and all(row.get('exit_code') == 0 for row in steps), 'native command failed')
    names = {row.get('name') for row in steps}
    _require({'toolchain', 'xcodegen', 'xcode_build'} <= names, 'native build commands missing')
    log = _owned(root, path.parent / 'xcode_build.log')
    text = log.read_text(errors='replace')
    _require('** BUILD SUCCEEDED **' in text and '** BUILD FAILED **' not in text, 'actual Xcode success log missing')
    _require((path.parent / 'Build.xcresult').is_dir() and not (path.parent / 'Build.xcresult').is_symlink(),
             'native result bundle missing')
    return report


def _validate_evidence(root: Path, prepared_report: Path, automated: Path,
                       packaged_evidence: Path) -> dict:
    prep = _read(root, prepared_report)
    identity, build = prep.get('source_identity'), prep.get('build')
    _require(isinstance(identity, str) and SHA.fullmatch(identity), 'frozen source identity missing')
    _require(isinstance(build, str) and build.isdecimal() and int(build) > 0, 'positive prepared build required')
    _require(prep.get('status') == 'PASS_OFFLINE_NATIVE_AND_LOCAL_TEST_BUILD_PREPARED', 'completed modern preparation required')
    _require(native.current_identity(root) == identity, 'workspace source identity differs from preparation')
    package = _owned(root, Path(prep.get('package', '')))
    _require(package == root / 'TestBuild/Prepared' / f'yt2zh-build{build}.app' and package.is_dir(), 'unexpected Prepared package')
    snapshot = _owned(root, Path(prep.get('source_snapshot_root', '')))
    mapping = prep.get('source_snapshot_map')
    _require(isinstance(mapping, dict) and bool(mapping) and preparation.snapshot_map(root) == mapping,
             'current source/resources/license snapshot differs')
    _require(preparation.snapshot_map(snapshot) == mapping and native.current_identity(snapshot) == identity,
             'frozen source snapshot differs')
    _require(prep.get('automated_evidence') == str(automated) and prep.get('automated_sha256') == _sha(automated),
             'preparation automated input differs')
    _, counts = _validate_automated(root, automated, identity)
    native_path = _owned(root, Path(prep.get('native_evidence', '')))
    signing_path = _owned(root, Path(prep.get('signing_evidence', '')))
    _require(prep.get('native_evidence_sha256') == _sha(native_path) and prep.get('signing_sha256') == _sha(signing_path),
             'native/signing evidence changed')
    _validate_native(root, native_path, identity)
    signing = _read(root, signing_path)
    _require(signing.get('status') == 'PASS_ADHOC_DEVELOPMENT_ONLY' and signing.get('source_identity') == identity
             and signing.get('signature') == 'ADHOC_VERIFIED', 'actual ad-hoc signing evidence required')
    for name in ('sidecar', 'alignment'):
        smoke = signing.get(name, {}).get('native', {})
        _require(smoke.get('status') == 'PASS_NATIVE_SMOKE_ONLY' and type(smoke.get('macho_files')) is int
                 and smoke['macho_files'] > 0, 'actual signed runtime smoke evidence missing')
    _require(prep.get('app_launch') == 'NOT_RUN' and prep.get('native_ui') == 'NOT_RUN' and prep.get('models') == 'NOT_RUN',
             'preparation scope differs')
    steps = prep.get('steps')
    _require(isinstance(steps, list) and bool(steps) and all(row.get('exit_code') == 0 for row in steps), 'preparation command failed')
    release_steps = [row for row in steps if row.get('name') == 'release_build']
    _require(len(release_steps) == 1, 'actual Release build step missing')
    release = release_steps[0]
    arguments = release.get('argv')
    product = snapshot / 'tests_evidence/native/DerivedData/Build/Products/Release/yt2zh.app'
    _require(isinstance(arguments, list) and '-configuration' in arguments
             and arguments[arguments.index('-configuration') + 1:arguments.index('-configuration') + 2] == ['Release']
             and '-derivedDataPath' in arguments
             and arguments[arguments.index('-derivedDataPath') + 1:arguments.index('-derivedDataPath') + 2]
                 == [str(snapshot / 'tests_evidence/native/DerivedData')], 'Release command/product binding differs')
    release_log = _owned(root, Path(release.get('log', '')))
    release_text = release_log.read_text(errors='replace')
    _require('** BUILD SUCCEEDED **' in release_text and '** BUILD FAILED **' not in release_text,
             'actual Release success log missing')
    release_bundle = _owned(root, Path(prep.get('release_xcresult', '')))
    _require(release_bundle.is_dir() and '-resultBundlePath' in arguments
             and arguments[arguments.index('-resultBundlePath') + 1:arguments.index('-resultBundlePath') + 2] == [str(release_bundle)],
             'Release result bundle binding differs')
    _require(signing.get('app') == str(product), 'signing evidence belongs to another product')
    package_checks = prep.get('package_checks')
    _require(isinstance(package_checks, list), 'preparation package checks missing')
    product_checks = [row for row in package_checks if row.get('app') == str(product)]
    final_checks = [row for row in package_checks if row.get('app') == str(package)]
    _require(len(product_checks) == len(final_checks) == 1
             and product_checks[0].get('executable_sha256') == final_checks[0].get('executable_sha256')
             == _sha(_owned(root, product / 'Contents/MacOS/yt2zh')), 'signed Release and Prepared executable differ')
    sources = _python_sources(root / 'pipeline/yt2zh')
    packaged = _read(root, packaged_evidence)
    _require(packaged.get('status') == PACKAGED_STATUS and packaged.get('package') == str(package)
             and packaged.get('build') == build and packaged.get('source_identity') == identity
             and packaged.get('source_identity_after') == identity, 'matching package execution evidence required')
    _require(packaged.get('production_source_map') == sources and packaged.get('production_python_files') == len(sources),
             'packaged execution source inventory differs')
    runtimes = {name: str(package / 'Contents/Resources' / name) for name in ('python-runtime', 'alignment-runtime')}
    _require(packaged.get('runtimes') == runtimes, 'package execution runtime paths differ')
    checks, commands = packaged.get('checks'), packaged.get('commands')
    _require(isinstance(checks, list) and bool(checks) and all(isinstance(row, dict) and row.get('status') == 'PASS' for row in checks),
             'packaged checks missing or failed')
    _require(isinstance(commands, list) and bool(commands) and all(row.get('exit_code') == 0 for row in commands),
             'packaged execution command failed')
    python = str(package / 'Contents/Resources/python-runtime/bin/python3')
    _require(any(isinstance(row.get('argv'), list) and row['argv'] and row['argv'][0] == python
                 and '-I' in row['argv'] and '-B' in row['argv'] for row in commands), 'isolated bundled Python execution missing')
    _require(packaged.get('model_requests') == 0 and packaged.get('app_launch') == 'NOT_RUN'
             and packaged.get('native_ui') == 'NOT_RUN_USER_DEFERRED', 'packaged execution scope differs')
    driver = _owned(root, Path(packaged.get('driver_path', '')))
    _require(packaged.get('driver_sha256') == _sha(driver), 'packaged execution driver changed')
    return {'identity': identity, 'build': build, 'package': package, 'sources': sources, 'mapping': mapping,
            'snapshot': snapshot, 'counts': counts, 'prepared': prep,
            'evidence_sha256': {str(path.relative_to(root)): _sha(path) for path in
                (prepared_report, automated, packaged_evidence, native_path, signing_path)}}


def _verify_package(root: Path, app: Path, build: str, identity: str, sources: dict,
                    expected_executable: str | None, output: Path, label: str, *, current: bool) -> dict:
    app = _owned(root, app)
    _require(app.is_dir(), 'App is not a real directory')
    info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
    _require((info.get('CFBundleIdentifier'), info.get('CFBundleShortVersionString'), str(info.get('CFBundleVersion')),
              info.get('YT2ZHSourceIdentity')) == ('com.yt2zh.app', '0.7.0', build, identity), 'App identity/version mismatch')
    executable = _owned(root, app / 'Contents/MacOS/yt2zh')
    executable_sha = _sha(executable)
    _require(expected_executable is None or executable_sha == expected_executable, 'App executable differs from receipt')
    command = ['/usr/bin/codesign', '--verify', '--deep', '--strict', '--verbose=2', str(app)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
    _write_new(output / f'{label}-signature.json', {'argv': command, 'exit_code': result.returncode,
                'stdout': result.stdout, 'stderr': result.stderr})
    _require(result.returncode == 0, 'strict App signature verification failed')
    files = {}
    for name in ('python-runtime', 'alignment-runtime'):
        runtime = _owned(root, app / 'Contents/Resources' / name)
        _require(_python_sources(runtime / 'lib/python3.13/site-packages/yt2zh') == sources, 'packaged Python source differs')
        if name == 'python-runtime':
            manifest = runtime_bundle.check(runtime)
            lock = _read(root, runtime / 'build-provenance/runtime.lock.json')
            runtime_supply.validate_lock(lock)
            if current:
                runtime_bundle.check_source(runtime, root / 'pipeline/yt2zh')
                _require(lock == _read(root, root / 'runtime/runtime.lock.json'), 'packaged sidecar supply lock differs')
        else:
            manifest = alignment_supply.check(runtime, root / 'pipeline/yt2zh' if current else None)
            lock = _read(root, runtime / 'build-provenance/alignment.runtime.lock.json')
            alignment_supply.validate_lock(lock)
            if current:
                _require(lock == _read(root, root / 'runtime/alignment.runtime.lock.json'), 'packaged alignment supply lock differs')
                for material in (root / 'runtime/licenses').glob('*/LICENSE'):
                    _require(_sha(runtime / 'licenses' / material.parent.name / 'LICENSE') == _sha(material),
                             'packaged license material differs')
        files[name] = len(manifest['files'])
    return {'label': label, 'app': str(app), 'signature_command': command, 'signature_exit_code': result.returncode,
            'sealed_runtime_file_counts': files, 'executable_sha256': executable_sha}


def _process_check(report: dict) -> bool:
    command = ['/bin/ps', '-axww', '-o', 'pid=,comm=']
    result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    _require(result.returncode == 0, 'process inventory failed')
    matches, found_self = [], False
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 1)
        _require(len(parts) == 2 and parts[0].isdecimal(), 'invalid process inventory')
        pid, executable = int(parts[0]), parts[1]
        found_self |= pid == os.getpid()
        if Path(executable).name == 'yt2zh':
            matches.append({'pid': pid, 'executable': executable})
    _require(found_self, 'process inventory omits publisher')
    report['process_checks'].append({'argv': command, 'exit_code': result.returncode, 'matching_app_processes': matches})
    return bool(matches)


def _swap(directory_fd: int, first: str, second: str):
    library = ctypes.CDLL(None, use_errno=True)
    rename = getattr(library, 'renameatx_np', None)
    _require(rename is not None, 'macOS atomic exchange unavailable')
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(directory_fd, os.fsencode(first), directory_fd, os.fsencode(second), 2) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _commit_metadata(path: Path, report: dict, directory_fd: int):
    _directory_current(path.parent, directory_fd)
    temporary = '.build-info-' + uuid.uuid4().hex + '.json'
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    _directory_current(path.parent, directory_fd)
    os.replace(temporary, path.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    os.fsync(directory_fd)
    _directory_current(path.parent, directory_fd)


def publish(root: Path, *, prepared_report: Path, automated: Path,
            packaged_evidence: Path, output: Path, execute=False) -> dict:
    root = root.resolve(strict=True)
    output = _owned(root, output, exists=False)
    _require(any(output != root / name and output.is_relative_to(root / name) for name in EVIDENCE_ROOTS),
             'new controlled evidence output required')
    _require(not os.path.lexists(output), 'publication output already exists')
    prepared_report, automated, packaged_evidence = (_owned(root, path) for path in
                                                   (prepared_report, automated, packaged_evidence))
    context = _validate_evidence(root, prepared_report, automated, packaged_evidence)
    builds = _owned(root, root / 'TestBuild')
    target = _owned(root, builds / 'yt2zh.app')
    metadata = _owned(root, builds / 'build-info.json')
    prior = _read(root, metadata)
    _require(prior.get('status') == 'PASS_LOCAL_TEST_BUILD' and prior.get('metadata') == 'COMMITTED'
             and prior.get('package') == str(target) and prior.get('fixed_app_replaced') is True,
             'current committed local test build required')
    _require(isinstance(prior.get('executable_sha256'), str) and SHA.fullmatch(prior['executable_sha256'])
             and type(prior.get('production_python_files')) is int and prior['production_python_files'] > 0
             and isinstance(prior.get('production_python_inventory_sha256'), str)
             and SHA.fullmatch(prior['production_python_inventory_sha256']), 'current package identity receipt incomplete')
    old_build, old_identity = str(prior.get('build')), prior.get('source_identity')
    _require(old_build.isdecimal() and int(context['build']) > int(old_build)
             and isinstance(old_identity, str) and SHA.fullmatch(old_identity), 'candidate must advance current verified build')
    previous = _owned(root, Path(prior.get('previous_package', '')))
    _require(previous.parent == builds and build_retention.PREVIOUS.fullmatch(previous.name), 'unrecognized current rollback package')
    budget = None
    if not execute:
        budget = build_retention.check_limits(root)
        _require(budget['status'] == 'WITHIN_LIMITS', 'publication retention budget exceeded')
    report = {'schema_version': 1, 'status': 'PLAN_ONLY', 'scope': 'local_test_app_publication_only',
              'build': context['build'], 'source_identity': context['identity'], 'package': str(target),
              'prepared_package': str(context['package']), 'previous_build': old_build,
              'previous_rollback_preserved_until_commit': str(previous), 'fixed_app_replaced': False,
              'metadata': 'NOT_COMMITTED', 'model_requests': 0, 'app_launch': 'NOT_RUN',
              'native_ui': 'NOT_RUN_USER_DEFERRED', 'real_cloud': 'NOT_RUN_USER_CONFIRMATION_REQUIRED',
              'developer_id': 'NOT_RUN', 'notarization': 'NOT_RUN', 'clean_install': 'NOT_RUN',
              'user_acceptance_requested': False, 'retention': budget, 'process_checks': [], 'package_checks': [],
              'rollback': 'NOT_NEEDED', 'automated_counts': context['counts'],
              'automated_evidence': str(automated), 'preparation_evidence': str(prepared_report),
              'packaged_evidence': str(packaged_evidence), 'evidence_sha256': context['evidence_sha256'],
              'production_python_files': len(context['sources']), 'production_source_map': context['sources'],
              'production_python_inventory_sha256': hashlib.sha256(json.dumps(context['sources'], sort_keys=True).encode()).hexdigest()}
    if not execute:
        return report
    _require(platform.system() == 'Darwin' and platform.machine() == 'arm64', 'native macOS arm64 publisher required')
    directory_fd = os.open(builds, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PublicationError('another publisher owns TestBuild') from None
        _directory_current(builds, directory_fd)
        budget = build_retention.check_limits(root)
        _require(_read(root, metadata) == prior and budget['status'] == 'WITHIN_LIMITS',
                 'current metadata or retention budget changed')
        report['retention'] = budget
        _require(native.current_identity(root) == context['identity'] and preparation.snapshot_map(root) == context['mapping'],
                 'frozen inputs changed before publication')
        output.mkdir(parents=True)
        report.update(status='IN_PROGRESS', started_at=datetime.now(timezone.utc).isoformat())
        _write_new(output / 'plan.json', report)
        swapped = False
        stage = backup = None
        old_tree = new_tree = None
        prior_bytes, prior_state = metadata.read_bytes(), _file_state(metadata)
        try:
            old_sources = _python_sources(target / 'Contents/Resources/python-runtime/lib/python3.13/site-packages/yt2zh')
            expected_inventory = prior.get('production_source_map')
            if expected_inventory is not None:
                _require(old_sources == expected_inventory, 'current source inventory differs from metadata')
            _require(prior.get('production_python_files') == len(old_sources)
                     and prior.get('production_python_inventory_sha256') == hashlib.sha256(json.dumps(old_sources, sort_keys=True).encode()).hexdigest(),
                     'current production source inventory digest differs')
            executable = context['prepared'].get('package_checks', [])
            matches = [row for row in executable if row.get('app') == str(context['package'])]
            _require(len(matches) == 1 and isinstance(matches[0].get('executable_sha256'), str), 'Prepared executable receipt missing')
            expected_new = matches[0]['executable_sha256']
            report['package_checks'].append(_verify_package(root, context['package'], context['build'], context['identity'],
                context['sources'], expected_new, output, 'prepared' + context['build'], current=True))
            report['package_checks'].append(_verify_package(root, target, old_build, old_identity, old_sources,
                prior.get('executable_sha256'), output, 'fixed' + old_build, current=False))
            _require(not _process_check(report), 'test App is running; publication deferred')
            _directory_current(builds, directory_fd)
            stage = builds / f'.stage-build{context["build"]}-{uuid.uuid4().hex}.app'
            backup = builds / f'yt2zh-previous-build{old_build}-{datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")}-{uuid.uuid4().hex[:8]}.app'
            report.update(staging_path=str(stage), previous_package=str(backup))
            shutil.copytree(context['package'], stage, symlinks=True)
            report['package_checks'].append(_verify_package(root, stage, context['build'], context['identity'],
                context['sources'], expected_new, output, 'staged' + context['build'], current=True))
            new_tree, old_tree = _tree(stage), _tree(target)
            _require(_tree(context['package']) == new_tree, 'Prepared copy differs')
            shutil.copytree(target, backup, symlinks=True)
            _require(_tree(backup) == old_tree == _tree(target), 'complete current-App backup differs')
            report['package_checks'].append(_verify_package(root, backup, old_build, old_identity, old_sources,
                prior.get('executable_sha256'), output, 'backup' + old_build, current=False))
            report['bundle_tree_sha256'] = {'candidate': _tree_digest(new_tree), 'previous': _tree_digest(old_tree)}
            _directory_current(builds, directory_fd)
            _require(metadata.read_bytes() == prior_bytes and _file_state(metadata) == prior_state
                     and _tree(target) == old_tree and _tree(stage) == new_tree
                     and native.current_identity(root) == context['identity'] and preparation.snapshot_map(root) == context['mapping'],
                     'source, package, or current metadata changed before exchange')
            _require(not _process_check(report), 'test App started before exchange; publication deferred')
            _directory_current(builds, directory_fd)
            _swap(directory_fd, stage.name, target.name)
            swapped = True
            report.update(fixed_app_replaced=True, swapped_previous_package=str(stage))
            os.fsync(directory_fd)
            report['package_checks'].append(_verify_package(root, target, context['build'], context['identity'],
                context['sources'], expected_new, output, 'published' + context['build'], current=True))
            _require(_tree(target) == new_tree and _tree(stage) == old_tree and _tree(backup) == old_tree
                     and native.current_identity(root) == context['identity'] and preparation.snapshot_map(root) == context['mapping'],
                     'post-exchange package/source verification failed')
            _require(metadata.read_bytes() == prior_bytes and _file_state(metadata) == prior_state, 'metadata changed before commit')
            report.update(status='PASS_LOCAL_TEST_BUILD', metadata='COMMITTED', version='0.7.0',
                          executable_sha256=expected_new, finished_at=datetime.now(timezone.utc).isoformat())
            _commit_metadata(metadata, report, directory_fd)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            report.update(status='FAIL', reason=str(error), metadata='NOT_COMMITTED_OR_UNCERTAIN',
                          finished_at=datetime.now(timezone.utc).isoformat())
            if swapped:
                try:
                    _directory_current(builds, directory_fd)
                    _require(metadata.read_bytes() == prior_bytes and _file_state(metadata) == prior_state,
                             'metadata changed; rollback needs review')
                    _require(_tree(target) == new_tree and _tree(stage) == old_tree and _tree(backup) == old_tree,
                             'package changed; rollback needs review')
                    _require(not _process_check(report), 'App started; rollback deferred')
                    _directory_current(builds, directory_fd)
                    _swap(directory_fd, stage.name, target.name)
                    _require(_tree(target) == old_tree and _tree(stage) == new_tree, 'rollback verification differs')
                    report.update(rollback='SWAPPED_BACK_VERIFIED_' + old_build, fixed_app_replaced=False,
                                  metadata='NOT_COMMITTED_PRIOR_METADATA_VERIFIED')
                except (OSError, ValueError, subprocess.SubprocessError) as rollback_error:
                    report.update(rollback='DEFERRED_PRESERVED_ALL_PACKAGES', rollback_error=str(rollback_error))
            else:
                report['rollback'] = 'NOT_NEEDED_NO_EXCHANGE'
        _write_new(output / 'result.json', report)
        return report
    finally:
        os.close(directory_fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('prepared-report', 'automated', 'packaged-evidence', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args(argv)
    try:
        report = publish(ROOT, **vars(args))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(json.dumps({'status': 'NOT_RUN', 'reason': str(error)}, ensure_ascii=False))
        return 2
    print(json.dumps(report, ensure_ascii=False))
    return 1 if report['status'] == 'FAIL' else 0


if __name__ == '__main__':
    raise SystemExit(main())
