#!/usr/bin/env python3
"""Run actual Mac build/UI gates and retain results. No implicit installs.

NOT_RUN is exit 2 and cannot become READY_FOR_USER_ACCEPTANCE. Runtime supply
resolution/assembly is a separate explicit build operation. This runner does
not request user media, model credentials, notification access or acceptance.
"""
from __future__ import annotations
import argparse
from array import array
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import platform
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import wave
import compiler_cache_retention as compiler_cache

ROOT=Path(__file__).resolve().parents[1]
# Unit tests may inject an owned directory. Native execution obtains the same
# Darwin user-temp namespace that AppKit/SwiftUI use, not the runner container.
UI_FIXTURE_PARENT: Path | None=None


def current_identity(root: Path) -> str:
    h=hashlib.sha256()
    for folder in ('app/yt2zh','app/UITests','app/Tests','app/scripts','pipeline/yt2zh','pipeline/tests','tools','verifier','runtime','.github'):
        parent=root/folder
        for p in sorted(parent.rglob('*')):
            relative=p.relative_to(root).as_posix()
            if relative.startswith(('app/yt2zh/Resources/python-runtime/', 'app/yt2zh/Resources/alignment-runtime/')) or p.name=='runtime-test-config.json': continue
            if p.is_file() and p.suffix in ('.py','.swift','.sh','.entitlements','.yml','.json') and '__pycache__' not in p.parts:
                h.update(relative.encode()+b'\0'+p.read_bytes()+b'\0')
    for relative in ('app/project.yml','app/Package.swift','pipeline/pyproject.toml'):
        h.update(relative.encode()+b'\0'+(root/relative).read_bytes()+b'\0')
    return h.hexdigest()


def declared_ui_test_identifiers(root: Path) -> list[str]:
    """Use class/method identity, never XCTest execution order, to assign storage."""
    identifiers=[]
    for source in sorted((root/'app/UITests').glob('*.swift')):
        text=source.read_text()
        methods=re.findall(r'\bfunc\s+(test\w+)\s*\(',text)
        if not methods: continue
        classes=re.findall(r'\bclass\s+(\w+)\s*:\s*XCTestCase\b',text)
        if len(classes)!=1: raise ValueError('ambiguous native UI test class: '+source.name)
        identifiers.extend(classes[0]+'/'+method for method in methods)
    if not identifiers or len(set(identifiers))!=len(identifiers):
        raise ValueError('missing or duplicate native UI test identifiers')
    return sorted(identifiers)


def _synthetic_ui_wav() -> bytes:
    # Keep the original 60-second, 16kHz mono PCM fixture's duration so Mock
    # Chinese utterances have room. No user media is read by the preparer.
    samples=array('h',(int(math.sin(i*math.pi*2*220/16_000)*1800) for i in range(60*16_000)))
    if sys.byteorder!='little': samples.byteswap()
    output=io.BytesIO()
    with wave.open(output,'wb') as audio:
        audio.setnchannels(1);audio.setsampwidth(2);audio.setframerate(16_000)
        audio.writeframes(samples.tobytes())
    return output.getvalue()


def resolve_ui_fixture_parent() -> Path:
    if UI_FIXTURE_PARENT is not None: return UI_FIXTURE_PARENT.resolve(strict=True)
    if platform.system()!='Darwin': raise ValueError('native UI fixtures require Darwin user temporary storage')
    # Darwin's SDK defines _CS_DARWIN_USER_TEMP_DIR as 65537. Python does not
    # expose its symbolic name on this host. A sandboxed runner gets its own
    # container from this call; preparation must run outside that sandbox.
    raw=os.confstr(65537)
    if not isinstance(raw,str) or not re.fullmatch(r'/var/folders/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/T/?',raw):
        raise ValueError('native UI preparation requires the non-sandboxed Darwin user temporary directory')
    # Foundation standardizes /private/var back to /var. Keep the confstr
    # namespace intact so the App's unchanged canonical root guard agrees.
    return Path(raw.rstrip('/'))


