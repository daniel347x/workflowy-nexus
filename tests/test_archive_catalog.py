"""C-1 / W1-U1 catalog witnesses on private, format-authority fixtures.

No live archive operations. Interleavings pause real transactions rather than
simulating a sequence of separate calls. The loader's refusal/live derivation
and allocator/resolver migrations belong to U2/U3/U4, not these tests.
"""

from __future__ import annotations

import asyncio
import builtins
import contextvars
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from workflowy_mcp.archive_catalog import CatalogFailed, CatalogNotReady
from workflowy_mcp.archive_store import ArchiveStore, _archive_nest
from workflowy_mcp.node_archive import build_archive_document, nodes_sha256, serialize_archive, with_mount_parent

ROOT = "ffffffff-ffff-ffff-ffff-ffffffffffff"
CHILD = "00000000-0000-0000-0000-000000000001"
SECOND = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
EXPORTED_AT = "2026-11-06T00:00:00Z"


def _record(id=ROOT, name="[ap:PLANv2] root", parent=None, priority=0):
    return {"id": id, "name": name, "parent_id": parent, "priority": priority, "note": "not in catalog"}


def _document(rows=None, root=ROOT, exported_at=EXPORTED_AT):
    return build_archive_document(
        rows or [_record(), _record(CHILD, "[ap:CANDReq] child", ROOT)],
        nest=_archive_nest, node_id=root, name=None, description=None,
        exported_at=exported_at,
        source_cache={"epoch_number": 1, "epoch_id": "catalog-fixture", "adopted_sequence": 1},
    )


def _write(folder, name="a.json", document=None):
    path = folder / name
    path.write_bytes(serialize_archive(document or _document()).encode("utf-8"))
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
    catalog = store.sync_catalog()
    assert catalog.status()["status"] == "building"
    assert catalog.build_in_background() == "ready"
    return catalog


def _key(catalog):
    return catalog.inventory()["units"][0]["unit_key"]


def _cores(catalog):
    with catalog.read_decision() as read:
        return {row[0] for row in read.conn.execute("SELECT core FROM core_memory")}


def _legacy_unit_conversion(read, row):
    """Test-only bf2d76b conversion oracle, not another production provider."""
    unit = dict(row)
    for key in ("root_ids", "ap_cores", "block", "superseded_by"):
        unit[key] = json.loads(unit[key]) if unit[key] else ([] if key == "superseded_by" else None)
    locations = [dict(r) for r in read.conn.execute(
        "SELECT * FROM location WHERE unit_id=? ORDER BY file, byte_offset", (unit["unit_id"],))]
    for loc in locations:
        loc.pop("unit_id")
        loc["file_row"] = dict(read.conn.execute("SELECT * FROM file WHERE name=?", (loc["file"],)).fetchone())
    primary = next((loc for loc in locations if loc["state"] == "verified"), None)
    unit["stored_state"] = "superseded" if unit["superseded_by"] else ("current" if primary else "unreadable")
    unit["effective_parent"] = primary["mount_parent_id"] if primary and primary["mount_parent_id"] else unit["source_parent_id"]
    unit["primary_file"] = primary["file"] if primary else None
    unit["locations"] = locations
    unit.pop("unit_id")
    return unit


def _legacy_summary_conversion(read, row):
    unit = _legacy_unit_conversion(read, row)
    return {key: unit[key] for key in (
        "unit_key", "stored_state", "structural_kind", "caller_label", "logical_root_id",
        "exported_at", "root_ids", "effective_parent", "primary_file")}


def _legacy_record_conversion(read, sql, params):
    result = []
    for row in read.conn.execute(sql, params):
        record = dict(row)
        uid = record.pop("unit_id")
        record.pop("id_norm", None)
        record.pop("payload_ordinal", None)
        record["unit"] = _legacy_summary_conversion(read, read.conn.execute("SELECT * FROM unit WHERE unit_id=?", (uid,)).fetchone())
        result.append(record)
    return result


@pytest.mark.parametrize("state,superseded,empty_roots", [
    ("verified", None, False), ("unreadable", "[]", False),
    ("missing", '["newer-unit"]', False), ("retired", None, True),
    ("verified", '["newer-unit"]', False),
])
def test_summary_factoring_s1_s5_equivalence_to_bf2d76b(env, monkeypatch, state, superseded, empty_roots):
    """Exact logical answers against original conversions, including ordering/nulls."""
    folder, store, path = env
    a = _write(folder)
    (folder / "z.json").write_bytes(a.read_bytes())
    _write(folder, "vault.json", _document([_record(SECOND)], root=None))
    cat = _build(store)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE location SET state=?, reason='location reason' WHERE file='a.json'", (state,))
        conn.execute("UPDATE location SET mount_parent_id=? WHERE file='z.json'", (SECOND,))
        conn.execute("UPDATE unit SET superseded_by=?", (superseded,))
        if empty_roots:
            conn.execute("UPDATE unit SET root_ids=''")
    with cat.read_decision() as read:
        unit_rows = read.conn.execute("SELECT * FROM unit ORDER BY unit_key").fetchall()
        for row in unit_rows:
            assert read._unit(row) == _legacy_unit_conversion(read, row)
            assert read._summary(row) == _legacy_summary_conversion(read, row)
        def answers():
            return [read.status(), read.by_id(ROOT), read.by_prefix("f", 10),
                    read.by_core("PLANV2"), read.by_core("ABSENT"),
                    *[read.unit(row["unit_key"]) for row in unit_rows],
                    *[read.holder_source(row["unit_key"]) for row in unit_rows]]
        delivered = answers()
        with monkeypatch.context() as patch:
            patch.setattr(read, "_unit", lambda row: _legacy_unit_conversion(read, row))
            patch.setattr(read, "_summary", lambda row: _legacy_summary_conversion(read, row))
            patch.setattr(read, "_rows", lambda sql, params: _legacy_record_conversion(read, sql, params))
            assert answers() == delivered


