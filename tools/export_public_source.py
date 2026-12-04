#!/usr/bin/env python3
"""Build the public source ZIP from reviewed paths without traversing the workspace."""
from __future__ import annotations

import argparse
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
FILE_LIST = "docs/public-source-files.txt"
ROOT_FILES = {".gitignore", "LICENSE", "README.md", "CONTRIBUTING.md", "THIRD_PARTY.md"}
PUBLIC_DOCS = {FILE_LIST, "docs/MLX_SERVE.md", "docs/PUBLIC_API.md", "docs/examples/first-subtitles.srt",
               "docs/examples/local-dual-service.json", "docs/examples/mixed-openai-translation.json",
               "docs/examples/siliconflow-reference.json"}
PUBLIC_MARKDOWN = {name for name in ROOT_FILES | PUBLIC_DOCS if name.endswith(".md")} | {
    "app/README.md", "pipeline/README.md", "runtime/licenses/deno-2.9.5/LICENSE.md"}
HOOK = "tools/git-hooks/pre-commit"
SECRET = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----|"
                    r"(?:gh[pousr]_|github_pat_|hf_|sk-|xox[baprs]-)[A-Za-z0-9_\-]{20,}|"
                    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|"
                    r"https?://(?P<userinfo>[^/\s:@]+:[^/\s@]+)@[A-Za-z0-9]")
HOME_PATH = re.compile(r"/(?:Users|home)/([A-Za-z0-9_.-]+)(?:/|(?=[\"'\s]|$))")
FIXTURE_ACCOUNTS = {"name", "private-name", "synthetic", "synthetic-private", "test", "yt2zh-fixture-"}
FIXTURE_USERINFO = {"u:p", "user:key", "user:pass", "user:secret", "user:fake-secret", "user:private-token"}
EXTENSIONS = {".py", ".swift", ".sh", ".md", ".toml", ".yml", ".entitlements",
              ".json", ".txt", ".png", ".srt"}
PRIVATE_PARTS = {".git", "tests_evidence", "native_evidence", "validation-media", "output",
                 "build", "DerivedData", "TestBuild", "cache", "xcuserdata", "Resources",
                 "research", "reports", "experiments", "logs"}
RUNTIMES = "app/yt2zh/Resources/"
PLACEHOLDERS = {
    RUNTIMES + name + "/README.txt": (
        f"Source checkout placeholder for {name}. Debug uses the development interpreter.\n"
        "Release requires the separately assembled and verified runtime.\n"
    ).encode() for name in ("python-runtime", "alignment-runtime")
}


def validate_name(name: str) -> None:
    p = PurePosixPath(name)
    if p.is_absolute() or p.as_posix() != name or ".." in p.parts or "\\" in name:
        raise ValueError(f"Invalid public source path: {name}")
    workflow = name in {".github/workflows/native-development.yml", ".github/workflows/first-install.yml"}
    if ((p.parts and p.parts[0] == "docs" and name not in PUBLIC_DOCS)
            or (p.suffix.lower() == ".md" and name not in PUBLIC_MARKDOWN)):
        raise ValueError(f"Document outside public distribution: {name}")
    if name not in ROOT_FILES and not workflow and name != HOOK:
        if (not p.parts or p.parts[0] not in {"app", "pipeline", "docs", "tools", "runtime", "verifier"}
                or any(part.startswith(".") or part in PRIVATE_PARTS or part.endswith((".app", ".xcodeproj")) for part in p.parts)
                or (p.suffix not in EXTENSIONS and p.name != "LICENSE")):
            raise ValueError(f"Path outside public source scope: {name}")
    if name.endswith(".png") and not name.startswith("app/yt2zh/Assets.xcassets/AppIcon.appiconset/"):
        raise ValueError(f"Only approved App icons are shipped: {name}")
    if name.endswith(".srt") and name != "docs/examples/first-subtitles.srt":
        raise ValueError(f"Only the authored example subtitle is shipped: {name}")


def validate_bytes(name: str, data: bytes) -> None:
    if name.endswith(".png"):
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError(f"Invalid icon: {name}")
        return
    content = data.decode("utf-8")
    fixture = name.startswith(("app/Tests/", "pipeline/tests/")) or name == "tools/service_state_checks.swift"
    if "\x00" in content:
        raise ValueError(f"Unexpected binary content in {name}")
    for match in SECRET.finditer(content):
        if not (fixture and match.group("userinfo") in FIXTURE_USERINFO):
            raise ValueError(f"Credential-like content in {name}")
    for match in HOME_PATH.finditer(content):
        if match[1] not in {"runner", "Shared"} and not (fixture and match[1] in FIXTURE_ACCOUNTS):
            raise ValueError(f"Personal home path in {name}")
    if name.endswith(".json"):
        def check_fields(fields):
            for key, value in fields:
                if (key.casefold() in {"api_key", "apikey", "access_token", "refresh_token", "client_secret",
                                       "password", "authorization", "private_key"}
                        and isinstance(value, str) and value.strip()):
                    raise ValueError(f"Credential field with a literal value in {name}")
            return dict(fields)
        json.loads(content, object_pairs_hook=check_fields)


