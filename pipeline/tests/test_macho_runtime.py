"""Actual Mach-O header bytes in bounded fixtures; never executed as binaries."""
from pathlib import Path
import struct
import sys
import pytest
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'tools'))
import macho_runtime as macho
from runtime_bundle import BundleError, NativeUnavailable


def command(kind,value):
    offset=12 if kind==0x8000001C else 24
    data=value.encode()+b'\0'; size=(offset+len(data)+7)//8*8
    return struct.pack('<III',kind,size,offset)+b'\0'*(offset-12)+data+b'\0'*(size-offset-len(data))


def binary(path,deps=(),rpaths=(),identity=None,filetype=2,version=(15,0,0),cpu=macho.ARM64):
    cmds=[command(0xC,x) for x in deps]+[command(0x8000001C,x) for x in rpaths]
    if identity: cmds.append(command(0xD,identity))
    cmds.append(struct.pack('<6I',0x32,24,1,(version[0]<<16)|(version[1]<<8)|version[2],0,0))
    raw=b''.join(cmds);header=struct.pack('<8I',0xFEEDFACF,cpu,0,filetype,len(cmds),len(raw),0,0)
    path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(header+raw);path.chmod(0o755);return path


def test_parses_dylib_identity_separately_from_loads(tmp_path):
    p=binary(tmp_path/'lib',deps=['/usr/lib/libSystem.B.dylib'],identity='@rpath/libx.dylib',filetype=6)
    image=macho.read_image(p)
    assert image.dependencies==('/usr/lib/libSystem.B.dylib',)
    assert image.identity=='@rpath/libx.dylib' and image.minimum_macos==(15,0,0)


def test_universal_arm64_slice(tmp_path):
    payload=binary(tmp_path/'thin').read_bytes();path=tmp_path/'fat'
    path.write_bytes(struct.pack('>II',0xCAFEBABE,1)+struct.pack('>IIIII',macho.ARM64,0,28,len(payload),0)+payload)
    assert macho.read_image(path).filetype==2


@pytest.mark.parametrize('raw',[b'',b'1234',b'\xcf\xfa\xed\xfe',struct.pack('>II',0xCAFEBABE,1000),struct.pack('<8I',0xFEEDFACF,macho.ARM64,0,2,1000,8,0,0)])
def test_corrupt_header_refused(tmp_path,raw):
    path=tmp_path/'bad';path.write_bytes(raw)
    with pytest.raises(BundleError): macho.read_image(path)


def test_wrong_arch_refused(tmp_path):
    p=binary(tmp_path/'intel',cpu=0x01000007)
    with pytest.raises(BundleError,match='arm64'): macho.read_image(p)


def test_bad_command_string_bounds(tmp_path):
    p=binary(tmp_path/'bad',deps=['/usr/lib/x']);data=bytearray(p.read_bytes());struct.pack_into('<I',data,40,4);p.write_bytes(data)
    with pytest.raises(BundleError,match='string'): macho.read_image(p)


def test_system_dependency_allowed_without_filesystem_presence(tmp_path):
    p=binary(tmp_path/'bin/python3',deps=['/usr/lib/libSystem.B.dylib'])
    images,changes=macho.inspect_runtime(tmp_path)
    assert len(images)==1 and changes==[]


def test_rpath_resolves_contained_library(tmp_path):
    p=binary(tmp_path/'bin/python3',deps=['@rpath/libpython.dylib'],rpaths=['@executable_path/../lib'])
    lib=binary(tmp_path/'lib/libpython.dylib',filetype=6,identity='@rpath/libpython.dylib')
    images,changes=macho.inspect_runtime(tmp_path)
    assert changes==[{'binary':str(p),'kind':'change','old':'@rpath/libpython.dylib','new':'@loader_path/../lib/libpython.dylib'}]


def test_extension_can_inherit_python_rpath(tmp_path):
    python=binary(tmp_path/'bin/python3',rpaths=['@executable_path/../lib'])
    ext=binary(tmp_path/'site/foo.so',deps=['@rpath/libx.dylib'],filetype=8)
    binary(tmp_path/'lib/libx.dylib',filetype=6)
    _,changes=macho.inspect_runtime(tmp_path)
    assert changes[0]['binary']==str(ext) and changes[0]['new']=='@loader_path/../lib/libx.dylib'