def test_summary_does_not_decode_or_fetch_discarded_fields(env, monkeypatch):
    """Discriminating mechanism witness: same answers without wide JSON/file reads."""
    import workflowy_mcp.archive_catalog as module

    folder, store, path = env
    _write(folder)
    cat = _build(store)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE unit SET block=?", (json.dumps({"unused": "large field " * 10000}),))
    with cat.read_decision() as read:
        row = read.conn.execute("SELECT * FROM unit").fetchone()
        expected = _legacy_summary_conversion(read, row)
        unused = {row["block"], row["ap_cores"]}
        loads = module.json.loads
        decoded, statements = [], []
        def counted(text, *args, **kwargs):
            decoded.append(text)
            return loads(text, *args, **kwargs)
        monkeypatch.setattr(module.json, "loads", counted)
        read.conn.set_trace_callback(statements.append)
        try:
            assert read.by_id(ROOT)["rows"][0]["unit"] == expected
            assert not unused.intersection(decoded)
            assert not any("SELECT * FROM unit WHERE unit_id=" in sql or "SELECT * FROM file" in sql for sql in statements)
            decoded.clear()
            assert read.holder_source(row["unit_key"])["source"]["file"] == "a.json"
            assert decoded == []
            # Full unit/S5 still decodes and exposes the exact stored JSON.
            assert read.unit(row["unit_key"])["unit"]["block"] == loads(row["block"])
            assert unused.issubset(decoded)
        finally:
            read.conn.set_trace_callback(None)


def test_summary_factoring_keeps_unavailable_and_failed_semantics(env, monkeypatch):
    folder, store, _ = env
    _write(folder)
    cat = store.sync_catalog()
    with cat.read_decision() as read:
        assert read.status()["status"] == "building"
        assert read.by_core("PLANV2")["holders"] is None
        for call in (lambda: read.by_id(ROOT), lambda: read.by_prefix("f", 2),
                     lambda: read.unit("missing"), lambda: read.holder_source(None)):
            with pytest.raises(CatalogNotReady):
                call()
    cat._failure(OSError("isolated runtime failure"))
    assert cat.status()["status"] == "failed"
    with pytest.raises(CatalogFailed):
        with cat.read_decision():
            pytest.fail("failed catalog supplied a reader")


def test_schema_payload_order_reopen_and_zero_archive_opens_k2_k8_k15(env, monkeypatch):
    folder, store, path = env
    # Root first, then siblings by priority: the opposite of normalized UUIDs.
    doc = _document([_record(), _record(SECOND, "second", ROOT, 0), _record(CHILD, "child", ROOT, 10)])
    original = [row["id"] for row in doc["nodes"]]
    _write(folder, document=doc)
    cat = _build(store)
    key = _key(cat)
    assert original != sorted(original)
    assert [r["id"] for r in cat.unit(key)["unit"]["records"]] == original
    with cat.read_decision() as read:
        assert read.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert [r[1] for r in read.conn.execute("PRAGMA table_info(record)")][-1] == "payload_ordinal"
        assert read.conn.execute("SELECT COUNT(*) FROM record").fetchone()[0] == len(original)
        assert "note" not in {r[1] for r in read.conn.execute("PRAGMA table_info(record)")}
    cat.close()
    reopened = ArchiveStore(folder_provider=lambda: str(folder), catalog_path=path).catalog
    assert reopened.open() == "ready"
    real_open = builtins.open
    def forbid(file, *args, **kwargs):
        if str(file).startswith(str(folder)):
            raise AssertionError("catalog read opened an archive")
        return real_open(file, *args, **kwargs)
    monkeypatch.setattr(builtins, "open", forbid)
    moved = folder.with_name("moved")
    folder.rename(moved)
    assert reopened.status()["generation"] == 2
    assert reopened.by_id(ROOT.upper())["rows"][0]["id"] == ROOT
    for length in range(1, 33):
        assert reopened.by_prefix(ROOT.replace("-", "")[:length], 1)["count"] == 1
    assert reopened.by_core("PLANV2")["reserved"]
    assert [r["id"] for r in reopened.unit(key)["unit"]["records"]] == original
    assert reopened.read_plan(key)["plan"]["path"].endswith("a.json")
    assert reopened.parts_of(ROOT)["units"] == []
    assert reopened.inventory()["files"][0]["name"] == "a.json"
    reopened.close()


def test_fresh_cores_match_old_grammar_including_vault_k1_k6_k12(env):
    folder, store, _ = env
    names = ["[ap:PLANv2]", "[ap:PLANv2D]", "[ap:CANDReq]", "[ap:ALZSPINE]",
             "[ap:ABCDEFG]", "[ap:ABCDEFGH]", "[ap:ABCDEFGHI]", "[ap:ODDS-A]", "[ap:ODDS-Q]"]
    rows = [_record(f"{i:08x}-0000-0000-0000-000000000000", name) for i, name in enumerate(names)]
    _write(folder, document=_document(rows, root=None))
    cat = _build(store)
    assert _cores(cat) == set(store.all_ap_cores()) == {
        "PLANV2", "PLANV2D", "CANDREQ", "ALZSPINE", "ABCDEFG", "ABCDEFGH", "ABCDEFGHI"}
    assert cat.by_core("PLANV2")["holders"]["vaults"]
    assert not cat.by_core("ODDS-A")["reserved"]
    assert cat.status()["counts"]["records"] == 0
    assert cat.by_id(rows[0]["id"])["rows"] == []
    assert cat.unit(_key(cat))["unit"]["record_count"] == len(rows)


def test_unchanged_startup_and_pass_zero_open_zero_parse_t1_t2(env, monkeypatch):
    folder, store, path = env
    _write(folder)
    cat = _build(store)
    cat.close()
    fresh = ArchiveStore(folder_provider=lambda: str(folder), catalog_path=path)
    def fail(*args, **kwargs):
        raise AssertionError("unchanged catalog-only pass read an archive")
    monkeypatch.setattr(fresh, "_parse_file", fail)
    real_open = builtins.open
    def spy(file, *args, **kwargs):
        if str(file).startswith(str(folder)):
            fail()
        return real_open(file, *args, **kwargs)
    monkeypatch.setattr(builtins, "open", spy)
    assert fresh.sync_catalog().status()["generation"] == 2
    fresh.sync_catalog()
    assert fresh.catalog.status()["generation"] == 2
    fresh.catalog.close()


