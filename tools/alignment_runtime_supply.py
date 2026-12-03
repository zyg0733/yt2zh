#!/usr/bin/env python3
"""Build an offline, independently sealed MLX alignment runtime.

Only explicit lock/fetch operations use the network.  No model files are
downloaded or included, and running the resulting interpreter never installs
packages.  The existing desktop runtime remains a separate supply profile.
"""
from __future__ import annotations

import argparse
from email.parser import BytesParser
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
import zipfile

# -I deliberately removes the script directory.  Import only our adjacent
# audited build tools, never a directory supplied through PYTHONPATH/cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import runtime_bundle
import runtime_supply as supply

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "alignment-runtime-manifest.json"
MAX_FILES = 100_000
MAX_MANIFEST = 16 * 1024 * 1024
PROFILE = "mlx-audio-alignment"
MODULES = ("yt2zh", "mlx_audio", "transformers", "numpy", "certifi")
UPSTREAM_LICENSE_MATERIALS = (
    ("sentencepiece", "0.2.2", "https://github.com/google/sentencepiece/blob/v0.2.2/LICENSE",
     "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"),
    ("tokenizers", "0.23.2", "https://github.com/huggingface/tokenizers/blob/v0.23.2/LICENSE",
     "c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4"),
)


def validate_spec(spec: dict) -> None:
    if not isinstance(spec, dict) or spec.get("schema") != 1 or spec.get("profile") != PROFILE:
        raise supply.SupplyError("unsupported alignment supply spec")
    target = spec.get("target", {})
    if target.get("platform") != "macosx_15_0_arm64" or target.get("implementation") != "cp" or target.get("python", "").split(".")[:2] != ["3", "13"]:
        raise supply.SupplyError("alignment runtime requires CPython 3.13 / macOS 15 arm64")
    if not isinstance(spec.get("packages"), dict) or not spec.get("roots"):
        raise supply.SupplyError("missing pinned alignment dependencies")
    for name, version in spec["packages"].items():
        if supply.canonicalize_name(name) != name or not supply.re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", version):
            raise supply.SupplyError("every dependency needs an exact stable version")
    sources = spec.get("sources", [])
    if len(sources) != 1:
        raise supply.SupplyError("alignment runtime has exactly one CPython source")
    source = sources[0]
    if source.get("id") != "cpython" or source.get("kind") != "github_release" or source.get("repository") != "astral-sh/python-build-standalone" or not supply.re.fullmatch(r"[0-9.]+", source.get("tag", "")) or source.get("format") != "tar.gz":
        raise supply.SupplyError("pinned standalone CPython release required")
    if "/" in source.get("asset", "") or supply.safe_member(source["asset"]) == Path("."):
        raise supply.SupplyError("invalid CPython asset")


def lock_supplies(spec: dict, transport, cpython_receipt: dict | None = None) -> dict:
    validate_spec(spec)
    if cpython_receipt is None:
        with tempfile.TemporaryDirectory() as scratch:
            cpython_receipt = supply.resolve_source(spec["sources"][0], transport, Path(scratch))
    lock = {"schema": 1, "spec": spec, "spec_sha256": hashlib.sha256(supply.canonical(spec)).hexdigest(),
            "artifacts": [cpython_receipt, *supply.resolve_wheels(spec, transport)],
            "scope": "build_inputs_NOT_model_or_license_acceptance"}
    validate_lock(lock)
    return lock


