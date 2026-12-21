"""Track 4: actual read owners, exact views, effects and joined lifetimes."""
from __future__ import annotations

import ast
import asyncio
import inspect
import threading
import time

import pytest

from workflowy_mcp import cache_index as ci, f8_slice_policy as policy, lens_engine as le, server
from workflowy_mcp import carto_job_runtime as runtime
from workflowy_mcp.coherence.operation_cache import current_operation_cache
from workflowy_mcp.lens_spec import parse_lens_spec
from workflowy_mcp.mcp_api_registry import dispatch_operation
from test_cache_metrics import make_view, pinned, reset_carried_facts
from test_archive_include_flag import flag_env

ROOT = "11111111-1111-4111-8111-111111111111"
A = "22222222-2222-4222-8222-222222222222"
B = "33333333-3333-4333-8333-333333333333"


# Track 4 Leg 3b: SCRY and verified export route boundaries.
@pytest.mark.parametrize("asynchronous", [False, True])
def test_resolved_snippet_error_adapter_keeps_sync_and_async_outcomes(asynchronous):
    from workflowy_mcp.beacon_snippet import resolved_snippet_errors
    error = ValueError("original typed extraction error")
    seen = []
    node, nodes, view = {"id": A, "note": ""}, {}, object()

    def extract(beacon_node_id, beacon_node, nodes_by_id, context=10, *, view=None):
        seen.append((beacon_node_id, beacon_node, nodes_by_id, context, view))
        raise error

    async def extract_async(beacon_node_id, beacon_node, nodes_by_id, context=10, *, view=None):
        return extract(beacon_node_id, beacon_node, nodes_by_id, context, view=view)

    wrapped = resolved_snippet_errors(extract_async if asynchronous else extract)
    with pytest.raises(ValueError) as caught:
        if asynchronous:
            asyncio.run(wrapped(A, node, nodes, 4, view=view))
        else:
            wrapped(A, node, nodes, 4, view=view)
    assert caught.value is error
    assert error.source_extraction_failed is True
    assert error.source_extraction == {
        "resolved_node_id": A, "exception_type": "ValueError", "outcome": "failed",
    }
    assert seen == [(A, node, nodes, 4, view)]


@pytest.mark.parametrize("phase", ["scope", "report", "scan", "selection", "tiers"])
def test_symbol_read_phases_use_exact_data_and_leave_the_loop_live(monkeypatch, tmp_path, phase):
    from coherence_harness import make_boundary_capable
    from workflowy_mcp.client import api_client_nexus as nexus
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary

    path = tmp_path / "symbols.py"
    path.write_text("def Alpha():\n    return 1\n", encoding="utf-8")
    client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=[
        {"id": ROOT, "name": "symbols.py", "note": f"Path: {path}"},
        {"id": A, "name": "Alpha", "note": "AST_QUALNAME: Alpha", "parent_id": ROOT},
    ])
    view = client._cache_view_publisher.capture()
    monkeypatch.setattr(server, "get_client", lambda: client)
    async def config(*args, **kwargs):
        return [], None, {}, [], {}
    monkeypatch.setattr(server, "_resolve_slice_group_config", config)
    target, name = {
        "scope": (server, "_project_resolved_symbol_items"),
        "report": (server, "_project_render_symbol_items"),
        "scan": (nexus, "_resolve_symbol_candidates_sync"),
        "selection": (server, "build_selected_subtree_from_cache"),
        "tiers": (server, "_read_render_symbol_tiers"),
    }[phase]
    original = getattr(target, name)
    started, finished = threading.Event(), threading.Event()
    loop_thread = threading.get_ident()
    seen = []

    def checked(*args, **kwargs):
        assert threading.get_ident() != loop_thread
        assert current_operation_cache(required=False) is None
        assert kwargs["view"] is view
        if phase == "scan":
            assert args[0] is view.nodes_export["nodes"]
            assert kwargs["cancel_events"]
        elif phase == "tiers":
            assert args[1] is view.nodes_by_id
        else:
            assert args[0] is view.nodes_by_id
        seen.append(True)
        started.set()
        deadline = time.monotonic() + 0.2
        while time.monotonic() < deadline:
            pass
        try:
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(target, name, checked)
    async def read():
        async with cache_operation_boundary(client, "symbol data phases"):
            return await server._lightning_rod_render_symbols(
                symbols=["Alpha"], root_uuids=[ROOT],
                tier="metadata" if phase == "tiers" else "slice",
            )
    async def scenario():
        reading = asyncio.create_task(read())
        await wait_event(started)
        fast = await dispatch_operation(server.build_system_registry(), "ping", {})
        assert fast["ok"] is True and not finished.is_set()
        answer = await reading
        assert answer["success"] is True, answer
        assert "Alpha" in answer["preview_markdown"]
        assert answer["resolution_report"]["resolved"] == [A]
    asyncio.run(asyncio.wait_for(scenario(), 8))
    assert seen == [True]


