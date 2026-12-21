"""I3's real batch symbol worker receives its live view as explicit data.

N7FR03 Q3 scopes this new witness to the I3 chain. Pre-existing J/export
captures remain observed and attributed, never silently ignored or repaired
inside a protected body by this unit.
"""
import asyncio
from contextlib import nullcontext
import contextvars
from functools import partial
import threading
import traceback
from types import SimpleNamespace

import pytest

from carried_index_harness import Meter, make_view
from test_carried_index import isolated_registry
from test_carried_index_work import (
    _i2_read_environment, _i2_snippet_account_rows, _i2_write_verb_round,
    _i2_writer_fixture, reset_carried_baseline,
)
from workflowy_mcp import cache_index as ci


def test_i3_symbol_branch_never_recaptures_a_view_in_the_item_worker(
    monkeypatch, isolated_registry, tmp_path,
):
    fixture = _i2_writer_fixture(tmp_path)
    reset_carried_baseline()
    gauge = Meter()
    with gauge.active(monkeypatch):
        current = [make_view(_i2_snippet_account_rows(80, fixture))]
        client = _i2_read_environment(monkeypatch, gauge, current, fixture=fixture)
        loop_thread, worker_proofs = threading.get_ident(), []
        original = ci.pinned_view

        def observe_proof(*args):
            if threading.get_ident() != loop_thread:
                worker_proofs.append({
                    "thread": threading.get_ident(),
                    "stack": [(frame.name, frame.filename, frame.lineno)
                              for frame in traceback.extract_stack()[-9:]],
                })
            return original(*args)  # observe the real path; never alter its answer

        monkeypatch.setattr(ci, "pinned_view", observe_proof)
        result = asyncio.run(_i2_write_verb_round(client, fixture, step=0))
        assert [row["status"] for row in result["batch"]["results"]] == ["committed", "committed"]
        symbol_captures = [row for row in worker_proofs if any(
            frame[0] in {"_live_nodes_for_symbol_legs", "read_text_snippet_by_symbol", "read_uuid_from_symbol"}
            for frame in row["stack"])]
        assert symbol_captures == [], "I3 symbol start proved a copied worker Context: " + repr(worker_proofs)
        # The original all-worker observation is retained. N7FR03 assigns the
        # existing protected J -> export wrapper capture to the wave-end audit;
        # every other worker proof is still a failure, not a blanket exemption.
        outside_i3 = [row for row in worker_proofs if
                      row["stack"][-2][0] == "export_nodes_impl" and any(
                          frame[0] == "update_beacon_from_node" for frame in row["stack"])]
        assert worker_proofs == outside_i3, "unclassified worker Context proof: " + repr(worker_proofs)
        print("N7FR03 Q3 outside-I3 observations: " + repr(outside_i3))


@pytest.mark.parametrize("formal_kind", ["plain", "augmented", "private"])
def test_i3_render_producer_keeps_formal_and_live_chains_in_empty_workers(
    monkeypatch, isolated_registry, formal_kind,
):
    from test_cache_metrics import pinned
    from workflowy_mcp import server
    from workflowy_mcp.client import api_client_nexus as nexus
    from workflowy_mcp.coherence.operation_cache import archive_operation_scope

    root, file, symbol, extra = [f"{i}0000000-0000-4000-8000-000000000001" for i in range(1, 5)]
    live = make_view([
        {"id": root, "name": "root", "note": "Root: /i3-worker"},
        {"id": file, "name": "sample.py", "note": "Path: sample.py", "parent_id": root},
        {"id": symbol, "name": "symbol_live()", "note": "AST_QUALNAME: symbol_live", "parent_id": file},
    ])
    formal = make_view([*live.nodes_export["nodes"],
                       {"id": extra, "name": "formal only", "parent_id": root}])
    cache = (live.nodes_by_id if formal_kind == "plain" else formal.nodes_by_id
             if formal_kind == "augmented" else dict(formal.nodes_by_id))
    expected_view = live if formal_kind == "plain" else formal if formal_kind == "augmented" else None
    requested_uuid = symbol if formal_kind == "plain" else extra
    client = object.__new__(nexus.WorkFlowyClientNexus)
    monkeypatch.setattr(server, "get_client", lambda: client)
    loop_thread, proof = threading.get_ident(), ci.pinned_view

    def loop_only(*args):
        assert threading.get_ident() == loop_thread, "worker recaptured Context"
        return proof(*args)

    monkeypatch.setattr(ci, "pinned_view", loop_only)
    monkeypatch.setattr(server, "pinned_view", loop_only)
    to_thread = asyncio.to_thread

    async def empty_worker(function, *args, **kwargs):
        return await to_thread(contextvars.Context().run, partial(function, *args, **kwargs))

    monkeypatch.setattr(asyncio, "to_thread", empty_worker)
    core = server._resolve_lightning_rod_symbol_items_from_cache
    captures = []

    async def observed_core(**kwargs):
        assert kwargs["view"] is expected_view
        assert kwargs["symbol_view"] is live
        captures.append(True)
        return await core(**kwargs)

    monkeypatch.setattr(server, "_resolve_lightning_rod_symbol_items_from_cache", observed_core)
    resolve = nexus._resolve_symbol_candidates_sync
    operands = []

    def observed_symbol(*args, **kwargs):
        assert kwargs["view"] is live and args[0] is live.nodes_export["nodes"]
        assert threading.get_ident() != loop_thread
        operands.append(True)
        return resolve(*args, **kwargs)

    monkeypatch.setattr(nexus, "_resolve_symbol_candidates_sync", observed_symbol)

    def scope():
        return (archive_operation_scope(SimpleNamespace(overlay=SimpleNamespace(live_view=live), reason=None), view=formal)
                if formal_kind == "augmented" else nullcontext())

    async def query():
        with pinned(live), scope():
            return await server._project_render_symbols_from_cache(
                cache_by_id=cache, symbols=[requested_uuid, "symbol_live"],
                resolved_roots=[root], suppress_tags=[],
            )

    answer = asyncio.run(query())
    assert answer["ok"]
    assert [row["status"] for row in answer["records"]] == ["resolved", "resolved"]
    assert answer["resolved_ids"] == {requested_uuid, symbol}
    assert captures == [True] and operands == [True]
    facts = ci.installed_facts(live, nexus.SYMBOLS)
    assert facts is not None and extra not in facts.fields
    assert ci.installed_facts(formal, nexus.SYMBOLS) is None

    async def dropped_live_operand(**kwargs):
        # Resolution now stays on the loop, where None deliberately retains
        # live acquisition. The actual bad handoff is the formal UUID view
        # substituting for the separately captured live symbol view.
        kwargs["symbol_view"] = formal
        return await core(**kwargs)

    monkeypatch.setattr(server, "_resolve_lightning_rod_symbol_items_from_cache", dropped_live_operand)
    mutant = asyncio.run(query())
    assert mutant["records"][0]["status"] == "resolved", "formal UUID ownership changed"
    with pytest.raises(AssertionError):
        assert [row["status"] for row in mutant["records"]] == ["resolved", "resolved"]
