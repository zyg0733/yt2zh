#!/usr/bin/env python3
"""Conservative local build retention. Inspection never builds, tests or plays media.

Default invocation writes a deletion *plan*. Applying requires that exact plan's
token, rechecks the plan and records each deletion in a new journal. Published
current/previous packages, failed/unknown workspaces and raw evidence survive.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
GENERATED = ('Build/Products', 'Build/Intermediates.noindex',
             'ModuleCache.noindex', 'Index.noindex', 'CompilationCache.noindex',
             'SDKStatCaches.noindex', 'SDKExplicitPrecompiledModules')
PREVIOUS = re.compile(r'yt2zh-previous(?:-build[0-9]+)?-[A-Za-z0-9_-]+\.app\Z')
PREPARED = re.compile(r'yt2zh-build[0-9]+\.app\Z')
STAGE = re.compile(r'\.stage-build[0-9]+-[a-f0-9]+\.app\Z')
SKIP_REPORT_DIRS = {'DerivedData', 'Build', 'Products', 'Intermediates.noindex',
                    'ModuleCache.noindex', 'Index.noindex', 'CompilationCache.noindex',
                    'SDKStatCaches.noindex', 'SDKExplicitPrecompiledModules', 'Logs', '.git',
                    'cache', 'runtime', 'python-runtime', 'alignment-runtime',
                    '.venv', '__pycache__', 'node_modules'}


class RetentionError(ValueError):
    pass


def _json(path: Path) -> dict:
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise RetentionError('JSON object required: ' + str(path))
    return value


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


def _sha(path: Path) -> str:
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def _owned(root: Path, value: str | Path, *, exists: bool = True) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    path = Path(os.path.abspath(path))
    if path == root or not path.is_relative_to(root):
        raise RetentionError('path is outside owned root: ' + str(path))
    cursor = root
    for part in path.relative_to(root).parts:
        cursor /= part
        if cursor.is_symlink():
            raise RetentionError('symlink in root/ancestor: ' + str(cursor))
    if exists and not path.exists():
        raise RetentionError('missing path: ' + str(path))
    return path


def _rel(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _walk(path: Path):
    """Yield lstat entries without traversing directory symlinks."""
    info = path.lstat()
    yield path, info
    if stat.S_ISDIR(info.st_mode):
        for entry in sorted(os.scandir(path), key=lambda item: item.name):
            yield from _walk(Path(entry.path))


def _symlinks(root: Path):
    """Use directory-entry types; regular files need no individual stat call."""
    pending = [root]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_symlink():
                    yield Path(entry.path)
                elif entry.name != '.git' and entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))


def _inspect(path: Path, evidence_root: Path | None = None) -> tuple[dict, list[str]]:
    digest = hashlib.sha256()
    size = 0
    count = 0
    raw = []
    for item, info in _walk(path):
        relative = item.relative_to(path).as_posix()
        row = [relative, info.st_dev, info.st_ino, info.st_mode, info.st_size,
               info.st_mtime_ns, info.st_ctime_ns]
        if stat.S_ISLNK(info.st_mode):
            row.append(os.readlink(item))
        elif stat.S_ISREG(info.st_mode):
            size += info.st_size
        elif not stat.S_ISDIR(info.st_mode):
            raise RetentionError('special file in candidate: ' + str(item))
        digest.update(json.dumps(row, separators=(',', ':')).encode() + b'\0')
        count += 1
        if evidence_root is not None and _raw_evidence(item, path):
            raw.append(_rel(evidence_root, item))
    return ({'sha256_stat_tree': digest.hexdigest(), 'files_and_directories': count,
             'logical_bytes': size}, raw)


def _snapshot(path: Path) -> dict:
    return _inspect(path)[0]


def _app(path: Path, *, executable_hash: bool = False) -> dict:
    with (path / 'Contents/Info.plist').open('rb') as source:
        info = plistlib.load(source)
    if info.get('CFBundleIdentifier') not in ('com.yt2zh.app', 'com.yt2zh.dev'):
        raise RetentionError('unrecognized app bundle: ' + str(path))
    build = str(info.get('CFBundleVersion', ''))
    if not build.isdecimal():
        raise RetentionError('unknown bundle build: ' + str(path))
    result = {'build': build, 'bundle_id': info['CFBundleIdentifier']}
    if executable_hash:
        executable = info.get('CFBundleExecutable')
        if not isinstance(executable, str) or Path(executable).name != executable:
            raise RetentionError('invalid bundle executable: ' + str(path))
        executable_path = path / 'Contents/MacOS' / executable
        if executable_path.is_symlink() or not executable_path.is_file():
            raise RetentionError('invalid bundle executable: ' + str(path))
        result['executable_sha256'] = _sha(executable_path)
    return result


def _report_paths(root: Path):
    """Walk only evidence metadata directories, pruning generated/runtime trees."""
    for parent in (root / 'tests_evidence', root / 'app/tests_evidence',
                   root / 'build/native', root / 'native_evidence'):
        if not parent.is_dir() or parent.is_symlink():
            continue
        try:
            parent = _owned(root, parent)
        except (OSError, ValueError):
            continue
        for directory, children, files in os.walk(parent, followlinks=False):
            children[:] = sorted(name for name in children
                                 if name not in SKIP_REPORT_DIRS
                                 and not name.endswith(('.app', '.xcresult'))
                                 and not Path(directory, name).is_symlink())
            if 'result.json' in files:
                yield Path(directory, 'result.json')


def _successful_native(report: dict) -> bool:
    return (report.get('status') == 'PASS_NATIVE_DEVELOPMENT_ONLY'
            and report.get('scope') == 'native_development_NOT_user_acceptance'
            and (report.get('xcode_build') == 'PASS'
                 or report.get('native_ui') in ('PASS', 'PASS_FILTERED')))


def _completed_status(status: object) -> bool:
    return (isinstance(status, str) and status.startswith('PASS')
            and not any(word in status for word in
                        ('FAIL', 'NOT_RUN', 'PENDING', 'IN_PROGRESS', 'PARTIAL', 'INCOMPLETE')))


def _committed_publication(report: dict) -> bool:
    return (report.get('status') == 'PASS_LOCAL_TEST_BUILD'
            and report.get('metadata') == 'COMMITTED'
            and report.get('fixed_app_replaced') is True)


def _referenced_apps(root: Path, value: object, field: str = ''):
    """Extract concrete owned .app paths, never a whole root or command fragment."""
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _referenced_apps(root, child, field + '/' + str(key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _referenced_apps(root, child, field + '/' + str(index))
    elif isinstance(value, str) and '.app' in value:
        # JSON command arrays normally carry each path as its own element.
        # Free-form log/command prose is not interpreted as a filesystem path.
        path = Path(value)
        if not path.is_absolute():
            path = root / path
        path = Path(os.path.abspath(path))
        if not path.is_relative_to(root):
            return
        cursor = root
        for part in path.relative_to(root).parts:
            cursor /= part
            if part.endswith('.app'):
                yield cursor, field
                break


def _scene_references(path: Path, scenes: dict) -> list[dict]:
    return [reference for app, references in scenes.items()
            if app == path or app.is_relative_to(path) or path.is_relative_to(app)
            for reference in references]


def _successful_ancestors(root: Path, output: Path, inputs: dict) -> bool:
    """A child PASS cannot authorize deleting a failed/incomplete parent run."""
    for ancestor in (output, *output.parents):
        if ancestor != root and not ancestor.is_relative_to(root):
            break
        receipt = ancestor / 'result.json'
        if receipt.exists() or receipt.is_symlink():
            try:
                receipt = _owned(root, receipt)
                report = _json(receipt)
                if not _completed_status(report.get('status')):
                    return False
                inputs[_rel(root, receipt)] = _sha(receipt)
            except (OSError, ValueError):
                return False
        if ancestor == root:
            break
    return True


def _state(root: Path, audit: Path | None = None) -> dict:
    """Metadata-only discovery; no recursive candidate/reference inspection."""
    metadata_path = _owned(root, 'TestBuild/build-info.json')
    metadata = _json(metadata_path)
    if (metadata.get('status') != 'PASS_LOCAL_TEST_BUILD'
            or metadata.get('metadata') != 'COMMITTED'):
        raise RetentionError('committed successful TestBuild metadata required')
    current = _owned(root, metadata.get('package', ''))
    previous = _owned(root, metadata.get('previous_package', ''))
    if current != root / 'TestBuild/yt2zh.app' or previous.parent != current.parent:
        raise RetentionError('unexpected current/previous package locations')
    if not PREVIOUS.fullmatch(previous.name):
        raise RetentionError('unrecognized previous package name')
    current_info, previous_info = _app(current), _app(previous)
    if current_info['build'] != str(metadata.get('build')):
        raise RetentionError('metadata/current build mismatch')
    inputs = {_rel(root, metadata_path): _sha(metadata_path)}
    publications = [(metadata_path, metadata)]
    native: dict[Path, list[Path]] = {}
    failed_scenes: dict[Path, list[dict]] = {}
    for report_path in _report_paths(root):
        report_path = _owned(root, report_path)
        try:
            report = _json(report_path)
        except (ValueError, OSError):
            continue  # Unreadable/unknown evidence is never a successful run.
        publication_like = (any(key in report for key in
                                ('previous_package', 'staging_path', 'swapped_previous_package'))
                            or 'publication' in str(report.get('scope', '')).lower()
                            or report.get('status') == 'PASS_LOCAL_TEST_BUILD')
        references = list(_referenced_apps(root, report))
        uncertain = not _completed_status(report.get('status'))
        # Historical successful publishers predate the COMMITTED field. Missing
        # modern metadata does not turn their completed PASS into a failure.
        # Explicit incomplete commit/replacement markers still protect scenes.
        if publication_like and report.get('status') == 'PASS_LOCAL_TEST_BUILD':
            uncertain = uncertain or ('metadata' in report and report['metadata'] != 'COMMITTED')
            uncertain = uncertain or report.get('fixed_app_replaced') is False
        if references and (uncertain or not _successful_ancestors(root, report_path.parent, inputs)):
            inputs[_rel(root, report_path)] = _sha(report_path)
            for app, field in references:
                failed_scenes.setdefault(app, []).append({
                    'app': _rel(root, app), 'receipt': _rel(root, report_path),
                    'field': field, 'status': report.get('status'),
                    'reason': 'failed_or_uncertain_publication_or_run_reference'})
        if _committed_publication(report):
            publications.append((report_path, report))
            inputs[_rel(root, report_path)] = _sha(report_path)
        # An explicit reviewed audit is an upper bound, never permission to
        # enlarge its deletion set by discovering other successful children.
        if (audit is not None or not _successful_native(report)
                or any('failed' in part.lower() or 'rollback' in part.lower()
                       for part in report_path.relative_to(root).parts)):
            continue
        output = report_path.parent
        if not _successful_ancestors(root, output, inputs):
            continue
        candidates = [output / 'DerivedData']
        if output.is_relative_to(root / 'tests_evidence'):
            candidates.append(root / 'app' / output.relative_to(root) / 'DerivedData')
        for candidate in candidates:
            if candidate.is_dir() and not candidate.is_symlink():
                candidate = _owned(root, candidate)
                if not _successful_ancestors(root, candidate.parent, inputs):
                    continue
                native.setdefault(candidate, []).append(report_path)
                inputs[_rel(root, report_path)] = _sha(report_path)
    if audit is not None:
        audit = _owned(root, audit)
        inputs[_rel(root, audit)] = _sha(audit)
        audited = _json(audit)
        allowed = {_owned(root, path)
                   for path in audited.get('successful_derived_data_roots', [])}
        if not allowed:
            raise RetentionError('audit requires an explicit successful DerivedData allowlist')
        for entry in audited.get('apps', []):
            if entry.get('classification') != 'CANDIDATE_SUCCESSFUL_DERIVEDDATA':
                continue
            receipt = _owned(root, entry['nearest_result']['path'])
            derived = _owned(root, entry['derived_data'])
            if derived not in allowed:
                raise RetentionError('audit app is outside its DerivedData allowlist')
            if not _successful_native(_json(receipt)):
                raise RetentionError('audit receipt is no longer successful: ' + str(receipt))
            if (not _successful_ancestors(root, receipt.parent, inputs)
                    or not _successful_ancestors(root, derived.parent, inputs)):
                raise RetentionError('audit run has failed/unknown/incomplete ancestor evidence')
            valid = [receipt.parent / 'DerivedData']
            if receipt.is_relative_to(root / 'tests_evidence'):
                valid.append(root / 'app' / receipt.parent.relative_to(root) / 'DerivedData')
            if derived not in valid:
                raise RetentionError('unrecognized audit result/DerivedData mapping')
            native.setdefault(derived, []).append(receipt)
            inputs[_rel(root, receipt)] = _sha(receipt)
    return {'metadata': metadata, 'current': current, 'previous': previous,
            'current_info': current_info, 'previous_info': previous_info,
            'inputs': inputs, 'publications': publications, 'native': native,
            'failed_scenes': failed_scenes}


def _stage_receipt(root: Path, path: Path, state: dict, *, verify: bool) -> Path | None:
    for receipt, publication in state['publications']:
        if publication.get('swapped_previous_package') != str(path):
            continue
        backup = publication.get('previous_package')
        checks = [check for check in publication.get('package_checks', [])
                  if check.get('app') == backup
                  and str(check.get('label', '')).startswith('backup')
                  and check.get('signature_exit_code') == 0]
        if not checks:
            continue
        if verify:
            actual = _app(path, executable_hash=True)
            if not any(check.get('executable_sha256') == actual['executable_sha256']
                       and str(check['label'])[6:] == actual['build'] for check in checks):
                continue
        return receipt
    return None


def _has_regenerable_payload(path: Path) -> bool:
    """Read-only legacy budget observation; never register or delete old data."""
    from compiler_cache_retention import NATIVE_CACHE_NAMES, _known_leaf
    if not path.is_dir() or path.is_symlink():
        return False
    for item, info in _walk(path):
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size == 0:
            continue
        if path.name in NATIVE_CACHE_NAMES:
            if (item.name.lower() in ('modules.timestamp', 'modulevalidation.timestamp', 'session.modulevalidation')
                    or item.name.lower().endswith('.pcm.lock')):
                continue  # Validation/lock records alone are not compiled payload.
            if _known_leaf(item, path):
                return True
            continue
        # Successful DerivedData Products/Intermediates may still contain a
        # generated App or actual objects/modules. Standalone JSON/diagnostics,
        # source and unknown leaves left by reviewed cleanup do not count.
        relative = item.relative_to(path)
        app_executable = (not item.suffix and info.st_mode & 0o111
            and any(part.endswith('.app') and relative.parts[index + 1:index + 3] == ('Contents', 'MacOS')
                    for index, part in enumerate(relative.parts[:-1])))
        if (app_executable or item.suffix.lower() in ('.o', '.a', '.dylib', '.pcm', '.pch',
                    '.swiftmodule', '.swiftdoc', '.swiftsourceinfo', '.swiftdeps',
                    '.bc', '.ast', '.hmap', '.swiftinterface')):
            return True
    return False


def check_limits(root: Path = ROOT, *, reserve_native_groups: int = 0) -> dict:
    """Read-only budget helper for build entry points; never cleans or tests.

    Failed/unknown native runs are excluded from the successful-run budget and
    remain preserved. Only explicit plan/apply performs the deeper reference
    audit. Call before starting the next build, not after producing consumers'
    still-needed Products directory.
    """
    if not isinstance(reserve_native_groups, int) or reserve_native_groups < 0:
        raise RetentionError('reserve_native_groups must be a nonnegative integer')
    root = root.resolve(strict=True)
    builds = root / 'TestBuild'
    if not builds.exists() and not builds.is_symlink():
        # Bootstrap projects have no publication metadata yet. Only in that
        # case, look for an existing App before returning a zero budget. This
        # directory-only scan neither follows links nor reads bundle contents.
        for directory, children, _ in os.walk(root, followlinks=False):
            if any(name.endswith('.app') for name in children):
                raise RetentionError('existing App requires committed TestBuild metadata')
            children[:] = [name for name in children if name != '.git'
                           and not Path(directory, name).is_symlink()]
        old_backups, stages, prepared, generated, protected_failed_scenes = [], [], [], [], []
    else:
        state = _state(root)
        old_backups = sorted(_rel(root, path) for path in builds.iterdir()
                             if PREVIOUS.fullmatch(path.name) and path != state['previous']
                             and not _scene_references(path, state['failed_scenes']))
        stages = sorted(_rel(root, path) for path in builds.iterdir()
                        if STAGE.fullmatch(path.name)
                        and not _scene_references(path, state['failed_scenes'])
                        and _stage_receipt(root, path, state, verify=False))
        prepared_root = builds / 'Prepared'
        prepared = sorted(_rel(root, path) for path in prepared_root.iterdir()
                          if path.name.endswith('.app')
                          and not _scene_references(path, state['failed_scenes'])) if prepared_root.is_dir() else []
        generated = sorted(_rel(root, path) for path in state['native']
                           if any(not _scene_references(path / relative, state['failed_scenes'])
                                  and _has_regenerable_payload(path / relative)
                                  for relative in GENERATED))
        protected_failed_scenes = [reference for app, references in sorted(state['failed_scenes'].items())
                                   if app.exists() or app.is_symlink() for reference in references]
    counts = {'obsolete_backups': len(old_backups), 'successful_duplicate_stages': len(stages),
              'prepared_candidates': len(prepared), 'successful_derived_data_groups': len(generated)}
    limits = {'obsolete_backups': 0, 'successful_duplicate_stages': 0,
              'prepared_candidates': 1, 'successful_derived_data_groups': 2}
    projected_counts = dict(counts)
    projected_counts['successful_derived_data_groups'] += reserve_native_groups
    exceeded = [key for key, count in projected_counts.items() if count > limits[key]]
    from compiler_cache_retention import check_budget
    compiler_budget = check_budget(root)
    if compiler_budget['status'] != 'WITHIN_BUDGET': exceeded.append('compiler_cache_budget')
    return {'schema': 1, 'scope': 'BUILD_RETENTION_READ_ONLY_BUDGET',
            'status': 'LIMIT_EXCEEDED' if exceeded else 'WITHIN_LIMITS',
            'counts': counts, 'limits': limits, 'projected_counts': projected_counts,
            'reserved_native_groups': reserve_native_groups, 'exceeded': exceeded,
            'protected_failed_scenes': protected_failed_scenes,
            'compiler_cache_budget': compiler_budget,
            'paths': {'obsolete_backups': old_backups, 'successful_duplicate_stages': stages,
                      'prepared_candidates': prepared, 'successful_derived_data_groups': generated},
            'next_action': 'Run build_retention.py to create a new plan; review then apply its token.'
                           if exceeded else 'No retention cleanup required.'}


def _raw_evidence(path: Path, candidate: Path) -> bool:
    relative = path.relative_to(candidate)
    if any(part.endswith('.xcresult') for part in relative.parts):
        return True
    if any(part.endswith('.app') for part in (candidate.name, *relative.parts[:-1])):
        return False  # Bundle-internal generated resources belong to the bundle.
    name = path.name.lower()
    if name.endswith(('.log', '.xcactivitylog', '.jsonl', '.ndjson', '.dia')):
        return True
    if name.endswith('.json'):
        generated_name = (name.endswith(('outputfilemap.json', 'output-file-map.json'))
                          or name in ('description.json', 'workspace-state.json'))
        generated_location = ('Intermediates.noindex' in candidate.parts
                              and 'XCBuildData' in relative.parts)
        compiler_json = False
        if (candidate.name == 'Intermediates.noindex' and candidate.parent.name == 'Build'
                and len(relative.parts) >= 4 and relative.parts[-3] == 'Objects-normal'
                and relative.parts[-2] in ('arm64', 'x86_64')):
            target = relative.parts[-4]
            if target in ('yt2zh.build', 'yt2zhUITests.build'):
                module = target[:-6]
                compiler_json = (name in (module.lower() + '.abi.json',
                                          module.lower() + '_const_extract_protocols.json')
                                 or re.fullmatch(re.escape(module.lower())
                                                 + r'-dependencies-[0-9]+\.json', name) is not None)
        products_abi = (candidate.name == 'Products' and candidate.parent.name == 'Build'
                        and len(relative.parts) == 3 and relative.parts[0] in ('Debug', 'Release')
                        and relative.parts[1] in ('yt2zh.swiftmodule', 'yt2zhUITests.swiftmodule')
                        and name in ('arm64-apple-macos.abi.json', 'x86_64-apple-macos.abi.json'))
        return not (generated_name or generated_location or compiler_json or products_abi)
    return False


def make_plan(root: Path, audit: Path | None = None) -> dict:
    root = root.resolve(strict=True)
    state = _state(root, audit)
    candidates: dict[Path, dict] = {}
    preserved: list[dict] = []
    protected = (state['current'], state['previous'])

    def propose(path: Path, kind: str, receipts: list[Path] = ()):
        try:
            path = _owned(root, path)
            if not path.is_dir():
                raise RetentionError('not a directory')
            if any(path == keep or path.is_relative_to(keep) or keep.is_relative_to(path)
                   for keep in protected):
                raise RetentionError('current or metadata previous package')
            if any('rollback' in part.lower() or 'failed' in part.lower()
                   for part in path.relative_to(root).parts):
                raise RetentionError('failed/rollback scene')
            failure_references = _scene_references(path, state['failed_scenes'])
            if failure_references:
                preserved.append({'path': _rel(root, path),
                                  'reason': 'failed_or_uncertain_publication_reference',
                                  'references': failure_references})
                return
            if kind != 'generated_derived_data':
                _app(path)
            snapshot, raw = _inspect(path, root)
            if raw:
                preserved.append({'path': _rel(root, path), 'reason': 'raw_or_unknown_evidence',
                                  'evidence': raw})
                return
            candidates[path] = {'path': _rel(root, path), 'kind': kind,
                                'receipts': sorted({_rel(root, item) for item in receipts}),
                                'snapshot': snapshot}
        except (OSError, ValueError) as error:
            preserved.append({'path': str(path), 'reason': str(error)})

    for path in sorted((root / 'TestBuild').iterdir()):
        if PREVIOUS.fullmatch(path.name) and path != state['previous']:
            propose(path, 'obsolete_previous_package')
        elif STAGE.fullmatch(path.name):
            try:
                receipt = _stage_receipt(root, path, state, verify=True)
                if receipt:
                    propose(path, 'successful_publication_duplicate_stage', [receipt])
                else:
                    preserved.append({'path': _rel(root, path), 'reason': 'no_matching_successful_stage_receipt'})
            except (OSError, ValueError) as error:
                preserved.append({'path': _rel(root, path), 'reason': str(error)})
    prepared = root / 'TestBuild/Prepared'
    if prepared.is_dir() and not prepared.is_symlink():
        for path in sorted(prepared.iterdir()):
            if PREPARED.fullmatch(path.name):
                try:
                    info = _app(_owned(root, path))
                    if int(info['build']) <= int(state['current_info']['build']):
                        propose(path, 'obsolete_or_published_prepared_package')
                    else:
                        preserved.append({'path': _rel(root, path), 'reason': 'unpublished_newer_candidate'})
                except (OSError, ValueError) as error:
                    preserved.append({'path': _rel(root, path), 'reason': str(error)})
    for derived, receipts in sorted(state['native'].items()):
        if derived.name != 'DerivedData':
            raise RetentionError('unexpected native build root')
        for relative in GENERATED:
            path = derived / relative
            if path.exists() or path.is_symlink():
                propose(path, 'generated_derived_data', receipts)

    # Inbound links are checked from the whole owned workspace without following
    # any links. Historical path strings inside raw JSON are evidence, not live
    # consumers. A link outside deletion candidates protects its target candidate.
    print('retention: candidate inspection complete; checking incoming links', file=sys.stderr, flush=True)
    inbound: dict[Path, list[str]] = {}
    for link in _symlinks(root):
        target = link.resolve(strict=False)
        for candidate in candidates:
            if link.is_relative_to(candidate):
                continue
            if (target == candidate or target.is_relative_to(candidate)
                    or candidate.is_relative_to(target)):
                inbound.setdefault(candidate, []).append(_rel(root, link))
    for path, links in inbound.items():
        preserved.append({'path': _rel(root, path), 'reason': 'incoming_symlink_reference',
                          'links': sorted(links)})
        del candidates[path]
    plan = {'schema': 1, 'scope': 'BUILD_RETENTION_PLAN_NOT_TEST_EVIDENCE',
            'policy_sha256': _sha(Path(__file__).resolve()),
            'root': str(root), 'audit': _rel(root, audit) if audit else None,
            'retained': [_rel(root, path) for path in protected],
            'inputs_sha256': state['inputs'],
            'delete': [candidates[path] for path in sorted(candidates)],
            'preserved': sorted(preserved, key=lambda entry: entry['path'])}
    plan['token'] = _digest(plan)
    return plan


def _write_new(path: Path, value: dict):
    # Never replace any original log, JSON evidence, plan or prior journal.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x') as target:
        json.dump(value, target, ensure_ascii=False, indent=2)
        target.write('\n')


def _active_processes(root: Path) -> list[str]:
    result = subprocess.run(['/bin/ps', '-axww', '-o', 'pid=,command='],
                            check=True, capture_output=True, text=True)
    active = []
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) != 2 or not fields[0].isdecimal() or int(fields[0]) == os.getpid():
            continue
        command = fields[1]
        if ((str(root) in command and any(part in command for part in
             ('/Contents/MacOS/', 'xcodebuild', 'build_native_candidate.sh', 'native_development.py')))
                or re.search(r'(^|\s)(?:/\S+/)?xcodebuild(?:\s|$)', command)):
            active.append(line.strip())
    return active


def apply_plan(root: Path, plan_path: Path, token: str, output: Path) -> dict:
    root = root.resolve(strict=True)
    plan_path = _owned(root, plan_path)
    output = _owned(root, output, exists=False)
    if output.exists() or output.is_symlink():
        raise RetentionError('new journal path required')
    previous = _json(plan_path)
    if previous.get('root') != str(root) or previous.get('token') != token:
        raise RetentionError('plan/root/token mismatch')
    unsigned = {key: value for key, value in previous.items() if key != 'token'}
    if _digest(unsigned) != token:
        raise RetentionError('plan token does not match contents')
    for entry in previous.get('delete', []):
        candidate = _owned(root, entry['path'])
        if plan_path.is_relative_to(candidate) or output.is_relative_to(candidate):
            raise RetentionError('plan/journal may not be inside a deletion candidate')
    lock = os.open(root / 'TestBuild', os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if _active_processes(root):
            raise RetentionError('project app/build process active; stop it before cleanup')
        audit = root / previous['audit'] if previous.get('audit') else None
        current = make_plan(root, audit)
        if current['token'] != token:
            raise RetentionError('inputs/candidates/references changed; create and review a new plan')
        journal = {'schema': 1, 'scope': 'BUILD_RETENTION_APPLY_NOT_TEST_EVIDENCE',
                   'plan': _rel(root, plan_path), 'token': token,
                   'started_at': datetime.now(timezone.utc).isoformat(),
                   'status': 'IN_PROGRESS', 'deleted': [], 'failures': []}
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open('x') as stream:
            stream.write(json.dumps(journal, ensure_ascii=False) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        # Append-only per-action journal: a failure preserves all remaining
        # targets. Never retry a partially removed target automatically.
        with output.open('a') as stream:
            for entry in current['delete']:
                path = _owned(root, entry['path'])
                try:
                    if _snapshot(path) != entry['snapshot']:
                        raise RetentionError('candidate changed after plan recheck')
                    shutil.rmtree(path)
                    journal['deleted'].append(entry['path'])
                    action = {'deleted': entry['path']}
                except (OSError, ValueError) as error:
                    action = {'failed': entry['path'], 'error': str(error),
                              'remaining_candidates_preserved': True}
                    journal['failures'].append(action)
                stream.write(json.dumps(action, ensure_ascii=False) + '\n')
                stream.flush()
                os.fsync(stream.fileno())
                if journal['failures']:
                    break
            journal['status'] = 'PARTIAL_FAILURE' if journal['failures'] else 'APPLIED'
            stream.write(json.dumps({'status': journal['status'],
                                     'finished_at': datetime.now(timezone.utc).isoformat()}) + '\n')
        return journal
    finally:
        os.close(lock)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--audit', type=Path, help='optional reviewed build-status audit JSON')
    parser.add_argument('--check-limits', action='store_true', help='metadata-only read-only budget check')
    parser.add_argument('--reserve-native-group', action='store_true',
                        help='with --check-limits, reserve one upcoming native output group')
    parser.add_argument('--apply', type=Path, metavar='PLAN_JSON')
    parser.add_argument('--token', help='exact token from the reviewed plan')
    parser.add_argument('--output', type=Path, help='new plan JSON or append-only apply journal JSONL')
    args = parser.parse_args(argv)
    try:
        root = args.root.resolve(strict=True)
        if args.check_limits:
            if args.apply or args.token or args.audit or args.output:
                parser.error('--check-limits cannot be combined with plan/apply flags')
            report = check_limits(root, reserve_native_groups=int(args.reserve_native_group))
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 3 if report['exceeded'] else 0
        if not args.output:
            parser.error('--output NEW_PATH is required for plan/apply')
        if args.reserve_native_group:
            parser.error('--reserve-native-group requires --check-limits')
        output = _owned(root, args.output, exists=False)
        if args.apply:
            if not args.token or args.audit:
                parser.error('--apply requires --token and uses the audit recorded in its plan')
            report = apply_plan(root, args.apply, args.token, output)
            print(json.dumps({'status': report['status'], 'deleted': len(report['deleted']),
                              'journal': str(output)}, ensure_ascii=False))
            return 1 if report['failures'] else 0
        if args.token:
            parser.error('--token is only valid with --apply')
        audit = _owned(root, args.audit) if args.audit else None
        report = make_plan(root, audit)
        _write_new(output, report)
        print(json.dumps({'status': 'PLAN_ONLY', 'delete_count': len(report['delete']),
                          'token': report['token'], 'plan': str(output)}, ensure_ascii=False))
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print('build retention refused: ' + str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
