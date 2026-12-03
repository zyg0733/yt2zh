"""Supply-chain unit/integration tests use explicit synthetic archive/HTTP data.

Fixtures are not real macOS resources and never assert native execution PASS.
"""
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import os
import stat
import subprocess
import sys
import tarfile
import zipfile

import pytest

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'tools'))
import runtime_supply as supply


def pip_material_fixture(site):
    info = site / 'pip-26.2.1.dist-info'
    (info / 'licenses').mkdir(parents=True)
    (info / 'METADATA').write_text('Name: pip\nVersion: 26.2.1\nLicense-File: LICENSE.txt\n')
    (info / 'licenses/LICENSE.txt').write_text('Synthetic pip license')
    vendor = site / 'pip/_vendor'
    (vendor / 'certifi').mkdir(parents=True)
    (vendor / 'vendor.txt').write_text('# bundled versions\ncertifi==2026.6.17\n')
    (vendor / 'certifi/LICENSE').write_text('Synthetic vendored certifi license')
    return info, vendor


def test_pinned_deno_notice_is_offline_exact_and_bound_to_binary(locked, tmp_path, monkeypatch):
    lock, _ = locked
    monkeypatch.setattr(supply.Transport, 'download', lambda *a, **k: pytest.fail('network'))
    root = tmp_path / 'runtime'
    line = supply.install_deno_notice(root, lock)
    material = root / 'licenses/deno-2.9.5/LICENSE.md'
    assert material.read_bytes() == (ROOT / 'runtime/licenses/deno-2.9.5/LICENSE.md').read_bytes()
    assert hashlib.sha256(material.read_bytes()).hexdigest() == supply.DENO_NOTICE_SHA256
    receipt = json.loads(material.with_name('source.json').read_text())
    assert receipt['binary_archive_sha256'] == next(x['sha256'] for x in lock['artifacts'] if x['id'] == 'deno')
    assert '17fadf33a8df3af9488b9f42efd1f2290d6dc7a3' in receipt['source_url']
    assert 'NOT_license_clearance' in receipt['scope']
    assert 'embedded dependency notices still require review' in line


@pytest.mark.parametrize('damage', ['missing', 'changed', 'symlink', 'new_version'])
def test_deno_notice_mismatch_fails_before_copy(locked, tmp_path, monkeypatch, damage):
    lock, _ = locked
    repository = tmp_path / 'repo'
    source = repository / 'runtime/licenses/deno-2.9.5/LICENSE.md'
    source.parent.mkdir(parents=True)
    if damage == 'changed':
        source.write_text('changed license')
    elif damage == 'symlink':
        source.symlink_to(ROOT / 'runtime/licenses/deno-2.9.5/LICENSE.md')
    elif damage == 'new_version':
        next(x for x in lock['spec']['sources'] if x['id'] == 'deno')['tag'] = 'v2.9.6'
    monkeypatch.setattr(supply, 'ROOT', repository)
    with pytest.raises(supply.SupplyError, match='license material'):
        supply.install_deno_notice(tmp_path / 'runtime', lock)
    assert not (tmp_path / 'runtime').exists()


def test_pip_notice_uses_actual_vendor_versions_and_material_hashes(tmp_path):
    info, vendor = pip_material_fixture(tmp_path)
    lines = '\n'.join(supply.pip_notice_lines(tmp_path))
    assert 'pip==26.2.1 (included by CPython/PBS' in lines
    assert 'certifi==2026.6.17' in lines and '2026.5.20' not in lines
    for file in [info / 'licenses/LICENSE.txt', vendor / 'certifi/LICENSE']:
        assert str(file.relative_to(tmp_path)) in lines
        assert hashlib.sha256(file.read_bytes()).hexdigest() in lines
    assert 'NOT component-level license clearance' in lines


def test_deno_notice_does_not_follow_linked_destination(locked, tmp_path):
    lock, _ = locked
    root = tmp_path / 'runtime'; root.mkdir()
    external = tmp_path / 'outside'; external.mkdir()
    (root / 'licenses').symlink_to(external, target_is_directory=True)
    with pytest.raises(supply.SupplyError, match='destination must be new'):
        supply.install_deno_notice(root, lock)
    assert list(external.iterdir()) == []


