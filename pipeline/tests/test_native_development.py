from pathlib import Path
import sys
import json
import os
import subprocess
import uuid
import wave
import pytest
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'tools'))
import native_development as native
import candidate_readiness as candidate
import stage_runtime as stage
import source_manifest


UI_TEST_METHODS={
    'DesktopSmokeTests': (
        'testFirstRunExplainsEnvironmentAndAllowsDismissal',
        'testGuideCanBeReopenedWhenRuntimeMissing',
    ),
    'MediaWorkflowTests': (
        'testLocalMediaCompletesAndOriginalIsPreserved',
        'testInvalidInputDoesNotCreateTask',
        'testDraftSurvivesClosingAndReopeningWorkspace',
        'testSavedEditMakesOldResultStale',
        'testStoragePanelHasSeparateOperations',
        'testSegmentPlaybackShowsOnlyCurrentDurationAndReferenceCanRefresh',
    ),
}


def write_ui_test_inventory(root):
    for class_name, methods in UI_TEST_METHODS.items():
        source=root/'app/UITests'/f'{class_name}.swift'
        source.parent.mkdir(parents=True,exist_ok=True)
        source.write_text('import XCTest\nfinal class '+class_name+': XCTestCase {\n'+
                          '\n'.join('    func '+method+'() throws {}' for method in methods)+'\n}\n')


@pytest.fixture
def ui_fixture_parent(tmp_path,monkeypatch):
    parent=tmp_path/'ui-fixtures'
    parent.mkdir()
    monkeypatch.setattr(native,'UI_FIXTURE_PARENT',parent)
    return parent


def minimal_project(tmp_path):
    root=tmp_path/'project'
    for name in ('app/project.yml','app/Package.swift','pipeline/pyproject.toml','app/yt2zh/Main.swift','pipeline/yt2zh/__init__.py'):
        p=root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('source')
    write_ui_test_inventory(root)
    return root


def test_native_cli_requires_explicit_mode_before_any_run(tmp_path,monkeypatch):
    monkeypatch.setattr(native,'run_native',lambda *args,**kwargs:pytest.fail('implicit native execution'))
    for index,scope in enumerate(([],['--mode','invalid'])):
        output=tmp_path/str(index)
        with pytest.raises(SystemExit) as error:
            native.main(['--output',str(output),*scope])
        assert error.value.code==2 and not output.exists()


def _native_script_fixture(tmp_path,name):
    project=tmp_path/'project';tools=project/'tools';tools.mkdir(parents=True)
    script=tools/name;script.write_bytes((ROOT/'tools'/name).read_bytes())
    scripts=project/'app/scripts';scripts.mkdir(parents=True)
    (scripts/'build_app.sh').write_text('#!/bin/bash\nprintf "owned Release build stub\\n"\n')
    lock=project/'runtime.lock.json';lock.write_text('owned lock fixture')
    alignment=project/'alignment.lock.json';alignment.write_text('owned alignment lock fixture')
    binary=project/'bin';binary.mkdir()
    python=binary/'python-double'
    python.write_text('''#!/bin/bash
printf "%s\\t" "$@" >> "$TEST_LOG"
printf "\\n" >> "$TEST_LOG"
if [[ "${1:-}" == -B && "${2:-}" == - ]]; then
    exec "$FIXTURE_PYTHON" "$@"
fi
if [[ "${1:-}" == -B && "${2##*/}" == build_retention.py ]]; then
    printf '{"status":"WITHIN_LIMITS","scope":"owned fixture budget stub"}\\n'
fi
''')
    python.chmod(0o755)
    uname=binary/'uname'
    uname.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$UNAME_LOG"\nif [[ "$1" == -s ]]; then printf "Darwin\\n"; else printf "arm64\\n"; fi\n')
    uname.chmod(0o755)
    log=project/'calls.log';platform_log=project/'uname.log';output=project/'build/native/owned-output'
    env=dict(os.environ,BUILD_PYTHON=str(python),TEST_LOG=str(log),UNAME_LOG=str(platform_log),
             FIXTURE_PYTHON=sys.executable,
             PATH=str(binary)+':/usr/bin:/bin',YT2ZH_NATIVE_EVIDENCE=str(output),YT2ZH_BUILD_ROOT=str(output),
             # This fixture stubs tools, not the compiler-cache protocol. Model
             # its explicitly owned parent lease so the shell reaches the
             # mode/budget assertions instead of stopping at a stubbed wrapper.
             YT2ZH_COMPILER_CACHE_LEASE='owned-native-script-fixture-parent')
    return script,lock,alignment,log,platform_log,output,env


def test_validate_wrapper_rejects_missing_or_invalid_mode_without_side_effects(tmp_path):
    for index,args in enumerate(([],['invalid'])):
        script,_,_,log,platform_log,output,env=_native_script_fixture(tmp_path/str(index),'validate_macos.sh')
        value=subprocess.run(['/bin/bash',str(script),*args],env=env,capture_output=True,text=True,timeout=10)
        assert value.returncode==2
        assert not output.exists() and not log.exists() and not platform_log.exists()


def test_validate_wrapper_forwards_only_the_explicit_native_mode(tmp_path):
    for mode in ('build','ui','all'):
        script,_,_,log,_,_,env=_native_script_fixture(tmp_path/mode,'validate_macos.sh')
        value=subprocess.run(['/bin/bash',str(script),mode],env=env,capture_output=True,text=True,timeout=10)
        assert value.returncode==0,value.stdout+value.stderr
        commands=[line.split('\t') for line in log.read_text().splitlines()]
        assert len(commands)==1
        assert Path(commands[0][0]).name=='native_development.py'
        assert commands[0][1:3]==['--mode',mode]


def test_candidate_build_defaults_to_build_and_respects_explicit_native_scope(tmp_path):
    for index,explicit in enumerate((None,'ui','all')):
        script,lock,alignment,log,_,output,env=_native_script_fixture(tmp_path/str(index),'build_native_candidate.sh')
        args=[str(lock),str(alignment)]+([] if explicit is None else [explicit])
        value=subprocess.run(['/bin/bash',str(script),*args],env=env,capture_output=True,text=True,timeout=10)
        assert value.returncode==0,value.stdout+value.stderr
        commands=[line.split('\t') for line in log.read_text().splitlines()]
        normalized=[command for command in commands if command[:2]==['-B','-']]
        assert len(normalized)==1
        assert Path(normalized[0][2]).resolve()==script.parent.parent.resolve()
        assert Path(normalized[0][3]).resolve()==output.resolve()
        lease_checks=[command for command in commands
                      if len(command)>1 and Path(command[1]).name=='compiler_cache_retention.py']
        assert len(lease_checks)==1 and lease_checks[0][0]=='-B'
        assert lease_checks[0][4]=='verify-native-lease'
        lease_arguments=lease_checks[0][5:]
        if lease_arguments[-1:]==['']: lease_arguments=lease_arguments[:-1] # fixture logger's trailing tab
        assert lease_arguments==['--derived-data',str(output/'development-evidence/DerivedData'),
                                '--derived-data',str(script.parent.parent/'app/build')]
        budgets=[command for command in commands if len(command)>1 and Path(command[1]).name=='build_retention.py']
        assert len(budgets)==1 and budgets[0][0]=='-B'
        assert budgets[0][2:4]==['--check-limits','--reserve-native-group']
        native_commands=[command for command in commands if Path(command[0]).name=='native_development.py']
        assert len(native_commands)==1
        assert native_commands[0][1:3]==['--mode',explicit or 'build']
        assert ('native UI NOT_RUN' in value.stdout)==(explicit is None)