def validate_lock(lock: dict) -> None:
    if not isinstance(lock, dict) or lock.get("schema") != 1:
        raise supply.SupplyError("invalid alignment lock")
    spec = lock.get("spec")
    validate_spec(spec)
    if lock.get("spec_sha256") != hashlib.sha256(supply.canonical(spec)).hexdigest():
        raise supply.SupplyError("alignment spec digest mismatch")
    artifacts = lock.get("artifacts", [])
    if not isinstance(artifacts, list) or not 1 < len(artifacts) <= 200:
        raise supply.SupplyError("invalid alignment artifact count")
    ids, filenames = set(), set()
    for item in artifacts:
        if not isinstance(item, dict):
            raise supply.SupplyError("invalid alignment artifact")
        name = item["filename"]
        supply.safe_member(name)
        if "/" in name or name in filenames or item["id"] in ids:
            raise supply.SupplyError("duplicate alignment artifact identity")
        ids.add(item["id"])
        filenames.add(name)
        supply.safe_url(item["url"])
        if not supply.HEX64.fullmatch(item.get("sha256", "")) or type(item.get("size")) is not int or not 0 < item["size"] <= supply.MAX_DOWNLOAD:
            raise supply.SupplyError("missing alignment artifact hash or size")
        if item["kind"] == "wheel":
            n, version, _, tags = supply.parse_wheel_filename(name)
            if n != item["id"] or str(version) != item["version"] or spec["packages"].get(n) != item["version"] or not tags.intersection(supply.target_tags(spec["target"])):
                raise supply.SupplyError("alignment wheel does not match target")
        elif item["id"] != "cpython" or item["kind"] != "tar.gz":
            raise supply.SupplyError("unexpected alignment source artifact")
    if "cpython" not in ids:
        raise supply.SupplyError("missing standalone Python")
    source = spec["sources"][0]
    python = next(x for x in artifacts if x["id"] == "cpython")
    prefix = f"https://github.com/{source['repository']}/releases/download/{source['tag']}/"
    if python["filename"] != source["asset"] or not python["url"].startswith(prefix):
        raise supply.SupplyError("alignment Python release identity mismatch")
    wheels = {x["id"]: x for x in artifacts if x["kind"] == "wheel"}

    class Metadata:
        def metadata(self, url):
            name = urlsplit(url).path.split("/")[2]
            if name not in wheels:
                raise supply.SupplyError("dependency absent from alignment lock: " + name)
            item = wheels[name]
            return {"info": {"name": name, "version": item["version"], "requires_dist": item["requires_dist"]},
                    "urls": [{"packagetype": "bdist_wheel", "filename": item["filename"], "url": item["url"],
                              "size": item["size"], "digests": {"sha256": item["sha256"]}}]}
    if {x["id"] for x in supply.resolve_wheels(spec, Metadata())} != set(wheels):
        raise supply.SupplyError("extra or missing alignment wheel dependency")


def fetch_locked(lock: dict, cache: Path, transport) -> list[Path]:
    validate_lock(lock)
    cache.mkdir(parents=True, exist_ok=True)
    if cache.is_symlink():
        raise supply.SupplyError("alignment cache must not be symlink")
    paths = []
    for item in lock["artifacts"]:
        destination = cache / item["sha256"]
        if destination.exists() or destination.is_symlink():
            if destination.is_symlink() or not destination.is_file() or destination.stat().st_size != item["size"] or supply.sha256(destination) != item["sha256"]:
                raise supply.SupplyError("alignment cache hash mismatch: " + item["filename"])
        else:
            with tempfile.TemporaryDirectory(prefix=".alignment-fetch-", dir=cache) as scratch:
                temporary = Path(scratch) / "artifact"
                transport.download(item["url"], temporary)
                if temporary.stat().st_size != item["size"] or supply.sha256(temporary) != item["sha256"]:
                    raise supply.SupplyError("alignment download hash mismatch: " + item["filename"])
                os.replace(temporary, destination)
        paths.append(destination)
    return paths


