"""Small harness correctness checks; never runs the snapshot benchmark."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "read_latency_harness", Path(__file__).parents[1] / "scripts" / "measure_read_latency.py",
)
harness = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(harness)


def test_nearest_rank_percentiles_and_empty_sample():
    assert harness.summary([]) == {
        "n": 0, "p50_ms": None, "p95_ms": None, "max_ms": None,
    }
    assert harness.summary(list(range(1, 101))) == {
        "n": 100, "p50_ms": 50, "p95_ms": 95, "max_ms": 100,
    }


def test_fixture_connections_keep_text_and_internal_edges():
    rows = [
        {"id": "one", "parent_id": "absent", "note": "Real note\ntext"},
        {"id": "two", "parent_id": "one", "note": "Child text"},
    ]
    connected, roots = harness.connect_roots(rows)
    assert roots == 1
    assert connected[0]["parent_id"] == harness.ROOT
    assert connected[1]["parent_id"] == "one"
    assert connected[0]["note"] == rows[0]["note"]
    assert rows[0]["parent_id"] == "absent"
    assert harness.snapshot_rows({"nodes_export": {"nodes": rows}}) is rows
    assert harness.snapshot_rows({"nodes": rows}) is rows


def test_digest_includes_note_content_parent_and_order():
    first = {"id": "one", "note": "First", "children": [{"id": "two", "note": "Second"}]}
    second = {"id": "one", "note": "Changed", "children": [{"id": "two", "note": "Second"}]}
    assert harness.tree_digest(first)["nodes"] == 2
    assert harness.tree_digest(first) != harness.tree_digest(second)


def test_planned_arrival_math_keeps_overdue_samples(monkeypatch):
    # Deterministic clock: a fake load occupies 40 ms without an await. There
    # are three arrivals strictly inside it. Their scheduling delay must not
    # vanish just because the loop could not start the fast handlers.
    now = [0.0]
    monkeypatch.setattr(harness.time, "perf_counter", lambda: now[0])

    async def project():
        now[0] += 0.040
        return {"final_tree": None}

    async def probe(kind, ordinal):
        pass

    result = asyncio.run(harness.measure_group(
        1, project, probe, interval=0.010, idle_seconds=0.010,
    ))
    for kind in ("read", "edit"):
        samples = result[kind]["samples"]
        assert len(samples) == 3
        assert [row["latency_ms"] for row in samples] == pytest.approx([30, 20, 10])
        assert result[kind]["latency"]["max_ms"] == pytest.approx(30)
        assert result[kind]["dispatch"]["max_ms"] == 0


def test_small_fixture_dispatch_and_projection_smoke(tmp_path):
    # Real cache, registry, read/edit handlers, typed mutation regions and lens
    # projection on eight tiny notes. This is a smoke check, NOT timing evidence.
    rows = [
        {"id": f"fixture-{index}", "parent_id": None, "name": "Fixture node",
         "note": "A worker uses a process", "priority": index}
        for index in range(8)
    ]
    result = asyncio.run(harness.run_measurement(
        rows, tmp_path, loads=(0, 1, 2, 3), interval=0.001, idle_seconds=0.005,
    ))
    assert result["source_nodes"] == 8
    assert result["client_reads"] > 0 and result["client_writes"] > 0
    assert [group["load"] for group in result["groups"]] == [0, 1, 2, 3]
    for group in result["groups"][1:]:
        assert len(group["sift_wall_s"]) == group["load"]
        assert group["projection"]["nodes"] == 9


def test_load_failure_joins_other_submitted_projections():
    calls = []

    async def project():
        ordinal = len(calls)
        calls.append("started")
        if ordinal == 0:
            raise ValueError("Fixture failure")
        await asyncio.sleep(0.001)
        calls[ordinal] = "joined"
        return {"final_tree": None}

    async def probe(kind, ordinal):
        pass

    with pytest.raises(ValueError, match="Fixture failure"):
        asyncio.run(harness.measure_group(
            2, project, probe, interval=0.001, idle_seconds=0.001,
        ))
    assert calls == ["started", "joined"]


def test_cli_copies_input_isolates_runtime_and_removes_temporary_data(tmp_path, monkeypatch):
    from workflowy_mcp import server  # noqa: F401 - metadata records this import

    source = tmp_path / "snapshot.json"
    original = b'{"nodes": [{"id": "fixture", "note": "Private text"}]}'
    source.write_bytes(original)
    scratch = tmp_path / "scratch"
    output = tmp_path / "result.json"
    previous_runtime = os.environ.get("WORKFLOWY_MCP_TEST_RUNTIME_DIR")
    seen = {}

    async def fake_run(rows, temp, **options):
        seen.update(options)
        assert rows == [{"id": "fixture", "note": "Private text"}]
        assert (temp / source.name).read_bytes() == original
        assert os.environ["WORKFLOWY_MCP_TEST_RUNTIME_DIR"] == str(temp / "runtime")
        return {"groups": []}

    monkeypatch.setattr(harness, "run_measurement", fake_run)
    monkeypatch.setattr(harness.subprocess, "check_output", lambda *args, **kwargs: "fixture\n")
    assert harness.main([
        "--snapshot", str(source), "--scratch", str(scratch), "--output", str(output),
        "--query", "map.*refresh", "--interval", "0.02", "--idle-seconds", "0.03",
    ]) == 0
    assert seen == {"query": "map.*refresh", "interval": 0.02, "idle_seconds": 0.03}
    assert source.read_bytes() == original
    assert list(scratch.iterdir()) == []
    assert os.environ.get("WORKFLOWY_MCP_TEST_RUNTIME_DIR") == previous_runtime
    result = json.loads(output.read_text())
    assert result["snapshot_name"] == source.name
    assert len(result["snapshot_sha256"]) == 64
    assert "Private text" not in output.read_text()
