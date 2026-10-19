"""N07 test-only isolation and deterministic gates; no production endpoint.

The runtime foundation does not construct a client. Later integration fixtures
extend this module with the real-client fake transport and scheduler probes.
"""

from __future__ import annotations

import asyncio
import os
import threading
from urllib.parse import urlsplit

import pytest


TEST_WAIT_SECONDS = 10.0
SUITE_ENDPOINT = "https://n07.invalid/api/v1"
_INHERITED_NAMES = (
    "WORKFLOWY_API_KEY", "WORKFLOWY_NEXUS_CONFIG", "WORKFLOWY_BROKER_TOKEN_FILE",
    "WORKFLOWY_MCP_BEARER", "WORKFLOWY_MCP_HTTP_DIAL_HOST",
)


def assert_endpoint(endpoint, expected=SUITE_ENDPOINT, *, inherited_host=None):
    """Assert fixture identity BEFORE any fake/ephemeral transport is used."""
    actual, wanted = urlsplit(str(endpoint)), urlsplit(str(expected))
    assert actual == wanted, "N07 endpoint differs from its suite-owned fixture"
    assert actual.port not in (8765, 8766), "N07 refuses production ports"
    assert actual.hostname is not None
    if inherited_host:
        inherited = urlsplit(
            inherited_host if "://" in inherited_host else "http://" + inherited_host
        ).hostname
        assert actual.hostname != inherited, "N07 refuses the inherited dial host"


@pytest.fixture
def scrubbed_runtime(monkeypatch, tmp_path):
    """Remove inherited API/config/broker/bearer/dial values before client imports."""
    inherited_host = os.environ.get("WORKFLOWY_MCP_HTTP_DIAL_HOST")
    for name in _INHERITED_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WORKFLOWY_API_KEY", "n07-suite-fake-key-never-connect")
    assert_endpoint(SUITE_ENDPOINT, inherited_host=inherited_host)
    return tmp_path


class ThreadGate:
    """A fixture-local data worker paused until its test explicitly releases it."""

    def __init__(self, path):
        self.path = path
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.calls = 0

    def write(self):
        self.calls += 1
        self.entered.set()
        assert self.release.wait(TEST_WAIT_SECONDS), "test did not release the disk worker"
        self.path.write_text("joined disk work", encoding="utf-8")
        self.finished.set()
        return self.path

    async def wait_entered(self):
        assert await asyncio.wait_for(
            asyncio.to_thread(self.entered.wait, TEST_WAIT_SECONDS), TEST_WAIT_SECONDS + 1,
        ), "data worker never entered"


def job_context(path, control):
    from workflowy_mcp.carto_job_runtime import CartoJobContext
    return CartoJobContext(path / "job.json", path, path / "job.log", job_control=control)


def joined_file_progress_closure(path, name):
    """LE1PTI: extract the real now-async progress closure, never a reimplementation.

    The three old progress tests keep their assertions and synchronous test
    coordination. Only the moved execution lever joins the actual disk future.
    FILE and folder counters keep their original fixture-local state shapes.
    """
    import ast
    from pathlib import Path
    from workflowy_mcp.client import api_client_nexus as nexus
    from workflowy_mcp.carto_job_runtime import current_carto_job_context, run_carto_cpu
    tree = ast.parse(Path(nexus.__file__).read_text())
    definition = next(node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef) and node.name == name)
    prefix = ('_carto_ops = 0\n_carto_pending = {"nodes_created": 0, "nodes_updated": 0, "nodes_moved": 0, "nodes_deleted": 0}\n_carto_retry_counts = {}\n'
              if name == "_carto_flush_progress" else
              '_carto_pending_nodes_created = 0\n_carto_bump_counter = 0\n_carto_retry_created = None\nfolder_context = None\n')
    setup = ast.parse(prefix).body
    tail = ast.parse(f'return {name}, locals()').body
    factory = ast.FunctionDef(name="factory", args=ast.arguments(
        posonlyargs=[], args=[ast.arg(arg="carto_job_file")], kwonlyargs=[], kw_defaults=[], defaults=[],
    ), body=setup + [definition] + tail, decorator_list=[])
    module = ast.fix_missing_locations(ast.Module(body=[factory], type_ignores=[]))
    namespace = {"run_carto_cpu": run_carto_cpu, "current_carto_job_context": current_carto_job_context,
                 "_write_carto_file_artifact": nexus._write_carto_file_artifact}
    exec(compile(module, str(nexus.__file__), "exec"), namespace)
    closure, state = namespace["factory"](str(path))
    def joined(**kwargs):
        return asyncio.run(closure(**kwargs))
    return joined, state


