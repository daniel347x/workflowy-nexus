"""I2 C3a: explicit identity worker operands and known symbol-set projection.

M20 executes for real inside a named I4 phase. Source-symbol internals, M14
witnesses and the beacon writer bodies are separate pending census rows.
"""
from __future__ import annotations

import asyncio
import contextvars
import threading
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from carried_index_harness import Meter, TARGET_ROOT, UUID_A, UUID_B, account_rows, make_view, successor
from test_cache_metrics import pinned, reset_carried_facts
from test_carried_index import isolated_registry
from test_i2_scoped_reads import assert_scoped
from test_i2_projection_reads import assert_known_set_scoped
from workflowy_mcp import beacon_batch as batch, cache_index as ci, f8_slice_policy as f8, server
from workflowy_mcp.client import api_client_nexus as nexus


def attribute_m20(monkeypatch, meter):
    actual = nexus._archive_keys_of

    def partition(*args, **kwargs):
        with meter.phase("I4:M20"):
            return actual(*args, **kwargs)  # real marker scan, never a stub

    monkeypatch.setattr(nexus, "_archive_keys_of", partition)


def identity_read(v, kind, *, view=...):
    function, handle = {
        "prefix": (nexus._resolve_uuid_with_prefix_fallback, "abcdef01"),
        "uuid": (nexus.resolve_uuid_like_node_handle, "abcdef01"),
        "ap": (nexus.resolve_uuid_from_anchor_point, "[ap:ABC]"),
        "composite": (nexus.resolve_uuid_or_anchor_point_handle, "[ap:ABC]"),
    }[kind]
    result = function(handle, v.nodes_by_id, view=view)
    if "nodes_by_id" in result:
        assert result["nodes_by_id"] is v.nodes_by_id
    return {key: value for key, value in result.items() if key != "nodes_by_id"}


@pytest.mark.parametrize("kind", ["prefix", "uuid", "ap", "composite"])
def test_i2_identity_worker_operands_flat_and_sensitive(monkeypatch, isolated_registry, kind):
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            attribute_m20(mp, meter)
            current = make_view(account_rows(size))
            ci.index_facts(current, "identity")
            expected = identity_read(current, kind, view=None)
            after = successor(current, {"leaf-0000000": {"note": "unrelated change"}})
            ci.index_facts(after, "identity")
            mp.setattr(ci, "pinned_view", lambda *a: pytest.fail("worker Context proof"))

            def query(v, phase):
                with meter.phase(phase):
                    return contextvars.Context().run(identity_read, v, kind, view=v)

            assert asyncio.run(asyncio.to_thread(query, current, "same")) == expected
            assert asyncio.run(asyncio.to_thread(query, after, "after")) == expected
            for phase in ("same", "after", "patch"):
                assert_scoped(meter.phase_counts(phase))
            shapes.append(tuple(meter.phase_counts(p) for p in ("same", "after", "patch")))
            name = {"prefix": "_resolve_uuid_with_prefix_fallback", "uuid": "resolve_uuid_like_node_handle",
                    "ap": "resolve_uuid_from_anchor_point", "composite": "resolve_uuid_or_anchor_point_handle"}[kind]
            original = getattr(nexus, name)

            def mutant(handle, nodes, **kwargs):
                dict(nodes.items())
                return original(handle, nodes, **kwargs)

            mp.setattr(nexus, name, mutant)
            assert asyncio.run(asyncio.to_thread(query, after, "mutant")) == expected
            with pytest.raises(AssertionError):
                assert_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


