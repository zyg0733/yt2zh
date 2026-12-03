"""Pure metadata views of synthetic media; no decoder, network or playback."""
import hashlib
import json
import os
from pathlib import Path

import pytest

from yt2zh.errors import StageError
from yt2zh.source_store import FetchedSource, SourceStore, source_overview


def prepared(tmp_path):
    store = SourceStore(tmp_path / "sources")
    def fetch(folder, *_):
        path = folder / "media.mp4"
        path.write_bytes(b"synthetic whole source")
        return FetchedSource(path, {"title": "Source title"}, "synthetic")
    def validate(*_):
        return {"duration_seconds": 2.0, "has_audio": True, "has_video": True, "height": 720,
                "audio_language": "en", "decode_validation": {"version": 1}}
    asset = store.acquire("https://www.youtube.com/watch?v=mockSrc0--A", fetcher=fetch, validator=validate)
    return store, asset


def tree(root):
    return {str(p.relative_to(root)): (p.lstat().st_ino, p.lstat().st_size, p.lstat().st_mtime_ns,
            p.lstat().st_ctime_ns, hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
            for p in [root, *sorted(root.rglob("*"))]}


def update_index(store, mutate):
    with store._metadata_lock():
        index = store._read_index()
        mutate(index)
        store._commit(index)


def test_missing_overview_root_is_empty_without_initialization(tmp_path, monkeypatch):
    root = tmp_path / "missing" / "sources"
    monkeypatch.setattr(SourceStore, "__init__", lambda *a, **k: pytest.fail("query initialized store"))
    value = source_overview(root)
    assert value == {"schema_version": 1, "root": str(root), "available": False, "generation": None,
                     "size_kind": "logical_bytes", "total_bytes": 0, "reclaimable_bytes": 0,
                     "physical_reclaimable_bytes": None, "assets": []}
    assert not root.parent.exists()


def test_existing_overview_is_zero_write_even_without_metadata_lock_file(tmp_path, monkeypatch):
    store, asset = prepared(tmp_path)
    for path in (store.root / "locks").iterdir():
        path.unlink()
    before = tree(store.root)
    monkeypatch.setattr(SourceStore, "_metadata_lock", lambda *a, **k: pytest.fail("query took writer lock"))
    monkeypatch.setattr(SourceStore, "_hash_file", lambda *a, **k: pytest.fail("overview rehashed media"))
    value = source_overview(store.root)
    assert value["available"] and value["total_bytes"] == asset.size_bytes
    assert value["reclaimable_bytes"] == asset.size_bytes and value["physical_reclaimable_bytes"] is None
    assert value["assets"] == [{"content_hash": asset.content_hash, "title": "Source title",
        "source_url": "https://www.youtube.com/watch?v=mockSrc0--A", "size_bytes": asset.size_bytes,
        "pinned": False, "reference_count": 0, "lease_count": 0, "complete": True,
        "protection_reasons": [], "reclaimable_bytes": asset.size_bytes, "integrity": "not_verified"}]
    assert tree(store.root) == before


def test_overview_preserves_all_pin_reference_unknown_lease_and_download_protection(tmp_path):
    store, asset = prepared(tmp_path)
    store.pin(asset.content_hash)
    def protect(index):
        entry = index["assets"][asset.content_hash]
        entry["references"]["old-task"] = {"owner_path": "/missing/task"}
        entry["leases"]["unknown-owner"] = {"pid": -1}
        index["downloads"]["stale-download"] = {"previous_content_hash": asset.content_hash}
    update_index(store, protect)
    before = tree(store.root)
    value = source_overview(store.root)
    row = value["assets"][0]
    assert row["protection_reasons"] == ["pinned", "referenced", "leased", "download_in_progress_or_owner_unknown"]
    assert row["reference_count"] == row["lease_count"] == 1 and row["pinned"]
    assert value["reclaimable_bytes"] == row["reclaimable_bytes"] == 0
    assert tree(store.root) == before  # no PID probing, pruning or release


@pytest.mark.parametrize("download", [{"previous_content_hash": []}, {}, {"previous_content_hash": "bad-sha"}])
def test_unknown_download_shape_protects_all_assets_without_type_error(tmp_path, download):
    store, _ = prepared(tmp_path)
    update_index(store, lambda index: index["downloads"].update(unknown=download))
    before = tree(store.root)
    value = source_overview(store.root)
    assert value["reclaimable_bytes"] == 0
    assert value["assets"][0]["protection_reasons"] == ["download_in_progress_or_owner_unknown"]
    assert tree(store.root) == before


@pytest.mark.parametrize("field", ["generation", "asset_size", "total_size"])
def test_overview_refuses_cross_language_integer_overflow(tmp_path, field):
    store, asset = prepared(tmp_path)
    def corrupt(index):
        if field == "generation": index["generation"] = 2**63
        elif field == "asset_size": index["assets"][asset.content_hash]["size_bytes"] = 2**63
        else:
            index["assets"][asset.content_hash]["size_bytes"] = 2**63 - 1
            index["assets"]["f" * 64] = dict(index["assets"][asset.content_hash])
    # Direct corruption: production commit increments generation and obscures
    # the precise out-of-range fixture being checked.
    index = store._read_index(); corrupt(index)
    (store.root / "index.json").write_text(json.dumps(index))
    with pytest.raises(StageError) as error:
        source_overview(store.root)
    assert error.value.code == "SOURCE_OVERVIEW_LIMIT"


def test_overview_omits_control_metadata_without_rejecting_valid_asset(tmp_path):
    import yt2zh.source_store as module
    store, asset = prepared(tmp_path)
    path = asset.path.parent / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["metadata"]["title"] = "unsafe\x7ftitle"
    manifest["canonical_url"] = "https://example.test/\u200econtrol"
    path.write_text(json.dumps(manifest))
    update_index(store, lambda index: index["assets"][asset.content_hash].update(
        manifest_hash=hashlib.sha256(module._json(manifest)).hexdigest()))
    value = source_overview(store.root)
    assert value["assets"][0]["title"] is value["assets"][0]["source_url"] is None
    assert value["assets"][0]["complete"]


@pytest.mark.parametrize("damage", ["missing", "truncated", "hardlink", "symlink", "manifest", "fifo", "unknown_file"])
def test_overview_never_counts_unknown_or_damaged_asset_as_reclaimable(tmp_path, damage):
    store, asset = prepared(tmp_path)
    if damage == "missing": asset.path.unlink()
    elif damage == "truncated": asset.path.write_bytes(b"short")
    elif damage == "hardlink": os.link(asset.path, tmp_path / "outside")
    elif damage == "symlink":
        outside = tmp_path / "outside"
        outside.write_bytes(asset.path.read_bytes())
        asset.path.unlink(); asset.path.symlink_to(outside)
    elif damage == "manifest": (asset.path.parent / "manifest.json").write_text("{}")
    elif damage == "fifo":
        (asset.path.parent / "manifest.json").unlink()
        os.mkfifo(asset.path.parent / "manifest.json")
    else: (asset.path.parent / "unknown.private").write_bytes(b"keep")
    value = source_overview(store.root)
    assert value["reclaimable_bytes"] == value["assets"][0]["reclaimable_bytes"] == 0
    assert value["assets"][0]["protection_reasons"]
    assert value["assets"][0]["integrity"] == "not_verified"
    if damage == "unknown_file":
        assert value["assets"][0]["complete"] and (asset.path.parent / "unknown.private").read_bytes() == b"keep"


@pytest.mark.parametrize("damage", ["missing_index", "invalid_index", "linked_root", "linked_index"])
def test_overview_refuses_unverifiable_store_without_repair(tmp_path, damage):
    store, _ = prepared(tmp_path)
    root = store.root
    if damage == "missing_index": (root / "index.json").unlink()
    elif damage == "invalid_index": (root / "index.json").write_text("{}")
    elif damage == "linked_root":
        root = tmp_path / "alias"; root.symlink_to(store.root, target_is_directory=True)
    else:
        index = store.root / "index.json"; index.rename(store.root / "old-index.json")
        index.symlink_to("old-index.json")
    before = tree(store.root)
    with pytest.raises(StageError) as error:
        source_overview(root)
    assert error.value.code in {"SOURCE_CACHE_INVALID", "SOURCE_PATH_UNSAFE"}
    assert tree(store.root) == before


def test_overview_rejects_changed_index_instead_of_mixing_generations(tmp_path, monkeypatch):
    import yt2zh.source_store as module
    store, _ = prepared(tmp_path)
    original = module._SourceReadView._read_index
    calls = 0
    def racing(view):
        nonlocal calls
        calls += 1
        if calls == 2:
            update_index(store, lambda index: index["counters"].update(cache_hits=1))
        return original(view)
    monkeypatch.setattr(module._SourceReadView, "_read_index", racing)
    with pytest.raises(StageError) as error:
        source_overview(store.root)
    assert error.value.code == "SOURCE_OVERVIEW_STALE"
    assert calls == 2
