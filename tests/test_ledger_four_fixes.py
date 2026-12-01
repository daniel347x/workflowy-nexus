"""Ledger review items 1, 2, 3 and 7 ([ap:123G01]): four narrow daemon repairs.

1. A committed create/update/complete is never re-sent: a 429, a dropped
   connection or a slow read-back after the write sends exactly one POST
   (MCI CF-68 (ii)/(iv), CF-131), and ETCH / capture envelopes keep the
   nodes they created (CF-75).
2. Workflowy's bare-domain auto-links stay links, in notes and names
   (CF-110 + CF-107); the refresh coordinator clears its rerun flag on an
   abnormal exit (CF-67).
3. A move into the moved node's own subtree is refused, crossed moves
   included; topology walks survive a parent cycle (CF-73, CF-135).
4. A name Workflowy would parse into a link that eats its leading AP-ID is
   refused before any write (CF-87, CF-89).

All local: MockTransport and stubs, no network, no real Workflowy.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from workflowy_mcp import server
from workflowy_mcp.archive_store import ArchiveStore
from workflowy_mcp.carto_write_governor import WriteGovernorSettings, WriteSlotTicket
from workflowy_mcp.client import api_client_core
from workflowy_mcp.client.api_client_core import (
    WorkFlowyClientCore,
    _semantic_name_for_tag_merge,
)
from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus
from workflowy_mcp.client import api_client_nexus as nx
from workflowy_mcp.coherence.cache_view import CacheViewPublisher, unpopulated_cache_view
from workflowy_mcp.coherence.canonical_node import (
    _note_wire_to_semantic,
    _semantic_name_non_cascading,
)
from workflowy_mcp.f8_slice_policy import build_selected_subtree_from_cache
from workflowy_mcp.merge_slice_groups_policy import compute_merge_full_cover
from workflowy_mcp.models import (
    APIConfiguration,
    NetworkError,
    NodeCreateRequest,
    NodeUpdateRequest,
    ValidationError,
    WorkFlowyNode,
)

_TITLE = "[ap:AHC8RB] ⚖️ CONSOLIDATION · FINAL · covers Chain 1 · SELECT [ap:XX7OWT](subtree)"


class _Governor:
    """The smallest governed-sender double: every slot is granted at once."""

    def __init__(self) -> None:
        self.settings = WriteGovernorSettings(
            interval_seconds=1.0,
            max_wait_before_refusal_seconds=30.0,
            retry_after_fallback_seconds=60.0,
        )
        self.paths = SimpleNamespace(account_scope_id="b" * 32)

    async def acquire_write_slot(self, operation: str, **_kwargs: Any) -> WriteSlotTicket:
        return WriteSlotTicket(0.0, 0.0, operation)

    async def recheck_before_send(self, _ticket: WriteSlotTicket, **_kwargs: Any) -> None:
        return None

    async def defer_global_writes_until(self, delay: float, **_kwargs: Any) -> float:
        return 1_000.0 + delay

    def now_epoch(self) -> float:
        return 1_000.0


def _client(handler) -> WorkFlowyClientCore:
    client = WorkFlowyClientCore(APIConfiguration(api_key="four-fixes-test-key"))
    client._client = httpx.AsyncClient(
        base_url="https://workflowy.com/api/v1", transport=httpx.MockTransport(handler),
    )
    client._write_governor = _Governor()

    async def no_sleep(_seconds: float, _operation: str) -> None:
        await asyncio.sleep(0)

    client._sleep_with_operation_cancel = no_sleep  # type: ignore[method-assign]
    return client


def _json(request: httpx.Request, status: int, payload: Any = None) -> httpx.Response:
    if payload is None:
        return httpx.Response(status, request=request)
    return httpx.Response(status, json=payload, request=request)


def _read_back_handler(posts: list[str], read_back):
    """POSTs succeed; every GET /nodes/{id} is answered by ``read_back``."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
            if request.url.path.endswith("/nodes/"):
                return _json(request, 200, {"item_id": "new-1"})
            return _json(request, 200, {"status": "ok"})
        return await read_back(request)

    return handler


async def _get_429(request: httpx.Request) -> httpx.Response:
    return httpx.Response(429, headers={"Retry-After": "0"}, request=request)


