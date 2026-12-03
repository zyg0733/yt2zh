#!/usr/bin/env python3
"""Resolve immutable supply locks, verify an offline cache, assemble on macOS.

No implicit network: `lock --allow-network` and `fetch --allow-network` are the
only download operations. `build` consumes a hash-verified cache, never pip's
network resolver. A version spec is NOT a hash lock. Nothing is published until
the assembled tree passes native checks. This tool does not claim reproducible
binary bytes across different Apple SDK/compiler versions or license clearance.
"""
from __future__ import annotations
import argparse
from collections import deque
from email.parser import BytesParser
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import uuid
from contextlib import contextmanager
from urllib.parse import quote, urlsplit
import urllib.request
import zipfile

try:
    from packaging.specifiers import SpecifierSet
    from packaging.requirements import Requirement
    from packaging.tags import cpython_tags, compatible_tags, mac_platforms
    from packaging.utils import canonicalize_name, parse_wheel_filename
    from packaging.version import Version
except ImportError:
    from pip._vendor.packaging.specifiers import SpecifierSet
    from pip._vendor.packaging.requirements import Requirement
    from pip._vendor.packaging.tags import cpython_tags, compatible_tags, mac_platforms
    from pip._vendor.packaging.utils import canonicalize_name, parse_wheel_filename
    from pip._vendor.packaging.version import Version

import runtime_bundle

ROOT = Path(__file__).resolve().parents[1]
MAX_METADATA = 16 * 1024 * 1024
MAX_DOWNLOAD = 800 * 1024 * 1024
MAX_EXPANDED = 4 * 1024 * 1024 * 1024
MAX_MEMBERS = 150_000
ALLOWED_HOSTS = frozenset({'api.github.com', 'github.com', 'release-assets.githubusercontent.com',
    'objects.githubusercontent.com', 'pypi.org', 'files.pythonhosted.org', 'ffmpeg.org'})
HEX64 = re.compile(r'[0-9a-f]{64}\Z')
DENO_NOTICE_VERSION = '2.9.5'
DENO_NOTICE_SHA256 = 'f62497fffecc0852960c8d3e6934b9db86d16396e9b604072e923892cae3a588'
DENO_NOTICE_SOURCE = 'https://raw.githubusercontent.com/denoland/deno/17fadf33a8df3af9488b9f42efd1f2290d6dc7a3/LICENSE.md'

class SupplyError(ValueError): pass


def sha256(path: Path) -> str:
    return runtime_bundle.digest(path)