def _create_ui_fixture(parent: Path, audio: bytes, created: list[Path]) -> Path:
    fixture=parent/('yt2zh-ui-'+str(uuid.uuid4()))
    fixture.mkdir() # Exclusive creation; an existing directory is never reused.
    created.append(fixture)
    with (fixture/'.synthetic-test-session').open('xb') as marker:
        marker.write(b'yt2zh-synthetic-v1\n')
    with (fixture/'source.wav').open('xb') as source: source.write(audio)
    for directory in ('jobs','drafts','home'): (fixture/directory).mkdir()
    return fixture


def _create_ui_video(root: Path, fixture: Path) -> None:
    """Only the dedicated video test receives additional synthetic H264/AAC."""
    ffmpeg=root/'app/yt2zh/Resources/python-runtime/bin/ffmpeg'
    if not ffmpeg.is_file() or not os.access(ffmpeg,os.X_OK):
        raise ValueError('bundled FFmpeg is required for the native video fixture')
    target=fixture/'source.mp4'
    if target.exists() or target.is_symlink(): raise ValueError('native video fixture already exists')
    command=[str(ffmpeg),'-hide_banner','-loglevel','error','-f','lavfi','-i',
             'testsrc2=duration=12:size=320x180:rate=20','-f','lavfi','-i',
             'sine=frequency=440:duration=12','-c:v','h264_videotoolbox','-allow_sw','1',
             '-b:v','350k','-pix_fmt','yuv420p','-c:a','aac','-shortest','-n',str(target)]
    completed=subprocess.run(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=60,check=False)
    if completed.returncode or not target.is_file() or target.stat().st_size < 1024:
        raise ValueError('bundled FFmpeg could not generate native H264/AAC fixture: '+
                         completed.stderr.decode('utf-8',errors='replace')[-2000:])


def prepare_ui_config(root: Path, python: str, pythonpath: str | None) -> Path:
    executable=Path(python)
    if not executable.is_absolute() or not executable.is_file() or not os.access(executable,os.X_OK): raise ValueError('explicit executable native-test Python required')
    if pythonpath and (not Path(pythonpath).is_absolute() or not (Path(pythonpath)/'yt2zh/__init__.py').is_file()): raise ValueError('invalid sidecar PYTHONPATH')
    config=root/'app/UITests/runtime-test-config.json'
    if config.exists() or config.is_symlink(): raise ValueError('old UI config exists; inspect/remove it before another run')
    identifiers=declared_ui_test_identifiers(root)
    parent=resolve_ui_fixture_parent()
    if not parent.is_dir(): raise ValueError('native UI fixture parent is not a directory')
    created=[]
    try:
        audio=_synthetic_ui_wav()
        fixtures={identifier:str(_create_ui_fixture(parent,audio,created)) for identifier in identifiers}
        video_identifier='MediaWorkflowTests/testVideoTrackSwitchKeepsFrameClockAndSaveReleasesLease'
        if video_identifier in fixtures: _create_ui_video(root,Path(fixtures[video_identifier]))
        payload={'python':str(executable),'pythonpath':pythonpath or '',
                 'fixture_parent':str(parent),'fixtures':fixtures}
        runtime_bin=root/'app/yt2zh/Resources/python-runtime/bin'
        if all((runtime_bin/name).is_file() and os.access(runtime_bin/name,os.X_OK) for name in ('ffmpeg','ffprobe')):
            payload['runtime_bin']=str(runtime_bin.resolve())
        payload['bundled_runtime']=pythonpath is None and executable.absolute()==(runtime_bin/'python3').absolute()
        # The runner cannot write the App's Darwin user-temp directory. This host
        # creates the complete fixtures; the runner only reads its assigned one.
        with config.open('x',encoding='utf-8') as handle:
            json.dump(payload,handle,ensure_ascii=False,indent=2);handle.write('\n')
    except (OSError,ValueError,subprocess.TimeoutExpired) as error:
        raise ValueError('native UI preparation failed; retained synthetic roots: '+
                         ', '.join(str(path) for path in created)+'; '+str(error)) from error
    return config


