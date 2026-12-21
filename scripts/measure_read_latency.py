#!/usr/bin/env python3
"""Opt-in, offline serving-loop latency measurement during real regex projections.

Run with the repository's Python environment (dev dependencies installed)::

    python scripts/measure_read_latency.py --snapshot /path/to/snapshot.json \
        --scratch /path/to/private/scratch --output /path/to/latency.json

This script is not collected by pytest or either default test tier. Its small
correctness tests run through ``scripts/run_tests.py --files
tests/test_read_latency_harness.py``. No benchmark runs during those tests.

The load is the production ``_project_render_lens_from_cache`` entry point,
not a harness offload of it. One synthetic parent connects the snapshot's
otherwise disjoint roots; existing internal edges and all note text survive.
The projection receives the real operation pin and normal Stage-0 interpreter.
Archive discovery/hydration, the render/grep delivery tail, FastMCP transport,
invocation receipts, network, and API pacing are not measured.

Read/edit probes use the real node registry, dispatcher, cache boundary and
handlers on that same asyncio loop. Existing coherence fixtures provide the
publisher and claim scope. Only the remote client is an in-memory double:
edits change one synthetic node, not the snapshot or any account. It does not
publish edits into the large cache, so this isolates serving responsiveness
from cache-publication/index-maintenance costs.

Latency starts at each probe's planned arrival, not when the busy loop finally
runs it. Every overdue arrival is retained, avoiding coordinated omission.
Raw samples and dispatch-only durations accompany p50/p95/max. These are
observations, not pass/fail thresholds or a universal bound on native regex.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

# Prefer THIS checkout over an editable install belonging to another worktree.
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tests"))

ROOT = "6c97c80b-419f-46f1-b550-8150218a479e"
PROBE = "b9521574-fbc4-4668-aee4-ab607bb129ec"
DEFAULT_QUERY = "worker.*process"


def summary(values):
    """Nearest-rank percentiles in milliseconds, with the sample count."""
    ordered = sorted(values)
    if not ordered:
        return {"n": 0, "p50_ms": None, "p95_ms": None, "max_ms": None}
    return {
        "n": len(ordered),
        "p50_ms": ordered[math.ceil(0.50 * len(ordered)) - 1],
        "p95_ms": ordered[math.ceil(0.95 * len(ordered)) - 1],
        "max_ms": ordered[-1],
    }


def snapshot_rows(document):
    """Accept the repository's snapshot envelope or a plain nodes-export."""
    payload = document.get("nodes_export", document)
    rows = payload["nodes"]
    if not isinstance(rows, list):
        raise ValueError("The snapshot must contain a nodes list.")
    return rows


def connect_roots(rows):
    """Own fixture rows; connect only absent-parent roots under one test root."""
    ids = {row["id"] for row in rows}
    if ROOT in ids or PROBE in ids:
        raise ValueError("A synthetic fixture UUID collides with the snapshot.")
    connected = []
    roots = 0
    for row in rows:
        owned = dict(row)
        if owned.get("parent_id") not in ids:
            owned["parent_id"] = ROOT
            roots += 1
        connected.append(owned)
    connected.extend([
        {"id": ROOT, "name": "Latency fixture root", "note": "", "parent_id": None},
        {"id": PROBE, "name": "Latency probe", "note": "Probe note 0", "parent_id": None},
    ])
    return connected, roots


class ProbeClient:
    """Only the single synthetic remote node exists in this disconnected client."""

    def __init__(self):
        self.note = "Probe note 0"
        self.reads = 0
        self.writes = 0

    def _get_nodes_export_cache_nodes(self):
        from workflowy_mcp.coherence.operation_cache import current_operation_cache

        return current_operation_cache().nodes_export["nodes"]

    async def resolve_node_handle(self, *args, **kwargs):
        from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus

        return await WorkFlowyClientNexus.resolve_node_handle(self, *args, **kwargs)

    async def get_node(self, node_id):
        from workflowy_mcp.models.node import WorkFlowyNode

        assert node_id == PROBE
        self.reads += 1
        await asyncio.sleep(0)  # A real I/O await point, without network time.
        return WorkFlowyNode(id=PROBE, name="Latency probe", note=self.note)

    async def update_node(self, node_id, request, *, basis=None):
        assert node_id == PROBE and basis == {"note": self.note}
        self.note = request.note
        self.writes += 1
        return await self.get_node(node_id)