def canonical(data) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink(): raise SupplyError('refusing symlink output')
    fd, name = tempfile.mkstemp(prefix='.write-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(value, f, ensure_ascii=False, indent=2, sort_keys=True); f.write('\n'); f.flush(); os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _notice_bytes(path: Path, parent: Path) -> bytes:
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(parent.resolve()):
        raise SupplyError('license material missing or outside its distribution: ' + str(path))
    if not 0 < path.stat().st_size <= 2 * 1024 * 1024:
        raise SupplyError('license material is empty or oversized: ' + str(path))
    return path.read_bytes()


def install_deno_notice(root: Path, lock: dict) -> str:
    """Install a previously retrieved, hash-pinned main license; never fetch."""
    sources = [x for x in lock['spec']['sources'] if x['id'] == 'deno']
    if len(sources) != 1 or sources[0].get('tag') != 'v' + DENO_NOTICE_VERSION or sources[0].get('repository') != 'denoland/deno':
        raise SupplyError('Deno version has no pinned license material')
    source = ROOT / 'runtime/licenses' / ('deno-' + DENO_NOTICE_VERSION) / 'LICENSE.md'
    raw = _notice_bytes(source, ROOT / 'runtime/licenses')
    if hashlib.sha256(raw).hexdigest() != DENO_NOTICE_SHA256:
        raise SupplyError('Deno license material hash mismatch')
    target = root / 'licenses' / ('deno-' + DENO_NOTICE_VERSION)
    if target.exists() or target.is_symlink() or target.parent.is_symlink():
        raise SupplyError('Deno notice destination must be new')
    target.mkdir(parents=True)
    (target / 'LICENSE.md').write_bytes(raw)
    artifact = next(x for x in lock['artifacts'] if x['id'] == 'deno')
    write_json(target / 'source.json', {
        'version': DENO_NOTICE_VERSION, 'source_url': DENO_NOTICE_SOURCE,
        'sha256': DENO_NOTICE_SHA256, 'binary_archive_sha256': artifact['sha256'],
        'scope': 'main_license_material_NOT_embedded_dependency_inventory_NOT_license_clearance',
    })
    return f'Deno {DENO_NOTICE_VERSION}: main license at licenses/deno-{DENO_NOTICE_VERSION}/LICENSE.md; embedded dependency notices still require review.'


def pip_notice_lines(site: Path) -> list[str]:
    """Inventory actual PBS-bundled pip and vendor materials, not wheel guesses."""
    infos = sorted(site.glob('pip-*.dist-info'))
    if len(infos) != 1:
        raise SupplyError('one bundled pip metadata directory required for notices')
    info = infos[0]
    metadata = BytesParser().parsebytes(_notice_bytes(info / 'METADATA', site))
    version = metadata.get('Version', '')
    if metadata.get('Name', '').lower() != 'pip' or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)+', version):
        raise SupplyError('invalid bundled pip identity for notices')
    vendor = site / 'pip/_vendor/vendor.txt'
    raw = _notice_bytes(vendor, site)
    try:
        entries = [x.split('#', 1)[0].strip() for x in raw.decode('utf-8').splitlines()]
        components, names = [], set()
        for entry in filter(None, entries):
            requirement = Requirement(entry)
            pins = list(requirement.specifier)
            name = canonicalize_name(requirement.name)
            if (requirement.url or requirement.marker or requirement.extras or len(pins) != 1
                    or pins[0].operator != '==' or '*' in pins[0].version or name in names):
                raise ValueError('vendor component is not uniquely pinned')
            names.add(name)
            components.append(f'  {requirement.name}=={pins[0].version}')
        if not components:
            raise ValueError('vendor inventory is empty')
    except (ValueError, UnicodeError) as error:
        raise SupplyError('invalid bundled pip vendor inventory') from error
    materials = set()
    for declared in metadata.get_all('License-File', []):
        relative = safe_member(declared)
        candidates = [info / 'licenses' / relative, info / relative]
        material = next((p for p in candidates if p.is_file()), candidates[0])
        _notice_bytes(material, site)
        materials.add(material)
    for parent in (info, site / 'pip/_vendor'):
        for path in parent.rglob('*'):
            if path.is_file() and path.name.upper().startswith(('LICENSE', 'LICENCE', 'COPYING', 'NOTICE', 'AUTHORS')):
                _notice_bytes(path, site)
                materials.add(path)
    if not materials:
        raise SupplyError('bundled pip license materials missing')
    lines = [f'pip=={version} (included by CPython/PBS; not a separately locked wheel).',
             f'Vendor versions from pip/_vendor/vendor.txt sha256={hashlib.sha256(raw).hexdigest()}:', *components,
             'Actual pip/vendor material paths below are relative to lib/python3.13/site-packages;',
             'file presence is NOT component-level license clearance:']
    for path in sorted(materials):
        lines.append(f'  {path.relative_to(site).as_posix()} sha256={hashlib.sha256(_notice_bytes(path, site)).hexdigest()}')
    return lines


def safe_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname not in ALLOWED_HOSTS or parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.fragment:
        raise SupplyError('unapproved supply URL')
    if any(c in url for c in '\r\n\0'): raise SupplyError('invalid URL')
    return url


class _Redirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        safe_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Transport:
    def __init__(self, allow_network=False):
        self.allowed = allow_network
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Redirects())

    def download(self, url: str, destination: Path, limit=MAX_DOWNLOAD) -> None:
        if not self.allowed: raise SupplyError('network requires --allow-network; cache-only operation did not download')
        safe_url(url)
        request = urllib.request.Request(url, headers={'User-Agent': 'yt2zh-runtime-builder/1', 'Accept': 'application/json, */*'})
        with self.opener.open(request, timeout=30) as response:
            safe_url(response.geturl())
            if response.status != 200: raise SupplyError('unexpected HTTP status')
            declared = response.headers.get('Content-Length')
            if declared and int(declared) > limit: raise SupplyError('response exceeds limit')
            size=0
            with destination.open('xb') as f:
                while chunk := response.read(1024*1024):
                    size += len(chunk)
                    if size > limit: raise SupplyError('response exceeds limit')
                    f.write(chunk)
                f.flush(); os.fsync(f.fileno())
        if not size or (declared and size != int(declared)): raise SupplyError('truncated/empty response')

    def metadata(self, url: str) -> dict:
        with tempfile.TemporaryDirectory() as d:
            dest=Path(d)/'metadata'; self.download(url, dest, MAX_METADATA)
            data=json.loads(dest.read_text())
        if not isinstance(data,dict): raise SupplyError('metadata must be an object')
        return data


