#!/usr/bin/env python3
"""Bound only newly registered compiler caches; never discover legacy data.

8GiB is an admission/checkpoint budget, not a filesystem quota. Products,
Intermediates, source, evidence, runtime supply and unregistered trees are not
automatic cleanup targets. CLI check/clear/run-native perform file management
or the explicitly supplied command; none selects tests or starts an App.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import fcntl
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
GIB = 1024 ** 3
MAX_BYTES = 8 * GIB
MAX_IDLE = 2
MAX_ACTIVE = 2
MAX_TRACKED = 4  # Includes review/orphan groups; tiny unknown groups cannot pile up.
RESERVE = {'swift': GIB, 'native': 3 * GIB}
NATIVE_CACHES = ('ModuleCache.noindex', 'Index.noindex', 'CompilationCache.noindex',
                 'SDKStatCaches.noindex', 'SDKExplicitPrecompiledModules',
                 'Build/Intermediates.noindex/SwiftExplicitPrecompiledModules')
NATIVE_CACHE_NAMES = frozenset(Path(relative).name for relative in NATIVE_CACHES)
LEASE_ENV = 'YT2ZH_COMPILER_CACHE_LEASE'
_SESSIONS = ContextVar('compiler_cache_sessions', default=None)


class CacheError(ValueError):
    pass


def managed_entry(function):
    """Release owned leases in finally; unexpected exits require review."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        sessions = []; context = _SESSIONS.set(sessions); completed = False
        try:
            result = function(*args, **kwargs); completed = True
            return result
        finally:
            abandoned = False
            for session in reversed(sessions):
                if session.closed: continue
                abandoned = True; session.uncertain = True
                try: session.finish(success=False)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    print('compiler cache lease requires review: ' + str(error), file=sys.stderr)
            _SESSIONS.reset(context)
            if completed and abandoned:
                raise CacheError('entry returned without explicitly closing its compiler cache lease')
    return wrapped


def _now():
    return datetime.now(timezone.utc).isoformat()


def _owned(root: Path, path: Path) -> Path:
    path = Path(os.path.abspath(path))
    if path == root or not path.is_relative_to(root):
        raise CacheError('cache path is outside its registry root')
    cursor = root
    for part in path.relative_to(root).parts:
        cursor /= part
        if cursor.is_symlink():
            raise CacheError('linked cache path/ancestor: ' + str(cursor))
    return path


def _protected_path(root: Path, path: Path) -> bool:
    if any(part.lower().endswith(('.app', '.xcresult'))
           or part.lower().startswith(('.failed-runtime-', '.runtime-rollback-'))
           for part in path.parts):
        return True
    for ancestor in (path, *path.parents):
        if ancestor != root and not ancestor.is_relative_to(root):
            return True
        for marker in ('runtime-manifest.json', 'alignment-runtime-manifest.json'):
            candidate = ancestor / marker
            if candidate.exists() or candidate.is_symlink():
                return True
        if ancestor == root:
            return False
    return True


def _home(root):
    home = _owned(root, root / 'build/compiler-cache')
    if _protected_path(root, home):
        raise CacheError('compiler cache registry cannot enter protected bundle/runtime data')
    return home


def _read(root):
    path = _owned(root, _home(root) / 'registry.json')
    if not path.exists():
        return {'schema': 1, 'root': str(root), 'groups': {}}
    if not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
        raise CacheError('invalid compiler cache registry')
    value = json.loads(path.read_text())
    if (value.get('schema') != 1 or value.get('root') != str(root)
            or not isinstance(value.get('groups'), dict)):
        raise CacheError('unrecognized compiler cache registry')
    for identifier, group in value['groups'].items():
        if (not isinstance(group, dict) or group.get('id') != identifier
                or re.fullmatch(r'[a-f0-9]{32}', identifier) is None):
            raise CacheError('invalid registered group identity')
        state, kind = group.get('state'), group.get('kind')
        if state not in ('ACTIVE', 'IDLE', 'RELEASED', 'REVIEW_REQUIRED') or kind not in RESERVE:
            raise CacheError('unknown registered group state/kind; explicit review required')
        reservation = group.get('reservation')
        if (type(reservation) is not int or reservation not in (0, RESERVE[kind])
                or state != 'RELEASED' and reservation != RESERVE[kind]):
            raise CacheError('invalid registered group admission reservation')
        for field in ('key', 'created', 'updated'):
            if not isinstance(group.get(field), str) or not group[field]:
                raise CacheError('missing registered group ' + field)
        if (not isinstance(group.get('paths'), list) or not group['paths']
                or not all(isinstance(path, str) for path in group['paths'])
                or len(set(group['paths'])) != len(group['paths'])
                or not isinstance(group.get('native_roots'), list)
                or not all(isinstance(path, str) for path in group['native_roots'])):
            raise CacheError('invalid registered cache path declarations')
        _paths(root, group)
        if state != 'RELEASED':
            if (type(group.get('pid')) is not int or group['pid'] < 1
                    or not isinstance(group.get('owner'), str) or not group['owner']
                    or not isinstance(group.get('token'), str)
                    or re.fullmatch(r'[a-f0-9]{32}', group['token']) is None):
                raise CacheError('invalid registered lease owner/token')
            workspaces = group.get('authorized_workspaces')
            if not isinstance(workspaces, list) or not workspaces:
                raise CacheError('explicit registered authorized workspaces required')
            for workspace in workspaces:
                if (not isinstance(workspace, str) or not Path(workspace).is_absolute()
                        or str(Path(os.path.abspath(workspace))) != workspace):
                    raise CacheError('invalid authorized workspace path')
                if Path(workspace) != root: _owned(root, Path(workspace))
        if 'child_uncertain' in group and type(group['child_uncertain']) is not bool:
            raise CacheError('invalid child-state uncertainty marker')
    for identifier, group in value['groups'].items():
        if group['state'] != 'RELEASED':
            _assert_disjoint(root, value, _paths(root, group), except_id=identifier)
    return value


def _write(root, value):
    home = _home(root)
    temporary = home / ('.registry-' + uuid.uuid4().hex)
    with temporary.open('x') as target:
        json.dump(value, target, ensure_ascii=False, indent=2)
        target.write('\n'); target.flush(); os.fsync(target.fileno())
    os.replace(temporary, home / 'registry.json')


