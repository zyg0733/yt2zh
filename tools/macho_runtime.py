#!/usr/bin/env python3
"""Bounded Mach-O arm64 inspection and contained dependency normalization.

Parsing works on Linux for real binary bytes; mutation/signing requires macOS.
Only known loader commands are interpreted. System dependencies are permitted;
non-system dependencies must resolve inside the supplied tree without guesses.
"""
from __future__ import annotations
import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import platform
import struct
import subprocess
import sys

from runtime_bundle import BundleError, NativeUnavailable, is_macho

ARM64 = 0x0100000C
DYLIB_COMMANDS = {0xC, 0x80000018, 0x8000001F, 0x20, 0x80000023}
SYSTEM_ROOTS = ('/usr/lib/', '/System/Library/')
MAX_COMMANDS = 20_000
MAX_COMMAND_BYTES = 16*1024*1024

@dataclass(frozen=True)
class Image:
    path: Path
    filetype: int
    dependencies: tuple[str, ...]
    rpaths: tuple[str, ...]
    identity: str | None
    minimum_macos: tuple[int,int,int] | None


def version_tuple(value: int) -> tuple[int,int,int]:
    return value>>16, (value>>8)&255, value&255


def read_image(path: Path) -> Image:
    """Read only headers, never mmap an unbounded third-party binary."""
    length=path.stat().st_size
    with path.open('rb') as f:
        magic=f.read(4);offset=0;slice_size=length
        if magic in (b'\xca\xfe\xba\xbe',b'\xbe\xba\xfe\xca',b'\xca\xfe\xba\xbf',b'\xbf\xba\xfe\xca'):
            endian='>' if magic in (b'\xca\xfe\xba\xbe',b'\xca\xfe\xba\xbf') else '<'
            wide=magic in (b'\xca\xfe\xba\xbf',b'\xbf\xba\xfe\xca')
            raw=f.read(4)
            if len(raw)!=4: raise BundleError('truncated universal header')
            count=struct.unpack(endian+'I',raw)[0]
            if not 1<=count<=32: raise BundleError('invalid universal slice count')
            matches=[];entry_size=32 if wide else 20
            for _ in range(count):
                entry=f.read(entry_size)
                if len(entry)!=entry_size: raise BundleError('truncated universal entry')
                fields=struct.unpack(endian+('IIQQII' if wide else 'IIIII'),entry)
                if fields[0]==ARM64: matches.append((fields[2],fields[3]))
            if len(matches)!=1: raise BundleError('exactly one arm64 slice required')
            offset,slice_size=matches[0]
            if offset < 8+count*entry_size or slice_size<32 or offset+slice_size>length: raise BundleError('invalid universal slice bounds')
            f.seek(offset);magic=f.read(4)
        if magic not in (b'\xcf\xfa\xed\xfe',b'\xfe\xed\xfa\xcf'): raise BundleError('64-bit Mach-O required')
        endian='<' if magic==b'\xcf\xfa\xed\xfe' else '>'
        raw=f.read(28)
        if len(raw)!=28: raise BundleError('truncated Mach-O header')
        cpu,subtype,filetype,ncmds,sizecmds,flags,reserved=struct.unpack(endian+'7I',raw)
        if cpu!=ARM64: raise BundleError('Mach-O lacks arm64')
        if ncmds>MAX_COMMANDS or sizecmds>MAX_COMMAND_BYTES or 32+sizecmds>slice_size or ncmds*8>sizecmds: raise BundleError('invalid load command bounds')
        data=f.read(sizecmds)
    dependencies=[];rpaths=[];identity=None;minimum=None;cursor=0
    for _ in range(ncmds):
        if cursor+8>len(data): raise BundleError('truncated load command')
        command,size=struct.unpack_from(endian+'II',data,cursor)
        if size<8 or size%4 or cursor+size>len(data): raise BundleError('invalid load command size')
        body=data[cursor:cursor+size];cursor+=size
        def text(minimum_offset):
            if len(body)<12: raise BundleError('missing string offset')
            start=struct.unpack_from(endian+'I',body,8)[0]
            if start<minimum_offset or start>=len(body): raise BundleError('invalid string offset')
            end=body.find(b'\0',start)
            if end<0: raise BundleError('unterminated command string')
            try: value=body[start:end].decode('utf-8')
            except UnicodeError as exc: raise BundleError('invalid command encoding') from exc
            if not value or any(c in value for c in '\r\n'): raise BundleError('invalid loader path')
            return value
        if command in DYLIB_COMMANDS: dependencies.append(text(24))
        elif command==0xD:
            if identity is not None: raise BundleError('duplicate dylib identity')
            identity=text(24)
        elif command==0x8000001C: rpaths.append(text(12))
        elif command==0x24:
            if size<16: raise BundleError('truncated minimum version')
            minimum=version_tuple(struct.unpack_from(endian+'I',body,8)[0])
        elif command==0x32:
            if size<24: raise BundleError('truncated build version')
            target,version=struct.unpack_from(endian+'II',body,8)
            if target!=1: raise BundleError('non-macOS binary platform')
            minimum=version_tuple(version)
    if cursor!=len(data): raise BundleError('load command count/size disagreement')
    return Image(path,filetype,tuple(dependencies),tuple(rpaths),identity,minimum)


def _expand(value: str, image: Image, executable: Path) -> Path | None:
    for token,base in (('@loader_path',image.path.parent),('@executable_path',executable.parent)):
        if value==token: return base.resolve()
        if value.startswith(token+'/'): return (base/value[len(token)+1:]).resolve()
    if value.startswith('/'): return Path(value).resolve()
    return None


