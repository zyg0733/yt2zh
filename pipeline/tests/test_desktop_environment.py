"""R7-05A: authenticated read-only setup information, not model readiness."""
from fastapi.testclient import TestClient
from yt2zh.server import create_app


def test_environment_route_requires_auth(tmp_path):
    with TestClient(create_app(tmp_path / 'jobs', token='setup-secret')) as client:
        assert client.get('/environment').status_code == 401


def test_environment_is_readonly_and_distinguishes_discovery(tmp_path):
    with TestClient(create_app(tmp_path / 'jobs', token='setup-secret')) as client:
        r = client.get('/environment', headers={'X-YT2ZH-Token':'setup-secret'})
        assert r.status_code == 200
        assert r.json()['scope'] == 'local_discovery_not_execution'

import json
import importlib.util
from pathlib import Path
import subprocess
import shutil
import sys
import pytest
from yt2zh.environment import environment_snapshot


def test_environment_does_not_expose_resolved_paths():
    value = environment_snapshot(which=lambda name:'/private/SECRET/' + name)
    raw=json.dumps(value)
    assert 'SECRET' not in raw and 'private' not in raw
    assert all(t['status']=='found' and not t['execution_verified'] for t in value['tools'])


def test_missing_tools_are_not_errors_or_model_readiness():
    value=environment_snapshot(which=lambda name:None)
    assert all(t['status']=='missing' for t in value['tools'])
    assert not value['models_verified'] and not value['automatic_install']


def test_discovery_error_is_unknown():
    def broken(name): raise OSError('SECRET PATH')
    value=environment_snapshot(which=broken)
    assert all(t['status']=='unknown' for t in value['tools'])
    assert 'SECRET' not in json.dumps(value)


@pytest.mark.parametrize('version,supported',[((3,10,14),False),((3,11,0),True),((3,13,5),True)])
def test_supported_python_is_explicit(version,supported):
    assert environment_snapshot(which=lambda name:None,version=version)['python_supported'] is supported


def test_local_tools_required_remote_tools_optional():
    value=environment_snapshot(which=lambda name:None)
    assert {t['id'] for t in value['tools'] if t['required_for_local_media']}=={'ffmpeg','ffprobe'}


def test_environment_no_store_and_no_job_creation(tmp_path):
    app=create_app(tmp_path/'jobs',token='secret')
    with TestClient(app,headers={'X-YT2ZH-Token':'secret'}) as client:
        response=client.get('/environment')
        assert response.headers['cache-control']=='no-store'
        assert client.get('/jobs').json()==[]
        assert 'secret' not in response.text


def test_environment_does_not_spawn_commands(tmp_path,monkeypatch):
    app=create_app(tmp_path/'jobs',token='t')
    def forbidden(*args,**kwargs): raise AssertionError('subprocess is not read-only discovery')
    monkeypatch.setattr(subprocess,'run',forbidden)
    with TestClient(app,headers={'X-YT2ZH-Token':'t'}) as client:
        assert client.get('/environment').status_code==200


def test_environment_real_response_decodes_in_swift(tmp_path):
    compiler=shutil.which('swiftc')
    if not compiler: pytest.skip('Swift unavailable; not a complete automated PASS')
    with TestClient(create_app(tmp_path/'jobs',token='t'),headers={'X-YT2ZH-Token':'t'}) as client:
        payload=client.get('/environment').content
    fixture=tmp_path/'environment.json';fixture.write_bytes(payload)
    main=tmp_path/'main.swift'
    main.write_text('''import Foundation
let report = try JSONDecoder().decode(EnvironmentReport.self, from: Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1])))
guard report.schemaVersion == 1, report.scope == "local_discovery_not_execution", !report.modelsVerified else { fatalError("inconsistent report") }
print(report.tools.count)
''')
    root=Path(__file__).resolve().parents[2]
    subprocess.run([compiler,str(root/'app/yt2zh/Core/DesktopPolicy.swift'),str(main),'-o',str(tmp_path/'decode')],check=True,capture_output=True,timeout=40)
    output=subprocess.run([str(tmp_path/'decode'),str(fixture)],check=True,capture_output=True,text=True,timeout=5)
    assert output.stdout.strip()=='4'