async def _get_dropped(request: httpx.Request) -> httpx.Response:
    raise httpx.RemoteProtocolError("Server disconnected without sending a response", request=request)


# ---------------------------------------------------------------------------
# 1 · a committed write is never re-sent
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("read_back", [_get_429, _get_dropped], ids=["429", "transport_error"])
def test_create_read_back_failure_after_commit_posts_exactly_once(read_back):
    posts: list[str] = []
    client = _client(_read_back_handler(posts, read_back))

    async def scenario():
        try:
            return await client.create_node(
                NodeCreateRequest(name="Captured", parent_id="parent-1", position="bottom"),
                _internal_call=True,
            )
        finally:
            await client.close()

    node = asyncio.run(scenario())
    assert posts == ["/api/v1/nodes/"]
    assert node.id == "new-1"
    assert node.parent_id == "parent-1"


@pytest.mark.parametrize("failure", ["429", "transport_error", "skipped"])
def test_unobserved_create_is_dirty_until_a_successful_get_repairs_the_cache(failure):
    """No duplicate POST, fabricated metadata, or permanent bare cache record."""
    posts: list[str] = []
    gets = []
    observed = {
        "id": "new-1", "name": "Captured (server)", "parent_id": "parent-1",
        "priority": 17, "createdAt": 1796128976, "modifiedAt": 1796128999,
    }

    async def read_back(request):
        gets.append(request.url.path)
        if len(gets) == 1 and failure != "skipped":
            return await (_get_429(request) if failure == "429" else _get_dropped(request))
        return _json(request, 200, {"node": observed})

    client = _tree_client(_read_back_handler(posts, read_back), [
        {"id": "parent-1", "name": "Parent"},
        {"id": "sibling", "name": "Sibling", "parent_id": "parent-1", "priority": 1},
    ])

    async def scenario():
        try:
            original = client._cache_view_publisher.capture()
            node = await client.create_node(
                NodeCreateRequest(name="Captured", parent_id="parent-1", position="bottom"),
                _internal_call=True, fetch_created_node=failure != "skipped",
            )
            incomplete, dirty = client._capture_view_and_dirty()
            assert node.id == "new-1"
            assert incomplete.nodes_by_id["new-1"]["priority"] is None
            assert "new-1" in dirty
            if failure == "skipped":
                assert gets == []
            fetched = await client.get_node("new-1")
            repaired, dirty = client._capture_view_and_dirty()
            for field in ("priority", "createdAt", "modifiedAt", "name"):
                assert repaired.nodes_by_id["new-1"][field] == observed[field]
            assert fetched.priority == 17
            assert "new-1" not in dirty
            assert "new-1" not in original.nodes_by_id
            assert incomplete.nodes_by_id["new-1"]["priority"] is None
            assert posts == ["/api/v1/nodes/"]
        finally:
            await client.close()

    asyncio.run(scenario())


def test_create_slow_read_back_is_waited_out_never_cancelled(monkeypatch):
    """A read-back past the 10 s mark is waited for: one POST, the GET's node returned."""
    posts: list[str] = []

    async def slow_get(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.01)
        return _json(request, 200, {"node": {"id": "new-1", "name": "Captured (server)"}})

    client = _client(_read_back_handler(posts, slow_get))
    warnings: list[str] = []
    monkeypatch.setattr(
        api_client_core._ClientLogger, "warning",
        lambda _self, msg, *a, **k: warnings.append(str(msg)),
    )
    real_wait, real_wait_for = asyncio.wait, asyncio.wait_for
    timed_out: set[int] = set()

    def is_read_back(task) -> bool:
        return getattr(task.get_coro(), "__qualname__", "").endswith(".get")

    async def ten_seconds_pass_once(fs, *, timeout=None, return_when=asyncio.ALL_COMPLETED):
        task = next(iter(fs))
        if is_read_back(task) and id(task) not in timed_out:
            timed_out.add(id(task))
            await asyncio.sleep(0)
            return set(), set(fs)
        return await real_wait(fs, timeout=timeout, return_when=return_when)

    async def wait_for_times_out_once(aw, timeout):
        # What the real wait_for does at 10 s: cancel the awaited task, then raise.
        if isinstance(aw, asyncio.Task) and is_read_back(aw) and id(aw) not in timed_out:
            timed_out.add(id(aw))
            aw.cancel()
            raise asyncio.TimeoutError()
        return await real_wait_for(aw, timeout)

    monkeypatch.setattr(asyncio, "wait", ten_seconds_pass_once)
    monkeypatch.setattr(asyncio, "wait_for", wait_for_times_out_once)

    async def scenario():
        try:
            return await client.create_node(
                NodeCreateRequest(name="Captured", parent_id="parent-1", position="bottom"),
                _internal_call=True,
            )
        finally:
            await client.close()

    node = asyncio.run(scenario())
    assert posts == ["/api/v1/nodes/"]
    assert node.id == "new-1" and node.name == "Captured (server)"
    assert any("create_node[GET]: still waiting" in warning for warning in warnings)


