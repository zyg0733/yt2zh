"""Public source exports must remain separate from local evidence and heavyweight assets."""
import hashlib
import os
from pathlib import Path
import sys
from zipfile import ZipFile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from export_public_source import FILE_LIST, PLACEHOLDERS, ROOT_FILES, export, read_source


def test_only_reviewed_sources_are_published_with_verified_digests(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "app").mkdir()
    src = tmp_path / "app/Main.swift"
    src.write_text("// synthetic source\n")
    for root_file in ROOT_FILES:
        (tmp_path / root_file).write_text("fixture\n")
    (tmp_path / FILE_LIST).write_text("\n".join(sorted(ROOT_FILES | {FILE_LIST, "app/Main.swift"})) + "\n")
    (tmp_path / ".env.local").write_text("private fixture\n")
    out = tmp_path / "source.zip"
    count = export(tmp_path, out)
    with ZipFile(out) as archive:
        rows = archive.read("yt2zh/SOURCE_MANIFEST.sha256").decode().splitlines()
        assert count == len(rows) + 1 == len(archive.infolist())
        assert len(set(archive.namelist())) == count
        for line in rows:
            digest, name = line.split("  ", 1)
            assert hashlib.sha256(archive.read("yt2zh/" + name)).hexdigest() == digest
        assert set(PLACEHOLDERS).issubset({name.removeprefix("yt2zh/") for name in archive.namelist()})
        assert "yt2zh/.env.local" not in archive.namelist()
    with pytest.raises(FileExistsError):
        export(tmp_path, out)


def test_reject_private_paths_and_linked_inputs_before_publication(tmp_path):
    (tmp_path / "app").mkdir()
    private = tmp_path / ".env.local"
    private.write_text("synthetic fixture")
    for name in ("../outside.swift", "app/../outside.swift", "app/.env.local", "app/build/model.swift",
                 ".github/workflows/local-only.yml",
                 "app/model.safetensors", "app/yt2zh/Resources/python-runtime/fake.py"):
        with pytest.raises(ValueError):
            read_source(tmp_path, name)
    linked = tmp_path / "app/Linked.swift"
    linked.symlink_to(private)
    with pytest.raises(ValueError):
        read_source(tmp_path, "app/Linked.swift")
    hard = tmp_path / "app/Shared.swift"
    os.link(private, hard)
    with pytest.raises(ValueError):
        read_source(tmp_path, "app/Shared.swift")