def test_i2_symbol_resolution_real_worker_gets_view_without_context(monkeypatch, isolated_registry):
    meter = Meter()
    with meter.active(monkeypatch):
        attribute_m20(monkeypatch, meter)
        base = make_view(account_rows(80))
        ci.index_facts(base, "identity")
        after = successor(base, {f"leaf-{i:07d}": {"name": f"[ap:NEW{i}] Updated"} for i in range(80)})
        client = SimpleNamespace(read_uuid_from_symbol=AsyncMock(return_value={"candidates": []}))
        monkeypatch.setattr(server, "get_client", lambda: client)
        loop_thread, proof = threading.get_ident(), ci.pinned_view

        def loop_proof(*args):
            assert threading.get_ident() == loop_thread, "worker used copied Context proof"
            return proof(*args)

        monkeypatch.setattr(ci, "pinned_view", loop_proof)
        monkeypatch.setattr(server, "pinned_view", loop_proof)
        to_thread = asyncio.to_thread

        async def empty_worker(function, *args, **kwargs):
            return await to_thread(contextvars.Context().run, partial(function, *args, **kwargs))

        monkeypatch.setattr(asyncio, "to_thread", empty_worker)

        async def scenario():
            with pinned(after):
                return await server._project_render_symbols_from_cache(
                    cache_by_id=after.nodes_by_id,
                    symbols=[UUID_A, "abcdef01", "[abcdef01]", "[ap:ABC]", "ap:TGA"],
                    resolved_roots=["account-root"], suppress_tags=[],
                )

        answer = asyncio.run(scenario())
        assert answer["ok"] and answer["resolved_ids"] == {UUID_A, "target-a"}
        assert len(answer["resolution_report"]["ambiguous"]) == 3
        client.read_uuid_from_symbol.assert_not_awaited()  # no I3 fallthrough in this cell
        assert meter.patch_threads["identity"] and loop_thread not in meter.patch_threads["identity"]
        assert ci.counters_snapshot()["identity"]["fresh_builds"] == 1


@pytest.mark.parametrize("surface", ["mcp", "modal"])
def test_i2_known_symbol_set_wider_lca_flat_and_sensitive(monkeypatch, isolated_registry, surface):
    from coherence_harness import make_boundary_capable
    from workflowy_mcp.cache_render_spec import RenderProjectionSpec
    from workflowy_mcp.coherence.cache_view import CacheViewPublisher
    from test_render_slice_modal_spec_e3 import _FakeCaptureWebsocket

    other = "12345678-1111-4111-8111-111111111111"
    shapes = []
    for size in (30_000, 60_000):
        reset_carried_facts()
        meter = Meter()
        with monkeypatch.context() as mp, meter.active(mp):
            attribute_m20(mp, meter)
            source = account_rows(size)
            source = [{**row, "id": other} if row["id"] == "leaf-0000000" else row for row in source]
            base = make_view(source)
            config = {"expand_groups": [], "active_group": None, "note_session_tags": ["wfy-ns"],
                      "f8_global_never_expand_tags": [], "f8_postfix_auto_expand": "expand",
                      "f8_postfix_suppress": "suppress", "f8_postfix_deprecated": "deprecated"}
            mp.setattr(server, "_resolve_slice_group_config", AsyncMock(return_value=([], None, {}, [], config)))
            mp.setattr(server, "_read_slice_group_config_nested", AsyncMock(return_value=(config, None)))
            mp.setattr(nexus, "_log_glimpse_to_file", lambda *a, **k: None)

            def query(current):
                client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=[])
                client._cache_view_publisher = CacheViewPublisher(current)
                client._capture_view_and_dirty = lambda: (current, frozenset())
                client._get_nodes_export_cache_nodes = lambda: current.nodes_export["nodes"]
                client.read_uuid_from_symbol = AsyncMock(side_effect=AssertionError("no I3 fallthrough"))
                mp.setattr(server, "get_client", lambda: client)
                if surface == "mcp":
                    return asyncio.run(server._lightning_rod_render_symbols(
                        symbols=[UUID_A, other], root_uuids=["account-root"], headings_only=True,
                    ))
                spec = RenderProjectionSpec.normalize_from_glimpse_args(headings_only=True, lightning={
                    "mode": "render_symbols", "symbols": [UUID_A, other],
                    "root_uuids": ["account-root"], "favor": "uuid", "match_scope": "name_and_note",
                })
                ws = _FakeCaptureWebsocket()
                asyncio.run(server._handle_render_slice_modal({"request_id": "known-symbols",
                    "endpoint_id": "test-tab", "action": "render_slice_modal",
                    "render_spec": spec.to_render_spec_blob()}, ws))
                return ws.sent[-1]

            for family in (f8.SELECTION_TOPOLOGY, "identity", "sizes"):
                ci.index_facts(base, family)
            with pinned(base), meter.phase("same"):
                expected = query(base)
            assert expected["success"], expected
            # An unrelated timestamp-only touch leaves the LCA's semantic
            # byte totals and every displayed row's OWN timestamps unchanged.
            after = successor(base, {"leaf-0000001": {"modifiedAt": 12345}})
            for family in (f8.SELECTION_TOPOLOGY, "identity", "sizes"):
                ci.index_facts(after, family)
            with pinned(after), meter.phase("after"):
                assert query(after) == expected
            for phase in ("same", "after", "patch"):
                assert_known_set_scoped(meter.phase_counts(phase))
            shapes.append(tuple(meter.phase_counts(p) for p in ("same", "after", "patch")))
            original = server.build_selected_subtree_from_cache

            def rediscover(*args, **kwargs):
                kwargs.pop("known_member_ids", None)
                return original(*args, **kwargs)

            mp.setattr(server, "build_selected_subtree_from_cache", rediscover)
            with pinned(after), meter.phase("mutant"):
                assert query(after) == expected
            with pytest.raises(AssertionError):
                assert_known_set_scoped(meter.phase_counts("mutant"))
    assert shapes[0] == shapes[1]