def test_candidate_build_rejects_invalid_native_scope_before_any_tool(tmp_path):
    script,lock,alignment,log,platform_log,output,env=_native_script_fixture(tmp_path,'build_native_candidate.sh')
    value=subprocess.run(['/bin/bash',str(script),str(lock),str(alignment),'invalid'],
                         env=env,capture_output=True,text=True,timeout=10)
    assert value.returncode==2
    assert not output.exists() and not log.exists() and not platform_log.exists()


def test_source_identity_changes_with_code_not_generated_runtime(tmp_path):
    r=minimal_project(tmp_path);identity=native.current_identity(r)
    p=r/'app/yt2zh/Resources/python-runtime/lib/generated.py';p.parent.mkdir(parents=True);p.write_text('build output')
    assert native.current_identity(r)==identity
    (r/'app/yt2zh/Main.swift').write_text('modified')
    assert native.current_identity(r)!=identity


def test_source_inventory_prunes_test_build_and_preserves_source_identity(tmp_path,monkeypatch):
    root=minimal_project(tmp_path)
    expected=source_manifest.inventory(root)
    identity=native.current_identity(root)
    generated_roots=[root/'TestBuild',root/'native_evidence']
    external=tmp_path/'external-runtime'
    external.mkdir()
    (external/'linked.py').write_text('not project source')
    for generated in generated_roots:
        resources=generated/'yt2zh.app/Contents/Resources'
        resources.mkdir(parents=True)
        (resources/'generated.py').write_text('not project source')
        (resources/'python-runtime').symlink_to(external,target_is_directory=True)
        (resources/'linked.py').symlink_to(external/'linked.py')
    original_scandir=os.scandir

    def source_scandir(path):
        if not isinstance(path,int) and any(Path(path).is_relative_to(generated) for generated in generated_roots):
            pytest.fail('source inventory entered generated application or native evidence')
        return original_scandir(path)

    monkeypatch.setattr(os,'scandir',source_scandir)
    assert source_manifest.inventory(root)==expected
    assert native.current_identity(root)==identity
    (root/'app/yt2zh/Main.swift').write_text('real source change')
    assert source_manifest.inventory(root)!=expected
    assert native.current_identity(root)!=identity


def test_native_gate_linux_records_not_run_and_never_spawns(tmp_path,monkeypatch):
    r=minimal_project(tmp_path);monkeypatch.setattr(native.platform,'system',lambda:'Linux')
    monkeypatch.setattr(native.subprocess,'Popen',lambda *a,**k:pytest.fail('native command attempted on Linux'))
    report,code=native.run_native(r,tmp_path/'evidence','all')
    assert code==2 and report['status']=='NOT_RUN'
    assert report['native_ui']=='NOT_RUN' and not report['steps']
    assert json.loads((tmp_path/'evidence/result.json').read_text())==report


def test_ui_config_requires_explicit_interpreter(tmp_path,ui_fixture_parent):
    r=minimal_project(tmp_path)
    with pytest.raises(ValueError): native.prepare_ui_config(r,'relative/python',None)
    assert not (r/'app/UITests/runtime-test-config.json').exists()
    assert not list(ui_fixture_parent.iterdir())


def test_ui_config_does_not_overwrite_old_config(tmp_path,ui_fixture_parent):
    r=minimal_project(tmp_path);config=r/'app/UITests/runtime-test-config.json';config.write_text('original')
    with pytest.raises(ValueError): native.prepare_ui_config(r,sys.executable,None)
    assert config.read_text()=='original'
    assert not list(ui_fixture_parent.iterdir())


def test_ui_config_writes_explicit_paths(tmp_path,ui_fixture_parent):
    r=minimal_project(tmp_path)
    identity=native.current_identity(r)
    config=native.prepare_ui_config(r,sys.executable,None)
    report=json.loads(config.read_text())
    assert report['python']==sys.executable and report['pythonpath']==''
    assert report['fixture_parent']==str(ui_fixture_parent.resolve())
    expected={class_name+'/'+method for class_name,methods in UI_TEST_METHODS.items() for method in methods}
    assert set(report['fixtures'])==expected
    roots=[Path(path) for path in report['fixtures'].values()]
    assert len(roots)==8 and len(set(roots))==8
    for fixture in roots:
        assert fixture.is_absolute() and fixture==fixture.resolve()
        assert fixture.parent==ui_fixture_parent.resolve() and not fixture.is_symlink()
        assert fixture.name.startswith('yt2zh-ui-')
        assert str(uuid.UUID(fixture.name.removeprefix('yt2zh-ui-')))==fixture.name.removeprefix('yt2zh-ui-')
        assert (fixture/'.synthetic-test-session').read_bytes()==b'yt2zh-synthetic-v1\n'
        for folder in ('jobs','drafts','home'):
            directory=fixture/folder
            assert directory.is_dir() and not directory.is_symlink() and not list(directory.iterdir())
        with wave.open(str(fixture/'source.wav'),'rb') as audio:
            assert (audio.getnchannels(),audio.getsampwidth(),audio.getframerate(),audio.getnframes())==(1,2,16000,960000)
            assert audio.getcomptype()=='NONE'
            # The synthetic source is voiced PCM rather than an all-zero fixture.
            assert any(audio.readframes(16000))
    assert native.current_identity(r)==identity
    config.unlink()
    assert native.current_identity(r)==identity and all(path.is_dir() for path in roots)
    (r/'app/UITests/UITestFixtureConfig.swift').write_text('struct UITestFixtureConfig {}\n')
    assert native.current_identity(r)!=identity


def test_declared_ui_inventory_maps_methods_and_rejects_ambiguous_helpers(tmp_path):
    r=minimal_project(tmp_path)
    expected={class_name+'/'+method for class_name,methods in UI_TEST_METHODS.items() for method in methods}
    actual=native.declared_ui_test_identifiers(r)
    assert len(actual)==8 and set(actual)==expected
    (r/'app/UITests/Support.swift').write_text('import XCTest\nfinal class Support { func testNotAnXCTest() {} }\n')
    with pytest.raises(ValueError): native.declared_ui_test_identifiers(r)


def test_ui_config_transports_canonical_fixture_parent(tmp_path,monkeypatch,ui_fixture_parent):
    alias=tmp_path/'fixture-parent-alias';alias.symlink_to(ui_fixture_parent,target_is_directory=True)
    monkeypatch.setattr(native,'UI_FIXTURE_PARENT',alias)
    config=native.prepare_ui_config(minimal_project(tmp_path),sys.executable,None)
    report=json.loads(config.read_text())
    assert report['fixture_parent']==str(ui_fixture_parent.resolve())
    assert all(Path(path).parent==ui_fixture_parent.resolve() and Path(path)==Path(path).resolve()
               for path in report['fixtures'].values())