@pytest.mark.parametrize("route", ["scry", "scry_file", "export_file"])
def test_scry_export_data_joins_without_authority_and_keeps_loop_live(monkeypatch, tmp_path, route):
    from coherence_harness import make_boundary_capable
    from workflowy_mcp.client import api_client_etch as etch, api_client_nexus as nexus
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
    from workflowy_mcp.mutation_locks import MUTATION_LOCK_STATE

    client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=[
        {"id": ROOT, "name": "Root", "note": "complete root note"},
        {"id": A, "name": "Alpha", "note": "child note", "parent_id": ROOT},
    ])
    view = client._cache_view_publisher.capture()
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_rate_limiter", None)
    started, finished = threading.Event(), threading.Event()
    loop_thread = threading.get_ident()
    if route == "scry":
        target, name = nexus.WorkFlowyClientNexus, "_project_scry_tree"
        original = target._project_scry_tree
    elif route == "scry_file":
        target, name = etch, "_project_scry_file_export"
        original = target._project_scry_file_export
    else:
        target, name = server, "_write_node_export_archive"
        original = target._write_node_export_archive
    seen = []

    def checked(*args, **kwargs):
        assert threading.get_ident() != loop_thread
        assert current_operation_cache(required=False) is None
        assert runtime.current_carto_job_context() is None
        assert MUTATION_LOCK_STATE.get() is None
        records = args[0]["nodes"] if route == "export_file" else args[0]
        assert records[0] is view.nodes_by_id[ROOT]
        if route == "export_file":
            assert kwargs["source_cache"] == {
                "epoch_number": view.epoch_number, "epoch_id": view.epoch_id,
                "adopted_sequence": view.adopted_sequence,
            }
        seen.append(True)
        started.set()
        deadline = time.monotonic() + 0.25
        while time.monotonic() < deadline:
            pass
        try:
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(target, name, staticmethod(checked) if route == "scry" else checked)

    async def read():
        async with cache_operation_boundary(client, "scry export offload"):
            if route == "export_file":
                return await server._node_export_impl(ROOT, output_file=str(tmp_path / "archive.json"))
            return await client.workflowy_scry(
                ROOT, output_file=str(tmp_path / "terrain.json") if route == "scry_file" else None,
            )

    async def scenario():
        reading = asyncio.create_task(read())
        await wait_event(started)
        answer = await dispatch_operation(server.build_system_registry(), "ping", {})
        assert answer["ok"] is True and not finished.is_set()
        result = await reading
        assert result["success"] is True
        if route == "scry":
            assert result["root"]["note"] == "complete root note"
        elif route == "export_file":
            assert result["verified"] is True
        assert view.nodes_by_id[ROOT]["note"] == "complete root note"
    asyncio.run(asyncio.wait_for(scenario(), 5))
    assert seen == [True]


@pytest.fixture(autouse=True)
def clean_facts():
    reset_carried_facts()
    yield
    reset_carried_facts()


def source(note="needle in the first view"):
    return make_view([
        {"id": ROOT, "name": "Root #dock", "note": "Root body"},
        {"id": A, "name": "Alpha #topic", "note": note, "parent_id": ROOT, "priority": 0},
        {"id": B, "name": "Beta #topic", "note": "another needle", "parent_id": ROOT, "priority": 1},
    ])


def install_snapshot(monkeypatch):
    async def snapshot(target_tab=None, exclude_completed=None):
        return server._build_lens_stage0_snapshot_from_config(
            {"note_session_tags": ["dock"], "f8_global_never_expand_tags": ["wfy-suppress"]},
            exclude_completed=exclude_completed,
        )
    monkeypatch.setattr(server, "_build_lens_stage0_snapshot", snapshot)


async def sift(*, query="needle", mode="regex", tier="headings"):
    return await dispatch_operation(server.build_slice_group_registry(), "sift", {
        "lens": {"kind": "subtree", "root_handle": ROOT},
        "query": query, "query_mode": mode, "tier": tier,
    })


async def wait_event(event):
    while not event.is_set():
        await asyncio.sleep(0)


def test_fast_call_completes_during_heavy_projection(monkeypatch):
    install_snapshot(monkeypatch)
    started, finished = threading.Event(), threading.Event()
    original = server.build_selected_subtree_from_forest

    def heavy(*args, **kwargs):
        started.set()
        # Deliberate Python traversal work, not a sleep that releases the GIL.
        deadline = time.monotonic() + 0.25
        value = 0
        while time.monotonic() < deadline:
            value += 1
        try:
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(server, "build_selected_subtree_from_forest", heavy)

    async def scenario():
        with pinned(source()):
            reading = asyncio.create_task(sift())
            await wait_event(started)
            # A real second family call, not just a scheduled heartbeat.
            fast = await dispatch_operation(server.build_system_registry(), "ping", {})
            assert fast["ok"] is True
            assert not finished.is_set(), "The old inline projection starves the second call"
            answer = await reading
            assert "Alpha" in str(answer) and "Beta" in str(answer)
    asyncio.run(asyncio.wait_for(scenario(), 5))