def validate_spec(spec: dict) -> None:
    if not isinstance(spec,dict) or spec.get('schema')!=1 or spec.get('profile')!='omlx-desktop': raise SupplyError('unsupported supply spec')
    target=spec.get('target',{})
    if target.get('platform')!='macosx_15_0_arm64' or target.get('implementation')!='cp' or target.get('python','').split('.')[:2] != ['3','13']:
        raise SupplyError('spec must explicitly target CPython 3.13 / macOS 15 arm64')
    if not isinstance(spec.get('packages'),dict) or not spec.get('roots'): raise SupplyError('missing pinned dependency roots')
    for name, version in spec['packages'].items():
        if canonicalize_name(name)!=name or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)+',version): raise SupplyError('every package needs an exact stable version')
    if {s.get('id') for s in spec.get('sources',[])}!={'cpython','deno','ffmpeg'} or len(spec['sources'])!=3: raise SupplyError('missing or duplicate sources')
    for source in spec['sources']:
        safe_member(source['asset'])
        if '/' in source['asset']: raise SupplyError('asset must be a basename')
        if source.get('kind')=='github_release':
            if source.get('repository') not in ('astral-sh/python-build-standalone','denoland/deno') or not re.fullmatch(r'v?[0-9.]+',source.get('tag','')):
                raise SupplyError('immutable approved release required')
        elif source.get('kind')=='https_source':
            safe_url(source['url'])
            if '/releases/ffmpeg-' not in source['url'] or not source['url'].endswith(source['asset']): raise SupplyError('pinned FFmpeg release required')
        else: raise SupplyError('unsupported source')


def target_tags(target: dict):
    platforms=list(mac_platforms(version=(15,0),arch='arm64'))
    return list(cpython_tags(python_version=(3,13),abis=['cp313'],platforms=platforms)) + list(compatible_tags(python_version=(3,13),interpreter='cp313',platforms=platforms))


def choose_wheel(metadata: dict, name: str, version: str, target: dict) -> dict:
    info=metadata.get('info',{})
    if canonicalize_name(info.get('name',''))!=name or Version(info.get('version','0'))!=Version(version): raise SupplyError('metadata identity mismatch')
    ranks={tag: i for i,tag in reversed(list(enumerate(target_tags(target))))}
    candidates=[]
    for item in metadata.get('urls',[]):
        if item.get('packagetype')!='bdist_wheel' or item.get('yanked'): continue
        try: wheel_name,wheel_version,_,tags=parse_wheel_filename(item['filename'])
        except (ValueError,KeyError): continue
        matches=tags & ranks.keys()
        if wheel_name!=name or wheel_version!=Version(version) or not matches: continue
        python_requirement=item.get('requires_python') or info.get('requires_python')
        if python_requirement:
            if Version(target['python']) not in SpecifierSet(python_requirement): continue
        candidates.append((min(ranks[t] for t in matches), item['filename'], item))
    if not candidates: raise SupplyError('no compatible binary wheel: '+name+'=='+version)
    item=min(candidates)[2]; digest=item.get('digests',{}).get('sha256','')
    if not HEX64.fullmatch(digest): raise SupplyError('PyPI wheel has no valid SHA256')
    safe_url(item['url'])
    return {'id':name,'kind':'wheel','version':version,'filename':item['filename'],'url':item['url'],
            'sha256':digest,'size':int(item['size']),'requires_dist':info.get('requires_dist') or [],
            'hash_source':'pypi_metadata','license_expression':info.get('license_expression') or 'SEE_DISTRIBUTION_NOTICES'}