def test_standalone_tool_does_not_inherit_python_rpath(tmp_path):
    binary(tmp_path/'bin/python3',rpaths=['@executable_path/../lib'])
    binary(tmp_path/'bin/deno',deps=['@rpath/libx.dylib'])
    binary(tmp_path/'lib/libx.dylib',filetype=6)
    with pytest.raises(BundleError,match='unresolved'): macho.inspect_runtime(tmp_path)


def test_ambiguous_rpath_refused(tmp_path):
    binary(tmp_path/'bin/python3',deps=['@rpath/x.dylib'],rpaths=['@loader_path/../a','@loader_path/../b'])
    for name in ('a','b'): binary(tmp_path/name/'x.dylib',filetype=6)
    with pytest.raises(BundleError,match='ambiguous'): macho.inspect_runtime(tmp_path)


def test_external_absolute_dependency_refused(tmp_path):
    root=tmp_path/'root';external=binary(tmp_path/'outside/lib.dylib',filetype=6)
    binary(root/'bin/python3',deps=[str(external)])
    with pytest.raises(BundleError,match='external'): macho.inspect_runtime(root)


def test_loader_path_escape_refused(tmp_path):
    root=tmp_path/'root';binary(tmp_path/'outside.dylib',filetype=6)
    binary(root/'bin/python3',deps=['@loader_path/../../outside.dylib'])
    with pytest.raises(BundleError): macho.inspect_runtime(root)


def test_symlink_to_external_dependency_refused(tmp_path):
    root=tmp_path/'root';external=binary(tmp_path/'outside.dylib',filetype=6)
    binary(root/'bin/python3',deps=['@loader_path/x.dylib'])
    (root/'bin/x.dylib').symlink_to(external)
    with pytest.raises(BundleError): macho.inspect_runtime(root)


def test_library_identity_is_not_an_unresolvable_load(tmp_path):
    binary(tmp_path/'bin/python3',deps=['@loader_path/../lib/a.dylib'])
    binary(tmp_path/'lib/a.dylib',identity='/build/machine/lib/a.dylib',filetype=6)
    _,changes=macho.inspect_runtime(tmp_path)
    assert [c['kind'] for c in changes]==['id']


def test_minimum_os_too_new_refused(tmp_path):
    binary(tmp_path/'bin/python3',version=(26,0,0))
    with pytest.raises(BundleError,match='newer'): macho.inspect_runtime(tmp_path)


def test_internal_absolute_dependencies_normalized_and_rpath_erased(tmp_path):
    lib=binary(tmp_path/'lib/x.dylib',filetype=6)
    binary(tmp_path/'bin/python3',deps=[str(lib)],rpaths=[str(tmp_path/'lib')])
    _,changes=macho.inspect_runtime(tmp_path)
    assert {c['kind'] for c in changes}=={'change','delete_rpath'}


def test_plan_does_not_modify_files(tmp_path):
    binary(tmp_path/'bin/python3',deps=['/usr/lib/libSystem.B.dylib']);before=(tmp_path/'bin/python3').read_bytes()
    assert macho.normalize_dependencies(tmp_path)['status']=='DEPENDENCIES_INSPECTED'
    assert (tmp_path/'bin/python3').read_bytes()==before


def test_mutation_unavailable_on_linux(tmp_path,monkeypatch):
    binary(tmp_path/'bin/python3');monkeypatch.setattr(macho.platform,'system',lambda:'Linux')
    with pytest.raises(NativeUnavailable): macho.normalize_dependencies(tmp_path,apply=True)


def test_sign_only_macho_not_shell_wrapper(tmp_path,monkeypatch):
    binary(tmp_path/'bin/python3');binary(tmp_path/'bin/deno');binary(tmp_path/'lib/x.so',filetype=8)
    (tmp_path/'bin/yt-dlp').write_text('#!/bin/sh\necho wrapper\n')
    ent=tmp_path/'deno.entitlements';ent.write_text('<plist/>');calls=[]
    monkeypatch.setattr(macho.platform,'system',lambda:'Darwin')
    monkeypatch.setattr(macho.subprocess,'run',lambda cmd,**kw:calls.append(cmd))
    macho.sign_runtime(tmp_path,'Developer ID Application: TEST (TESTTEAM)',ent)
    assert len(calls)==3
    assert all('yt-dlp' not in c[-1] for c in calls)
    assert sum('--entitlements' in c for c in calls)==1
    assert calls[0][-1].endswith('x.so')