# Track 4 Leg 3a: presentation routes and their exact data/effect boundary.
def test_dom_capture_projection_has_exact_view_empty_context_and_live_loop(monkeypatch, tmp_path):
    from workflowy_mcp.mutation_locks import MUTATION_LOCK_STATE

    view = source()
    client = object.__new__(server.WorkFlowyClient)
    loop_thread = threading.get_ident()

    def acquire():
        assert threading.get_ident() == loop_thread
        assert current_operation_cache().view is view
        return view.nodes_by_id

    client._modal_cache_nodes_by_id = acquire
    monkeypatch.setattr(server, "get_client", lambda: client)
    for family in ("sizes", "identity"):
        ci.index_facts(view, family)
    entered, release = threading.Event(), threading.Event()
    original = server._project_dom_capture_document
    seen = []

    def project(**kwargs):
        assert threading.get_ident() != loop_thread
        assert current_operation_cache(required=False) is None
        assert runtime.current_carto_job_context() is None
        assert MUTATION_LOCK_STATE.get() is None
        assert kwargs["cache_by_id"] is view.nodes_by_id
        assert kwargs["cache_view"] is view
        entered.set()
        assert release.wait(5)
        result = original(**kwargs)
        seen.append(result)
        return result

    monkeypatch.setattr(server, "_project_dom_capture_document", project)
    root = {"id": ROOT, "name": "Root", "note": "Framing note", "children": [
        {"id": A, "name": "Alpha", "note": "Complete body", "children": []},
    ]}

    async def scenario():
        with pinned(view):
            read = asyncio.create_task(server._glimpse_dispatch_dom_capture(
                captured_tree=root, root_uuid_hint=ROOT, focus=None, as_markdown=True,
                headings_only=True, sort_by=None, sort_direction="asc", since=None,
                output_file=None,
            ))
            await wait_event(entered)
            try:
                fast = await dispatch_operation(server.build_system_registry(), "ping", {})
                assert fast["ok"] is True and not read.done()
            finally:
                release.set()
            answer = await read
            assert answer["success"] and [row["uuid"] for row in answer["rows"]] == [ROOT, A]
            assert answer["render_scope"]["kind"] == "dom_capture"
            path = tmp_path / "capture.md"
            written = await server._glimpse_dispatch_dom_capture(
                captured_tree=root, root_uuid_hint=ROOT, focus=None, as_markdown=True,
                headings_only=True, sort_by=None, sort_direction="asc", since=None,
                output_file=str(path),
            )
            assert written["success"] and path.read_bytes() == answer["preview_markdown"].encode()
            assert written["bytes_written"] == len(path.read_bytes())
    asyncio.run(asyncio.wait_for(scenario(), 5))
    assert len(seen) == 2 and seen[0].delivery_text is None and seen[1].delivery_text is not None