def test_i2_beacon_batch_read_prelude_borrows_prepares_and_hands_view(monkeypatch, isolated_registry):
    meter = Meter()
    with meter.active(monkeypatch):
        attribute_m20(monkeypatch, meter)
        base = make_view(account_rows(80))
        ci.index_facts(base, "identity")
        after = successor(base, {f"leaf-{i:07d}": {"name": f"[ap:NEW{i}] Updated"} for i in range(80)})
        client = SimpleNamespace(_get_nodes_export_cache_nodes=lambda: after.nodes_export["nodes"],
            read_uuid_from_symbol=AsyncMock(side_effect=AssertionError("no I3 fallthrough")))
        monkeypatch.setattr(server, "get_client", lambda: client)
        admission, observed = SimpleNamespace(cache_by_id=None), []
        spec = SimpleNamespace(mode="ensure_beacons", favor="uuid", root_handles=["[ap:TGA]"], atomic=False,
            operations=[SimpleNamespace(input_index=0, handle=UUID_B, item_error=None)])
        real_core = server._resolve_lightning_rod_symbol_items_from_cache

        async def core(**kwargs):
            assert kwargs["view"] is after and kwargs["cache_by_id"] is after.nodes_by_id
            assert ci.installed_facts(after, "identity") is not None
            observed.append(True)
            return await real_core(**kwargs)

        loop_thread, proof = threading.get_ident(), ci.pinned_view

        def loop_only(*args):
            assert threading.get_ident() == loop_thread, "worker Context proof"
            return proof(*args)

        monkeypatch.setattr(ci, "pinned_view", loop_only)
        monkeypatch.setattr(server, "pinned_view", loop_only)
        to_thread = asyncio.to_thread

        async def empty_worker(function, *args, **kwargs):
            return await to_thread(contextvars.Context().run, partial(function, *args, **kwargs))

        monkeypatch.setattr(asyncio, "to_thread", empty_worker)

        def no_claims(claims):
            assert claims == []  # the real batch also validates an empty set
            return []

        async def scenario():
            with pinned(after):
                return await batch.run_beacon_batch(spec=spec, client=client, admission=admission,
                    resolve_root=nexus.resolve_uuid_or_anchor_point_handle,
                    root_error=lambda *_a, **_k: {"error": "bad root"},
                    suppress_tags=AsyncMock(return_value=[]), resolve_items=core,
                    resolve_target=lambda *_: pytest.fail("M14 target phase is not reached by an out-of-scope row"),
                    check_uniqueness=no_claims)

        result = asyncio.run(scenario())
        assert observed == [True] and admission.cache_by_id is after.nodes_by_id
        assert result["results"][0]["status"] == "out_of_scope"
        assert meter.patch_threads["identity"] and loop_thread not in meter.patch_threads["identity"]
        assert ci.counters_snapshot()["identity"]["fresh_builds"] == 1