def test_damage_missing_rename_restore_core_memory_k3(env):
    folder, store, _ = env
    path = _write(folder)
    data = path.read_bytes()
    cat = _build(store)
    key = _key(cat)
    generation = 2
    for operation, state in [(lambda: path.write_bytes(b"{"), "unreadable"),
                             (path.unlink, "unreadable"),
                             (lambda: path.write_bytes(data), "current")]:
        operation()
        store.sync_catalog()
        generation += 1
        assert cat.status()["generation"] == generation
        assert cat.unit(key)["unit"]["stored_state"] == state
        assert cat.by_core("PLANV2")["reserved"]
    path.rename(folder / "renamed.json")
    store.sync_catalog()
    assert _key(cat) == key
    assert [f["name"] for f in cat.inventory()["files"]] == ["renamed.json"]


@pytest.mark.parametrize("version", [0, 2])
def test_schema_rebuild_carries_memory_then_scratch_reports_loss_t11_k4(env, version):
    folder, store, path = env
    file = _write(folder)
    cat = _build(store)
    original_cores = _cores(cat)
    old_id = cat.status()["catalog_id"]
    cat.close()
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(version),))
    file.write_text("truncated")
    fresh = ArchiveStore(folder_provider=lambda: str(folder), catalog_path=path)
    rebuilt = _build(fresh)
    assert rebuilt.status()["catalog_id"] != old_id
    assert _cores(rebuilt) == original_cores
    assert rebuilt.status()["memory"]["memory_carried"]
    assert rebuilt.status()["memory"]["gaps"][0]["file"] == file.name
    assert not path.with_name("archive_catalog.previous.sqlite3").exists()
    rebuilt.close()
    path.unlink()
    fresh = ArchiveStore(folder_provider=lambda: str(folder), catalog_path=path)
    restarted = _build(fresh)
    assert _cores(restarted) == set()
    assert not restarted.status()["memory"]["memory_carried"]
    assert restarted.status()["memory"]["gaps"]
    assert "cannot be known" in restarted.status()["memory"]["report"]
    restarted.close()


@pytest.mark.parametrize("garbage", [b"not a database", b"SQLite format 3\x00" + b"\x00" * 80])
def test_damaged_database_restarts_and_deletes_aside_t12(env, garbage):
    folder, store, path = env
    _write(folder)
    path.parent.mkdir()
    path.write_bytes(garbage)
    cat = _build(store)
    assert cat.by_core("PLANV2")["reserved"]
    assert not path.with_name("archive_catalog.damaged.sqlite3").exists()


def test_same_call_parse_reuse_and_hand_drop_t4(env, monkeypatch):
    folder, store, _ = env
    cat = _build(store)
    _write(folder)
    calls = []
    parse = store._parse_file
    def counted(*args):
        calls.append(args[0])
        return parse(*args)
    monkeypatch.setattr(store, "_parse_file", counted)
    assert "PLANV2" in store.all_ap_cores()
    assert len(calls) == 1
    assert cat.by_core("PLANV2")["reserved"]