@pytest.mark.parametrize("route", ["slice", "slice-curated", "live", "live-fallback", "scoped-search", "scoped-gather"])
def test_presentation_routes_join_exact_data_without_account_walk(monkeypatch, tmp_path, route):
    import copy
    import json
    from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus
    from workflowy_mcp.glimpse_since_policy import POLICY_SCOPE_TOPOLOGY, SinceSpec
    from workflowy_mcp.mutation_locks import MUTATION_LOCK_STATE

    view = source()
    for family in (
        policy.SELECTION_TOPOLOGY, policy.COLLECTOR_TOPOLOGY, POLICY_SCOPE_TOPOLOGY,
        "sizes", "identity", "archive",
    ):
        ci.index_facts(view, family)
    loop_thread = threading.get_ident()
    client = object.__new__(server.WorkFlowyClient)
    client._capture_view_and_dirty = lambda: (view, frozenset())
    client._coherence_boundary_status = lambda: None

    def acquire():
        assert threading.get_ident() == loop_thread
        return current_operation_cache().nodes_export["nodes"]

    client._get_nodes_export_cache_nodes = acquire
    monkeypatch.setattr(server, "get_client", lambda: client)
    from workflowy_mcp.client import api_client_nexus as nexus
    monkeypatch.setattr(nexus, "_log_glimpse_to_file", lambda *args, **kwargs: None)
    group = {"id": "grp-topic", "name": "Topic", "root_uuid": ROOT, "prefixes": ["topic"]}

    async def config(**kwargs):
        assert threading.get_ident() == loop_thread
        return {"expand_groups": [group]}, None

    monkeypatch.setattr(server, "_read_slice_group_config_nested", config)
    root = {"id": ROOT, "name": "Root", "note": "Root body", "children": [
        {"id": A, "name": "Alpha #topic", "note": "needle", "children": []},
        {"id": B, "name": "Beta #topic", "note": "another needle", "children": []},
    ]}
    map_type = type(view.nodes_by_id)
    for method in ("__iter__", "items", "keys", "values"):
        original_method = getattr(map_type, method)

        def guarded(mapping, *args, _original=original_method, **kwargs):
            assert mapping is not view.nodes_by_id, "A presentation route traversed the account map"
            return _original(mapping, *args, **kwargs)
        monkeypatch.setattr(map_type, method, guarded)

    entered, release = threading.Event(), threading.Event()
    seen = []
    fallback_attempts = []

    def check_worker(kwargs=None):
        assert threading.get_ident() != loop_thread
        assert current_operation_cache(required=False) is None
        assert runtime.current_carto_job_context() is None
        assert MUTATION_LOCK_STATE.get() is None
        if kwargs is not None:
            assert kwargs["cache_by_id"] is view.nodes_by_id and kwargs["cache_view"] is view
        seen.append(True)
        entered.set()
        assert release.wait(5)

    if route.startswith("slice"):
        original = server._project_slice_modal_document

        def project(**kwargs):
            check_worker(kwargs)
            return original(**kwargs)
        monkeypatch.setattr(server, "_project_slice_modal_document", project)
    elif route.startswith("live"):
        original = WorkFlowyClientNexus._project_live_glimpse_document

        def project(cls, response, **kwargs):
            check_worker(kwargs)
            fallback_attempts.append(bool(kwargs.get("output_file_fallback")))
            if route == "live-fallback" and not kwargs.get("output_file_fallback"):
                raise RuntimeError("Force the existing output-file fallback")
            return original(response, **kwargs)
        monkeypatch.setattr(WorkFlowyClientNexus, "_project_live_glimpse_document", classmethod(project))
    else:
        name = "gather_tags_in_forest" if route == "scoped-gather" else "build_selected_subtree_from_forest"
        original = getattr(server, name)

        def project(*args, **kwargs):
            check_worker()
            return original(*args, **kwargs)
        monkeypatch.setattr(server, name, project)

    frames = []

    class Socket:
        async def send(self, raw):
            assert threading.get_ident() == loop_thread
            frame = json.loads(raw)
            if frame.get("action") == "extract_dom":
                tree = copy.deepcopy(root)
                await queue.put({
                    "success": True, "request_id": frame["request_id"],
                    "root": tree, "children": tree["children"], "node_count": 3, "depth": 2,
                })
            else:
                frames.append(frame)

    async def invoke():
        if route.startswith("slice"):
            curated = route == "slice-curated"
            spec = server.RenderProjectionSpec(
                kind="slice" if curated else "raw_root", root_uuid=None if curated else ROOT,
                group_id="grp-topic" if curated else None, headings_only=True,
                since=SinceSpec(form="curated") if curated else None,
            )
            await server._handle_render_slice_modal({
                "request_id": "presentation", "render_spec": spec.to_render_spec_blob(),
            }, Socket())
            return frames[-1]
        if route.startswith("live"):
            return await client.workflowy_glimpse(
                _ws_connection=Socket(), _ws_queue=queue, headings_only=True,
                **({"output_file": str(tmp_path / "live.md")} if route == "live-fallback" else {}),
            )
        await server._handle_render_lightning_dom_capture({
            "request_id": "scoped", "captured_tree": root, "root_uuid": ROOT,
            "headings_only": True, "focus": {"uuid": A, "ancestor_path": [ROOT], "occurrence": 0},
            "lightning": {"mode": "gather"} if route == "scoped-gather" else {
                "mode": "render_search", "query": "needle", "query_mode": "regex",
            },
        }, Socket())
        return frames[-1]

    async def scenario():
        nonlocal queue
        queue = asyncio.Queue()
        with pinned(view):
            reading = asyncio.create_task(invoke())
            while not entered.is_set():
                if reading.done():
                    pytest.fail(f"The route returned before its data handoff: {await reading}")
                await asyncio.sleep(0)
            try:
                answer = await dispatch_operation(server.build_system_registry(), "ping", {})
                assert answer["ok"] is True and not reading.done()
            finally:
                release.set()
            result = await reading
            assert result["success"], result
            if route == "live-fallback":
                assert fallback_attempts == [False, True]
                assert b"Alpha" in (tmp_path / "live.md").read_bytes()
            elif route == "scoped-gather":
                assert result["tags"] == ["topic"]
            else:
                assert "Alpha" in str(result)
    queue = None
    asyncio.run(asyncio.wait_for(scenario(), 5))
    assert seen