def resolve_wheels(spec: dict, transport) -> list[dict]:
    env={'implementation_name':'cpython','implementation_version':spec['target']['python'], 'os_name':'posix',
         'platform_machine':'arm64','platform_python_implementation':'CPython','platform_release':'24',
         'platform_system':'Darwin','platform_version':'15.0','python_full_version':spec['target']['python'],
         'python_version':'3.13','sys_platform':'darwin','extra':''}
    queue=deque(Requirement(x) for x in spec['roots']); chosen={}; extras={}; processed={}
    while queue:
        requirement=queue.popleft(); name=canonicalize_name(requirement.name)
        if requirement.url: raise SupplyError('direct URL dependencies are not allowed')
        version=spec['packages'].get(name)
        if version is None or (requirement.specifier and Version(version) not in requirement.specifier):
            raise SupplyError('missing/incompatible exact pin: '+str(requirement))
        extras.setdefault(name,set()).update(requirement.extras)
        if name not in chosen:
            meta=transport.metadata('https://pypi.org/pypi/'+quote(name,safe='')+'/'+quote(version,safe='')+'/json')
            chosen[name]=choose_wheel(meta,name,version,spec['target'])
        states=frozenset(extras[name]|{''})
        if processed.get(name)==states: continue
        processed[name]=states
        for raw in chosen[name]['requires_dist']:
            dep=Requirement(raw)
            if dep.marker is None or any(dep.marker.evaluate({**env,'extra':extra}) for extra in states): queue.append(dep)
    return [chosen[name] for name in sorted(chosen)]


def resolve_source(source: dict, transport, scratch: Path) -> dict:
    url=source.get('url'); receipt=None
    if source['kind']=='github_release':
        meta=transport.metadata(f"https://api.github.com/repos/{source['repository']}/releases/tags/{quote(source['tag'],safe='')}")
        if meta.get('tag_name')!=source['tag'] or meta.get('draft') or meta.get('prerelease'): raise SupplyError('release identity mismatch')
        matches=[x for x in meta.get('assets',[]) if x.get('name')==source['asset']]
        if len(matches)!=1: raise SupplyError('exact release asset missing/ambiguous: '+source['asset'])
        item=matches[0];url=item['browser_download_url'];receipt=item.get('digest','')
        if receipt.startswith('sha256:'): receipt=receipt[7:]
        if not HEX64.fullmatch(receipt or ''): receipt=None
    safe_url(url)
    file=scratch/source['asset']; transport.download(url,file)
    digest=sha256(file)
    if receipt and digest!=receipt: raise SupplyError('publisher digest mismatch')
    return {'id':source['id'],'kind':source['format'],'filename':source['asset'],'url':url,
            'size':file.stat().st_size,'sha256':digest,
            'hash_source':'github_release_digest' if receipt else 'measured_pinned_https_NOT_independent_signature'}


def lock_supplies(spec: dict, transport) -> dict:
    validate_spec(spec)
    with tempfile.TemporaryDirectory() as d:
        sources=[resolve_source(s,transport,Path(d)) for s in spec['sources']]
    lock={'schema':1,'spec_sha256':hashlib.sha256(canonical(spec)).hexdigest(),'spec':spec,
          'artifacts':sources+resolve_wheels(spec,transport),'scope':'build_inputs_NOT_native_or_license_acceptance'}
    validate_lock(lock)
    return lock


def validate_lock(lock: dict) -> None:
    if not isinstance(lock,dict) or lock.get('schema')!=1: raise SupplyError('invalid lock')
    spec=lock.get('spec');validate_spec(spec)
    if lock.get('spec_sha256')!=hashlib.sha256(canonical(spec)).hexdigest(): raise SupplyError('spec digest mismatch')
    artifacts=lock.get('artifacts',[])
    if not isinstance(artifacts,list) or len(artifacts)>200: raise SupplyError('invalid artifact count')
    names=set(); ids=set()
    for item in artifacts:
        if not isinstance(item,dict): raise SupplyError('invalid artifact')
        name=item['filename'];safe_member(name)
        if '/' in name or name in names or item['id'] in ids: raise SupplyError('duplicate artifact identity')
        names.add(name);ids.add(item['id']);safe_url(item['url'])
        if not HEX64.fullmatch(item.get('sha256','')) or type(item.get('size')) is not int or not 0<item['size']<=MAX_DOWNLOAD: raise SupplyError('missing/invalid hash or size')
        if item['kind']=='wheel':
            n,v,_,tags=parse_wheel_filename(name)
            if n!=item['id'] or Version(item['version'])!=v or spec['packages'].get(n)!=item['version'] or not tags.intersection(target_tags(spec['target'])):
                raise SupplyError('wheel does not match pinned target')
        elif item['id'] not in {'cpython','deno','ffmpeg'}: raise SupplyError('unexpected non-wheel artifact')
    if not {'cpython','deno','ffmpeg'}<=ids: raise SupplyError('missing runtime source')
    # Re-run the dependency closure from recorded metadata: a hand-edited lock
    # cannot omit a transitive wheel or silently swap a selected version.
    wheels={x['id']:x for x in artifacts if x['kind']=='wheel'}
    class LockedMetadata:
        def metadata(self,url):
            name=urlsplit(url).path.split('/')[2]
            if name not in wheels: raise SupplyError('dependency absent from lock: '+name)
            x=wheels[name]
            return {'info':{'name':name,'version':x['version'],'requires_dist':x['requires_dist']},
                    'urls':[{'packagetype':'bdist_wheel','filename':x['filename'],'url':x['url'],'size':x['size'],'digests':{'sha256':x['sha256']}}]}
    needed={x['id'] for x in resolve_wheels(spec,LockedMetadata())}
    if needed!=set(wheels): raise SupplyError('extra or missing dependency in lock')
    for source in spec['sources']:
        item=next(x for x in artifacts if x['id']==source['id'])
        if item['filename']!=source['asset'] or item['kind']!=source['format']: raise SupplyError('source identity mismatch')
        if source['kind']=='https_source' and item['url']!=source['url']: raise SupplyError('source URL mismatch')
        if source['kind']=='github_release':
            prefix=f"https://github.com/{source['repository']}/releases/download/{source['tag']}/"
            if not item['url'].startswith(prefix): raise SupplyError('source must use pinned release download URL')