def verify_wheel_metadata(path: Path, item: dict, target: dict) -> None:
    """Check the actual pinned wheel, not only PyPI's project metadata."""
    try:
        with zipfile.ZipFile(path) as archive:
            candidates = [x for x in archive.infolist() if x.filename.endswith(".dist-info/METADATA")]
            if len(candidates) != 1 or candidates[0].file_size > supply.MAX_METADATA:
                raise supply.SupplyError("missing/oversized wheel metadata")
            metadata = BytesParser().parsebytes(archive.read(candidates[0]))
    except zipfile.BadZipFile as error:
        raise supply.SupplyError("invalid alignment wheel archive") from error
    if supply.canonicalize_name(metadata.get("Name", "")) != item["id"] or metadata.get("Version") != item["version"]:
        raise supply.SupplyError("alignment wheel metadata identity mismatch")
    requires_python = metadata.get("Requires-Python")
    if requires_python and supply.Version(target["python"]) not in supply.SpecifierSet(requires_python):
        raise supply.SupplyError("alignment wheel requires incompatible Python")
    declared = {str(supply.Requirement(x)) for x in item["requires_dist"]}
    actual = {str(supply.Requirement(x)) for x in metadata.get_all("Requires-Dist", [])}
    if actual != declared:
        raise supply.SupplyError("actual alignment wheel dependency metadata differs from lock")


def inspect_tree(directory: Path) -> dict:
    if directory.is_symlink() or not directory.is_dir() or (directory / "pyvenv.cfg").exists():
        raise supply.SupplyError("alignment runtime must be standalone real directory")
    root = directory.resolve()
    entries = {}
    for parent, dirs, files in os.walk(root, followlinks=False):
        for name in dirs:
            if (Path(parent) / name).is_symlink():
                raise supply.SupplyError("alignment runtime directory link forbidden")
        for name in sorted(files):
            path = Path(parent) / name
            rel = path.relative_to(root).as_posix()
            if rel == MANIFEST:
                continue
            if any(c in rel for c in "\r\n") or name == "pyvenv.cfg":
                raise supply.SupplyError("invalid alignment runtime entry")
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                target = path.resolve()
                if not target.is_relative_to(root) or not target.is_file():
                    raise supply.SupplyError("external alignment runtime link")
                entries[rel] = {"kind": "symlink", "target": os.readlink(path), "sha256": supply.sha256(target)}
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                entries[rel] = {"kind": "file", "size": info.st_size, "sha256": supply.sha256(path), "executable": bool(info.st_mode & 0o111)}
            else:
                raise supply.SupplyError("nonregular or hardlinked alignment runtime file")
            if len(entries) > MAX_FILES:
                raise supply.SupplyError("too many alignment runtime entries")
    python = root / "bin/python3"
    if not python.is_file() or not python.resolve().is_relative_to(root) or not os.access(python, os.X_OK):
        raise supply.SupplyError("alignment Python executable missing")
    libraries = [p for p in (root / "lib").glob("python3.*") if (p / "os.py").is_file() and (p / "encodings/__init__.py").is_file()]
    if len(libraries) != 1 or libraries[0].name != "python3.13":
        raise supply.SupplyError("complete alignment Python 3.13 stdlib required")
    site = libraries[0] / "site-packages"
    for module in MODULES:
        if not (site / module / "__init__.py").is_file():
            raise supply.SupplyError("alignment package missing: " + module)
    # MLX intentionally uses a namespace package with no mlx/__init__.py.
    if not any((site / "mlx").glob("core*.so")):
        raise supply.SupplyError("alignment native mlx.core extension missing")
    if not (root / "THIRD_PARTY_NOTICES.txt").is_file() or not (root / "ssl/cert.pem").is_file():
        raise supply.SupplyError("alignment notices and CA store required")
    return {"schema": 1, "profile": PROFILE, "interpreter": "bin/python3", "files": entries}


def seal(directory: Path) -> dict:
    manifest = inspect_tree(directory)
    if len(supply.canonical(manifest)) > MAX_MANIFEST:
        raise supply.SupplyError("alignment manifest too large")
    supply.write_json(directory / MANIFEST, manifest)
    return manifest