def test_live_full_without_headings_preserves_cache_free_acquisition(monkeypatch):
    import json
    from workflowy_mcp.client import api_client_nexus as nexus

    client = object.__new__(server.WorkFlowyClient)
    client._modal_cache_nodes_by_id = lambda: pytest.fail("Full structural mode acquired an unused cache")
    monkeypatch.setattr(nexus, "_log_glimpse_to_file", lambda *args, **kwargs: None)

    async def scenario():
        queue = asyncio.Queue()

        class Socket:
            async def send(self, raw):
                request = json.loads(raw)
                await queue.put({
                    "request_id": request["request_id"], "success": True,
                    "root": {"id": ROOT, "name": "Root"}, "children": [],
                    "node_count": 1, "depth": 1,
                })

        result = await client.workflowy_glimpse(
            _ws_connection=Socket(), _ws_queue=queue, as_markdown=False,
        )
        assert result["success"] and "Root" in "\n".join(result["preview_tree"])
    asyncio.run(scenario())


def test_two_reads_keep_independent_pinned_views(monkeypatch):
    from workflowy_mcp.coherence.cache_view import CacheViewPublisher

    install_snapshot(monkeypatch)
    first, second = source("first needle"), source("second needle")
    publisher = CacheViewPublisher(first)
    entered = threading.Event()
    release = threading.Event()
    original = le.evaluate_lens
    received = []

    def held(node, ctx, **kwargs):
        received.append((kwargs["view"], ctx.cache_by_id))
        if kwargs["view"] is first:
            entered.set()
            assert release.wait(5)
        return original(node, ctx, **kwargs)

    monkeypatch.setattr(le, "evaluate_lens", held)

    async def read(view):
        with pinned(view):
            return await sift(tier="context")

    async def scenario():
        old = asyncio.create_task(read(first))
        await wait_event(entered)
        try:
            publisher.publish(second, expected_current=first)
            new = await read(publisher.capture())
            assert "second needle" in str(new) and "first needle" not in str(new)
        finally:
            release.set()
        previous = await old
        assert "first needle" in str(previous) and "second needle" not in str(previous)
    asyncio.run(asyncio.wait_for(scenario(), 5))
    assert received == [(first, first.nodes_by_id), (second, second.nodes_by_id)]
    assert all(view.nodes_by_id is nodes for view, nodes in received)


def test_pinned_worker_never_uses_private_map_fallback(monkeypatch):
    install_snapshot(monkeypatch)
    view = source()
    for family in (policy.SELECTION_TOPOLOGY, "sizes", "identity", "archive"):
        ci.index_facts(view, family)

    def forbidden(*args, **kwargs):
        pytest.fail("A pinned worker attempted a private-map rebuild or Context proof")

    monkeypatch.setattr(policy, "_selection_children_kernel", forbidden)
    monkeypatch.setattr(policy, "pinned_view", forbidden)
    map_type = type(view.nodes_by_id)
    for method in ("__iter__", "items", "keys", "values"):
        original_method = getattr(map_type, method)

        def guarded(mapping, *args, _original=original_method, **kwargs):
            if mapping is view.nodes_by_id:
                forbidden()
            return _original(mapping, *args, **kwargs)

        monkeypatch.setattr(map_type, method, guarded)
    # The data-only interpreter receives no resolver callbacks and the same
    # exact map/view by identity, not a content-equal account copy.
    original = le.evaluate_lens
    seen = []

    def checked(node, ctx, **kwargs):
        assert kwargs["view"] is view
        assert ctx.cache_by_id is view.nodes_by_id
        assert ctx.resolve_group is ctx.resolve_root is ctx.resolve_inherited_root is None
        seen.append(True)
        return original(node, ctx, **kwargs)

    monkeypatch.setattr(le, "evaluate_lens", checked)

    async def scenario():
        with pinned(view):
            result = await sift()
            assert "Alpha" in str(result)
    asyncio.run(scenario())
    assert seen == [True]


def test_worker_has_no_operation_or_resolution_context(monkeypatch):
    from workflowy_mcp.archive_context import current_archive_context
    from workflowy_mcp.mutation_locks import MUTATION_LOCK_STATE

    install_snapshot(monkeypatch)
    original_resolve, original_evaluate = le._resolve_lens_atom, le.evaluate_lens
    owner = None
    loop_thread = threading.get_ident()
    resolved, projected = [], []

    def resolve(*args, **kwargs):
        assert asyncio.current_task() is owner
        assert threading.get_ident() == loop_thread
        assert current_operation_cache() is not None
        resolved.append(args[2])
        return original_resolve(*args, **kwargs)

    def project(*args, **kwargs):
        assert threading.get_ident() != loop_thread
        assert current_operation_cache(required=False) is None
        assert current_archive_context() is None
        assert runtime.current_carto_job_context() is None
        assert MUTATION_LOCK_STATE.get() is None
        projected.append(True)
        return original_evaluate(*args, **kwargs)

    monkeypatch.setattr(le, "_resolve_lens_atom", resolve)
    monkeypatch.setattr(le, "evaluate_lens", project)

    async def scenario():
        nonlocal owner
        owner = asyncio.current_task()
        with pinned(source()):
            await sift()
    asyncio.run(scenario())
    assert resolved == ["$"] and projected == [True]


