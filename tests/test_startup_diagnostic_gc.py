"""Portable U08 filesystem and saved installed-startup detector controls.

Only the separately selected native lane supplies Windows sharing, directory
ACL and actual unchanged-lifespan proof. Saved checks never become a fresh run.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from workflowy_mcp import broker_protocol as bp, config, server as srv


@pytest.fixture
def roots(monkeypatch, tmp_path):
    runtime = tmp_path / "runtime"
    paths = SimpleNamespace(cartographer_jobs_dir=str(tmp_path / "jobs"),
                            cartographer_file_refresh_dir=str(tmp_path / "custom-f12"))
    cfg = SimpleNamespace(paths=paths, retention=SimpleNamespace(carto_job_max_age_seconds=3600))
    monkeypatch.delenv("WORKFLOWY_MCP_TEST_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(config, "_portable_state_home", lambda: tmp_path / "state")
    # Runtime fallback is _portable_state_home()/workflowy-mcp.
    runtime = tmp_path / "state" / "workflowy-mcp"
    monkeypatch.setattr(config, "get_server_config", lambda: cfg)
    monkeypatch.setattr(srv, "get_server_config", lambda: cfg)
    monkeypatch.setenv("WORKFLOWY_LOG_DIR", str(tmp_path / "central"))
    monkeypatch.setenv("WORKFLOWY_FILE_LOGGING", "1")
    monkeypatch.setenv("WORKFLOWY_LOG_RETENTION_DAYS", "7")
    monkeypatch.setenv("WORKFLOWY_BROKER_LOG_MAX_BYTES", "100")
    monkeypatch.setattr(bp, "_default_log_dir", lambda: str(tmp_path / "old-central"))
    monkeypatch.setattr(srv, "_carto_gc_protection", lambda: frozenset())
    monkeypatch.setattr(srv, "_carto_gc_paths", lambda ids: frozenset())
    monkeypatch.setattr(srv, "_get_carto_file_refresh_dir", lambda: paths.cartographer_file_refresh_dir)
    return bp._diagnostic_path_roots()


def seed(path, *, old=True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"useful evidence\n")
    stamp = time.time() - (30 * 86400 if old else 60)
    os.utime(path, (stamp, stamp))
    return path


def job(base, status, *, jid="fixture", corrupt=False):
    path = Path(base) / f"20260101-000000_{jid}.json"
    seed(path)
    path.write_text("broken" if corrupt else json.dumps({
        "id": jid, "type": "CARTO_REFRESH", "status": status,
        "created_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00",
    }))
    return path


@pytest.mark.parametrize("root_kind,relative", [
    ("logs", "etch_debug.log"), ("logs", "reconcile_debug.log.5"), ("logs", "nexus_debug.log.2"),
    ("refresh", "reconcile_debug.log"), ("refresh", "stray.etch_debug.log"),
    ("refresh", "weave/run.reconcile_debug.log.1"),
    ("refresh", "20260101_file_refresh_a_source.py.json"),
    ("refresh", "20260101_file_refresh_a_source.py.weave_journal.json"),
    ("jobs", "file_refresh/reconcile_debug.log"),
    ("jobs", "file_refresh/20260101_file_refresh_a_source.py.json"),
    ("jobs", "file_refresh/20260101_file_refresh_a_source.py.weave_journal.json"),
    ("jobs", "orphan/file_refresh/nested/run.reconcile_debug.log"),
    ("jobs", "orphan/file_refresh/run.etch_debug.log"),
    ("explorer", "glimpse.md"), ("explorer", "glimpse_full.md"),
    ("explorer", "scry.md"), ("explorer", "uuid_explorer.md"),
])
def test_startup_covers_effective_and_historical_roots_without_central(roots, root_kind, relative):
    files = [seed(Path(root) / relative) for root in roots[root_kind]]
    # No central directory is required; missing log dir must not cut other roots.
    bp.gc_logs()
    assert all(not p.exists() for p in files)


@pytest.mark.parametrize("name", ["workflowy-mcp-server-123.log",
    "workflowy-mcp-server-123.closed-20261106T000000Z-deadbeef.log",
    "workflowy-mcp-server-pending-deadbeef.log.tmp", "glimpse-broker.20261106T000000Z-deadbeef.log"])
def test_central_generations_age_and_live_or_young_survive(roots, name, monkeypatch):
    for root in roots["logs"]:
        old = seed(Path(root) / name)
        young = seed(Path(root) / "workflowy-mcp-server-456.log", old=False)
        own = seed(Path(root) / f"workflowy-mcp-server-{os.getpid()}.log")
        monkeypatch.setattr(bp, "server_log_file", lambda own=own: str(own))
        bp.gc_logs()
        assert not old.exists() and young.exists() and own.exists()


@pytest.mark.parametrize("scope", ["broker", "daemon"])
def test_scope_and_opt_out(roots, monkeypatch, scope):
    trace = seed(Path(roots["jobs"][0]) / "file_refresh/reconcile_debug.log")
    monkeypatch.setenv("WORKFLOWY_FILE_LOGGING", "0")
    bp.gc_logs(scope=scope)
    assert trace.exists()
    monkeypatch.setenv("WORKFLOWY_FILE_LOGGING", "1")
    bp.gc_logs(scope=scope)
    assert trace.exists() is (scope == "broker")


def test_periodic_arm_stays_off_and_sources_deliveries_receipts_stay(roots):
    base = Path(roots["jobs"][0])
    files = [seed(base / "file_refresh/reconcile_debug.log"),
             seed(Path(roots["explorer"][0]) / "glimpse.md")]
    srv._gc_carto_jobs(str(base))
    assert all(p.exists() for p in files)
    keep = [seed(base / p) for p in ["file_refresh/delivery.json", "file_refresh/delivery.md",
        "file_refresh/files.jsonl", ".invocations/a/receipt.json", ".generic-jobs/a.json",
        "orphan/file_refresh/semantic.json", "orphan/receipt.json"]]
    keep += [seed(Path(roots["explorer"][0]) / "requested.md"),
             seed(Path(roots["logs"][0]) / "caller.reconcile_debug.log"),
             seed(Path(roots["refresh"][0]) / "notes.md")]
    bp.gc_logs()
    assert all(not p.exists() for p in files)
    assert all(p.exists() for p in keep)


@pytest.mark.parametrize("status", ["running", "cancelling", "future", "", "failed", "completed_with_warnings"])
def test_current_status_and_durable_evidence(roots, status):
    base = Path(roots["jobs"][0])
    record = job(base, status)
    durable = seed(record.with_suffix("") / "result.json")
    log = seed(record.with_suffix(".log"))
    trace = seed(record.with_suffix("") / "file_refresh/run.reconcile_debug.log")
    shared = seed(base / "file_refresh/reconcile_debug.log")
    source = seed(base / "file_refresh/x_file_refresh_a.py.json")
    bp.gc_logs()
    assert record.exists() and durable.exists() and log.exists() and source.exists()
    terminal = status in {"failed", "completed_with_warnings"}
    assert trace.exists() is (not terminal)
    assert shared.exists() is (not terminal)


@pytest.mark.parametrize("protection", ["id", "path", "corrupt", "stale-candidate", "other-root"])
def test_active_protection_and_current_head_under_lock(roots, monkeypatch, protection):
    base = Path(roots["jobs"][0])
    record = job(base, "completed", corrupt=protection == "corrupt")
    trace = seed(record.with_suffix("") / "file_refresh/reconcile_debug.log")
    shared = seed(base / "file_refresh/reconcile_debug.log")
    if protection == "id":
        monkeypatch.setattr(srv, "_carto_gc_protection", lambda: frozenset({"fixture"}))
    if protection == "path":
        monkeypatch.setattr(srv, "_carto_gc_paths", lambda ids: frozenset({os.path.normcase(os.path.abspath(record))}))
    if protection == "other-root":
        job(roots["jobs"][1], "running", jid="other")
        # Own terminal folder can age; shared roots must not bypass another root's owner.
    if protection == "stale-candidate":
        read = srv._read_carto_history_candidates
        def stale(base):
            rows = read(base)
            if rows["rows"]:
                current = json.loads(record.read_text())
                current["status"] = "running"
                record.write_text(json.dumps(current))
            return rows
        monkeypatch.setattr(srv, "_read_carto_history_candidates", stale)
    bp.gc_logs()
    assert shared.exists()
    if protection != "other-root":
        assert record.exists() and trace.exists()


def test_faults_are_per_file_and_root_and_no_path_mkdir(roots, monkeypatch, tmp_path):
    a = seed(Path(roots["logs"][1]) / "etch_debug.log")
    b = seed(Path(roots["logs"][1]) / "reconcile_debug.log")
    c = seed(Path(roots["jobs"][0]) / "file_refresh/reconcile_debug.log")
    unlink = Path.unlink
    def locked(path, *a_, **kw):
        if path == a:
            raise PermissionError("simulated sharing violation")
        return unlink(path, *a_, **kw)
    monkeypatch.setattr(Path, "unlink", locked)
    listdir = os.listdir
    def absent(path):
        if str(path) == roots["logs"][0]:
            raise PermissionError("unreadable central")
        return listdir(path)
    monkeypatch.setattr(os, "listdir", absent)
    bp.gc_logs()
    assert a.exists() and not b.exists() and not c.exists()
    monkeypatch.setattr(Path, "mkdir", lambda *a, **k: pytest.fail("path resolution creates directories"))
    assert bp._diagnostic_path_roots() == roots


@pytest.mark.parametrize("root_kind,relative", [
    ("logs", "etch_debug.log.1"), ("jobs", "file_refresh/reconcile_debug.log"),
    ("refresh", "orphan.etch_debug.log"), ("explorer", "scry.md"),
])
def test_young_diagnostics_and_symlink_destinations_stay(roots, root_kind, relative, tmp_path):
    young = seed(Path(roots[root_kind][0]) / relative, old=False)
    outside = seed(tmp_path / "outside/valuable.log")
    link = young.parent / "symlink.etch_debug.log"
    link.symlink_to(outside)
    bp.gc_logs()
    assert young.exists() and link.is_symlink() and outside.read_bytes() == b"useful evidence\n"


def test_failed_central_unlink_does_not_abort_siblings_or_jobs(roots, monkeypatch):
    a = seed(Path(roots["logs"][0]) / "workflowy-mcp-server-111.log")
    b = seed(Path(roots["logs"][0]) / "workflowy-mcp-server-222.log")
    trace = seed(Path(roots["jobs"][0]) / "file_refresh/reconcile_debug.log")
    remove = os.remove
    def locked(path):
        if str(path) == str(a):
            raise PermissionError("simulated live file")
        return remove(path)
    monkeypatch.setattr(os, "remove", locked)
    bp.gc_logs()
    assert a.exists() and not b.exists() and not trace.exists()


def test_broker_rename_append_generations_and_fault(roots, monkeypatch):
    blog = Path(roots["logs"][0]) / "glimpse-broker.log"
    seed(blog)
    before = b"ERROR: before rollover\n" * 10
    blog.write_bytes(before)
    # POSIX fixture: retained append finishes in renamed inode; next opens name.
    with blog.open("ab") as append:
        bp.gc_logs(scope="broker")
        append.write(b"ERROR: in flight\n")
    with blog.open("ab") as append:
        append.write(b"ERROR: next append\n")
    generations = list(blog.parent.glob("glimpse-broker.*.log"))
    assert len(generations) == 1
    assert generations[0].read_bytes() == before + b"ERROR: in flight\n"
    assert blog.read_bytes() == b"ERROR: next append\n"
    blog.write_bytes(before)
    monkeypatch.setattr(os, "rename", lambda *a: (_ for _ in ()).throw(PermissionError("locked")))
    bp.gc_logs(scope="broker")
    assert blog.read_bytes() == before


def test_root_precedence_relative_override_and_test_seam(roots, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WORKFLOWY_LOG_DIR", "relative-logs")
    monkeypatch.setenv("WORKFLOWY_MCP_TEST_RUNTIME_DIR", str(tmp_path / "isolation"))
    result = bp._diagnostic_path_roots()
    assert result["jobs"] == (str(tmp_path / "isolation/cartographer_jobs"),)
    assert result["logs"][0] == str(tmp_path / "relative-logs")
    assert result["refresh"][0] == roots["refresh"][0]
    assert not (tmp_path / "isolation").exists()


def test_new_current_record_after_enumeration_pins_shared_diagnostics(roots, monkeypatch):
    base = roots["jobs"][0]
    shared = seed(Path(base) / "file_refresh/reconcile_debug.log")
    read = srv._read_carto_history_candidates
    inserted = False
    def enumerate_then_start(directory):
        nonlocal inserted
        result = read(directory)
        if str(directory) == base and not inserted:
            inserted = True
            job(base, "future_active_status", jid="new-current")
        return result
    monkeypatch.setattr(srv, "_read_carto_history_candidates", enumerate_then_start)
    bp.gc_logs()
    assert inserted and shared.exists()


def test_unreadable_other_job_root_does_not_abort_unrelated_orphan_diagnostics(roots, monkeypatch):
    trace = seed(Path(roots["jobs"][0]) / "orphan/file_refresh/run.reconcile_debug.log")
    central = seed(Path(roots["logs"][0]) / "workflowy-mcp-server-111.log")
    read = srv._read_carto_history_candidates
    def unreadable(directory):
        if str(directory) == roots["jobs"][1]:
            raise PermissionError("unreadable historical job root")
        return read(directory)
    monkeypatch.setattr(srv, "_read_carto_history_candidates", unreadable)
    bp.gc_logs()
    assert not trace.exists() and not central.exists()


def startup_model(mode='configured-clean'):
    """Small detector input, explicitly not a native execution fixture."""
    value = {'bytes': 20, 'physical_lfs': 1, 'sha256': 'fixture hash'}
    row = {'path': 'C:\\private\\kept.json', 'expected_exists': True,
           'expected_after': dict(value), 'actual_exists': True, 'actual_after': dict(value)}
    calls = [] if mode == 'flag-zero' else [{'startup_legacy_diagnostics': True,
        'protected_ids': ['u08-protected'], 'protected_paths': ['C:\\private\\protected.json']}]
    rollover = {'path': 'C:\\private\\glimpse-broker.log', 'before': dict(value),
        'canonical_after': dict(value) if mode == 'flag-zero' else None,
        'new_generations': [] if mode == 'flag-zero' else [{'path': 'C:\\private\\glimpse-broker.unique.log', **value}]}
    return {'owner': 'workflowy_mcp.broker_protocol.gc_logs', 'stack': [{'function': 'lifespan'}],
        'gc_duration_s': 0.25, 'rows': [row, {**row, 'path': 'C:\\private\\removed.log',
            'expected_exists': mode == 'flag-zero', 'actual_exists': mode == 'flag-zero',
            'actual_after': dict(value) if mode == 'flag-zero' else None}],
        'state_files': [{'before': dict(value), 'after': dict(value)}],
        'current_capture': {'before': dict(value), 'after': dict(value), 'prefix_after_sha256': value['sha256']},
        'locks': [{'delete_winerror': 32, 'delete_succeeded': False}],
        'settings': {'file_logging': mode != 'flag-zero', 'absent_central_before': True},
        'collector_calls': calls, 'rollovers': [rollover], 'mode': mode,
        'absent_central_after': True, 'acl_faults': [{'list_winerror': 5}, {'list_winerror': 5}],
        'races': [{'current_status': 'running'}]}


@pytest.mark.parametrize('mode', ['configured-clean', 'configured-durable', 'configured-busy', 'override-durable', 'override-busy',
                                 'missing-central', 'flag-zero', 'unreadable-root'])
def test_installed_startup_detector_construction(mode):
    from windows_startup_qualification import verify
    assert verify(startup_model(mode))['mode'] == mode


@pytest.mark.parametrize('fault', ['missing disposition', 'changed keep', 'semantic state',
    'helper only', 'wrong owner', 'lost rollover', 'overwritten generation', 'flag-zero swept',
    'missing central created', 'unreadable root not real', 'missing protection'])
def test_installed_startup_detector_rejects_missing_native_facts(fault):
    from windows_startup_qualification import verify
    mode = {'flag-zero swept': 'flag-zero', 'missing central created': 'missing-central',
            'unreadable root not real': 'unreadable-root', 'missing protection': 'override-busy'}.get(fault, 'configured-clean')
    record = startup_model(mode)
    if fault == 'missing disposition':
        record['rows'][1]['actual_exists'] = True
    elif fault == 'changed keep':
        record['rows'][0]['actual_after']['bytes'] += 1
    elif fault == 'semantic state':
        record['state_files'][0]['after']['sha256'] = 'changed'
    elif fault == 'helper only':
        record['stack'][0]['function'] = 'test_helper'
    elif fault == 'wrong owner':
        record['owner'] = 'fixture.gc_logs'
    elif fault == 'lost rollover':
        record['rollovers'][0]['new_generations'] = []
    elif fault == 'overwritten generation':
        record['rollovers'][0]['new_generations'][0]['bytes'] = 0
    elif fault == 'flag-zero swept':
        record['collector_calls'] = [{'startup_legacy_diagnostics': True}]
    elif fault == 'missing central created':
        record['absent_central_after'] = False
    elif fault == 'unreadable root not real':
        record['acl_faults'][0]['list_winerror'] = 0
    elif fault == 'missing protection':
        record['collector_calls'][0]['protected_ids'] = []
    with pytest.raises(AssertionError):
        verify(record)


def test_saved_installed_startup_receipts():
    """Verify only explicitly bound immutable native inputs, never inferred HEAD."""
    lane = os.environ.get('NEXUS_SAVED_STARTUP_LANE')
    if not lane:
        pytest.skip('saved native startup lane not selected')
    # Read only: collection writes only in an actual native run, not old evidence.
    records = sorted((Path(lane) / 'startup-evidence').glob('*/result.json'))
    from windows_startup_qualification import verify
    modes = os.environ.get('NEXUS_SAVED_STARTUP_MODES')
    expected = set(modes.split(',')) if modes else None
    if expected is None:
        assert len(records) == 3
    else:
        assert {json.loads(path.read_text())['mode'] for path in records} == expected
        assert len(records) == len(expected), 'saved subset must name every executed startup record'
    assert os.environ['NEXUS_SAVED_STARTUP_COMMIT']
    source = json.loads((Path(lane) / 'source-manifest.json').read_text())
    assert source['commit'] == os.environ['NEXUS_SAVED_STARTUP_COMMIT']
    assert source['tree_hash'] == os.environ['NEXUS_SAVED_STARTUP_TREE']
    assert all(verify(json.loads(path.read_text())) for path in records)


def test_saved_native_unreadable_root_failure_remains_visible():
    """A passing detector-negative control does not turn the native red green."""
    from windows_startup_qualification import verify
    lane = os.environ.get('NEXUS_SAVED_STARTUP_FAULT_LANE')
    if not lane:
        pytest.skip('saved native unreadable-root red not selected')
    source = json.loads((Path(lane) / 'source-manifest.json').read_text())
    assert source['commit'] == os.environ['NEXUS_SAVED_STARTUP_FAULT_COMMIT']
    assert source['tree_hash'] == os.environ['NEXUS_SAVED_STARTUP_FAULT_TREE']
    rows = [json.loads(path.read_text()) for path in (Path(lane) / 'startup-evidence').glob('*/result.json')]
    record = next(row for row in rows if row['mode'] == 'unreadable-root')
    assert len(record['acl_faults']) == 2 and all(row['list_winerror'] == 5 for row in record['acl_faults'])
    assert any(row['expected_exists'] and not row['actual_exists'] for row in record['rows'])
    with pytest.raises(AssertionError, match='startup path disposition'):
        verify(record)


@pytest.mark.parametrize('suite', ['provider', 'exceptions', 'faults'])
def test_startup_precedence_suite_keeps_the_lifecycle_root(monkeypatch, tmp_path, suite):
    from windows_startup_qualification import configure
    chosen = []
    for phase in ('old', 'same-version', 'successor'):
        monkeypatch.setenv('D2_STARTUP_QUALIFICATION', suite)
        monkeypatch.setenv('NEXUS_FIXTURE_PHASE', phase)
        monkeypatch.setenv('WORKFLOWY_MCP_TEST_RUNTIME_DIR', str(tmp_path / 'runtime'))
        configure(tmp_path)
        chosen.append(os.environ.get('WORKFLOWY_MCP_TEST_RUNTIME_DIR'))
    assert len(set(chosen)) == 1, 'a precedence test must not strand the drained marker'


def inventory_fault(monkeypatch, directory, *, boundary, enabled=lambda: True, before_fault=lambda: None,
                    error_type=PermissionError):
    """Fault the real nonrecursive enumeration seam, not the candidate reader.

    Path.glob also uses this seam and may suppress the same access failure.
    Iteration yields one deterministic entry before failing, including ENOENT
    after open: that is incomplete inventory, not an absent root.
    """
    directory = Path(directory)
    scandir, calls = os.scandir, []

    def scan(path):
        if isinstance(path, int) or Path(path) != directory or not enabled():
            return scandir(path)
        before_fault()
        calls.append(str(path))
        if boundary == "open":
            raise error_type("denied inventory open")
        with scandir(path) as entries:
            first = min(entries, key=lambda entry: entry.name)

        class PartialScan:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def __iter__(self):
                yield first
                raise error_type("interrupted inventory iteration")

        return PartialScan()

    monkeypatch.setattr(os, "scandir", scan)
    return calls


@pytest.mark.parametrize("boundary,error_type", [
    ("open", PermissionError), ("iteration", PermissionError), ("iteration", FileNotFoundError),
])
def test_history_inventory_fault_returns_partial_heads_without_pruning_cache(tmp_path, monkeypatch, boundary, error_type):
    from workflowy_mcp import carto_job_record as records

    base = tmp_path / "jobs"
    first = job(base, "completed", jid="a-known")
    hidden = job(base, "running", jid="z-hidden").rename(base / "unrelated-name.json")
    # Noncanonical history depends on the existing id index, not filename lookup.
    assert len(srv._read_carto_history_candidates(base)["rows"]) == 2
    assert records.find_carto_job_record_path(base, "z-hidden") == hidden
    pruned = []
    prune = records.prune_carto_job_record_cache

    def track_prune(paths, **kwargs):
        pruned.append(list(paths))
        return prune(paths, **kwargs)

    monkeypatch.setattr(records, "prune_carto_job_record_cache", track_prune)
    with monkeypatch.context() as fault:
        calls = inventory_fault(fault, base, boundary=boundary, error_type=error_type)
        result = srv._read_carto_history_candidates(base)
    assert calls
    assert len(result["errors"]) == 1 and str(base) in result["errors"][0]
    assert ("denied inventory open" if boundary == "open" else "interrupted inventory iteration") in result["errors"][0]
    assert [path for path, _ in result["rows"]] == ([] if boundary == "open" else [first])
    assert pruned == [], "incomplete names must not evict unseen cached heads or ids"
    assert records.find_carto_job_record_path(base, "z-hidden") == hidden


@pytest.mark.parametrize("absent", [False, True])
def test_history_inventory_empty_or_absent_is_complete(tmp_path, monkeypatch, absent):
    from workflowy_mcp import carto_job_record as records

    base = tmp_path / "jobs"
    if not absent:
        base.mkdir()
    pruned = []
    monkeypatch.setattr(records, "prune_carto_job_record_cache", lambda paths, **kwargs: pruned.append((list(paths), kwargs)))
    assert srv._read_carto_history_candidates(base) == {"rows": [], "errors": []}
    assert pruned == [([], {"directory": base})]
    assert base.exists() is (not absent), "inventory must not create missing roots"


def test_history_inventory_keeps_platform_glob_names_and_nonrecursive_scope(tmp_path):
    base = tmp_path / "jobs"
    job(base, "completed")
    for name in (".hidden.json", "upper.JSON", "source.json.bak", "directory.json"):
        seed(base / name)
    (base / "directory.json").unlink()
    (base / "directory.json").mkdir()
    seed(base / "nested/child.json")
    (base / "alias.json").symlink_to(base / "20260101-000000_fixture.json")
    expected = set(base.glob("*.json"))
    result = srv._read_carto_history_candidates(base)
    actual = {path for path, _ in result["rows"]}
    actual.update(Path(error.split(": unreadable/corrupt", 1)[0]) for error in result["errors"])
    assert actual == expected
    assert base / "nested/child.json" not in actual
    assert base / ".hidden.json" in actual and base / "directory.json" in actual


@pytest.mark.parametrize("root_index", [0, 1], ids=["configured", "historical"])
@pytest.mark.parametrize("phase", ["always", "locked"])
@pytest.mark.parametrize("boundary", ["open", "iteration"])
def test_inventory_fault_pins_dependent_diagnostics_but_independent_work_progresses(
        roots, monkeypatch, root_index, phase, boundary):
    denied = Path(roots["jobs"][root_index])
    readable = Path(roots["jobs"][1 - root_index])
    known = job(denied, "completed", jid="a-known")
    clean = job(readable, "completed", jid="clean")
    clean_log = seed(clean.with_suffix(".log"))
    payload = json.loads(clean.read_text())
    payload["logs_path"] = str(clean_log)
    clean.write_text(json.dumps(payload))
    independent = seed(readable / "orphan/file_refresh/run.reconcile_debug.log")
    uncertain_orphan = seed(denied / "orphan/file_refresh/run.reconcile_debug.log")
    shared = [seed(Path(root) / "etch_debug.log") for root in roots["logs"]]
    shared += [seed(Path(root) / name) for root in roots["refresh"] for name in (
        "run.reconcile_debug.log", "x_file_refresh_a.py.json", "x_file_refresh_a.py.weave_journal.json")]
    shared += [seed(Path(root) / "file_refresh/reconcile_debug.log") for root in roots["jobs"]]
    shared += [seed(Path(roots["explorer"][0]) / "scry.md")]
    central = seed(Path(roots["logs"][0]) / "workflowy-mcp-server-111.log")
    delivery = seed(readable / "orphan/receipt.json")
    inserted = []

    def start_unseen():
        if not inserted:
            record = job(denied, "future_active_status", jid="z-unseen")
            inserted.extend([record, seed(record.with_suffix("") / "file_refresh/run.reconcile_debug.log")])

    calls = inventory_fault(monkeypatch, denied, boundary=boundary, before_fault=start_unseen,
                            enabled=lambda: phase == "always" or srv._CARTO_JOB_STATUS_WRITE_LOCK._is_owned())
    bp.gc_logs()
    assert calls and inserted
    assert all(path.exists() for path in shared + inserted + [uncertain_orphan, delivery])
    assert all(path.read_bytes() == b"useful evidence\n" for path in shared + [uncertain_orphan, delivery])
    assert not independent.exists() and not clean.exists() and not clean_log.exists() and not central.exists()
    # A yielded clean head, or a complete first read before the locked fault,
    # still allows semantic cleanup. An unlisted head is never invented.
    assert known.exists() is (phase == "always" and boundary == "open")


@pytest.mark.parametrize("manual", [False, True], ids=["gc", "manual-clear"])
@pytest.mark.parametrize("boundary", ["open", "iteration"])
def test_history_callers_keep_known_progress_and_manual_errors(tmp_path, monkeypatch, manual, boundary):
    import asyncio

    base = tmp_path / "jobs"
    first = job(base, "completed", jid="a-known")
    hidden = job(base, "running", jid="z-hidden")
    calls = inventory_fault(monkeypatch, base, boundary=boundary)
    if manual:
        result = asyncio.run(srv._clear_carto_job_history(str(base)))
        assert len(result["errors"]) == 1 and str(base) in result["errors"][0]
        assert result["deleted_jobs"] == (0 if boundary == "open" else 1)
    else:
        srv._gc_carto_jobs(str(base))
    assert calls and hidden.exists()
    assert first.exists() is (boundary == "open")