def check(directory: Path, source: Path | None = None) -> dict:
    path = directory / MANIFEST
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_MANIFEST:
        raise supply.SupplyError("alignment manifest missing or unsafe")
    manifest = json.loads(path.read_text())
    sys.path.insert(0, str(ROOT / "pipeline"))
    from yt2zh.alignment_runtime_integrity import verify_alignment_runtime
    try:
        verify_alignment_runtime(directory.absolute() / "bin/python3", full=True, source_root=source)
    except (ValueError, OSError) as error:
        raise supply.SupplyError(str(error)) from error
    return manifest


def native_check(directory: Path) -> dict:
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise runtime_bundle.NativeUnavailable("alignment native gate requires macOS arm64")
    check(directory)
    root = directory.resolve()
    from macho_runtime import inspect_runtime
    images, _ = inspect_runtime(root)
    with tempfile.TemporaryDirectory(prefix="yt2zh-alignment-smoke-") as scratch:
        env = {"HOME": scratch, "TMPDIR": scratch, "PATH": "/usr/bin:/bin", "LC_ALL": "C",
               "SSL_CERT_FILE": str(root / "ssl/cert.pem"), "PYTHONDONTWRITEBYTECODE": "1",
               "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HOME": scratch,
               "XDG_CACHE_HOME": scratch, "NUMBA_CACHE_DIR": scratch, "TOKENIZERS_PARALLELISM": "false"}
        code = (
            "import json,sys,encodings,ssl,yt2zh,mlx_audio,mlx.core as mx,numpy,transformers,certifi;"
            "from mlx_audio.stt.utils import load_model;"
            "from mlx_audio.stt.models.qwen3_asr.qwen3_forced_aligner import ForcedAlignerModel;"
            "from mlx_audio.stt.models.qwen3_asr import qwen3_asr as native_asr;"
            "from mlx_audio.tts.models.qwen3_tts import qwen3_tts as native_tts;"
            "from mlx_audio.tts.models.qwen3_tts import speech_tokenizer as codec,speaker_encoder as speaker;"
            "from mlx_audio import audio_io;"
            "import mlx_lm;from mlx_lm.models import qwen3_5;"
            "from yt2zh import text_model,text_worker,text_response;"
            "from yt2zh import audio_model,audio_worker,managed_audio;"
            "mx.eval(mx.array([1,2])+1);"
            "assert ssl.create_default_context().cert_store_stats()['x509_ca']>0;"
            "print(json.dumps(dict(prefix=sys.prefix,base=sys.base_prefix,stdlib=encodings.__file__,"
            "package=yt2zh.__file__,mlx_audio=mlx_audio.__file__,transformers=transformers.__file__,"
            "native_asr=native_asr.__file__,native_tts=native_tts.__file__,codec=codec.__file__,speaker=speaker.__file__,"
            "mlx_lm=mlx_lm.__file__,qwen_text=qwen3_5.__file__,text_worker=text_worker.__file__,"
            "text_model=text_model.__file__,text_response=text_response.__file__,"
            "audio_io=audio_io.__file__,audio_model=audio_model.__file__,audio_worker=audio_worker.__file__,managed_audio=managed_audio.__file__)))"
        )
        result = subprocess.run([str(root / "bin/python3"), "-I", "-B", "-c", code], cwd=scratch,
                                env=env, text=True, capture_output=True, timeout=120)
        if result.returncode:
            raise supply.SupplyError("alignment native imports failed: " + result.stderr[-4000:])
        report = json.loads(result.stdout)
        expected = {"prefix", "base", "stdlib", "package", "mlx_audio", "transformers", "native_asr", "native_tts",
                    "mlx_lm", "qwen_text", "text_worker", "text_model", "text_response",
                    "codec", "speaker", "audio_io", "audio_model", "audio_worker", "managed_audio"}
        if not isinstance(report, dict) or set(report) != expected:
            raise supply.SupplyError("native audio import provenance is incomplete")
        if any(not isinstance(value, str) or not Path(value).resolve().is_relative_to(root) for value in report.values()):
            raise supply.SupplyError("alignment Python imports external environment")
    check(directory)
    return {"status": "PASS_NATIVE_SMOKE_ONLY", "macho_files": len(images), "models": "NOT_RUN", "cloud": "NOT_RUN_USER_CONFIRMATION_REQUIRED", "validated_imports": sorted(report)}


