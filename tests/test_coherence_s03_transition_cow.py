"""S03-A §14.2 — transition COW bridge + client cache-view integration tests."""

from __future__ import annotations

import asyncio
import json
from functools import wraps
from pathlib import Path

import pytest
from coherence_harness import ACCOUNT_A, NOW, s02_node

from workflowy_mcp.coherence import (
    CacheView,
    SemanticEffect,
    append_journal_transaction,
    manifest_with_updates,
    read_manifest,
    write_manifest,
)
from workflowy_mcp.coherence.operation_cache import publish_local_cache_view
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


# ---------------------------------------------------------------------------
# Client factory (isolated jobs root + snapshot dir, real client semantics)
# ---------------------------------------------------------------------------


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


def _populate(client, nodes=BASE_NODES, *, epoch_id: str = "e" * 32, seq: int = 0) -> CacheView:
    return client._publish_lineage_view(
        {"nodes": [dict(n) for n in nodes]},
        epoch_number=1,
        epoch_id=epoch_id,
        adopted_sequence=seq,
        snapshot_timestamp=NOW,
        account_scope_id=ACCOUNT_A,
        clear_dirty=True,
    )


def _node_model(node_id: str, **fields):
    from workflowy_mcp.models import WorkFlowyNode

    return WorkFlowyNode(id=node_id, **fields)


# ---------------------------------------------------------------------------
# Publisher ownership + read-only derivations (H3)
# ---------------------------------------------------------------------------


def test_warm_start_builds_publisher_view(tmp_path, monkeypatch):
    # Learn the credential-derived account scope from a probe client, seed a
    # manifest + base under THAT scope, then construct the real client and
    # prove the warm start publishes the lineage view (S03 §6.1).
    from workflowy_mcp.coherence import initialize_manifest_if_absent, new_bootstrap_manifest

    probe, _jr, _sd = _make_client(tmp_path, monkeypatch)
    paths = probe._coherence_paths()

    manifest = initialize_manifest_if_absent(paths, new_bootstrap_manifest(paths.account_root.name, now=NOW))
    candidate = write_snapshot_candidate(
        new_snapshot_candidate_path(tmp_path / "snapshots"),
        {"nodes": BASE_NODES},
        account_scope_id=paths.account_root.name,
        epoch_number=0,
        epoch_id=manifest.epoch_id,
        incorporated_through_seq=0,
        publication_kind="full_refresh",
    )
    write_manifest(
        paths,
        manifest_with_updates(
            manifest,
            base_snapshot_path=candidate,
            coherence_mode="transition",
        ),
        expected_epoch_id=manifest.epoch_id,
        expected_head_seq=0,
    )

    client, _jr2, _sd2 = _make_client(tmp_path, monkeypatch)
    view = client._cache_view_publisher.capture()
    assert view.nodes_by_id["A"]["name"] == "alpha"
    assert view.epoch_id == manifest.epoch_id
    assert client._nodes_export_cache is view.nodes_export
    assert client._nodes_export_cache_timestamp is not None