def test_darwin_fixture_parent_uses_numeric_confstr_and_preserves_raw_namespace(monkeypatch):
    raw='/var/folders/ab/0123456789abcdef0123456789abcdef/T/'
    expected=Path(raw.rstrip('/'));requested=[];is_directory=Path.is_dir
    monkeypatch.setattr(native,'UI_FIXTURE_PARENT',None)
    monkeypatch.setattr(native.platform,'system',lambda:'Darwin')
    def confstr(number):
        requested.append(number)
        return raw
    monkeypatch.setattr(native.os,'confstr',confstr)
    monkeypatch.setattr(Path,'is_dir',lambda path: True if path==expected else is_directory(path))
    def reject_realpath(path,*args,**kwargs):
        pytest.fail('Darwin usertemp namespace must not be rewritten with realpath')
    monkeypatch.setattr(Path,'resolve',reject_realpath)
    assert native.resolve_ui_fixture_parent()==expected
    assert requested==[65537]
    assert str(expected).startswith('/var/folders/')


@pytest.mark.parametrize('raw',[
    '/private/tmp/',
    '/Users/synthetic/Library/Containers/yt2zhUITests-Runner/Data/tmp/',
])
def test_darwin_fixture_parent_rejects_shared_or_runner_container_root(monkeypatch,raw):
    monkeypatch.setattr(native,'UI_FIXTURE_PARENT',None)
    monkeypatch.setattr(native.platform,'system',lambda:'Darwin')
    monkeypatch.setattr(native.os,'confstr',lambda number:raw)
    # Prove that namespace rejection does not merely rely on missing directories.
    monkeypatch.setattr(Path,'is_dir',lambda path:True)
    with pytest.raises(ValueError): native.resolve_ui_fixture_parent()


def test_create_ui_fixture_preserves_owned_alias_namespace(tmp_path):
    actual_parent=tmp_path/'owned-parent';actual_parent.mkdir()
    alias=tmp_path/'owned-parent-alias';alias.symlink_to(actual_parent,target_is_directory=True)
    created=[];audio=b'synthetic fixture payload'
    fixture=native._create_ui_fixture(alias,audio,created)
    assert fixture.parent==alias and fixture!=fixture.resolve()
    assert created==[fixture]
    assert (fixture/'.synthetic-test-session').read_bytes()==b'yt2zh-synthetic-v1\n'
    assert (fixture/'source.wav').read_bytes()==audio
    assert (actual_parent/fixture.name).is_dir()


def test_invalid_pythonpath_is_rejected_before_fixture_creation(tmp_path,ui_fixture_parent):
    r=minimal_project(tmp_path)
    with pytest.raises(ValueError): native.prepare_ui_config(r,sys.executable,str(tmp_path/'missing-sidecar'))
    assert not list(ui_fixture_parent.iterdir()) and not (r/'app/UITests/runtime-test-config.json').exists()


def test_ui_config_refuses_dangling_symlink_without_creating_fixtures(tmp_path,ui_fixture_parent):
    r=minimal_project(tmp_path);config=r/'app/UITests/runtime-test-config.json'
    destination=tmp_path/'not-created';config.symlink_to(destination)
    with pytest.raises(ValueError): native.prepare_ui_config(r,sys.executable,None)
    assert config.is_symlink() and config.readlink()==destination and not destination.exists()
    assert not list(ui_fixture_parent.iterdir())


def test_ui_config_publication_collision_keeps_all_fixtures_and_old_config(tmp_path,monkeypatch,ui_fixture_parent):
    r=minimal_project(tmp_path);config=r/'app/UITests/runtime-test-config.json'
    original_open=Path.open
    def collide(path,*args,**kwargs):
        mode=args[0] if args else kwargs.get('mode','r')
        if path==config and mode=='x':
            with original_open(config,'w') as old: old.write('concurrent config')
        return original_open(path,*args,**kwargs)
    monkeypatch.setattr(Path,'open',collide)
    with pytest.raises((OSError,ValueError)) as failure:
        native.prepare_ui_config(r,sys.executable,None)
    roots=list(ui_fixture_parent.iterdir())
    assert len(roots)==8 and all(root.is_dir() and (root/'source.wav').is_file() for root in roots)
    assert config.read_text()=='concurrent config'
    assert str(ui_fixture_parent.resolve()) in str(failure.value)


def test_ui_fixture_creation_failure_preserves_partial_roots(tmp_path,monkeypatch,ui_fixture_parent):
    r=minimal_project(tmp_path);original_open=Path.open;opened=0
    def fail_third_source(path,*args,**kwargs):
        nonlocal opened
        mode=args[0] if args else kwargs.get('mode','r')
        if path.name=='source.wav' and mode=='xb':
            opened+=1
            if opened==3: raise OSError('injected synthetic WAV write failure')
        return original_open(path,*args,**kwargs)
    monkeypatch.setattr(Path,'open',fail_third_source)
    with pytest.raises(ValueError) as failure: native.prepare_ui_config(r,sys.executable,None)
    roots=list(ui_fixture_parent.iterdir())
    assert len(roots)==3 and all(path.is_dir() for path in roots)
    assert sum((path/'source.wav').is_file() for path in roots)==2
    assert not (r/'app/UITests/runtime-test-config.json').exists()
    assert all(str(path) in str(failure.value) for path in roots)


def fake_native_host(monkeypatch,callback):
    monkeypatch.setattr(native.platform,'system',lambda:'Darwin')
    monkeypatch.setattr(native.platform,'machine',lambda:'arm64')
    monkeypatch.setattr(native.shutil,'which',lambda command:'/synthetic-bin/'+command)
    class Process:
        def __init__(self,args,**kwargs): self.args=args;self.kwargs=kwargs
        def wait(self,timeout=None): return callback(self.args,self.kwargs)
    monkeypatch.setattr(native.subprocess,'Popen',Process)


@pytest.mark.parametrize('mode,failed_command',[('all','build'),('ui','test')])
def test_native_failure_removes_owned_config_but_retains_fixtures(tmp_path,monkeypatch,ui_fixture_parent,mode,failed_command):
    r=minimal_project(tmp_path);observed={}
    def run(args,kwargs):
        observed.update(json.loads((r/'app/UITests/runtime-test-config.json').read_text()))
        return 1 if args[-1]==failed_command else 0
    fake_native_host(monkeypatch,run)
    report,code=native.run_native(r,r/'tests_evidence/new-native-failure',mode,sys.executable)
    assert code==1 and report['status']=='FAIL'
    assert not (r/'app/UITests/runtime-test-config.json').exists()
    assert len(observed['fixtures'])==8 and all(Path(path).is_dir() for path in observed['fixtures'].values())


@pytest.mark.parametrize('replace_inode',[False,True])
def test_native_cleanup_preserves_replaced_config_and_fixtures(tmp_path,monkeypatch,ui_fixture_parent,replace_inode):
    r=minimal_project(tmp_path);config=r/'app/UITests/runtime-test-config.json';observed={};replacement_bytes=[]
    def run(args,kwargs):
        observed.update(json.loads(config.read_text()))
        if replace_inode:
            replacement=r/'replacement.json'
            replacement.write_bytes(config.read_bytes())
            replacement.replace(config)
            replacement_bytes.append(config.read_bytes())
        else:
            replacement_bytes.append(b'replacement belongs to another operation')
            config.write_bytes(replacement_bytes[-1])
        return 1
    fake_native_host(monkeypatch,run)
    report,code=native.run_native(r,r/'tests_evidence/new-native-cleanup','ui',sys.executable)
    assert code==1 and report['status']=='FAIL'
    assert config.read_bytes()==replacement_bytes[0]
    assert len(observed['fixtures'])==8 and all(Path(path).is_dir() for path in observed['fixtures'].values())