def read_source(root: Path, name: str) -> bytes:
    validate_name(name)
    f = root / name
    if f.resolve(strict=True) != f:
        raise ValueError(f"Public input must be a small regular file without links: {name}")
    bound = 4 * 1024 * 1024
    with os.fdopen(os.open(f, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > bound:
            raise ValueError(f"Public input must be a small regular file without links: {name}")
        data = source.read(bound + 1)
        after = os.fstat(source.fileno())
        final = f.lstat()
        if (len(data) != before.st_size or before.st_ctime_ns != after.st_ctime_ns
                or not os.path.samestat(after, final) or f.resolve(strict=True) != f):
            raise ValueError(f"Input changed during public export: {name}")
    validate_bytes(name, data)
    return data


def allowed_names(data: bytes) -> set[str]:
    names = data.decode().splitlines()
    if (len(names) != len(set(names)) or set(names).intersection(PLACEHOLDERS)
            or not (ROOT_FILES | {FILE_LIST}) <= set(names)):
        raise ValueError("Duplicate paths or missing public entry files")
    for name in names:
        validate_name(name)
    return set(names)


def check_index(root: Path) -> int:
    """Validate the snapshot git will commit, including force-added or partially staged files."""
    def git(*args: str, data: bytes | None = None) -> bytes:
        return subprocess.run(["git", "-C", str(root), *args], input=data, stdout=subprocess.PIPE,
                              check=True).stdout

    index = {}
    for entry in git("ls-files", "--stage", "-z").split(b"\0"):
        if not entry:
            continue
        meta, raw_name = entry.split(b"\t", 1)
        mode, oid, stage = meta.decode("ascii").split()
        name = raw_name.decode("utf-8")
        if stage != "0" or mode not in {"100644", "100755"}:
            raise ValueError(f"Unsupported or conflicted index entry: {name}")
        index[name] = oid
    if FILE_LIST not in index:
        raise ValueError("Missing staged public file list")
    def read_blob(name: str) -> bytes:
        oid = index[name]
        if int(git("cat-file", "-s", oid)) > 4 * 1024 * 1024:
            raise ValueError(f"Oversized staged file: {name}")
        return git("cat-file", "blob", oid)

    approved = allowed_names(read_blob(FILE_LIST)) | set(PLACEHOLDERS) | {"SOURCE_MANIFEST.sha256"}
    if set(index) != approved:
        raise ValueError("Staged public tree differs from approved inventory: "
                         + ", ".join(sorted(set(index) ^ approved)))
    # Check sizes before requesting the bytes. A locally staged dump should
    # never be loaded into memory just to discover that it is oversized.
    objects = "".join(oid + "\n" for oid in index.values()).encode()
    sizes = git("cat-file", "--batch-check=%(objectsize)", data=objects).splitlines()
    if len(sizes) != len(index) or any(int(n) > 4 * 1024 * 1024 for n in sizes):
        raise ValueError("Oversized or incomplete public index")
    if sum(map(int, sizes)) > 100 * 1024 * 1024:
        raise ValueError("Oversized public index")
    stream = BytesIO(git("cat-file", "--batch", data=objects))
    for (name, oid), size in zip(index.items(), sizes):
        if stream.readline().split() != [oid.encode(), b"blob", size]:
            raise ValueError("Git object read failed")
        content = stream.read(int(size))
        if stream.read(1) != b"\n":
            raise ValueError("Truncated Git object")
        if name in PLACEHOLDERS and content != PLACEHOLDERS[name]:
            raise ValueError(f"Runtime placeholder changed: {name}")
        validate_bytes(name, content)
        if name == "SOURCE_MANIFEST.sha256":
            paths = []
            for line in content.decode().splitlines():
                row = re.fullmatch(r"[0-9a-f]{64}  (.+)", line)
                if not row:
                    raise ValueError("Unexpected text in staged source manifest")
                paths.append(row[1])
            if set(paths) != approved - {name} or len(paths) != len(set(paths)):
                raise ValueError("Staged source manifest differs from public inventory")
    return len(index)


def export(root: Path, output: Path) -> int:
    root = root.resolve(strict=True)
    names = allowed_names(read_source(root, FILE_LIST))
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    # Publish only a closed, complete ZIP. Hard-linking refuses a concurrent writer.
    with NamedTemporaryFile(dir=output.parent) as temporary:
        with ZipFile(temporary, "w") as archive:
            digests = []

            def add(name, data):
                info = ZipInfo("yt2zh/" + name, (1980, 1, 1, 0, 0, 0))
                info.create_system = 3
                executable = name.endswith(".sh") or name == HOOK
                info.external_attr = (stat.S_IFREG | (0o755 if executable else 0o644)) << 16
                archive.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=6)

            for name in sorted([*names, *PLACEHOLDERS]):
                data = PLACEHOLDERS[name] if name in PLACEHOLDERS else read_source(root, name)
                add(name, data)
                digests.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")
            add("SOURCE_MANIFEST.sha256", "".join(digests).encode())
        temporary.flush()
        os.fsync(temporary.fileno())
        os.link(temporary.name, output)
    return len(digests) + 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--check-index", action="store_true", help="Verify every staged Git blob before committing")
    args = parser.parse_args()
    if args.check_index:
        print(f"{check_index(ROOT)} staged public files checked")
    else:
        print(f"{export(ROOT, args.output)} files written to {args.output}")