# Load the actual distribution checker, not a reimplementation in the tests.
ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('runtime_bundle',ROOT/'tools/runtime_bundle.py')
bundle=importlib.util.module_from_spec(spec);spec.loader.exec_module(bundle)


@pytest.fixture
def tree(tmp_path):
    root=tmp_path/'runtime';(root/'bin').mkdir(parents=True)
    for name in bundle.TOOLS:
        p=root/'bin'/name;p.write_bytes(b'fixture executable');p.chmod(0o755)
    lib=root/'lib/python3.12';(lib/'encodings').mkdir(parents=True)
    (lib/'os.py').write_text('# fixture');(lib/'encodings/__init__.py').write_text('# fixture')
    for name in bundle.MODULES:
        package=lib/'site-packages'/name;package.mkdir(parents=True);(package/'__init__.py').write_text('# fixture')
    (root/'THIRD_PARTY_NOTICES.txt').write_text('SYNTHETIC FIXTURE: not distribution license evidence')
    return root


def test_seal_and_check_inventory(tree):
    sealed=bundle.seal(tree);assert bundle.check(tree)==sealed
    assert sealed['layout_scope']=='structural_only_not_native_certification'


def test_mutated_binary_invalidates_manifest(tree):
    bundle.seal(tree);(tree/'bin/ffmpeg').write_bytes(b'changed')
    with pytest.raises(bundle.BundleError):bundle.check(tree)


def test_extra_unlisted_file_invalidates_manifest(tree):
    bundle.seal(tree);(tree/'injected.py').write_text('bad')
    with pytest.raises(bundle.BundleError):bundle.check(tree)


def test_missing_file_invalidates_manifest(tree):
    bundle.seal(tree);(tree/'lib/python3.12/os.py').unlink()
    with pytest.raises(bundle.BundleError):bundle.check(tree)


@pytest.mark.parametrize('tool',bundle.TOOLS)
def test_all_required_executables_are_mandatory(tree,tool):
    (tree/'bin'/tool).unlink()
    with pytest.raises(bundle.BundleError):bundle.seal(tree)


def test_non_executable_tool_rejected(tree):
    (tree/'bin/ffprobe').chmod(0o644)
    with pytest.raises(bundle.BundleError):bundle.seal(tree)


def test_venv_cannot_be_sealed(tree):
    (tree/'pyvenv.cfg').write_text('home = /outside')
    with pytest.raises(bundle.BundleError,match='venv'):bundle.seal(tree)


def test_missing_package_rejected(tree):
    (tree/'lib/python3.12/site-packages/numpy/__init__.py').unlink()
    with pytest.raises(bundle.BundleError,match='numpy'):bundle.seal(tree)


def test_missing_notices_rejected(tree):
    (tree/'THIRD_PARTY_NOTICES.txt').unlink()
    with pytest.raises(bundle.BundleError):bundle.seal(tree)


def test_external_file_link_rejected(tree,tmp_path):
    external=tmp_path/'external';external.write_text('x');(tree/'linked').symlink_to(external)
    with pytest.raises(bundle.BundleError,match='external'):bundle.seal(tree)


def test_internal_file_link_recorded(tree):
    (tree/'bin/python').symlink_to('python3');manifest=bundle.seal(tree)
    assert manifest['files']['bin/python']['kind']=='symlink'
    assert bundle.check(tree)==manifest


def test_directory_link_rejected(tree):
    (tree/'lib-copy').symlink_to('lib',target_is_directory=True)
    with pytest.raises(bundle.BundleError,match='directory'):bundle.seal(tree)


def test_fifo_never_read(tree):
    import os
    os.mkfifo(tree/'fifo')
    with pytest.raises(bundle.BundleError,match='non-regular'):bundle.seal(tree)


def test_hardlink_not_independent(tree):
    import os
    os.link(tree/'bin/python3',tree/'copy')
    with pytest.raises(bundle.BundleError,match='hardlink'):bundle.seal(tree)


