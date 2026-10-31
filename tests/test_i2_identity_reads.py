"""I2 identity queries: scoped postings, private-map parity and loop awaits.

M20's marker partition is separate from the direct UUID/AP query cells here.
"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from workflowy_mcp import cache_index as ci
from workflowy_mcp.client import api_client_nexus as nexus
from carried_index_harness import Meter, UUID_A, UUID_B, account_rows, make_view, successor
from test_cache_metrics import pinned, reset_carried_facts
from test_carried_index import isolated_registry, view
from test_i2_scoped_reads import assert_scoped


def identity_queries(nodes):
    return {
        "prefix": nexus._resolve_uuid_with_prefix_fallback(UUID_A[:8], nodes, max_candidates=1),
        "grace": nexus._resolve_uuid_with_prefix_fallback(UUID_A[:18] + "invented", nodes),
        "ap": nexus.resolve_uuid_from_anchor_point("ABC", nodes),
        "one_ap": nexus.resolve_uuid_from_anchor_point("[ap:TGA]", nodes),
        "identity": nexus.node_identity(UUID_A, nodes),
    }


def test_i2_identity_queries_flat_across_account_doubling(monkeypatch, isolated_registry):
    """Count the published source containers, not calls to a preferred helper."""
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            base = make_view(account_rows(size))
            ci.index_facts(base, "identity")
            with pinned(base), meter.phase("same"):
                before = identity_queries(base.nodes_by_id)
            assert before["ap"]["match_count"] == 2
            assert before["prefix"]["truncated"] == 1
            assert before["identity"]["short"] == "abcdef011"
            after = successor(base, {"leaf-0000000": {"name": "[ap:UNRELATED] Renamed"}})
            ci.index_facts(after, "identity")
            with pinned(after), meter.phase("after"):
                current = identity_queries(after.nodes_by_id)
            assert current == before
            same, carried = meter.phase_counts("same"), meter.phase_counts("after")
            assert_scoped(same)
            assert_scoped(carried)
            shapes.append((same, carried, meter.phase_counts("patch")))
    assert shapes[0] == shapes[1]


@pytest.mark.parametrize("target", ["prefix", "ap", "identity"])
def test_i2_identity_cells_reject_planted_account_walk(monkeypatch, isolated_registry, target):
    meter = Meter()
    with meter.active(monkeypatch):
        v = make_view(account_rows(80))
        ci.index_facts(v, "identity")
        names = {"prefix": "_resolve_uuid_with_prefix_fallback", "ap": "resolve_uuid_from_anchor_point",
                 "identity": "node_identity"}
        args = {"prefix": (UUID_A[:8], v.nodes_by_id), "ap": ("ABC", v.nodes_by_id),
                "identity": (UUID_A, v.nodes_by_id)}
        name = names[target]
        original = getattr(nexus, name)
        with pinned(v), meter.phase("control"):
            original(*args[target])
        assert_scoped(meter.phase_counts("control"))

        def mutant(*a, **kw):
            dict(v.nodes_by_id.items())
            return original(*a, **kw)

        monkeypatch.setattr(nexus, name, mutant)
        with pinned(v), meter.phase("mutant"):
            getattr(nexus, name)(*args[target])
        with pytest.raises(AssertionError):
            assert_scoped(meter.phase_counts("mutant"))


def test_i2_identity_directory_keeps_case_grace_prefix_filter_and_ap_arbitration(isolated_registry):
    """Private-map kernels are the independent oracle for directory edges."""
    v = view([
        {"id": UUID_B, "name": "[ap:ABC] B"},
        {"id": UUID_A, "name": "⚓ [ap:aBc] A"},
        {"id": "ABCDEF01-3333-4333-8333-333333333333", "name": "[ap:UPPER] C"},
        {"id": "grp-abcdef01111141118111111111111111", "name": "Group"},
        {"id": "archived", "name": "[ap:ABC] Archived", "_nexus_archive": {"file": "x"}},
        {"id": "archive-only", "name": "[ap:ONLY] Archived", "_nexus_archive": {"file": "x"}},
        {"id": "reference", "name": "Reference [ap:ABC] is not leading"},
    ])
    ci.index_facts(v, "identity")
    private = dict(v.nodes_by_id)
    assert ci.pinned_view(private) is None
    for supplied, options in [
        (UUID_A, {}), (UUID_A[:8], {}), (UUID_A[:18] + "invented", {}),
        ("ABCDEF01", {}), ("00000000nothing", {}), ("[ap:ABC]", {}),
        ("grp-abcdef01invented", {"key_prefix": "grp-"}),
        ("abcdef01", {"key_filter": lambda uid: uid != UUID_B}),
        ("abcdef01", {"max_candidates": 1}),
    ]:
        expected = nexus._resolve_uuid_with_prefix_fallback(supplied, private, **options)
        with pinned(v):
            assert nexus._resolve_uuid_with_prefix_fallback(supplied, v.nodes_by_id, **options) == expected
    for supplied in ("[ap:ABC]", "ap:only", "[UPPER]", "bad!", "MISSING"):
        for universe in ("auto", "live", "archive"):
            expected = nexus.resolve_uuid_from_anchor_point(supplied, private, universe=universe, max_candidates=1)
            with pinned(v):
                assert nexus.resolve_uuid_from_anchor_point(
                    supplied, v.nodes_by_id, universe=universe, max_candidates=1
                ) == expected
    for uid in (UUID_A, UUID_B, "unknown"):
        expected = nexus.node_identity(uid, private)
        with pinned(v):
            assert nexus.node_identity(uid, v.nodes_by_id) == expected


# R11's real-store fixture must register before isolated_registry takes its snapshot.
from workflowy_mcp import archive_store as _i4_archive_family_registration  # noqa: F401

@pytest.mark.parametrize("origin", ["uuid", "ap", "record", "symbol-record", "generic", "reserve"])
def test_i2_identity_async_fronts_install_before_sync_query(monkeypatch, isolated_registry, origin):
    """Heavy misses carry on a worker before the reached synchronous consumer."""
    from workflowy_mcp import server

    meter = Meter()
    with meter.active(monkeypatch):
        base = make_view(account_rows(80))
        ci.index_facts(base, "identity")
        after = successor(base, {f"leaf-{i:07d}": {"name": f"[ap:NEW{i}] Name"} for i in range(80)})
        loop_thread = threading.get_ident()
        client = SimpleNamespace(_get_nodes_export_cache_nodes=lambda: after.nodes_export["nodes"])
        monkeypatch.setattr(server, "get_client", lambda: client)
        monkeypatch.setattr(server, "_rate_limiter", None)
        monkeypatch.setattr(server, "_ANCHOR_AP_ID_RESERVED_CORES", set())
        monkeypatch.setattr(server, "_ANCHOR_AP_ID_ALLOCATED_CORES", set())
        from workflowy_mcp.coherence import admission
        from workflowy_mcp import archive_store
        monkeypatch.setattr(admission, "require_cache_identity_proof", AsyncMock())
        empty_store = archive_store.ArchiveStore(folder_provider=lambda: None)
        monkeypatch.setattr(archive_store, "get_archive_store", lambda: empty_store)
        observed = []
        for name in ("_resolve_uuid_with_prefix_fallback", "resolve_uuid_from_anchor_point", "node_identity"):
            real = getattr(nexus, name)

            def checked(*a, _real=real, **kw):
                assert ci.installed_facts(after, "identity") is not None
                observed.append(_real.__name__)
                return _real(*a, **kw)

            monkeypatch.setattr(nexus, name, checked)

        async def scenario():
            with pinned(after):
                if origin in ("uuid", "ap"):
                    return await nexus.WorkFlowyClientNexus.resolve_node_handle(
                        client, UUID_A[:12] if origin == "uuid" else "[ap:TGA]",
                        after.nodes_by_id, allow_uuid=True, allow_anchor_point=True,
                        allow_symbol=False, prefer="uuid" if origin == "uuid" else "anchor_point",
                    )
                if origin in ("record", "symbol-record"):
                    async def symbol(_candidate):
                        return {"success": True, "match_count": 1,
                                "candidates": [{"uuid": UUID_A, "name": "A"}]}
                    return await nexus.resolve_node_identity_record(
                        "[ap:TGA]" if origin == "record" else "a_symbol", client=client,
                        prefer="anchor_point" if origin == "record" else "symbol",
                        **({} if origin == "record" else {"symbol_runner": symbol, "uuid_shaped_gate": lambda _: False}),
                    )
                if origin == "generic":
                    return await server._resolve_generic_node_handle_with_cache("[ap:TGA]", label="fixture")
                return await server._anchor_reserve_ap_core("FRESH", nodes_by_id=after.nodes_by_id)

        result = asyncio.run(scenario())
        assert result and observed
        assert ci.counters_snapshot()["identity"]["fresh_builds"] == 1
        assert loop_thread not in meter.patch_threads["identity"]


def test_i2_prepare_identity_private_map_does_not_index_pinned_view(isolated_registry):
    v = view([{"id": UUID_A, "name": "A"}])
    with pinned(v):
        assert asyncio.run(nexus.prepare_identity_for_read(dict(v.nodes_by_id))) is None
        assert ci.installed_facts(v, "identity") is None


@pytest.mark.parametrize("origin", ["uuid", "generic"])
@pytest.mark.parametrize("bracketed", [False, True])
def test_i2_exact_live_uuid_installs_archive_dependency_without_suspension(
    monkeypatch, isolated_registry, origin, bracketed,
):
    """M20 installs same-view marker dependencies without suspending an exact hit."""
    from workflowy_mcp import server

    v = view([{"id": UUID_A, "name": "A"}])
    client = SimpleNamespace(_get_nodes_export_cache_nodes=lambda: v.nodes_export["nodes"])
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_rate_limiter", None)
    candidate = f"[{UUID_A}]" if bracketed else UUID_A

    async def scenario():
        yielded = []
        with pinned(v):
            asyncio.get_running_loop().call_soon(yielded.append, True)
            if origin == "uuid":
                result = await nexus.WorkFlowyClientNexus.resolve_node_handle(
                    client, candidate, allow_uuid=True, allow_anchor_point=True,
                    allow_symbol=False, prefer="uuid",
                )
                assert result["resolved_uuid"] == UUID_A
            else:
                resolved, nodes = await server._resolve_generic_node_handle_with_cache(candidate, label="fixture")
                assert resolved == UUID_A and nodes is v.nodes_by_id
            assert not yielded, "an exact live UUID hit introduced an observable suspension"
            archive = ci.installed_facts(v, "archive")
            identity = ci.installed_facts(v, "identity")
            assert archive is not None and identity is not None
            assert "identity" in ci._FAMILIES["archive"].depends
            assert UUID_A in identity.membership and UUID_A not in archive.marked_ids

    asyncio.run(scenario())


def test_i2_exact_archive_key_still_prepares_the_identity_directory(isolated_registry):
    """An archived key is NOT the live primitive's exact-hit branch."""
    v = view([{"id": UUID_A, "name": "A", "_nexus_archive": {"file": "fixture"}}])

    async def scenario():
        with pinned(v):
            facts = await nexus.prepare_identity_for_read(v.nodes_by_id, uuid_candidate=UUID_A)
            assert facts is ci.installed_facts(v, "identity") and facts is not None

    asyncio.run(scenario())


