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