@contextmanager
def _locked(root):
    home = _home(root)
    home.mkdir(parents=True, exist_ok=True)
    fd = os.open(home / '.registry.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield _read(root)
    finally:
        os.close(fd)


def _group_dir(root, identifier):
    if not re.fullmatch(r'[a-f0-9]{32}', identifier):
        raise CacheError('invalid compiler cache group identifier')
    return _owned(root, _home(root) / 'groups' / identifier)


def _lease_fd(root, identifier):
    return os.open(_group_dir(root, identifier) / 'lease.lock',
                   os.O_RDWR | os.O_NOFOLLOW)


def _walk(path):
    if not path.exists() and not path.is_symlink():
        return
    info = path.lstat()
    yield path, info
    if stat.S_ISDIR(info.st_mode):
        with os.scandir(path) as entries:
            children = sorted(entries, key=lambda entry: entry.name)
        for entry in children:
            yield from _walk(Path(entry.path))


def _paths(root, group):
    paths = []
    for value in group['paths']:
        if (Path(value).is_absolute()
                or str(Path(os.path.normpath(value))) != value):
            raise CacheError('registered cache paths must be canonical relative paths')
        paths.append(_owned(root, root / value))
    if group['kind'] == 'swift':
        if group['native_roots'] or paths != [_group_dir(root, group['id']) / 'module-cache']:
            raise CacheError('Swift cache path differs from its registered private group')
    elif group['kind'] == 'native':
        if any(not Path(value).is_absolute()
               or str(Path(os.path.abspath(value))) != value for value in group['native_roots']):
            raise CacheError('registered native roots must be canonical absolute paths')
        native_roots = [_owned(root, Path(value)) for value in group['native_roots']]
        if (not native_roots or any(not _native_root(root, path) for path in native_roots)
                or paths != [path / child for path in native_roots for child in NATIVE_CACHES]):
            raise CacheError('native cache paths differ from the registered controlled roots')
    else:
        raise CacheError('unrecognized registered compiler cache kind')
    for path in paths:
        if _protected_path(root, path):
            raise CacheError('sealed runtime/bundle/rollback data cannot be registered as cache')
        if path.name not in (*NATIVE_CACHE_NAMES, 'module-cache'):
            raise CacheError('unrecognized registered cache leaf root')
        if (path.name == 'module-cache'
                and not path.is_relative_to(_home(root) / 'groups')):
            raise CacheError('Swift cache must be inside its private registered group')
        if any(part in ('TestBuild', 'Resources', 'runtime', 'cache')
               or 'rollback' in part.lower() for part in path.relative_to(root).parts):
            raise CacheError('protected data cannot be registered as compiler cache')
    for index, path in enumerate(paths):
        if any(_overlap(path, other) for other in paths[index + 1:]):
            raise CacheError('one compiler group cannot declare overlapping cache roots')
    return paths


def _native_root(root, path):
    if not path.is_absolute() or str(Path(os.path.abspath(path))) != str(path):
        return False
    path = _owned(root, path)
    return (not _protected_path(root, path)
            and (path == root / 'app/build' or path.name == 'DerivedData'
            and any(path.is_relative_to(root / prefix) for prefix in
                    ('tests_evidence', 'app/tests_evidence', 'build/native', 'native_evidence'))))


def _overlap(first, second):
    return first == second or first.is_relative_to(second) or second.is_relative_to(first)


def _assert_disjoint(root, registry, paths, *, except_id=None):
    for identifier, group in registry['groups'].items():
        if identifier == except_id or group['state'] == 'RELEASED':
            continue
        if any(_overlap(path, other) for path in paths for other in _paths(root, group)):
            raise CacheError('cache roots already declared by non-released group: ' + identifier)


def _bytes(root, group):
    return sum(info.st_blocks * 512 for path in _paths(root, group)
               for _, info in _walk(path))


def _known_leaf(path, cache):
    name = path.name.lower()
    # A name/location alone never turns original diagnostic/source/JSON data
    # into disposable compiler output. Links/hardlinks are handled separately.
    if path.suffix.lower() in ('.json', '.jsonl', '.ndjson', '.log', '.dia', '.swift',
                               '.py', '.c', '.cc', '.cpp', '.h', '.m', '.mm'):
        return False
    if any(part.endswith('.xcresult') for part in path.relative_to(cache).parts):
        return False
    if path.suffix.lower() in ('.pcm', '.pch', '.swiftmodule', '.swiftdoc',
                              '.swiftsourceinfo', '.o', '.hmap', '.swiftdeps',
                              '.bc', '.ast', '.sdkstatcache', '.cache', '.cas'):
        return True
    if name in ('modules.timestamp', 'modulevalidation.timestamp') or name.endswith('.pcm.lock'):
        return True
    if cache.name == 'ModuleCache.noindex' and path.name == 'Session.modulevalidation':
        return True
    # Clang CAS leaf storage has an explicit opaque-object naming contract.
    if cache.name == 'CompilationCache.noindex':
        return re.fullmatch(r'[a-f0-9]{40,64}', name) is not None
    relative = path.relative_to(cache).parts
    if cache.name == 'Index.noindex' and len(relative) >= 4 and relative[:2] == ('DataStore', 'v5'):
        return (relative[2] in ('records', 'units')
                and re.fullmatch(r'[A-Za-z0-9_.-]+-[A-Z0-9]+', path.name) is not None)
    return False


def _reclaim(root, group):
    retained = []
    removed = 0
    for cache in _paths(root, group):
        entries = list(_walk(cache))
        for path, before in entries:
            if stat.S_ISDIR(before.st_mode):
                continue
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                    or not _known_leaf(path, cache)):
                retained.append(str(path.relative_to(root))); continue
            current = path.lstat()
            if current.st_nlink != 1 or (current.st_dev, current.st_ino, current.st_mode, current.st_nlink, current.st_size,
                    current.st_mtime_ns, current.st_ctime_ns) != (
                    before.st_dev, before.st_ino, before.st_mode, before.st_nlink, before.st_size,
                    before.st_mtime_ns, before.st_ctime_ns):
                retained.append(str(path.relative_to(root))); continue
            path.unlink(); removed += 1
        for path, info in reversed(entries):
            if stat.S_ISDIR(info.st_mode):
                try: path.rmdir()
                except OSError: pass  # Nonempty/changed directories survive.
        retained.extend(str(path.relative_to(root)) for path, info in _walk(cache)
                        if not stat.S_ISDIR(info.st_mode))
    retained = sorted(set(retained))
    group.update(state='REVIEW_REQUIRED' if retained else 'RELEASED', updated=_now(),
                 retained=retained, removed_compiler_leaves=removed)
    return {'state': group['state'], 'removed_compiler_leaves': removed, 'retained': retained}


