#!/usr/bin/env python3
"""Build the public source ZIP from reviewed paths without traversing the workspace."""
import argparse
import hashlib
import os
from pathlib import Path, PurePosixPath
import stat
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
FILE_LIST = "docs/public-source-files.txt"
ROOT_FILES = {".gitignore", "LICENSE", "README.md", "CONTRIBUTING.md", "THIRD_PARTY.md"}
EXTENSIONS = {".py", ".swift", ".sh", ".md", ".toml", ".yml", ".entitlements",
              ".json", ".txt", ".png", ".srt"}
PRIVATE_PARTS = {".git", "tests_evidence", "native_evidence", "validation-media", "output",
                 "build", "DerivedData", "TestBuild", "cache", "xcuserdata", "Resources"}
RUNTIMES = "app/yt2zh/Resources/"
PLACEHOLDERS = {
    RUNTIMES + name + "/README.txt": (
        f"Source checkout placeholder for {name}. Debug uses the development interpreter.\n"
        "Release requires the separately assembled and verified runtime.\n"
    ).encode() for name in ("python-runtime", "alignment-runtime")
}


def read_source(root: Path, name: str) -> bytes:
    p = PurePosixPath(name)
    if p.is_absolute() or p.as_posix() != name or ".." in p.parts or "\\" in name:
        raise ValueError(f"Invalid public source path: {name}")
    workflow = name in {".github/workflows/native-development.yml", ".github/workflows/first-install.yml"}
    if name not in ROOT_FILES and not workflow:
        if (not p.parts or p.parts[0] not in {"app", "pipeline", "docs", "tools", "runtime", "verifier"}
                or any(part.startswith(".") or part in PRIVATE_PARTS or part.endswith((".app", ".xcodeproj")) for part in p.parts)
                or (p.suffix not in EXTENSIONS and p.name != "LICENSE")):
            raise ValueError(f"Path outside public source scope: {name}")
    if name.endswith(".png") and not name.startswith("app/yt2zh/Assets.xcassets/AppIcon.appiconset/"):
        raise ValueError(f"Only approved App icons are shipped: {name}")
    if name.endswith(".srt") and name != "docs/examples/first-subtitles.srt":
        raise ValueError(f"Only the authored example subtitle is shipped: {name}")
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
    if p.suffix == ".png":
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError(f"Invalid icon: {name}")
    else:
        content = data.decode("utf-8")
        if "\x00" in content:
            raise ValueError(f"Unexpected binary data: {name}")
    return data


def export(root: Path, output: Path) -> int:
    root = root.resolve(strict=True)
    names = read_source(root, FILE_LIST).decode().splitlines()
    if (len(names) != len(set(names)) or set(names).intersection(PLACEHOLDERS)
            or not (ROOT_FILES | {FILE_LIST}) <= set(names)):
        raise ValueError("Duplicate paths or missing public entry files")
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
                executable = name.endswith(".sh")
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
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(f"{export(ROOT, args.output)} files written to {args.output}")
