"""N07 task foundation; integrated C01–C10 witnesses are added with their fronts."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from dataclasses import FrozenInstanceError

import pytest

from n07_job_harness import job_context, scrubbed_runtime
from workflowy_mcp import carto_job_runtime as runtime


def test_runtime_spec_freezes_intent_without_copying_view(scrubbed_runtime):
    from n05_region_harness import LookupOnlyMap
    selection = {"snapshot_lineage": {"epoch_id": "selected"}}
    payload = {"name": "", "note": "", "children": [{"name": "frozen"}]}
    visible = {"root": {"id": "root"}, "children": [{"id": "child"}]}
    borrowed = LookupOnlyMap({"root": {"id": "root"}})
    spec = runtime.CartoJobSpec(
        job_id="n07-test", job_file=scrubbed_runtime / "job.json", log_file=None,
        job_type="CARTO_REFRESH", mode="file", root_uuid="root", claim_id="claim",
        account_scope_id="0" * 32, selection_metadata=selection,
        selection_nodes_by_id=borrowed, preparation_payload=payload,
        visible_tree_payload=visible,
    )
    selection["snapshot_lineage"]["epoch_id"] = "mutated"
    payload["children"][0]["name"] = "mutated"
    visible["children"][0]["id"] = "mutated"
    assert spec.selection_metadata["snapshot_lineage"]["epoch_id"] == "selected"
    assert spec.preparation_payload["name"] == spec.preparation_payload["note"] == ""
    assert spec.preparation_payload["children"][0]["name"] == "frozen"
    assert spec.visible_tree_payload["children"][0]["id"] == "child"
    assert spec.selection_nodes_by_id is borrowed and borrowed.lookups == 0
    with pytest.raises(TypeError):
        spec.preparation_payload["name"] = "not frozen"
    with pytest.raises(FrozenInstanceError):
        spec.root_uuid = "not frozen"


@pytest.mark.asyncio
async def test_runtime_scope_is_task_local_and_resets(scrubbed_runtime):
    ready, release = asyncio.Event(), asyncio.Event()
    first = job_context(scrubbed_runtime / "first", runtime.CartoJobControl())
    second = job_context(scrubbed_runtime / "second", runtime.CartoJobControl())
    assert runtime.current_carto_job_context() is None
    async def own(context, waits):
        assert runtime.current_carto_job_context() is None
        context.job_control.task = asyncio.current_task()
        with runtime.carto_job_scope(context):
            assert runtime.current_carto_job_context() is context
            context.progress["own"] = str(context.job_dir)
            context.relpath_memo["file"] = str(context.job_dir)
            if waits:
                ready.set()
                await release.wait()
            else:
                with pytest.raises(ValueError):
                    with runtime.carto_job_scope(first):
                        assert runtime.current_carto_job_context() is first
                        raise ValueError("scope reset")
                assert runtime.current_carto_job_context() is context
            assert runtime.current_carto_job_context() is context
        assert runtime.current_carto_job_context() is None
    task = asyncio.create_task(own(first, True))
    await ready.wait()
    try:
        await own(second, False)
        assert first.progress != second.progress
        assert first.relpath_memo != second.relpath_memo
    finally:
        release.set()
        await task
    assert runtime.current_carto_job_context() is None


@pytest.mark.asyncio
async def test_runtime_cpu_uses_empty_context_and_loop_owned_result(scrubbed_runtime):
    from workflowy_mcp import mutation_locks
    from workflowy_mcp.coherence import operation_cache
    marker = contextvars.ContextVar("n07-test-marker", default="empty")
    marker_token = marker.set("caller")
    cache_token = operation_cache._OPERATION_CACHE_SNAPSHOT.set(object())
    lock_token = mutation_locks.MUTATION_LOCK_STATE.set(object())
    loop_thread = threading.get_ident()
    control = runtime.CartoJobControl(task=asyncio.current_task())
    context = job_context(scrubbed_runtime, control)
    def work(values, *, add):
        return (sum(values) + add, threading.get_ident(), marker.get(),
                runtime.current_carto_job_context(),
                operation_cache.current_operation_cache(required=False),
                mutation_locks.MUTATION_LOCK_STATE.get())
    try:
        with runtime.carto_job_scope(context):
            result = await runtime.run_carto_cpu("planning", work, (1, 2, 3), add=4)
            assert result == (10, result[1], "empty", None, None, None)
            assert result[1] != loop_thread, "CPU helper ran on the event loop"
            assert control.phase == "planning" and control.cpu_future is None
            assert runtime.current_carto_job_context() is context
            assert marker.get() == "caller"
    finally:
        mutation_locks.MUTATION_LOCK_STATE.reset(lock_token)
        operation_cache._OPERATION_CACHE_SNAPSHOT.reset(cache_token)
        marker.reset(marker_token)


@pytest.mark.asyncio
@pytest.mark.parametrize("exception_type", [RuntimeError, SystemExit, KeyboardInterrupt])
async def test_runtime_cpu_latches_failure_before_broad_catch(scrubbed_runtime, exception_type):
    control = runtime.CartoJobControl(task=asyncio.current_task())
    failure = exception_type("fixture parse failure")
    def fail():
        raise failure
    with runtime.carto_job_scope(job_context(scrubbed_runtime, control)):
        try:
            await runtime.run_carto_cpu("parse", fail)
        except BaseException as exc:
            assert exc is failure
        else:
            pytest.fail("data failure disappeared")
        assert control.cpu_failure == ("parse", failure)
        assert control.cpu_future is None
        assert await runtime.run_carto_cpu("subsequent-data", sum, (2, 3)) == 5
        assert control.cpu_failure == ("parse", failure), "later work erased the failure latch"


@pytest.mark.parametrize("regime,requested,override,expected", [
    ("standard", "symbol", None, "file"),
    ("standard", "file", None, "file"),
    ("standard", "folder", None, "folder"),
    ("standard", "vault", None, "vault"),
    ("standard", "inner-symbol", None, "inner-file"),
    ("standard", "alias-note", None, "alias-note"),
    ("standard", "alias-parent", None, "file"),
    ("standard", "nontext-note", None, "file"),
    ("standard", "symbol", "/n07-fixture/temporary.md", "symbol"),
    ("standard", "symbol", "   ", "file"),
    ("temp_override", "symbol", None, "symbol"),
    ("persistent_new", "symbol", None, "symbol"),
    ("standard", "missing", None, "missing"),
    ("standard", "broken", None, "broken"),
    ("standard", "cycle-a", None, "cycle-a"),
])
def test_refresh_root_resolver_preserves_bounded_existing_rules(
    scrubbed_runtime, monkeypatch, regime, requested, override, expected,
):
    """Effective FILE root selection preserves H's pure, keyed ancestor rules."""
    from types import MappingProxyType
    from n05_region_harness import LookupOnlyMap, node_uuid
    from workflowy_mcp.client import api_client_nexus as nexus

    parents = {"vault": None, "folder": "vault", "file": "folder", "scope": "file",
               "symbol": "scope", "inner-file": "file", "inner-symbol": "inner-file",
               "alias-note": "file", "alias-parent": "file", "nontext-note": "file",
               "broken": "missing", "cycle-a": "cycle-b", "cycle-b": "cycle-a"}
    rows = {node_uuid(name): {"id": node_uuid(name), "note": "",
                             "parent_id": node_uuid(parent) if parent else None}
            for name, parent in parents.items()}
    for name, note in {"vault": "Root: /n07-fixture", "folder": "Path: pkg",
                       "file": "Path: module.py", "inner-file": "Path: nested.md"}.items():
        rows[node_uuid(name)]["note"] = note
    rows[node_uuid("alias-note")]["no"] = "Path: compact.py"
    rows[node_uuid("alias-parent")]["parentId"] = rows[node_uuid("alias-parent")].pop("parent_id")
    rows[node_uuid("nontext-note")]["note"] = 7
    borrowed = LookupOnlyMap(MappingProxyType(rows))
    def forbidden(*args, **kwargs):
        raise AssertionError("pure root proof performed disk, client or path-resolution work")
    with monkeypatch.context() as patch:
        patch.setattr(nexus.os.path, "exists", forbidden)
        patch.setattr(nexus.os.path, "isdir", forbidden)
        patch.setattr(nexus, "resolve_cartographer_path_from_node", forbidden)
        patch.setattr(nexus, "export_nodes_impl", forbidden)
        actual = nexus._resolve_carto_refresh_root(
            borrowed, node_uuid(requested), source_regime=regime, source_path_override=override,
        )
    assert actual == node_uuid(expected), "refresh selected the wrong effective graph root"
    assert borrowed.lookups <= 4, "root proof was not bounded to the ancestor chain"