@pytest.mark.parametrize("read_back", [_get_429, _get_dropped], ids=["429", "transport_error"])
def test_update_read_back_failure_after_commit_posts_exactly_once(read_back):
    posts: list[str] = []
    client = _client(_read_back_handler(posts, read_back))

    async def scenario():
        try:
            return await client.update_node("node-1", NodeUpdateRequest(name="Renamed"))
        finally:
            await client.close()

    node = asyncio.run(scenario())
    assert posts == ["/api/v1/nodes/node-1"]
    assert node.id == "node-1" and node.name == "Renamed"


@pytest.mark.parametrize("completed", [True, False], ids=["complete", "uncomplete"])
def test_completion_read_back_failure_after_commit_posts_exactly_once(completed):
    posts: list[str] = []
    client = _client(_read_back_handler(posts, _get_429))

    async def scenario():
        try:
            if completed:
                return await client.complete_node("node-1")
            return await client.uncomplete_node("node-1")
        finally:
            await client.close()

    node = asyncio.run(scenario())
    verb = "complete" if completed else "uncomplete"
    assert posts == [f"/api/v1/nodes/node-1/{verb}"]
    assert node.id == "node-1" and node.cp is completed


def test_etch_says_created_when_only_the_children_failed(monkeypatch):
    """CF-75: a fresh-root hold failure after the root landed is not 'Failed to create'."""
    client = WorkFlowyClientNexus.__new__(WorkFlowyClientNexus)
    client._log_to_file = lambda *_a, **_k: None  # type: ignore[method-assign]
    client._mark_nodes_export_dirty = lambda _ids: None  # type: ignore[method-assign]
    created: list[str] = []

    async def fake_create(request, _internal_call=False, **_kwargs):
        created.append(request.name)
        return WorkFlowyNode(id=f"id-{len(created)}", name=request.name)

    client.create_node = fake_create  # type: ignore[method-assign]

    class _HoldFails:
        async def __aenter__(self):
            raise RuntimeError("fresh-root hold timed out")

        async def __aexit__(self, *_exc):
            return False

    result = asyncio.run(client.workflowy_etch(
        "parent-1", [{"name": "Root", "children": [{"name": "Child"}]}],
        fresh_root_hold=lambda _root: _HoldFails(),
    ))
    assert created == ["Root"]
    assert result["nodes_created"] == 1 and result["root_node_ids"] == ["id-1"]
    assert result["errors"] and result["errors"][0].startswith("Created 'Root' (id-1)")
    assert "Failed to create" not in result["errors"][0]


def test_add_to_anchor_tag_failure_keeps_the_created_roots(monkeypatch):
    """CF-75: a tag write failing after ETCH landed reports the roots, not a bare error."""
    parent = "aaaaaaaa-1111-2222-3333-444444444444"
    client = WorkFlowyClientNexus.__new__(WorkFlowyClientNexus)

    async def export_nodes(node_id=None, use_cache=True, **_kw):
        return {"nodes": [{"id": parent, "name": "Anchor", "note": "", "parent_id": None}]}

    async def etch(_parent_id, _nodes, nodes_file=None):
        return {"success": True, "nodes_created": 1, "root_node_ids": ["root-1"], "errors": []}

    async def add_tag(_node_id, _tag, max_retries=10):
        raise RuntimeError("tag write timed out")

    client.export_nodes = export_nodes  # type: ignore[assignment]
    client.workflowy_etch = etch  # type: ignore[assignment]
    client.workflowy_add_tag = add_tag  # type: ignore[assignment]
    monkeypatch.setattr(nx, "resolve_uuid_or_anchor_point_handle",
                        lambda handle, nodes_by_id: {"resolved_uuid": handle, "resolved_via": "uuid"})
    monkeypatch.setattr(nx, "_classify_node_map_state",
                        lambda uuid, nodes_by_id: {"state": "unmapped", "file_path": None})
    monkeypatch.setattr(nx, "_anchor_target_guard_error", lambda verdict: None)

    result = asyncio.run(client.add_to_anchor(
        parent, content="body", name="Captured", tags=["prog-human"],
    ))
    assert result["success"] is False
    assert result["root_node_ids"] == ["root-1"] and result["nodes_created"] == 1
    assert "do not capture again" in result["error"]


