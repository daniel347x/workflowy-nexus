"""U3b D1-D3: real catalog facts, pinned live identities and bounded output.

All archives and catalogs are private fixtures; conftest isolates runtime
before imports. No fixture uses the session-default append-only catalog.
"""

from __future__ import annotations

import asyncio
import builtins
import io
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from workflowy_mcp import server
from workflowy_mcp.archive_catalog import CatalogRead
from workflowy_mcp.archive_context import ARCHIVE_RECORD_KEY
from workflowy_mcp.archive_store import ArchiveStore, _archive_nest
from workflowy_mcp.archive_texts import ap_duplicates_line
from workflowy_mcp.coherence.cache_view import CacheView
from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
from workflowy_mcp.node_archive import build_archive_document, serialize_archive


def _id(number):
    return f"{number:08x}-0000-0000-0000-000000000001"


def _record(number, core, **extra):
    return {"id": _id(number), "name": f"[ap:{core}] node {number}",
            "parent_id": None, "priority": 0, "note": "", **extra}


def _write(folder, name, rows, *, vault=False, exported_at="2026-11-06T00:00:00Z"):
    document = build_archive_document(
        rows, nest=_archive_nest, node_id=None if vault else rows[0]["id"], name=None,
        description=None, exported_at=exported_at,
        source_cache={"epoch_number": 1, "epoch_id": "duplicate-fixture", "adopted_sequence": 1})
    path = folder / name
    path.write_text(serialize_archive(document), encoding="utf-8")
    return path


@pytest.fixture
def env(tmp_path):
    folder = tmp_path / "archives"
    folder.mkdir()
    path = tmp_path / "runtime" / "archive_catalog.sqlite3"
    store = ArchiveStore(folder_provider=lambda: str(folder), catalog_path=path)
    yield folder, store, path
    store.catalog.close()


def _build(store):
    cat = store.sync_catalog()
    assert cat.build_in_background() == "ready"
    return cat


@contextmanager
def _pinned(rows=None, *, view=None):
    # Drive the ordinary boundary, not a private-map fallback in the report.
    view = view or CacheView.build(epoch_number=17, epoch_id="duplicates", adopted_sequence=3,
                                  nodes_export={"nodes": rows or []})
    client = SimpleNamespace(_capture_view_and_dirty=lambda: (view, frozenset()))
    yield client


def _report(rows, cat, *, callback=None, **kwargs):
    async def body():
        with _pinned(rows) as client:
            async with cache_operation_boundary(client, "duplicates"):
                with cat.read_decision() as read:
                    result = server._archives_ap_duplicate_report(server._anchor_cache_by_id(), catalog_read=read, **kwargs)
                    if callback:
                        callback(result, read)
                    return result
    return asyncio.run(body())


def _forbid_payloads(monkeypatch, folder):
    def fail(*args, **kwargs):
        raise AssertionError("report reconstructed S5 records or parsed an archive")
    monkeypatch.setattr(CatalogRead, "unit", fail)
    from workflowy_mcp import node_archive
    monkeypatch.setattr(node_archive, "parse_archive", fail)
    for module in (builtins, io):
        real = module.open
        def guarded(file, *args, _real=real, **kwargs):
            if str(file).startswith(str(folder)):
                fail()
            return _real(file, *args, **kwargs)
        monkeypatch.setattr(module, "open", guarded)


