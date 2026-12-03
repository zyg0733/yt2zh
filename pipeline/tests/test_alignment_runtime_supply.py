"""Offline supply-boundary tests; synthetic binaries do not certify Metal."""
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import alignment_runtime_supply as alignment
import runtime_supply as supply


def spec_fixture():
    desktop = json.loads((ROOT / "runtime/runtime.spec.json").read_text())
    return {"schema": 1, "profile": alignment.PROFILE, "target": desktop["target"],
            "sources": desktop["sources"][:1], "roots": ["parent[alignment]"],
            "packages": {"parent": "1.0.0", "child": "2.0.0"}}


class Transport:
    def __init__(self):
        self.downloads = []
        self.bodies = {"parent": b"parent", "child": b"child", "cpython": b"standalone"}

    def metadata(self, url):
        name = url.split("/")[4]
        version = "1.0.0" if name == "parent" else "2.0.0"
        body = self.bodies[name]
        return {"info": {"name": name, "version": version,
                         "requires_dist": ['child>=2; extra == "alignment"', 'windows-only; sys_platform == "win32"'] if name == "parent" else []},
                "urls": [{"packagetype": "bdist_wheel", "filename": f"{name}-{version}-py3-none-any.whl",
                          "url": f"https://files.pythonhosted.org/{name}", "size": len(body),
                          "digests": {"sha256": hashlib.sha256(body).hexdigest()}}]}

    def download(self, url, destination):
        self.downloads.append(url)
        name = url.rsplit("/", 1)[-1]
        destination.write_bytes(self.bodies["cpython" if name.endswith(".tar.gz") else name])


@pytest.fixture
def locked():
    spec = spec_fixture()
    transport = Transport()
    source = spec["sources"][0]
    receipt = {"id": "cpython", "kind": "tar.gz", "filename": source["asset"],
               "url": f"https://github.com/{source['repository']}/releases/download/{source['tag']}/{source['asset']}",
               "sha256": hashlib.sha256(transport.bodies["cpython"]).hexdigest(), "size": len(transport.bodies["cpython"])}
    return alignment.lock_supplies(spec, transport, receipt), transport


def test_alignment_profile_uses_real_transitive_extras_without_desktop_tools(locked):
    lock, transport = locked
    alignment.validate_lock(lock)
    assert {x["id"] for x in lock["artifacts"]} == {"cpython", "parent", "child"}
    assert transport.downloads == []


@pytest.mark.parametrize("mutation", ["missing_child", "extra", "wrong_target", "source_url", "missing_hash", "unsafe_url"])
def test_lock_fails_closed_before_executing_supply(locked, mutation):
    lock, _ = locked
    if mutation == "missing_child":
        lock["artifacts"] = [x for x in lock["artifacts"] if x["id"] != "child"]
    elif mutation == "extra":
        extra = deepcopy(lock["artifacts"][-1])
        extra.update(id="extra", filename="extra-2.0.0-py3-none-any.whl")
        lock["spec"]["packages"]["extra"] = "2.0.0"
        lock["spec_sha256"] = hashlib.sha256(supply.canonical(lock["spec"])).hexdigest()
        lock["artifacts"].append(extra)
    elif mutation == "wrong_target":
        lock["artifacts"][-1]["filename"] = "child-2.0.0-cp311-cp311-macosx_15_0_arm64.whl"
    elif mutation == "source_url":
        lock["artifacts"][0]["url"] = lock["artifacts"][0]["url"].replace("/20260807/", "/latest/")
    elif mutation == "missing_hash":
        lock["artifacts"][-1]["sha256"] = ""
    else:
        lock["artifacts"][-1]["url"] = "http://files.pythonhosted.org/child"
    with pytest.raises(supply.SupplyError):
        alignment.validate_lock(lock)


def test_cache_reuse_is_offline_and_corruption_does_not_trigger_download(locked, tmp_path):
    lock, transport = locked
    first = alignment.fetch_locked(lock, tmp_path, transport)
    assert len(transport.downloads) == 3
    transport.downloads.clear()
    assert alignment.fetch_locked(lock, tmp_path, supply.Transport(False)) == first
    first[0].write_bytes(b"changed")
    with pytest.raises(supply.SupplyError, match="hash mismatch"):
        alignment.fetch_locked(lock, tmp_path, transport)
    assert transport.downloads == []