@pytest.mark.parametrize('count,expected',[(7,False),(8,True)])
def test_readiness_requires_current_complete_ui_inventory(tmp_path,count,expected):
    r=minimal_project(tmp_path)
    report=candidate.assess(r,{}, {'status':'PASS_NATIVE_DEVELOPMENT_ONLY','source_identity':native.current_identity(r),
        'xcode_build':'PASS','native_ui':'PASS','native_ui_tests':count},None,None)
    assert report['gates']['native_ui'] is expected
    assert report['user_acceptance_requested'] is False
    assert 'notarization/clean install' in report['remaining_release_evidence']


def test_readiness_rejects_native_count_when_no_ui_tests_declared(tmp_path):
    r=minimal_project(tmp_path)
    for path in (r/'app/UITests').glob('*.swift'): path.unlink()
    report=candidate.assess(r,{}, {'status':'PASS_NATIVE_DEVELOPMENT_ONLY','source_identity':native.current_identity(r),
        'xcode_build':'PASS','native_ui':'PASS','native_ui_tests':8},None,None)
    assert not report['gates']['native_ui'] and report['user_acceptance_requested'] is False


def test_no_native_evidence_cannot_become_acceptance_candidate(tmp_path):
    r=minimal_project(tmp_path);auto={'status':'PASS_AUTOMATED_ONLY','mode':'full_automated','checks':[{'status':'PASS'}],'source_identity':native.current_identity(r)}
    report=candidate.assess(r,auto,None,None,None)
    assert report['status']=='DEVELOPMENT_BLOCKED'
    assert report['gates']['automated'] and not report['gates']['native_ui']
    assert report['user_acceptance_requested'] is False


def test_stale_native_reports_rejected(tmp_path):
    r=minimal_project(tmp_path);identity=native.current_identity(r)
    report=candidate.assess(r,{'status':'PASS_AUTOMATED_ONLY','source_identity':identity},
                           {'source_identity':'old','xcode_build':'PASS','native_ui':'PASS','native_ui_tests':7},None,None)
    assert not report['gates']['native_build'] and not report['gates']['native_ui']


def test_native_ui_partial_count_is_not_full_gate(tmp_path):
    r=minimal_project(tmp_path);identity=native.current_identity(r)
    report=candidate.assess(r,{}, {'status':'PASS_NATIVE_DEVELOPMENT_ONLY','source_identity':identity,'xcode_build':'PASS','native_ui':'PASS','native_ui_tests':2},None,None)
    assert report['gates']['native_build'] and not report['gates']['native_ui']


def setup_staging(tmp_path,monkeypatch):
    source=tmp_path/'new';source.mkdir();(source/'data').write_text('new')
    target=tmp_path/'Resources/python-runtime';target.mkdir(parents=True);(target/'README.txt').write_text('old')
    for fn in ('check','check_source','native_check'): monkeypatch.setattr(stage.runtime_bundle,fn,lambda *a,**k: {'status':'TEST_FIXTURE_ONLY'})
    return source,target


def test_stage_unknown_destination_not_deleted(tmp_path,monkeypatch):
    source,target=setup_staging(tmp_path,monkeypatch)
    (target/'unexpected').write_text('keep')
    def reject(path):
        if path==target: raise ValueError('unverified destination')
    monkeypatch.setattr(stage.runtime_bundle,'check',reject)
    with pytest.raises(ValueError): stage.stage(source,target,tmp_path)
    assert (target/'unexpected').read_text()=='keep'


def test_staging_publication_failure_restores_previous_runtime(tmp_path,monkeypatch):
    source,target=setup_staging(tmp_path,monkeypatch);replace=stage.os.replace
    def fail_new(src,dst):
        if Path(src).name=='new': raise OSError('injected publication failure')
        return replace(src,dst)
    monkeypatch.setattr(stage.os,'replace',fail_new)
    with pytest.raises(OSError): stage.stage(source,target,tmp_path)
    assert (target/'README.txt').read_text()=='old'


def test_staging_double_failure_keeps_rollback_copy(tmp_path,monkeypatch):
    source,target=setup_staging(tmp_path,monkeypatch);replace=stage.os.replace
    def fail_restore(src,dst):
        if Path(src)==target: return replace(src,dst)
        raise OSError('injected publication/rollback failure')
    monkeypatch.setattr(stage.os,'replace',fail_restore)
    with pytest.raises(ValueError,match='retained'): stage.stage(source,target,tmp_path)
    backups=list(target.parent.glob('.runtime-rollback-*'))
    assert len(backups)==1 and (backups[0]/'README.txt').read_text()=='old'


def test_stage_success_replaces_placeholder(tmp_path,monkeypatch):
    source,target=setup_staging(tmp_path,monkeypatch)
    report=stage.stage(source,target,tmp_path)
    assert (target/'data').read_text()=='new'
    assert report['status']=='STAGED_NATIVE_SMOKE' # native checker injected, NOT an actual Mac result
    assert not list(target.parent.glob('.runtime-rollback-*'))


def test_stage_refuses_overlapping_paths(tmp_path,monkeypatch):
    source,target=setup_staging(tmp_path,monkeypatch)
    with pytest.raises(ValueError,match='overlap'): stage.stage(source,source/'child',tmp_path)


def test_readiness_refuses_partial_automated_report(tmp_path):
    r=minimal_project(tmp_path)
    report=candidate.assess(r,{'status':'PASS_AUTOMATED_ONLY','source_identity':native.current_identity(r),
        'mode':'quick_no_python_suite','checks':[{'status':'PASS'}]},None,None,None)
    assert not report['gates']['automated']


def test_readiness_refuses_failed_native_report_with_pass_fields(tmp_path):
    r=minimal_project(tmp_path)
    report=candidate.assess(r,{}, {'status':'FAIL','source_identity':native.current_identity(r),
        'xcode_build':'PASS','native_ui':'PASS','native_ui_tests':7},None,None)
    assert not report['gates']['native_build'] and not report['gates']['native_ui']


def test_readiness_refuses_stale_supply_recipe(tmp_path,monkeypatch):
    r=minimal_project(tmp_path)
    lock=tmp_path/'lock.json';lock.write_text(json.dumps({'spec':{'version':'old'}}))
    committed=r/'runtime/runtime.spec.json';committed.parent.mkdir();committed.write_text(json.dumps({'version':'new'}))
    monkeypatch.setattr(candidate.runtime_supply,'validate_lock',lambda _:None)
    report=candidate.assess(r,{},None,None,lock)
    assert not report['gates']['supply_lock'] and report['status']=='DEVELOPMENT_BLOCKED'


