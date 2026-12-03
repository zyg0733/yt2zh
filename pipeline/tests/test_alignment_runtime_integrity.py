"""Production integrity boundary uses synthetic files; no native/model claims."""
import hashlib
import json
import os
from pathlib import Path

import pytest

from yt2zh import alignment_runtime_integrity as integrity


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def manifest_for(root):
    files = {}
    for path in root.rglob("*"):
        if not path.is_file() or path.name == integrity.MANIFEST:
            continue
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            files[rel] = {"kind": "symlink", "target": os.readlink(path), "sha256": digest(path)}
        else:
            files[rel] = {"kind": "file", "size": path.stat().st_size, "sha256": digest(path), "executable": bool(path.stat().st_mode & 0o111)}
    manifest = {"schema": 1, "profile": integrity.PROFILE, "interpreter": "bin/python3", "files": files}
    (root / integrity.MANIFEST).write_text(json.dumps(manifest))
    return manifest


@pytest.fixture
def runtime(tmp_path):
    integrity._CACHE.clear()
    root = tmp_path / "alignment runtime"
    names = ["bin/python3.13", "lib/python3.13/os.py", "lib/python3.13/encodings/__init__.py",
             "lib/python3.13/site-packages/yt2zh/__init__.py", "lib/python3.13/site-packages/yt2zh/alignment_worker.py",
             "lib/python3.13/site-packages/mlx_audio/__init__.py", "lib/python3.13/site-packages/mlx/core.cpython-313-darwin.so",
             "lib/python3.13/site-packages/transformers/__init__.py", "lib/python3.13/site-packages/numpy/__init__.py",
             "lib/python3.13/site-packages/certifi/__init__.py", "THIRD_PARTY_NOTICES.txt", "ssl/cert.pem"]
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic = True\n")
    (root / "bin/python3.13").chmod(0o755)
    (root / "bin/python3").symlink_to("python3.13")
    source = root / "lib/python3.13/site-packages/yt2zh"
    source_files = {p.relative_to(source).as_posix(): digest(p) for p in source.rglob("*.py")}
    provenance = root / "build-provenance/source-python.json"
    provenance.parent.mkdir()
    provenance.write_text(json.dumps(source_files))
    manifest_for(root)
    return root


def test_inspection_never_hashes_heavy_supplies_or_executes(runtime, monkeypatch):
    original = integrity._read
    def metadata_only(*args, **kwargs):
        assert kwargs.get("content") is True
        return original(*args, **kwargs)
    monkeypatch.setattr(integrity, "_read", metadata_only)
    report = integrity.verify_alignment_runtime(runtime / "bin/python3")
    assert report["fully_verified"] is False
    assert report["source_python_files"] == 2


def test_full_hash_cache_invalidates_same_size_same_mtime_tampering(runtime):
    interpreter = runtime / "bin/python3"
    first = integrity.verify_alignment_runtime(interpreter, full=True)
    assert first["fully_verified"] and not first["hash_cache_hit"]
    assert integrity.verify_alignment_runtime(interpreter, full=True)["hash_cache_hit"]
    path = runtime / "lib/python3.13/site-packages/mlx_audio/__init__.py"
    before = path.stat()
    path.write_text("synthetic = Faux\n")
    assert path.stat().st_size == before.st_size
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(integrity.AlignmentRuntimeIntegrityError, match="hash mismatch"):
        integrity.verify_alignment_runtime(interpreter, full=True)


@pytest.mark.parametrize("kind", ["missing", "unexpected", "hardlink", "directory_link", "external_file_link"])
def test_unsafe_inventory_is_rejected_even_for_readonly_inspection(runtime, tmp_path, kind):
    if kind == "missing":
        (runtime / "ssl/cert.pem").unlink()
    elif kind == "unexpected":
        (runtime / "injected.py").write_text("injected")
    elif kind == "hardlink":
        path = runtime / "ssl/cert.pem"
        os.link(path, tmp_path / "outside-hardlink")
    elif kind == "directory_link":
        (runtime / "linked-dir").symlink_to(tmp_path, target_is_directory=True)
    else:
        target = tmp_path / "external-file"
        target.write_text("synthetic = True\n")
        path = runtime / "ssl/cert.pem"
        path.unlink()
        path.symlink_to(target)
    with pytest.raises((integrity.AlignmentRuntimeIntegrityError, OSError)):
        integrity.verify_alignment_runtime(runtime / "bin/python3")


def test_source_provenance_must_bind_exact_packaged_and_caller_code(runtime, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    for name in ("__init__.py", "alignment_worker.py"):
        (source / name).write_text("synthetic = True\n")
    assert integrity.verify_alignment_runtime(runtime / "bin/python3", source_root=source)["source_python_files"] == 2
    (source / "alignment_worker.py").write_text("different = True\n")
    with pytest.raises(integrity.AlignmentRuntimeIntegrityError, match="differs from caller"):
        integrity.verify_alignment_runtime(runtime / "bin/python3", source_root=source)


def test_source_manifest_cannot_drop_a_packaged_worker(runtime):
    provenance = runtime / "build-provenance/source-python.json"
    values = json.loads(provenance.read_text())
    del values["alignment_worker.py"]
    provenance.write_text(json.dumps(values))
    manifest_for(runtime)
    with pytest.raises(integrity.AlignmentRuntimeIntegrityError, match="source manifest mismatch"):
        integrity.verify_alignment_runtime(runtime / "bin/python3")


def test_interpreter_internal_link_cannot_escape_after_manifest_rewrite(runtime, tmp_path):
    outside = tmp_path / "outside-python"
    outside.write_text("synthetic = True\n")
    outside.chmod(0o755)
    path = runtime / "bin/python3"
    path.unlink()
    path.symlink_to(outside)
    manifest_for(runtime)
    with pytest.raises(integrity.AlignmentRuntimeIntegrityError):
        integrity.verify_alignment_runtime(path, full=True)


def test_runtime_root_replacement_during_hash_is_detected(runtime, tmp_path, monkeypatch):
    original = integrity._read
    moved = tmp_path / "moved"
    def replace_after_read(fd, relative, before, **kwargs):
        result = original(fd, relative, before, **kwargs)
        if not kwargs.get("content") and not moved.exists():
            runtime.rename(moved)
            runtime.mkdir()
        return result
    monkeypatch.setattr(integrity, "_read", replace_after_read)
    with pytest.raises((integrity.AlignmentRuntimeIntegrityError, OSError)):
        integrity.verify_alignment_runtime(runtime / "bin/python3", full=True)


@pytest.mark.parametrize("name", ["../escape", "/absolute", "a//b", "a\\b"])
def test_unsafe_manifest_names_are_rejected_before_opening_files(runtime, name):
    path = runtime / integrity.MANIFEST
    values = json.loads(path.read_text())
    values["files"][name] = values["files"]["ssl/cert.pem"]
    path.write_text(json.dumps(values))
    with pytest.raises(integrity.AlignmentRuntimeIntegrityError):
        integrity.verify_alignment_runtime(runtime / "bin/python3")