def job_region_geometry():
    """Literal real/GUI disagreement; no production selector builds the oracle."""
    from n05_region_harness import graph_cache, node_uuid

    parents = {
        "vault": None, "folder": "vault", "file": "folder", "symbol": "file",
        "sibling": "file", "other-file": "folder", "moved-symbol": "other-file",
        "outside": "vault", "unmapped": "outside", "unmapped-child": "unmapped",
    }
    rows = graph_cache(parents)
    for label, note in (("folder", "Path: /n07-fixture/pkg"),
                        ("file", "Path: source.py"),
                        ("other-file", "Path: other.md")):
        rows[node_uuid(label)]["note"] = note
    return rows


@pytest.fixture
def task_core_environment(scrubbed_runtime, monkeypatch):
    """Real N01/N05/N06 core; no public launch, claim process or HTTP endpoint.

    Claim finalizers are spies here because the reverse claim consult remains
    connected until all actual launches have real grants. These tests prove
    the new ownership core, not complete C01/C03 token/family integration.
    """
    from types import SimpleNamespace
    from coherence_harness import make_boundary_capable
    from workflowy_mcp import daemon_lifecycle as lifecycle, mutation_locks as locks, server
    from workflowy_mcp.coherence.operation_cache import current_operation_cache

    monkeypatch.setenv(lifecycle.DRAIN_TIMEOUT_ENV, "3600")
    monkeypatch.setenv(lifecycle._CALL_TIMEOUT_ENV, "0")
    monkeypatch.setattr(locks, "_LOCKS", locks._RegionRegistry())
    monkeypatch.setattr(server, "_carto_inprocess_tasks", {})
    monkeypatch.setattr(server, "_carto_job_controls", {})
    monkeypatch.setattr(server, "_carto_operation_jobs", {})
    monkeypatch.setattr(server, "_carto_final_obligations", {})
    monkeypatch.setattr(server, "_carto_active_cache_jobs", set())
    monkeypatch.setattr(server, "_carto_pending_terminal_cache_jobs", set())
    monkeypatch.setattr(server, "_carto_job_states", {})
    monkeypatch.setattr(server, "_carto_jobs_quiescent_event", asyncio.Event())
    live_final_delivery = server._ensure_carto_final_delivery
    # These core/phase fixtures explicitly do not run final-refresh transport.
    # Final-refresh/D09 fixtures restore the saved real handoff separately.
    monkeypatch.setattr(server, "_ensure_carto_final_delivery", lambda: None)
    from types import MappingProxyType
    monkeypatch.setattr(server, "_carto_startup_failed_jobs", MappingProxyType({}))
    monkeypatch.setattr(server, "_inprocess_restart_stops", {})
    controller = lifecycle.DaemonLifecycle(identity=SimpleNamespace(warnings=()))
    controller.start()  # Lifecycle state only; no daemon, server or transport starts.
    monkeypatch.setattr(lifecycle, "active_lifecycle", lambda: controller)
    client = make_boundary_capable(SimpleNamespace(_write_governor=SimpleNamespace(
        paths=SimpleNamespace(jobs_root=scrubbed_runtime / "claims", account_scope_id="a" * 32),
    )), nodes=job_region_geometry().values())
    monkeypatch.setattr(server, "get_client", lambda: client)
    events = []

    def trace(kind):
        snapshot = current_operation_cache(required=False)
        state = locks.MUTATION_LOCK_STATE.get()
        held = tuple(r for h in state.holds if not h.released for r in h.regions) if state else ()
        events.append((kind, snapshot.operation_id if snapshot else None, held, asyncio.current_task()))

    async def barrier(paths, *, operation):
        trace("barrier")
    monkeypatch.setattr("workflowy_mcp.coherence.admission.require_coherence_mutation_admission", barrier)

    async def finalize(*args, **kwargs):
        trace("finalize")
    async def cancel_finalize(*args, **kwargs):
        trace("cancel-finalize")
    monkeypatch.setattr(server, "finalize_claim_async", finalize)
    monkeypatch.setattr(server, "finalize_cancelled_job_claim_async", cancel_finalize)
    return SimpleNamespace(path=scrubbed_runtime, server=server, client=client,
                           controller=controller, events=events, trace=trace,
                           live_final_delivery=live_final_delivery,
                           live_final_tracker=server._refresh_carto_job_tracker_once)