def tree_digest(tree):
    """Fingerprint the full projected content/order without retaining private text."""
    digest = hashlib.sha256()
    stack = [(tree, None)] if tree is not None else []
    count = 0
    while stack:
        node, parent = stack.pop()
        digest.update(json.dumps(
            [node.get("id"), parent, node.get("name"), node.get("note")],
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8"))
        digest.update(b"\n")
        count += 1
        stack.extend((child, node.get("id")) for child in reversed(node.get("children", [])))
    return {"sha256": digest.hexdigest(), "nodes": count}


async def measure_group(load, project, probe, *, interval, idle_seconds):
    """Measure planned arrivals until this group's joined loads have completed."""
    started = time.perf_counter()
    end = None
    sift_times = []
    results = []

    async def run_load():
        nonlocal end
        async def one():
            begin = time.perf_counter()
            result = await project()
            sift_times.append(time.perf_counter() - begin)
            return result
        try:
            if load:
                outcomes = await asyncio.gather(
                    *(one() for _ in range(load)), return_exceptions=True,
                )
                for outcome in outcomes:
                    if isinstance(outcome, BaseException):
                        raise outcome
                results.extend(outcomes)
            else:
                await asyncio.sleep(idle_seconds)
        finally:
            end = time.perf_counter()

    async def sample(kind):
        samples = []
        ordinal = 1
        while True:
            due = started + ordinal * interval
            if end is not None and due >= end:
                break
            await asyncio.sleep(max(0, due - time.perf_counter()))
            if end is not None and due >= end:
                break
            begin = time.perf_counter()
            await probe(kind, ordinal)
            completed = time.perf_counter()
            samples.append({
                "due_ms": (due - started) * 1000,
                "start_ms": (begin - started) * 1000,
                "end_ms": (completed - started) * 1000,
                "latency_ms": (completed - due) * 1000,
                "dispatch_ms": (completed - begin) * 1000,
            })
            ordinal += 1
        return {
            "latency": summary([row["latency_ms"] for row in samples]),
            "dispatch": summary([row["dispatch_ms"] for row in samples]),
            "completed_during_load": sum(row["end_ms"] <= (end - started) * 1000 for row in samples),
            "samples": samples,
        }

    # Timers are armed before load submission, on the SAME serving loop.
    reads = asyncio.create_task(sample("read"))
    edits = asyncio.create_task(sample("edit"))
    try:
        await run_load()
        read, edit = await asyncio.gather(reads, edits)
    finally:
        for task in (reads, edits):
            if not task.done():
                task.cancel()
        await asyncio.gather(reads, edits, return_exceptions=True)
    measured_wall = time.perf_counter() - started
    # Fingerprinting happens after probes and load have joined, not on their path.
    fingerprints = [tree_digest(result["final_tree"]) for result in results]
    if fingerprints and any(item != fingerprints[0] for item in fingerprints):
        raise AssertionError("Concurrent projections returned different trees.")
    return {
        "load": load,
        "load_wall_s": end - started,
        "wall_s": measured_wall,
        "sift_wall_s": sift_times,
        "projection": fingerprints[0] if fingerprints else None,
        "read": read,
        "edit": edit,
    }


# @beacon[
#   id=latency-harness@run-measurement,
#   role=run_measurement,
#   slice_labels=mci-harness,slices,glimpse-render,
#   kind=ast,
#   comment=Offline opt-in latency meter runs the production pinned lens projector and node read/edit dispatcher on one loop with disconnected fixture clients; planned-arrival samples include loop starvation and joined load wall times.,
# ]
async def run_measurement(rows, scratch, *, loads=(0, 1, 2, 3),
                          query=DEFAULT_QUERY, interval=0.05, idle_seconds=2.0):
    """Install existing isolated fixtures; never select a harness offload mode."""
    import pytest
    from coherence_harness import make_boundary_capable
    from n05_region_harness import isolate_claim_scope
    from workflowy_mcp import server
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary

    setup_start = time.perf_counter()
    connected, root_count = connect_roots(rows)
    client = isolate_claim_scope(make_boundary_capable(ProbeClient(), nodes=connected), scratch)
    registry = server.build_node_registry()
    selection = {
        "mode": "render_lens",
        "lens": {"kind": "subtree", "root_handle": ROOT, "descend": "all"},
        "query": query, "query_mode": "regex", "match_scope": "name_and_note",
    }

    async def project():
        async with cache_operation_boundary(client, "latency-sift"):
            snapshot = server._build_lens_stage0_snapshot_from_config(
                {}, exclude_completed=False,
            )
            return await server._project_render_lens_from_cache(selection, snapshot=snapshot)

    async def probe(kind, ordinal):
        params = {"node_handle": PROBE}
        if kind == "edit":
            params.update(note=f"Probe note {client.writes + 1}", diff="none")
        result = await server.dispatch_operation(
            registry, kind, params, operation_boundary=server._mcp_operation_boundary,
        )
        if isinstance(result, dict) and result.get("success") is False:
            raise AssertionError(result)
        if kind == "edit":
            metadata = json.loads(result.split("\n\n", 1)[0])
            assert metadata["success"] and metadata["note_changed"]
        else:
            assert "Latency probe" in result and "Probe note" in result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(server, "get_client", lambda: client)
        patch.setattr(server, "_rate_limiter", None)
        # Check the real fast handlers, but do NOT warm up a regex projection.
        await probe("read", 0)
        await probe("edit", 0)
        setup_seconds = time.perf_counter() - setup_start
        groups = []
        for load in loads:
            groups.append(await measure_group(
                load, project, probe, interval=interval, idle_seconds=idle_seconds,
            ))
    fingerprints = [group["projection"] for group in groups if group["projection"]]
    if fingerprints and any(item != fingerprints[0] for item in fingerprints):
        raise AssertionError("Load levels returned different projection trees.")
    return {
        "schema": 1, "source_nodes": len(rows), "connected_roots": root_count,
        "query": query, "query_mode": "regex", "match_scope": "name_and_note",
        "interval_s": interval, "idle_seconds": idle_seconds,
        "setup_s": setup_seconds, "groups": groups,
        "client_reads": client.reads, "client_writes": client.writes,
        "method": "Offline pinned projection and real node dispatch; disconnected remote client.",
        "limits": (
            "No HTTP or FastMCP transport, invocation receipts, archive hydration, "
            "render/grep delivery tail, API pacing, or cache publication by probe edits. "
            "Snapshot-only fixture; native regex still shares the GIL."
        ),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--query", default=DEFAULT_QUERY)
    parser.add_argument("--interval", type=float, default=0.05)
    parser.add_argument("--idle-seconds", type=float, default=2.0)
    args = parser.parse_args(argv)
    if args.interval <= 0 or args.idle_seconds <= 0:
        parser.error("Probe interval and idle seconds must be positive.")
    started = time.perf_counter()
    args.scratch.mkdir(parents=True, exist_ok=True)
    # Runtime isolation is established BEFORE importing any server/test fixtures.
    with tempfile.TemporaryDirectory(prefix="read-latency-", dir=args.scratch) as temp:
        with patch.dict(os.environ, {
            "WORKFLOWY_MCP_TEST_RUNTIME_DIR": str(Path(temp) / "runtime"),
            "WORKFLOWY_MCP_TEST_ALLOW_WSL_SERVER": "1",
        }):
            copied = Path(temp) / args.snapshot.name
            shutil.copyfile(args.snapshot, copied)
            blob = copied.read_bytes()
            rows = snapshot_rows(json.loads(blob))
            result = asyncio.run(run_measurement(
                rows, Path(temp), query=args.query,
                interval=args.interval, idle_seconds=args.idle_seconds,
            ))
            result.update({
                "snapshot_name": args.snapshot.name,
                "snapshot_sha256": hashlib.sha256(blob).hexdigest(),
                "python": sys.version, "platform": platform.platform(),
                "cpu_count": os.cpu_count(),
                "switch_interval_s": sys.getswitchinterval(),
                "server_file": str(sys.modules["workflowy_mcp.server"].__file__),
                "commit": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=REPO, text=True,
                ).strip(),
                "tree": subprocess.check_output(
                    ["git", "rev-parse", "HEAD^{tree}"], cwd=REPO, text=True,
                ).strip(),
                "git_status": subprocess.check_output(
                    ["git", "status", "--porcelain"], cwd=REPO, text=True,
                ),
            })
    result["total_wall_s"] = time.perf_counter() - started
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"Latency evidence: {args.output}")
    for group in result["groups"]:
        print(json.dumps({
            "load": group["load"], "wall_s": group["wall_s"],
            "read": group["read"]["latency"], "edit": group["edit"]["latency"],
        }))
    print(f"Total wall time: {result['total_wall_s']:.3f} seconds")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