@pytest.fixture
def readiness_runtimes(tmp_path, monkeypatch):
    """Real lock/manifest checks with tiny, never-executed runtime fixtures."""
    import shutil
    project = minimal_project(tmp_path)
    source = project / 'pipeline/yt2zh'
    (source / 'alignment_worker.py').write_text('synthetic_worker = True\n')
    (project / 'runtime').mkdir()
    for name in ('runtime.spec.json', 'runtime.lock.json',
                 'alignment.runtime.spec.json', 'alignment.runtime.lock.json'):
        shutil.copyfile(ROOT / 'runtime' / name, project / 'runtime' / name)
    identity = native.current_identity(project)
    runtimes = {}
    for label, module, lock_name in (
        ('python', candidate.runtime_bundle, 'runtime.lock.json'),
        ('alignment', candidate.alignment_runtime_supply, 'alignment.runtime.lock.json'),
    ):
        runtime = tmp_path / 'candidate/Contents/Resources' / f'{label}-runtime'
        for name in ('python3',) if label == 'alignment' else module.TOOLS:
            executable = runtime / 'bin' / name
            executable.parent.mkdir(parents=True, exist_ok=True)
            executable.write_text('never executed synthetic fixture')
            executable.chmod(0o755)
        library = runtime / 'lib/python3.13'
        (library / 'encodings').mkdir(parents=True)
        (library / 'os.py').write_text('')
        (library / 'encodings/__init__.py').write_text('')
        site = library / 'site-packages'
        for name in module.MODULES:
            if name == 'yt2zh':
                shutil.copytree(source, site / name)
            else:
                (site / name).mkdir(parents=True)
                (site / name / '__init__.py').write_text('')
        (runtime / 'THIRD_PARTY_NOTICES.txt').write_text('synthetic inventory, NOT license clearance')
        provenance = runtime / 'build-provenance'
        provenance.mkdir()
        shutil.copyfile(project / 'runtime' / lock_name, provenance / lock_name)
        lock = json.loads((provenance / lock_name).read_text())
        receipt = {'status': 'ASSEMBLED_NATIVE_SMOKE', 'source_identity': identity,
                   'native': {'status': 'PASS_NATIVE_SMOKE_ONLY'},
                   'relocated_native': {'status': 'PASS_NATIVE_SMOKE_ONLY'},
                   'lock_sha256': candidate._digest(lock), 'license_clearance': 'NOT_RUN'}
        if label == 'alignment':
            (site / 'mlx').mkdir()
            (site / 'mlx/core.cpython-313-darwin.so').write_bytes(b'synthetic MLX extension')
            (runtime / 'ssl').mkdir()
            (runtime / 'ssl/cert.pem').write_text('synthetic CA')
            inventory = module.source_inventory(source)
            (provenance / 'source-python.json').write_text(json.dumps(inventory))
            receipt.pop('source_identity')
            receipt.update(status='STAGED_NATIVE_SMOKE', source_python_files=len(inventory),
                           source_python_sha256=candidate._digest(inventory),
                           supply_relocated_native=receipt.pop('relocated_native'))
        (provenance / 'native-build.json').write_text(json.dumps(receipt))
        module.seal(runtime)
        runtimes[label] = runtime
    # The checker must remain read-only: no native binaries, models or network.
    def forbidden(*args, **kwargs):
        pytest.fail('readiness attempted execution or network access')
    monkeypatch.setattr(native.subprocess, 'run', forbidden)
    monkeypatch.setattr(candidate.runtime_supply.Transport, 'metadata', forbidden)
    monkeypatch.setattr(candidate.runtime_supply.Transport, 'download', forbidden)
    return project, runtimes


def assess_readiness_fixture(project, runtimes, **kwargs):
    identity = native.current_identity(project)
    automated = {'status': 'PASS_AUTOMATED_ONLY', 'mode': 'full_automated',
                 'source_identity': identity, 'checks': [{'status': 'PASS'}]}
    build = {'status': 'PASS_NATIVE_DEVELOPMENT_ONLY', 'source_identity': identity,
             'xcode_build': 'PASS', 'native_ui': 'NOT_RUN', 'native_ui_tests': 0}
    return candidate.assess(project, automated, build, runtimes['python'],
                            project / 'runtime/runtime.lock.json', **kwargs)


@pytest.mark.parametrize('status', ['ASSEMBLED_NATIVE_SMOKE', 'STAGED_NATIVE_SMOKE'])
def test_readiness_requires_both_real_sealed_runtimes_without_claiming_ui_or_release(readiness_runtimes, status):
    project, runtimes = readiness_runtimes
    alignment = runtimes['alignment']
    path = alignment / 'build-provenance/native-build.json'
    receipt = json.loads(path.read_text())
    receipt['status'] = status
    if status == 'ASSEMBLED_NATIVE_SMOKE':
        receipt['relocated_native'] = receipt.pop('supply_relocated_native')
    path.write_text(json.dumps(receipt))
    candidate.alignment_runtime_supply.seal(alignment)
    before = {str(p): p.read_bytes() for runtime in runtimes.values() for p in runtime.rglob('*') if p.is_file()}
    report = assess_readiness_fixture(project, runtimes)
    assert report['status'] == 'DEVELOPMENT_BLOCKED' and report['missing'] == ['native_ui']
    assert all(all(gates.values()) for gates in report['runtime_gates'].values())
    assert report['user_acceptance_requested'] is False and 'license notices review' in report['remaining_release_evidence']
    assert before == {str(p): p.read_bytes() for runtime in runtimes.values() for p in runtime.rglob('*') if p.is_file()}


@pytest.mark.parametrize('missing', ['runtime', 'lock', 'spec', 'manifest', 'native_receipt', 'source_inventory'])
def test_readiness_alignment_missing_evidence_cannot_hide_behind_python_pass(readiness_runtimes, missing):
    project, runtimes = readiness_runtimes
    runtime = runtimes['alignment']
    paths = {'lock': project / 'runtime/alignment.runtime.lock.json',
             'spec': project / 'runtime/alignment.runtime.spec.json',
             'manifest': runtime / 'alignment-runtime-manifest.json',
             'native_receipt': runtime / 'build-provenance/native-build.json',
             'source_inventory': runtime / 'build-provenance/source-python.json'}
    if missing == 'runtime':
        runtime.rename(runtime.with_name('missing-alignment'))
    else:
        paths[missing].unlink()
    report = assess_readiness_fixture(project, runtimes)
    assert report['runtime_gates']['python']['supply_lock'] and report['runtime_gates']['python']['runtime_files']
    # Committed spec/lock removal also invalidates the whole-project receipt.
    assert report['runtime_gates']['python']['runtime_native_evidence'] is (missing not in {'lock', 'spec'})
    assert not report['gates']['runtime_native_evidence'] and not report['gates']['runtime_files']
    assert report['status'] == 'DEVELOPMENT_BLOCKED' and any(reason.startswith('alignment:') for reason in report['reasons'])


@pytest.mark.parametrize('label', ['python', 'alignment'])
@pytest.mark.parametrize('reseal', [False, True])
def test_readiness_rejects_tampered_or_resealed_stale_source_in_either_runtime(readiness_runtimes, label, reseal):
    project, runtimes = readiness_runtimes
    runtime = runtimes[label]
    (runtime / 'lib/python3.13/site-packages/yt2zh/__init__.py').write_text('different source')
    if reseal:
        module = candidate.alignment_runtime_supply if label == 'alignment' else candidate.runtime_bundle
        if label == 'alignment':
            inventory = module.source_inventory(runtime / 'lib/python3.13/site-packages/yt2zh')
            (runtime / 'build-provenance/source-python.json').write_text(json.dumps(inventory))
        module.seal(runtime)
    report = assess_readiness_fixture(project, runtimes)
    assert not report['runtime_gates'][label]['runtime_files']
    assert not report['gates']['runtime_files'] and not report['gates']['runtime_native_evidence']


