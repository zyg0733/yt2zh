"""Synthetic source-store tests. No website, model or cloud service is used."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

import pytest

from yt2zh.errors import JobCanceledError, StageError
from yt2zh.source_store import FetchedSource, SourceConstraints, SourceStore, normalize_source, resolve_sources_root, source_request_key
from yt2zh.stages import download

URL = "https://www.youtube.com/watch?v=mockSrc0--A"


def validate(path, constraints, is_canceled=None):
    return {"duration_seconds": 2.0, "has_audio": True, "has_video": True, "height": 720, "audio_language": "en",
            "decode_validation": {"version": 1, "audio_sample_seconds": 0.25, "video_frames": 1,
                                  "scope": "sampled_decode_not_full_media"}}


def fetch(data=b"synthetic media", *, calls=None):
    def run(staging, url, constraints, is_canceled):
        if calls is not None:
            calls.append(url)
        path = staging / "media.mp4"
        path.write_bytes(data)
        return FetchedSource(path, {"title": "synthetic", "format_id": "synthetic"}, "test-1")
    return run


@pytest.fixture
def store(tmp_path):
    return SourceStore(tmp_path / "persistent")


def acquire(store, data=b"synthetic media", **kwargs):
    return store.acquire(URL, fetcher=fetch(data), validator=validate, **kwargs)


@pytest.mark.parametrize("url", [URL, "https://youtu.be/mockSrc0--A?t=30", "https://m.youtube.com/watch?v=mockSrc0--A&list=PLTEST&start=20", "https://www.youtube.com/shorts/mockSrc0--A", "https://www.youtube.com/embed/mockSrc0--A", "https://youtube.com/live/mockSrc0--A"])
def test_youtube_aliases_share_full_source_key(url):
    assert source_request_key(url) == source_request_key(URL)
    identity, canonical = normalize_source(url)
    assert identity == {"provider": "youtube", "video_id": "mockSrc0--A"}
    assert canonical == URL


@pytest.mark.parametrize("url", ["file:///private/input.mp4", "https://user:secret@youtube.com/watch?v=mockSrc0--A", "https://youtube.com/watch?v=abc", "https://youtube.com/playlist?list=PLTEST", "https://youtube.com/watch?v=mockSrc0--A&v=12345678901", "https://youtube.com:8080/watch?v=mockSrc0--A"])
def test_invalid_source_rejected(url):
    with pytest.raises(StageError) as error:
        source_request_key(url)
    assert error.value.code == "SOURCE_URL_INVALID"


def test_unknown_url_query_is_not_discarded():
    first = "https://example.test/media?language=en&signature=one"
    second = "https://example.test/media?language=zh&signature=one"
    assert source_request_key(first) != source_request_key(second)
    assert normalize_source(first)[1] == first


@pytest.mark.parametrize("change", [{"format_selector": "ba"}, {"require_video": False}, {"audio_language": "en"}, {"max_height": 720}])
def test_format_and_track_constraints_are_in_request_identity(change):
    assert source_request_key(URL) != source_request_key(URL, SourceConstraints(**change))


def test_default_video_request_is_explicitly_h264_aac_and_distinct_from_generic_best():
    constraints = SourceConstraints()
    assert constraints.format_selector == "bv*[vcodec^=avc1]+ba[acodec^=mp4a]/b[vcodec^=avc1][acodec^=mp4a]"
    assert source_request_key(URL) != source_request_key(URL, SourceConstraints(format_selector="bv*+ba/b"))


def test_persistent_root_uses_application_support_on_mac(monkeypatch, tmp_path):
    import yt2zh.source_store as module
    monkeypatch.delenv("YT2ZH_SOURCES_ROOT", raising=False)
    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert resolve_sources_root() == tmp_path / "Library" / "Application Support" / "yt2zh" / "sources"


def test_explicit_root_and_env(monkeypatch, tmp_path):
    monkeypatch.setenv("YT2ZH_SOURCES_ROOT", str(tmp_path / "shared"))
    assert resolve_sources_root() == tmp_path / "shared"
    assert resolve_sources_root(tmp_path / "explicit") == tmp_path / "explicit"
    with pytest.raises(StageError):
        SourceStore("relative")


def test_restart_and_offline_cache_hit_never_call_fetcher(store):
    first = acquire(store)
    def offline(*args):
        pytest.fail("a complete cache hit must not visit the website")
    second = SourceStore(store.root).acquire("https://youtu.be/mockSrc0--A", fetcher=offline, validator=lambda *args: pytest.fail("no full probe needed for immutable verified content"))
    assert first.content_hash == second.content_hash == hashlib.sha256(b"synthetic media").hexdigest()
    assert not first.cache_hit and second.cache_hit
    assert second.manifest["complete"] is True
    assert second.manifest["media"]["duration_seconds"] == 2.0
    assert second.manifest["tool_version"] == "test-1"
    assert store.status()["counters"] == {"source_fetches": 1, "fetcher_starts": 1, "cache_hits": 1}


def test_same_key_concurrent_fetch_is_once_without_blocking_metadata(store):
    started, proceed = threading.Event(), threading.Event()
    calls = []
    def slow(staging, url, constraints, is_canceled):
        calls.append(url)
        started.set()
        assert proceed.wait(3)
        return fetch()(staging, url, constraints, is_canceled)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(store.acquire, URL, fetcher=slow, validator=validate)
        assert started.wait(3)
        second = pool.submit(SourceStore(store.root).acquire, "https://youtu.be/mockSrc0--A", fetcher=slow, validator=validate)
        # list/status do not wait for the download key or network.
        assert store.status()["asset_count"] == 0
        assert store.list() == []
        proceed.set()
        a, b = first.result(5), second.result(5)
    assert len(calls) == 1 and a.content_hash == b.content_hash
    assert sorted([a.cache_hit, b.cache_hit]) == [False, True]


def test_source_progress_reports_actual_cache_and_validation_work_outside_metadata_lock(store):
    messages = []
    def progress(message):
        assert all(relative != "locks/metadata.lock" for relative, _ in getattr(store._held_locks, "stack", ()))
        messages.append(message)
    first = store.acquire(URL, fetcher=fetch(), validator=validate, on_progress=progress)
    assert not first.cache_hit
    assert messages == ["正在检查本地素材缓存", "正在读取网站信息并准备下载，尚未收到传输数据",
        "媒体已下载，正在检查音视频轨及解码", "媒体检查通过，正在校验文件完整性", "文件完整性检查通过，正在保存可复用素材"]
    messages.clear()
    cached = store.acquire(URL, fetcher=lambda *args: pytest.fail("cache hit must not fetch"), validator=validate, on_progress=progress)
    assert cached.cache_hit and cached.content_hash == first.content_hash
    assert messages == ["正在检查本地素材缓存", "发现本地素材缓存，正在校验完整性", "本地素材缓存校验通过，无需重新下载"]


def test_contended_source_progress_reports_wait_once_then_reuses_completed_source(store):
    started, release, waiting = threading.Event(), threading.Event(), threading.Event()
    calls, messages = [], []
    def blocked(staging, url, constraints, is_canceled):
        calls.append(url)
        started.set()
        assert release.wait(5)
        return fetch()(staging, url, constraints, is_canceled)
    def progress(message):
        messages.append(message)
        if "等待复用" in message: waiting.set()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(store.acquire, URL, fetcher=blocked, validator=validate)
        assert started.wait(3)
        second_store = SourceStore(store.root)
        second = pool.submit(second_store.acquire, URL, fetcher=blocked, validator=validate, on_progress=progress)
        try:
            assert waiting.wait(3)
            assert not second.done() and len(calls) == 1
            assert store.status()["asset_count"] == 0
        finally:
            release.set()
        assert not first.result(5).cache_hit and second.result(5).cache_hit
    assert sum("等待复用" in message for message in messages) == 1
    assert messages[-1] == "本地素材缓存校验通过，无需重新下载"


def _process_fetch(root, started, proceed, result):
    store = SourceStore(root)
    def blocked(staging, url, constraints, is_canceled):
        started.set()
        assert proceed.wait(5)
        return fetch()(staging, url, constraints, is_canceled)
    asset = store.acquire(URL, fetcher=blocked, validator=validate)
    result.put((asset.content_hash, asset.cache_hit))


def test_two_processes_share_lock_and_published_source(store):
    ctx = multiprocessing.get_context("spawn")
    started, proceed, result = ctx.Event(), ctx.Event(), ctx.Queue()
    first = ctx.Process(target=_process_fetch, args=(str(store.root), started, proceed, result))
    second = ctx.Process(target=_process_fetch, args=(str(store.root), started, proceed, result))
    first.start()
    try:
        assert started.wait(5)
        second.start()
        proceed.set()
        values = [result.get(timeout=10), result.get(timeout=10)]
        first.join(5)
        second.join(5)
        assert first.exitcode == second.exitcode == 0
        assert values[0][0] == values[1][0]
        assert sorted(item[1] for item in values) == [False, True]
        assert store.status()["counters"]["fetcher_starts"] == 1
    finally:
        for process in (first, second):
            if process.is_alive():
                process.terminate()
                process.join(5)


def test_waiting_key_lock_can_cancel(store):
    started, proceed = threading.Event(), threading.Event()
    def slow(staging, url, constraints, is_canceled):
        started.set()
        assert proceed.wait(3)
        return fetch()(staging, url, constraints, is_canceled)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(store.acquire, URL, fetcher=slow, validator=validate)
        assert started.wait(3)
        canceled = threading.Event()
        canceled.set()
        with pytest.raises(JobCanceledError):
            store.acquire(URL, fetcher=fetch(), validator=validate, is_canceled=canceled.is_set)
        proceed.set()
        first.result(5)
    assert store.status()["counters"]["fetcher_starts"] == 1


def test_partial_download_is_never_a_hit(store):
    def incomplete(staging, *args):
        (staging / "media.mp4.part").write_bytes(b"partial")
        raise StageError("DOWNLOAD_FAILED", "synthetic download failure", "download")
    with pytest.raises(StageError):
        store.acquire(URL, fetcher=incomplete, validator=validate)
    assert store.list() == []
    assert store.status()["downloads"] == {}
    failed = list((store.root / "staging").iterdir())
    assert len(failed) == 1 and (failed[0] / "media.mp4.part").exists()
    asset = acquire(store)
    assert not asset.cache_hit and store.status()["counters"]["source_fetches"] == 1
    assert store.status()["counters"]["fetcher_starts"] == 2


@pytest.mark.parametrize("damage", ["hash", "size", "missing", "manifest"])
def test_corrupt_or_missing_cache_fails_without_network(store, damage):
    asset = acquire(store)
    if damage == "hash":
        asset.path.write_bytes(b"wrong media!!!")
    elif damage == "size":
        asset.path.write_bytes(b"short")
    elif damage == "missing":
        asset.path.unlink()
    else:
        path = asset.path.parent / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["media"]["duration_seconds"] = 42
        path.write_text(json.dumps(manifest))
    with pytest.raises(StageError) as error:
        store.acquire(URL, fetcher=lambda *args: pytest.fail("bad cached content must not trigger an implicit online repair"), validator=validate)
    assert error.value.code == "SOURCE_CACHE_INVALID"


@pytest.mark.parametrize("media", [{"duration_seconds": 0, "has_audio": True, "has_video": True}, {"duration_seconds": 2, "has_audio": True, "has_video": False}, {"duration_seconds": 2, "has_audio": False, "has_video": True}])
def test_wrong_or_partial_media_not_published(store, media):
    with pytest.raises(StageError) as error:
        store.acquire(URL, fetcher=fetch(), validator=lambda *args: media)
    assert error.value.code == "SOURCE_FORMAT_MISMATCH"
    assert store.list() == []


def test_audio_asset_cannot_satisfy_complete_video_request(store):
    audio = SourceConstraints(format_selector="ba", require_video=False)
    result = store.acquire(URL, fetcher=fetch(b"audio only"), constraints=audio, validator=lambda *args: {"duration_seconds": 1, "has_audio": True, "has_video": False})
    assert result.manifest["media"]["has_video"] is False
    calls = []
    video = store.acquire(URL, fetcher=fetch(calls=calls), validator=validate)
    assert calls and not video.cache_hit and video.content_hash != result.content_hash


def test_refresh_preserves_referenced_old_content_and_new_identity(store, tmp_path):
    old = acquire(store, b"old")
    target = tmp_path / "jobs" / "first" / "01_source.mp4"
    store.materialize(old, target, reference_id="job:first")
    new = acquire(store, b"new", refresh=True)
    assert old.content_hash != new.content_hash
    assert old.path.read_bytes() == target.read_bytes() == b"old"
    assert store.acquire(URL, fetcher=lambda *args: pytest.fail("must hit refreshed source"), validator=validate).content_hash == new.content_hash
    assert len(store.list()) == 2


def test_refresh_same_content_reuses_immutable_file(store):
    first = acquire(store)
    stamp = first.path.stat().st_ino
    second = acquire(store, refresh=True)
    assert first.content_hash == second.content_hash and second.path.stat().st_ino == stamp
    assert store.status()["asset_count"] == 1


def test_two_task_copies_independent_of_shared_source(store, tmp_path):
    asset = acquire(store)
    first, second = tmp_path / "jobs-a" / "1" / "01_source.mp4", tmp_path / "jobs-b" / "2" / "01_source.mp4"
    store.materialize(asset, first, reference_id="job:one")
    store.materialize(asset, second, reference_id="job:two")
    assert first.stat().st_ino != second.stat().st_ino != asset.path.stat().st_ino
    first.write_bytes(b"user-edited task copy")
    assert second.read_bytes() == asset.path.read_bytes() == b"synthetic media"
    assert set(store.list()[0]["references"]) == {"job:one", "job:two"}


def test_canceled_copy_preserves_previous_destination_and_reference(store, tmp_path, monkeypatch):
    asset = acquire(store, b"a" * (1024 * 1024 + 10))
    target = tmp_path / "job" / "01_source.mp4"
    target.parent.mkdir()
    target.write_bytes(b"previous input")
    canceled = threading.Event()
    original_open = store._open_file
    def open_then_cancel(relative, flags, mode=0o600):
        fd = original_open(relative, flags, mode)
        if relative == str(asset.path.relative_to(store.root)):
            canceled.set()
        return fd
    monkeypatch.setattr(store, "_open_file", open_then_cancel)
    with pytest.raises(JobCanceledError):
        store.materialize(asset, target, reference_id="job:one", is_canceled=canceled.is_set)
    assert target.read_bytes() == b"previous input"
    assert not list(target.parent.glob("*.tmp"))
    assert store.list()[0]["leases"] == {}


def test_copy_hash_failure_preserves_previous_destination(store, tmp_path):
    asset = acquire(store)
    target = tmp_path / "job" / "01_source.mp4"
    target.parent.mkdir()
    target.write_bytes(b"previous input")
    asset.path.write_bytes(b"x" * asset.size_bytes)
    with pytest.raises(StageError) as error:
        store.materialize(asset, target, reference_id="job:one")
    assert error.value.code == "SOURCE_INPUT_CHANGED"
    assert target.read_bytes() == b"previous input"
    assert store.list()[0]["leases"] == {}


def test_pin_references_and_lease_all_protect_cleanup(store, tmp_path):
    asset = acquire(store)
    store.pin(asset.content_hash)
    assert store.cleanup_preview()["protected"][0]["reasons"] == ["pinned"]
    store.unpin(asset.content_hash)
    store.materialize(asset, tmp_path / "job" / "input.mp4", reference_id="job:one")
    assert store.cleanup_preview()["protected"][0]["reasons"] == ["referenced"]
    store.release_reference(asset.content_hash, "job:one")
    with store.lease(asset.content_hash, purpose="playback"):
        assert store.cleanup_preview()["protected"][0]["reasons"] == ["leased"]
    preview = store.cleanup_preview()
    result = SourceStore(store.root).cleanup_execute(preview["token"])
    assert result["removed"] == [asset.content_hash] and not asset.path.exists()
    assert (tmp_path / "job" / "input.mp4").exists()


def test_preview_query_does_not_change_index(store):
    acquire(store)
    before = (store.root / "index.json").read_bytes()
    store.list()
    store.status()
    store.cleanup_preview()
    assert (store.root / "index.json").read_bytes() == before


def test_cleanup_token_becomes_stale_after_pin_or_lease(store):
    asset = acquire(store)
    first = store.cleanup_preview()["token"]
    store.pin(asset.content_hash)
    with pytest.raises(StageError) as error:
        store.cleanup_execute(first)
    assert error.value.code == "SOURCE_CLEANUP_STALE"
    store.unpin(asset.content_hash)
    token = store.cleanup_preview()["token"]
    with store.lease(asset.content_hash, purpose="export"):
        with pytest.raises(StageError) as error:
            store.cleanup_execute(token)
        assert error.value.code == "SOURCE_CLEANUP_STALE"
    assert asset.path.exists()


def test_cleanup_token_changes_after_file_mutation(store):
    asset = acquire(store)
    token = store.cleanup_preview()["token"]
    asset.path.write_bytes(b"damaged")
    with pytest.raises(StageError) as error:
        store.cleanup_execute(token)
    assert error.value.code == "SOURCE_CLEANUP_STALE" and asset.path.exists()


def test_cleanup_rejects_cross_store_and_bad_token(store, tmp_path):
    asset = acquire(store)
    token = store.cleanup_preview()["token"]
    other = SourceStore(tmp_path / "other")
    with pytest.raises(StageError) as error:
        other.cleanup_execute(token)
    assert error.value.code == "SOURCE_CLEANUP_STALE"
    with pytest.raises(StageError) as error:
        store.cleanup_execute("invalid")
    assert error.value.code == "SOURCE_CLEANUP_TOKEN_INVALID"
    assert asset.path.exists()


def test_cleanup_whitelist_rejects_extra_user_file_before_any_delete(store):
    asset = acquire(store)
    (asset.path.parent / "user-reference.wav").write_bytes(b"do not delete")
    with pytest.raises(StageError) as error:
        store.cleanup_preview()
    assert error.value.code == "SOURCE_PATH_UNSAFE"
    assert asset.path.exists()


def test_root_symlink_and_content_symlink_rejected(tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(external, target_is_directory=True)
    with pytest.raises(StageError) as error:
        SourceStore(linked)
    assert error.value.code == "SOURCE_PATH_UNSAFE"
    store = SourceStore(tmp_path / "safe")
    asset = acquire(store)
    original = asset.path.read_bytes()
    asset.path.unlink()
    input_file = external / "input.mp4"
    input_file.write_bytes(original)
    asset.path.symlink_to(input_file)
    with pytest.raises(StageError) as error:
        store.cleanup_preview()
    assert error.value.code == "SOURCE_PATH_UNSAFE" and input_file.read_bytes() == original


def test_materialize_rejects_symlink_and_content_overwrite(store, tmp_path):
    asset = acquire(store)
    target = tmp_path / "input.mp4"
    external = tmp_path / "original.mp4"
    external.write_bytes(b"original")
    target.symlink_to(external)
    for destination in (target, asset.path):
        with pytest.raises(StageError) as error:
            store.materialize(asset, destination, reference_id="job:one")
        assert error.value.code == "SOURCE_PATH_UNSAFE"
    assert external.read_bytes() == b"original"


def test_fetcher_cannot_publish_external_user_media(store, tmp_path):
    external = tmp_path / "user-input.mp4"
    external.write_bytes(b"user media")
    with pytest.raises(StageError) as error:
        store.acquire(URL, fetcher=lambda *args: FetchedSource(external), validator=validate)
    assert error.value.code == "SOURCE_PATH_UNSAFE" and external.read_bytes() == b"user media"


def test_cleanup_partial_failure_keeps_failed_item_and_removes_other(store, monkeypatch):
    first = acquire(store, b"one")
    second = acquire(store, b"two", refresh=True)
    original = store._unlink_managed
    def fail(relative):
        if relative == str(first.path.relative_to(store.root)):
            raise PermissionError("synthetic denial")
        return original(relative)
    monkeypatch.setattr(store, "_unlink_managed", fail)
    result = store.cleanup_execute(store.cleanup_preview()["token"])
    assert result["partial_failure"] is True
    assert result["removed"] == [second.content_hash]
    assert result["failures"] == [{"content_hash": first.content_hash, "code": "SOURCE_CLEANUP_FAILED"}]
    assert first.path.exists() and not second.path.exists()
    assert store.status()["asset_count"] == 1
    monkeypatch.setattr(store, "_unlink_managed", original)
    assert store.cleanup_execute(store.cleanup_preview()["token"])["removed"] == [first.content_hash]


def test_disk_insufficient_prevents_fetch_and_counts_all_outputs(store, monkeypatch):
    monkeypatch.setattr(shutil, "disk_usage", lambda root: type("Usage", (), {"free": 1})())
    with pytest.raises(StageError) as error:
        store.acquire(URL, fetcher=lambda *args: pytest.fail("must stop before fetching"), validator=validate)
    assert error.value.code == "MEDIA_DISK_INSUFFICIENT"
    assert store.status()["counters"]["fetcher_starts"] == 0


def test_unknown_crashed_lease_is_conservatively_protected(store):
    asset = acquire(store)
    with store._metadata_lock():
        index = store._read_index()
        index["assets"][asset.content_hash]["leases"]["unknown-owner"] = {"pid": -1, "purpose": "read"}
        store._commit(index)
    preview = SourceStore(store.root).cleanup_preview()
    assert preview["candidates"] == [] and preview["protected"][0]["reasons"] == ["leased"]


def test_cancel_after_fetch_does_not_publish_half_complete_content(store):
    canceled = threading.Event()
    def fetched_then_cancel(staging, *args):
        result = fetch()(staging, *args)
        canceled.set()
        return result
    with pytest.raises(JobCanceledError):
        store.acquire(URL, fetcher=fetched_then_cancel, validator=validate, is_canceled=canceled.is_set)
    assert store.list() == [] and store.status()["downloads"] == {}


def test_real_pcm_metadata_and_hash_are_saved_without_network(store, monkeypatch):
    runtime_bin = Path(__file__).resolve().parents[2] / "app/yt2zh/Resources/python-runtime/bin"
    monkeypatch.setenv("PATH", str(runtime_bin) + os.pathsep + os.environ.get("PATH", ""))
    from conftest import make_test_wav
    def wav(staging, *args):
        return FetchedSource(make_test_wav(staging / "source.wav", seconds=1.25))
    asset = store.acquire(URL, fetcher=wav, constraints=SourceConstraints(require_video=False))
    assert asset.manifest["media"]["container"] == "wav"
    assert asset.manifest["media"]["streams"][0]["sample_rate"] == 16000
    assert asset.manifest["media"]["has_audio"] is True
    assert asset.manifest["media"]["has_video"] is False
    assert asset.manifest["media"]["duration_seconds"] == 1.25


def test_fetcher_hardlink_to_user_input_is_rejected(store, tmp_path):
    external = tmp_path / "user-input.mp4"
    external.write_bytes(b"user content")
    def hardlinked(staging, *args):
        target = staging / "media.mp4"
        os.link(external, target)
        return FetchedSource(target)
    with pytest.raises(StageError) as error:
        store.acquire(URL, fetcher=hardlinked, validator=validate)
    assert error.value.code == "SOURCE_PATH_UNSAFE"
    assert external.read_bytes() == b"user content" and store.list() == []


def test_same_content_from_concurrent_distinct_keys_is_not_overwritten(store):
    ready = threading.Barrier(2)
    def identical(staging, *args):
        result = fetch()(staging, *args)
        ready.wait(timeout=3)
        return result
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(store.acquire, URL, fetcher=identical, validator=validate)
        second = pool.submit(store.acquire, "https://youtu.be/12345678901", fetcher=identical, validator=validate)
        a, b = first.result(5), second.result(5)
    assert a.content_hash == b.content_hash and a.path == b.path
    assert store.status()["asset_count"] == 1 and store.status()["counters"]["source_fetches"] == 2


def test_success_staging_cleanup_does_not_follow_replaced_parent(store, tmp_path, monkeypatch):
    external = tmp_path / "outside-user-files"
    external.mkdir()
    original_parent = store.root / "staging"
    moved_parent = store.root / "staging-owned"
    original_remove = shutil.rmtree
    retained = []
    def substitute_parent(path, *args, **kwargs):
        name = Path(path).name
        user_tree = external / name
        user_tree.mkdir()
        user_file = user_tree / "reference.wav"
        user_file.write_bytes(b"original user reference")
        retained.append(user_file)
        original_parent.rename(moved_parent)
        original_parent.symlink_to(external, target_is_directory=True)
        return original_remove(path, *args, **kwargs)
    monkeypatch.setattr(shutil, "rmtree", substitute_parent)
    try:
        asset = acquire(store)
        assert asset.path.exists()
        assert retained[0].read_bytes() == b"original user reference"
        assert not list(moved_parent.iterdir())
    finally:
        monkeypatch.setattr(shutil, "rmtree", original_remove)
        if original_parent.is_symlink():
            original_parent.unlink()
            moved_parent.rename(original_parent)


def test_download_stage_reuses_source_for_two_jobs(ctx_factory, monkeypatch, tmp_path):
    calls = []
    image = b"\xff\xd8\xff" + b"synthetic wire fixture" + b"\xff\xd9"
    cover_requests = []
    def mock_cover(url, info, is_canceled):
        cover_requests.append((url, info["id"]))
        return image
    monkeypatch.setattr(download.source_presentation, "youtube_cover", mock_cover)
    monkeypatch.setattr(download.source_presentation, "video_frame", lambda *args: pytest.fail("cover already cached"))
    def fake_download(args, is_canceled=None, on_progress=None):
        calls.append(args)
        metadata = {"title": "First talk", "id": "mockSrc0--A", "thumbnail": "https://i.ytimg.com/vi/mockSrc0--A/default.jpg",
                    "private_signed_url": "fake-sensitive"}
        assert args[args.index("--print-to-file") + 1].startswith("before_dl:")
        Path(args[args.index("--print-to-file") + 2]).write_text(json.dumps(metadata))
        template = args[args.index("-o") + 1]
        Path(template.replace("%(ext)s", "mp4")).write_bytes(b"synthetic downloaded mp4")
    def fake_extract(ctx, source, target):
        from conftest import make_test_wav
        make_test_wav(target, seconds=1)
    monkeypatch.setattr(download, "run_yt_dlp", fake_download)
    monkeypatch.setattr(download, "_validate_shared_source", validate)
    monkeypatch.setattr(download, "_extract_audio", fake_extract)
    first, second = tmp_path / "tasks-a" / "first", tmp_path / "tasks-b" / "second"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    result_a = download.run(ctx_factory(job_dir=first), URL)
    result_b = download.run(ctx_factory(job_dir=second), "https://youtu.be/mockSrc0--A?t=10")
    assert len(calls) == 1 and len(cover_requests) == 1
    left = download.source_presentation.read_record(first, URL)
    right = download.source_presentation.read_record(second, URL)
    assert left == right and left["title"] == "First talk"
    assert left["duration_seconds"] == 2 and download.source_presentation.cover_bytes(left) == image
    receipt = (first / "01_source_store.json").read_text()
    assert "fake-sensitive" not in receipt and "i.ytimg.com" not in receipt
    assert "--no-playlist" in calls[0] and "--no-continue" in calls[0]
    a = json.loads((first / "01_source_store.json").read_text())
    b = json.loads((second / "01_source_store.json").read_text())
    assert a["content_hash"] == b["content_hash"]
    assert a["cache_hit"] is False and b["cache_hit"] is True
    assert "01_source_store.json" in result_a.artifacts and "01_source.wav" in result_b.artifacts
    assert first.joinpath("01_source.mp4").stat().st_ino != second.joinpath("01_source.mp4").stat().st_ino
    progress = [event for event in ctx_factory.events if event.get("type") == "progress"]
    assert progress and all(event["total"] == 0 for event in progress)
    assert any("缓存校验通过，无需重新下载" in event["message"] for event in progress)
    assert any("复制到当前任务" in event["message"] for event in progress)
    assert progress[-1]["message"] == "正在检查转写音轨是否完整且包含声音"


def test_metadata_success_with_video_decode_failure_never_publishes_or_hits(store, monkeypatch, tmp_path):
    from yt2zh import media_inspection
    executable = tmp_path / "synthetic-ffmpeg"
    executable.write_text("#!" + sys.executable + "\nimport os,sys\n"
                          "if '0:v:0' in sys.argv:\n os.write(2,b'AV1 decoder unavailable');sys.exit(1)\n"
                          "os.write(1,b'\\0'*64)\n")
    executable.chmod(0o700)
    monkeypatch.setattr(shutil, "which", lambda name: str(executable))
    monkeypatch.setattr(media_inspection, "inspect_local_media", lambda *args: {
        "duration_seconds": 2.0, "has_audio": True, "has_video": True,
        "disk": {"status": "sufficient"}})
    monkeypatch.setattr(media_inspection, "require_disk_space", lambda *args: None)
    monkeypatch.setattr(media_inspection, "_wave_metadata", lambda *args: None)
    monkeypatch.setattr(media_inspection, "probe_metadata", lambda *args: {
        "format": {"format_name": "matroska,webm"},
        "streams": [{"codec_type": "audio", "codec_name": "opus"},
                    {"codec_type": "video", "codec_name": "av1", "height": 720}]})
    for _ in range(2):
        with pytest.raises(StageError) as error:
            store.acquire(URL, fetcher=fetch())
        assert error.value.code == "SOURCE_DECODE_FAILED"
    assert store.list() == []
    assert store.status()["counters"] == {"fetcher_starts": 2, "source_fetches": 0, "cache_hits": 0}
    assert len(list((store.root / "staging").iterdir())) == 2
    assert not list((store.root / "content").iterdir())


def test_metadata_only_cached_content_requires_decode_without_fetching(store, monkeypatch):
    metadata = validate(None, None)
    metadata.pop("decode_validation")
    old = store.acquire(URL, fetcher=fetch(), validator=lambda *args: metadata)
    def failed_decode(*args):
        raise StageError("SOURCE_DECODE_FAILED", "decoder unavailable", "download")
    monkeypatch.setattr(SourceStore, "_decode_smoke", failed_decode)
    with pytest.raises(StageError) as error:
        store.acquire(URL, fetcher=lambda *args: pytest.fail("cached decode failure must not silently go online"))
    assert error.value.code == "SOURCE_DECODE_FAILED"
    assert old.path.exists()
    assert store.status()["counters"]["cache_hits"] == 0
    assert store.status()["counters"]["fetcher_starts"] == 1


def test_decode_smoke_is_bounded_and_cancels_started_child(tmp_path, monkeypatch):
    executable = tmp_path / "waiting-decoder"
    marker = tmp_path / "started"
    executable.write_text("#!" + sys.executable + "\nimport pathlib,time\n"
                          "pathlib.Path(" + repr(str(marker)) + ").write_text('started')\n"
                          "time.sleep(60)\n")
    executable.chmod(0o700)
    monkeypatch.setattr(shutil, "which", lambda name: str(executable))
    source = tmp_path / "source.mp4"
    source.write_bytes(b"synthetic container")
    started = time.monotonic()
    with pytest.raises(JobCanceledError):
        SourceStore._decode_smoke(source, True, is_canceled=marker.exists)
    assert marker.exists() and time.monotonic() - started < 2


def test_decoder_reads_opened_source_when_path_is_swapped(tmp_path, monkeypatch):
    import yt2zh.source_store as module
    source, outside, marker = tmp_path / "source.mp4", tmp_path / "outside.mp4", tmp_path / "read-by-decoder"
    source.write_bytes(b"owned source bytes")
    outside.write_bytes(b"outside private source")
    executable = tmp_path / "reading-decoder"
    executable.write_text("#!" + sys.executable + "\nimport os,pathlib,sys\n"
                          "input_path=pathlib.Path(sys.argv[sys.argv.index('-i')+1])\n"
                          "pathlib.Path(" + repr(str(marker)) + ").write_bytes(input_path.read_bytes())\n"
                          "os.write(1,b'\\0'*64)\n")
    executable.chmod(0o700)
    monkeypatch.setattr(shutil, "which", lambda name: str(executable))
    popen = module.subprocess.Popen
    def replace_path(*args, **kwargs):
        source.unlink()
        source.symlink_to(outside)
        return popen(*args, **kwargs)
    monkeypatch.setattr(module.subprocess, "Popen", replace_path)
    with pytest.raises(StageError) as error:
        SourceStore._decode_smoke(source, False)
    assert error.value.code == "SOURCE_INPUT_CHANGED"
    assert marker.read_bytes() == b"owned source bytes"
    assert outside.read_bytes() == b"outside private source"


def test_decoder_rejects_a_link_before_starting_a_process(tmp_path, monkeypatch):
    import yt2zh.source_store as module
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"outside private source")
    linked = tmp_path / "source.mp4"
    linked.symlink_to(outside)
    monkeypatch.setattr(shutil, "which", lambda name: "/synthetic/ffmpeg")
    monkeypatch.setattr(module.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("linked input started decoder"))
    with pytest.raises(StageError) as error:
        SourceStore._decode_smoke(linked, True)
    assert error.value.code == "SOURCE_PATH_UNSAFE"


def test_local_import_never_creates_shared_source_reference(ctx_factory, monkeypatch, tmp_path):
    from conftest import make_test_wav
    monkeypatch.setattr(shutil, "which", lambda name: None)
    src = make_test_wav(tmp_path / "user-input.wav", seconds=1)
    before = src.read_bytes()
    job = tmp_path / "local-job"
    job.mkdir()
    result = download.run(ctx_factory(job_dir=job), str(src))
    assert "01_source.wav" in result.artifacts and src.read_bytes() == before
    assert not (job / "01_source_store.json").exists()


def _replace_source_lock(path, change, outside):
    path.unlink()
    if change=='replacement': path.write_bytes(b'new lock inode')
    elif change=='symlink': path.symlink_to(outside)
    elif change=='hardlink': os.link(outside,path)
    else: assert change=='unlink'


def test_two_stores_cannot_overwrite_new_pin_with_stale_replaced_lock(store):
    second=SourceStore(store.root)
    asset=acquire(store)
    with store._metadata_lock():
        stale=store._read_index()
        lock=store.root/'locks/metadata.lock'
        lock.unlink();lock.write_bytes(b'new independent lock')
        # This writer owns the current inode and publishes a real pin. The old
        # descriptor must no longer authorize overwriting its protection.
        second.pin(asset.content_hash)
        protected=(store.root/'index.json').read_bytes()
        with pytest.raises(StageError) as error: store._commit(stale)
        assert error.value.code=='SOURCE_PATH_UNSAFE'
        assert (store.root/'index.json').read_bytes()==protected
    preview=second.cleanup_preview()
    assert preview['candidates']==[] and preview['protected'][0]['reasons']==['pinned']
    assert asset.path.read_bytes()==b'synthetic media'


@pytest.mark.parametrize('change',['replacement','unlink','symlink','hardlink'])
def test_held_metadata_lock_change_refuses_index_write_and_preserves_protection(store,tmp_path,change):
    asset=acquire(store);store.pin(asset.content_hash)
    outside=tmp_path/'private-lock';outside.write_bytes(b'private lock remains unchanged')
    before=(store.root/'index.json').read_bytes()
    with store._metadata_lock():
        index=store._read_index();index['assets'][asset.content_hash]['pinned']=False
        _replace_source_lock(store.root/'locks/metadata.lock',change,outside)
        with pytest.raises(StageError) as error: store._commit(index)
        assert error.value.code=='SOURCE_PATH_UNSAFE'
        assert (store.root/'index.json').read_bytes()==before
    assert json.loads(before)['assets'][asset.content_hash]['pinned'] is True
    assert outside.read_bytes()==b'private lock remains unchanged'
    assert asset.path.read_bytes()==b'synthetic media'


@pytest.mark.parametrize('change',['replacement','unlink','symlink','hardlink'])
def test_download_lock_change_prevents_publication_and_preserves_old_pinned_source(store,tmp_path,change):
    original=acquire(store);store.pin(original.content_hash)
    outside=tmp_path/'private-lock';outside.write_bytes(b'private lock remains unchanged')
    def changed_fetcher(staging,*args):
        result=fetch(b'new synthetic rendition')(staging,*args)
        _replace_source_lock(store.root/('locks/'+source_request_key(URL)+'.lock'),change,outside)
        return result
    with pytest.raises(StageError) as error:
        store.acquire(URL,fetcher=changed_fetcher,validator=validate,refresh=True)
    assert error.value.code=='SOURCE_PATH_UNSAFE'
    index=json.loads((store.root/'index.json').read_text())
    assert set(index['assets'])=={original.content_hash}
    assert index['assets'][original.content_hash]['pinned'] is True
    assert index['requests'][source_request_key(URL)]==original.content_hash
    assert index['counters']['source_fetches']==1
    assert original.path.read_bytes()==b'synthetic media'
    assert len(list((store.root/'staging').iterdir()))==1
    assert outside.read_bytes()==b'private lock remains unchanged'


def test_waiter_detects_replaced_lock_before_old_owner_releases(store,monkeypatch):
    import yt2zh.source_store as module
    second=SourceStore(store.root)
    waiting,done,canceled=threading.Event(),threading.Event(),threading.Event()
    entered=[];errors=[];original_flock=module.fcntl.flock
    relative='locks/'+source_request_key(URL)+'.lock'
    def flock(fd,operation):
        try: return original_flock(fd,operation)
        except BlockingIOError:
            if threading.current_thread().name=='source-lock-waiter': waiting.set()
            raise
    monkeypatch.setattr(module.fcntl,'flock',flock)
    def waiter():
        try:
            with second._lock(relative,canceled.is_set): entered.append('request would start')
        except BaseException as error: errors.append(error)
        finally: done.set()
    thread=threading.Thread(target=waiter,name='source-lock-waiter')
    try:
        with store._lock(relative):
            thread.start()
            assert waiting.wait(5),'waiter did not reach the occupied lock'
            lock=store.root/relative;lock.unlink();lock.write_bytes(b'new lock inode')
            assert done.wait(5),'waiter kept waiting on an obsolete lock inode'
            assert entered==[] and len(errors)==1 and isinstance(errors[0],StageError)
            assert errors[0].code=='SOURCE_PATH_UNSAFE'
    finally:
        canceled.set()
        if thread.ident is not None: thread.join(5)
        assert not thread.is_alive()


@pytest.mark.parametrize('operation',['constructor','list','hash','sync'])
def test_fifo_cache_inputs_fail_bounded_without_open_blocking(store,tmp_path,operation):
    asset=acquire(store)
    target=store.root/'index.json' if operation=='constructor' else (
        asset.path.parent/'manifest.json' if operation=='list' else asset.path)
    target.unlink();os.mkfifo(target)
    script='''import json,sys
from pathlib import Path
from yt2zh.source_store import SourceStore
from yt2zh.errors import StageError
try:
    store=SourceStore(sys.argv[1])
    operation=sys.argv[2]
    if operation=='list':
        values=store.list()
        assert len(values)==1 and values[0]['complete'] is False
        print(json.dumps({'unavailable':True}))
    elif operation=='hash': store._hash_file(Path(sys.argv[3]))
    elif operation=='sync': store._sync(Path(sys.argv[3]))
    else: raise AssertionError('FIFO index was accepted')
except StageError as error:
    print(json.dumps({'code':error.code}))
'''
    environment={'PATH':'/usr/bin:/bin','HOME':str(tmp_path),'TMPDIR':str(tmp_path),
                 'PYTHONPATH':str(Path(__file__).resolve().parents[1]),'PYTHONDONTWRITEBYTECODE':'1'}
    result=subprocess.run([sys.executable,'-c',script,str(store.root),operation,str(target)],
                          env=environment,capture_output=True,text=True,timeout=5)
    assert result.returncode==0,result.stderr
    outcome=json.loads(result.stdout)
    assert outcome==({'unavailable':True} if operation=='list' else {'code':'SOURCE_PATH_UNSAFE'})