@pytest.mark.parametrize('damage', ['empty_vendor', 'unpinned', 'duplicate', 'url', 'marker',
                                   'extra', 'missing_declared_license', 'traversal',
                                   'outside_material', 'missing_metadata'])
def test_pip_notice_rejects_unverifiable_or_unsafe_material(tmp_path, damage):
    site = tmp_path / 'site'
    info, vendor = pip_material_fixture(site)
    mutations = {'empty_vendor': '# no components\n', 'unpinned': 'certifi>=2026.6.17\n',
                 'duplicate': 'certifi==2026.6.17\nCertifi==2026.6.17\n',
                 'url': 'certifi @ https://example.invalid/certifi.whl\n',
                 'marker': 'certifi==2026.6.17; python_version>="3"\n',
                 'extra': 'certifi[test]==2026.6.17\n'}
    if damage in mutations:
        (vendor / 'vendor.txt').write_text(mutations[damage])
    elif damage == 'missing_declared_license':
        (info / 'licenses/LICENSE.txt').unlink()
    elif damage == 'traversal':
        (info / 'METADATA').write_text('Name: pip\nVersion: 26.2.1\nLicense-File: ../../outside\n')
    elif damage == 'outside_material':
        outside = tmp_path / 'private'; outside.write_text('private')
        (vendor / 'certifi/LICENSE').unlink()
        (vendor / 'certifi/LICENSE').symlink_to(outside)
    else:
        (info / 'METADATA').unlink()
    with pytest.raises(supply.SupplyError):
        supply.pip_notice_lines(site)


def spec_fixture():
    spec=json.loads((ROOT/'runtime/runtime.spec.json').read_text())
    spec['roots']=['parent[feature]']
    spec['packages']={'parent':'1.0.0','child':'2.0.0'}
    return spec


def wheel_meta(name,version,dependencies=()):
    filename=f'{name}-{version}-py3-none-any.whl'
    body=(name+version).encode()
    return {'info':{'name':name,'version':version,'requires_dist':list(dependencies),'requires_python':'>=3.11'},
            'urls':[{'packagetype':'bdist_wheel','filename':filename,'url':'https://files.pythonhosted.org/'+filename,
                     'size':len(body),'digests':{'sha256':hashlib.sha256(body).hexdigest()}}]}


class FakeTransport:
    def __init__(self,spec=None):
        self.spec=spec or spec_fixture();self.calls=[];self.meta={
            'parent':wheel_meta('parent','1.0.0',['child>=2; extra == "feature"','unlisted; sys_platform == "win32"']),
            'child':wheel_meta('child','2.0.0')}
        self.bodies={}
        for s in self.spec['sources']: self.bodies[s['asset']]=(s['id']+'-synthetic-archive').encode()
        self.bodies['parent-1.0.0-py3-none-any.whl']=b'parent1.0.0'
        self.bodies['child-2.0.0-py3-none-any.whl']=b'child2.0.0'
    def metadata(self,url):
        self.calls.append(url)
        if 'pypi.org' in url: return self.meta[url.split('/')[4]]
        s=next(s for s in self.spec['sources'] if s.get('repository','nonexistent') in url)
        body=self.bodies[s['asset']]
        return {'tag_name':s['tag'],'draft':False,'prerelease':False,'assets':[{'name':s['asset'],
                'browser_download_url':f"https://github.com/{s['repository']}/releases/download/{s['tag']}/{s['asset']}",
                'digest':'sha256:'+hashlib.sha256(body).hexdigest()}]}
    def download(self,url,destination,limit=supply.MAX_DOWNLOAD):
        self.calls.append(url);destination.write_bytes(self.bodies[url.rsplit('/',1)[-1]])


@pytest.fixture
def locked():
    transport=FakeTransport();return supply.lock_supplies(transport.spec,transport),transport


def test_real_spec_has_exact_versions_no_latest():
    spec=json.loads((ROOT/'runtime/runtime.spec.json').read_text());supply.validate_spec(spec)
    assert 'latest' not in json.dumps(spec) and 'numpy' in spec['packages'] and 'yt-dlp-ejs' in spec['packages']


def test_lock_records_transitive_extras_and_not_host_markers(locked):
    lock,t=locked
    assert {x['id'] for x in lock['artifacts']}=={'cpython','deno','ffmpeg','parent','child'}
    assert lock['artifacts'][0]['hash_source']=='github_release_digest'
    assert lock['artifacts'][2]['hash_source'].endswith('NOT_independent_signature')