def test_d1_identity_not_export_or_location_and_mapped_heading(env, monkeypatch):
    folder, store, _ = env
    # Dormant and repeated-export copies are the SAME normalized node.
    same = _record(3, "SAME01")
    repeated = _record(4, "SUPE01")
    _write(folder, "same.json", [same])
    a = _write(folder, "repeat-a.json", [repeated])
    (folder / "repeat-copy.json").write_bytes(a.read_bytes())
    _write(folder, "repeat-b.json", [repeated], exported_at="2026-11-06T01:00:00Z")
    _write(folder, "distinct.json", [_record(50, "ARCH01")])
    _write(folder, "vault.json", [_record(60, "VALT01")], vault=True)
    # No bare memory holder may be emitted beside a recorded holder.
    cat = _build(store)
    rows = [_record(1, "DUPE01"), _record(2, "DUPE01", parent_id=_id(99)),
            {**same, "id": same["id"].replace("-", "").upper()}, repeated,
            _record(5, "ARCH01"), _record(6, "VALT01"),
            _record(99, "NOTCORE", name="mapped file", note="Path: docs/x.md"),
            _record(100, "DUPE01", **{ARCHIVE_RECORD_KEY: {"file": "not live"}})]
    _forbid_payloads(monkeypatch, folder)
    report = _report(rows, cat)
    assert report["as_of"] == {"live_epoch": 17, "catalog_id": cat.status()["catalog_id"],
                               "catalog_generation": 2, "catalog_status": "ready",
                               "archived_holders_available": True, "live_available": True}
    assert report["checked"] == {"live_cores": 5, "archived_cores": 4, "gap_files": 0}
    assert report["counts"] == {"live_live": 1, "live_archived": 1, "unverifiable": 1, "nodes": 4}
    assert [row["core"] for row in report["cores"]] == ["ARCH01", "DUPE01", "VALT01"]
    archived = report["cores"][0]["holders"][1]
    assert archived["uuid"] == _id(50)
    assert archived["file"] == "distinct.json"
    assert archived["path"] == str(folder / "distinct.json")
    assert (archived["unit_state"], archived["file_state"], archived["location_state"]) == ("current", "verified", "verified")
    assert len(report["cores"][0]["holders"]) == 2
    assert [h["mapped"] for h in report["cores"][1]["holders"]] == [None, "docs/x.md"]
    vault = report["cores"][2]["holders"][1]
    assert vault["uuid"] is None and vault["why"] == "whole-vault export"
    assert vault["file"] == "vault.json"
    assert ap_duplicates_line(report) == (
        "AP-ID duplicates: 2 AP-ID(s) on 4 nodes (1 live·live, 1 live·archived) · "
        "checked 5 live against 4 archived · detail='full' lists them · 1 unverifiable")


def test_d1_normalized_live_aliases_and_archived_representative(env):
    folder, store, _ = env
    record = _record(20, "ARCH01")
    _write(folder, "z.json", [record])
    _write(folder, "a.json", [record], exported_at="2026-11-06T01:00:00Z")
    cat = _build(store)
    representatives = sorted(cat.by_core("ARCH01")["holders"]["records"], key=lambda r: r["unit"]["unit_key"])
    live = _record(0xabc, "ARCH01")
    alias = {**live, "id": live["id"].replace("-", "").upper()}
    report = _report([alias, live], cat)
    assert report["counts"] == {"live_live": 0, "live_archived": 1, "unverifiable": 0, "nodes": 2}
    holders = report["cores"][0]["holders"]
    assert len(holders) == 2
    assert holders[1]["unit_key"] == representatives[0]["unit"]["unit_key"]
    assert holders[1]["file"] == representatives[0]["unit"]["primary_file"]


@pytest.mark.parametrize("state", ["unreadable", "missing", "retired"])
def test_d1_nonverified_and_memory_only_provenance_matches_provider(env, monkeypatch, state):
    folder, store, path = env
    _write(folder, "a.json", [_record(20, "ARCH01")])
    cat = _build(store)
    key = cat.by_core("ARCH01")["holders"]["records"][0]["unit"]["unit_key"]
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE location SET state=?, reason='location reason'", (state,))
        conn.execute("UPDATE file SET state=?, reason='file reason'", (state,))
    _forbid_payloads(monkeypatch, folder)
    source_keys = ("file", "path", "file_state", "reason", "location_state", "location_reason")
    with cat.read_decision() as read:
        expected = read.holder_source(key)["source"]
    report = _report([_record(1, "ARCH01")], cat)
    holder = report["cores"][0]["holders"][1]
    assert {k: holder[k] for k in source_keys} == expected
    assert holder["unit_state"] == "unreadable"
    # Remove facts but keep append-only memory. Its original file/date are
    # provenance, not a new identity or evidence today's file has the core.
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM record")
        conn.execute("DELETE FROM location")
        conn.execute("DELETE FROM unit")
    report = _report([_record(1, "ARCH01")], cat)
    assert report["counts"] == {"live_live": 0, "live_archived": 0, "unverifiable": 1, "nodes": 0}
    holder = report["cores"][0]["holders"][1]
    assert holder["uuid"] is None and holder["unit_key"] is None
    assert holder["why"] == "record no longer catalogued"
    assert holder["first_seen_file"] == "a.json" and holder["first_seen_at"]
    assert holder["file_state"] == state and holder["reason"] == "file reason"
    assert holder["location_state"] is holder["location_reason"] is None
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM file")
    holder = _report([_record(1, "ARCH01")], cat)["cores"][0]["holders"][1]
    assert all(holder[k] is None for k in source_keys)
    assert holder["first_seen_file"] == "a.json" and holder["first_seen_at"]


