"""CUT-2A end-state witnesses; isolated lineages and fake transport only."""

from __future__ import annotations

import asyncio

from coherence_harness import publish_fixture_head, s02_node
from test_coherence_s03_operation_boundary import _make_lineage_client, async_test

from workflowy_mcp.coherence.operation_cache import (
    cache_operation_boundary,
    current_operation_cache,
)
from workflowy_mcp.coherence.schema import read_manifest


@async_test
async def test_full_joined_and_compat_publications_pin_local_epoch_without_adoption(
    tmp_path, monkeypatch
):
    """T03: both real full wrappers and compat publish before a new boundary."""
    from workflowy_mcp.client import api_client_etch
    from workflowy_mcp.coherence import adoption, refresh_authority

    client, paths = _make_lineage_client(tmp_path, monkeypatch)
    adoptions = []

    async def forbidden_adoption(*args, **kwargs):
        adoptions.append((args, kwargs))
        raise AssertionError("daemon publication/boundary performed adoption")

    monkeypatch.setattr(client, "_adopt_coherence_head", forbidden_adoption)
    monkeypatch.setattr(adoption, "adopt_manifest_head", forbidden_adoption)
    fetch_started = asyncio.Event()
    joined = asyncio.Event()
    release_fetch = asyncio.Event()
    fetches = []
    join_outcomes = []
    real_join = refresh_authority._join_refresh

    async def observe_join(*args, **kwargs):
        joined.set()
        outcome = await real_join(*args, **kwargs)
        join_outcomes.append(outcome)
        return outcome

    async def fake_fetch(*args, **kwargs):
        fetches.append("fetch")
        fetch_started.set()
        await release_fetch.wait()
        return {"nodes": [s02_node("A", name="fresh"), s02_node("B", name="beta")]}

    monkeypatch.setattr(refresh_authority, "_join_refresh", observe_join)
    monkeypatch.setattr(api_client_etch, "fetch_nodes_export_uncached", fake_fetch)
    client._mark_nodes_export_dirty(["A", "B"])
    observed = {}

    async def refresh_and_capture(label):
        result = await client.refresh_nodes_export_cache(settle_seconds=0)
        manifest = read_manifest(paths, required=True)
        async with cache_operation_boundary(client, label) as snapshot:
            assert snapshot.view.epoch_number == manifest.epoch_number
            assert snapshot.view.epoch_id == manifest.epoch_id
            assert snapshot.nodes_by_id["A"]["name"] == "fresh"
            assert snapshot.dirty_ids == frozenset()
            assert snapshot.view is client._capture_view_and_dirty()[0]
            observed[label] = snapshot.view
        return result

    owner = asyncio.create_task(refresh_and_capture("owner"))
    await fetch_started.wait()
    joiner = asyncio.create_task(refresh_and_capture("joiner"))
    await joined.wait()
    assert fetches == ["fetch"]
    release_fetch.set()
    owner_result, joined_result = await asyncio.gather(owner, joiner)
    assert owner_result["success"] is True
    assert owner_result["deduplicated"] is False
    assert joined_result["success"] is True
    assert len(join_outcomes) == 1 and join_outcomes[0].status == "joined"
    assert joined_result["deduplicated"] is True
    assert owner_result["epoch_id"] == joined_result["epoch_id"]
    assert observed["owner"].epoch_id == observed["joiner"].epoch_id
    assert fetches == ["fetch"]

    client._mark_nodes_export_dirty(["A", "B"])
    compat_result = await client.patch_nodes_export_snapshot_on_disk(
        [{"id": "A", "name": "patched"}]
    )
    assert compat_result["success"] is True
    manifest = read_manifest(paths, required=True)
    async with cache_operation_boundary(client, "compat") as snapshot:
        assert snapshot.view.epoch_id == manifest.epoch_id
        assert snapshot.view.epoch_number == observed["owner"].epoch_number + 1
        assert snapshot.nodes_by_id["A"]["name"] == "patched"
        assert snapshot.nodes_by_id["B"]["name"] == "beta"
        assert snapshot.dirty_ids == frozenset({"B"})
        assert snapshot.view is client._capture_view_and_dirty()[0]
    assert adoptions == []
    await client.close()