def test_unpinned_transitive_dependency_fails():
    t=FakeTransport();del t.spec['packages']['child']
    with pytest.raises(supply.SupplyError,match='pin'): supply.lock_supplies(t.spec,t)


def test_conflicting_transitive_version_fails():
    t=FakeTransport();t.meta['parent']['info']['requires_dist']=['child>=3']
    with pytest.raises(supply.SupplyError,match='pin'): supply.lock_supplies(t.spec,t)


def test_publisher_digest_mismatch_fails():
    t=FakeTransport(); original=t.metadata
    def bad(url):
        data=original(url)
        if 'assets' in data: data['assets'][0]['digest']='sha256:'+'0'*64
        return data
    t.metadata=bad
    with pytest.raises(supply.SupplyError,match='publisher'): supply.lock_supplies(t.spec,t)


@pytest.mark.parametrize('url',['http://pypi.org/a','https://localhost/a','https://pypi.org.evil/a',
    'https://user:secret@pypi.org/a','https://pypi.org:444/a','file:///tmp/source','https://pypi.org/a#fragment'])
def test_transport_rejects_unapproved_urls(url):
    with pytest.raises(supply.SupplyError): supply.safe_url(url)


def test_offline_transport_never_opens_socket(tmp_path,monkeypatch):
    t=supply.Transport(False)
    monkeypatch.setattr(t.opener,'open',lambda *a,**k:pytest.fail('opened socket'))
    with pytest.raises(supply.SupplyError,match='network requires'): t.download('https://pypi.org/a',tmp_path/'a')


def test_redirect_policy_rechecks_destination():
    redirects=supply._Redirects()
    with pytest.raises(supply.SupplyError): redirects.redirect_request(None,None,302,'',{},'http://evil.invalid/x')


def test_lock_rejects_missing_transitive_artifact(locked):
    lock,_=locked;lock['artifacts']=[x for x in lock['artifacts'] if x['id']!='child']
    with pytest.raises(supply.SupplyError,match='absent'): supply.validate_lock(lock)


def test_lock_rejects_changed_spec(locked):
    lock,_=locked;lock['spec']['packages']['parent']='2.0.0'
    with pytest.raises(supply.SupplyError,match='spec digest'): supply.validate_lock(lock)


def test_lock_rejects_source_drift(locked):
    lock,_=locked;lock['artifacts'][0]['url']=lock['artifacts'][0]['url'].replace('/20260807/','/latest/')
    with pytest.raises(supply.SupplyError,match='pinned'): supply.validate_lock(lock)


@pytest.mark.parametrize('mutation',['hash','size','duplicate','traversal'])
def test_lock_rejects_invalid_artifacts(locked,mutation):
    lock,_=locked
    if mutation=='hash': lock['artifacts'][0]['sha256']='not a digest'
    elif mutation=='size': lock['artifacts'][0]['size']=True
    elif mutation=='duplicate': lock['artifacts'].append(lock['artifacts'][0])
    else: lock['artifacts'][0]['filename']='../file'
    with pytest.raises(supply.SupplyError): supply.validate_lock(lock)


def test_target_wheel_selection_refuses_linux_and_yanked():
    m=wheel_meta('child','2.0.0');m['urls'][0]['filename']='child-2.0.0-cp313-cp313-manylinux_2_17_x86_64.whl'
    with pytest.raises(supply.SupplyError,match='compatible'): supply.choose_wheel(m,'child','2.0.0',spec_fixture()['target'])
    m=wheel_meta('child','2.0.0');m['urls'][0]['yanked']=True
    with pytest.raises(supply.SupplyError): supply.choose_wheel(m,'child','2.0.0',spec_fixture()['target'])


def test_target_wheel_accepts_lower_macos_arm64_not_newer():
    m=wheel_meta('child','2.0.0');m['urls'][0]['filename']='child-2.0.0-cp313-cp313-macosx_11_0_arm64.whl'
    assert supply.choose_wheel(m,'child','2.0.0',spec_fixture()['target'])['filename'].endswith('arm64.whl')
    m['urls'][0]['filename']='child-2.0.0-cp313-cp313-macosx_26_0_arm64.whl'
    with pytest.raises(supply.SupplyError): supply.choose_wheel(m,'child','2.0.0',spec_fixture()['target'])