def test_d1_record_with_no_locations_uses_memory_provenance(env, monkeypatch):
    folder, store, path = env
    _write(folder, "a.json", [_record(20, "ARCH01")])
    cat = _build(store)
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM location")
    _forbid_payloads(monkeypatch, folder)
    holder = _report([_record(1, "ARCH01")], cat)["cores"][0]["holders"][1]
    assert holder["uuid"] == _id(20) and holder["file"] == "a.json"
    assert holder["first_seen_file"] == "a.json" and holder["first_seen_at"]
    assert holder["location_state"] is None
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM file")
    holder = _report([_record(1, "ARCH01")], cat)["cores"][0]["holders"][1]
    assert holder["path"] is holder["file_state"] is None
    assert holder["first_seen_file"] == "a.json" and holder["first_seen_at"]


def test_d1_archive_only_duplicates_and_noncores_are_not_reported(env):
    folder, store, _ = env
    _write(folder, "a.json", [_record(20, "ONLY01")])
    _write(folder, "b.json", [_record(21, "ONLY01")])
    cat = _build(store)
    rows = [_record(1, "ODDS-A"), _record(2, "ODDS-A"),
            _record(3, "not core", name="citation [ap:ABC123] ordinary name"),
            _record(4, "not core", name="[ap:AB] ordinary name")]
    report = _report(rows, cat)
    assert report["checked"]["live_cores"] == 0
    assert report["cores"] == [] and report["counts"]["nodes"] == 0


def test_d1_case_insensitive_ap_prefix_counts_as_core(env):
    """K4 ([ap:1F7P1E]): leading AP-ID matching is case-insensitive on the prefix."""
    folder, store, _ = env
    _write(folder, "a.json", [_record(20, "ABC123")])
    cat = _build(store)

    # Single uppercase-prefix live node counts as core ABC123 and collides with archive.
    live_upper = _record(3, "upper", name="[AP:ABC123] ordinary name")
    report = _report([live_upper], cat)
    assert report["checked"]["live_cores"] == 1
    assert report["counts"] == {"live_live": 0, "live_archived": 1, "unverifiable": 0, "nodes": 2}
    assert report["cores"][0]["core"] == "ABC123"

    # Uppercase and lowercase leading prefixes share one canonical core and collide live-live.
    live_lower = _record(4, "lower", name="[ap:abc123] matching lowercase")
    report_both = _report([live_upper, live_lower], cat)
    assert report_both["checked"]["live_cores"] == 1
    assert report_both["counts"] == {"live_live": 1, "live_archived": 0, "unverifiable": 0, "nodes": 3}
    assert report_both["cores"][0]["core"] == "ABC123"


def test_d2_caps_exact_counts_crops_and_projection_reuse(env, monkeypatch):
    folder, store, _ = env
    live, archived = [], []
    for index in range(60):
        core = f"CAP{index:03d}"
        live.append(_record(index + 1, core, name=f"[ap:{core}] " + "L" * 120))
        archived.extend(_record(1000 + index * 11 + n, core, name=f"[ap:{core}] " + "A" * 120)
                        for n in range(11))
    # One unit with 11 distinct archived identities per live core.
    for record in archived[1:]:
        record["parent_id"] = archived[0]["id"]
    _write(folder, "many.json", archived)
    cat = _build(store)
    _forbid_payloads(monkeypatch, folder)
    calls = []
    real = CatalogRead.holder_source
    def source(read, unit_key, **kwargs):
        calls.append((unit_key, kwargs.get("first_seen_file")))
        return real(read, unit_key, **kwargs)
    monkeypatch.setattr(CatalogRead, "holder_source", source)
    report = _report(live, cat)
    assert report["counts"] == {"live_live": 0, "live_archived": 60, "unverifiable": 0, "nodes": 720}
    assert report["checked"]["live_cores"] == report["checked"]["archived_cores"] == 60
    assert len(report["cores"]) == 50 and report["truncated"] == 10
    assert all(len(row["holders"]) == 10 for row in report["cores"])
    assert all(len(h["name"]) == 80 and h["name"].endswith("…") for row in report["cores"] for h in row["holders"])
    assert len(calls) == 1  # shared unit projected once, not 450 or 660 times
    calls.clear()
    report = _report(live, cat, max_cores=1, max_holders=1)
    assert len(report["cores"]) == 1 and report["truncated"] == 59
    assert calls == []  # archive holders exist but none is emitted