def test_incident_route_producers_use_explicit_views(monkeypatch):
    """Every migrated selector and grep route rejects private-map rebuilding."""
    from workflowy_mcp.glimpse_since_policy import POLICY_SCOPE_TOPOLOGY, SinceSpec

    view = source()
    client = object.__new__(server.WorkFlowyClient)
    client._get_nodes_export_cache_nodes = lambda: current_operation_cache().nodes_export["nodes"]
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_rate_limiter", None)
    reply = {"note_session_tags": ["dock"]}
    group = {"id": "grp-topic", "name": "Topic", "root_uuid": ROOT, "prefixes": ["topic"]}

    async def group_config(target_tab):
        return [group], "grp-topic", {}, [], reply

    async def dock_config(target_tab):
        return ["dock"], [], None, reply

    async def nested_config(**kwargs):
        return {**reply, "expand_groups": [group], "active_group": "grp-topic"}, None

    monkeypatch.setattr(server, "_resolve_slice_group_config", group_config)
    monkeypatch.setattr(server, "_resolve_note_session_config", dock_config)
    monkeypatch.setattr(server, "_read_slice_group_config_nested", nested_config)
    for family in (
        policy.SELECTION_TOPOLOGY, policy.COLLECTOR_TOPOLOGY, POLICY_SCOPE_TOPOLOGY,
        "sizes", "identity", "archive",
    ):
        ci.index_facts(view, family)
    loop_thread = threading.get_ident()
    map_type = type(view.nodes_by_id)
    for method in ("__iter__", "items", "keys", "values"):
        original_method = getattr(map_type, method)

        def guarded(mapping, *args, _original=original_method, **kwargs):
            assert mapping is not view.nodes_by_id, "An account-sized map traversal escaped its facts"
            return _original(mapping, *args, **kwargs)
        monkeypatch.setattr(map_type, method, guarded)

    seen = []
    for name in (
        "build_slice_subtree_from_cache", "build_stage1_base_tree",
        "build_selected_subtree_from_cache", "gather_tags_in_subtree",
        "_compute_curated_high_water_mark", "_project_node_search", "_project_anchor_search",
    ):
        original = getattr(server, name)

        def checked(*args, _original=original, _name=name, **kwargs):
            assert threading.get_ident() != loop_thread
            assert kwargs["view"] is view
            seen.append(_name)
            return _original(*args, **kwargs)
        monkeypatch.setattr(server, name, checked)

    async def scenario():
        with pinned(view):
            raw = await server._glimpse_root_uuid_from_cache(
                root_uuid=ROOT, as_markdown=True, output_file=None,
                sort_by=None, sort_direction="asc", headings_only=True,
            )
            assert raw["success"] and "Alpha" in raw["preview_markdown"]
            for mode, extra in (
                ("render_tags", {"tags": ["topic"], "postfix_policy": "slice"}),
                ("render_search", {"query": "needle", "query_mode": "regex"}),
                ("gather", {}),
            ):
                answer = await server._lightning_rod_from_cache(mode=mode, root_uuid=ROOT, **extra)
                assert answer["success"] is True, answer
            saved = await server._glimpse_slice_group_from_cache(
                slice_group="grp-topic", as_markdown=True, output_file=None,
                sort_by=None, sort_direction="asc", target_tab=None,
                since=SinceSpec(form="curated"),
            )
            assert saved["success"] is True, saved
            for kind in ("raw_root", "slice"):
                spec = server.RenderProjectionSpec(
                    kind=kind, root_uuid=ROOT,
                    group_id="grp-topic" if kind == "slice" else None,
                )
                tree, error = await server._project_slice_base_tree_for_scoped_lightning(
                    base_render_spec=spec.to_render_spec_blob(), endpoint_id="fixture",
                )
                assert error is None and tree["id"] == ROOT
            assert "Alpha" in await server._node_search_impl("needle", root_handle=ROOT)
            assert "Alpha" in await server._anchor_search_impl(ROOT, query="needle")
    asyncio.run(scenario())
    assert {
        "build_slice_subtree_from_cache", "build_stage1_base_tree",
        "build_selected_subtree_from_cache", "gather_tags_in_subtree",
        "_compute_curated_high_water_mark", "_project_node_search", "_project_anchor_search",
    } <= set(seen)


