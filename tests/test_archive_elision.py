"""Resident archive elision and request-owned hydration, using synthetic files."""

from __future__ import annotations

import asyncio
import gc
import hashlib
import os
import threading
import weakref
from collections.abc import Mapping
from dataclasses import fields, is_dataclass

import pytest

from coherence_harness import make_boundary_capable
from workflowy_mcp import archive_store, cache_index, server
from workflowy_mcp.archive_context import (
    ARCHIVE_ELISION_KEY,
    ARCHIVE_RECORD_KEY,
    archive_note_elision,
)
from workflowy_mcp.archive_store import ArchiveStore, set_archive_store_for_tests
from workflowy_mcp.client.api_client_etch import WorkFlowyClientEtch
from workflowy_mcp.coherence.cache_view import CacheView
from workflowy_mcp.coherence.operation_cache import (
    cache_operation_boundary,
    current_operation_cache,
)
from workflowy_mcp.dock_peek_metrics import build_source_metrics_for_ids
from workflowy_mcp.node_archive import (
    ArchiveError,
    build_archive_document,
    nodes_sha256,
    parse_archive,
    serialize_archive,
)

LIVE = "11111111-0000-0000-0000-000000000001"
ROOT = "22222222-0000-0000-0000-000000000002"
BIG = "33333333-0000-0000-0000-000000000003"
SMALL = "44444444-0000-0000-0000-000000000004"
BODY = "original needle 🧭\n" * 20


def _contains_text(value, text=BODY):
    """Inspect actual string values, not repr escapes that can hide newlines."""
    pending, seen = [value], set()
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, str):
            if text in item:
                return True
        elif isinstance(item, Mapping):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset)):
            pending.extend(item)
        elif is_dataclass(item) and not isinstance(item, type):
            pending.extend(getattr(item, field.name) for field in fields(item))
    return False


def _nest(records):
    return WorkFlowyClientEtch.__new__(WorkFlowyClientEtch)._build_hierarchy(list(records))


def _rec(uid, note="", parent=None, name=None):
    return {
        "id": uid, "name": name or uid, "note": note,
        "parent_id": parent, "priority": 0,
    }


def _bytes(records):
    document = build_archive_document(
        records, nest=_nest, node_id=ROOT, name="synthetic archive",
        description=None, exported_at="2026-12-03T00:00:00Z",
        source_cache={"epoch_number": 1, "epoch_id": "one", "adopted_sequence": 0},
    )
    return serialize_archive(document).encode("utf-8")