def source_inventory(source: Path) -> dict:
    return {p.relative_to(source).as_posix(): supply.sha256(p)
            for p in sorted(source.rglob("*.py")) if p.is_file()}


def _notice_directory(path: Path, *, required: bool = False) -> None:
    if path.is_symlink() or (path.exists() and not path.is_dir()) or (required and not path.is_dir()):
        raise supply.SupplyError("license material directory is missing or linked: " + str(path))


def _notice_regular_bytes(path: Path, parent: Path) -> bytes:
    raw = supply._notice_bytes(path, parent)
    if path.stat().st_nlink != 1:
        raise supply.SupplyError("license material must not be hardlinked: " + str(path))
    return raw


def install_upstream_license_materials(root: Path, lock: dict) -> list[str]:
    """Copy two previously retrieved texts into an owned build/stage, never fetch.

    All source and destination entries are checked before any writes. Existing
    complete, identical materials are left untouched so staging an already
    assembled runtime does not rewrite its original bytes or timestamps.
    """
    _notice_directory(root, required=True)
    _notice_directory(root / "licenses")
    plans = []
    lines = []
    for package, version, url, digest in UPSTREAM_LICENSE_MATERIALS:
        items = [item for item in lock["artifacts"] if item.get("id") == package]
        if not items:
            continue
        if (len(items) != 1 or items[0].get("kind") != "wheel" or items[0].get("version") != version
                or not isinstance(items[0].get("sha256"), str) or not supply.HEX64.fullmatch(items[0]["sha256"])):
            raise supply.SupplyError("no pinned upstream license material for wheel identity: " + package)
        component = package + "-" + version
        source = ROOT / "runtime/licenses" / component / "LICENSE"
        # _notice_bytes alone only rejects a linked leaf. Reject every owned
        # source directory too; resolving a linked parent is not validation.
        for directory in (ROOT, ROOT / "runtime", ROOT / "runtime/licenses", source.parent):
            _notice_directory(directory, required=True)
        raw = _notice_regular_bytes(source, ROOT / "runtime/licenses")
        if hashlib.sha256(raw).hexdigest() != digest:
            raise supply.SupplyError("upstream license material hash mismatch: " + package)
        receipt = {"schema": 1, "package": package, "version": version,
                   "source_url": url, "sha256": digest, "wheel_sha256": items[0]["sha256"],
                   "scope": "main_license_material_NOT_wheel_build_provenance_NOT_embedded_dependency_inventory_NOT_license_clearance"}
        receipt_raw = supply.canonical(receipt) + b"\n"
        destination = root / "licenses" / component
        _notice_directory(destination)
        exists = destination.exists()
        if exists:
            if {entry.name for entry in destination.iterdir()} != {"LICENSE", "source.json"}:
                raise supply.SupplyError("existing upstream license material is incomplete or unexpected: " + package)
            if (_notice_regular_bytes(destination / "LICENSE", root) != raw
                    or _notice_regular_bytes(destination / "source.json", root) != receipt_raw):
                raise supply.SupplyError("existing upstream license material or receipt mismatch: " + package)
        plans.append((component, raw, receipt_raw, exists))
        lines.append(f"{package} {version}: upstream main license material at licenses/{component}/LICENSE; "
                     "source URL, text hash and locked wheel hash at source.json; "
                     "NOT wheel build provenance, embedded dependency inventory or license clearance.")
    if any(not exists for _, _, _, exists in plans):
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        root_fd = os.open(root, directory_flags)
        try:
            try:
                os.mkdir("licenses", dir_fd=root_fd)
            except FileExistsError:
                pass
            licenses_fd = os.open("licenses", directory_flags, dir_fd=root_fd)
            try:
                for component, raw, receipt_raw, exists in plans:
                    if exists:
                        continue
                    # Never replace a destination that appeared after preflight.
                    os.mkdir(component, dir_fd=licenses_fd)
                    component_fd = os.open(component, directory_flags, dir_fd=licenses_fd)
                    try:
                        for name, data in (("LICENSE", raw), ("source.json", receipt_raw)):
                            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                         0o644, dir_fd=component_fd)
                            with os.fdopen(fd, "wb") as stream:
                                stream.write(data)
                    finally:
                        os.close(component_fd)
            finally:
                os.close(licenses_fd)
        finally:
            os.close(root_fd)
    return lines