def _budget(root, registry, reserve=0):
    groups = []
    for identifier, group in registry['groups'].items():
        if group['state'] == 'RELEASED': continue
        size = _bytes(root, group)
        state = group['state']
        if state == 'ACTIVE':
            fd = _lease_fd(root, identifier)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    state = 'ORPHANED'  # Read-only observation; no deletion/adoption.
                except BlockingIOError: pass
            finally: os.close(fd)
        groups.append({'id': identifier, 'state': state, 'allocated_bytes': size,
                       'admission_bytes': max(size, group['reservation'])
                       if state in ('ACTIVE', 'REVIEW_REQUIRED', 'ORPHANED') else size})
    idle = sum(group['state'] == 'IDLE' for group in groups)
    active = sum(group['state'] in ('ACTIVE', 'REVIEW_REQUIRED', 'ORPHANED') for group in groups)
    used = sum(group['admission_bytes'] for group in groups)
    over = (used + reserve > MAX_BYTES or idle > MAX_IDLE
            or active + bool(reserve) > MAX_ACTIVE
            or len(groups) + bool(reserve) > MAX_TRACKED)
    return {'status': 'OVER_BUDGET' if over else 'WITHIN_BUDGET',
            'scope': 'REGISTERED_COMPILER_CACHE_ADMISSION_NOT_FILESYSTEM_QUOTA',
            'allocated_bytes': sum(group['allocated_bytes'] for group in groups),
            'admission_bytes': used, 'reserved_next_bytes': reserve,
            'limits': {'bytes': MAX_BYTES, 'idle_groups': MAX_IDLE,
                       'active_groups': MAX_ACTIVE, 'tracked_groups': MAX_TRACKED},
            'idle_groups': idle, 'active_groups': active, 'groups': groups}


def _validated_owner(workspace, value):
    claim = json.loads(value)
    root = Path(claim['root']).resolve(strict=True)
    if workspace != root and not workspace.is_relative_to(root):
        raise CacheError('parent cache owner is outside the workspace ancestor')
    group = _read(root)['groups'][claim['id']]
    actual = os.fstat(int(claim['fd']))
    expected = (_group_dir(root, claim['id']) / 'lease.lock').lstat()
    if ((actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino)
            or group.get('token') != claim['token'] or group.get('state') != 'ACTIVE'
            or str(workspace) not in group.get('authorized_workspaces', [])):
        raise CacheError('parent cache token/descriptor/authorized workspace mismatch')
    fcntl.flock(int(claim['fd']), fcntl.LOCK_EX | fcntl.LOCK_NB)
    return root, claim, group


def _canonical_owner(root):
    if os.environ.get(LEASE_ENV):
        return _validated_owner(root, os.environ[LEASE_ENV])[0]
    if any((ancestor / 'tools/compiler_cache_retention.py').is_file() for ancestor in root.parents):
        raise CacheError('nested snapshot requires a verified canonical-owner lease')
    return root


def check_budget(root=ROOT, *, reserve_kind=None):
    root = _canonical_owner(Path(root).resolve(strict=True))
    if reserve_kind is not None and reserve_kind not in RESERVE:
        raise CacheError('unknown compiler cache reservation kind')
    return _budget(root, _read(root), RESERVE.get(reserve_kind, 0))


def _trim(root, registry, *, reserve=0, clear=False):
    # Only explicitly cleanly-closed IDLE groups are eligible. Active, orphaned
    # and review-required groups are never treated as successful idle caches.
    report = _budget(root, registry, reserve)
    for identifier, group in sorted(registry['groups'].items(), key=lambda pair: pair[1]['updated']):
        if group['state'] != 'IDLE': continue
        if not clear and report['status'] == 'WITHIN_BUDGET': break
        fd = _lease_fd(root, identifier)
        try:
            try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: continue
            _reclaim(root, group)
        finally: os.close(fd)
        report = _budget(root, registry, reserve)
    return report


def _require_exited(pid, *, process_group=False):
    if type(pid) != int or pid <= 1:
        raise CacheError('positive application process identity required')
    try:
        (os.killpg if process_group else os.kill)(pid, 0)
    except ProcessLookupError:
        return
    raise CacheError('reviewed PID or process group is still present')


def _postbuild_exit_receipts(root, group, result, result_path, followup):
    if (len(group['native_roots']) != 1 or group['outcome'] != 'FAILURE'
            or group['authorized_workspaces'] != [str(root)]):
        raise CacheError('standalone native product owner required')
    derived = Path(group['native_roots'][0])
    build_path = _owned(root, derived.parent / 'result.json')
    product = _owned(root, Path(result['executable']))
    suffix = product.relative_to(derived / 'Build/Products/Debug').parts
    if (len(suffix) != 4 or suffix != (suffix[3] + '.app', 'Contents', 'MacOS', suffix[3])
            or not product.is_file() or not (derived.parent / 'Build.xcresult/Info.plist').is_file()):
        raise CacheError('consumer product must be bound to the registered build')
    followup = _owned(root, Path(followup).absolute())
    if followup.parent.parent != result_path.parent.parent or followup.is_symlink():
        raise CacheError('the consumer follow-up must belong to the same evidence run')
    build_bytes = build_path.read_bytes()
    proof_bytes = followup.read_bytes()
    build = json.loads(build_bytes)
    proof = json.loads(proof_bytes)
    events = [e.get('event') for e in result.get('events', [])]
    child_pids = result.get('initial_child_pids', [])
    app_pid = result.get('pid')
    if (build.get('scope') != 'native_development_NOT_user_acceptance' or build.get('status') != 'PASS_NATIVE_DEVELOPMENT_ONLY'
            or build.get('xcode_build') != 'PASS' or build.get('compiler_cache', {}).get('status') != 'IDLE'
            or build.get('compiler_cache', {}).get('id') != group['id'] or not build.get('finished_at')
            or result.get('status') != 'FAIL' or result.get('app_exit_code') != 0 or result.get('quit_request') != 'true'
            or not {'sidecar_ready', 'sidecar_stopped', 'app_terminate'}.issubset(events)
            or not child_pids or not all(isinstance(p, str) and p.isdecimal() and int(p) > 1 for p in child_pids)
            or not result.get('remaining_children') or not set(result['remaining_children']).issubset(child_pids)
            or _owned(root, followup.parent / proof['raw']) != result_path
            or not proof.get('ready') or not proof.get('app_terminate') or proof.get('app_exit') != 0
            or proof.get('pids') != {str(pid): 'exited' for pid in [app_pid, *child_pids]}):
        raise CacheError('postbuild product, process, or terminal evidence differs')
    _require_exited(app_pid, process_group=True)
    for pid in [app_pid, *(int(p) for p in child_pids)]:
        _require_exited(pid)
    return build_bytes + proof_bytes