def fetch_locked(lock: dict, cache: Path, transport) -> list[Path]:
    validate_lock(lock);cache.mkdir(parents=True,exist_ok=True)
    if cache.is_symlink(): raise SupplyError('cache root is a symlink')
    paths=[]
    for item in lock['artifacts']:
        dest=cache/item['sha256']
        if dest.exists() or dest.is_symlink():
            if dest.is_symlink() or not dest.is_file() or dest.stat().st_size!=item['size'] or sha256(dest)!=item['sha256']:
                raise SupplyError('cache hash/size mismatch; no automatic overwrite: '+item['filename'])
        else:
            with tempfile.TemporaryDirectory(prefix='.fetch-',dir=cache) as d:
                temp=Path(d)/'asset';transport.download(item['url'],temp)
                if temp.stat().st_size!=item['size'] or sha256(temp)!=item['sha256']: raise SupplyError('download hash/size mismatch: '+item['filename'])
                os.replace(temp,dest)
        paths.append(dest)
    return paths


def safe_member(name: str) -> Path:
    p=PurePosixPath(name)
    if not name or any(c in name for c in '\0\r\n\\') or p.is_absolute() or '..' in p.parts or (p.parts and ':' in p.parts[0]): raise SupplyError('unsafe archive path')
    if str(p)=='.': return Path('.')
    return Path(*p.parts)


def extract_archive(archive: Path, destination: Path, kind: str) -> None:
    """No extractall; links deferred, regular internal-file links only."""
    if destination.exists(): raise SupplyError('extraction target must not exist')
    destination.mkdir(parents=True)
    entries=set();links=[];size=0;count=0
    def register(name,length):
        nonlocal size,count
        rel=safe_member(name)
        if rel==Path('.'): return None
        count+=1;size+=length
        if count>MAX_MEMBERS or size>MAX_EXPANDED or length<0: raise SupplyError('archive resource limit')
        if rel.as_posix() in entries: raise SupplyError('duplicate archive path')
        entries.add(rel.as_posix());return destination/rel
    def copy_content(stream,path,mode,length):
        if stream is None: raise SupplyError('missing archive content')
        path.parent.mkdir(parents=True,exist_ok=True)
        with path.open('xb') as f:
            remaining=length
            while remaining:
                chunk=stream.read(min(1024*1024,remaining))
                if not chunk: raise SupplyError('truncated archive content')
                remaining-=len(chunk);f.write(chunk)
        path.chmod(0o755 if mode & 0o111 else 0o644)
    try:
        if kind in ('tar.gz','tar.xz'):
            with tarfile.open(archive,'r:*') as tf:
                for m in tf:
                    path=register(m.name,m.size)
                    if path is None: continue
                    if m.isdir(): path.mkdir(parents=True,exist_ok=True)
                    elif m.isfile(): copy_content(tf.extractfile(m),path,m.mode,m.size)
                    elif m.issym() or m.islnk(): links.append((path,m.linkname,m.islnk()))
                    else: raise SupplyError('special archive entry')
        elif kind=='zip':
            with zipfile.ZipFile(archive) as zf:
                for m in zf.infolist():
                    path=register(m.filename,m.file_size)
                    if path is None: continue
                    mode=m.external_attr>>16
                    if m.flag_bits & 1 or stat.S_ISLNK(mode): raise SupplyError('encrypted or linked ZIP entry')
                    if m.is_dir(): path.mkdir(parents=True,exist_ok=True)
                    elif stat.S_IFMT(mode) not in (0,stat.S_IFREG): raise SupplyError('special ZIP entry')
                    else:
                        with zf.open(m) as f: copy_content(f,path,mode,m.file_size)
        else: raise SupplyError('unsupported archive type')
        for path,name,hard in links:
            # Even link names using '..' are accepted only after resolved containment,
            # and only to existing regular files. Directory/link chains are rejected.
            if any(c in name for c in '\0\r\n\\') or Path(name).is_absolute(): raise SupplyError('unsafe link')
            target=(destination/name if hard else path.parent/name).resolve()
            if not target.is_relative_to(destination.resolve()) or target.is_symlink() or not target.is_file() or path.exists(): raise SupplyError('link escapes or is not a file')
            path.parent.mkdir(parents=True,exist_ok=True)
            if hard: shutil.copy2(target,path)  # independent ownership; no hardlinked release inputs
            else: path.symlink_to(os.path.relpath(target,path.parent))
    except BaseException:
        shutil.rmtree(destination,ignore_errors=True);raise


