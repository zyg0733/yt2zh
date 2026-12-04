"""Public source exports must remain separate from local evidence and heavyweight assets."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from export_public_source import FILE_LIST, PLACEHOLDERS, ROOT_FILES, check_index, export, read_source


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
                 "docs/r7/internal.md", "docs/research/results.json", "tools/notes.md", "pipeline/reports/raw.json",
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
    config = tmp_path / "app/config.json"
    config.write_text('{"provider": {"api_key": "example confidential value"}}')
    with pytest.raises(ValueError, match="Credential field"):
        read_source(tmp_path, "app/config.json")
    config.write_text('{"provider":{"api_key_env":"MY_API_KEY"}}')
    assert read_source(tmp_path, "app/config.json") == config.read_bytes()


def test_staged_snapshot_checks_private_content_and_force_added_files(tmp_path):
    for name, data in {**dict.fromkeys(ROOT_FILES, b"sample\n"), **PLACEHOLDERS}.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (tmp_path / "docs").mkdir()
    (tmp_path / FILE_LIST).write_text("\n".join(sorted(ROOT_FILES | {FILE_LIST})) + "\n")
    archive = tmp_path.parent / (tmp_path.name + ".zip")
    export(tmp_path, archive)
    with ZipFile(archive) as bundle:
        (tmp_path / "SOURCE_MANIFEST.sha256").write_bytes(bundle.read("yt2zh/SOURCE_MANIFEST.sha256"))
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    git("init", "-q")
    git("add", ".")
    check_index(tmp_path)
    readme = tmp_path / "README.md"
    for forbidden in ("hf_" + "X" * 35, "/" + "Users/" + "example-customer" + "/private"):
        readme.write_text(forbidden)
        git("add", "README.md")
        readme.write_text("sanitized copy\n")
        with pytest.raises(ValueError) as error:
            check_index(tmp_path)
        assert forbidden not in str(error.value)
    git("add", "README.md")
    check_index(tmp_path)
    (tmp_path / "report.json").write_text("{}")
    git("add", "-f", "report.json")
    with pytest.raises(ValueError, match="inventory"):
        check_index(tmp_path)