def test_manifest_link_not_followed(tree,tmp_path):
    out=tmp_path/'outside.json';out.write_text('private');(tree/bundle.MANIFEST).symlink_to(out)
    with pytest.raises(bundle.BundleError):bundle.seal(tree)
    assert out.read_text()=='private'


def test_tampered_record_path_does_not_read_external(tree):
    manifest=bundle.seal(tree);manifest['files']['../../outside']={'kind':'file'}
    (tree/bundle.MANIFEST).write_text(json.dumps(manifest))
    with pytest.raises(bundle.BundleError):bundle.check(tree)


def test_native_gate_cannot_pass_linux(tree,monkeypatch):
    bundle.seal(tree);monkeypatch.setattr(bundle.platform,'system',lambda:'Linux')
    with pytest.raises(bundle.NativeUnavailable):bundle.native_check(tree)


def test_cli_native_unavailable_exit_two(tree,monkeypatch,capsys):
    bundle.seal(tree);monkeypatch.setattr(bundle.platform,'system',lambda:'Linux')
    assert bundle.main(['check',str(tree),'--native'])==2
    assert json.loads(capsys.readouterr().out)['status']=='NOT_RUN'


def test_structure_does_not_execute_fixture_binaries(tree,monkeypatch):
    def fail(*a,**kw):raise AssertionError('seal/check should not execute')
    monkeypatch.setattr(subprocess,'run',fail)
    bundle.seal(tree);bundle.check(tree)


@pytest.mark.parametrize('dependency,allowed',[('/usr/lib/libSystem.B.dylib',True),('/System/Library/Frameworks/Foundation.framework/Foundation',True),('/opt/homebrew/lib/libx.dylib',False),('@rpath/libx.dylib',False),('@loader_path/../../outside',False)])
def test_native_dependency_boundary(tree,dependency,allowed):
    assert bundle.allowed_dependency(dependency,tree/'bin/python3',tree)==allowed


def test_native_dependency_internal_file(tree):
    assert bundle.allowed_dependency('@loader_path/../lib/python3.12/os.py',tree/'bin/python3',tree)


def test_build_script_reports_non_mac_not_run(tmp_path):
    import os
    shim=tmp_path/'uname';shim.write_text('#!/bin/sh\necho Linux\n');shim.chmod(0o755)
    r=subprocess.run(['/bin/bash',str(ROOT/'app/scripts/build_app.sh')],capture_output=True,text=True,timeout=5,
                     env=dict(os.environ,PATH=str(tmp_path)+':'+os.environ.get('PATH','')))
    assert r.returncode==2 and 'NOT_RUN' in r.stderr


def test_non_object_manifest_fails_cleanly(tree,capsys):
    bundle.seal(tree);(tree/bundle.MANIFEST).write_text('[]')
    assert bundle.main(['check',str(tree)])==1
    assert json.loads(capsys.readouterr().out)['status']=='FAIL'


def test_boolean_schema_rejected(tree):
    value=bundle.seal(tree);value['schema']=True
    (tree/bundle.MANIFEST).write_text(json.dumps(value))
    with pytest.raises(bundle.BundleError):bundle.check(tree)


def test_release_source_identity_rejects_stale_sidecar(tree,tmp_path):
    source=tmp_path/'project';source.mkdir();(source/'__init__.py').write_text('new source')
    with pytest.raises(bundle.BundleError,match='does not match'):bundle.check_source(tree,source)


def test_release_source_identity_matches_same_files(tree,tmp_path):
    source=tmp_path/'project';source.mkdir();(source/'__init__.py').write_text('# fixture')
    bundle.check_source(tree,source)


def test_isolated_python_does_not_modify_sealed_tree(tree):
    """Actual host interpreter import, NOT execution of synthetic Mac binaries."""
    import os
    bundle.seal(tree)
    library = tree / 'lib/python3.12/site-packages'
    code = 'import sys;sys.path.insert(0,sys.argv[1]);import yt2zh'
    result = subprocess.run([sys.executable, *bundle.ISOLATED_PYTHON_ARGS, '-c', code, str(library)],
                            env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert not list(tree.rglob('*.pyc'))
    bundle.check(tree)