def _closed_native_owner(root, group, followup=None):
    owner = _owned(root, Path(group['owner']))
    if group['kind'] != 'native' or group['state'] != 'REVIEW_REQUIRED' or group.get('child_uncertain') or group.get('reason'):
        raise CacheError('only a normally terminated native group is eligible')
    result_path = _owned(root, owner / 'result.json')
    if not stat.S_ISREG(result_path.lstat().st_mode) or result_path.stat().st_nlink != 1:
        raise CacheError('independent terminal native report required')
    receipt = result_path.read_bytes()
    result = json.loads(receipt)
    if followup is not None:
        lifecycle = _postbuild_exit_receipts(root, group, result, result_path, followup)
        _require_exited(group['pid'])
        return owner, hashlib.sha256(receipt + lifecycle).hexdigest()
    if result.get('compiler_cache', {}).get('id') != group['id']:
        raise CacheError('terminal receipt does not match the registered group')
    if group.get('outcome') == 'FAILURE':
        if (group['native_roots'] != [str(owner / 'DerivedData')] or group['authorized_workspaces'] != [str(root)]
                or result.get('scope') != 'native_development_NOT_user_acceptance' or result.get('status') != 'FAIL'
                or not result.get('finished_at') or not any(step.get('name') == 'xcode_build'
                    and step.get('status') == 'FAIL' and step.get('exit_code') == 65 for step in result.get('steps', []))):
            raise CacheError('no matching completed Xcode build-failure receipt')
    elif group.get('outcome') == 'SUCCESS' and group['authorized_workspaces'] == [str(root)]:
        # A direct Xcode build owns its DerivedData itself. Its terminal
        # receipt is independent of the separate package publication path.
        steps = [step for step in result.get('steps', []) if step.get('name') == 'xcode_build']
        if (group['native_roots'] != [str(owner / 'DerivedData')]
                or result.get('scope') != 'native_development_NOT_user_acceptance'
                or result.get('status') != 'PASS_NATIVE_DEVELOPMENT_ONLY'
                or result.get('xcode_build') != 'PASS' or not result.get('finished_at')
                or result['compiler_cache'].get('status') != 'IDLE'
                or len(steps) != 1 or steps[0].get('exit_code') != 0 or steps[0].get('status') != 'PASS'
                or not _owned(root, owner / 'Build.xcresult/Info.plist').is_file()):
            raise CacheError('no matching completed standalone Xcode build receipt')
    elif group.get('outcome') == 'SUCCESS':
        workspace = owner / 'workspace'
        child = _owned(root, workspace / 'tests_evidence/native/result.json')
        publication = json.loads(_owned(root, root / 'TestBuild/build-info.json').read_bytes())
        child_bytes = child.read_bytes()
        child_receipt = json.loads(child_bytes)
        evidence_hashes = publication.get('evidence_sha256', {})
        if (group['native_roots'] != [str(child.parent / 'DerivedData')]
                or group['authorized_workspaces'] != [str(root), str(workspace)]
                or publication.get('scope') != 'local_test_app_publication_only'
                or publication.get('status') != 'PASS_LOCAL_TEST_BUILD' or publication.get('metadata') != 'COMMITTED'
                or publication.get('preparation_evidence') != str(result_path)
                or evidence_hashes.get(str(result_path.relative_to(root))) != hashlib.sha256(receipt).hexdigest()
                or evidence_hashes.get(str(child.relative_to(root))) != hashlib.sha256(child_bytes).hexdigest()
                or result.get('scope') != 'offline_local_test_build_preparation_not_publication'
                or result.get('status') != 'PASS_OFFLINE_NATIVE_AND_LOCAL_TEST_BUILD_PREPARED'
                or result['compiler_cache'].get('status') != 'IDLE'
                or result.get('source_snapshot_root') != str(workspace) or result.get('native_evidence') != str(child)
                or publication.get('source_identity') != result.get('source_identity')
                or child_receipt.get('source_identity') != result.get('source_identity')
                or child_receipt.get('status') != 'PASS_NATIVE_DEVELOPMENT_ONLY'
                or child_receipt.get('compiler_cache', {}).get('id') != group['id']
                or child_receipt.get('compiler_cache', {}).get('status') != 'BORROWED_PARENT_LEASE'
                or child_receipt.get('compiler_cache', {}).get('child_uncertain', False)):
            raise CacheError('published parent and child closure receipts do not match')
    else:
        raise CacheError('successful publication or normal failure required')
    _require_exited(group['pid'])
    return owner, hashlib.sha256(receipt).hexdigest()