@pytest.fixture
def claimed_task_environment(task_core_environment, monkeypatch):
    """Actual admitted claims/finalizers plus the real task/region/lifecycle core.

    Work transport remains test-owned. No server, socket, worker or client is
    constructed; final-refresh tracking is explicitly outside this fixture.
    """
    from workflowy_mcp import carto_job_governance as gov
    env = task_core_environment
    server = env.server
    jobs = env.client._write_governor.paths.jobs_root
    jobs.mkdir()
    monkeypatch.setattr(server, "_governance_jobs_root", lambda: jobs)
    monkeypatch.setattr(server, "_get_carto_jobs_base_dir", lambda: str(jobs))
    env.client._coherence_paths = lambda: None
    env.jobs = jobs
    async def selection(**kwargs):
        env.trace("selection")
        return {"snapshot_path": str(jobs / "diagnostic-only-base.json"),
                "freshness_disposition": "performed",
                "cache_by_id": env.client._cache_view_publisher.capture().nodes_by_id,
                 "snapshot_lineage": {"account_scope_id": "a" * 32}}
    env.live_server_selection = server._carto_select_snapshot
    monkeypatch.setattr(server, "_carto_select_snapshot", selection)
    async def noop(*args, **kwargs):
        pass
    monkeypatch.setattr(server, "_await_nodes_export_cache_quiescent", noop)
    monkeypatch.setattr(server, "_refresh_carto_job_tracker_once", noop)
    async def finalize(*args, **kwargs):
        env.trace("real-finalize")
        return await gov.finalize_claim_async(*args, **kwargs)
    async def cancelled(*args, **kwargs):
        env.trace("real-cancel-finalize")
        return await gov.finalize_cancelled_job_claim_async(*args, **kwargs)
    monkeypatch.setattr(server, "finalize_claim_async", finalize)
    monkeypatch.setattr(server, "finalize_cancelled_job_claim_async", cancelled)
    def forbidden(*args, **kwargs):
        raise AssertionError("daemon task reached a worker env, snapshot bootstrap or spawner")
    monkeypatch.setattr(server, "_spawn_governed_worker", forbidden)
    monkeypatch.setattr(gov, "_spawn_governed_worker", forbidden)
    monkeypatch.setattr(server, "_carto_account_scope_and_env", forbidden)
    monkeypatch.setattr(server, "load_usable_nodes_export_snapshot", forbidden)
    monkeypatch.setattr(gov, "load_usable_nodes_export_snapshot", forbidden)
    return env


def install_legacy_task_fixture(monkeypatch, *, jobs, account, client=None):
    """Move legacy boundary/error fixtures onto the actual scheduler (71UWQD).

    Those fixtures deliberately use non-UUID sample graphs and fake ALL work;
    their real door holds a test-only AP-core token, not a fabricated graph
    proof. Actual-root/transport coverage belongs to the N07 graph fixtures.
    Existing boundary, failure, token/supervisor and reset assertions survive.
    """
    from types import SimpleNamespace
    from coherence_harness import make_boundary_capable
    from workflowy_mcp import carto_job_governance as gov, server
    from workflowy_mcp.mutation_lease_governance import build_region_ap_core
    from workflowy_mcp.mutation_locks import held_mutation_lock_regions
    if client is None:
        from coherence_harness import make_coherence_root
        paths = make_coherence_root(jobs.parent / "legacy-task-boundary", account)
        client = make_boundary_capable(SimpleNamespace(_write_governor=SimpleNamespace(
            paths=SimpleNamespace(jobs_root=jobs, account_scope_id=account),
        ), _coherence_paths=lambda: paths))
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_carto_account_scope", lambda: account)
    monkeypatch.setattr(server, "_governance_jobs_root", lambda: jobs)
    monkeypatch.setattr(server, "_get_carto_jobs_base_dir", lambda: str(jobs))
    monkeypatch.setattr(server, "_carto_final_obligations", {})
    monkeypatch.setattr(server, "_carto_active_cache_jobs", set())
    monkeypatch.setattr(server, "_carto_pending_terminal_cache_jobs", set())
    monkeypatch.setattr(server, "_carto_job_states", {})
    monkeypatch.setattr(server, "_carto_jobs_quiescent_event", asyncio.Event())
    monkeypatch.setattr(server, "_ensure_carto_final_delivery", lambda: None)
    monkeypatch.setattr(server, "_carto_job_regions", lambda spec, proof: (build_region_ap_core("N07LEG"),))
    calls = []
    async def fake_work(**kwargs):
        assert held_mutation_lock_regions(), "legacy task fixture lost its actual grant"
        calls.append({**kwargs, "live_claims": tuple(gov.governance_paths(jobs).claims_dir.glob("*.json"))})
        return {"success": True}
    monkeypatch.setattr(client, "refresh_file_node_beacons", fake_work, raising=False)
    monkeypatch.setattr(client, "refresh_folder_cartographer_sync", fake_work, raising=False)
    # Old tests spy on the governance authority; server's imported references
    # must forward to those current spies rather than bypassing their seam.
    async def finalize(*args, **kwargs):
        return await gov.finalize_claim_async(*args, **kwargs)
    async def cancel_finalize(*args, **kwargs):
        return await gov.finalize_cancelled_job_claim_async(*args, **kwargs)
    monkeypatch.setattr(server, "finalize_claim_async", finalize)
    monkeypatch.setattr(server, "finalize_cancelled_job_claim_async", cancel_finalize)
    tasks = []
    async def schedule(spec):
        result = await server._schedule_carto_job(spec)
        task = server._carto_inprocess_tasks.get(spec.job_id)
        if task is not None:
            tasks.append(task)
        return result
    return SimpleNamespace(client=client, calls=calls, tasks=tasks, schedule=schedule)