def test_hash_cache_reused_without_network(locked,tmp_path):
    lock,t=locked;paths=supply.fetch_locked(lock,tmp_path/'cache',t)
    assert len(paths)==5
    assert supply.fetch_locked(lock,tmp_path/'cache',supply.Transport(False))==paths


def test_corrupt_cache_fails_without_overwrite(locked,tmp_path):
    lock,t=locked;paths=supply.fetch_locked(lock,tmp_path/'cache',t);paths[0].write_bytes(b'corrupt')
    with pytest.raises(supply.SupplyError,match='cache'): supply.fetch_locked(lock,tmp_path/'cache',t)
    assert paths[0].read_bytes()==b'corrupt'


def test_truncated_download_never_published(locked,tmp_path):
    lock,t=locked;t.bodies[lock['artifacts'][0]['filename']]=b'truncated'
    with pytest.raises(supply.SupplyError): supply.fetch_locked(lock,tmp_path/'cache',t)
    assert not list((tmp_path/'cache').iterdir())


def test_cache_symlink_rejected(locked,tmp_path):
    lock,t=locked;cache=tmp_path/'cache';cache.mkdir();outside=tmp_path/'outside';outside.write_text('keep')
    (cache/lock['artifacts'][0]['sha256']).symlink_to(outside)
    with pytest.raises(supply.SupplyError): supply.fetch_locked(lock,cache,t)
    assert outside.read_text()=='keep'


def tar_archive(tmp_path,entries):
    path=tmp_path/'a.tar.gz'
    with tarfile.open(path,'w:gz') as tf:
        for name,data,kind in entries:
            entry=tarfile.TarInfo(name)
            if kind=='file': entry.size=len(data);entry.mode=0o755;tf.addfile(entry,io.BytesIO(data))
            else: entry.type=kind;entry.linkname=data;tf.addfile(entry)
    return path


def test_safe_extract_internal_file_links_and_hardlinks(tmp_path):
    archive=tar_archive(tmp_path,[('python/bin/python3.13',b'native-fixture','file'),('python/bin/python3','python3.13',tarfile.SYMTYPE),('python/copy','python/bin/python3.13',tarfile.LNKTYPE)])
    out=tmp_path/'out';supply.extract_archive(archive,out,'tar.gz')
    assert (out/'python/bin/python3').is_symlink()
    assert (out/'python/bin/python3').read_bytes()==b'native-fixture'
    assert (out/'python/copy').stat().st_nlink==1


@pytest.mark.parametrize('name',['../outside','/absolute','dir/../../escape','C:/windows','dir\\evil','bad\nname'])
def test_archive_traversal_rejected_and_no_partial_tree(tmp_path,name):
    archive=tar_archive(tmp_path,[(name,b'x','file')]);out=tmp_path/'out'
    with pytest.raises(supply.SupplyError): supply.extract_archive(archive,out,'tar.gz')
    assert not out.exists()


def test_archive_special_file_refused(tmp_path):
    archive=tar_archive(tmp_path,[('pipe','',tarfile.FIFOTYPE)])
    with pytest.raises(supply.SupplyError): supply.extract_archive(archive,tmp_path/'out','tar.gz')


def test_archive_external_link_refused(tmp_path):
    archive=tar_archive(tmp_path,[('file','../../outside',tarfile.SYMTYPE)])
    with pytest.raises(supply.SupplyError): supply.extract_archive(archive,tmp_path/'out','tar.gz')


def test_archive_duplicate_refused(tmp_path):
    archive=tar_archive(tmp_path,[('same',b'a','file'),('same',b'b','file')])
    with pytest.raises(supply.SupplyError,match='duplicate'): supply.extract_archive(archive,tmp_path/'out','tar.gz')


def test_archive_expansion_bounded(tmp_path,monkeypatch):
    archive=tar_archive(tmp_path,[('data',b'123456','file')]);monkeypatch.setattr(supply,'MAX_EXPANDED',4)
    with pytest.raises(supply.SupplyError,match='limit'): supply.extract_archive(archive,tmp_path/'out','tar.gz')