def write_notices(root: Path, lock: dict) -> None:
    target = root / "THIRD_PARTY_NOTICES.txt"
    if target.is_symlink() or (target.exists() and (not target.is_file() or target.stat().st_nlink != 1)):
        raise supply.SupplyError("alignment notices must not overwrite a linked file")
    # Validate existing pip materials before publishing any new upstream texts.
    pip_lines = supply.pip_notice_lines(root / "lib/python3.13/site-packages")
    upstream_lines = install_upstream_license_materials(root, lock)
    notices = ["MLX audio/alignment runtime: generated dependency inventory, NOT license clearance.",
               "CPython/PBS license files remain in the distribution.",
               "Model weights are external and are not supplied by this runtime."]
    notices += [f"{x['id']}=={x['version']} {x.get('license_expression', 'SEE_DISTRIBUTION_NOTICES')}"
                for x in lock["artifacts"] if x["kind"] == "wheel"]
    # These are supplemental upstream texts, not files supplied by the wheel.
    notices += upstream_lines + pip_lines
    raw = ("\n".join(notices) + "\n").encode()
    if not target.exists() or target.read_bytes() != raw:
        target.write_bytes(raw)


def stage_runtime(runtime: Path, output: Path, source: Path, *, native: bool = True) -> dict:
    """Copy into a fresh staging tree; never mutate an executing runtime.

    Native imports are mandatory for the production CLI.  Unit tests can
    exercise inventory and rollback semantics without claiming native PASS.
    """
    runtime, output, source = runtime.absolute(), output.absolute(), source.absolute()
    check(runtime)
    if output.exists() or output.is_symlink() or not source.is_dir() or source.is_symlink():
        raise supply.SupplyError("alignment stage requires new output and real source directory")
    if output.resolve().is_relative_to(runtime.resolve()) or output.resolve().is_relative_to(source.resolve()):
        raise supply.SupplyError("alignment staging output must not be inside its input trees")
    before = source_inventory(source)
    if not before:
        raise supply.SupplyError("alignment source is empty")
    output.parent.mkdir(parents=True, exist_ok=True)
    with supply.build_workspace(output.parent) as work:
        assembled = work / "assembled"
        shutil.copytree(runtime, assembled, symlinks=True)
        package = assembled / "lib/python3.13/site-packages/yt2zh"
        old_package = work / "previous-source"
        os.rename(package, old_package)
        shutil.copytree(source, package, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        if source_inventory(source) != before or source_inventory(package) != before:
            raise supply.SupplyError("alignment source changed while staging")
        provenance = assembled / "build-provenance"
        write_notices(assembled, json.loads((provenance / "alignment.runtime.lock.json").read_text()))
        receipt = json.loads((provenance / "native-build.json").read_text()) if (provenance / "native-build.json").is_file() else {}
        if "relocated_native" in receipt:
            receipt["supply_relocated_native"] = receipt.pop("relocated_native")
        receipt.update(source_python_sha256=hashlib.sha256(supply.canonical(before)).hexdigest(), source_python_files=len(before))
        supply.write_json(provenance / "source-python.json", before)
        receipt["status"] = "STAGED_NATIVE_PENDING" if native else "STAGED_STRUCTURE_ONLY"
        receipt["native"] = {"status": "NOT_RUN"}
        supply.write_json(provenance / "native-build.json", receipt)
        seal(assembled)
        check(assembled, source)
        report = native_check(assembled) if native else {"status": "NOT_RUN"}
        if source_inventory(source) != before:
            raise supply.SupplyError("alignment source changed during native staging")
        receipt.update(status="STAGED_NATIVE_SMOKE" if native else "STAGED_STRUCTURE_ONLY", native=report)
        supply.write_json(provenance / "native-build.json", receipt)
        seal(assembled)
        check(assembled, source)
        os.rename(assembled, output)
    return {**receipt, "artifact": str(output)}


def build_runtime(lock: dict, cache: Path, output: Path, source: Path) -> dict:
    # Child processes run from the private build directory, so never pass
    # caller-relative paths to the interpreter or pip.
    cache, output, source = cache.absolute(), output.absolute(), source.absolute()
    validate_lock(lock)
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise runtime_bundle.NativeUnavailable("alignment assembly needs macOS arm64")
    if output.exists() or output.is_symlink() or not source.is_dir():
        raise supply.SupplyError("alignment output must be new and source package must exist")
    fetch_locked(lock, cache, supply.Transport(False))
    output.parent.mkdir(parents=True, exist_ok=True)
    artifacts = {x["id"]: x for x in lock["artifacts"]}
    with supply.build_workspace(output.parent) as work:
        root = work / "assembled"
        home = work / "home"
        home.mkdir()
        supply.extract_archive(cache / artifacts["cpython"]["sha256"], work / "python-source", "tar.gz")
        shutil.move(work / "python-source/python", root)
        site = root / "lib/python3.13/site-packages"
        python = root / "bin/python3"
        env = {"HOME": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin", "LC_ALL": "C"}

        def run(args, timeout=300):
            result = subprocess.run([str(x) for x in args], cwd=work, env=env, text=True, capture_output=True, timeout=timeout)
            if result.returncode:
                raise supply.SupplyError("alignment build command failed: " + str(args[0]) + "\n" + result.stderr[-4000:])
            return result.stdout

        if run([python, "-I", "-B", "-c", "import platform;print(platform.python_version())"]).strip() != lock["spec"]["target"]["python"]:
            raise supply.SupplyError("alignment interpreter version mismatch")
        wheels = work / "wheels"
        wheels.mkdir()
        for item in lock["artifacts"]:
            if item["kind"] == "wheel":
                verify_wheel_metadata(cache / item["sha256"], item, lock["spec"]["target"])
                shutil.copy2(cache / item["sha256"], wheels / item["filename"])
        requirements = work / "requirements.lock"
        requirements.write_text(supply.requirements_text(lock))
        run([python, "-I", "-B", "-m", "pip", "--isolated", "install", "--disable-pip-version-check", "--no-deps", "--no-index", "--no-compile", "--require-hashes", "--target", site, "--find-links", wheels, "-r", requirements])
        shutil.rmtree(site / "bin", ignore_errors=True)
        shutil.copytree(source, site / "yt2zh", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for path in list(root.rglob("__pycache__")):
            shutil.rmtree(path)
        for path in root.rglob("*.pyc"):
            path.unlink()
        (root / "ssl").mkdir(exist_ok=True)
        shutil.copy2(site / "certifi/cacert.pem", root / "ssl/cert.pem")
        provenance = root / "build-provenance"
        provenance.mkdir()
        supply.write_json(provenance / "alignment.runtime.lock.json", lock)
        (provenance / "requirements.lock").write_text(supply.requirements_text(lock))
        source_files = source_inventory(site / "yt2zh")
        supply.write_json(provenance / "source-python.json", source_files)
        write_notices(root, lock)
        from macho_runtime import normalize_dependencies
        normalize_dependencies(root, apply=True)
        seal(root)
        check(root, source)
        relocated = work / "对齐搬迁 with spaces"
        shutil.copytree(root, relocated, symlinks=True)
        relocated_report = native_check(relocated)
        report = native_check(root)
        receipt = {"status": "ASSEMBLED_NATIVE_SMOKE", "native": report, "relocated_native": relocated_report,
                   "lock_sha256": hashlib.sha256(supply.canonical(lock)).hexdigest(),
                   "source_python_sha256": hashlib.sha256(supply.canonical(source_files)).hexdigest(),
                   "source_python_files": len(source_files),
                   "models": "NOT_RUN", "signing": "NOT_RUN", "license_clearance": "NOT_RUN"}
        supply.write_json(provenance / "source-python.json", source_files)
        supply.write_json(provenance / "native-build.json", receipt)
        seal(root)
        check(root, source)
        os.rename(root, output)
    return {**receipt, "artifact": str(output)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    operations = parser.add_subparsers(dest="operation", required=True)
    p = operations.add_parser("lock")
    p.add_argument("--spec", type=Path, default=ROOT / "runtime/alignment.runtime.spec.json")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--allow-network", action="store_true")
    p.add_argument("--desktop-lock", type=Path, help="Reuse the existing validated CPython release receipt")
    for name in ("fetch", "build"):
        p = operations.add_parser(name)
        p.add_argument("--lock", type=Path, required=True)
        p.add_argument("--cache", type=Path, required=True)
        if name == "fetch":
            p.add_argument("--allow-network", action="store_true")
        else:
            p.add_argument("--output", type=Path, required=True)
            p.add_argument("--source", type=Path, default=ROOT / "pipeline/yt2zh")
    p = operations.add_parser("check")
    p.add_argument("directory", type=Path)
    p.add_argument("--native", action="store_true")
    p.add_argument("--source", type=Path)
    p = operations.add_parser("seal")
    p.add_argument("directory", type=Path)
    p.add_argument("--native", action="store_true")
    p.add_argument("--source", type=Path)
    p = operations.add_parser("stage")
    p.add_argument("--runtime", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--source", type=Path, default=ROOT / "pipeline/yt2zh")
    args = parser.parse_args(argv)
    try:
        if args.operation == "lock":
            receipt = None
            if args.desktop_lock:
                desktop = json.loads(args.desktop_lock.read_text())
                supply.validate_lock(desktop)
                receipt = next(x for x in desktop["artifacts"] if x["id"] == "cpython")
            result = lock_supplies(json.loads(args.spec.read_text()), supply.Transport(args.allow_network), receipt)
            supply.write_json(args.output, result)
            print(json.dumps({"status": "LOCK_WRITTEN", "artifacts": len(result["artifacts"])}))
        elif args.operation == "fetch":
            result = fetch_locked(json.loads(args.lock.read_text()), args.cache, supply.Transport(args.allow_network))
            print(json.dumps({"status": "CACHE_VERIFIED", "artifacts": len(result)}))
        elif args.operation == "build":
            print(json.dumps(build_runtime(json.loads(args.lock.read_text()), args.cache, args.output, args.source)))
        elif args.operation == "stage":
            print(json.dumps(stage_runtime(args.runtime, args.output, args.source)))
        else:
            if args.operation == "seal":
                seal(args.directory)
            manifest = check(args.directory, args.source)
            report = native_check(args.directory) if args.native else {"status": "PASS_STRUCTURE_ONLY", "native": "NOT_RUN"}
            print(json.dumps({**report, "files": len(manifest["files"])}))
        return 0
    except runtime_bundle.NativeUnavailable as error:
        print(json.dumps({"status": "NOT_RUN", "reason": str(error)}))
        return 2
    except (supply.SupplyError, runtime_bundle.BundleError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(json.dumps({"status": "FAIL", "reason": str(error)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