# ---------------------------------------------------------------------------
# 2 · bare-domain links stay links; the refresh coordinator never spins
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wire, semantic", [
    ('Host <a href="http://gitlab.com">gitlab.com</a>', "Host gitlab.com"),
    ('see <a href="https://gitlab.com/">gitlab.com</a>.', "see gitlab.com."),
    ('<a href="http://gitlab.com/">gitlab.com/</a> &amp; more', "gitlab.com/ & more"),
    ('mail <a href="http://proton.me">proton.me</a> &lt;b&gt;', "mail proton.me <b>"),
])
def test_note_bare_domain_autolink_round_trips(wire, semantic):
    assert _note_wire_to_semantic(wire) == semantic
    # Re-encoding the semantic text sends the label as typed, never markup.
    encoded = WorkFlowyClientCore.encode_for_workflowy_api(semantic, "note", operation="update")
    assert "&lt;a" not in encoded and "<a" not in encoded
    assert _note_wire_to_semantic(encoded) == semantic


@pytest.mark.parametrize("wire", [
    '<a href="https://example.test/docs">Read the docs</a>',
    '<a href="http://gitlab.com">gitlab.org</a>',
    '<a href="ftp://gitlab.com">gitlab.com</a>',
])
def test_note_named_links_are_still_preserved(wire):
    assert _note_wire_to_semantic(wire) == wire


def test_note_label_equals_href_rule_is_unchanged():
    wire = '<a href="https://example.test/?a=1&amp;b=2">https://example.test/?a=1&amp;b=2</a>'
    assert _note_wire_to_semantic(wire) == "https://example.test/?a=1&b=2"


@pytest.mark.parametrize("wire, semantic", [
    ('<a href="http://Docs.co">Docs.co</a> quarterly-status inventory (draft rev 2026)',
     "Docs.co quarterly-status inventory (draft rev 2026)"),
    ('Ops → ExampleSite Overview · <a href="http://status.example.org">status.example.org</a> #ops',
     "Ops → ExampleSite Overview · status.example.org #ops"),
    ('<a href="https://x.test/">https://x.test/</a> &amp;amp; y', "https://x.test/ &amp; y"),
])
def test_name_autolinks_round_trip(wire, semantic):
    assert _semantic_name_non_cascading(wire) == semantic
    assert _semantic_name_for_tag_merge(wire) == semantic
    encoded = WorkFlowyClientCore.encode_for_workflowy_api(semantic, "name", operation="update")
    assert "&lt;a" not in encoded and "<a" not in encoded
    assert _semantic_name_for_tag_merge(encoded) == semantic


def test_name_named_link_is_preserved():
    wire = '<a href="https://example.test/">Example site</a> title'
    assert _semantic_name_non_cascading(wire) == wire