def test_scope_roots_survive_empty_context_offload(flag_env, monkeypatch):
    from test_archive_include_flag import _run, _live_records, LIVE_ROOT, OUT_PARENT, FOOTER_TAIL
    from coherence_harness import make_boundary_capable
    from workflowy_mcp import archive_context

    common = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    records = _live_records()
    for record in records:
        if record["id"] in (LIVE_ROOT, OUT_PARENT):
            record["parent_id"] = common
    make_boundary_capable(
        flag_env["client"], nodes=[{"id": common, "name": "Common root"}, *records],
    )
    lens = {"kind": "merge", "operation": "union", "inputs": [
        {"kind": "subtree", "root_handle": LIVE_ROOT},
        {"kind": "subtree", "root_handle": OUT_PARENT},
    ]}
    result = _run(flag_env, "slice_group.render", {"lens": lens})
    assert f"2 {FOOTER_TAIL}" in str(result)
    monkeypatch.setattr(archive_context, "note_archive_scope", lambda roots: None)
    broken = _run(flag_env, "slice_group.render", {"lens": lens})
    assert FOOTER_TAIL not in str(broken), "The footer oracle must detect lost scope writes"


def test_metadata_peek_and_purge_producers_run_without_request_authority(monkeypatch):
    from workflowy_mcp import ancestor_path, dock_peek_metrics, tag_purge_policy
    from workflowy_mcp.glimpse_since_policy import POLICY_SCOPE_TOPOLOGY

    view = source()
    client = object.__new__(server.WorkFlowyClient)
    client._get_nodes_export_cache_nodes = lambda: current_operation_cache().nodes_export["nodes"]
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "get_ws_connection", lambda: (object(), object()))
    monkeypatch.setattr(server, "_rate_limiter", None)
    reply = {"note_session_tags": ["dock"]}

    async def dock_config(target_tab):
        return ["dock"], [], None, reply

    async def snapshot(target_tab=None, exclude_completed=None):
        return server._build_lens_stage0_snapshot_from_config(reply, exclude_completed=exclude_completed)

    loop_thread = threading.get_ident()

    async def live_note(resolved):
        assert threading.get_ident() == loop_thread
        assert current_operation_cache().view is view
        return None, "The complete live note"

    monkeypatch.setattr(server, "_resolve_note_session_config", dock_config)
    monkeypatch.setattr(server, "_build_lens_stage0_snapshot", snapshot)
    monkeypatch.setattr(server, "_read_live_node_note", live_note)
    for family in (
        policy.SELECTION_TOPOLOGY, POLICY_SCOPE_TOPOLOGY,
        dock_peek_metrics.DOCK_CHILD_TOPOLOGY, "sizes", "identity", "archive",
    ):
        ci.index_facts(view, family)

    def no_proof(*args, **kwargs):
        pytest.fail("A metadata worker attempted an implicit cache proof")

    monkeypatch.setattr(dock_peek_metrics, "pinned_view", no_proof)
    monkeypatch.setattr(tag_purge_policy, "pinned_view", no_proof)
    seen = []
    for name in (
        "_project_node_children", "_project_dock_peek",
        "_project_purge_preview", "_project_anchor_point_header",
    ):
        original = getattr(server, name)

        def checked(*args, _name=name, _original=original, **kwargs):
            assert threading.get_ident() != loop_thread
            assert current_operation_cache(required=False) is None
            assert kwargs.get("view", kwargs.get("cache_view")) is view
            seen.append(_name)
            return _original(*args, **kwargs)
        monkeypatch.setattr(server, name, checked)

    original_document = ancestor_path.build_ancestor_path_document

    def document(*args, **kwargs):
        assert threading.get_ident() != loop_thread
        assert kwargs["view"] is view
        return original_document(*args, **kwargs)

    monkeypatch.setattr(ancestor_path, "build_ancestor_path_document", document)

    async def scenario():
        with pinned(view):
            children = await server._node_children_impl(ROOT)
            assert [row["id"] for row in children["children"]] == [A, B]
            ancestors = await server._node_ancestors_impl(A, markers=False, detail="full")
            assert [row["id"] for row in ancestors["rows"]] == [ROOT, A]
            peek = await server._anchor_dock_peek_impl(ROOT, recursive=True, detail="full")
            assert [row["uuid"] for row in peek["rows"]] == [A, B]
            assert peek["root_metrics"]["descendant_count"] == 2
            purge = await server._purge_preview_impl(family="topic", root_handle=ROOT)
            assert purge["counts"]["nodes_with_mutable_tags"] == 2
            assert [op["handle"] for op in purge["plan"]["ops"]] == [A, B]
            description = await server._anchor_dock_get_description_impl(ROOT)
            assert "child docks: 0" in description and "The complete live note" in description
            point = await server._anchor_point_read_impl(A)
            assert "path: Root #dock" in point and "The complete live note" in point
    asyncio.run(scenario())
    assert {
        "_project_node_children", "_project_dock_peek",
        "_project_purge_preview", "_project_anchor_point_header",
    } <= set(seen)