@pytest.mark.parametrize('mutation', ['bad_hash', 'spec_digest', 'other_profile', 'different_valid_lock', 'embedded_lock'])
def test_readiness_alignment_lock_is_independent_and_bound_to_actual_runtime(readiness_runtimes, mutation):
    project, runtimes = readiness_runtimes
    runtime = runtimes['alignment']
    path = project / 'runtime/alignment.runtime.lock.json'
    if mutation == 'embedded_lock':
        path = runtime / 'build-provenance/alignment.runtime.lock.json'
    lock = json.loads(path.read_text())
    if mutation == 'bad_hash': lock['artifacts'][0]['sha256'] = 'not-a-sha256'
    elif mutation == 'spec_digest': lock['spec_sha256'] = '0' * 64
    elif mutation == 'other_profile': lock = json.loads((project / 'runtime/runtime.lock.json').read_text())
    else: lock['artifacts'][0]['sha256'] = '0' * 64
    path.write_text(json.dumps(lock))
    if mutation == 'embedded_lock': candidate.alignment_runtime_supply.seal(runtime)
    report = assess_readiness_fixture(project, runtimes)
    assert not report['gates']['runtime_files'] and not report['gates']['runtime_native_evidence']
    assert report['runtime_gates']['alignment']['supply_lock'] is (mutation in {'different_valid_lock', 'embedded_lock'})


@pytest.mark.parametrize('mutation', ['status', 'native_failure', 'native_shape', 'relocation', 'lock_hash',
                                     'source_hash', 'source_count', 'boolean_count', 'old_identity'])
def test_readiness_alignment_native_receipt_cannot_be_stale_or_partial(readiness_runtimes, mutation):
    project, runtimes = readiness_runtimes
    runtime = runtimes['alignment']
    path = runtime / 'build-provenance/native-build.json'
    receipt = json.loads(path.read_text())
    if mutation == 'status': receipt['status'] = 'STAGED_STRUCTURE_ONLY'
    elif mutation == 'native_failure': receipt['native']['status'] = 'NOT_RUN'
    elif mutation == 'native_shape': receipt['native'] = None
    elif mutation == 'relocation': receipt.pop('supply_relocated_native')
    elif mutation == 'lock_hash': receipt['lock_sha256'] = '0' * 64
    elif mutation == 'source_hash': receipt['source_python_sha256'] = '0' * 64
    elif mutation == 'source_count': receipt['source_python_files'] += 1
    elif mutation == 'boolean_count': receipt['source_python_files'] = True
    else: receipt['source_identity'] = 'old-source-identity'
    path.write_text(json.dumps(receipt))
    candidate.alignment_runtime_supply.seal(runtime)
    report = assess_readiness_fixture(project, runtimes)
    assert report['gates']['supply_lock'] and report['gates']['runtime_files']
    assert not report['runtime_gates']['alignment']['runtime_native_evidence']
    assert not report['gates']['runtime_native_evidence']


def test_readiness_python_stale_native_receipt_is_not_hidden_by_alignment_pass(readiness_runtimes):
    project, runtimes = readiness_runtimes
    path = runtimes['python'] / 'build-provenance/native-build.json'
    receipt = json.loads(path.read_text())
    receipt['source_identity'] = 'old-source-identity'
    path.write_text(json.dumps(receipt))
    candidate.runtime_bundle.seal(runtimes['python'])
    report = assess_readiness_fixture(project, runtimes)
    assert all(report['runtime_gates']['alignment'].values())
    assert report['gates']['runtime_files'] and not report['gates']['runtime_native_evidence']


@pytest.mark.parametrize('linked', ['runtime', 'lock'])
def test_readiness_alignment_rejects_linked_evidence(readiness_runtimes, linked):
    project, runtimes = readiness_runtimes
    path = runtimes['alignment'] if linked == 'runtime' else project / 'runtime/alignment.runtime.lock.json'
    target = path.with_name(path.name + '-actual')
    path.rename(target)
    path.symlink_to(target, target_is_directory=linked == 'runtime')
    report = assess_readiness_fixture(project, runtimes)
    assert not report['gates']['runtime_files'] and not report['gates']['runtime_native_evidence']


def test_readiness_cli_keeps_original_arguments_and_allows_explicit_alignment_paths(readiness_runtimes, monkeypatch, tmp_path):
    project, runtimes = readiness_runtimes
    monkeypatch.setattr(candidate.native_development, 'ROOT', project)
    identity = native.current_identity(project)
    automated = tmp_path / 'automated.json'
    automated.write_text(json.dumps({'status': 'PASS_AUTOMATED_ONLY', 'mode': 'full_automated',
                                    'source_identity': identity, 'checks': [{'status': 'PASS'}]}))
    build = tmp_path / 'native.json'
    build.write_text(json.dumps({'status': 'PASS_NATIVE_DEVELOPMENT_ONLY', 'source_identity': identity,
                                'xcode_build': 'PASS', 'native_ui': 'NOT_RUN'}))
    base = ['--automated', str(automated), '--native', str(build), '--runtime', str(runtimes['python']),
            '--lock', str(project / 'runtime/runtime.lock.json')]
    output = tmp_path / 'default.json'
    assert candidate.main([*base, '--output', str(output)]) == 2
    assert json.loads(output.read_text())['missing'] == ['native_ui']
    moved = tmp_path / 'independent-alignment'
    runtimes['alignment'].rename(moved)
    explicit = tmp_path / 'explicit.json'
    assert candidate.main([*base, '--alignment-runtime', str(moved),
                           '--alignment-lock', str(project / 'runtime/alignment.runtime.lock.json'),
                           '--output', str(explicit)]) == 2
    assert json.loads(explicit.read_text())['missing'] == ['native_ui']


def test_source_identity_includes_native_build_and_signing_scripts(tmp_path):
    r=minimal_project(tmp_path);identity=native.current_identity(r)
    script=r/'app/scripts/build_app.sh';script.parent.mkdir(parents=True)
    script.write_text('#!/bin/sh\necho revised build\n')
    assert native.current_identity(r)!=identity


def test_video_fixture_uses_only_bundled_ffmpeg_and_is_exclusive(tmp_path,monkeypatch):
    project=minimal_project(tmp_path)
    fixture=tmp_path/'video';fixture.mkdir()
    ffmpeg=project/'app/yt2zh/Resources/python-runtime/bin/ffmpeg'
    ffmpeg.parent.mkdir(parents=True);ffmpeg.write_text('synthetic tool marker');ffmpeg.chmod(0o755)
    commands=[]
    def encode(command,**kwargs):
        commands.append(command)
        assert kwargs['timeout']==60 and '-n' in command and '-y' not in command
        (fixture/'source.mp4').write_bytes(b'synthetic video bytes'*100)
        return native.subprocess.CompletedProcess(command,0,b'',b'')
    monkeypatch.setattr(native.subprocess,'run',encode)
    native._create_ui_video(project,fixture)
    assert commands[0][0]==str(ffmpeg) and commands[0][-1]==str(fixture/'source.mp4')
    assert 'h264_videotoolbox' in commands[0] and 'aac' in commands[0] and '-allow_sw' in commands[0]
    with pytest.raises(ValueError,match='already exists'): native._create_ui_video(project,fixture)
    assert len(commands)==1


def test_video_fixture_missing_bundled_tool_has_no_user_bin_fallback(tmp_path,monkeypatch):
    project=minimal_project(tmp_path);fixture=tmp_path/'video';fixture.mkdir()
    monkeypatch.setattr(native.subprocess,'run',lambda *args,**kwargs: pytest.fail('must not fall back to another FFmpeg'))
    with pytest.raises(ValueError,match='bundled FFmpeg'): native._create_ui_video(project,fixture)


