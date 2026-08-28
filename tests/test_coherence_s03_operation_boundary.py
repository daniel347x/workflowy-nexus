"""S03-A seal — operation-boundary authority tests (items 4, 8)."""

from __future__ import annotations

import asyncio
from functools import wraps
from pathlib import Path

import pytest
from coherence_harness import NOW, s02_node

from workflowy_mcp.coherence import (
    initialize_manifest_if_absent,
    is_unpopulated_view,
    manifest_with_updates,
    new_bootstrap_manifest,
    write_manifest,
)
from workflowy_mcp.coherence.errors import CoherenceStateMissingError
from workflowy_mcp.coherence.operation_cache import (
    cache_operation_boundary,
    capture_operation_cache,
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


BASE_NODES = [s02_node("A", name="alpha"), s02_node("B", name="beta", parent_id="A")]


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


def _make_lineage_client(tmp_path: Path, monkeypatch):
    """A client whose manifest references a real base snapshot (populated)."""

    probe, _jr, snapshot_dir = _make_client(tmp_path, monkeypatch)
    paths = probe._coherence_paths()
    manifest = initialize_manifest_if_absent(
        paths, new_bootstrap_manifest(paths.account_root.name, now=NOW)
    )
    candidate = write_snapshot_candidate(
        new_snapshot_candidate_path(snapshot_dir),
        {"nodes": BASE_NODES},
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
        raise AssertionError(f"target {node_id} missing from working payload")

    return _transform


# ---------------------------------------------------------------------------
# Seal item 8 — never turn the sentinel into an empty-vault snapshot
# ---------------------------------------------------------------------------


@async_test
async def test_low_level_adoption_may_return_sentinel(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)  # bootstrap, no base
    result = await client._adopt_coherence_head()
    assert result.disposition == "already_current"
    assert is_unpopulated_view(result.view)


@async_test
async def test_capture_rejects_unpopulated_sentinel(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    with pytest.raises(CoherenceStateMissingError, match="cache refresh"):
        await capture_operation_cache(client, "test-op")
    # No ContextVar was set by the refusal.
    assert current_operation_cache(required=False) is None


@async_test
async def test_boundary_does_not_yield_on_sentinel(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    entered = {"flag": False}
    with pytest.raises(CoherenceStateMissingError):
        async with cache_operation_boundary(client, "test-op"):
            entered["flag"] = True
    assert entered["flag"] is False
    assert current_operation_cache(required=False) is None


@async_test
async def test_capture_succeeds_once_base_published(tmp_path, monkeypatch):
    client, _paths = _make_lineage_client(tmp_path, monkeypatch)
    async with cache_operation_boundary(client, "op") as snapshot:
        assert snapshot.nodes_by_id["A"]["name"] == "alpha"
        assert snapshot.nodes_export is snapshot.view.nodes_export
        # Nested boundary reuses the SAME snapshot (no second adoption).
        async with cache_operation_boundary(client, "nested") as nested:
            assert nested is snapshot
    # Context resets after the boundary.
    assert current_operation_cache(required=False) is None


# ---------------------------------------------------------------------------
# Seal item 4 — cumulative same-generation COW semantics (real tasks)
# ---------------------------------------------------------------------------


@async_test
async def test_cumulative_cow_task_semantics(tmp_path, monkeypatch):
    """Deterministic W1 sequence (seal-2 item 3):

    1. T1 enters its boundary and captures S.
    2. T1 spawns a sibling while its ContextVar carries S.
    3. The sibling WAITS for T2's publication before reading.
    4. T2 (independent task) publishes B.name = "beta-t2".
    5. The sibling then reads B from its inherited (copied) snapshot and
       must still see "beta" — it retains S AFTER T2's publication.
    6. T1 itself still sees S (B == "beta") before publishing.
    7. T1 publishes its own A change and advances to the cumulative
       successor containing BOTH writes (A from T1, B from T2).
    8. A child spawned after T1's publication inherits the advanced
       snapshot.

    No assertion that one task's ContextVar write retroactively rewrites an
    already-spawned sibling (W1-prohibited expectation).
    """

    client, _paths = _make_lineage_client(tmp_path, monkeypatch)
    t1_ready = asyncio.Event()
    t2_done = asyncio.Event()
    reads: dict[str, str] = {}

    async def t1() -> None:
        async with cache_operation_boundary(client, "t1") as snap_s:
            s_view = snap_s.view

            async def sibling() -> None:
                # Deterministic: read ONLY after T2's publication landed.
                await t2_done.wait()
                reads["sibling_B"] = current_operation_cache().nodes_by_id["B"]["name"]

            sibling_task = asyncio.create_task(sibling())
            t1_ready.set()
            await t2_done.wait()
            await sibling_task

            # T1 never passively saw T2's publication: still pinned to S.
            assert current_operation_cache().view is s_view
            assert current_operation_cache().nodes_by_id["B"]["name"] == "beta"

            # T1 publishes its own transform: rebases onto B and advances.
            client.publish_local_cache_view(
                _rename_transform("A", "alpha-t1"), reason="t1-patch"
            )
            advanced = current_operation_cache()
            assert advanced is not None
            assert advanced.view is not s_view
            assert advanced.operation_id == snap_s.operation_id
            assert advanced.view.epoch_id == s_view.epoch_id
            assert advanced.view.adopted_sequence == s_view.adopted_sequence
            # B′ contains BOTH writes.
            assert advanced.nodes_by_id["A"]["name"] == "alpha-t1"
            assert advanced.nodes_by_id["B"]["name"] == "beta-t2"

            async def child() -> None:
                reads["child_A"] = current_operation_cache().nodes_by_id["A"]["name"]
                reads["child_B"] = current_operation_cache().nodes_by_id["B"]["name"]

            # A child spawned AFTER the publication inherits the advanced snapshot.
            await asyncio.create_task(child())
            assert reads["child_A"] == "alpha-t1"
            assert reads["child_B"] == "beta-t2"

    async def t2() -> None:
        await t1_ready.wait()
        async with cache_operation_boundary(client, "t2"):
            client.publish_local_cache_view(
                _rename_transform("B", "beta-t2"), reason="t2-patch"
            )
        t2_done.set()

    await asyncio.gather(t1(), t2())

    # The pre-publication sibling legitimately retained S (W1: no rewrite),
    # read AFTER T2's publication, and still sees S's B.
    assert reads["sibling_B"] == "beta"
