"""S03-B1 consumer-migration parity tests (§14.4).

One adoption per operation; one-view identity across nested helpers; the
export alias contract (§9); same-operation read-your-writes for repeated
plan/commit loops; concurrent operations legitimately holding different
generations.
"""

from __future__ import annotations

import asyncio
from functools import wraps
from pathlib import Path

import pytest
from coherence_harness import NOW, s02_node

from workflowy_mcp.coherence import (
    initialize_manifest_if_absent,
    manifest_with_updates,
    new_bootstrap_manifest,
    write_manifest,
)
from workflowy_mcp.coherence.operation_cache import (
    cache_operation_boundary,
    current_operation_cache,
)
from workflowy_mcp.coherence.snapshot_store import (
    new_snapshot_candidate_path,
    write_snapshot_candidate,
)


def async_test(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return wrapper


BASE_NODES = [
    s02_node("A", name="alpha"),
    s02_node("B", name="beta", parent_id="A"),
    s02_node("C", name="gamma", parent_id="B"),
]


def _make_client(tmp_path: Path, monkeypatch):
    from pydantic import SecretStr

    from workflowy_mcp.client.api_client_core import WorkFlowyClientCore
    from workflowy_mcp.models import APIConfiguration

    jobs_root = tmp_path / "cartographer_jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    snapshot_dir = tmp_path / "snapshots"
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(
        "workflowy_mcp.carto_job_governance.get_cartographer_jobs_dir",
        lambda: jobs_root,
    )

    def _runtime_subdir(*parts):
        if parts == ("nodes_export_cache",):
            snapshot_dir.mkdir(parents=True, exist_ok=True)
            return snapshot_dir
        return tmp_path.joinpath(*parts)

    monkeypatch.setattr(
        "workflowy_mcp.client.api_client_core.get_runtime_subdir", _runtime_subdir
    )
    config = APIConfiguration(
        api_key=SecretStr("test-key-1234"), base_url="https://workflowy.com/api/v1"
    )
    return WorkFlowyClientCore(config), jobs_root, snapshot_dir


def _make_lineage_client(tmp_path: Path, monkeypatch, nodes=BASE_NODES):
    probe, _jr, snapshot_dir = _make_client(tmp_path, monkeypatch)
    paths = probe._coherence_paths()
    manifest = initialize_manifest_if_absent(
        paths, new_bootstrap_manifest(paths.account_root.name, now=NOW)
    )
    candidate = write_snapshot_candidate(
        new_snapshot_candidate_path(snapshot_dir),
        {"nodes": list(nodes)},
        account_scope_id=paths.account_root.name,
        epoch_number=manifest.epoch_number,
        epoch_id=manifest.epoch_id,
        incorporated_through_seq=0,
        publication_kind="full_refresh",
    )
    write_manifest(
        paths,
        manifest_with_updates(
            manifest, base_snapshot_path=candidate, coherence_mode="transition"
        ),
        expected_epoch_id=manifest.epoch_id,
        expected_head_seq=0,
    )
    client, _jr2, _sd2 = _make_client(tmp_path, monkeypatch)
    return client, paths


def _rename_transform(node_id: str, new_name: str):
    def _transform(working):
        for index, node in enumerate(working["nodes"]):
            if node.get("id") == node_id:
                patched = dict(node)
                patched["name"] = new_name
                working["nodes"][index] = patched
                return
        raise AssertionError(f"target {node_id} missing")

    return _transform


# ---------------------------------------------------------------------------
# One adoption per operation, across nested helper calls
# ---------------------------------------------------------------------------


@async_test
async def test_one_adoption_per_operation_despite_nested_helpers(tmp_path, monkeypatch):
    """§7.1: handle resolution, map building, and export all ride the ONE
    adoption captured at the operation boundary — zero re-adoptions."""
    client, _paths = _make_lineage_client(tmp_path, monkeypatch)
    adoption_calls = {"count": 0}
    original = client._adopt_coherence_head

    async def counting(**kwargs):
        adoption_calls["count"] += 1
        return await original(**kwargs)

    client._adopt_coherence_head = counting

    from workflowy_mcp.client.api_client_nexus import (
        load_nodes_by_id_from_cache,
        resolve_uuid_like_node_handle,
    )

    async with cache_operation_boundary(client, "op") as snapshot:
        # Nested consumers: accessor, loader, resolver, explicit map threading.
        nodes = client._get_nodes_export_cache_nodes()
        assert nodes is snapshot.view.nodes_export["nodes"]
        mapping = load_nodes_by_id_from_cache(snapshot)
        assert mapping is snapshot.nodes_by_id
        mapping2 = load_nodes_by_id_from_cache(snapshot.view)
        assert mapping2 is snapshot.nodes_by_id
        resolved = resolve_uuid_like_node_handle("A", mapping)
        assert resolved["success"] and resolved["input_kind"] == "exact_uuid"
        # A resolver self-load inside the boundary funnels through the SAME view
        # (a fresh map built from the pinned view's nodes — node OBJECTS shared).
        resolved2 = resolve_uuid_like_node_handle("B", client=client)
        assert resolved2["success"]
        assert resolved2["nodes_by_id"]["B"] is snapshot.nodes_by_id["B"]

    assert adoption_calls["count"] == 1


@async_test
async def test_loader_client_form_reads_task_local_snapshot(tmp_path, monkeypatch):
    """§8.1: the loader's client form never independently reacquires — it
    reads the task-local snapshot (or fails loudly with none active)."""
    from workflowy_mcp.client.api_client_nexus import load_nodes_by_id_from_cache
    from workflowy_mcp.coherence.errors import CacheViewError

    client, _paths = _make_lineage_client(tmp_path, monkeypatch)
    with pytest.raises(CacheViewError, match="no operation cache snapshot"):
        load_nodes_by_id_from_cache(client)
    async with cache_operation_boundary(client, "op") as snapshot:
        assert load_nodes_by_id_from_cache(client)["A"] is snapshot.nodes_by_id["A"]


# ---------------------------------------------------------------------------
# §9 export alias contract
# ---------------------------------------------------------------------------


@async_test
async def test_export_alias_escape(tmp_path, monkeypatch):
    """§9 (steps 1-5): capture view A; export from its snapshot; publish view
    B; mutate a caller-owned working copy; neither A nor B changes."""
    client, _paths = _make_lineage_client(tmp_path, monkeypatch)

    from workflowy_mcp.client.api_client_etch import export_nodes_impl

    async with cache_operation_boundary(client, "op") as snapshot_a:
        # (2) obtain the export result from the captured snapshot.
        data = await export_nodes_impl(client, node_id=None, use_cache=True)
        # S03 §9 + the S02-ledger-8 shallow wrapper: the whole-vault cache-hit
        # result is a NEW top-level wrapper dict (never patched into the view),
        # whose ``nodes`` list IS the pinned view's own immutable list — the
        # caller never receives a mutable alias of the publisher's live global.
        assert data is not snapshot_a.view.nodes_export
        assert data["nodes"] is snapshot_a.view.nodes_export["nodes"]
        names_a = {n["id"]: n["name"] for n in data["nodes"]}
        assert names_a == {"A": "alpha", "B": "beta", "C": "gamma"}

        # (3) publish view B (a same-generation COW patch).
        client.publish_local_cache_view(
            _rename_transform("A", "alpha-renamed"),
            reason="test rename",
        )
        # (4) mutate a caller-owned working copy.
        working_copy = {"nodes": [dict(n) for n in data["nodes"]]}
        working_copy["nodes"][0]["name"] = "caller-mutated"

        # (5) neither A nor B changed: A keeps its pinned content, B carries
        # only the COW rename — never the caller's mutation.
        assert snapshot_a.view.nodes_by_id["A"]["name"] == "alpha"
        current = client._cache_view_publisher.capture()
        assert current.nodes_by_id["A"]["name"] == "alpha-renamed"
        assert "caller-mutated" not in {
            n.get("name") for n in current.nodes_export["nodes"]
        }


@async_test
async def test_export_refresh_branch_still_works_boundaryless(tmp_path, monkeypatch):
    """§9 compatibility: the _allow_api_refresh path (refresh authority) is
    untouched by the snapshot contract."""
    client, _paths = _make_lineage_client(tmp_path, monkeypatch)
    refreshed = {"count": 0}

    async def fake_refresh(**kwargs):
        refreshed["count"] += 1

    client.refresh_nodes_export_cache = fake_refresh  # type: ignore[method-assign]

    from workflowy_mcp.client.api_client_etch import export_nodes_impl

    # Populated publisher + no boundary + _allow_api_refresh=False -> the
    # legacy fallback (property read) works without a snapshot.
    data = await export_nodes_impl(client, node_id=None, use_cache=True)
    assert {n["id"] for n in data["nodes"]} == {"A", "B", "C"}
    assert refreshed["count"] == 0


# ---------------------------------------------------------------------------
# Repeated plan/commit loops (Q3/Q4 pattern)
# ---------------------------------------------------------------------------


@async_test
async def test_repeated_plan_commit_loops_observe_prior_patches(tmp_path, monkeypatch):
    """§6.3/§14.4: repeated same-operation COW cycles each observe the prior
    patch, with adopted markers pinned end-to-end."""
    client, _paths = _make_lineage_client(tmp_path, monkeypatch)
    async with cache_operation_boundary(client, "op") as snapshot:
        base_seq = snapshot.view.adopted_sequence
        client.publish_local_cache_view(
            _rename_transform("A", "alpha-1"), reason="step 1"
        )
        assert current_operation_cache().nodes_by_id["A"]["name"] == "alpha-1"
        client.publish_local_cache_view(
            _rename_transform("B", "beta-1"), reason="step 2"
        )
        final = current_operation_cache()
        assert final.nodes_by_id["A"]["name"] == "alpha-1"
        assert final.nodes_by_id["B"]["name"] == "beta-1"
        assert final.view.adopted_sequence == base_seq
        assert final.operation_id == snapshot.operation_id


@async_test
async def test_post_mutation_verifier_observes_own_writes(tmp_path, monkeypatch):
    """The _merge_slice_groups/_purge_apply_impl pattern: plan against the
    pinned view, commit (COW), verify against the ADVANCED task snapshot —
    one epoch/sequence end-to-end."""
    client, _paths = _make_lineage_client(tmp_path, monkeypatch)
    client._mark_nodes_export_dirty(["A"])
    async with cache_operation_boundary(client, "op") as snapshot:
        # Plan: the verifier would read the pinned view here.
        assert snapshot.nodes_by_id["A"]["name"] == "alpha"
        # Commit (the mutation family's eager patch, transition-COW form).
        client.publish_local_cache_view(
            _rename_transform("A", "alpha #merged"),
            reason="merge tag apply",
            commit=lambda: client._nodes_export_dirty_ids.discard("A"),
        )
        # Verify: reads its own write + the welded dirty commit.
        verifier = current_operation_cache()
        assert verifier.nodes_by_id["A"]["name"] == "alpha #merged"
        assert verifier.dirty_ids == frozenset()
        assert verifier.view.epoch_id == snapshot.view.epoch_id
        assert verifier.view.adopted_sequence == snapshot.view.adopted_sequence


# ---------------------------------------------------------------------------
# Concurrent operations hold different generations legitimately
# ---------------------------------------------------------------------------


@async_test
async def test_two_operations_may_hold_different_heads(tmp_path, monkeypatch):
    """§12.1: T1 keeps its pinned generation while T2 adopts a newer one;
    neither disturbs the other's objects."""
    from workflowy_mcp.coherence.effects import SemanticEffect
    from workflowy_mcp.coherence.journal_store import append_journal_transaction

    client, paths = _make_lineage_client(tmp_path, monkeypatch)
    from workflowy_mcp.coherence.operation_cache import (
        cache_operation_boundary as boundary,
    )
    from workflowy_mcp.coherence.operation_cache import (
        create_isolated_context_task,
    )

    async with cache_operation_boundary(client, "t1") as t1:
        head_before = t1.view.adopted_sequence
        # Another writer appends a journal record; a SECOND, independently
        # dispatched operation adopts the tail (T1 stays pinned).
        import os as _os

        from workflowy_mcp.coherence.schema import JournalProducer

        append_journal_transaction(
            paths,
            operation_kind="test",
            effects=[
                SemanticEffect.node_create(
                    s02_node("D", name="delta", parent_id="C")
                )
            ],
            producer=JournalProducer(
                pid=_os.getpid(),
                pid_create_time=1.0,
                owner_kind="process",
                ownership_kind="none",
            ),
        )

        async def second_operation():
            async with boundary(client, "t2") as t2:
                return t2

        t2 = await create_isolated_context_task(second_operation())
        assert t2.view.adopted_sequence == head_before + 1
        assert t2.nodes_by_id["D"]["name"] == "delta"
        # T1 remains pinned at its original generation, objects untouched.
        assert t1.view.adopted_sequence == head_before
        assert "D" not in t1.nodes_by_id
        assert current_operation_cache() is t1


@async_test
async def test_same_operation_subtask_inherits_snapshot(tmp_path, monkeypatch):
    """§7.3/F2: a short-lived same-operation subtask legitimately inherits
    the captured snapshot (plain create_task copies the context)."""
    client, _paths = _make_lineage_client(tmp_path, monkeypatch)
    async with cache_operation_boundary(client, "op") as snapshot:
        async def child_read():
            return current_operation_cache(required=False)

        child = asyncio.create_task(child_read())
        assert await child is snapshot


@async_test
async def test_isolated_task_establishes_own_boundary(tmp_path, monkeypatch):
    """§7.3/F2: a NEW-operation spawn through the isolated-context helper
    starts with NO snapshot and must establish its own boundary."""
    from workflowy_mcp.coherence.operation_cache import (
        cache_operation_boundary as boundary,
    )
    from workflowy_mcp.coherence.operation_cache import (
        create_isolated_context_task,
    )

    client, _paths = _make_lineage_client(tmp_path, monkeypatch)
    async with cache_operation_boundary(client, "parent") as parent_snapshot:
        async def new_operation():
            # No inherited snapshot...
            assert current_operation_cache(required=False) is None
            # ...it establishes its own.
            async with boundary(client, "child-op") as child_snapshot:
                return child_snapshot

        task = create_isolated_context_task(new_operation())
        child_snapshot = await task
        assert child_snapshot is not parent_snapshot
        assert child_snapshot.operation_id != parent_snapshot.operation_id
        # The parent's context is intact after the child completes.
        assert current_operation_cache() is parent_snapshot