def reconcile_oracle_cases():
    """Literal C05 inputs; one delete root removes hash-sensitive set ordering.

    Expected outputs are captured from H's unchanged reconciler, NOT computed
    from the extracted engine. In particular these fixtures preserve H's
    existing reorder swarm and Option B behavior rather than improving either.
    """
    from copy import deepcopy

    def source(node_id, name, children=(), **extra):
        return {"id": node_id, "name": name, "note": "", "children_status": "complete",
                "children": list(children), **extra}

    def target(node_id, name, parent="ROOT", priority=100, **extra):
        return {"id": node_id, "name": name, "note": "", "parent_id": parent,
                "priority": priority, **extra}

    cases = {}
    def add(name, nodes, rows, *, root="ROOT", ledger=(), **options):
        cases[name] = {"source": {"export_root_id": root, "nodes": deepcopy(nodes),
                                  "original_ids_seen": list(ledger)},
                       "target": deepcopy(rows), "options": options}

    add("create_ids_and_synthetic_priorities",
        [source(None, "new top", [source(None, "new child")], _position_hint="top"),
         source("A", "existing")], [target("A", "existing", priority=700)])
    add("create_dry_run", [source(None, "new top"), source("A", "existing")],
        [target("A", "existing", priority=700)], dry_run=True)
    moving = [source("P2", "second", [source("A", "moving")]), source("P1", "first")]
    rows = [target("P1", "first"), target("P2", "second", priority=200),
            target("A", "moving", "P1")]
    add("cross_parent_move", moving, rows)
    add("cross_parent_dry_run", moving, rows, dry_run=True)
    # Intentionally export in reverse priority order: snapshot sorting matters.
    reversed_rows = [target("B", "second", priority=200), target("A", "first")]
    add("pure_reorder", [source("B", "second"), source("A", "first")], reversed_rows)
    add("skipped_reorder", [source("B", "second"), source("A", "first")],
        reversed_rows, allow_pure_reorder=False)
    add("normalized_noop", [source("A", "  A & B  ", note=" x > y ", data={"layoutMode": "x"})],
        [target("A", "A &amp; B", note="x &gt; y", data={"layoutMode": "y"})])
    add("content_update", [source("A", "new", note="new note", completed=True)],
        [target("A", "old", note="old note", completed=False)])
    deleting = [target("P", "removed parent"), target("D", "removed child", "P")]
    for name, options in (("option_b_delete", {}), ("delete_threshold", {"max_delete_threshold": 0}),
                          ("delete_force", {"max_delete_threshold": 0, "force": True}),
                          ("delete_dry_run", {"dry_run": True})):
        add(name, [], deleting, ledger=("P", "D"), **options)
    add("no_ledger_no_delete", [], deleting)
    add("explicit_preservation", [], deleting, ledger=("P", "D"))
    cases["explicit_preservation"]["source"]["explicitly_preserved_ids"] = ["D"]
    add("truncated_ledger", [source("P", "parent", children_status="partial")],
        [target("P", "parent"), target("D", "visible then removed", "P")], ledger=("P", "D"))
    cases["truncated_ledger"]["source"]["export_root_children_status"] = "partial"
    add("truncated_unknown", [source("P", "parent", children_status="partial")],
        [target("P", "parent"), target("D", "never loaded", "P")])
    add("strict_mismatch", [source("A", "new")], [target("A", "old", "OTHER")], root="OTHER")
    add("rebase", [source("A", "new")], [target("A", "old", "OTHER")], root="OTHER", import_policy="rebase")
    add("clone", [source("A", "clone")], [target("A", "old")], import_policy="clone", ledger=("A",))
    add("cancel_prefix", [source(None, "one"), source(None, "two"), source(None, "three")], [], stop_after=1)
    add("cancel_interval", [source(None, "one"), source(None, "two"), source(None, "three")], [],
        stop_after=1, cancel_check_interval=3)
    add("cancel_probe_failure", [source("A", "new")], [target("A", "old")], probe_error=True)
    add("bfs_snapshot", [source("P", "parent", [source("A", "same")])],
        [target("P", "parent"), target("A", "same", "P")], bfs=True)
    add("existing_export_wait", [], [], skip_delete_bulk_export_wait=False)
    for operation in ("create", "move", "update", "delete", "export"):
        template = {"create": "create_ids_and_synthetic_priorities", "move": "cross_parent_move",
                    "update": "content_update", "delete": "option_b_delete", "export": "content_update"}[operation]
        cases[operation + "_exception"] = deepcopy(cases[template])
        cases[operation + "_exception"]["options"]["fail_operation"] = operation
    return cases