@pytest.mark.parametrize('mode',['ui','all'])
def test_filtered_native_execution_is_explicit_and_cannot_pass_full_ui_gate(tmp_path,monkeypatch,ui_fixture_parent,mode):
    project=minimal_project(tmp_path)
    selected='DesktopSmokeTests/testFirstRunExplainsEnvironmentAndAllowsDismissal'
    commands=[]
    def run(args,kwargs):
        commands.append(args)
        if args[-1]=='test':
            kwargs['stdout'].write('Executed 1 test, with 0 failures\n')
        return 0
    fake_native_host(monkeypatch,run)
    report,code=native.run_native(project,project/'tests_evidence/new-filtered-native',mode,sys.executable,only_test=selected)
    assert code==0 and report['native_ui']=='PASS_FILTERED' and report['native_ui_tests']==1
    assert report['selected_native_ui_test']==selected
    tests=[command for command in commands if command[-1]=='test']
    assert len(tests)==1 and '-only-testing:yt2zhUITests/'+selected in tests[0]
    assert candidate.assess(project,{},report,None,None)['gates']['native_ui'] is False
    assert not (project/'app/UITests/runtime-test-config.json').exists()
    assert all(Path(path).is_dir() for path in report['ui_fixtures'].values())


@pytest.mark.parametrize('mode,selected',[
    ('build','DesktopSmokeTests/testFirstRunExplainsEnvironmentAndAllowsDismissal'),
    ('ui','MissingClass/testUnknown'),
    ('all','DesktopSmokeTests/testFirstRunExplainsEnvironmentAndAllowsDismissal -skip-testing:yt2zhUITests'),
])
def test_invalid_filter_rejected_before_preparation_or_any_native_command(tmp_path,monkeypatch,ui_fixture_parent,mode,selected):
    project=minimal_project(tmp_path)
    fake_native_host(monkeypatch,lambda *args: pytest.fail('invalid filter spawned a native command'))
    report,code=native.run_native(project,project/'tests_evidence/new-invalid-filter',mode,sys.executable,only_test=selected)
    assert code==1 and report['status']=='FAIL' and report['native_ui']=='NOT_RUN'
    assert report['steps']==[] and not list(ui_fixture_parent.iterdir())
    assert not (project/'app/UITests/runtime-test-config.json').exists()


@pytest.mark.parametrize('summary',[
    'Executed 0 tests, with 0 failures\n',
    'Executed 1 test, with 1 failure\n',
    'Executed 1 test, with 0 failures\n1 test skipped\n',
])
def test_filtered_exit_zero_without_one_unskipped_success_still_fails(tmp_path,monkeypatch,ui_fixture_parent,summary):
    project=minimal_project(tmp_path)
    selected='DesktopSmokeTests/testFirstRunExplainsEnvironmentAndAllowsDismissal'
    def run(args,kwargs):
        if args[-1]=='test': kwargs['stdout'].write(summary)
        return 0
    fake_native_host(monkeypatch,run)
    report,code=native.run_native(project,project/'tests_evidence/new-filtered-summary','ui',sys.executable,only_test=selected)
    assert code==1 and report['status']=='FAIL' and report['native_ui']=='FAIL'
    assert candidate.assess(project,{},report,None,None)['gates']['native_ui'] is False


@pytest.mark.parametrize('ui_status',['PASS_FILTERED','PASS'])
def test_readiness_rejects_explicit_filter_even_if_count_matches_full_inventory(tmp_path,ui_status):
    project=minimal_project(tmp_path)
    evidence={'status':'PASS_NATIVE_DEVELOPMENT_ONLY','source_identity':native.current_identity(project),
              'xcode_build':'PASS','native_ui':ui_status,'native_ui_tests':9,
              'selected_native_ui_test':'DesktopSmokeTests/testFirstRunExplainsEnvironmentAndAllowsDismissal'}
    report=candidate.assess(project,{},evidence,None,None)
    assert report['gates']['native_ui'] is False
    assert report['native_ui_expected_tests']==8 and report['user_acceptance_requested'] is False


def _synthetic_runtime_bin(project):
    directory=project/'app/yt2zh/Resources/python-runtime/bin';directory.mkdir(parents=True)
    for name in ['python3','ffmpeg','ffprobe']:
        path=directory/name;path.write_bytes(b'non-executed synthetic marker');path.chmod(0o755)
    return directory


@pytest.mark.parametrize('explicit_interpreter,pythonpath,expected',[
    ('bundle',None,True),('bundle','project',False),('development',None,False),
])
def test_ui_config_selects_app_bundle_only_for_exact_bundled_interpreter(tmp_path,monkeypatch,ui_fixture_parent,explicit_interpreter,pythonpath,expected):
    project=minimal_project(tmp_path)
    directory=_synthetic_runtime_bin(project)
    monkeypatch.setattr(native,'_synthetic_ui_wav',lambda:b'contract fixture, never run')
    interpreter=str(directory/'python3') if explicit_interpreter=='bundle' else sys.executable
    path=str(project/'pipeline') if pythonpath=='project' else None
    payload=json.loads(native.prepare_ui_config(project,interpreter,path).read_text())
    assert payload['bundled_runtime'] is expected
    assert payload['python']==interpreter and payload['runtime_bin']==str(directory.resolve())
    assert payload['pythonpath']==(path or '')


@pytest.mark.parametrize('tool,defect',[(tool,defect) for tool in ['ffmpeg','ffprobe'] for defect in ['missing','not_executable']])
def test_ui_config_never_advertises_incomplete_runtime_media_path(tmp_path,monkeypatch,ui_fixture_parent,tool,defect):
    project=minimal_project(tmp_path)
    directory=_synthetic_runtime_bin(project)
    if defect=='missing': (directory/tool).unlink()
    else: (directory/tool).chmod(0o644)
    monkeypatch.setattr(native,'_synthetic_ui_wav',lambda:b'contract fixture, never run')
    payload=json.loads(native.prepare_ui_config(project,sys.executable,None).read_text())
    assert 'runtime_bin' not in payload and payload['bundled_runtime'] is False


def test_failed_video_preparation_retains_partial_fixture_without_publishing_config(tmp_path,monkeypatch,ui_fixture_parent):
    project=minimal_project(tmp_path)
    video_id='MediaWorkflowTests/testVideoTrackSwitchKeepsFrameClockAndSaveReleasesLease'
    source=project/'app/UITests/MediaWorkflowTests.swift'
    source.write_text(source.read_text().replace('\n}', '\nfunc '+video_id.split('/')[1]+'() {}\n}'))
    _synthetic_runtime_bin(project)
    monkeypatch.setattr(native,'_synthetic_ui_wav',lambda:b'contract fixture, never run')
    def failure(command,**kwargs):
        Path(command[-1]).write_bytes(b'incomplete video')
        return native.subprocess.CompletedProcess(command,1,b'',b'synthetic encoder error')
    monkeypatch.setattr(native.subprocess,'run',failure)
    with pytest.raises(ValueError,match='retained synthetic roots'):
        native.prepare_ui_config(project,sys.executable,None)
    roots=list(ui_fixture_parent.iterdir())
    assert len(roots)==9 and sum((root/'source.mp4').exists() for root in roots)==1
    assert not (project/'app/UITests/runtime-test-config.json').exists()
    assert all((root/'.synthetic-test-session').is_file() for root in roots)