def test_build_memory_only_snapshot_lock_and_nonblocking_pass_t6_k10(env, monkeypatch):
    folder, store, path = env
    _write(folder)
    cat = _build(store)
    cat.close()
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE meta SET value='0' WHERE key='schema_version'")
    cat.open()
    entered, release = threading.Event(), threading.Event()
    verify = cat._verify
    caller = contextvars.ContextVar("catalog-caller", default=None)
    def paused(*args):
        assert caller.get() is None
        assert cat._writer_lock.locked()
        entered.set()
        assert release.wait(10)
        return verify(*args)
    monkeypatch.setattr(cat, "_verify", paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(contextvars.Context().run, cat.build_in_background)
        try:
            assert entered.wait(10)
            assert cat.sync(store._list_folder(str(folder)), folder=str(folder)) == "building"
            with cat.read_decision() as decision:
                assert decision.status()["generation"] == 1
                assert decision.by_core("PLANV2")["reserved"]
                assert decision.by_core("PLANV2")["holders"] is None
                assert decision.by_core("PLANV2")["holders_available"] is False
                for call in (lambda: decision.by_id(ROOT), lambda: decision.by_prefix("f", 1),
                              lambda: decision.unit("key"), lambda: decision.read_plan("key"),
                              lambda: decision.parts_of(ROOT), decision.inventory,
                              lambda: decision.holder_source("key", first_seen_file="a.json")):
                    with pytest.raises(CatalogNotReady):
                        call()
                release.set()
                assert future.result(timeout=10) == "ready"
                assert decision.status()["generation"] == 1
                assert decision.status()["status"] == "building"
        finally:
            release.set()
    assert cat.status()["generation"] == 2
    assert cat.by_core("PLANV2")["holders_available"]


@pytest.mark.parametrize("state", ["unreadable", "missing", "retired"])
def test_holder_source_verified_first_then_nonverified_file_and_offset(env, monkeypatch, state):
    """U3 projection reuses file/location conversion, not S5 records/read plans."""
    from workflowy_mcp.archive_catalog import CatalogRead

    folder, store, path = env
    a = _write(folder, "a.json")
    (folder / "z.json").write_bytes(a.read_bytes())
    cat = _build(store)
    key = _key(cat)
    # Future pack-like fixture: one verified file with an unreadable location.
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE location SET state=?, reason='location damaged' WHERE file='a.json'", (state,))
    monkeypatch.setattr(CatalogRead, "unit", lambda *a, **k: pytest.fail("S5 records reconstructed"))
    with cat.read_decision() as read:
        source = read.holder_source(key)
        assert set(source) == {"catalog_id", "generation", "status", "source"}
        assert source["source"] == {"file": "z.json", "path": str(folder / "z.json"),
                                    "file_state": "verified", "reason": "",
                                    "location_state": "verified", "location_reason": ""}
    # No verified location: explanation uses a.json but does NOT call it
    # readable, nor relabel the verified pack file with its location's state.
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE location SET state=?, reason='later location' WHERE file='z.json'", (state,))
        conn.execute("INSERT INTO location SELECT unit_id, file, container, 7, byte_length, bytes_sha256, mount_parent_id, state, 'later offset' FROM location WHERE file='a.json'")
    with cat.read_decision() as read:
        source = read.holder_source(key)["source"]
        assert source == {"file": "a.json", "path": str(folder / "a.json"), "file_state": "verified", "reason": "",
                          "location_state": state, "location_reason": "location damaged"}
        assert read.read_plan(key)["plan"] is None


@pytest.mark.parametrize("state", ["unreadable", "missing", "retired"])
def test_holder_source_memory_file_fallback_and_absent_row(env, monkeypatch, state):
    from workflowy_mcp.archive_catalog import CatalogRead

    folder, store, path = env
    _write(folder)
    cat = _build(store)
    key = _key(cat)
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM location")
        conn.execute("DELETE FROM record")
        conn.execute("DELETE FROM unit")
        conn.execute("UPDATE file SET state=?, reason='file reason'", (state,))
    monkeypatch.setattr(CatalogRead, "unit", lambda *a, **k: pytest.fail("S5 records reconstructed"))
    with cat.read_decision() as read:
        assert read.holder_source(key)["source"] is None
        source = read.holder_source(key, first_seen_file="a.json")
        assert source["source"] == {"file": "a.json", "path": str(folder / "a.json"),
                                    "file_state": state, "reason": "file reason",
                                    "location_state": None, "location_reason": None}
        assert source["generation"] == read.by_core("PLANV2")["generation"] == read.status()["generation"]
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM file")
    with cat.read_decision() as read:
        assert read.holder_source(None, first_seen_file="a.json")["source"] is None
        assert read.by_core("PLANV2")["reserved"]


def test_background_schedule_uses_empty_context_returns_before_build_t6(env, monkeypatch):
    folder, store, _ = env
    _write(folder)
    cat = store.sync_catalog()
    entered, release = threading.Event(), threading.Event()
    actual = cat._verify
    def paused(*args):
        entered.set()
        assert release.wait(10)
        return actual(*args)
    monkeypatch.setattr(cat, "_verify", paused)
    async def exercise():
        cat.start_background_build()
        # Yield to the scheduled data worker, not to completion of the build.
        await asyncio.to_thread(entered.wait, 10)
        assert cat.status()["status"] == "building"
        assert not cat._background_task.done()
        release.set()
        await cat._background_task
    asyncio.run(exercise())
    assert cat.status()["status"] == "ready"


def test_one_pass_three_files_one_generation_and_commit_spanning_reader_k10(env):
    folder, store, _ = env
    _write(folder)
    cat = _build(store)
    with cat.read_decision() as decision:
        before = decision.status()
        for i in range(3):
            _write(folder, f"new-{i}.json", _document([_record(f"{i:08x}", f"[ap:NEW{i}] new")], root=f"{i:08x}"))
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(store.sync_catalog).result(timeout=10)
        assert decision.status() == before
        assert decision.by_core("NEW0")["reserved"] is False
    assert cat.status()["generation"] == before["generation"] + 1
    assert cat.by_core("NEW0")["reserved"]


def test_e6_unchanged_stat_reverification_t15_k11(env):
    folder, store, _ = env
    path = _write(folder)
    data, stat = path.read_bytes(), path.stat()
    cat = _build(store)
    key = _key(cat)
    # Change a name, not metadata outside nodes: hash verification must fail.
    damaged = data.replace(b" root", b" r00t")
    assert len(damaged) == len(data) and damaged != data
    path.write_bytes(damaged)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert cat.report_changed(key, path.name)
    assert cat.status()["generation"] == 3
    assert cat.read_plan(key)["state"] == "unreadable"
    store.sync_catalog()
    assert cat.status()["generation"] == 4
    assert cat.read_plan(key)["state"] == "unreadable"
    assert "nodes_sha256 mismatch" in cat.inventory()["files"][0]["reason"]
    path.write_bytes(data)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    cat.close()
    fresh = ArchiveStore(folder_provider=lambda: str(folder), catalog_path=cat.path)
    assert fresh.sync_catalog().read_plan(key)["state"] == "verified"
    fresh.catalog.close()


def test_transient_read_error_retried_once_per_start_t14(env, monkeypatch):
    folder, store, path = env
    archive = _write(folder)
    real_open = builtins.open
    def fail(file, *args, **kwargs):
        if str(file) == str(archive):
            raise PermissionError("injected read failure")
        return real_open(file, *args, **kwargs)
    monkeypatch.setattr(builtins, "open", fail)
    cat = _build(store)
    assert cat.inventory()["files"][0]["state"] == "unreadable"
    assert cat.status()["memory"]["gaps"]
    monkeypatch.setattr(builtins, "open", real_open)
    store.sync_catalog()
    assert cat.inventory()["files"][0]["state"] == "unreadable"
    cat.close()
    fresh = ArchiveStore(folder_provider=lambda: str(folder), catalog_path=path)
    fresh.sync_catalog()
    assert fresh.catalog.by_core("PLANV2")["reserved"]
    assert fresh.catalog.status()["memory"]["gaps"] == []
    fresh.catalog.close()


def test_mount_duplicate_and_two_exports_unit_identity_t10_k5(env):
    folder, store, _ = env
    file = _write(folder)
    before_hash = hashlib.sha256(file.read_bytes()).hexdigest()
    cat = _build(store)
    key = _key(cat)
    store.ensure_loaded()
    assert store.write_mount_parent(file.name, CHILD)["verified"]
    assert cat.status()["generation"] == 3
    unit = cat.unit(key)["unit"]
    assert unit["locations"][0]["mount_parent_id"] == CHILD
    assert unit["locations"][0]["bytes_sha256"] != before_hash
    assert "mount_parent_id" not in unit["block"]
    (folder / "copy.json").write_bytes(file.read_bytes())
    store.sync_catalog()
    assert len(cat.unit(key)["unit"]["locations"]) == 2
    _write(folder, "later.json", _document(exported_at="2026-11-06T00:00:01Z"))
    store.sync_catalog()
    assert len(cat.inventory()["units"]) == 2


def test_parse_and_transaction_faults_roll_back_f1_f2(env, monkeypatch):
    folder, store, _ = env
    _write(folder)
    cat = _build(store)
    before = cat.status()["generation"]
    _write(folder, "b.json", _document(exported_at="2026-11-06T00:00:01Z"))
    actual = cat._verify
    def parse_fault(*args):
        raise RuntimeError("F1 before install")
    monkeypatch.setattr(cat, "_verify", parse_fault)
    with pytest.raises(RuntimeError, match="F1"):
        store.sync_catalog()
    assert cat.status()["generation"] == before
    monkeypatch.setattr(cat, "_verify", actual)
    install = cat._install
    def install_fault(*args):
        install(*args)
        raise RuntimeError("F2 inside transaction")
    monkeypatch.setattr(cat, "_install", install_fault)
    with pytest.raises(RuntimeError, match="F2"):
        store.sync_catalog()
    assert cat.status()["generation"] == before
    assert len(cat.inventory()["files"]) == 1
    monkeypatch.setattr(cat, "_install", install)
    store.sync_catalog()
    assert cat.status()["generation"] == before + 1


def test_file_changed_during_verification_left_for_next_pass_f7(env, monkeypatch):
    folder, store, _ = env
    cat = _build(store)
    path = _write(folder)
    actual = cat._verify
    def changed(*args):
        fact = actual(*args)
        path.write_text("now truncated")
        return fact
    monkeypatch.setattr(cat, "_verify", changed)
    store.sync_catalog()
    assert cat.inventory()["files"] == []
    monkeypatch.setattr(cat, "_verify", actual)
    store.sync_catalog()
    assert cat.inventory()["files"][0]["state"] == "unreadable"


def test_external_sqlite_writer_failure_reports_and_retries_t13(env):
    folder, store, path = env
    cat = _build(store)
    _write(folder)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("BEGIN IMMEDIATE")
    try:
        store.sync_catalog()
        assert cat.status()["generation"] == 2
        assert "locked" in cat.status()["last_write_failed"]["reason"]
    finally:
        conn.rollback()
        conn.close()
    store.sync_catalog()
    assert cat.by_core("PLANV2")["reserved"]


def test_failed_runtime_is_typed_and_retried(env):
    _, store, path = env
    path.parent.write_text("not a directory")
    cat = store.catalog
    assert cat.open() == "failed"
    assert cat.status()["reason"]
    with pytest.raises(CatalogFailed):
        cat.by_core("PLANV2")
    path.parent.unlink()
    assert cat.open() == "building"
    assert cat.build_in_background() == "ready"


def test_one_parsed_document_at_a_time_build_and_three_file_pass_t5(env, monkeypatch):
    from workflowy_mcp import archive_store

    folder, store, _ = env
    refs = []
    parse = archive_store.parse_archive
    class Document(dict):
        pass
    def observed(*args, **kwargs):
        assert not any(ref() is not None for ref in refs), "previous parsed document still held"
        document = Document(parse(*args, **kwargs))
        refs.append(weakref.ref(document))
        return document
    monkeypatch.setattr(archive_store, "parse_archive", observed)
    for i in range(3):
        _write(folder, f"{i}.json", _document(exported_at=f"2026-11-06T00:00:0{i}Z"))
    cat = _build(store)
    assert len(refs) == 3 and all(ref() is None for ref in refs)
    for i in range(3):
        _write(folder, f"{i}.json", _document(exported_at=f"2026-11-06T00:01:0{i}Z"))
    store.sync_catalog()
    assert len(refs) == 6 and cat.status()["generation"] == 3


def test_interrupted_build_gen1_restarts_with_memory_f3(env, monkeypatch):
    folder, store, path = env
    file = _write(folder)
    cat = _build(store)
    cat.close()
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE meta SET value='0' WHERE key='schema_version'")
    cat.open()
    actual = cat._install
    def interrupted(*args):
        actual(*args)
        raise RuntimeError("F3 before generation 2 commit")
    monkeypatch.setattr(cat, "_install", interrupted)
    with pytest.raises(RuntimeError, match="F3"):
        cat.build_in_background()
    assert cat.status()["generation"] == 1
    assert cat.status()["status"] == "building"
    assert cat.by_core("PLANV2")["reserved"]
    cat.close()
    file.write_text("damaged during restart")
    fresh = ArchiveStore(folder_provider=lambda: str(folder), catalog_path=path)
    rebuilt = _build(fresh)
    assert rebuilt.by_core("PLANV2")["reserved"]
    assert rebuilt.status()["generation"] == 2
    assert not path.with_name("archive_catalog.previous.sqlite3").exists()
    rebuilt.close()


def test_interrupted_aside_publication_carries_memory_f4(env, monkeypatch):
    folder, store, path = env
    file = _write(folder)
    cat = _build(store)
    cat.close()
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE meta SET value='0' WHERE key='schema_version'")
    connect = cat._connect
    def interrupted(*args, **kwargs):
        if not path.exists():
            raise OSError("F4 after aside rename before new file")
        return connect(*args, **kwargs)
    monkeypatch.setattr(cat, "_connect", interrupted)
    assert cat.open() == "failed"
    assert path.with_name("archive_catalog.previous.sqlite3").exists()
    assert not path.exists()
    file.unlink()
    fresh = ArchiveStore(folder_provider=lambda: str(folder), catalog_path=path)
    rebuilt = _build(fresh)
    assert rebuilt.by_core("PLANV2")["reserved"]
    assert not path.with_name("archive_catalog.previous.sqlite3").exists()
    rebuilt.close()


def test_mount_catalog_failure_repaired_by_next_pass_f6(env, monkeypatch):
    folder, store, _ = env
    file = _write(folder)
    cat = _build(store)
    key = _key(cat)
    def failed(*args, **kwargs):
        raise OSError("F6 after verified mount write")
    monkeypatch.setattr(cat, "install_written_file", failed)
    assert store.write_mount_parent(file.name, CHILD)["verified"]
    assert cat.unit(key)["unit"]["locations"][0]["mount_parent_id"] is None
    store.sync_catalog()
    assert cat.unit(key)["unit"]["locations"][0]["mount_parent_id"] == CHILD


def test_folder_unavailable_preserves_facts_and_setting_change_reverifies_f11(env, tmp_path):
    folder, store, _ = env
    file = _write(folder)
    cat = _build(store)
    key, generation = _key(cat), cat.status()["generation"]
    store._folder_provider = lambda: str(tmp_path / "absent")
    store.sync_catalog()
    assert cat.status()["generation"] == generation
    assert cat.status()["folder_state"]["reason"]
    assert cat.read_plan(key)["state"] == "verified"
    other = tmp_path / "other"
    other.mkdir()
    (other / file.name).write_bytes(file.read_bytes())
    store._folder_provider = lambda: str(other)
    store.sync_catalog()
    assert cat.read_plan(key)["plan"]["path"] == str(other / file.name)
    assert cat.status()["generation"] == generation + 1


def test_catalog_list_text_and_missing_rows_t9(env):
    from workflowy_mcp.archive_texts import archives_catalog_line, archives_inventory_header
    from workflowy_mcp.server import _archives_missing_rows

    folder, store, _ = env
    file = _write(folder)
    assert "building (0 of 0 files)" in archives_catalog_line(store.catalog.status())
    cat = _build(store)
    assert "ready · generation 2 · 1 file(s) · 1 unit(s) · 2 record(s) · 2 AP core(s)" in archives_catalog_line(cat.status())
    header = archives_inventory_header("folder", None, {"total": 1, "active": 1})
    assert header == "📦 Archive folder: folder · learned never · 1 file(s): 1 active · 0 orphaned · 0 dormant · 0 superseded · 0 skipped · 0 unreadable"
    file.unlink()
    store.sync_catalog()
    with cat.read_decision() as decision:
        missing = _archives_missing_rows(decision, decision.status())
    assert missing[0]["file"] == file.name
    assert missing[0]["reserved_core_count"] == 2
    assert missing[0]["state"] == "missing"
    assert archives_catalog_line({"status": "failed", "reason": "injected"}) == "📇 Catalog: failed: injected"


def test_killed_writer_transaction_leaves_previous_generation_k10(env):
    folder, store, path = env
    _write(folder)
    cat = _build(store)
    _write(folder, "new.json", _document(exported_at="2026-11-06T00:00:01Z"))
    code = r'''
import sys
from workflowy_mcp.archive_store import ArchiveStore
store = ArchiveStore(folder_provider=lambda: sys.argv[1], catalog_path=sys.argv[2])
cat = store.catalog
cat.open()
install = cat._install
def pause(*args):
    result = install(*args)
    print("INSIDE_UNCOMMITTED_INSTALL", flush=True)
    sys.stdin.readline()
    return result
cat._install = pause
store.sync_catalog()
'''
    process = subprocess.Popen([sys.executable, "-c", code, str(folder), str(path)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        line = pool.submit(process.stdout.readline).result(timeout=10)
        assert line.strip() == "INSIDE_UNCOMMITTED_INSTALL"
        assert cat.status()["generation"] == 2
        assert len(cat.inventory()["files"]) == 1
        process.kill()
        process.communicate(timeout=10)
        assert cat.status()["generation"] == 2
        assert len(cat.inventory()["files"]) == 1
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)
        pool.shutdown(wait=True)
    store.sync_catalog()
    assert cat.status()["generation"] == 3
    assert len(cat.inventory()["files"]) == 2


@pytest.mark.skipif(os.name != "nt", reason="T8 native Windows open-handle rename is unverified in the WSL lane")
def test_windows_external_handle_blocks_rename_then_next_pass_retries_t8(env):
    import ctypes
    from ctypes import wintypes

    folder, store, path = env
    _write(folder)
    cat = _build(store)
    cat.close()
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE meta SET value='0' WHERE key='schema_version'")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.CreateFileW(str(path), 0x80000000, 0x00000001 | 0x00000002, None, 3, 0, None)
    assert handle != wintypes.HANDLE(-1).value
    try:
        assert cat.open() == "building"
        assert "rename will retry" in cat.status()["reason"]
    finally:
        kernel.CloseHandle(handle)
    assert cat.open() == "building"
    assert cat.build_in_background() == "ready"


def test_new_e6_report_during_verification_is_not_cleared_by_old_pass(env, monkeypatch):
    folder, store, _ = env
    path = _write(folder)
    cat = _build(store)
    key = _key(cat)
    # Queue one verification, then pause it after parsing and commit a newer
    # reader report in the real writer window, before the pass takes its lock.
    cat.report_changed(key, path.name)
    actual = cat._verify
    verified, release = threading.Event(), threading.Event()
    def paused(*args):
        fact = actual(*args)
        verified.set()
        assert release.wait(10)
        return fact
    monkeypatch.setattr(cat, "_verify", paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(store.sync_catalog)
        try:
            assert verified.wait(10)
            cat.report_changed(key, path.name)
        finally:
            release.set()
        future.result(timeout=10)
    assert cat.read_plan(key)["state"] == "unreadable"
    monkeypatch.setattr(cat, "_verify", actual)
    store.sync_catalog()
    assert cat.read_plan(key)["state"] == "verified"


@pytest.mark.parametrize("operation", ["resident", "startup", "install"])
def test_runtime_directory_failure_does_not_change_resident_reads(env, monkeypatch, operation):
    from workflowy_mcp import config

    folder, _, path = env
    file = _write(folder)
    attempts = []
    def failed():
        attempts.append(True)
        raise PermissionError("injected runtime directory denial")
    monkeypatch.setattr(config, "get_runtime_base_dir", failed)
    store = ArchiveStore(folder_provider=lambda: str(folder))
    if operation == "resident":
        assert "PLANV2" in store.all_ap_cores()
    elif operation == "startup":
        store.sync_catalog()
    else:
        assert store.catalog.install_written_file(file, _document(), file.read_bytes(), file.stat()) is False
    assert attempts
    assert store.catalog.status()["status"] == "failed"
    assert "runtime directory denial" in store.catalog.status()["reason"]
    with pytest.raises(CatalogFailed, match="runtime directory denial"):
        store.catalog.by_core("PLANV2")
    before = len(attempts)
    # A later unchanged resident pass retries catalog open, but still serves
    # its resident answer while the same runtime fault remains.
    assert "PLANV2" in store.all_ap_cores()
    assert len(attempts) == before + 1
    assert store.catalog.status()["status"] == "failed"
    monkeypatch.setattr(config, "get_runtime_base_dir", lambda: path.parent)
    assert "PLANV2" in store.all_ap_cores()
    assert store.catalog.status()["status"] == "building"
    assert store.catalog.status()["generation"] == 1
    assert store.catalog.build_in_background() == "ready"
    assert store.catalog.by_core("PLANV2")["reserved"]
    store.catalog.close()


def test_running_catalog_corruption_rebuilds_f10(env):
    folder, store, path = env
    _write(folder)
    cat = _build(store)
    old_id = cat.status()["catalog_id"]
    assert cat._close_readers()
    path.write_bytes(b"injected running catalog damage")
    assert cat.status()["status"] == "building"
    with pytest.raises(CatalogNotReady):
        cat.by_core("PLANV2")
    assert cat.build_in_background() == "ready"
    assert cat.by_core("PLANV2")["reserved"]
    assert cat.status()["catalog_id"] != old_id
    assert not path.with_name("archive_catalog.damaged.sqlite3").exists()


def test_build_failure_retries_only_on_next_pass_no_reload_loop(env, monkeypatch):
    folder, store, _ = env
    _write(folder)
    cat = store.sync_catalog()
    actual = cat._verify
    calls = []
    def failed(*args):
        calls.append(args)
        raise OSError("injected build failure")
    monkeypatch.setattr(cat, "_verify", failed)
    async def exercise():
        cat.start_background_build()
        await asyncio.sleep(0)
        first = cat._background_task
        await first
        await asyncio.sleep(0)
        assert cat._background_task is first
        assert len(calls) == 1
        assert cat.status()["last_write_failed"]
        assert cat.status()["status"] == "failed"
        monkeypatch.setattr(cat, "_verify", actual)
        store.sync_catalog()
        await asyncio.sleep(0)
        assert cat._background_task is not first
        await cat._background_task
    asyncio.run(exercise())
    assert cat.status()["status"] == "ready"


def test_concurrent_written_installs_cannot_restore_replaced_bytes_f12(env, monkeypatch):
    from workflowy_mcp import archive_catalog

    folder, store, _ = env
    cat = _build(store)
    first = _document()
    second = _document(exported_at="2026-11-06T00:00:01Z")
    file = _write(folder, document=first)
    first_data, first_stat = file.read_bytes(), file.stat()
    reduced, release = threading.Event(), threading.Event()
    reduce = archive_catalog.reduce_document
    main_thread = threading.get_ident()
    def paused(*args, **kwargs):
        fact = reduce(*args, **kwargs)
        if threading.get_ident() != main_thread:
            reduced.set()
            assert release.wait(10)
        return fact
    monkeypatch.setattr(archive_catalog, "reduce_document", paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(cat.install_written_file, file, first, first_data, first_stat)
        try:
            assert reduced.wait(10)
            file.write_bytes(serialize_archive(second).encode("utf-8"))
            os.utime(file, ns=(first_stat.st_atime_ns, first_stat.st_mtime_ns + 1_000_000))
            second_data, second_stat = file.read_bytes(), file.stat()
            assert cat.install_written_file(file, second, second_data, second_stat)
            generation = cat.status()["generation"]
        finally:
            release.set()
        assert future.result(timeout=10) is False
    inventory = cat.inventory()
    assert len(inventory["units"]) == 1
    assert inventory["units"][0]["exported_at"] == second["archive"]["exported_at"]
    assert cat.install_written_file(file, second, second_data, second_stat)
    assert cat.status()["generation"] == generation


def test_measurement_script_small_copy_receipt_and_module_proof(env, tmp_path):
    folder, _, _ = env
    file = _write(folder)
    before = hashlib.sha256(file.read_bytes()).hexdigest()
    script = Path(__file__).resolve().parents[1] / "scripts" / "measure_archive_catalog.py"
    output = tmp_path / "measurement"
    completed = subprocess.run([sys.executable, str(script), str(folder), str(output)],
                               capture_output=True, text=True, timeout=60)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    receipt = json.loads((output / "measurement.json").read_text())
    assert receipt["outcome"] == "ok"
    assert receipt["k1"]["equal"]
    assert receipt["inputs"]["comparison"]["unchanged"]
    assert receipt["inputs"]["summary"]["file_count"] == 1
    assert receipt["per_file"][0]["matches_parent_module"]
    assert all(row["under_checkout"] for row in receipt["modules"])
    assert receipt["projection"]["target"]["records"] == 400_000
    assert receipt["timings"]["fresh_verify_seconds"] > 0
    assert receipt["timings"]["fresh_install_seconds"] > 0
    assert receipt["artifacts"]["scratch_removed"]
    assert hashlib.sha256(file.read_bytes()).hexdigest() == before


def test_pinned_79100d25_store_loses_cores_and_cold_answers_k14(env):
    """Historical-byte probe, not an absent-new-module import witness.

    The implementer supplies `git show 79100d25:.../archive_store.py` outside
    the repo. Normal suites without that private evidence file skip this pin
    probe; no historical source copy is committed or imported via sys.path.
    """
    source = os.environ.get("NEXUS_ARCHIVE_U1_BASELINE_SOURCE")
    if not source:
        pytest.skip("K14 historical source bytes are supplied by the implementer")
    assert hashlib.sha256(Path(source).read_bytes()).hexdigest() == "17cb094086c44520e3c20a87b6fa2c895fc089d1752ef2e8bb5cf53e85d310fc"
    folder, store, _ = env
    _write(folder)
    cat = _build(store)
    code = r'''
import json, pathlib, sys, types
import workflowy_mcp
module = types.ModuleType("workflowy_mcp.archive_store")
module.__file__ = sys.argv[1]
module.__package__ = "workflowy_mcp"
sys.modules[module.__name__] = module
workflowy_mcp.archive_store = module
exec(compile(pathlib.Path(sys.argv[1]).read_bytes(), sys.argv[1], "exec"), module.__dict__)
folder = pathlib.Path(sys.argv[2])
file = folder / "a.json"
data = file.read_bytes()
store = module.ArchiveStore(folder_provider=lambda: str(folder))
before = sorted(store.all_ap_cores())
file.write_bytes(b"{")
after_damage = sorted(store.all_ap_cores())
restart = module.ArchiveStore(folder_provider=lambda: str(folder))
after_restart = sorted(restart.all_ap_cores())
file.write_bytes(data)
from workflowy_mcp.coherence.cache_view import CacheView
view = CacheView.build(epoch_number=1, epoch_id="baseline", adopted_sequence=0, nodes_export={"nodes": []})
answer_before = store.lookup(sys.argv[3], "uuid", live_view=view) is not None
moved = folder.with_name("moved-baseline")
folder.rename(moved)
try:
    answer_after = store.lookup(sys.argv[3], "uuid", live_view=view) is not None
finally:
    moved.rename(folder)
print(json.dumps({"before": before, "after_damage": after_damage,
                  "after_restart": after_restart, "answer_before": answer_before,
                  "answer_after": answer_after, "has_catalog": hasattr(store, "catalog")}))
'''
    completed = subprocess.run([sys.executable, "-c", code, source, str(folder), ROOT],
                               capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    evidence = json.loads(completed.stdout.strip().splitlines()[-1])
    assert evidence["before"] == ["CANDREQ", "PLANV2"]
    assert evidence["after_damage"] == evidence["after_restart"] == []
    assert evidence["answer_before"] is True and evidence["answer_after"] is False
    assert evidence["has_catalog"] is False
    assert cat.by_core("PLANV2")["reserved"]  # the new provider retained it


def test_all_read_surfaces_answer_with_archive_opens_forbidden_k8(env, monkeypatch):
    folder, store, _ = env
    _write(folder)
    cat = _build(store)
    key = _key(cat)
    calls = [cat.status, lambda: cat.by_id(ROOT), lambda: cat.by_prefix("f", 10),
             lambda: cat.by_core("PLANV2"), lambda: cat.unit(key),
             lambda: cat.read_plan(key), lambda: cat.parts_of(ROOT), cat.inventory]
    before = [call() for call in calls]
    folder.rename(folder.with_name("offline"))
    real_open = builtins.open
    def forbidden(file, *args, **kwargs):
        if str(file).startswith(str(folder)):
            raise AssertionError("S1-S8 opened an archive file")
        return real_open(file, *args, **kwargs)
    monkeypatch.setattr(builtins, "open", forbidden)
    assert [call() for call in calls] == before


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux address-space high-water witness")
def test_measurement_rss_uses_exec_address_space_not_parent_high_water(monkeypatch):
    import importlib.util
    from types import SimpleNamespace

    path = Path(__file__).resolve().parents[1] / "scripts" / "measure_archive_catalog.py"
    spec = importlib.util.spec_from_file_location("catalog_measurement_rss_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    read_text = Path.read_text
    def proc_status(self, *args, **kwargs):
        if str(self) == "/proc/self/status":
            return "Name: child\nVmHWM:\t256 kB\n"
        return read_text(self, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", proc_status)
    monkeypatch.setattr(module.resource, "getrusage", lambda _: SimpleNamespace(ru_maxrss=999999999))
    value, basis = module._peak_rss_bytes()
    assert value == 256 * 1024
    assert "VmHWM" in basis


@pytest.mark.parametrize("operation", ["sync", "install", "startup", "resident", "open"])
def test_building_before_memory_publication_never_takes_foreground_writer_lock(env, monkeypatch, operation):
    folder, store, _ = env
    file = _write(folder)
    cat = store.catalog
    assert cat.status()["status"] == "building"
    assert cat.status()["generation"] is None
    document, data, stat = _document(), file.read_bytes(), file.stat()
    entered, release = threading.Event(), threading.Event()
    connect = cat._connect
    def paused(*args, **kwargs):
        assert cat._writer_lock.locked()
        assert not cat._opened and not cat._published
        entered.set()
        assert release.wait(10)
        return connect(*args, **kwargs)
    monkeypatch.setattr(cat, "_connect", paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        # Pause an actual background build inside initial publication, not an
        # artificial final state or an unrelated manually held lock.
        build = pool.submit(cat.build_in_background)
        try:
            assert entered.wait(10)
            if operation == "sync":
                future = pool.submit(cat.sync, store._list_folder(str(folder)), folder=str(folder))
                assert future.result(timeout=1) == "building"
            elif operation == "install":
                future = pool.submit(cat.install_written_file, file, document, data, stat)
                assert future.result(timeout=1) is False
            elif operation == "startup":
                future = pool.submit(store.sync_catalog)
                assert future.result(timeout=1) is cat
            elif operation == "resident":
                future = pool.submit(store.all_ap_cores)
                assert "PLANV2" in future.result(timeout=1)
            else:
                future = pool.submit(cat.open)
                assert future.result(timeout=1) == "building"
            assert cat.status()["generation"] is None
        finally:
            monkeypatch.setattr(cat, "_connect", connect)
            release.set()
        assert build.result(timeout=10) == "ready"
    assert cat.status()["generation"] == 2
    assert cat.by_core("PLANV2")["reserved"]


@pytest.mark.parametrize("recovery", ["reopen", "pass"])
def test_completed_rebuild_cleanup_resumes_without_new_generation(env, monkeypatch, recovery):
    folder, store, path = env
    _write(folder)
    cat = _build(store)
    cat.close()
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE meta SET value='0' WHERE key='schema_version'")
    cat.open()
    aside = path.with_name("archive_catalog.previous.sqlite3")
    companion = Path(str(aside) + "-wal")
    companion.write_bytes(b"interrupted old aside companion")
    unlink = Path.unlink
    denied = True
    def interrupted(self, *args, **kwargs):
        if self == aside and denied:
            raise PermissionError("injected post-commit cleanup interruption")
        return unlink(self, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", interrupted)
    assert cat.build_in_background() == "ready"
    before = cat.status()
    assert before["generation"] == 2
    assert before["last_write_failed"]
    assert aside.exists() and companion.exists()
    denied = False
    if recovery == "reopen":
        cat.close()
        assert cat.open() == "ready"
    else:
        store.sync_catalog()
    assert cat.status()["catalog_id"] == before["catalog_id"]
    assert cat.status()["generation"] == before["generation"]
    assert not aside.exists() and not companion.exists()
    assert cat.by_core("PLANV2")["reserved"]