def _closed_request_owner(root, group, crash_path):
    """A signal from a waited-for Swift executable needs the OS crash record."""
    owner = _owned(root, Path(group['owner']))
    if (group['state'] != 'REVIEW_REQUIRED' or group.get('outcome') != 'FAILURE'
            or group.get('reason') != 'child process state uncertain; no automatic reclamation'
            or group.get('authorized_workspaces') != [str(root)] or group.get('child_uncertain')
            or not owner.is_relative_to(root / 'tests_evidence') or crash_path is None):
        raise CacheError('a closed Swift request failure and an original crash report are required')
    crash_root = Path.home() / 'Library/Logs/DiagnosticReports'
    if (crash_path.parent != crash_root or crash_path.suffix != '.ips'
            or crash_path != crash_path.resolve(strict=True)):
        raise CacheError('expected an original local DiagnosticReports IPS file')
    receipt_path = _owned(root, owner / 'result.json')
    executable = _owned(root, owner / 'scratch/services-checks')
    log = _owned(root, owner / 'services_behavior.log')
    for path in (receipt_path, crash_path, executable, log):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise CacheError('independent locally owned request evidence required')
    if crash_path.stat().st_size > 4 * 1024 * 1024 or receipt_path.stat().st_size > 8 * 1024 * 1024:
        raise CacheError('oversized request or crash report')
    raw = receipt_path.read_bytes()
    ips = crash_path.read_bytes()
    header_bytes, separator, body_bytes = ips.partition(b'\n')
    if not separator:
        raise CacheError('missing IPS body')
    header, crash = json.loads(header_bytes), json.loads(body_bytes)
    result = json.loads(raw)
    cached = result.get('compiler_cache', {})
    steps = result.get('steps', [])
    failed = steps[-1] if steps else {}
    compiler = steps[-2] if len(steps) > 1 else {}
    args = compiler.get('command', [])
    cache_path, = _paths(root, group)
    def contains_option(option, value):
        return args.count(option) == 1 and args[args.index(option)+1:args.index(option)+2] == [str(value)]
    if (result.get('scope') != 'Foundation_Combine_request_behavior_NOT_Xcode_or_UI'
            or result.get('status') != 'FAIL' or result.get('behavior_status') != 'FAIL'
            or cached.get('id') != group['id'] or cached.get('status') != 'REVIEW_REQUIRED'
            or not steps or any(step.get('exit_code') != 0 for step in steps[:-1])
            or compiler.get('name') != 'services_compile' or not contains_option('-module-cache-path', cache_path)
            or not contains_option('-o', executable)
            or failed.get('name') != 'services_behavior' or failed.get('exit_code') != -5
            or failed.get('command') != [str(executable)] or failed.get('log') != log.name
            or b'Fatal error:' not in log.read_bytes()):
        raise CacheError('Swift request failure does not match the compiled executable and cache')
    termination = crash.get('termination', {})
    exception = crash.get('exception', {})
    child = crash.get('pid')
    times = [datetime.fromisoformat(result['started_at']),
             datetime.strptime(crash['procLaunch'], '%Y-%m-%d %H:%M:%S.%f %z'),
             datetime.strptime(crash['captureTime'], '%Y-%m-%d %H:%M:%S.%f %z'),
             datetime.fromisoformat(result['finished_at'])]
    if (not all(t.tzinfo for t in times) or times != sorted(times) or crash.get('parentPid') != group['pid']
            or crash.get('procName') != executable.name or header.get('app_name') != executable.name
            or type(child) is not int or child <= 1 or child == group['pid']
            or termination.get('namespace') != 'SIGNAL' or termination.get('code') != 5
            or exception.get('signal') != 'SIGTRAP'):
        raise CacheError('process, signal, or termination time differs from the failed request')
    slice_id = str(header.get('slice_uuid', '')).lower()
    images = [image for image in crash.get('usedImages', []) if image.get('name') == executable.name]
    uuid = subprocess.run(['/usr/bin/dwarfdump', '--uuid', str(executable)], capture_output=True, text=True,
                          check=True, timeout=15).stdout.strip()
    if (len(images) != 1 or not re.fullmatch(r'[a-f0-9-]{36}', slice_id)
            or str(images[0].get('uuid', '')).lower() != slice_id
            or uuid.lower() != f'uuid: {slice_id} (arm64) {executable}'.lower()):
        raise CacheError('crashed Mach-O UUID differs from the retained binary')
    _require_exited(group['pid'])
    _require_exited(child)
    busy = subprocess.run(['/usr/sbin/lsof', '-nP', '-Fp', '+D', str(executable.parent)],
                          capture_output=True, timeout=30)
    if busy.returncode != 1 or busy.stdout or busy.stderr:
        raise CacheError('request executable occupancy busy or inconclusive')
    digest = hashlib.sha256(raw + ips)
    for path in (executable, log):
        with path.open('rb') as source:
            digest.update(hashlib.file_digest(source, 'sha256').digest())
    return owner, digest.hexdigest()


def _review_leaf(cache, relative, path, info):
    # Post-failure archival is separate from automatic reclamation. Recognise
    # exactly the generic v1.1 CAS store and v5 Clang index record encodings.
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise CacheError('non-regular or shared review leaf: ' + str(path))
    with path.open('rb') as source:
        prefix = source.read(8)
        if cache.name == 'module-cache':
            recognized = (relative == 'modules.timestamp' and not info.st_size
                          or re.fullmatch(r'[A-Za-z0-9_+.-]+-[A-Z0-9]+[.]swiftmodule', relative)
                          and prefix == b'---\npath'
                          or re.fullmatch(r'[A-Z0-9]+/[A-Za-z0-9_+.-]+-[A-Z0-9]+[.]pcm', relative)
                          and prefix == bytes.fromhex('cffaedfe0c000001'))
        elif cache.name == 'CompilationCache.noindex':
            if relative == 'generic/lock' or re.fullmatch(r'generic/v1[.]1/(actions|data|index)[.]v1[.]shared', relative):
                recognized = info.st_size == 0
            else:
                recognized = bool(re.fullmatch(r'generic/v1[.]1/(actions|data|index)[.]v1', relative)
                                  and prefix == bytes.fromhex('53ba7ada01000000'))
        else:
            recognized = bool(cache.name == 'Index.noindex' and prefix.startswith(b'IDXR')
                              and re.fullmatch(r'DataStore/v5/records/[A-Z0-9]{2}/[A-Za-z0-9_.+-]+-[A-Z0-9]+', relative))
        if not recognized:
            raise CacheError('unrecognized review leaf, preserving original: ' + str(path))
        source.seek(0)
        digest = hashlib.sha256()
        for block in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(block)
        return digest.hexdigest()


def _review_snapshot(root, group, archive):
    files, trees = {}, {}
    for cache in _paths(root, group):
        archived = _owned(root, archive / cache.name)
        if cache.exists() and archived.exists():
            raise CacheError('both original and archived cache root exist')
        location = archived if archived.exists() else cache
        if not location.exists(): continue
        if not stat.S_ISDIR(location.lstat().st_mode):
            raise CacheError('cache root must be an independent directory')
        # A single rename preserves sparse data, filesystem metadata, and all
        # directory entries, including across an interrupted sequence of roots.
        for path, info in _walk(location):
            rel = path.relative_to(location)
            key = str((cache / rel).relative_to(root))
            if stat.S_ISDIR(info.st_mode):
                prefix = str(rel)
                known = (cache.name == 'module-cache' and (prefix == '.' or re.fullmatch(r'[A-Z0-9]+', prefix))
                         or cache.name == 'CompilationCache.noindex' and prefix in ('.', 'generic', 'generic/v1.1')
                         or cache.name == 'Index.noindex' and (prefix in ('.', 'DataStore', 'DataStore/v5',
                            'DataStore/v5/records') or re.fullmatch(r'DataStore/v5/records/[A-Z0-9]{2}', prefix)))
                if not known: raise CacheError('unrecognized directory, preserving original: ' + str(path))
                trees[key] = [info.st_dev, info.st_ino, info.st_mode]
            else:
                files[key] = {'sha256': _review_leaf(cache, str(rel), path, info), 'bytes': info.st_size,
                              'inode': info.st_ino, 'device': info.st_dev, 'mode': info.st_mode,
                              'mtime_ns': info.st_mtime_ns}
        busy = subprocess.run(['/usr/sbin/lsof', '-nP', '-F', 'p', '+D', str(location)],
                              capture_output=True, timeout=30)
        if busy.returncode != 1 or busy.stdout or busy.stderr:
            raise CacheError('cache occupancy check busy or inconclusive: ' + str(location))
    if not files or (group['kind'] == 'native' and set(files) != set(group.get('retained', []))):
        raise CacheError('live file list differs from retained registry entries')
    return {'files': files, 'directories': trees}


