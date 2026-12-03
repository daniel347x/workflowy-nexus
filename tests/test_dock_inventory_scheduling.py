"""Dock inventory keeps its output while releasing the daemon event loop."""
import asyncio
import contextvars
import copy
import threading

import pytest

from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus


def client_with_nodes(nodes, export_threads=None):
    client = WorkFlowyClientNexus.__new__(WorkFlowyClientNexus)

    async def export_nodes(**kwargs):
        assert kwargs == {"node_id": None, "use_cache": True}
        if export_threads is not None:
            export_threads.append(threading.get_ident())
        return {"nodes": nodes}

    client.export_nodes = export_nodes
    return client


def inventory_nodes():
    return [
        {"id": "root", "name": "Root", "parent_id": None},
        {"id": "dock", "name": "📚 Main &amp; notes #dock--star", "parent_id": "root",
         "note": "First line\n\nWhole description", "priority": 1},
        {"id": "local", "name": "Local #dock--near", "parent_id": "dock", "priority": 0},
        {"id": "body", "name": "A note #topic", "parentId": "local", "priority": 0},
        {"id": "global", "name": "Global #dock", "parent_id": "dock", "priority": None},
        {"id": "hidden", "name": "Below global #dock--near", "parent_id": "global"},
        {"id": "old", "name": "Retired #dock--old", "parent_id": "root", "priority": 0},
    ]


@pytest.mark.parametrize("favorites_only", [False, True])
@pytest.mark.parametrize("include_local", [False, True])
@pytest.mark.parametrize("tree_view", [False, True])
@pytest.mark.parametrize("include_raw_text", [False, True])
def test_inventory_reply_matches_pure_projection(
    favorites_only, include_local, tree_view, include_raw_text,
):
    nodes = inventory_nodes()
    before = copy.deepcopy(nodes)
    expected = WorkFlowyClientNexus._project_note_sessions(
        nodes, ["dock"], ["shared"], ["near"], ["star"], ["old"], {"#dock"},
        favorites_only, tree_view, include_local, include_raw_text,
    )
    actual = asyncio.run(client_with_nodes(nodes).list_note_sessions(
        ["dock"], ["shared"], ["near"], favorite_postfixes=["star"],
        deprecated_postfixes=["old"], favorites_only=favorites_only,
        include_local=include_local, tree_view=tree_view, include_raw_text=include_raw_text,
    ))
    assert actual == expected
    assert nodes == before
    assert actual["sessions"][0]["name"] == "📚 Main & notes"
    assert actual["sessions"][0]["description"] == "First line\n\nWhole description"
    assert actual["sessions"][0]["tags"] == ["#dock--near", "#topic", "#dock"]
    assert all(row["id"] != "old" for row in actual["sessions"])
    if favorites_only:
        assert [row["id"] for row in actual["sessions"]] == (
            ["dock", "local"] if include_local else ["dock"]
        )


def test_inventory_worker_releases_loop_and_receives_no_operation_context(monkeypatch):
    async def exercise():
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        export_threads, worker_facts = [], []
        started, release = asyncio.Event(), threading.Event()
        marker = contextvars.ContextVar("inventory caller authority", default="absent")
        marker.set("caller only")
        project = WorkFlowyClientNexus._project_note_sessions

        def held_projection(*args):
            worker_facts.append((threading.get_ident(), marker.get(), args[0]))
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5), "The test did not release its inventory worker"
            return project(*args)

        monkeypatch.setattr(WorkFlowyClientNexus, "_project_note_sessions", staticmethod(held_projection))
        nodes = inventory_nodes()
        task = asyncio.create_task(client_with_nodes(nodes, export_threads).list_note_sessions(
            ["dock"], favorite_postfixes=["star"],
        ))
        try:
            await asyncio.wait_for(started.wait(), 5)
            # This callback is serviced while the actual inventory thread is held.
            pulse = loop.create_future()
            loop.call_soon(pulse.set_result, "the loop is serving")
            assert await asyncio.wait_for(pulse, 1) == "the loop is serving"
            assert not task.done()
            assert export_threads == [loop_thread]
            assert worker_facts[0][0] != loop_thread
            assert worker_facts[0][1] == "absent"
            assert worker_facts[0][2] is nodes
        finally:
            release.set()
            await task

    asyncio.run(exercise())


def test_inventory_cancellation_joins_the_existing_worker(monkeypatch):
    async def exercise():
        loop = asyncio.get_running_loop()
        started, release, finished = asyncio.Event(), threading.Event(), threading.Event()
        project = WorkFlowyClientNexus._project_note_sessions

        def held_projection(*args):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5), "The test did not release its inventory worker"
            try:
                return project(*args)
            finally:
                finished.set()

        monkeypatch.setattr(WorkFlowyClientNexus, "_project_note_sessions", staticmethod(held_projection))
        task = asyncio.create_task(client_with_nodes(inventory_nodes()).list_note_sessions(["dock"]))
        try:
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert not finished.is_set()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert finished.is_set()

    asyncio.run(exercise())


def test_inventory_validation_still_precedes_cached_export():
    client = client_with_nodes([])

    async def forbidden_export(**kwargs):
        pytest.fail("Invalid vocabulary must not acquire a cached export")

    client.export_nodes = forbidden_export
    with pytest.raises(Exception, match="No anchor tags configured"):
        asyncio.run(client.list_note_sessions([]))