def test_i2_promote_enumeration_and_frontier_buckets_flat(monkeypatch, isolated_registry):
    from workflowy_mcp import server, dock_peek_metrics as dock

    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            source = account_rows(size)
            source[3] = {**source[3], "completed": True}
            base = make_view(source)
            for family in (ci.TOPOLOGY, dock.DOCK_CHILD_TOPOLOGY):
                ci.index_facts(base, family)
            private = dict(base.nodes_by_id)
            expected = server._promote_enumerate_subtree(
                private, "target-root", children=True, include_completed=False
            )

            def query(v):
                with pinned(v):
                    result = server._promote_enumerate_subtree(
                        v.nodes_by_id, "target-root", children=True, include_completed=False
                    )
                    copied = {entry["uuid"] for entry in result}
                    skipped = sum(
                        1 for parent in copied
                        for child in dock.description_child_ids(v.nodes_by_id, parent)
                        if str(child) not in copied
                    )
                    return result, skipped

            with meter.phase("same"):
                before = query(base)
            assert before == (expected, 1)
            after = successor(base, {"leaf-0000000": {"note": "unrelated"}})
            for family in (ci.TOPOLOGY, dock.DOCK_CHILD_TOPOLOGY):
                ci.index_facts(after, family)
            with meter.phase("after"):
                assert query(after) == before
            same, carried = meter.phase_counts("same"), meter.phase_counts("after")
            assert_scoped(same)
            assert_scoped(carried)
            shapes.append((same, carried, meter.phase_counts("patch")))
    assert shapes[0] == shapes[1]


