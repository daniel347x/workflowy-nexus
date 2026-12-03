"""The semantic UTF-8 note ceiling is shared by every note-writing transport."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from coherence_harness import make_boundary_capable
from n05_region_harness import isolate_claim_scope
from test_carto_write_governor_phase_b import _real_governed_client
from test_mutation_regions_n05_fences import legacy_region_fronts
from test_n03_transition_create import Account, setup_client, transaction
from workflowy_mcp import server
from workflowy_mcp.client.api_client_core import WorkFlowyClientCore
from workflowy_mcp.client.api_client_etch import WorkFlowyClientEtch
from workflowy_mcp.client.create_transport import (
    LlmInsertAfterTransport,
    PlacementIntent,
    SendStage,
)
from workflowy_mcp.coherence.barrier import hard_stop_state
from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
from workflowy_mcp.models import NetworkError, NodeCreateRequest, NodeUpdateRequest, WorkFlowyNode

LIMIT = 1_048_576
NODE = "11111111-1111-4111-8111-111111111111"
PARENT = "e17fb70d-5308-41c1-813d-df966ac674fc"
PREDECESSOR = "325b64e4-1bb3-4d0c-ab65-f291aaf19c9c"
GUIDANCE = (
    "Workflowy holds results, not raw data: write the bulk to a file (with its "
    "lifespan) and keep the result and the file's path here."
)


@pytest.mark.parametrize("note,size,allowed", [
    (None, 0, True),
    ("", 0, True),
    ("x" * LIMIT, LIMIT, True),
    ("x" * (LIMIT + 1), LIMIT + 1, False),
    ("é" * (LIMIT // 2), LIMIT, True),
    ("é" * (LIMIT // 2) + "x", LIMIT + 1, False),
    ("\ud800", 3, True),
    ("x" * (LIMIT - 2) + "\ud800", LIMIT + 1, False),
])
def test_boundary_counts_semantic_utf8_without_surrogate_crash(note, size, allowed):
    for skip in (False, True):
        ok, error = WorkFlowyClientCore._validate_note(note, skip_newline_check=skip)
        assert ok is allowed
        if allowed:
            assert error is None
        else:
            assert error == f"note_too_large: note is {size} bytes; ceiling is {LIMIT} bytes. {GUIDANCE}"
    assert WorkFlowyClientCore._validate_note(123) == (False, "Note must be a string, got int")


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("size,allowed", [(125_000, True), (740_000, True), (LIMIT, True), (LIMIT + 1, False)])
def test_create_and_update_validate_before_encoding_or_send(tmp_path, monkeypatch, operation, size, allowed):
    async def run():
        sends = []

        def handler(request):
            if request.method == "GET":
                return httpx.Response(200, json={"node": {"id": NODE, **sends[-1]}})
            sends.append(json.loads(request.content))
            return httpx.Response(200, json={"item_id": NODE} if operation == "create" else {"status": "ok"})

        client, _, _ = _real_governed_client(tmp_path, handler)
        client.get_node = AsyncMock(return_value=WorkFlowyNode(id=NODE, name="Title"))
        encoder = client.encode_for_workflowy_api
        encoded = []

        def record(text, field, **kwargs):
            encoded.append(field)
            return encoder(text, field, **kwargs)

        monkeypatch.setattr(client, "encode_for_workflowy_api", record)
        note = "<" * size  # Wire expansion must not lower the semantic ceiling.
        async with client._client:
            if operation == "create":
                call = client.create_node(NodeCreateRequest(name="Title", note=note), _internal_call=True)
            else:
                call = client.update_node(NODE, NodeUpdateRequest(note=note))
            if allowed:
                await call
                assert len(sends) == 1
                assert sends[0]["note"] == "&lt;" * size
                assert encoded.count("note") == 1
            else:
                with pytest.raises(NetworkError, match="note_too_large") as caught:
                    await call
                assert GUIDANCE in str(caught.value)
                assert sends == encoded == []
                client.get_node.assert_not_awaited()
    asyncio.run(run())


def _stored_client(monkeypatch, tmp_path, note, *, name="Title #old", layout=None):
    """A stored oversized note; fake UPDATE applies the real pure validator."""
    client = WorkFlowyClientEtch.__new__(WorkFlowyClientEtch)
    state = {"id": NODE, "name": name, "note": note, "data": {"layoutMode": layout}}
    writes = []

    async def get(node_id, **kwargs):
        return WorkFlowyNode(**state)

    async def update(node_id, request, **kwargs):
        if request.note is not None:
            ok, error = client._validate_note(request.note)
            if not ok:
                raise NetworkError(error)
        payload = request.model_dump(exclude_none=True)
        writes.append(payload)
        state.update({key: value for key, value in payload.items() if key in ("name", "note")})
        return WorkFlowyNode(**state)

    client.get_node = AsyncMock(side_effect=get)
    client.update_node = AsyncMock(side_effect=update)
    make_boundary_capable(client, nodes=[{"id": NODE, "parent_id": None}])
    isolate_claim_scope(client, tmp_path)
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_rate_limiter", None)

    async def resolve(node_id, **kwargs):
        return node_id

    monkeypatch.setattr(server, "_resolve_mutator_node_id", resolve)
    monkeypatch.setattr(server, "_resolve_generic_node_handle", resolve)
    legacy_region_fronts(monkeypatch, tmp_path, nodes=(), entries=(
        "_node_edit_core", "_node_note_concat_impl",
    ))
    return client, state, writes


@pytest.mark.parametrize("position", ["append", "prepend"])
def test_concat_refuses_final_note_and_surfaces_ordinary_tool_error(monkeypatch, tmp_path, position):
    old = "x" * (LIMIT - 1)
    _, state, writes = _stored_client(monkeypatch, tmp_path, old)
    result = asyncio.run(server.dispatch_operation(
        server.build_node_registry(), f"{position}_note", {"node_handle": NODE, "text": "x"},
    ))
    assert result["success"] is False
    assert result["error"]["code"] == "operation_failed"
    assert f"note_too_large: note is {LIMIT + 1} bytes; ceiling is {LIMIT} bytes." in result["error"]["message"]
    assert GUIDANCE in result["error"]["message"]
    assert writes == []
    assert state["note"] == old


def test_etch_preflights_entire_forest_before_any_create():
    client = WorkFlowyClientEtch.__new__(WorkFlowyClientEtch)
    client.create_node = AsyncMock(return_value=WorkFlowyNode(id=NODE, name="Created"))
    client._log_to_file = lambda *args, **kwargs: None
    result = asyncio.run(client.workflowy_etch(PARENT, [
        {"name": "Valid first root", "note": "small"},
        {"name": "Second root", "children": [{"name": "Too large", "note": "x" * (LIMIT + 1)}]},
    ]))
    assert result["success"] is False
    assert result["nodes_created"] == 0
    assert result["root_node_ids"] == []
    assert f"nodes[1].children[0].note: note_too_large: note is {LIMIT + 1} bytes" in result["errors"][0]
    assert GUIDANCE in result["errors"][0]
    client.create_node.assert_not_awaited()


def test_llm_multi_item_refuses_whole_insert_before_dispatch(tmp_path):
    async def run():
        client, _, _ = _real_governed_client(tmp_path, lambda request: pytest.fail("No HTTP is allowed"))
        client._send_workflowy_write = AsyncMock(return_value=httpx.Response(
            200, json={"results": [{"op": "insert", "status": "ok", "created": 2}]},
        ))
        preflight, stage = AsyncMock(), SendStage()
        async with client._client:
            with pytest.raises(NetworkError, match="note_too_large"):
                await LlmInsertAfterTransport(client).insert_after(PARENT, PREDECESSOR, [
                    NodeCreateRequest(name="Valid", note="small"),
                    NodeCreateRequest(name="Too large", note="x" * (LIMIT + 1)),
                ], before_send=preflight, send_stage=stage)
        client._send_workflowy_write.assert_not_awaited()
        preflight.assert_not_awaited()
        assert not stage.dispatch_started
    asyncio.run(run())


@pytest.mark.parametrize("forced_v1", [False, True])
def test_transition_refusal_is_definitive_not_ambiguous(tmp_path, forced_v1):
    async def run():
        account = Account()
        client, _, _, _ = setup_client(tmp_path, account, forced=forced_v1)
        async with client._client, transaction(client) as tx:
            tx._joined_verification = AsyncMock(wraps=tx._joined_verification)
            with pytest.raises(NetworkError, match="note_too_large"):
                await tx.create(NodeCreateRequest(
                    parent_id=PARENT, name="Too large", note="x" * (LIMIT + 1),
                ), PlacementIntent.after(PREDECESSOR))
            tx._joined_verification.assert_not_awaited()
            assert account.calls == []
            assert not (await hard_stop_state(client._coherence_paths())).hard_dirty
    asyncio.run(run())


@pytest.mark.parametrize("channel", [
    "name", "tag_add", "tag_remove", "tag_rename", "emoji", "assign", "remove_id", "touch_name", "touch_layout",
])
def test_name_only_channels_never_resend_oversized_note(monkeypatch, tmp_path, channel):
    old = "x" * (LIMIT + 1)
    name = "[ap:OLD123] Title #old" if channel == "remove_id" else "Title #old"
    client, state, writes = _stored_client(
        monkeypatch, tmp_path, old, name=name, layout="h1" if channel == "touch_layout" else None,
    )
    kwargs = {
        "name": {"name": "Renamed"},
        "emoji": {"_leading_emoji_mutation": server.LeadingEmojiMutation(mode="replace", emoji="✅")},
        "assign": {"_assign_ap_core": "NEW123"},
        "remove_id": {"_remove_ap_id": True},
        "touch_name": {"_touch": True},
        "touch_layout": {"_touch": True},
    }

    async def run():
        if channel.startswith("tag_"):
            method, args = {
                "tag_add": (client.workflowy_add_tag, (NODE, ["new"])),
                "tag_remove": (client.workflowy_remove_tag, (NODE, ["old"])),
                "tag_rename": (client.workflowy_rename_tag, (NODE, "old", "new")),
            }[channel]
            async with cache_operation_boundary(client, "note-ceiling-tag-test"):
                await method(*args)
        else:
            await server._node_edit_core(NODE, **kwargs[channel])
    asyncio.run(run())
    assert len(writes) == 1
    assert "note" not in writes[0]
    assert state["note"] == old


def test_shrinking_edit_and_non_note_crud_on_oversized_stored_note(tmp_path):
    async def run():
        stored = {"id": NODE, "name": "Title", "note": "x" * (LIMIT + 1)}
        writes = []

        def handler(request):
            if request.method == "GET":
                return httpx.Response(200, json={"node": stored})
            body = json.loads(request.content) if request.content else {}
            writes.append((request.url.path, body))
            if request.url.path.endswith(NODE):
                stored.update(body)
            return httpx.Response(200, json={"status": "ok"})

        client, _, _ = _real_governed_client(tmp_path, handler)
        async with client._client:
            await client.update_node(NODE, NodeUpdateRequest(name="Renamed"))
            await client.complete_node(NODE)
            await client.uncomplete_node(NODE)
            assert await client.move_node(NODE, PARENT, "bottom")
            assert len(stored["note"]) == LIMIT + 1
            assert all("note" not in body for _, body in writes)
            await client.update_node(NODE, NodeUpdateRequest(note="Smaller result"))
            assert stored["note"] == "Smaller result"
            assert len(writes) == 5
    asyncio.run(run())