def test_lens_resolution_order_and_successful_results_are_preserved(monkeypatch):
    view = source()
    order = []
    ctx = le.LensEvalContext(
        view.nodes_by_id,
        lambda handle: {"id": "grp-topic", "root_uuid": ROOT, "prefixes": ["topic"]},
        lambda handle: order.append(("root", handle)) or handle,
        resolve_inherited_root=lambda handle: order.append(("inherited", handle)) or handle,
    )
    recipe = parse_lens_spec({"kind": "merge", "operation": "difference", "inputs": [
        {"kind": "group", "group_handle": "Topic"},
        {"kind": "merge", "operation": "union", "inputs": [
            {"kind": "subtree", "root_handle": B},
            {"kind": "tags", "root_handle": A, "tags": ["missing"]},
        ]},
    ]})
    ci.index_facts(view, policy.SELECTION_TOPOLOGY)

    async def scenario():
        with pinned(view):
            result = await le.evaluate_lens_for_read(recipe, ctx, view=view)
            assert result.effective_leaf_ids == frozenset({A})
            assert [report.path for report in result.per_atom_reports] == [
                "inputs[0]", "inputs[1].inputs[0]", "inputs[1].inputs[1]",
            ]
            assert result.canonical_lens.inputs[0].root_handle is None
    asyncio.run(scenario())
    assert order == [("inherited", ROOT), ("root", B), ("root", A)]


def test_executor_has_one_submission_and_join_implementation():
    modules = [ast.parse(inspect.getsource(module)) for module in (ci, runtime)]
    submissions = [
        node for module in modules for node in ast.walk(module)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run_in_executor"
    ]
    assert len(submissions) == 1
    assert "_data_worker" in inspect.getsource(runtime.run_carto_cpu)
    assert "shield" not in inspect.getsource(runtime.run_carto_cpu)


def test_carto_adapter_preserves_task_future_and_failure(tmp_path):
    async def scenario():
        control = runtime.CartoJobControl(task=asyncio.current_task())
        context = runtime.CartoJobContext(
            job_file=tmp_path / "job.json", job_dir=tmp_path,
            log_file=None, job_control=control,
        )
        registered = []
        failure = ValueError("Exact worker failure")
        with runtime.carto_job_scope(context):
            def work(*, value):
                assert runtime.current_carto_job_context() is None
                return value
            assert await runtime.run_carto_cpu("data", work, value=7) == 7
            assert control.cpu_future is None and control.phase == "data"

            async def child():
                with pytest.raises(RuntimeError, match="owning task"):
                    await runtime.run_carto_cpu("wrong task", work, value=1)
                assert await ci._data_worker(work, value=8) == 8
            await asyncio.create_task(child())
            with pytest.raises(ValueError) as caught:
                await runtime.run_carto_cpu("failure", lambda: (_ for _ in ()).throw(failure))
            assert caught.value is failure and control.cpu_failure == ("failure", failure)
            assert control.cpu_future is None
            assert await ci._data_worker(work, value=9, _on_submit=registered.append) == 9
        assert len(registered) == 1 and registered[0].result() == 9
    asyncio.run(scenario())


def test_read_projection_join_survives_repeated_cancellation():
    from test_n06_daemon_restart import controller, restart_body, Clock

    async def scenario():
        release, entered = threading.Event(), threading.Event()
        clock, exits = Clock(), []
        ctl = controller(clock=clock, exit_callback=lambda: exits.append("exit"))
        view = source()
        worker_task = None

        def work():
            entered.set()
            assert release.wait(5)
            return "joined"

        async def body():
            nonlocal worker_task
            worker_task = asyncio.current_task()
            async with ctl.operation_scope("heavy read"):
                with pinned(view):
                    try:
                        return await ci._data_worker(work)
                    finally:
                        assert release.is_set()
                        assert current_operation_cache().view is view

        token = ctl.admit_work("read")
        waiter = asyncio.create_task(ctl.run_admitted(token, body()))
        await wait_event(entered)
        try:
            _, accepted = ctl.request_restart(restart_body(ctl))
            worker_task.cancel()
            await asyncio.sleep(0)
            worker_task.cancel()
            await asyncio.sleep(0)
            assert not worker_task.done()
            assert ctl.snapshot()["active_operations"] == ctl.snapshot()["active_work"] == 1
            assert not exits
            clock.now = ctl._attempt.deadline
            ctl._notify()
            failed = await ctl.wait_restart(accepted["restart_id"])
            assert failed["error"]["reason"] == "drain_timeout"
            assert not worker_task.done() and not exits
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert ctl.snapshot()["active_operations"] == ctl.snapshot()["active_work"] == 0
    asyncio.run(asyncio.wait_for(scenario(), 5))