@compiler_cache.managed_entry
def run_native(root: Path, output: Path, mode: str, python: str | None = None, pythonpath: str | None = None, only_test: str | None = None) -> tuple[dict,int]:
    if mode not in ('build','ui','all'):
        raise ValueError('an explicit native mode is required: build, ui or all')
    output.mkdir(parents=True,exist_ok=True)
    result={'schema':1,'scope':'native_development_NOT_user_acceptance','source_identity':current_identity(root),
            'started_at':datetime.now(timezone.utc).isoformat(),'platform':platform.system()+' '+platform.machine(),'steps':[],
            'xcode_build':'NOT_RUN','native_ui':'NOT_RUN','real_models':'NOT_RUN','signed_install':'NOT_RUN'}
    cache_session = None
    def finish(code):
        if cache_session is not None:
            try:
                result["compiler_cache"] = cache_session.finish(success=code == 0)
                if result["compiler_cache"]["status"] == "REVIEW_REQUIRED":
                    code = 1; result["reason"] = "compiler cache retention requires review"
            except (OSError,ValueError,KeyError) as exc:
                code = 1; result["compiler_cache"] = {"status":"REVIEW_REQUIRED","reason":str(exc)}
        result['finished_at']=datetime.now(timezone.utc).isoformat()
        result['status']='PASS_NATIVE_DEVELOPMENT_ONLY' if code==0 else ('NOT_RUN' if code==2 else 'FAIL')
        (output/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n');return result,code
    if platform.system()!='Darwin' or platform.machine()!='arm64':
        result['reason']='requires a macOS arm64 development executor with Xcode';return finish(2)
    if any(shutil.which(x) is None for x in ('xcodebuild','xcodegen')):
        result['reason']='Xcode and XcodeGen must be explicitly installed';return finish(2)
    config=None;config_contents=None;config_identity=None
    def execute(name,args,timeout=600):
        start=time.monotonic()
        if cache_session is not None: cache_session.checkpoint()
        with (output/(name+'.log')).open('w') as log:
            proc=subprocess.Popen(args,cwd=root/'app',stdout=log,stderr=subprocess.STDOUT,start_new_session=True,
                                  pass_fds=cache_session.pass_fds if cache_session else (),
                                  env=cache_session.environment() if cache_session else None)
            try: code=proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                if cache_session is not None: cache_session.uncertain = True
                os.killpg(proc.pid,signal.SIGKILL);proc.wait();code=124
        if cache_session is not None and code < 0: cache_session.uncertain = True
        result['steps'].append({'name':name,'exit_code':code,'seconds':round(time.monotonic()-start,3),'status':'PASS' if code==0 else 'FAIL'})
        if cache_session is not None: cache_session.checkpoint()
        return code
    try:
        cache_session = compiler_cache.Session(root, output, 'native', native_roots=[output/'DerivedData'])
        if only_test is not None:
            if mode not in ('ui','all') or only_test not in declared_ui_test_identifiers(root):
                raise ValueError('filtered native test must name one declared UI test')
            result['selected_native_ui_test']=only_test
        if mode in ('ui','all'):
            if not python: result['reason']='native UI requires --python; no guessed interpreter';return finish(2)
            config=prepare_ui_config(root,python,pythonpath)
            config_contents=config.read_bytes()
            props=config.stat();config_identity=(props.st_dev,props.st_ino)
            result['ui_fixtures']=json.loads(config_contents)['fixtures']
        if execute('toolchain',['xcodebuild','-version'],30) or execute('xcodegen',['xcodegen','generate','--spec','project.yml'],60): return finish(1)
        base=['xcodebuild','-project','yt2zh.xcodeproj','-scheme','yt2zh','-configuration','Debug',
              '-destination','platform=macOS,arch=arm64','ARCHS=arm64','ONLY_ACTIVE_ARCH=NO',
              '-derivedDataPath',str(output/'DerivedData')]
        if mode in ('build','all'):
            code=execute('xcode_build',base+['-resultBundlePath',str(output/'Build.xcresult'),'CODE_SIGNING_ALLOWED=NO','build'])
            result['xcode_build']='PASS' if code==0 else 'FAIL'
            if code: return finish(1)
        if mode in ('ui','all'):
            # Separate build with normal development signing: an unsigned build
            # is not a usable native XCTest runner.
            selection=[] if only_test is None else ['-only-testing:yt2zhUITests/'+only_test]
            code=execute('native_ui',base+['-resultBundlePath',str(output/'UI.xcresult')]+selection+['test'],900)
            if code: result['native_ui']='FAIL';return finish(1)
            text=(output/'native_ui.log').read_text(errors='replace')
            summaries=re.findall(r'Executed (\d+) tests?, with (\d+) failures?',text)
            expected=len(declared_ui_test_identifiers(root)) if only_test is None else 1
            count=max((int(n) for n,f in summaries if int(f)==0),default=0)
            # Missing or ambiguous native results are failures, not an exit-0
            # substitute for running the declared test target.
            if count<expected or (only_test is None and expected<7) or re.search(r'\b[1-9]\d* tests? skipped\b',text,re.I):
                result['native_ui']='FAIL';result['reason']='native test count missing/incomplete or skipped';return finish(1)
            result['native_ui']='PASS' if only_test is None else 'PASS_FILTERED';result['native_ui_tests']=count
        if current_identity(root)!=result['source_identity']: result['reason']='sources changed during native run';return finish(1)
        return finish(0)
    except (OSError,ValueError) as exc:
        result['reason']=str(exc);return finish(1)
    finally:
        # Delete only our unchanged published config. Never clean synthetic
        # roots: a failed App/child may still own them, and evidence is retained.
        if config is not None and not config.is_symlink():
            try:
                props=config.stat()
                if ((props.st_dev,props.st_ino)==config_identity and
                        config.read_bytes()==config_contents): config.unlink()
            except OSError: pass


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--mode',choices=['build','ui','all'],required=True);p.add_argument('--output',type=Path,required=True)
    p.add_argument('--python');p.add_argument('--pythonpath');p.add_argument('--only-test');a=p.parse_args(argv)
    try:
        a.output=a.output.resolve(strict=False)
    except (OSError,RuntimeError,ValueError) as exc:
        print(json.dumps({'status':'NOT_RUN','reason':'cannot resolve native output path: '+str(exc)},ensure_ascii=False));return 2
    output_roots=[ROOT/name for name in ('tests_evidence','app/tests_evidence','build/native','native_evidence')]
    if not any(a.output.is_relative_to(parent) for parent in output_roots):
        print(json.dumps({'status':'NOT_RUN','reason':'resolved native output must be within tests_evidence, app/tests_evidence, build/native or native_evidence under the project root'},ensure_ascii=False));return 2
    # Fresh destination keeps older successes from being mistaken for this run.
    if a.output.exists(): print('FAIL: evidence output already exists');return 1
    try:
        from build_retention import check_limits
        retention=check_limits(ROOT,reserve_native_groups=1)
    except (ImportError,OSError,ValueError,KeyError,TypeError) as exc:
        print(json.dumps({'status':'NOT_RUN','reason':'build retention check failed: '+str(exc)},ensure_ascii=False));return 2
    if retention['status']!='WITHIN_LIMITS':
        print(json.dumps({'status':'NOT_RUN','reason':'build retention limit exceeded; review cleanup before building','retention':retention},ensure_ascii=False));return 2
    result,code=run_native(ROOT,a.output,a.mode,a.python,a.pythonpath,a.only_test)
    print(json.dumps(result,ensure_ascii=False));return code
if __name__=='__main__': raise SystemExit(main())