def test_release_compiled_core_ignores_test_session_and_development_runtime_overrides(tmp_path):
    import subprocess
    import shutil
    compiler=shutil.which('swiftc')
    if not compiler: pytest.skip('Swift unavailable; actual Release behavior not verified')
    resources=tmp_path/'Resources'
    runtime=resources/'python-runtime';(runtime/'bin').mkdir(parents=True)
    for tool in ['python3','ffmpeg','ffprobe','yt-dlp','deno']:
        path=runtime/'bin'/tool;path.write_bytes(b'non-executed synthetic marker');path.chmod(0o755)
    (runtime/'runtime-manifest.json').write_text(json.dumps({'schema':1,'platform':'macos','architecture':'arm64','interpreter':'bin/python3'}))
    main=tmp_path/'main.swift'
    main.write_text('''import Foundation
precondition(!DevelopmentTestSession.isRequested)
let session = try DevelopmentTestSession.current()
precondition(session == nil)
let runtime = try RuntimeLocator.resolve(resources: URL(fileURLWithPath: CommandLine.arguments[1]),
    environment: ProcessInfo.processInfo.environment, development: false)
precondition(runtime.bundled && runtime.pythonPath == nil)
precondition(runtime.arguments.prefix(2) == ["-I", "-B"])
let expected = URL(fileURLWithPath: CommandLine.arguments[1]).standardizedFileURL.appendingPathComponent("python-runtime/bin/python3")
precondition(runtime.python == expected)
print("PASS_RELEASE_OVERRIDES_IGNORED")
''')
    executable=tmp_path/'release-check'
    env={'PATH':'/usr/bin:/bin','HOME':str(tmp_path),'TMPDIR':str(tmp_path),
         'CLANG_MODULE_CACHE_PATH':str(tmp_path/'clang'),'SWIFT_MODULE_CACHE_PATH':str(tmp_path/'swift')}
    subprocess.run([compiler,str(ROOT/'app/yt2zh/Core/DevelopmentTestSession.swift'),str(ROOT/'app/yt2zh/Core/RuntimeLocation.swift'),str(main),'-o',str(executable)],env=env,text=True,capture_output=True,check=True,timeout=30)
    env.update({'YT2ZH_UI_TESTING':'1','YT2ZH_UI_ROOT':'/unprepared/external/session',
                'YT2ZH_PYTHON':sys.executable,'YT2ZH_PYTHONPATH':'/untrusted/development/package'})
    result=subprocess.run([str(executable),str(resources)],env=env,text=True,capture_output=True,check=True,timeout=10)
    assert result.stdout.strip()=='PASS_RELEASE_OVERRIDES_IGNORED'


def test_actual_native_fixture_ignores_unused_bundled_interpreter_and_preserves_development_guard(tmp_path):
    """Compile actual fixture; only XCUIApplication's UI surface is stubbed."""
    import plistlib
    import shutil
    import subprocess
    if sys.platform != 'darwin':
        pytest.skip('actual Darwin fixture namespace required')
    compiler=shutil.which('swiftc')
    if not compiler:
        pytest.fail('Swift compiler required for native fixture behavior')
    parent=Path(os.confstr(65537).rstrip('/'))
    roots=[]
    unused='/Users/yt2zh-fixture-'+str(uuid.uuid4())+'/Downloads/bin/python3'
    bundles=[]
    try:
        for bundled in (True,False):
            root=parent/('yt2zh-ui-'+str(uuid.uuid4()));root.mkdir(mode=0o700);roots.append(root)
            (root/'.synthetic-test-session').write_bytes(b'yt2zh-synthetic-v1\n')
            with wave.open(str(root/'source.wav'),'wb') as audio:
                audio.setnchannels(1);audio.setsampwidth(2);audio.setframerate(16000);audio.writeframes(b'\0\0'*160)
            for folder in ('jobs','drafts','home'): (root/folder).mkdir(mode=0o700)
            bundle=(tmp_path/('bundle' if bundled else 'development')).with_suffix('.bundle')
            resources=bundle/'Contents/Resources';resources.mkdir(parents=True)
            with (bundle/'Contents/Info.plist').open('wb') as handle:
                plistlib.dump({'CFBundleIdentifier':'com.yt2zh.fixture-'+str(uuid.uuid4()),'CFBundlePackageType':'BNDL'},handle)
            (resources/'runtime-test-config.json').write_text(json.dumps({
                'python':unused,'pythonpath':'/unused/pythonpath','runtime_bin':'/unused/bin',
                'bundled_runtime':bundled,'fixture_parent':str(parent),
                'fixtures':{'FixtureGuard/testLoad':str(root)}}))
            bundles.append(bundle)
        stub=tmp_path/'XCTest.swift'
        stub.write_text('''@MainActor public final class XCUIApplication {
    public var launchEnvironment: [String:String] = [:]
    public init() {}
}
''')
        main=tmp_path/'FixtureGuard.swift'
        main.write_text('''import Foundation
import XCTest
@main struct FixtureGuard {
    @MainActor static func main() throws {
        let bundled = Bundle(path: CommandLine.arguments[1])!
        let fixture = try NativeUITestFixture.load(testName: "-[FixtureGuard testLoad]", className: "FixtureGuard", bundle: bundled)
        precondition(fixture.bundledRuntime)
        let app = XCUIApplication()
        fixture.configure(app)
        precondition(app.launchEnvironment["YT2ZH_PYTHON"] == nil)
        precondition(app.launchEnvironment["YT2ZH_PYTHONPATH"] == nil)
        precondition(app.launchEnvironment["PATH"] == nil)
        do {
            _ = try NativeUITestFixture.load(testName: "-[FixtureGuard testLoad]", className: "FixtureGuard", bundle: Bundle(path: CommandLine.arguments[2])!)
            preconditionFailure("Development accepted a missing interpreter")
        } catch {
            precondition(error.localizedDescription.contains("not prepared"))
        }
        print("PASS_ACTUAL_FIXTURE_BUNDLED_REFERENCE_AND_DEV_GUARD")
    }
}
''')
        env={'PATH':'/usr/bin:/bin','HOME':str(tmp_path),'TMPDIR':str(tmp_path),
             'CLANG_MODULE_CACHE_PATH':str(tmp_path/'clang'),'SWIFT_MODULE_CACHE_PATH':str(tmp_path/'swift')}
        subprocess.run([compiler,'-swift-version','6','-parse-as-library','-emit-module','-emit-object',
                        '-module-name','XCTest','-emit-module-path',str(tmp_path/'XCTest.swiftmodule'),
                        str(stub),'-o',str(tmp_path/'XCTest.o')],env=env,capture_output=True,text=True,check=True,timeout=30)
        executable=tmp_path/'fixture-guard'
        subprocess.run([compiler,'-swift-version','6','-parse-as-library','-I',str(tmp_path),
                        str(ROOT/'app/UITests/NativeUITestFixture.swift'),str(main),str(tmp_path/'XCTest.o'),
                        '-o',str(executable)],env=env,capture_output=True,text=True,check=True,timeout=30)
        result=subprocess.run([str(executable),*(str(bundle) for bundle in bundles)],env=env,
                              capture_output=True,text=True,check=True,timeout=15)
        assert result.stdout.strip()=='PASS_ACTUAL_FIXTURE_BUNDLED_REFERENCE_AND_DEV_GUARD'
    finally:
        # Only this short-lived harness touched these owned roots, and all
        # subprocesses have exited; no App or sidecar was launched.
        for root in roots: shutil.rmtree(root)