async def run_reconcile_oracle(case, monkeypatch, *, engine=None):
    """Record exact request bytes/order/plans with no network or real clock wait."""
    from copy import deepcopy
    from datetime import datetime
    import json
    from workflowy_mcp.client import workflowy_move_reconcile as reconcile

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2020, 1, 2, 3, 4, 5, 678000, tzinfo=tz)

    monkeypatch.setattr(reconcile, "datetime", FrozenClock, raising=False)
    # The extracted module is absent during H capture; no engine-dependent oracle.
    import sys
    cpu = sys.modules.get("workflowy_mcp.client.carto_reconcile_cpu")
    if cpu is not None:
        monkeypatch.setattr(cpu, "datetime", FrozenClock)
    real_sleep = asyncio.sleep
    events, journals, diagnostics = [], [], []
    store = {row["id"]: deepcopy(row) for row in case["target"]}
    source = deepcopy(case["source"])
    options = dict(case["options"])
    failed_operation = options.pop("fail_operation", None)
    stop_after = options.pop("stop_after", None)
    probe_error = options.pop("probe_error", False)
    bfs = options.pop("bfs", False)
    writes = 0

    def record(kind, *args, **kwargs):
        nonlocal writes
        # JSON serialization is an exact, scalar-preserving payload oracle.
        events.append(json.loads(json.dumps([kind, args, kwargs], ensure_ascii=False)))
        if kind == failed_operation:
            raise ValueError("fixture " + kind + " failed")
        if kind in {"create", "move", "update", "delete"}:
            writes += 1

    async def listing(parent):
        record("list", parent)
        return deepcopy([row for row in store.values() if row["parent_id"] == parent])

    async def export(parent):
        record("export", parent)
        return {"nodes": deepcopy(list(store.values()))}

    async def create(parent, payload):
        record("create", parent, payload)
        node_id = "CREATED-" + str(sum(event[0] == "create" for event in events))
        priority = max([row["priority"] for row in store.values() if row["parent_id"] == parent] or [0]) + 100
        store[node_id] = {"id": node_id, "parent_id": parent, "priority": priority, **deepcopy(payload)}
        return node_id

    async def move(node_id, parent, *, position):
        record("move", node_id, parent, position=position)
        store[node_id]["parent_id"] = parent

    async def update(node_id, payload):
        record("update", node_id, payload)
        store[node_id].update(deepcopy(payload))

    async def delete(node_id):
        record("delete", node_id)
        store.pop(node_id)

    def cancelled():
        record("cancel_check")
        if probe_error:
            raise ValueError("fixture cancel probe failed")
        return stop_after is not None and writes >= stop_after

    async def sleep(seconds):
        if seconds:
            record("sleep", seconds)
        await real_sleep(0)

    def diagnostic(message):
        if "[PHASE " in message or "[CANCEL]" in message or "FAILED" in message or "cancel_callback raised" in message:
            diagnostics.append(message)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    settings = {"skip_delete_bulk_export_wait": True, "allow_pure_reorder": True,
                "cancel_check_interval": 1, **options}
    error = None
    try:
        result = await (engine or reconcile.reconcile_tree)(
            source, "ROOT", listing, create, update, delete, move,
            export_nodes=None if bfs else export, cancel_callback=cancelled,
            log_weave_entry=journals.append, log_to_file_msg=diagnostic, **settings,
        )
    except Exception as exc:
        result, error = None, [type(exc).__name__, str(exc)]
    return {"requests": events, "plan": result, "journal": journals,
            "diagnostics": diagnostics, "error": error, "source_after": source}