def test_refresh_worker_abnormal_exit_clears_the_rerun_flag(monkeypatch):
    """CF-67: a BaseException after a coalesced request must not leave the flag set."""

    class _Abnormal(BaseException):
        pass

    class _Client:
        async def refresh_nodes_export_cache(self, **_kwargs):
            server._nodes_export_refresh_rerun_requested = True  # a request arrived mid-refresh
            raise _Abnormal()

    async def quiet(*_args, **_kwargs):
        return None

    monkeypatch.setattr(server, "get_client", lambda: _Client())
    monkeypatch.setattr(server, "_send_ws_json_best_effort", quiet)
    monkeypatch.setattr(server, "_emit_nodes_export_cache_status", quiet)
    monkeypatch.setattr(server, "_nodes_export_refresh_rerun_requested", False)
    monkeypatch.setattr(server, "_nodes_export_refresh_state", "idle")
    monkeypatch.setattr(server, "_nodes_export_refresh_task", None)
    monkeypatch.setattr(server, "_nodes_export_refresh_lock", asyncio.Lock())
    monkeypatch.setattr(server, "_nodes_export_refresh_idle_event", asyncio.Event())

    async def scenario():
        await server._nodes_export_cache_refresh_worker()
        assert server._nodes_export_refresh_rerun_requested is False
        assert server._nodes_export_refresh_state == "idle"
        await asyncio.wait_for(server._await_nodes_export_cache_quiescent("cf67"), timeout=2)

    asyncio.run(scenario())


def test_refresh_recovery_clears_the_rerun_flag(monkeypatch):
    """CF-67: the done-callback recovery path clears the flag too."""
    monkeypatch.setattr(server, "_nodes_export_refresh_rerun_requested", True)
    monkeypatch.setattr(server, "_nodes_export_refresh_state", "queued")
    monkeypatch.setattr(server, "_nodes_export_refresh_lock", asyncio.Lock())
    monkeypatch.setattr(server, "_nodes_export_refresh_idle_event", asyncio.Event())
    task = object()
    monkeypatch.setattr(server, "_nodes_export_refresh_task", task)

    asyncio.run(server._recover_nodes_export_refresh_task(task))
    assert server._nodes_export_refresh_rerun_requested is False
    assert server._nodes_export_refresh_task is None


# ---------------------------------------------------------------------------
# 3 · moves into the moved node's own subtree; cyclic topology walks
# ---------------------------------------------------------------------------


def _tree_client(handler, nodes: list[dict[str, Any]]) -> WorkFlowyClientCore:
    client = _client(handler)
    client._cache_view_publisher = CacheViewPublisher(
        unpopulated_cache_view(account_scope_id=client._safe_account_scope_id()),
        transition_policy=client._transition_effect_policy,
    )
    client._publish_lineage_view(
        {"nodes": nodes}, epoch_number=1, epoch_id="e" * 32, adopted_sequence=0,
        snapshot_timestamp="now",
    )
    return client


_TREE = [
    {"id": "root-a", "name": "A", "parent_id": None},
    {"id": "x", "name": "X", "parent_id": "root-a"},
    {"id": "x-child", "name": "X child", "parent_id": "x"},
    {"id": "x-grandchild", "name": "X grandchild", "parent_id": "x-child"},
    {"id": "y", "name": "Y", "parent_id": "root-a"},
]


def _move_handler(moves: list[str]):
    async def handler(request: httpx.Request) -> httpx.Response:
        moves.append(request.url.path)
        await asyncio.sleep(0.01)  # let a concurrent move interleave
        return _json(request, 200, {"status": "ok"})

    return handler


@pytest.mark.parametrize("target", ["x", "x-child", "x-grandchild"])
def test_move_into_own_subtree_is_refused_before_any_write(target):
    moves: list[str] = []
    client = _tree_client(_move_handler(moves), _TREE)

    async def scenario():
        try:
            await client.move_node("x", target, "bottom")
        finally:
            await client.close()

    with pytest.raises(ValidationError, match="No write was made"):
        asyncio.run(scenario())
    assert moves == []


def test_ordinary_move_still_moves_and_patches_the_cache():
    moves: list[str] = []
    client = _tree_client(_move_handler(moves), _TREE)

    async def scenario():
        try:
            return await client.move_node("x", "y", "bottom")
        finally:
            await client.close()

    assert asyncio.run(scenario()) is True
    assert moves == ["/api/v1/nodes/x/move"]
    assert client._cache_view_publisher.capture().nodes_by_id["x"]["parent_id"] == "y"


def test_crossed_concurrent_moves_cannot_both_land():
    """X under Y while Y under X: exactly one lands, the other is refused unsent."""
    moves: list[str] = []
    client = _tree_client(_move_handler(moves), _TREE)

    async def scenario():
        try:
            return await asyncio.gather(
                client.move_node("x", "y", "bottom"),
                client.move_node("y", "x", "bottom"),
                return_exceptions=True,
            )
        finally:
            await client.close()

    first, second = asyncio.run(scenario())
    assert first is True
    assert isinstance(second, ValidationError)
    assert moves == ["/api/v1/nodes/x/move"]