def test_i2_promote_enumeration_rejects_planted_account_walk(monkeypatch, isolated_registry):
    from workflowy_mcp import server

    meter = Meter()
    with meter.active(monkeypatch):
        v = make_view(account_rows(80))
        ci.index_facts(v, ci.TOPOLOGY)
        real = server._promote_enumerate_subtree
        with pinned(v), meter.phase("control"):
            real(v.nodes_by_id, "target-root", children=True, include_completed=True)
        assert_scoped(meter.phase_counts("control"))

        def mutant(*a, **kw):
            dict(v.nodes_by_id.items())
            return real(*a, **kw)

        monkeypatch.setattr(server, "_promote_enumerate_subtree", mutant)
        with pinned(v), meter.phase("mutant"):
            server._promote_enumerate_subtree(v.nodes_by_id, "target-root", children=True, include_completed=True)
        with pytest.raises(AssertionError):
            assert_scoped(meter.phase_counts("mutant"))


@pytest.mark.parametrize("plant", [False, True])
def test_i2_derivative_real_frontier_count_uses_only_copied_parent_buckets(
    monkeypatch, tmp_path, isolated_registry, plant,
):
    """The O1 derivative site's old inline scan is measured before ETCH writes."""
    from workflowy_mcp import server
    from workflowy_mcp.coherence.operation_cache import current_operation_cache
    import test_anchor_point_promote as promote

    meter = Meter()
    with meter.active(monkeypatch):
        promote.setup(monkeypatch, tmp_path)
        real_enumerate = server._promote_enumerate_subtree
        real_etch = server._node_etch_sync_impl
        measured = []

        def enumerate_then_measure(*a, **kw):
            answer = real_enumerate(*a, **kw)
            meter.reset()  # the measured interval starts after plan enumeration
            return answer

        async def observe_before_writes(*a, **kw):
            if plant:
                # Restore precisely the old defect between planning and ETCH.
                dict(current_operation_cache().nodes_by_id.items())
            measured.append(meter.phase_counts("frontier"))
            return await real_etch(*a, **kw)

        monkeypatch.setattr(server, "_promote_enumerate_subtree", enumerate_then_measure)
        monkeypatch.setattr(server, "_node_etch_sync_impl", observe_before_writes)
        with meter.phase("frontier"):
            result = promote.promote(items=[{"handle": promote.C, "destination": promote.T, "mode": "derivative"}])
        row = result["detail"]["results"][0]
        assert row["copy"]["completed_skipped"] == 1 and row["status"] == "promoted"
        assert len(measured) == 1
        if plant:
            with pytest.raises(AssertionError):
                assert_scoped(measured[0])
        else:
            assert_scoped(measured[0])