def make_tree(root):
    python = root / "bin/python3"
    python.parent.mkdir(parents=True)
    python.write_text("synthetic executable")
    python.chmod(0o755)
    library = root / "lib/python3.13"
    (library / "encodings").mkdir(parents=True)
    (library / "os.py").write_text("")
    (library / "encodings/__init__.py").write_text("")
    site = library / "site-packages"
    for module in alignment.MODULES:
        (site / module).mkdir(parents=True)
        (site / module / "__init__.py").write_text("")
    (site / "mlx").mkdir()
    (site / "mlx/core.cpython-313-darwin.so").write_bytes(b"synthetic extension")
    (site / "yt2zh/alignment_worker.py").write_text("worker = True\n")
    pip_info = site / "pip-26.2.1.dist-info"
    (pip_info / "licenses").mkdir(parents=True)
    (pip_info / "METADATA").write_text("Name: pip\nVersion: 26.2.1\nLicense-File: LICENSE.txt\n")
    (pip_info / "licenses/LICENSE.txt").write_text("Synthetic pip license")
    vendor = site / "pip/_vendor"
    (vendor / "certifi").mkdir(parents=True)
    (vendor / "vendor.txt").write_text("certifi==2026.6.17\n")
    (vendor / "certifi/LICENSE").write_text("Synthetic certifi license")
    (root / "THIRD_PARTY_NOTICES.txt").write_text("synthetic fixture")
    (root / "ssl").mkdir()
    (root / "ssl/cert.pem").write_text("synthetic certificate")
    (root / "build-provenance").mkdir()
    (root / "build-provenance/source-python.json").write_text(json.dumps(alignment.source_inventory(site / "yt2zh")))
    (root / "build-provenance/alignment.runtime.lock.json").write_text(json.dumps({"artifacts": []}))
    return library


def test_sealed_inventory_detects_mutated_package_before_runtime_execution(tmp_path):
    root = tmp_path / "alignment runtime"
    library = make_tree(root)
    alignment.seal(root)
    alignment.check(root)
    (library / "site-packages/mlx_audio/__init__.py").write_text("changed")
    with pytest.raises(supply.SupplyError, match="mismatch"):
        alignment.check(root)


@pytest.mark.parametrize("kind", ["external_link", "directory_link", "hardlink", "venv"])
def test_alignment_runtime_rejects_external_or_shared_mutable_inputs(tmp_path, kind):
    root = tmp_path / "runtime"
    make_tree(root)
    other = tmp_path / "external"
    other.write_text("outside")
    if kind == "external_link":
        (root / "external").symlink_to(other)
    elif kind == "directory_link":
        (root / "external").symlink_to(tmp_path, target_is_directory=True)
    elif kind == "hardlink":
        os.link(other, root / "external")
    else:
        (root / "pyvenv.cfg").write_text("home = /external")
    with pytest.raises(supply.SupplyError):
        alignment.seal(root)


def test_runtime_relocation_preserves_inventory_and_does_not_require_models(tmp_path):
    import shutil
    root = tmp_path / "runtime"
    make_tree(root)
    alignment.seal(root)
    relocated = tmp_path / "搬迁 with spaces"
    shutil.copytree(root, relocated, symlinks=True)
    assert alignment.check(relocated) == alignment.check(root)


