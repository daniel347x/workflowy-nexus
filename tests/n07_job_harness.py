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