def test_d2_writer_commit_between_s4_and_source_keeps_generation(env, monkeypatch):
    folder, store, _ = env
    _write(folder, "a.json", [_record(20, "ARCH01")])
    cat = _build(store)
    key = cat.by_core("ARCH01")["holders"]["records"][0]["unit"]["unit_key"]
    real = CatalogRead.by_core
    committed = []
    def between(read, core):
        answer = real(read, core)
        if not committed:
            cat.report_changed(key, "a.json")  # real owner transaction/commit
            committed.append(True)
        return answer
    monkeypatch.setattr(CatalogRead, "by_core", between)
    report = _report([_record(1, "ARCH01")], cat)
    assert committed
    assert report["as_of"]["catalog_generation"] == 2
    holder = report["cores"][0]["holders"][1]
    assert holder["file_state"] == holder["location_state"] == "verified"
    assert cat.status()["generation"] == 3
    newer = _report([_record(1, "ARCH01")], cat)
    assert newer["as_of"]["catalog_generation"] == 3
    assert newer["as_of"]["catalog_id"] == report["as_of"]["catalog_id"]
    holder = newer["cores"][0]["holders"][1]
    assert holder["file_state"] == holder["location_state"] == "unreadable"


@pytest.mark.parametrize("status", ["building", "failed"])
def test_d3_unavailable_catalog_keeps_live_only_account(env, monkeypatch, status):
    folder, store, _ = env
    _write(folder, "a.json", [_record(20, "ARCH01")])
    cat = store.sync_catalog()
    if status == "failed":
        cat._failure(OSError("isolated runtime denied"))
    def forbidden(*args, **kwargs):
        raise AssertionError("unavailable holders were projected")
    monkeypatch.setattr(CatalogRead, "holder_source", forbidden)
    rows = [_record(1, "DUPE01"), _record(2, "DUPE01"), _record(3, "ARCH01")]
    if status == "building":
        report = _report(rows, cat)
    else:
        async def body():
            with _pinned(rows) as client:
                async with cache_operation_boundary(client, "duplicates"):
                    return server._archives_ap_duplicate_report(server._anchor_cache_by_id(), catalog_read=cat.status())
        report = asyncio.run(body())
    assert report["as_of"]["catalog_status"] == status
    assert report["as_of"]["archived_holders_available"] is False
    assert report["counts"] == {"live_live": 1, "live_archived": 0, "unverifiable": 0, "nodes": 2}
    assert [r["core"] for r in report["cores"]] == ["DUPE01"]
    assert ap_duplicates_line(report).endswith(f" · archived AP-IDs unavailable: catalog {status}")


def test_d3_memory_only_building_is_not_an_empty_holder_set(env, monkeypatch):
    folder, store, path = env
    _write(folder, "a.json", [_record(20, "ARCH01")])
    cat = _build(store)
    cat.close()
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE meta SET value='0' WHERE key='schema_version'")
    assert cat.open() == "building"
    assert cat.by_core("ARCH01")["reserved"]
    assert cat.by_core("ARCH01")["holders"] is None
    monkeypatch.setattr(CatalogRead, "holder_source", lambda *a, **k: pytest.fail("building source"))
    report = _report([_record(1, "ARCH01")], cat)
    assert report["checked"]["archived_cores"] == 1
    assert report["as_of"]["catalog_generation"] == 1
    assert report["as_of"]["archived_holders_available"] is False
    assert report["cores"] == []
    assert "archived AP-IDs unavailable: catalog building" in ap_duplicates_line(report)


def test_d3_gap_and_live_unavailable_suffix_order(env):
    folder, store, _ = env
    (folder / "gap.json").write_text("{", encoding="utf-8")
    cat = _build(store)
    with cat.read_decision() as read:
        report = server._archives_ap_duplicate_report(None, catalog_read=read)
    assert report["as_of"]["live_epoch"] is None
    assert report["checked"]["gap_files"] == 1
    assert ap_duplicates_line(report) == (
        "AP-ID duplicates: none · checked 0 live against 0 archived · "
        "1 archive file(s) never read, their AP-IDs unknown · live cache unavailable")
    report["counts"]["unverifiable"] = 1
    report["as_of"].update(catalog_status="failed", archived_holders_available=False)
    assert ap_duplicates_line(report).endswith(
        " · 1 unverifiable · 1 archive file(s) never read, their AP-IDs unknown · "
        "archived AP-IDs unavailable: catalog failed · live cache unavailable")


def test_d3_ready_envelope_with_unavailable_holders_is_honest(env, monkeypatch):
    folder, store, _ = env
    cat = _build(store)
    real = CatalogRead.by_core
    def unavailable(read, core):
        return {**real(read, core), "holders": None, "holders_available": False}
    monkeypatch.setattr(CatalogRead, "by_core", unavailable)
    report = _report([_record(1, "DUPE01"), _record(2, "DUPE01")], cat)
    assert report["counts"]["live_live"] == 1
    assert not report["as_of"]["archived_holders_available"]
    assert ap_duplicates_line(report).endswith(" · archived AP-IDs unavailable: catalog ready")