def _archive_reviewed_native(root, identifier, token, followup=None):
    with _locked(root) as registry:
        group = registry['groups'].get(identifier)
        if not group: raise CacheError('unknown review group')
        fd = _lease_fd(root, identifier)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if group['kind'] == 'swift':
                owner, receipt = _closed_request_owner(root, group, followup)
            else:
                owner, receipt = _closed_native_owner(root, group, followup)
            archive_parent = root / 'tests_evidence' if group['outcome'] == 'SUCCESS' else owner.parent
            archive = _owned(root, archive_parent / ('reviewed-compiler-cache-' + identifier))
            manifest = _owned(root, archive / 'plan.json')
            plan = {'group': identifier, 'owner': str(owner), 'receipt_sha256': receipt,
                    'archive': str(archive), **_review_snapshot(root, group, archive)}
            digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
            if archive.exists():
                if not manifest.is_file() or json.loads(manifest.read_bytes()) != plan:
                    raise CacheError('archive already exists with no matching review plan')
            if token is None:
                return {'status': 'PLAN_ONLY', 'token': digest, **plan}
            if token != digest:
                raise CacheError('review token differs from locked current inventory')
            if not archive.exists():
                archive.mkdir(mode=0o700)
                with manifest.open('x') as target:
                    json.dump(plan, target, indent=2); target.flush(); os.fsync(target.fileno())
            for cache in _paths(root, group):
                if cache.exists():
                    archived = _owned(root, archive / cache.name)
                    if archived.exists(): raise CacheError('refusing to replace archived tree')
                    cache.rename(archived)
            if (_review_snapshot(root, group, archive) != {k: plan[k] for k in ('files', 'directories')}
                    or any(path.exists() for path in _paths(root, group))):
                raise CacheError('archive verification incomplete; group retained for review')
            group.update(state='RELEASED', updated=_now(), archived_retained=str(manifest),
                         review_plan_sha256=digest)
            _write(root, registry)
            return {'status': 'RELEASED', 'token': digest, 'archive': str(archive),
                    'verified_leaves': len(plan['files']), 'budget': _budget(root, registry)}
        finally:
            os.close(fd)