@async_test
async def test_carto_seams_recapture_current_view_without_repinning_execution(
    tmp_path, monkeypatch
):
    """T04: initial kwargs use T1; selection and each admission retry use T2."""
    from workflowy_mcp import server
    from workflowy_mcp.coherence import adoption
    from workflowy_mcp.coherence.effects import SemanticEffect
    from workflowy_mcp.coherence.journal_store import append_journal_transaction
    from workflowy_mcp.coherence.schema import JournalProducer

    import os

    client, paths = _make_lineage_client(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "get_client", lambda: client)
    adoptions = []

    async def forbidden_adoption(*args, **kwargs):
        adoptions.append((args, kwargs))
        raise AssertionError("Cartographer seam performed adoption")

    monkeypatch.setattr(client, "_adopt_coherence_head", forbidden_adoption)
    monkeypatch.setattr(adoption, "adopt_manifest_head", forbidden_adoption)
    async with cache_operation_boundary(client, "execution-t1") as t1:
        append_journal_transaction(
            paths,
            operation_kind="test",
            effects=[SemanticEffect.node_create(s02_node("T2", name="second"))],
            producer=JournalProducer(
                pid=os.getpid(), pid_create_time=1.0,
                owner_kind="process", ownership_kind="none",
            ),
        )
        t2 = publish_fixture_head(client, paths)
        assert current_operation_cache() is t1
        assert t2.adopted_sequence == t1.view.adopted_sequence + 1
        assert "T2" not in t1.nodes_by_id
        captures = []
        real_capture = client._capture_view_and_dirty

        def counted_capture():
            pair = real_capture()
            captures.append(pair)
            return pair

        def forbidden_reload(*args, **kwargs):
            raise AssertionError("Cartographer seam reloaded a snapshot")

        monkeypatch.setattr(client, "_capture_view_and_dirty", counted_capture)
        monkeypatch.setattr(client, "_load_nodes_export_cache_from_disk", forbidden_reload)
        monkeypatch.setattr(
            "workflowy_mcp.coherence.snapshot_store.read_snapshot_envelope",
            forbidden_reload,
        )
        kwargs = server._carto_admission_coherence_kwargs(
            root_uuid="A", mode="file", source_regime="test"
        )
        assert kwargs["live_mutation_lease_view"] is t1.nodes_by_id
        assert kwargs["footprint_basis_sequence"] == t1.view.adopted_sequence
        assert kwargs["footprint_basis_epoch_id"] == t1.view.epoch_id
        selection = await server._carto_select_live_basis(client, "performed")
        assert selection["cache_by_id"] is t2.nodes_by_id
        assert selection["live_basis_lineage"] == {
            "account_scope_id": t2.account_scope_id,
            "epoch_number": t2.epoch_number,
            "epoch_id": t2.epoch_id,
            "adopted_sequence": t2.adopted_sequence,
        }
        manifest = read_manifest(paths, required=True)
        assert selection["snapshot_path"] == manifest.base_snapshot_path
        assert selection["snapshot_lineage"] == {
            "account_scope_id": manifest.account_scope_id,
            "epoch_number": manifest.epoch_number,
            "epoch_id": manifest.epoch_id,
            "incorporated_through_seq": manifest.base_incorporated_through_seq,
        }
        assert selection["freshness_disposition"] == "performed"
        for _ in range(2):
            retry = await kwargs["adopt_fn"]()
            assert retry == {
                "view": t2.nodes_by_id,
                "basis_sequence": t2.adopted_sequence,
                "basis_epoch_id": t2.epoch_id,
            }
            assert retry["view"] is t2.nodes_by_id
            assert current_operation_cache() is t1
        assert len(captures) == 3
        assert all(pair[0] is t2 for pair in captures)
    assert adoptions == []
    await client.close()
