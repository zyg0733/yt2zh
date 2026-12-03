#!/usr/bin/env python3
"""Seal/check a supplied standalone CPython tree. No downloads or implicit installs.

Structural PASS is not a macOS runtime PASS. `check --native` requires Darwin
arm64, inspects Mach-O dependencies and actually executes fixed smoke commands.
The tool never assembles a standalone interpreter from a development venv.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import stat
import subprocess
import sys
import tempfile

MANIFEST = 'runtime-manifest.json'
TOOLS = ('python3', 'ffmpeg', 'ffprobe', 'yt-dlp', 'deno')
MODULES = ('yt2zh', 'fastapi', 'uvicorn', 'pydantic', 'numpy')
MAX_FILES = 100_000
MAX_MANIFEST = 8 * 1024 * 1024
# -I ignores PYTHON* env variables; -B explicitly protects sealed resources.
ISOLATED_PYTHON_ARGS = ('-I', '-B')


class BundleError(ValueError): pass
class NativeUnavailable(BundleError): pass


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''): h.update(block)
    return h.hexdigest()


def inspect_tree(directory: Path) -> dict:
    if directory.is_symlink() or not directory.is_dir():
        raise BundleError('runtime root must be a real directory')
    root = directory.resolve()
    if (root / 'pyvenv.cfg').exists(): raise BundleError('venv is not a standalone distribution')
    entries = {}
    for parent, dirs, files in os.walk(root, followlinks=False):
        for name in dirs:
            p = Path(parent) / name
            if p.is_symlink(): raise BundleError('directory symlinks are not supported: ' + str(p.relative_to(root)))
        for name in sorted(files):
            p = Path(parent) / name; rel = p.relative_to(root).as_posix()
            if rel == MANIFEST: continue
            if '\n' in rel or '\r' in rel: raise BundleError('invalid filename')
            if name == 'pyvenv.cfg': raise BundleError('nested venv is not a runtime')
            info = p.lstat()
            if stat.S_ISLNK(info.st_mode):
                target = p.resolve()
                if not target.is_relative_to(root) or not target.is_file(): raise BundleError('external/broken link: ' + rel)
                # Internal file links are recorded as links, not silently flattened.
                entries[rel] = {'kind': 'symlink', 'target': os.readlink(p), 'sha256': digest(target)}
            elif stat.S_ISREG(info.st_mode):
                if info.st_nlink != 1: raise BundleError('hardlinked input is not independent: ' + rel)
                entries[rel] = {'kind': 'file', 'size': info.st_size, 'sha256': digest(p), 'executable': bool(info.st_mode & 0o111)}
            else: raise BundleError('non-regular file: ' + rel)
            if len(entries) > MAX_FILES: raise BundleError('too many files')
    for tool in TOOLS:
        p = root / 'bin' / tool
        if not p.is_file() or not p.resolve().is_relative_to(root) or not os.access(p, os.X_OK):
            raise BundleError('missing executable: ' + tool)
    stdlibs = [p for p in (root / 'lib').glob('python3.*') if (p / 'os.py').is_file() and (p / 'encodings/__init__.py').is_file()]
    if len(stdlibs) != 1: raise BundleError('one complete CPython standard library is required')
    for module in MODULES:
        if not (stdlibs[0] / 'site-packages' / module / '__init__.py').is_file():
            raise BundleError('missing package: ' + module)
    if not (root / 'THIRD_PARTY_NOTICES.txt').is_file():
        raise BundleError('THIRD_PARTY_NOTICES.txt is required; its accuracy still needs human review')
    return {'schema': 1, 'platform': 'macos', 'architecture': 'arm64', 'interpreter': 'bin/python3',
            'layout_scope': 'structural_only_not_native_certification', 'files': entries}


def seal(directory: Path) -> dict:
    manifest = inspect_tree(directory)
    raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2).encode()
    if len(raw) > MAX_MANIFEST: raise BundleError('manifest too large')
    target = directory / MANIFEST
    if target.is_symlink(): raise BundleError('manifest must not be symlink')
    fd, name = tempfile.mkstemp(prefix='.runtime-manifest-', dir=directory)
    try:
        with os.fdopen(fd, 'wb') as f: f.write(raw); f.flush(); os.fsync(f.fileno())
        os.replace(name, target)
    finally:
        if os.path.exists(name): os.unlink(name)
    return manifest


def check(directory: Path) -> dict:
    target = directory / MANIFEST
    if target.is_symlink() or not target.is_file() or target.stat().st_size > MAX_MANIFEST:
        raise BundleError('missing/oversized/symlink manifest')
    try: manifest = json.loads(target.read_text())
    except (ValueError, UnicodeError) as exc: raise BundleError('invalid manifest') from exc
    actual = inspect_tree(directory)
    if not isinstance(manifest, dict) or type(manifest.get('schema')) is not int or manifest != actual:
        raise BundleError('manifest content or file inventory/hash mismatch')
    return actual


def check_source(directory: Path, source: Path) -> None:
    """Reject a sealed but stale sidecar copied into a freshly built App."""
    libraries = [p for p in (directory / 'lib').glob('python3.*') if (p / 'site-packages/yt2zh').is_dir()]
    if len(libraries) != 1 or not source.is_dir(): raise BundleError('source comparison needs package roots')
    packaged = libraries[0] / 'site-packages/yt2zh'
    def inventory(root):
        return {p.relative_to(root).as_posix(): digest(p) for p in root.rglob('*.py') if p.is_file()}
    expected = inventory(source)
    if not expected or inventory(packaged) != expected: raise BundleError('bundled sidecar does not match project sources')


def is_macho(path: Path) -> bool:
    with path.open('rb') as f: magic = f.read(4)
    return magic in [b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf', b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca', b'\xca\xfe\xba\xbf', b'\xbf\xba\xfe\xca']


def allowed_dependency(dep: str, binary: Path, root: Path) -> bool:
    if dep.startswith(('/usr/lib/', '/System/Library/')): return True
    for prefix, base in [('@loader_path/', binary.parent), ('@executable_path/', root / 'bin')]:
        if dep.startswith(prefix):
            dest = (base / dep[len(prefix):]).resolve()
            return dest.is_relative_to(root) and dest.is_file()
    # @rpath needs full loader resolution; fail closed rather than silently certify.
    return False


def native_check(directory: Path) -> dict:
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        raise NativeUnavailable('native runtime gate requires macOS arm64; NOT_RUN')
    manifest = check(directory); root = directory.resolve()
    with tempfile.TemporaryDirectory(prefix='yt2zh-runtime-smoke-') as home:
        env = {'HOME': home, 'PATH': f'{root}/bin:/usr/bin:/bin', 'TMPDIR': home,
               'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONNOUSERSITE': '1', 'LC_ALL': 'C'}
        def run(args):
            try:
                result = subprocess.run(args, env=env, cwd=home, capture_output=True, text=True, timeout=30)
            except subprocess.TimeoutExpired as error:
                diagnostic = error.stderr or b''
                if isinstance(diagnostic, bytes): diagnostic = diagnostic.decode(errors='replace')
                raise BundleError('native command timed out: '+Path(args[0]).name+'\n'+diagnostic[-4000:]) from None
            if result.returncode: raise BundleError('native command failed: ' + Path(args[0]).name)
            return result.stdout
        from macho_runtime import inspect_runtime
        images, _ = inspect_runtime(root)
        macho_count = len(images)
        ca=root / 'ssl/cert.pem'
        if not ca.is_file() or not ca.resolve().is_relative_to(root): raise BundleError('bundled CA store missing')
        env['SSL_CERT_FILE']=str(ca);env['YT2ZH_BUNDLED_RUNTIME']='1'
        env['DENO_DIR']=str(Path(home)/'deno');env['DENO_NO_UPDATE_CHECK']='1'
        # Imports are an actual child process, from a clean home/cwd, no PYTHONPATH.
        code = ('import json,sys,os,encodings,yt2zh,yt2zh.server,yt2zh.environment,fastapi,uvicorn,pydantic,numpy;'
                'import ssl,certifi,yt_dlp,yt_dlp_ejs;'
                'assert ssl.create_default_context().cert_store_stats()["x509_ca"]>0;'
                'print(json.dumps(dict(prefix=sys.prefix,base=sys.base_prefix,stdlib=encodings.__file__,package=yt2zh.__file__)))')
        report = json.loads(run([str(root / 'bin/python3'), *ISOLATED_PYTHON_ARGS, '-X', 'importtime', '-c', code]))
        for key in ('prefix', 'base', 'stdlib', 'package'):
            if not Path(report[key]).resolve().is_relative_to(root): raise BundleError('Python leaks external runtime: ' + key)
        for tool in TOOLS[1:]: run([str(root / 'bin' / tool), '-version' if tool in ('ffmpeg', 'ffprobe') else '--version'])
        media=Path(home)/'native probe.wav'
        run([str(root/'bin/ffmpeg'),'-v','error','-f','lavfi','-i','sine=frequency=440:duration=0.25','-ar','16000',str(media)])
        probe=json.loads(run([str(root/'bin/ffprobe'),'-v','error','-show_streams','-of','json',str(media)]))
        if not any(x.get('codec_type')=='audio' for x in probe.get('streams',[])): raise BundleError('native media probe has no audio')
    check(directory)  # imports must not mutate the sealed tree
    return {'status': 'PASS_NATIVE_SMOKE_ONLY', 'macho_files': macho_count, 'models': 'NOT_RUN', 'signing': 'NOT_RUN'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['seal', 'check'])
    parser.add_argument('directory', type=Path)
    parser.add_argument('--native', action='store_true')
    parser.add_argument('--source', type=Path, help='Compare bundled yt2zh Python files with this source package')
    args = parser.parse_args(argv)
    try:
        manifest = seal(args.directory) if args.operation == 'seal' else check(args.directory)
        if args.source: check_source(args.directory, args.source)
        result = native_check(args.directory) if args.native else {'status':'PASS_STRUCTURE_ONLY','native':'NOT_RUN'}
        result['files'] = len(manifest['files']); print(json.dumps(result)); return 0
    except NativeUnavailable as exc: print(json.dumps({'status':'NOT_RUN','reason':str(exc)}));return 2
    except (BundleError, OSError, subprocess.SubprocessError, ValueError) as exc:
        print(json.dumps({'status':'FAIL','reason':str(exc)}));return 1


if __name__ == '__main__': raise SystemExit(main())