_CYCLE = {
    "a": {"id": "a", "name": "A", "parent_id": "b"},
    "b": {"id": "b", "name": "B", "parent_id": "a"},
}


def test_build_selected_subtree_survives_a_parent_cycle():
    tree = build_selected_subtree_from_cache(_CYCLE, "a", lambda _node: True, view=None)
    assert tree["id"] == "a"
    assert [child["id"] for child in tree["children"]] == ["b"]
    assert tree["children"][0]["children"] == []


def test_merge_full_cover_survives_a_parent_cycle():
    assert compute_merge_full_cover(_CYCLE, ["a"], {"a", "b"}, set(), view=None) == set()


def test_archive_verbatim_subtree_records_survives_a_cycle():
    records = {
        "a": {"id": "a", "name": "A", "parent_id": "b"},
        "b": {"id": "b", "name": "B", "parent_id": "a"},
    }
    facts = SimpleNamespace(
        per_file_ids={"f.json": ("a", "b")},
        corpus={"f.json": {"records_by_id": records,
                           "record_children": {"a": ["b"], "b": ["a"]}}},
        per_file_membership={"f.json": {"a", "b"}},
    )
    store = SimpleNamespace(ensure_loaded=lambda: None, footprint_for=lambda _view: facts)
    subtree = ArchiveStore.verbatim_subtree_records(store, "f.json", "a", live_view=object())
    assert [record["id"] for record in subtree] == ["a", "b"]


def test_promote_is_within_fails_closed_on_a_cycle():
    assert server._promote_is_within(_CYCLE, "a", "elsewhere") is True
    tree = {"d": {"id": "d", "parent_id": "s"}, "s": {"id": "s", "parent_id": None}}
    assert server._promote_is_within(tree, "d", "s") is True
    assert server._promote_is_within(tree, "s", "d") is False


# ---------------------------------------------------------------------------
# 4 · names that would eat their leading AP-ID
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", [
    _TITLE,
    "✅ [ap:AHC8RB] done · see [docs](https://example.test/docs)",
    "[ap:AHC8RB](subtree)",
])
def test_name_that_would_eat_its_leading_ap_id_is_refused(name):
    ok, error = WorkFlowyClientCore._validate_name(name)
    assert ok is False
    assert "[ap:AHC8RB]" in error and "SELECT [ap:LEAF] (subtree)" in error


@pytest.mark.parametrize("name", [
    "[ap:AHC8RB] ⚖️ FINAL · SELECT [ap:XX7OWT] (subtree)",
    "See [docs](https://example.test/docs)",
    "[ap:AHC8RB] plain title with [brackets] and (parens)",
])
def test_names_workflowy_keeps_intact_are_allowed(name):
    assert WorkFlowyClientCore._validate_name(name) == (True, None)


def test_create_and_update_refuse_the_title_before_any_request():
    requests: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(f"{request.method} {request.url.path}")
        return _json(request, 200, {"item_id": "never"})

    client = _client(handler)

    async def scenario():
        try:
            with pytest.raises(NetworkError, match="Name refused"):
                await client.create_node(
                    NodeCreateRequest(name=_TITLE, parent_id="parent-1"), _internal_call=True,
                )
            with pytest.raises(NetworkError, match="Name refused"):
                await client.update_node("node-1", NodeUpdateRequest(name=_TITLE))
        finally:
            await client.close()

    asyncio.run(scenario())
    assert requests == []


def test_etch_preflight_refuses_the_title_with_zero_writes():
    client = WorkFlowyClientNexus.__new__(WorkFlowyClientNexus)
    client._log_to_file = lambda *_a, **_k: None  # type: ignore[method-assign]

    async def never(*_args, **_kwargs):
        raise AssertionError("no create may be attempted")

    client.create_node = never  # type: ignore[method-assign]
    result = asyncio.run(client.workflowy_etch(
        "parent-1", [{"name": "fine sibling"}, {"name": _TITLE}],
    ))
    assert result["success"] is False and result["nodes_created"] == 0
    assert "nodes[1].name: Name refused" in result["errors"][0]