def test_existing_extraction_target_is_never_deleted(tmp_path):
    archive=tar_archive(tmp_path,[('data',b'x','file')]);out=tmp_path/'out';out.mkdir();(out/'keep').write_text('keep')
    with pytest.raises(supply.SupplyError): supply.extract_archive(archive,out,'tar.gz')
    assert (out/'keep').read_text()=='keep'


def test_zip_binary_mode_preserved(tmp_path):
    z=tmp_path/'deno.zip'
    with zipfile.ZipFile(z,'w') as f:
        info=zipfile.ZipInfo('deno');info.external_attr=(stat.S_IFREG|0o755)<<16;f.writestr(info,b'fixture')
    supply.extract_archive(z,tmp_path/'out','zip')
    assert (tmp_path/'out/deno').stat().st_mode&0o111


def test_zip_link_refused(tmp_path):
    z=tmp_path/'bad.zip'
    with zipfile.ZipFile(z,'w') as f:
        info=zipfile.ZipInfo('link');info.external_attr=(stat.S_IFLNK|0o777)<<16;f.writestr(info,'../outside')
    with pytest.raises(supply.SupplyError): supply.extract_archive(z,tmp_path/'out','zip')


def test_build_on_linux_is_not_run_not_fake_pass(locked,tmp_path,monkeypatch):
    lock,_=locked;monkeypatch.setattr(supply.platform,'system',lambda:'Linux')
    with pytest.raises(supply.runtime_bundle.NativeUnavailable): supply.build_runtime(lock,tmp_path/'cache',tmp_path/'out',ROOT/'pipeline/yt2zh')
    assert not (tmp_path/'out').exists()


def test_requirements_all_pinned_and_hashed(locked):
    lock,_=locked;text=supply.requirements_text(lock)
    assert text.count('--hash=sha256:')==2 and 'parent==1.0.0' in text


def test_failed_lock_does_not_write_output(tmp_path):
    code=supply.main(['lock','--spec',str(ROOT/'runtime/runtime.spec.json'),'--output',str(tmp_path/'lock.json')])
    assert code==1 and not (tmp_path/'lock.json').exists()


@pytest.mark.parametrize('failure_type',[supply.SupplyError,KeyboardInterrupt])
def test_failed_workspace_retains_only_assembled_diagnostic(tmp_path,failure_type):
    original=failure_type('synthetic build interruption')
    with pytest.raises(failure_type) as raised:
        with supply.build_workspace(tmp_path) as work:
            assembled=work/'assembled';assembled.mkdir()
            (assembled/'failed-binary').write_bytes(b'preserve for diagnosis')
            (work/'compiler-intermediate').write_text('temporary')
            raise original
    assert raised.value is original
    assert not work.exists() and not list(tmp_path.glob('.runtime-build-*'))
    retained=list(tmp_path.glob('.failed-runtime-*'))
    directories=[p for p in retained if p.is_dir()]
    receipts=[p for p in retained if p.is_file()]
    assert len(directories)==len(receipts)==1
    assert (directories[0]/'failed-binary').read_bytes()==b'preserve for diagnosis'
    assert not (directories[0]/'compiler-intermediate').exists()
    receipt=json.loads(receipts[0].read_text())
    assert receipt['status']=='FAIL_RUNTIME_BUILD'
    assert receipt['artifact']==str(directories[0]) and receipt['error_type']==failure_type.__name__
    assert receipt['scope']=='failure_diagnostic_NOT_candidate_acceptance' and receipt['models']=='NOT_RUN'


def test_successful_workspace_publishes_owned_tree_and_removes_intermediates(tmp_path):
    output=tmp_path/'runtime-output'
    with supply.build_workspace(tmp_path) as work:
        assembled=work/'assembled';assembled.mkdir()
        (assembled/'payload').write_bytes(b'synthetic published artifact')
        (work/'compiler-intermediate').write_text('temporary')
        os.rename(assembled,output)
    assert not work.exists()
    assert (output/'payload').read_bytes()==b'synthetic published artifact'
    assert not list(tmp_path.glob('.failed-runtime-*'))


def test_workspace_failure_before_assembly_leaves_no_false_diagnostic_artifact(tmp_path):
    with pytest.raises(supply.SupplyError,match='before assembly'):
        with supply.build_workspace(tmp_path) as work:
            (work/'compiler-intermediate').write_text('temporary')
            raise supply.SupplyError('before assembly')
    assert not work.exists() and not list(tmp_path.iterdir())