def test_fresh_client_has_unpopulated_sentinel(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    assert client._nodes_export_cache is None
    assert client._nodes_export_cache_timestamp is None
    with pytest.raises(RuntimeError, match="not initialized"):
        client._get_nodes_export_cache_nodes()


def test_legacy_cache_attributes_are_read_only(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    with pytest.raises(AttributeError):
        client._nodes_export_cache = {"nodes": []}  # type: ignore[misc]
    with pytest.raises(AttributeError):
        client._nodes_export_cache_timestamp = "x"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# COW patchers: content, markers, immutability, dirty coupling
# ---------------------------------------------------------------------------


@async_test
async def test_update_cached_node_name_cow(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    _populate(client)
    before = client._cache_view_publisher.capture()

    found = await client.update_cached_node_name("A", "alpha-renamed")

    assert found is True
    after = client._cache_view_publisher.capture()
    assert after is not before
    assert after.nodes_by_id["A"]["name"] == "alpha-renamed"
    # Markers unchanged (COW bridge never advances adoption).
    assert (after.epoch_id, after.adopted_sequence) == (before.epoch_id, before.adopted_sequence)
    # The prior published view is untouched (Axiom 5).
    assert before.nodes_by_id["A"]["name"] == "alpha"
    assert before.nodes_by_id["A"] is not after.nodes_by_id["A"]


@async_test
async def test_update_cached_node_note_cow_and_missing_id(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    _populate(client)

    found = await client.update_cached_node_note("B", "note-2")
    assert found is True
    assert client._cache_view_publisher.capture().nodes_by_id["B"]["note"] == "note-2"

    missing = await client.update_cached_node_note("ZZ-none", "nope")
    assert missing is False


def test_apply_create_appends_with_parent_and_discards_dirty(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    _populate(client)
    client._mark_nodes_export_dirty(["C"])
    assert "C" in client._nodes_export_dirty_ids

    client._apply_create_to_nodes_export_cache(
        _node_model("C", name="gamma"), parent_id="A"
    )

    view = client._cache_view_publisher.capture()
    assert view.nodes_by_id["C"]["parent_id"] == "A"
    assert view.nodes_by_id["C"]["parentId"] == "A"
    assert "C" not in client._nodes_export_dirty_ids


def test_apply_update_merges_excluding_none_and_preserves_metadata(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    _populate(client)
    before = client._cache_view_publisher.capture()

    client._apply_update_to_nodes_export_cache(_node_model("A", name="alpha-2"))

    view = client._cache_view_publisher.capture()
    assert view.nodes_by_id["A"]["name"] == "alpha-2"
    # exclude_none semantics: parentage/priority not clobbered by the update.
    assert view.nodes_by_id["A"]["priority"] == before.nodes_by_id["A"]["priority"]
    with pytest.raises(RuntimeError, match="missing node"):
        client._apply_update_to_nodes_export_cache(_node_model("ZZ-none", name="x"))


def test_apply_delete_removes_subtree(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    _populate(client)

    client._apply_delete_to_nodes_export_cache("A")

    view = client._cache_view_publisher.capture()
    assert "A" not in view.nodes_by_id
    assert "B" not in view.nodes_by_id  # descendant removed too
    with pytest.raises(RuntimeError, match="missing node"):
        client._apply_delete_to_nodes_export_cache("A")


def test_apply_move_updates_parentage(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    _populate(client)

    client._apply_move_to_nodes_export_cache("B", None)

    assert client._cache_view_publisher.capture().nodes_by_id["B"]["parent_id"] is None


def test_no_published_object_is_mutated_by_patchers(tmp_path, monkeypatch):
    """§14.2 hard rule: no patcher may mutate a published dict/list/node."""

    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    _populate(client)
    frozen = client._cache_view_publisher.capture()
    frozen_json = json.dumps(frozen.nodes_export, sort_keys=True, default=str)

    client._apply_create_to_nodes_export_cache(_node_model("C", name="gamma"), parent_id="A")
    client._apply_update_to_nodes_export_cache(_node_model("A", name="alpha-2"))
    client._apply_move_to_nodes_export_cache("B", None)
    client._apply_delete_to_nodes_export_cache("C")

    assert json.dumps(frozen.nodes_export, sort_keys=True, default=str) == frozen_json


def test_patchers_raise_on_unpopulated_cache(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    with pytest.raises(RuntimeError, match="not initialized"):
        client._apply_update_to_nodes_export_cache(_node_model("A", name="x"))


# ---------------------------------------------------------------------------
# Racing semantics (§12.4) and lineage-adoption regression guard
# ---------------------------------------------------------------------------


def test_stale_expected_view_patch_rebases_onto_current(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    _populate(client)
    basis = client._cache_view_publisher.capture()

    # Another patch lands first, moving the publisher past the basis.
    client._apply_update_to_nodes_export_cache(_node_model("B", name="beta-2"))

    def _rename_a(working):
        for index, node in enumerate(working["nodes"]):
            if node["id"] == "A":
                patched = dict(node)
                patched["name"] = "alpha-stale-basis"
                working["nodes"][index] = patched
                return

    published = publish_local_cache_view(
        client._cache_view_publisher,
        _rename_a,
        expected_view=basis,  # stale — must rebase, never fail or overwrite B's patch
        reason="stale-basis-test",
    )

    assert published.nodes_by_id["A"]["name"] == "alpha-stale-basis"
    assert published.nodes_by_id["B"]["name"] == "beta-2"  # the racing patch survived


def test_lineage_adoption_never_regresses_newer_view(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    _populate(client, epoch_id="e" * 32, seq=5)
    current = client._cache_view_publisher.capture()

    returned = client._publish_lineage_view(
        {"nodes": []},
        epoch_number=1,
        epoch_id="e" * 32,
        adopted_sequence=2,  # OLDER markers
        snapshot_timestamp=NOW,
        account_scope_id=ACCOUNT_A,
    )

    assert returned is current
    assert client._cache_view_publisher.capture() is current


@async_test
async def test_adoption_rebases_tail_onto_racing_cow_patch(tmp_path, monkeypatch):
    """§5.3: a COW patch landing mid-adoption must survive — the journal tail
    rebases onto the patched same-generation view (never discarded)."""

    import os

    from workflowy_mcp.coherence import JournalProducer
    from workflowy_mcp.coherence import adoption as adoption_module

    client, jobs_root, _sd = _make_client(tmp_path, monkeypatch)
    paths = client._coherence_paths()
    manifest = read_manifest(paths, required=True)

    # Lineage: base snapshot + one committed record at seq 1.
    candidate = write_snapshot_candidate(
        new_snapshot_candidate_path(tmp_path / "snapshots"),
        {"nodes": BASE_NODES},
        account_scope_id=manifest.account_scope_id,
        epoch_number=manifest.epoch_number,
        epoch_id=manifest.epoch_id,
        incorporated_through_seq=0,
        publication_kind="full_refresh",
    )
    write_manifest(
        paths,
        manifest_with_updates(
            manifest,
            base_snapshot_path=candidate,
            coherence_mode="transition",
        ),
        expected_epoch_id=manifest.epoch_id,
        expected_head_seq=0,
    )
    manifest = read_manifest(paths, required=True)
    append_journal_transaction(
        paths,
        operation_kind="test",
        effects=[SemanticEffect.node_create(s02_node("C", name="gamma"))],
        producer=JournalProducer(
            pid=os.getpid(), pid_create_time=1.0, owner_kind="process", ownership_kind="none"
        ),
    )
    client._publish_lineage_view(
        {"nodes": [dict(n) for n in BASE_NODES]},
        epoch_number=manifest.epoch_number,
        epoch_id=manifest.epoch_id,
        adopted_sequence=0,
        snapshot_timestamp=NOW,
        account_scope_id=manifest.account_scope_id,
    )

    # Inject a COW patch precisely BETWEEN the adoption's basis capture and
    # its CAS attempt (inside the tail replay).  Fires EXACTLY ONCE: the
    # adoption's CAS then fails, retries, and rebases onto the patched view.
    real_replay = adoption_module._replay_tail_onto
    fired = {"done": False}

    def _patch_then_replay(payload, records, **kwargs):
        if not fired["done"]:
            fired["done"] = True

            def _rename(working):
                for index, node in enumerate(working["nodes"]):
                    if node["id"] == "A":
                        patched = dict(node)
                        patched["name"] = "alpha-mid-flight"
                        working["nodes"][index] = patched
                        return

            publish_local_cache_view(
                client._cache_view_publisher, _rename, reason="mid-flight"
            )
        return real_replay(payload, records, **kwargs)

    monkeypatch.setattr(adoption_module, "_replay_tail_onto", _patch_then_replay)

    result = await client._adopt_coherence_head()

    assert result.disposition == "tail_replayed"
    view = client._cache_view_publisher.capture()
    assert view.adopted_sequence == 1
    # BOTH the mid-flight local patch AND the journal effect survived.
    assert view.nodes_by_id["A"]["name"] == "alpha-mid-flight"
    assert view.nodes_by_id["C"]["name"] == "gamma"


# ---------------------------------------------------------------------------
# S02 refresh / compat-patch local-adoption integration
# ---------------------------------------------------------------------------


@async_test
async def test_refresh_adopts_through_publisher(tmp_path, monkeypatch):
    from workflowy_mcp.coherence import refresh_authority as refresh_module

    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    _populate(client, epoch_id="e" * 32, seq=0)
    client._mark_nodes_export_dirty(["A"])
    assert client._nodes_export_dirty_ids

    outcome = refresh_module.RefreshOutcome(
        status="published",
        refresh_kind="system",
        claim_id="c" * 32,
        epoch_number=2,
        epoch_id="f" * 32,
        previous_epoch_id="e" * 32,
        base_snapshot_path=None,
        incorporated_through_seq=0,
        journal_head_seq=0,
        adopted_sequence=0,
        hard_barrier_cleared=False,
        external_dirt_cleared=False,
        external_dirt_clear_failed=False,
        deduplicated=False,
        successor_refresh_performed=False,
        settle_seconds=0.0,
        node_count=2,
        snapshot_timestamp=NOW,
        nodes_export={"nodes": [s02_node("A", name="fresh"), s02_node("B", name="beta")]},
        details=None,
    )

    async def _fake_refresh(**_kwargs):
        return outcome

    monkeypatch.setattr(refresh_module, "run_full_refresh", _fake_refresh)

    result = await client.refresh_nodes_export_cache()

    assert result["success"] is True
    view = client._cache_view_publisher.capture()
    assert (view.epoch_number, view.epoch_id, view.adopted_sequence) == (2, "f" * 32, 0)
    assert view.nodes_by_id["A"]["name"] == "fresh"
    assert client._nodes_export_dirty_ids == set()
    assert client._nodes_export_cache_timestamp == NOW


@async_test
async def test_compat_patch_adoption_discards_only_patched_dirty_ids(tmp_path, monkeypatch):
    from workflowy_mcp.coherence import refresh_authority as refresh_module

    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    _populate(client, epoch_id="e" * 32, seq=0)
    client._mark_nodes_export_dirty(["A", "B"])

    outcome = refresh_module.RefreshOutcome(
        status="published",
        refresh_kind="compat_patch",
        claim_id="c" * 32,
        epoch_number=2,
        epoch_id="f" * 32,
        previous_epoch_id="e" * 32,
        base_snapshot_path=None,
        incorporated_through_seq=0,
        journal_head_seq=0,
        adopted_sequence=0,
        hard_barrier_cleared=False,
        external_dirt_cleared=False,
        external_dirt_clear_failed=False,
        deduplicated=False,
        successor_refresh_performed=False,
        settle_seconds=0.0,
        node_count=2,
        snapshot_timestamp=NOW,
        nodes_export={
            "nodes": [s02_node("A", name="patched-name"), s02_node("B", name="beta")]
        },
        details={
            "patched": 1,
            "patched_ids": ["A"],
            "missing_ids": [],
            "locked": True,
            "loaded_latest": None,
            "snapshot_path": None,
        },
    )

    async def _fake_compat(**_kwargs):
        return outcome

    monkeypatch.setattr(refresh_module, "run_compat_patch", _fake_compat)

    result = await client.patch_nodes_export_snapshot_on_disk(
        [{"id": "A", "name": "patched-name"}]
    )

    assert result["success"] is True
    view = client._cache_view_publisher.capture()
    assert view.nodes_by_id["A"]["name"] == "patched-name"
    # Only the patched id's dirty flag was discarded; B's survives.
    assert client._nodes_export_dirty_ids == {"B"}


def test_dirty_ids_mark_and_clear_are_serialized(tmp_path, monkeypatch):
    client, _jr, _sd = _make_client(tmp_path, monkeypatch)
    _populate(client)
    client._mark_nodes_export_dirty(None)  # the "*" sentinel
    assert "*" in client._nodes_export_dirty_ids
    client._mark_nodes_export_dirty(["A", "", "B"])
    assert client._nodes_export_dirty_ids == {"*", "A", "B"}