def requirements_text(lock: dict) -> str:
    return ''.join(f"{x['id']}=={x['version']} --hash=sha256:{x['sha256']}\n" for x in lock['artifacts'] if x['kind']=='wheel')


@contextmanager
def build_workspace(parent: Path):
    """Retain an owned failed assembly; compiler intermediates stay disposable."""
    with tempfile.TemporaryDirectory(prefix='.runtime-build-', dir=parent) as scratch:
        work = Path(scratch)
        try:
            yield work
        except BaseException as error:
            assembled = work / 'assembled'
            if assembled.is_dir() and not assembled.is_symlink():
                retained = parent / ('.failed-runtime-' + uuid.uuid4().hex)
                os.rename(assembled, retained)
                write_json(parent / (retained.name + '.json'), {
                    'status': 'FAIL_RUNTIME_BUILD', 'artifact': str(retained),
                    'error_type': type(error).__name__, 'models': 'NOT_RUN',
                    'scope': 'failure_diagnostic_NOT_candidate_acceptance',
                })
            raise


def build_runtime(lock: dict, cache: Path, output: Path, source: Path) -> dict:
    validate_lock(lock)
    if platform.system()!='Darwin' or platform.machine()!='arm64': raise runtime_bundle.NativeUnavailable('runtime assembly needs macOS arm64; NOT_RUN')
    if output.exists() or output.is_symlink(): raise SupplyError('output must not exist; previous runtime is never overwritten implicitly')
    if not source.is_dir(): raise SupplyError('sidecar source missing')
    fetch_locked(lock,cache,Transport(False))  # hashes verified before any code executes
    output.parent.mkdir(parents=True,exist_ok=True)
    artifacts={x['id']:x for x in lock['artifacts']}
    with build_workspace(output.parent) as scratch:
        work=Path(scratch); root=work/'assembled'; private_home=work/'home';private_home.mkdir()
        extract_archive(cache/artifacts['cpython']['sha256'],work/'python-source','tar.gz')
        if not (work/'python-source/python').is_dir(): raise SupplyError('unexpected PBS install-only layout')
        shutil.move(work/'python-source/python',root)
        libraries=[x for x in (root/'lib').glob('python3.*') if (x/'os.py').is_file()]
        if len(libraries)!=1 or libraries[0].name!='python3.13': raise SupplyError('wrong standard library')
        site=libraries[0]/'site-packages'; python=root/'bin/python3'
        env={'HOME':str(private_home),'TMPDIR':str(private_home),'PATH':'/usr/bin:/bin:/usr/sbin:/sbin',
             'MACOSX_DEPLOYMENT_TARGET':'15.0','LC_ALL':'C','SOURCE_DATE_EPOCH':'1786060800'}
        def run(args,cwd=None,timeout=120):
            proc=subprocess.run([str(x) for x in args],cwd=cwd or work,env=env,text=True,capture_output=True,timeout=timeout)
            if proc.returncode: raise SupplyError('build command failed: '+str(args[0])+'\n'+proc.stderr[-4000:])
            return proc.stdout
        if run([python,'-I','-B','-c','import platform;print(platform.python_version())']).strip()!=lock['spec']['target']['python']: raise SupplyError('interpreter version mismatch')
        wheels=work/'wheels';wheels.mkdir()
        for x in lock['artifacts']:
            if x['kind']=='wheel': shutil.copy2(cache/x['sha256'],wheels/x['filename'])
        req=work/'requirements.lock';req.write_text(requirements_text(lock))
        run([python,'-I','-B','-m','pip','--isolated','install','--disable-pip-version-check','--no-deps','--no-index','--no-compile','--require-hashes',
             '--target',site,'--find-links',wheels,'-r',req],timeout=300)
        # pip --target places absolute-shebang helper scripts in site/bin. Those
        # are not a release entry point; our one launcher is relocation-safe.
        shutil.rmtree(site/'bin',ignore_errors=True)
        if (site/'yt2zh').exists(): raise SupplyError('unexpected preexisting sidecar')
        shutil.copytree(source,site/'yt2zh',ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
        for p in list(root.rglob('__pycache__')): shutil.rmtree(p,ignore_errors=True)
        for p in root.rglob('*.pyc'): p.unlink()
        extract_archive(cache/artifacts['deno']['sha256'],work/'deno','zip')
        deno=work/'deno/deno'
        if not deno.is_file() or not runtime_bundle.is_macho(deno): raise SupplyError('missing native Deno')
        shutil.copy2(deno,root/'bin/deno');(root/'bin/deno').chmod(0o755)
        extract_archive(cache/artifacts['ffmpeg']['sha256'],work/'ffmpeg-source','tar.xz')
        ffdirs=[p for p in (work/'ffmpeg-source').iterdir() if p.is_dir() and (p/'configure').is_file()]
        if len(ffdirs)!=1: raise SupplyError('unexpected FFmpeg source layout')
        ff=ffdirs[0]; sdk=run(['/usr/bin/xcrun','--show-sdk-path']).strip(); clang=run(['/usr/bin/xcrun','--find','clang']).strip()
        ffout=work/'ffmpeg-install'
        # FFmpeg separately compiles host tools; --sysroot covers target probes
        # only. Xcode's direct clang needs the SDK for host headers/linking too.
        configure=['/bin/sh',ff/'configure',f'--prefix={ffout}',f'--cc={clang}',f'--sysroot={sdk}',
                   f'--host-cc={clang}',f'--host-cflags=-isysroot {sdk}',f'--host-ldflags=-isysroot {sdk}',
                   '--arch=arm64','--target-os=darwin','--disable-autodetect','--disable-gpl','--disable-nonfree',
                   '--disable-shared','--enable-static','--disable-debug','--disable-doc','--disable-ffplay',
                   '--enable-securetransport','--enable-videotoolbox','--enable-audiotoolbox',
                   '--extra-cflags=-mmacosx-version-min=15.0','--extra-ldflags=-mmacosx-version-min=15.0']
        run(configure,cwd=ff,timeout=300);run(['/usr/bin/make','-j',str(min(os.cpu_count() or 2,8))],cwd=ff,timeout=1800)
        run(['/usr/bin/make','install'],cwd=ff,timeout=180)
        for tool in ('ffmpeg','ffprobe'): shutil.copy2(ffout/'bin'/tool,root/'bin'/tool)
        launcher='''#!/bin/sh
set -eu
here=$(CDPATH= cd "$(dirname "$0")" && pwd -P)
export YT2ZH_BUNDLED_RUNTIME=1 DENO_NO_UPDATE_CHECK=1
export SSL_CERT_FILE="$here/../ssl/cert.pem"
export DENO_DIR="${HOME:?}/Library/Caches/yt2zh/deno"
exec "$here/python3" -I -B -m yt_dlp --ignore-config --no-plugin-dirs --no-remote-components --js-runtimes "deno:$here/deno" "$@"
'''
        (root/'bin/yt-dlp').write_text(launcher);(root/'bin/yt-dlp').chmod(0o755)
        (root/'ssl').mkdir(exist_ok=True);shutil.copy2(site/'certifi/cacert.pem',root/'ssl/cert.pem')
        provenance=root/'build-provenance';provenance.mkdir()
        write_json(provenance/'runtime.lock.json',lock)
        (provenance/'requirements.lock').write_text(requirements_text(lock))
        (provenance/'ffmpeg-configure.json').write_text(json.dumps([str(x) for x in configure],indent=2))
        (provenance/'clang.txt').write_text(run([clang,'--version']))
        (provenance/'sdk.txt').write_text(run(['/usr/bin/xcrun','--show-sdk-version']))
        # Preserve the exact FFmpeg source as well as license texts, not a fake
        # blanket "commercial use allowed" statement.
        shutil.copy2(cache/artifacts['ffmpeg']['sha256'],provenance/artifacts['ffmpeg']['filename'])
        notices=['Third-party notices / generated inventory, NOT license clearance.','CPython/PBS: license files remain in distribution.',
                 install_deno_notice(root,lock),'FFmpeg: built without GPL/nonfree/auto-detected third-party libraries. Exact source and build arguments retained.',
                 'Wheel licenses remain in *.dist-info/licenses or LICENSE files. Project license is determined by its owner.']
        notices += [f"{x['id']}=={x['version']}  {x.get('license_expression','SEE_DISTRIBUTION_NOTICES')}" for x in lock['artifacts'] if x['kind']=='wheel']
        notices += pip_notice_lines(site)
        (root/'THIRD_PARTY_NOTICES.txt').write_text('\n'.join(notices)+'\n')
        from macho_runtime import normalize_dependencies
        normalize_dependencies(root,apply=True)
        runtime_bundle.seal(root);runtime_bundle.check_source(root,source)
        # Mandatory relocated execution, including paths with spaces/non-ASCII.
        relocated=work/'搬迁检查 with spaces';shutil.copytree(root,relocated,symlinks=True)
        report=runtime_bundle.native_check(relocated)
        from native_development import current_identity
        receipt={'status':'ASSEMBLED_NATIVE_SMOKE_PENDING_FINAL','native':report,'source_identity':current_identity(ROOT),
                 'lock_sha256':hashlib.sha256(canonical(lock)).hexdigest(),
                 'models':'NOT_RUN','signing':'NOT_RUN','license_clearance':'NOT_RUN'}
        write_json(provenance/'native-build.json',receipt)
        runtime_bundle.seal(root);runtime_bundle.check_source(root,source)
        final_report=runtime_bundle.native_check(root)
        receipt.update(status='ASSEMBLED_NATIVE_SMOKE', native=final_report, relocated_native=report)
        write_json(provenance/'native-build.json',receipt)
        runtime_bundle.seal(root);runtime_bundle.check_source(root,source);runtime_bundle.check(root)
        os.rename(root,output)
        return {**receipt,'artifact':str(output)}


def main(argv=None) -> int:
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest='op',required=True)
    a=sub.add_parser('lock');a.add_argument('--spec',type=Path,default=ROOT/'runtime/runtime.spec.json');a.add_argument('--output',type=Path,required=True);a.add_argument('--allow-network',action='store_true')
    a=sub.add_parser('fetch');a.add_argument('--lock',type=Path,required=True);a.add_argument('--cache',type=Path,required=True);a.add_argument('--allow-network',action='store_true')
    a=sub.add_parser('build');a.add_argument('--lock',type=Path,required=True);a.add_argument('--cache',type=Path,required=True);a.add_argument('--output',type=Path,required=True);a.add_argument('--source',type=Path,default=ROOT/'pipeline/yt2zh')
    args=p.parse_args(argv)
    try:
        if args.op=='lock':
            result=lock_supplies(json.loads(args.spec.read_text()),Transport(args.allow_network));write_json(args.output,result);print(json.dumps({'status':'LOCK_WRITTEN','artifacts':len(result['artifacts'])}));return 0
        lock=json.loads(args.lock.read_text())
        if args.op=='fetch': print(json.dumps({'status':'CACHE_VERIFIED','artifacts':len(fetch_locked(lock,args.cache,Transport(args.allow_network)))}))
        else: print(json.dumps(build_runtime(lock,args.cache,args.output,args.source)))
        return 0
    except runtime_bundle.NativeUnavailable as exc: print(json.dumps({'status':'NOT_RUN','reason':str(exc)}));return 2
    except (SupplyError,runtime_bundle.BundleError,OSError,ValueError,KeyError,subprocess.SubprocessError,tarfile.TarError,zipfile.BadZipFile) as exc:
        print(json.dumps({'status':'FAIL','reason':str(exc)}));return 1

if __name__=='__main__': raise SystemExit(main())