def test_native_gate_does_not_claim_synthetic_runtime_pass(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    make_tree(root)
    alignment.seal(root)
    monkeypatch.setattr(alignment.platform, "system", lambda: "Linux")
    with pytest.raises(alignment.runtime_bundle.NativeUnavailable):
        alignment.native_check(root)


@pytest.mark.parametrize("change", ["dependency", "python", "identity"])
def test_real_wheel_metadata_cannot_silently_diverge_from_supply_lock(tmp_path, change):
    path = tmp_path / "wheel"
    fields = ["Name: parent", "Version: 1.0.0", "Requires-Python: >=3.11", "Requires-Dist: child>=2"]
    if change == "dependency":
        fields.append("Requires-Dist: unpinned>=1")
    elif change == "python":
        fields[2] = "Requires-Python: >=3.14"
    else:
        fields[0] = "Name: unexpected"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("parent-1.0.0.dist-info/METADATA", "\n".join(fields) + "\n")
    with pytest.raises(supply.SupplyError):
        alignment.verify_wheel_metadata(path, {"id": "parent", "version": "1.0.0", "requires_dist": ["child>=2"]}, {"python": "3.13.15"})


def test_staging_refreshes_only_new_tree_and_records_exact_source(tmp_path):
    runtime = tmp_path / "runtime"
    make_tree(runtime)
    alignment.seal(runtime)
    original = alignment.check(runtime)
    source = tmp_path / "source"
    source.mkdir()
    (source / "__init__.py").write_text("updated = True\n")
    (source / "alignment_worker.py").write_text("worker = True\n")
    output = tmp_path / "App Resources/alignment-runtime"
    result = alignment.stage_runtime(runtime, output, source, native=False)
    assert result["status"] == "STAGED_STRUCTURE_ONLY"
    alignment.check(output, source)
    assert alignment.check(runtime) == original
    assert (runtime / "THIRD_PARTY_NOTICES.txt").read_text() == "synthetic fixture"
    assert "certifi==2026.6.17" in (output / "THIRD_PARTY_NOTICES.txt").read_text()
    assert "pip==26.2.1" in (output / "THIRD_PARTY_NOTICES.txt").read_text()
    assert result["source_python_files"] == 2
    assert result["native"]["status"] == "NOT_RUN"
    with pytest.raises(supply.SupplyError, match="new output"):
        alignment.stage_runtime(runtime, output, source, native=False)


def test_staging_failure_retains_original_and_does_not_publish_partial_tree(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    make_tree(runtime)
    alignment.seal(runtime)
    original = alignment.check(runtime)
    source = tmp_path / "source"
    source.mkdir()
    (source / "__init__.py").write_text("source = True\n")
    (source / "alignment_worker.py").write_text("worker = True\n")
    output = tmp_path / "staged"
    monkeypatch.setattr(alignment, "native_check", lambda p: (_ for _ in ()).throw(supply.SupplyError("native failed")))
    with pytest.raises(supply.SupplyError, match="native failed"):
        alignment.stage_runtime(runtime, output, source)
    assert not output.exists()
    assert alignment.check(runtime) == original
    assert list(tmp_path.glob(".failed-runtime-*"))


@pytest.mark.parametrize("nested_input", ["runtime", "source"])
def test_staging_rejects_recursive_destination_before_copy(tmp_path, nested_input):
    runtime = tmp_path / "runtime"
    make_tree(runtime)
    alignment.seal(runtime)
    source = tmp_path / "source"
    source.mkdir()
    (source / "__init__.py").write_text("source = True\n")
    with pytest.raises(supply.SupplyError, match="inside its input"):
        alignment.stage_runtime(runtime, (runtime if nested_input == "runtime" else source) / "nested", source, native=False)


def upstream_material_lock():
    lock = json.loads((ROOT / "runtime/alignment.runtime.lock.json").read_text())
    return {"artifacts": [item for item in lock["artifacts"]
                          if item["id"] in {"sentencepiece", "tokenizers"}]}


def tree_bytes_and_stat(root):
    result = {}
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        identity = (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
                    info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        value = os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
        result[path.relative_to(root).as_posix()] = (identity, value)
    return result


def test_alignment_notices_package_pinned_upstream_materials_without_clearance(tmp_path):
    runtime = tmp_path / "runtime"
    make_tree(runtime)
    lock = upstream_material_lock()
    alignment.write_notices(runtime, lock)
    text = (runtime / "THIRD_PARTY_NOTICES.txt").read_text()
    assert "MATERIAL_REVIEW_REQUIRED:" not in text
    assert "pip==26.2.1" in text and "certifi==2026.6.17" in text
    assert "NOT license clearance" in text
    for package, version, url, digest in alignment.UPSTREAM_LICENSE_MATERIALS:
        folder = runtime / "licenses" / (package + "-" + version)
        source = ROOT / "runtime/licenses" / folder.name / "LICENSE"
        assert (folder / "LICENSE").read_bytes() == source.read_bytes()
        assert hashlib.sha256((folder / "LICENSE").read_bytes()).hexdigest() == digest
        receipt = json.loads((folder / "source.json").read_text())
        assert receipt["package"] == package and receipt["version"] == version
        assert receipt["source_url"] == url and receipt["sha256"] == digest
        assert receipt["wheel_sha256"] == next(item["sha256"] for item in lock["artifacts"] if item["id"] == package)
        assert "NOT_wheel_build_provenance" in receipt["scope"] and "NOT_license_clearance" in receipt["scope"]
        assert "licenses/" + folder.name + "/LICENSE" in text


def test_pinned_upstream_materials_are_idempotent_and_survive_source_staging(tmp_path):
    runtime = tmp_path / "runtime"
    make_tree(runtime)
    lock = upstream_material_lock()
    (runtime / "build-provenance/alignment.runtime.lock.json").write_text(json.dumps(lock))
    alignment.write_notices(runtime, lock)
    before = tree_bytes_and_stat(runtime)
    alignment.write_notices(runtime, lock)
    assert tree_bytes_and_stat(runtime) == before
    alignment.seal(runtime)
    original = alignment.check(runtime)
    before = tree_bytes_and_stat(runtime)
    source = tmp_path / "source"
    source.mkdir()
    (source / "__init__.py").write_text("updated = True\n")
    (source / "alignment_worker.py").write_text("worker = True\n")
    output = tmp_path / "staged"
    result = alignment.stage_runtime(runtime, output, source, native=False)
    assert result["status"] == "STAGED_STRUCTURE_ONLY" and result["native"]["status"] == "NOT_RUN"
    alignment.check(output, source)
    assert alignment.check(runtime) == original and tree_bytes_and_stat(runtime) == before
    for package, version, _, _ in alignment.UPSTREAM_LICENSE_MATERIALS:
        for name in ("LICENSE", "source.json"):
            relative = Path("licenses") / (package + "-" + version) / name
            assert (output / relative).read_bytes() == (runtime / relative).read_bytes()


@pytest.mark.parametrize("defect", ["version", "wheel_hash"])
def test_upstream_material_identity_mismatch_fails_before_any_write(tmp_path, defect):
    runtime = tmp_path / "runtime"
    make_tree(runtime)
    lock = upstream_material_lock()
    item = next(item for item in lock["artifacts"] if item["id"] == "tokenizers")
    item["version" if defect == "version" else "sha256"] = "999.0.0" if defect == "version" else "not-a-wheel-hash"
    before = tree_bytes_and_stat(runtime)
    with pytest.raises(supply.SupplyError, match="wheel identity"):
        alignment.write_notices(runtime, lock)
    assert tree_bytes_and_stat(runtime) == before


@pytest.mark.parametrize("linked", ["file", "component", "licenses", "runtime"])
def test_upstream_material_source_links_are_rejected_without_writes(tmp_path, monkeypatch, linked):
    repository = tmp_path / "repository"
    shutil.copytree(ROOT / "runtime/licenses", repository / "runtime/licenses")
    source = repository / "runtime/licenses/sentencepiece-0.2.2/LICENSE"
    path = {"file": source, "component": source.parent,
            "licenses": source.parent.parent, "runtime": repository / "runtime"}[linked]
    external = tmp_path / "external-material"
    path.rename(external)
    path.symlink_to(external, target_is_directory=linked != "file")
    runtime = tmp_path / "runtime"
    make_tree(runtime)
    before = tree_bytes_and_stat(runtime)
    monkeypatch.setattr(alignment, "ROOT", repository)
    with pytest.raises(supply.SupplyError, match="license material"):
        alignment.write_notices(runtime, upstream_material_lock())
    assert tree_bytes_and_stat(runtime) == before


@pytest.mark.parametrize("linked", ["licenses", "component", "LICENSE", "source.json", "hardlink"])
def test_upstream_material_target_links_are_rejected_without_writes(tmp_path, linked):
    runtime = tmp_path / "runtime"
    make_tree(runtime)
    lock = upstream_material_lock()
    component = runtime / "licenses/sentencepiece-0.2.2"
    external = tmp_path / "external"
    if linked in {"licenses", "component"}:
        external.mkdir()
        if linked == "component":
            component.parent.mkdir()
        path = component.parent if linked == "licenses" else component
        path.symlink_to(external, target_is_directory=True)
    else:
        alignment.write_notices(runtime, lock)
        path = component / ("LICENSE" if linked == "hardlink" else linked)
        external.write_bytes(path.read_bytes())
        path.unlink()
        if linked == "hardlink":
            os.link(external, path)
        else:
            path.symlink_to(external)
    before = tree_bytes_and_stat(runtime)
    original = external.read_bytes() if external.is_file() else list(external.iterdir())
    with pytest.raises(supply.SupplyError, match="license material"):
        alignment.write_notices(runtime, lock)
    assert tree_bytes_and_stat(runtime) == before
    assert (external.read_bytes() if external.is_file() else list(external.iterdir())) == original


@pytest.mark.parametrize("defect", ["license", "receipt", "partial"])
def test_existing_upstream_material_mismatch_is_preserved_and_rejected(tmp_path, defect):
    runtime = tmp_path / "runtime"
    make_tree(runtime)
    lock = upstream_material_lock()
    alignment.write_notices(runtime, lock)
    # The first component would need publishing. A bad second destination must
    # be rejected before the first missing component can be created.
    first = runtime / "licenses/sentencepiece-0.2.2"
    shutil.rmtree(first)
    component = runtime / "licenses/tokenizers-0.23.2"
    if defect == "partial":
        (component / "source.json").unlink()
    else:
        (component / ("LICENSE" if defect == "license" else "source.json")).write_bytes(b"changed material")
    before = tree_bytes_and_stat(runtime)
    with pytest.raises(supply.SupplyError, match="upstream license material"):
        alignment.write_notices(runtime, lock)
    assert tree_bytes_and_stat(runtime) == before and not first.exists()


def test_all_upstream_materials_are_validated_before_first_material_is_published(tmp_path, monkeypatch):
    repository = tmp_path / "repository"
    shutil.copytree(ROOT / "runtime/licenses", repository / "runtime/licenses")
    (repository / "runtime/licenses/tokenizers-0.23.2/LICENSE").write_bytes(b"bad second material")
    runtime = tmp_path / "runtime"
    make_tree(runtime)
    before = tree_bytes_and_stat(runtime)
    monkeypatch.setattr(alignment, "ROOT", repository)
    with pytest.raises(supply.SupplyError, match="hash mismatch"):
        alignment.write_notices(runtime, upstream_material_lock())
    assert tree_bytes_and_stat(runtime) == before and not (runtime / "licenses").exists()


def test_staging_missing_pip_license_preserves_original_and_rejects_output(tmp_path):
    runtime = tmp_path / "runtime"
    library = make_tree(runtime)
    (library / "site-packages/pip-26.2.1.dist-info/licenses/LICENSE.txt").unlink()
    alignment.seal(runtime)
    original = alignment.check(runtime)
    source = tmp_path / "source"
    source.mkdir()
    (source / "__init__.py").write_text("updated = True\n")
    (source / "alignment_worker.py").write_text("worker = True\n")
    with pytest.raises(supply.SupplyError, match="license material missing"):
        alignment.stage_runtime(runtime, tmp_path / "staged", source, native=False)
    assert not (tmp_path / "staged").exists()
    assert alignment.check(runtime) == original
    assert list(tmp_path.glob(".failed-runtime-*"))


def test_alignment_notices_never_overwrite_linked_license(tmp_path):
    runtime = tmp_path / "runtime"
    library = make_tree(runtime)
    material = library / "site-packages/pip-26.2.1.dist-info/licenses/LICENSE.txt"
    original = material.read_bytes()
    notice = runtime / "THIRD_PARTY_NOTICES.txt"
    notice.unlink(); notice.symlink_to(material)
    with pytest.raises(supply.SupplyError, match="linked file"):
        alignment.write_notices(runtime, {"artifacts": []})
    assert material.read_bytes() == original
