#!/usr/bin/env python3
"""Copy a verified standalone runtime into App Resources with rollback.

The input must already pass native execution. Only the known placeholder or a
previous verified runtime can be replaced; arbitrary folders are never erased.
"""
from pathlib import Path
import argparse
import json
import os
import shutil
import sys
import tempfile
import uuid
sys.path.insert(0, str(Path(__file__).resolve().parent))
import runtime_bundle


def stage_alignment(source: Path, destination: Path, package_source: Path) -> dict:
    """Publish a source-synchronized MLX runtime using the same rollback boundary.

    Only a placeholder or a previously sealed runtime can be replaced. A failed
    publication and rollback retain the original tree for diagnosis.
    """
    import alignment_runtime_supply as alignment_supply
    if source.is_symlink() or destination.is_symlink():
        raise runtime_bundle.BundleError('alignment runtime paths must not be symlinks')
    if (source.resolve() == destination.resolve() or source.resolve().is_relative_to(destination.resolve())
            or destination.resolve().is_relative_to(source.resolve())):
        raise runtime_bundle.BundleError('alignment source/destination overlap')
    alignment_supply.check(source)
    if destination.exists():
        if not destination.is_dir():
            raise runtime_bundle.BundleError('alignment destination is not a directory')
        if {path.name for path in destination.iterdir()} != {'README.txt'}:
            alignment_supply.check(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.stage-alignment-runtime-', dir=destination.parent) as temporary:
        staged = Path(temporary) / 'new'
        backup = destination.parent / ('.alignment-runtime-rollback-' + uuid.uuid4().hex)
        alignment_supply.stage_runtime(source, staged, package_source)
        alignment_supply.check(staged, package_source)
        had_old = destination.exists()
        if had_old:
            os.replace(destination, backup)
        try:
            os.replace(staged, destination)
        except BaseException:
            if had_old:
                try:
                    os.replace(backup, destination)
                except OSError as rollback_error:
                    raise runtime_bundle.BundleError('alignment publication and rollback failed; original runtime retained at ' + str(backup)) from rollback_error
            raise
        if had_old:
            shutil.rmtree(backup)
    return {'status': 'STAGED_ALIGNMENT_NATIVE_SMOKE', 'destination': str(destination), 'signing': 'NOT_RUN'}


def stage(source: Path, destination: Path, package_source: Path) -> dict:
    if source.is_symlink() or destination.is_symlink(): raise runtime_bundle.BundleError('runtime paths must not be symlinks')
    if source.resolve()==destination.resolve() or source.resolve().is_relative_to(destination.resolve()) or destination.resolve().is_relative_to(source.resolve()):
        raise runtime_bundle.BundleError('source/destination overlap')
    runtime_bundle.check(source);runtime_bundle.check_source(source,package_source);runtime_bundle.native_check(source)
    if destination.exists():
        if not destination.is_dir(): raise runtime_bundle.BundleError('destination is not a directory')
        names={p.name for p in destination.iterdir()}
        if names!={'README.txt'}: runtime_bundle.check(destination)
    destination.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.stage-runtime-',dir=destination.parent) as d:
        work=Path(d); staged=work/'new';backup=destination.parent/('.runtime-rollback-'+uuid.uuid4().hex)
        shutil.copytree(source,staged,symlinks=True)
        runtime_bundle.check(staged);runtime_bundle.check_source(staged,package_source)
        # Verify the copied location, not just the original input location.
        runtime_bundle.native_check(staged)
        had_old=destination.exists()
        if had_old: os.replace(destination,backup)
        try: os.replace(staged,destination)
        except BaseException:
            if had_old:
                try: os.replace(backup,destination)
                except OSError as rollback_error:
                    raise runtime_bundle.BundleError('publication and rollback failed; original runtime retained at '+str(backup)) from rollback_error
            raise
        if had_old: shutil.rmtree(backup)
    return {'status':'STAGED_NATIVE_SMOKE','destination':str(destination),'signing':'NOT_RUN'}


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('source',type=Path);p.add_argument('destination',type=Path);p.add_argument('--package-source',required=True,type=Path)
    p.add_argument('--alignment-source',type=Path,help='Also stage the separately verified MLX runtime into sibling alignment-runtime')
    a=p.parse_args(argv)
    try:
        result=stage(a.source,a.destination,a.package_source)
        if a.alignment_source is not None:
            result['alignment']=stage_alignment(a.alignment_source,a.destination.parent/'alignment-runtime',a.package_source)
        print(json.dumps(result));return 0
    except runtime_bundle.NativeUnavailable as exc: print(json.dumps({'status':'NOT_RUN','reason':str(exc)}));return 2
    except (ValueError,OSError) as exc: print(json.dumps({'status':'FAIL','reason':str(exc)}));return 1
if __name__=='__main__': raise SystemExit(main())