def resolve_dependency(dep: str, image: Image, root: Path, executable: Path, inherited_rpaths=()) -> Path | None:
    """None means system dependency. Ambiguous @rpath is refused, not guessed."""
    if dep.startswith(SYSTEM_ROOTS): return None
    root=root.resolve();candidates=[]
    if dep.startswith('@rpath/'):
        for value,owner in [(v,image) for v in image.rpaths]+list(inherited_rpaths):
            base=_expand(value,owner,executable)
            if base is None or not base.is_relative_to(root): continue
            candidates.append((base/dep[len('@rpath/'):]).resolve())
    else:
        candidate=_expand(dep,image,executable)
        if candidate is not None: candidates=[candidate]
    valid={p for p in candidates if p.is_relative_to(root) and p.is_file()}
    if len(valid)!=1: raise BundleError('unresolved/ambiguous/external dependency: '+dep)
    return valid.pop()


def inspect_runtime(root: Path) -> tuple[dict[Path,Image],list[dict]]:
    root=root.resolve();images={}
    for p in sorted(root.rglob('*')):
        if p.is_symlink() or not p.is_file() or not is_macho(p): continue
        image=read_image(p)
        if image.minimum_macos and image.minimum_macos>(15,0,0): raise BundleError('binary requires newer macOS: '+str(p.relative_to(root)))
        images[p]=image
    if not images: raise BundleError('no native images')
    python=(root/'bin/python3').resolve()
    if python not in images: raise BundleError('Python entry point is not an arm64 Mach-O')
    inherited=[(p,images[python]) for p in images[python].rpaths]
    changes=[]
    for p,image in images.items():
        executable=p if image.filetype==2 else python
        inherit=[] if image.filetype==2 else inherited
        for dep in image.dependencies:
            target=resolve_dependency(dep,image,root,executable,inherit)
            if target is None: continue
            if target not in images: raise BundleError('load dependency is not an inspected native image')
            new='@loader_path/'+os.path.relpath(target,p.parent)
            if dep!=new: changes.append({'binary':str(p),'kind':'change','old':dep,'new':new})
        if image.identity and not image.identity.startswith('@rpath/'):
            changes.append({'binary':str(p),'kind':'id','new':'@rpath/'+p.name})
        for value in image.rpaths:
            # All internal loads will be loader-relative; erase build/root paths
            # so the runtime is portable and never probes another user's files.
            if value.startswith('/') and not value.startswith(SYSTEM_ROOTS): changes.append({'binary':str(p),'kind':'delete_rpath','old':value})
    return images,changes


def normalize_dependencies(root: Path, apply=False) -> dict:
    images,changes=inspect_runtime(root)
    if apply:
        if platform.system()!='Darwin' or platform.machine()!='arm64': raise NativeUnavailable('Mach-O mutation requires macOS arm64; NOT_RUN')
        for change in changes:
            args=['/usr/bin/install_name_tool']
            if change['kind']=='change': args+=['-change',change['old'],change['new']]
            elif change['kind']=='id': args+=['-id',change['new']]
            else: args+=['-delete_rpath',change['old']]
            subprocess.run(args+[change['binary']],check=True,capture_output=True,timeout=30)
        # Arm64 execution requires valid signatures after patching. Ad-hoc here
        # is ONLY for development smoke; Developer ID is a separate gate.
        for path in images:
            subprocess.run(['/usr/bin/codesign','--force','--sign','-',str(path)],check=True,capture_output=True,timeout=30)
        inspect_runtime(root)
    return {'status':'NORMALIZED_ADHOC' if apply else 'DEPENDENCIES_INSPECTED','images':len(images),'changes':changes,'developer_id':'NOT_RUN'}


def sign_runtime(root: Path, identity: str, deno_entitlements: Path) -> dict:
    if platform.system()!='Darwin': raise NativeUnavailable('codesign requires macOS; NOT_RUN')
    if not identity or identity=='-' or not deno_entitlements or not deno_entitlements.is_file(): raise BundleError('explicit signing identity and Deno entitlements required')
    images,_=inspect_runtime(root)
    # Libraries before executables; shell/Python scripts are never codesigned.
    for path,image in sorted(images.items(),key=lambda pair:(pair[1].filetype==2,str(pair[0]))):
        cmd=['/usr/bin/codesign','--force','--timestamp','--options','runtime','--sign',identity]
        if path.resolve()==(root/'bin/deno').resolve(): cmd+=['--entitlements',str(deno_entitlements)]
        subprocess.run(cmd+[str(path)],check=True,capture_output=True,timeout=60)
    return {'status':'INNER_CODE_SIGNED','images':len(images),'notarization':'NOT_RUN'}


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('op',choices=['inspect','normalize','sign']);p.add_argument('root',type=Path)
    p.add_argument('--identity');p.add_argument('--deno-entitlements',type=Path)
    a=p.parse_args(argv)
    try:
        result=sign_runtime(a.root,a.identity,a.deno_entitlements) if a.op=='sign' else normalize_dependencies(a.root,a.op=='normalize')
        print(json.dumps(result));return 0
    except NativeUnavailable as exc: print(json.dumps({'status':'NOT_RUN','reason':str(exc)}));return 2
    except (OSError,ValueError,TypeError,subprocess.SubprocessError) as exc: print(json.dumps({'status':'FAIL','reason':str(exc)}));return 1
if __name__=='__main__': raise SystemExit(main())