class Session:
    def __init__(self, root, owner, kind, *, compiler=None, context=None, native_roots=(), authorized_workspaces=()):
        self.workspace_root = Path(root).resolve(strict=True)
        self.root = self.workspace_root
        self.owner = str(owner)
        self.kind = kind
        self.fd = None
        self.borrowed = False
        self.uncertain = False
        self.closed = False
        if _SESSIONS.get() is not None: _SESSIONS.get().append(self)
        self.native_roots = tuple(Path(os.path.abspath(path)) for path in native_roots)
        self.parent_fd = None
        inherited = os.environ.get(LEASE_ENV)
        if inherited:
            claim, parent = self._validate_claim(inherited)
            self.root = Path(claim['root']).resolve(strict=True)
            self.parent_fd = int(claim['fd'])
            if (kind == 'native' and parent['kind'] == 'native'
                    and set(map(str, self.native_roots)).issubset(parent['native_roots'])):
                self.identifier, self.fd, self.token = claim['id'], self.parent_fd, claim['token']
                self.borrowed = True
                self.borrowed_fd_is_child_copy = parent['pid'] != os.getpid()
                return
            if kind == 'native':
                raise CacheError('native child is outside its parent lease cache scope')
        elif any((ancestor / 'tools/compiler_cache_retention.py').is_file()
                 for ancestor in self.workspace_root.parents):
            raise CacheError('nested snapshot requires a verified canonical-owner lease')
        if kind not in RESERVE: raise CacheError('unknown compiler cache kind')
        for path in self.native_roots:
            _owned(self.root, path)
            if not _native_root(self.root, path):
                raise CacheError('native cache root is not a controlled build output')
        if kind == 'native' and not self.native_roots:
            raise CacheError('explicit native DerivedData roots required')
        if compiler:
            if not isinstance(context, str) or not context:
                raise CacheError('explicit compiler target/SDK context required')
            executable = Path(compiler).resolve(strict=True); info = executable.stat()
            selection = {name: os.environ.get(name) for name in ('DEVELOPER_DIR', 'SDKROOT', 'TOOLCHAINS')}
            key = json.dumps({'compiler': str(executable), 'compiler_stat':
                [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns],
                'target_context': context, 'architecture': platform.machine(), 'selection': selection}, sort_keys=True)
            # A launcher plus implicit Xcode/SDK selection is not a stable
            # cross-run toolchain identity. Keep reuse within this run only.
            if not selection['DEVELOPER_DIR'] or not selection['SDKROOT']:
                key += ':unresolved-selection:' + uuid.uuid4().hex
        else:
            key = '|'.join(map(str, self.native_roots))
        with _locked(self.root) as registry:
            for identifier, group in registry['groups'].items():
                if group['state'] != 'IDLE' or group['kind'] != kind or group['key'] != key: continue
                _assert_disjoint(self.root, registry, _paths(self.root, group), except_id=identifier)
                fd = _lease_fd(self.root, identifier)
                try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError: os.close(fd); continue
                self.fd, self.identifier = fd, identifier
                break
            if self.fd is None:
                if kind == 'native':
                    candidate = {'kind': 'native', 'native_roots': list(map(str, self.native_roots)),
                                 'paths': [str((path / child).relative_to(self.root))
                                           for path in self.native_roots for child in NATIVE_CACHES]}
                    native_paths = _paths(self.root, candidate)
                    _assert_disjoint(self.root, registry, native_paths)
                    for native_root in self.native_roots:
                        for child in NATIVE_CACHES:
                            path = native_root / child
                            if path.exists() or path.is_symlink():
                                raise CacheError('unregistered existing cache requires explicit review: ' + str(path))
                report = _trim(self.root, registry, reserve=RESERVE[kind])
                if report['status'] != 'WITHIN_BUDGET':
                    _write(self.root, registry)
                    raise CacheError('compiler cache budget requires review: ' + json.dumps(report))
                self.identifier = uuid.uuid4().hex
                folder = _group_dir(self.root, self.identifier)
                folder.mkdir(parents=True)
                self.fd = os.open(folder / 'lease.lock', os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                paths = ([folder / 'module-cache'] if kind == 'swift' else
                         native_paths)
                _assert_disjoint(self.root, registry, paths)
                registry['groups'][self.identifier] = {'id': self.identifier, 'kind': kind, 'key': key,
                    'paths': [str(path.relative_to(self.root)) for path in paths],
                    'native_roots': list(map(str, self.native_roots)), 'created': _now(), 'updated': _now(),
                    'state': 'RELEASED', 'reservation': 0}
            self.token = uuid.uuid4().hex
            group = registry['groups'][self.identifier]
            previous = dict(group)
            group.update(state='ACTIVE', token=self.token, pid=os.getpid(), owner=self.owner,
                         reservation=RESERVE[kind], updated=_now(),
                         authorized_workspaces=[str(self.workspace_root), *map(str, authorized_workspaces)])
            projected = _trim(self.root, registry)
            if projected['status'] != 'WITHIN_BUDGET':
                group.clear(); group.update(previous)
                os.close(self.fd); self.fd = None
                _write(self.root, registry)
                raise CacheError('compiler cache admission requires review: ' + json.dumps(projected))
            _write(self.root, registry)
        if kind == 'swift': self.module_cache.mkdir(parents=True, exist_ok=True)

    def _validate_claim(self, value):
        _, claim, group = _validated_owner(self.workspace_root, value)
        return claim, group

    @property
    def module_cache(self):
        return _group_dir(self.root, self.identifier) / 'module-cache'

    @property
    def pass_fds(self):
        return tuple(sorted({fd for fd in (self.fd, self.parent_fd) if fd is not None}))

    def environment(self, environment=None):
        result = dict(os.environ if environment is None else environment)
        result[LEASE_ENV] = json.dumps({'root': str(self.root), 'id': self.identifier,
                                      'fd': self.fd, 'token': self.token})
        return result

    def checkpoint(self):
        report = check_budget(self.root)
        if report['status'] != 'WITHIN_BUDGET':
            raise CacheError('compiler cache checkpoint requires review: ' + json.dumps(report))
        return report

    def finish(self, *, success):
        if self.closed: return self.report
        if self.fd is None:
            self.closed = True
            self.report = {'status': 'REVIEW_REQUIRED', 'reason': 'lease acquisition did not complete'}
            return self.report
        if self.borrowed:
            if self.uncertain:
                with _locked(self.root) as registry:
                    registry['groups'][self.identifier]['child_uncertain'] = True
                    _write(self.root, registry)
            if self.borrowed_fd_is_child_copy:
                os.close(self.fd); self.fd = None
            self.closed = True
            self.report = {'status': 'BORROWED_PARENT_LEASE', 'id': self.identifier,
                           'cleanup': 'DEFERRED_TO_PARENT_CONSUMERS', 'child_uncertain': self.uncertain}
            return self.report
        try:
            with _locked(self.root) as registry:
                group = registry['groups'][self.identifier]
                group.update(updated=_now(), outcome='SUCCESS' if success else 'FAILURE')
                if self.uncertain or group.get('child_uncertain'):
                    group['state'] = 'REVIEW_REQUIRED'
                    group['reason'] = 'child process state uncertain; no automatic reclamation'
                elif success:
                    group['state'] = 'IDLE'
                else:
                    _reclaim(self.root, group)
                # Our descriptor is still held here. Reclaim other idle groups;
                # never unlock an inherited parent's open-file description.
                report = _trim(self.root, registry)
                if report['status'] != 'WITHIN_BUDGET' and group['state'] == 'IDLE':
                    _reclaim(self.root, group)
                    report = _budget(self.root, registry)
                _write(self.root, registry)
                self.report = {'status': group['state'], 'id': self.identifier, 'budget': report}
                if report['status'] != 'WITHIN_BUDGET': self.report['status'] = 'REVIEW_REQUIRED'
        finally:
            os.close(self.fd); self.fd = None; self.closed = True
        return self.report


def _run_core(root, output, filters, full):
    from native_development import current_identity
    if not output.is_absolute() or output.exists() or output.is_symlink():
        raise CacheError('run-core requires a new absolute evidence output directory')
    output = _owned(root, output)
    if (not any(output.is_relative_to(root / prefix) and output != root / prefix
                for prefix in ('tests_evidence', 'app/tests_evidence', 'build/native', 'native_evidence'))
            or _protected_path(root, output)):
        raise CacheError('run-core output must be a fresh child of a controlled evidence root')
    selected = list(dict.fromkeys(filters or []))
    if any(not value.strip() for value in selected) or bool(selected) == bool(full):
        raise CacheError('select explicit nonempty Core filters or --full, never both')
    identity = current_identity(root)
    report = {'schema': 1, 'scope': 'SWIFT_CORE_ONLY_NOT_FULL_PROJECT_GATE',
              'coverage': 'full_swift_core' if full else 'selected_swift_core',
              'selection': selected, 'source_identity': identity,
              'source_identity_scheme': 'native_development.current_identity',
              'started_at': _now(), 'tests': 0, 'timeout_seconds': 120,
              'xcode': 'NOT_RUN', 'ui': 'NOT_RUN', 'audio_playback': 'NOT_RUN'}
    compiler = shutil.which('swift')
    if not compiler:
        output.mkdir(parents=True)
        report.update(status='NOT_RUN', reason='Swift toolchain absent', finished_at=_now())
        with (output / 'result.json').open('x') as target: json.dump(report, target, indent=2)
        return report, 2
    session = Session(root, output, 'swift', compiler=compiler,
                      context=platform.machine() + '-swiftpm-core-host')
    code, text, success, output_created = 1, '', False, False
    scratch = output / 'core-scratch'
    scratch_stamp = None
    child_finished = False
    report.update(scratch=str(scratch), scratch_lifecycle='NOT_CREATED', command_attempted=False)
    try:
        output.mkdir(parents=True)
        output_created = True
        scratch.mkdir()
        info = scratch.lstat()
        scratch_stamp = (info.st_dev, info.st_ino)
        report['scratch_lifecycle'] = 'ACTIVE'
        command = [compiler, 'test', '--package-path', str(root / 'app'),
                   '--scratch-path', str(scratch), '--cache-path', str(scratch / 'package-cache'),
                   '-Xswiftc', '-module-cache-path', '-Xswiftc', str(session.module_cache),
                   '-Xcc', '-fmodules-cache-path=' + str(session.module_cache)]
        if platform.system() == 'Darwin': command.append('--disable-sandbox')
        if selected:
            command += ['--filter', '|'.join('(?:' + value + ')' for value in selected)]
        report['command'] = command
        session.checkpoint()
        report['command_attempted'] = True
        try:
            result = subprocess.run(command, cwd=root, env=session.environment(),
                pass_fds=session.pass_fds, capture_output=True, text=True, timeout=120)
            child_finished = True
            code, text = result.returncode, result.stdout + result.stderr
            if code < 0: session.uncertain = True
        except subprocess.TimeoutExpired as error:
            session.uncertain = True; code = 124
            def decoded(value): return value.decode(errors='replace') if isinstance(value, bytes) else value or ''
            text = decoded(error.stdout) + decoded(error.stderr) + '\nCore command timed out after 120s\n'
        except OSError as error:
            session.uncertain = True
            code, text = 1, repr(error)
        counts = re.findall(r'Executed (\d+) tests?, with (\d+) failures?', text)
        report['tests'] = max((int(total) for total, _ in counts), default=0)
        report['source_identity_after'] = current_identity(root)
        success = (code == 0 and report['tests'] > 0
                   and all(int(failures) == 0 for _, failures in counts)
                   and report['source_identity_after'] == identity)
        if report['source_identity_after'] != identity:
            report['reason'] = 'sources changed during Core command'
        elif code == 0 and not report['tests']:
            report['reason'] = 'Core selection did not execute any reported tests'
        session.checkpoint()
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        session.uncertain = True; success = False
        report['reason'] = type(error).__name__ + ': ' + str(error)
    except BaseException as error:
        session.uncertain = True; success = False
        report['reason'] = type(error).__name__ + ': ' + str(error)
        raise
    finally:
        if scratch_stamp is not None:
            if child_finished and not session.uncertain:
                try:
                    owned_scratch = _owned(root, scratch)
                    info = owned_scratch.lstat()
                    if (not stat.S_ISDIR(info.st_mode)
                            or (info.st_dev, info.st_ino) != scratch_stamp):
                        raise CacheError('Core scratch identity changed before retirement')
                    shutil.rmtree(owned_scratch)
                    report['scratch_lifecycle'] = 'RETIRED_AFTER_CONFIRMED_EXIT'
                except (OSError, ValueError) as error:
                    session.uncertain = True; success = False
                    report.update(scratch_lifecycle='RETAINED_OR_PARTIAL_REVIEW_REQUIRED',
                                  reason='Core scratch retirement failed: ' + str(error))
            else:
                report['scratch_lifecycle'] = 'RETAINED_REVIEW_REQUIRED'
        try:
            cache_report = session.finish(success=success)
        except (OSError, ValueError, KeyError, TypeError) as error:
            success = False
            cache_report = {'status': 'REVIEW_REQUIRED', 'reason': str(error)}
        report['compiler_cache'] = cache_report
        if cache_report['status'] == 'REVIEW_REQUIRED': success = False
        report.update(exit_code=code, child_state_known=child_finished and not session.uncertain,
            status='PASS_FULL_SWIFT_CORE_ONLY' if success and full else
                   'PASS_SELECTED_SWIFT_CORE_ONLY' if success else 'FAIL', finished_at=_now())
        if output_created:
            with (output / 'swift-core.log').open('x') as target:
                target.write(text or report.get('reason', '') + '\n')
            with (output / 'result.json').open('x') as target:
                json.dump(report, target, ensure_ascii=False, indent=2); target.write('\n')
    if not output_created:
        raise CacheError(report.get('reason', 'Core evidence directory could not be created'))
    return report, 0 if success else 1


@managed_entry
def _cli(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    commands = parser.add_subparsers(dest='action', required=True)
    check = commands.add_parser('check'); check.add_argument('--reserve-kind', choices=RESERVE)
    clear = commands.add_parser('clear'); clear.add_argument('--apply', action='store_true')
    clear.add_argument('--review-group'); clear.add_argument('--token'); clear.add_argument('--consumer-exit', type=Path)
    core = commands.add_parser('run-core')
    core.add_argument('--output', type=Path, required=True)
    selection = core.add_mutually_exclusive_group(required=True)
    selection.add_argument('--filter', action='append', help='Core filter regex; repeats are unioned into one command')
    selection.add_argument('--full', action='store_true', help='Explicitly run all Swift Core tests only')
    for name in ('run-native', 'verify-native-lease'):
        command = commands.add_parser(name)
        command.add_argument('--derived-data', type=Path, action='append', required=True)
        if name == 'run-native':
            command.add_argument('--owner', required=True); command.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv); root = args.root.resolve(strict=True)
    if args.action == 'check':
        report = check_budget(root, reserve_kind=args.reserve_kind)
    elif args.action == 'clear':
        if args.review_group:
            if bool(args.token) != args.apply: raise CacheError('review apply requires matching token')
            report = _archive_reviewed_native(root, args.review_group, args.token, args.consumer_exit)
        elif args.token is not None or args.consumer_exit is not None:
            raise CacheError('consumer evidence and token require an explicit review group')
        elif not args.apply:
            report = check_budget(root); report['clear'] = 'PLAN_ONLY_REGISTERED_IDLE_GROUPS'
        else:
            with _locked(root) as registry:
                report = _trim(root, registry, clear=True); _write(root, registry)
    elif args.action == 'verify-native-lease':
        if LEASE_ENV not in os.environ: raise CacheError('inherited parent lease required')
        session = Session(root, 'verify', 'native', native_roots=args.derived_data)
        if not session.borrowed:
            session.uncertain = True; session.finish(success=False)
            raise CacheError('native command is outside the inherited parent cache scope')
        report = session.finish(success=True)
    elif args.action == 'run-core':
        report, code = _run_core(root, args.output, args.filter, args.full)
        print(json.dumps(report, ensure_ascii=False))
        return code
    else:
        command = args.command[1:] if args.command[:1] == ['--'] else args.command
        if not command: raise CacheError('explicit command required')
        session = Session(root, args.owner, 'native', native_roots=args.derived_data)
        code = 1
        try:
            process = subprocess.Popen(command, env=session.environment(), pass_fds=session.pass_fds)
            code = process.wait()
            if code < 0 or code == 124: session.uncertain = True
        except BaseException:
            session.uncertain = True
            raise
        finally:
            report = session.finish(success=code == 0)
            print(json.dumps({'compiler_cache': report}), file=sys.stderr)
        return code if report['status'] in ('IDLE', 'RELEASED', 'BORROWED_PARENT_LEASE') else 2
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report['status'] in ('WITHIN_BUDGET', 'IDLE', 'RELEASED', 'BORROWED_PARENT_LEASE', 'PLAN_ONLY') else 2


if __name__ == '__main__':
    try: raise SystemExit(_cli())
    except (OSError, ValueError, KeyError, TypeError) as error:
        print('compiler cache management refused: ' + str(error), file=sys.stderr)
        raise SystemExit(2)