def test_failed_workspace_never_relocates_external_assembled_link(tmp_path):
    outside=tmp_path/'outside';outside.mkdir();(outside/'keep').write_bytes(b'private input')
    parent=tmp_path/'build';parent.mkdir()
    with pytest.raises(supply.SupplyError,match='linked'):
        with supply.build_workspace(parent) as work:
            (work/'assembled').symlink_to(outside,target_is_directory=True)
            raise supply.SupplyError('linked assembly')
    assert (outside/'keep').read_bytes()==b'private input'
    assert not work.exists() and not list(parent.iterdir())


def test_repeated_failed_workspaces_preserve_each_original_tree(tmp_path):
    for payload in [b'first failure',b'second failure']:
        with pytest.raises(supply.SupplyError):
            with supply.build_workspace(tmp_path) as work:
                assembled=work/'assembled';assembled.mkdir();(assembled/'payload').write_bytes(payload)
                raise supply.SupplyError('repeat failure')
    trees=[p for p in tmp_path.glob('.failed-runtime-*') if p.is_dir()]
    assert len(trees)==2 and {p.joinpath('payload').read_bytes() for p in trees}=={b'first failure',b'second failure'}


@pytest.fixture
def synthetic_assembly(locked,tmp_path,monkeypatch):
    """Execute builder orchestration, never synthetic binaries or native tools."""
    import macho_runtime
    import native_development
    lock,transport=locked
    cache=tmp_path/'cache';supply.fetch_locked(lock,cache,transport)
    source=tmp_path/'source';source.mkdir();(source/'__init__.py').write_text('# synthetic sidecar')
    output=tmp_path/'output'
    ids={x['sha256']:x['id'] for x in lock['artifacts']}

    def extract(archive,destination,kind):
        identifier=ids[archive.name]
        if identifier=='cpython':
            root=destination/'python';(root/'bin').mkdir(parents=True)
            (root/'bin/python3').write_bytes(b'synthetic executable');(root/'bin/python3').chmod(0o755)
            library=root/'lib/python3.13';(library/'encodings').mkdir(parents=True)
            (library/'os.py').write_text('# fixture');(library/'encodings/__init__.py').write_text('# fixture')
            for module in [*supply.runtime_bundle.MODULES[1:],'certifi']:
                package=library/'site-packages'/module;package.mkdir(parents=True)
                (package/'__init__.py').write_text('# fixture')
            (library/'site-packages/certifi/cacert.pem').write_text('synthetic CA')
            pip_material_fixture(library/'site-packages')
        elif identifier=='deno':
            destination.mkdir();(destination/'deno').write_bytes(b'synthetic executable')
        elif identifier=='ffmpeg':
            directory=destination/'ffmpeg-fixture';directory.mkdir(parents=True)
            (directory/'configure').write_text('# synthetic configure')
        else:
            pytest.fail('unexpected archive '+identifier)

    def command(args,**kwargs):
        args=[str(x) for x in args]
        assert 'OMLX_API_KEY' not in kwargs['env'] and 'OPENAI_API_KEY' not in kwargs['env']
        stdout=''
        if args[1:]==['-I','-B','-c','import platform;print(platform.python_version())']:
            stdout=lock['spec']['target']['python']
        elif args[:2]==['/usr/bin/make','install']:
            directory=Path(kwargs['cwd']).parent.parent/'ffmpeg-install/bin';directory.mkdir(parents=True)
            for name in ['ffmpeg','ffprobe']:
                path=directory/name;path.write_bytes(b'synthetic executable');path.chmod(0o755)
        elif args[:2]==['/usr/bin/xcrun','--find']:
            stdout='/usr/bin/clang'
        elif args[:2]==['/usr/bin/xcrun','--show-sdk-path']:
            stdout='/synthetic-sdk'
        return subprocess.CompletedProcess(args,0,stdout,'')

    monkeypatch.setattr(supply.platform,'system',lambda:'Darwin')
    monkeypatch.setattr(supply.platform,'machine',lambda:'arm64')
    monkeypatch.setattr(supply,'extract_archive',extract)
    monkeypatch.setattr(supply.subprocess,'run',command)
    monkeypatch.setattr(supply.runtime_bundle,'is_macho',lambda path:True)
    monkeypatch.setattr(macho_runtime,'normalize_dependencies',lambda *args,**kwargs:None)
    monkeypatch.setattr(native_development,'current_identity',lambda root:{'scope':'TEST_FIXTURE_ONLY'})
    return lock,cache,output,source


