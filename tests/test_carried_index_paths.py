"""I1 CI-PATHS witnesses through the real transition and journal owners."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from workflowy_mcp import cache_index as ci
from workflowy_mcp.coherence.operation_cache import cache_operation_boundary, current_operation_cache
from test_carried_index import equivalent, isolated_registry, rows, view
from test_coherence_s03_transition_cow import _make_client, _populate, _node_model, _seed_lineage


@pytest.mark.parametrize("path", ["G5-02", "G5-03", "G5-04", "G5-05", "G5-06", "G5-07"])
def test_bridge_paths_carry_and_keep_the_old_pin(tmp_path, monkeypatch, path):
    client, _jobs, snapshots = _make_client(tmp_path, monkeypatch)
    _seed_lineage(client, snapshots)
    assert client._load_nodes_export_cache_from_disk()
    before = client._cache_view_publisher.capture()
    equivalent(before)
    async def scenario():
        async with cache_operation_boundary(client, "carried:bridge"):
            if path == "G5-02":
                client._apply_create_to_nodes_export_cache(_node_model("new", name="new"), parent_id="A")
            elif path == "G5-03":
                client._apply_update_to_nodes_export_cache(_node_model("B", name="changed"))
            elif path == "G5-04":
                client._apply_delete_to_nodes_export_cache("B")
            elif path == "G5-05":
                client._apply_move_to_nodes_export_cache("B", None)
            elif path == "G5-06":
                assert await client.update_cached_node_name("A", "alpha")  # identical text
            else:
                assert await client.update_cached_node_note("B", "direct G5-07 witness")
            successor = client._cache_view_publisher.capture()
            assert current_operation_cache().view is successor  # G5-12, no overlay build
            equivalent(successor)
            assert successor is not before
            assert (successor.epoch_id, successor.adopted_sequence) == (before.epoch_id, before.adopted_sequence)
            for family in ci._FAMILIES.values():
                assert family.counters["carries"] >= 1
    asyncio.run(scenario())
    equivalent(before)


def test_g5_13_real_cross_generation_own_write_overlay_uses_explicit_pin(tmp_path, monkeypatch):
    client, _jobs, snapshots = _make_client(tmp_path, monkeypatch)
    _seed_lineage(client, snapshots)
    assert client._load_nodes_export_cache_from_disk()
    async def scenario():
        async with cache_operation_boundary(client, "carried:overlay") as snapshot:
            base = snapshot.view
            equivalent(base)
            client._publish_lineage_view({"nodes": [{"id": "A", "name": "new epoch"}, {"id": "B", "parent_id": "A"}]},
                                         epoch_number=base.epoch_number + 1, epoch_id="f" * 32,
                                         adopted_sequence=0, snapshot_timestamp="now",
                                         account_scope_id=client._safe_account_scope_id(), publication_kind="full_refresh")
            client._apply_update_to_nodes_export_cache(_node_model("B", name="own write"))
            live, overlay = client._cache_view_publisher.capture(), current_operation_cache().view
            assert overlay is not live and overlay.epoch_id == base.epoch_id
            entry = ci._ENTRIES[id(overlay)]
            assert entry.derived and entry.base() is base
            equivalent(live)
            equivalent(overlay)
            assert all(spec.base[0] is live for spec in ci._FAMILIES.values())
    asyncio.run(scenario())


def test_g5_15_direct_journal_transaction_view_carries():
    from workflowy_mcp.coherence.effects import SemanticEffect, apply_journal_transaction
    before = replace(view(rows()), account_scope_id="a" * 32)
    equivalent(before)
    record = SimpleNamespace(sequence=1, account_scope_id="a" * 32,
                             effects=[SemanticEffect.node_fields("root", ["name"], {"name": "journal name"})])
    after = apply_journal_transaction(before, record, expected_sequence=1)
    assert after.adopted_sequence == 1
    equivalent(after)
    assert all(spec.counters["carries"] == 1 for spec in ci._FAMILIES.values())
