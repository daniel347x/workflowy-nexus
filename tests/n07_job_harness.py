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
                           controller=controller, events=events, trace=trace)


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