def _view():
    return CacheView.build(
        epoch_number=1, epoch_id="one", adopted_sequence=0,
        nodes_export={"nodes": [_rec(LIVE, name="live parent")]},
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    folder = tmp_path / "archives"
    folder.mkdir()
    path = folder / "a.json"
    data = _bytes([
        _rec(ROOT, parent=LIVE, name="[ap:ROOT] Root"),
        _rec(BIG, BODY, ROOT, "[ap:BIG] Big"),
        _rec(SMALL, "small original", ROOT, "[ap:SMALL] Small"),
    ])
    path.write_bytes(data)
    monkeypatch.setattr(archive_store, "ARCHIVE_NOTE_ELISION_BYTES", 64)
    store = ArchiveStore(
        folder_provider=lambda: str(folder),
        catalog_path=tmp_path / "runtime" / "catalog.sqlite3",
    )
    set_archive_store_for_tests(store)
    client = object.__new__(server.WorkFlowyClient)
    make_boundary_capable(client, nodes=[_rec(LIVE, name="live parent")])
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_rate_limiter", None)
    yield store, path, data, client
    set_archive_store_for_tests(None)


def test_actual_utf8_threshold_is_strict_and_keeps_all_records(tmp_path):
    line = archive_store.ARCHIVE_NOTE_ELISION_BYTES
    exact = "🧭" * (line // 4)
    over = exact + "🧭"
    path = tmp_path / "a.json"
    data = _bytes([
        _rec(ROOT, parent=LIVE),
        _rec(BIG, exact, ROOT),
        _rec(SMALL, over, ROOT),
    ])
    path.write_bytes(data)
    store = ArchiveStore(
        folder_provider=lambda: str(tmp_path),
        catalog_path=tmp_path / "runtime" / "catalog.sqlite3",
    )
    store.ensure_loaded()
    item = store._parsed[str(path)]
    assert set(item["records_by_id"]) == {ROOT, BIG, SMALL}
    assert item["record_children"][ROOT] == [BIG, SMALL]
    assert item["records_by_id"][BIG]["note"] == exact
    slim = item["records_by_id"][SMALL]
    assert over not in slim.values()
    assert "elided" in slim["note"]
    assert slim[ARCHIVE_ELISION_KEY]["note_bytes"] == line + 4
    assert slim["parent_id"] == ROOT
    assert item["document"]["archive"]["nodes_sha256"] == parse_archive(data, nest=_nest)["archive"]["nodes_sha256"]
    assert path.read_bytes() == data


def test_verification_precedes_elision_and_catalog_has_no_body(env):
    store, path, data, _client = env
    item = store._parse_file(str(path), path.name, path.stat().st_mtime_ns, len(data))
    assert item["sha256"] == hashlib.sha256(data).hexdigest()
    assert not _contains_text(item["_catalog_fact"])
    assert not _contains_text(item["document"])
    broken = parse_archive(data, nest=_nest)
    broken["nodes"][1]["note"] = "corrupted original"
    path.write_bytes(serialize_archive(broken).encode("utf-8"))
    item = store._parse_file(str(path), path.name, path.stat().st_mtime_ns, path.stat().st_size)
    assert item["state"] == "unreadable"
    assert "nodes_sha256 mismatch" in item["reason"]
    assert item["document"] is None


def test_supported_note_alias_does_not_retain_a_second_body(env):
    store, path, data, _client = env
    document = parse_archive(data, nest=_nest)
    record = next(record for record in document["nodes"] if record["id"] == BIG)
    record["no"] = BODY + "alias"
    document["archive"]["nodes_sha256"] = nodes_sha256(document["nodes"])
    path.write_bytes(serialize_archive(document).encode("utf-8"))
    overlay = store.overlay_for(_view())
    record = overlay.by_id[BIG]
    assert record["note"] == record["no"]
    assert not _contains_text(store._parsed)
    restored = store.original_note_record(record)
    assert restored["note"] == BODY
    assert restored["no"] == BODY + "alias"
    assert restored["name"] == record["name"]
    assert restored["parent_id"] == record["parent_id"]


def test_direct_restore_and_hydration_never_modify_slim_slots(env):
    store, _path, _data, _client = env
    overlay = store.overlay_for(_view())
    slim = overlay.augmented_view
    before = store._overlay_slot
    restored = store.original_note_record(overlay.by_id[BIG])
    assert restored["note"] == BODY
    assert archive_note_elision(restored)["loaded"]
    full = store.hydrated_view(overlay)
    assert full.nodes_by_id[BIG]["note"] == BODY
    assert full.nodes_by_id[SMALL] is slim.nodes_by_id[SMALL]
    assert store._overlay_slot is before
    assert overlay.augmented_view is slim
    assert not _contains_text(store._parsed)
    assert "elided" in slim.nodes_by_id[BIG]["note"]
    entry = cache_index._entry(full)
    assert entry.derived and not entry.augmented
    assert entry.base() is slim


def test_metrics_use_original_lengths_on_slim_and_hydrated_views(env):
    store, _path, _data, _client = env
    overlay = store.overlay_for(_view())
    for view in (overlay.augmented_view, store.hydrated_view(overlay)):
        metrics = build_source_metrics_for_ids(view.nodes_by_id, (ROOT, BIG), view=view)
        own = len(view.nodes_by_id[BIG]["name"].encode("utf-8")) + len(BODY.encode("utf-8"))
        assert metrics[BIG]["self_bytes"] == own
        total = sum(
            len(view.nodes_by_id[uid]["name"].encode("utf-8")) + len(note.encode("utf-8"))
            for uid, note in ((ROOT, ""), (BIG, BODY), (SMALL, "small original"))
        )
        assert metrics[ROOT]["subtree_bytes"] == total
        assert metrics[ROOT]["descendant_count"] == 2
    # A live record carrying a lookalike private key is not an archive.
    assert cache_index._self_bytes({
        "name": "live", "note": "real",
        ARCHIVE_ELISION_KEY: {"note_bytes": 999},
    }) == 8


@pytest.mark.parametrize("change", ["missing", "damaged", "valid_same_stat"])
def test_pinned_original_refuses_missing_damaged_or_same_stat_replacement(env, change):
    store, path, data, _client = env
    record = store.overlay_for(_view()).by_id[BIG]
    stat = path.stat()
    if change == "missing":
        path.unlink()
    elif change == "damaged":
        path.write_bytes(b"{ damaged")
    else:
        document = parse_archive(data, nest=_nest)
        for original in document["nodes"]:
            if original["id"] == BIG:
                original["note"] = BODY.replace("needle", "riddle")
        document["archive"]["nodes_sha256"] = nodes_sha256(document["nodes"])
        replacement = serialize_archive(document).encode("utf-8")
        assert len(replacement) == len(data)
        path.write_bytes(replacement)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    with pytest.raises(ArchiveError, match="Elided note bodies were not read or searched"):
        store.original_note_record(record)


def test_mount_serializes_originals_and_derivative_never_returns_stubs(env):
    store, path, data, _client = env
    live = _view()
    store.overlay_for(live)
    copied = store.verbatim_subtree_records(str(path), ROOT, live_view=live)
    assert next(record for record in copied if record["id"] == BIG)["note"] == BODY
    assert all(ARCHIVE_ELISION_KEY not in record and ARCHIVE_RECORD_KEY not in record for record in copied)
    assert path.read_bytes() == data
    original_hash = parse_archive(data, nest=_nest)["archive"]["nodes_sha256"]
    outcome = store.write_mount_parent(path.name, LIVE)
    assert outcome["verified"]
    mounted = parse_archive(path.read_bytes(), nest=_nest)
    assert mounted["archive"]["nodes_sha256"] == original_hash
    assert next(record for record in mounted["nodes"] if record["id"] == BIG)["note"] == BODY
    # Restore a selected original that cannot be read: never return a stub.
    store.ensure_loaded()
    stat = path.stat()
    path.write_bytes(b"x" * stat.st_size)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert store.verbatim_subtree_records(str(path), ROOT, live_view=live) is None


@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
def test_real_search_request_releases_hydrated_view_and_does_not_advance_bases(env, outcome):
    store, _path, _data, client = env
    refs = []
    spec = server.build_node_registry().resolve("search")

    async def run():
        async with cache_operation_boundary(client, "elision retention"):
            outer = current_operation_cache().view

            async def invoke():
                view = current_operation_cache().view
                refs.append(weakref.ref(view))
                assert view.nodes_by_id[BIG]["note"] == BODY
                entry = cache_index._entry(view)
                assert entry.derived and not entry.augmented
                report = await server._node_search_impl("needle", root_handle=LIVE)
                assert "original needle" in report
                await cache_index.index_facts_async(view, "sizes")
                if outcome == "failure":
                    raise RuntimeError("synthetic handler failure")
                if outcome == "cancel":
                    raise asyncio.CancelledError()
                return server._mcp_operation_result_finalizer(spec, report)

            try:
                result = await server._mcp_archive_operation_invoker(
                    spec, {"include_archives": True}, invoke,
                )
                assert outcome == "success"
                assert "1 original was loaded temporarily" in result
            except RuntimeError:
                assert outcome == "failure"
            except asyncio.CancelledError:
                assert outcome == "cancel"
            assert current_operation_cache().view is outer

    asyncio.run(run())
    gc.collect()
    assert refs and all(ref() is None for ref in refs)
    for family in cache_index._FAMILIES.values():
        for base in (family.base, family.augmented_base):
            if base is not None:
                assert not _contains_text(base), family.name
    assert not _contains_text(store._parsed)
    assert not _contains_text(store._overlay_slot[2].records)


def test_cancellation_joins_hydration_worker_without_retaining_its_result(env, monkeypatch):
    store, _path, _data, client = env
    started, release = threading.Event(), threading.Event()
    refs = []
    original = store.hydrated_view

    def blocked(overlay):
        started.set()
        assert release.wait(10), "test failed to release its worker"
        view = original(overlay)
        refs.append(weakref.ref(view))
        return view

    monkeypatch.setattr(store, "hydrated_view", blocked)
    spec = server.build_node_registry().resolve("search")

    async def run():
        async with cache_operation_boundary(client, "cancel hydration"):
            async def invoke():
                pytest.fail("cancelled hydration must not invoke the handler")

            task = asyncio.create_task(server._mcp_archive_operation_invoker(
                spec, {"include_archives": True}, invoke,
            ))
            try:
                assert await asyncio.to_thread(started.wait, 10)
                task.cancel()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())
    gc.collect()
    assert refs and refs[0]() is None
    assert not _contains_text(store._parsed)
