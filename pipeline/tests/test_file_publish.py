"""Safety properties of CLI file publication with actual temporary files."""
from __future__ import annotations

import os
from pathlib import Path
import threading

import pytest

from yt2zh import file_publish


@pytest.fixture
def files(tmp_path):
    source = tmp_path / "job" / "07_output.wav"
    source.parent.mkdir()
    source.write_bytes(b"new verified bytes")
    target = tmp_path / "exports" / "result.wav"
    target.parent.mkdir()
    return source, target


def test_new_publication_is_independent_copy_and_leaves_no_temporary(files):
    source, target = files
    result = file_publish.publish_file(source, target)
    assert target.read_bytes() == source.read_bytes()
    assert target.stat().st_ino != source.stat().st_ino
    assert result == {"destination": str(target), "backup": None}
    assert not list(target.parent.glob(".yt2zh-export-*"))
    target.write_bytes(b"user edits destination")
    assert source.read_bytes() == b"new verified bytes"


def test_existing_target_requires_explicit_replace(files):
    source, target = files
    target.write_bytes(b"old result")
    with pytest.raises(FileExistsError):
        file_publish.publish_file(source, target)
    assert target.read_bytes() == b"old result"
    assert not list(target.parent.glob(".yt2zh-export-*"))


def test_replacement_preserves_old_bytes_in_backup(files):
    source, target = files
    target.write_bytes(b"old result")
    result = file_publish.publish_file(source, target, replace=True)
    assert target.read_bytes() == b"new verified bytes"
    assert Path(result["backup"]).read_bytes() == b"old result"
    assert source.read_bytes() == b"new verified bytes"


@pytest.mark.parametrize("which", ["source", "destination", "parent"])
def test_symlinks_never_redirect_publication(files, tmp_path, which):
    source, target = files
    external = tmp_path / "external-original.wav"
    external.write_bytes(b"private original")
    if which == "source":
        source.unlink()
        source.symlink_to(external)
    elif which == "destination":
        target.symlink_to(external)
    else:
        target.parent.rmdir()
        target.parent.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises((ValueError, OSError)):
        file_publish.publish_file(source, target, replace=True)
    assert external.read_bytes() == b"private original"


def test_destination_cannot_cover_source(files):
    source, _ = files
    with pytest.raises(ValueError):
        file_publish.publish_file(source, source, replace=True)
    assert source.read_bytes() == b"new verified bytes"


def test_destination_directory_is_rejected(files):
    source, target = files
    target.mkdir()
    with pytest.raises(ValueError):
        file_publish.publish_file(source, target, replace=True)
    assert target.is_dir()


def test_missing_parent_is_not_silently_created(files):
    source, target = files
    missing = target.parent / "missing" / "result.wav"
    with pytest.raises(ValueError):
        file_publish.publish_file(source, missing)
    assert not missing.parent.exists()


def test_source_mutation_during_copy_keeps_old_target(files, monkeypatch):
    source, target = files
    target.write_bytes(b"old result")
    original = os.read
    changed = False
    def mutate(fd, count):
        nonlocal changed
        chunk = original(fd, count)
        if chunk and not changed:
            changed = True
            source.write_bytes(b"source mutated by another actor")
        return chunk
    monkeypatch.setattr(os, "read", mutate)
    with pytest.raises(ValueError):
        file_publish.publish_file(source, target, replace=True)
    assert target.read_bytes() == b"old result"
    assert not list(target.parent.glob(".yt2zh-export-*"))


def test_external_target_change_during_copy_is_not_overwritten(files, monkeypatch):
    source, target = files
    target.write_bytes(b"old result")
    original = os.read
    changed = False
    def mutate(fd, count):
        nonlocal changed
        chunk = original(fd, count)
        if chunk and not changed:
            changed = True
            target.write_bytes(b"new external user content")
        return chunk
    monkeypatch.setattr(os, "read", mutate)
    with pytest.raises(ValueError):
        file_publish.publish_file(source, target, replace=True)
    assert target.read_bytes() == b"new external user content"
    assert not list(target.parent.glob(".yt2zh-export-*"))


def test_copy_flush_failure_keeps_old_target(files, monkeypatch):
    source, target = files
    target.write_bytes(b"old result")
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("synthetic disk full")))
    with pytest.raises(OSError):
        file_publish.publish_file(source, target, replace=True)
    assert target.read_bytes() == b"old result"
    assert not list(target.parent.glob(".yt2zh-export-*"))


def test_replace_failure_preserves_target_and_backup(files, monkeypatch):
    source, target = files
    target.write_bytes(b"old result")
    monkeypatch.setattr(os, "replace", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("synthetic denial")))
    with pytest.raises(OSError):
        file_publish.publish_file(source, target, replace=True)
    assert target.read_bytes() == b"old result"
    backups = list(target.parent.glob(".result.wav.backup-*"))
    assert len(backups) == 1 and backups[0].read_bytes() == b"old result"
    assert not list(target.parent.glob(".yt2zh-export-*"))


def test_new_target_race_does_not_replace_user_content(files, monkeypatch):
    source, target = files
    original = os.link
    def create_before_link(src, dst, *args, **kwargs):
        if str(dst) == target.name:
            target.write_bytes(b"external race winner")
        return original(src, dst, *args, **kwargs)
    monkeypatch.setattr(os, "link", create_before_link)
    with pytest.raises(FileExistsError):
        file_publish.publish_file(source, target)
    assert target.read_bytes() == b"external race winner"


def test_replaced_parent_does_not_redirect_write_to_external_folder(files, tmp_path, monkeypatch):
    source, target = files
    external = tmp_path / "outside"
    external.mkdir()
    (external / target.name).write_bytes(b"outside original")
    old_parent = target.parent.with_name("exports-owned")
    original = os.read
    changed = False
    def move(fd, count):
        nonlocal changed
        chunk = original(fd, count)
        if chunk and not changed:
            changed = True
            target.parent.rename(old_parent)
            target.parent.symlink_to(external, target_is_directory=True)
        return chunk
    monkeypatch.setattr(os, "read", move)
    file_publish.publish_file(source, target)
    assert (external / target.name).read_bytes() == b"outside original"
    assert (old_parent / target.name).read_bytes() == source.read_bytes()


def test_source_swapped_to_fifo_cannot_block_or_publish(files, monkeypatch):
    source, target = files
    target.write_bytes(b"old result")
    original_open = os.open
    swapped = threading.Event()
    completed = threading.Event()
    errors = []
    def swap(path, flags, *args, **kwargs):
        if Path(path) == source and not swapped.is_set():
            source.unlink()
            os.mkfifo(source)
            swapped.set()
        return original_open(path, flags, *args, **kwargs)
    def publish():
        try:
            file_publish.publish_file(source, target, replace=True)
        except (ValueError, OSError) as exc:
            errors.append(exc)
        finally:
            completed.set()
    monkeypatch.setattr(os, "open", swap)
    worker = threading.Thread(target=publish)
    worker.start()
    finished_without_fifo_writer = completed.wait(1)
    if not finished_without_fifo_writer:
        # Release a buggy blocking reader so the regression cannot hang pytest.
        fd = original_open(source, os.O_WRONLY | os.O_NONBLOCK)
        os.write(fd, b"untrusted FIFO data")
        os.close(fd)
    worker.join(3)
    assert not worker.is_alive()
    assert finished_without_fifo_writer, "publication blocked on a non-regular replaced source"
    assert errors and target.read_bytes() == b"old result"