@pytest.mark.parametrize('final_failure',[False,True])
def test_assembly_receipt_cannot_claim_success_before_final_native_check(synthetic_assembly,tmp_path,monkeypatch,final_failure):
    lock,cache,output,source=synthetic_assembly
    calls=[]
    def native(root):
        calls.append(root)
        assert not output.exists()
        if len(calls)==2:
            pending=json.loads((root/'build-provenance/native-build.json').read_text())
            assert pending['status']=='ASSEMBLED_NATIVE_SMOKE_PENDING_FINAL'
            if final_failure: raise supply.runtime_bundle.BundleError('synthetic final native failure')
        return {'status':'TEST_FIXTURE_ONLY_NOT_NATIVE_EVIDENCE','call':len(calls)}
    monkeypatch.setattr(supply.runtime_bundle,'native_check',native)
    if final_failure:
        with pytest.raises(supply.runtime_bundle.BundleError,match='synthetic final'):
            supply.build_runtime(lock,cache,output,source)
        retained=[p for p in tmp_path.glob('.failed-runtime-*') if p.is_dir()]
        assert len(retained)==1 and not output.exists()
        receipt=json.loads((retained[0]/'build-provenance/native-build.json').read_text())
        assert receipt['status']=='ASSEMBLED_NATIVE_SMOKE_PENDING_FINAL'
    else:
        result=supply.build_runtime(lock,cache,output,source)
        receipt=json.loads((output/'build-provenance/native-build.json').read_text())
        assert result['status']==receipt['status']=='ASSEMBLED_NATIVE_SMOKE'
        assert receipt['native']['call']==2 and receipt['relocated_native']['call']==1
        assert (output/'licenses/deno-2.9.5/LICENSE.md').is_file()
        assert 'certifi==2026.6.17' in (output/'THIRD_PARTY_NOTICES.txt').read_text()
        assert not list(tmp_path.glob('.failed-runtime-*'))
    assert len(calls)==2 and not list(tmp_path.glob('.runtime-build-*'))


@pytest.mark.parametrize('stderr_bytes',[False,True])
def test_native_import_timeout_retains_bounded_diagnostic_in_private_environment(tmp_path,monkeypatch,stderr_bytes):
    import macho_runtime
    bundle=supply.runtime_bundle
    root=tmp_path/'runtime';(root/'ssl').mkdir(parents=True);(root/'ssl/cert.pem').write_text('synthetic CA')
    tail='importtime synthetic final diagnostic\n'
    diagnostic='discarded-start-'+('x'*5000)+tail
    calls=[]
    def timeout(args,**kwargs):
        calls.append((args,kwargs))
        assert kwargs['timeout']==30 and kwargs['capture_output'] and kwargs['text']
        assert not any('KEY' in key or 'TOKEN' in key for key in kwargs['env'])
        assert Path(kwargs['env']['HOME']).is_relative_to(Path(kwargs['cwd']))
        assert '-I' in args and '-B' in args and args[args.index('-X')+1]=='importtime'
        raise subprocess.TimeoutExpired(args,30,stderr=diagnostic.encode() if stderr_bytes else diagnostic)
    monkeypatch.setenv('OPENAI_API_KEY','synthetic forbidden inheritance')
    monkeypatch.setenv('OMLX_API_KEY','synthetic forbidden inheritance')
    monkeypatch.setattr(bundle.platform,'system',lambda:'Darwin')
    monkeypatch.setattr(bundle.platform,'machine',lambda:'arm64')
    monkeypatch.setattr(bundle,'check',lambda directory:{'scope':'TEST_FIXTURE_ONLY'})
    monkeypatch.setattr(macho_runtime,'inspect_runtime',lambda directory:([],[]))
    monkeypatch.setattr(bundle.subprocess,'run',timeout)
    with pytest.raises(bundle.BundleError) as raised:
        bundle.native_check(root)
    message=str(raised.value)
    assert message=='native command timed out: python3\n'+diagnostic[-4000:]
    assert tail in message and 'discarded-start' not in message
    assert len(calls)==1 and not Path(calls[0][1]['env']['HOME']).exists()
