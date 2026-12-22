"""P4 receipts on real FastMCP dispatch, private stores and counted effects."""
from __future__ import annotations

import asyncio
import json
import os
import threading
from pathlib import Path
from uuid import uuid4

import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import ToolResult
from mcp_types import TextContent

from workflowy_mcp import daemon_lifecycle as lifecycle, invocations as inv

WAIT = 15


def key():
    return "nxi1-" + str(uuid4())


def args(verb, params=None, *, invocation=None, intent="invoke", string=False):
    values = {**(params or {}), "_nexus": {"protocol": 1, "invocation_id": invocation, "intent": intent}}
    return {"verb": verb, "params": json.dumps(values) if string else values}


def wire(result):
    return inv._wire(result).model_dump(mode="json", by_alias=True, exclude_none=True)


def without_receipt(result):
    value = wire(result)
    value.get("_meta", {}).pop(inv.INVOCATION_META_KEY, None)
    if not value.get("_meta"):
        value.pop("_meta", None)
    return value


@pytest.fixture(autouse=True)
def isolated_lifecycle(monkeypatch):
    lifecycle.set_active_lifecycle(None)
    # Executable sensitivity witnesses: these deliberately break one locked
    # rule at a time, without editing production code or using git stash.
    fault = os.environ.get("D4_TEST_MUTATION")
    if fault == "no_receipt":
        async def forget(*args):
            pass
        monkeypatch.setattr(inv.InvocationStore, "retain", forget)
    elif fault == "constant_fingerprint":
        monkeypatch.setattr(inv, "invocation_fingerprint", lambda *args: "one fingerprint")
    elif fault == "recover_executes":
        original = inv._strip
        def invoke_instead(arguments):
            stripped, carrier = original(arguments)
            return stripped, {**carrier, "intent": "invoke"} if carrier else None
        monkeypatch.setattr(inv, "_strip", invoke_instead)
    elif fault == "join_returns_unknown":
        async def dont_join(self, invocation, fingerprint):
            return inv._unknown(invocation.invocation_id)
        monkeypatch.setattr(inv.InvocationLookupMiddleware, "_existing", dont_join)
    yield
    lifecycle.set_active_lifecycle(None)


def controller():
    ctl = lifecycle.DaemonLifecycle()
    ctl.start()
    lifecycle.set_active_lifecycle(ctl)
    return ctl


def app_for(store, *, lookup=None, trailing=()):
    lookup = lookup or inv.InvocationLookupMiddleware(store, read_safe=lambda family, arguments: arguments.get("verb") == "read")
    app = FastMCP("receipts", middleware=[lookup, lifecycle.DaemonLifecycleMiddleware(),
                                         inv.InvocationRetentionMiddleware(), *trailing])
    effects = {"nodes": [], "note": "", "calls": []}

    @app.tool(name="anchor")
    async def anchor(verb: str, params: dict | str | None = None) -> dict:
        params = json.loads(params) if isinstance(params, str) else params or {}
        assert "_nexus" not in params
        effects["calls"].append((verb, params))
        if verb == "point.capture":
            effects["nodes"].append(params["name"])
            return {"success": True, "handle": f"node-{len(effects['nodes'])}", "ledger": [{"name": params["name"]}]}
        if verb == "append_note":
            effects["note"] += params["text"]
            return {"success": True, "note": effects["note"]}
        if verb == "error":
            raise RuntimeError("verb failure retained")
        if verb == "partial":
            return {"success": False, "ledger": [{"created": "keep"}], "error": "partial failure"}
        return {"success": True, "count": len(effects["calls"]), "params": params}
    return app, effects, lookup


@pytest.mark.parametrize("verb,semantic", [("point.capture", {"name": "one node"}), ("append_note", {"text": "once"})])
def test_lost_reply_reopened_store_returns_original_receipt_once(tmp_path, monkeypatch, verb, semantic):
    async def run():
        ctl = controller()
        first_store = inv.InvocationStore(tmp_path, "account", "old")
        app, effects, _ = app_for(first_store)
        invocation = key()
        original = await app.call_tool("anchor", args(verb, semantic, invocation=invocation))
        # The completed reply is deliberately discarded by the caller. Reopen
        # storage and middleware as a successor; do not reuse a memory receipt.
        ctl._set_phase("draining")
        await ctl.join_work()
        lifecycle.set_active_lifecycle(None)
        controller()
        successor, successor_effects, _ = app_for(inv.InvocationStore(tmp_path, "account", "new"))
        def no_scan(*a, **kw):
            raise AssertionError("receipt lookup must not scan or preload")
        monkeypatch.setattr(Path, "iterdir", no_scan)
        monkeypatch.setattr(Path, "glob", no_scan)
        monkeypatch.setattr(Path, "rglob", no_scan)
        receipt = await successor.call_tool("anchor", args(verb, semantic, invocation=invocation, intent="recover", string=True))
        assert without_receipt(receipt) == without_receipt(original)
        assert receipt.meta[inv.INVOCATION_META_KEY] == {
            "protocol": 1, "invocation_id": invocation, "state": "completed", "replayed": True, "retained": True}
        assert len(effects["calls"]) == 1 and successor_effects["calls"] == []
        assert effects["nodes"] == (["one node"] if verb == "point.capture" else [])
        assert effects["note"] == ("once" if verb == "append_note" else "")
        record = json.loads(first_store.path(invocation).read_text())
        assert record["instance_id"] == "old" and record["result"] == wire(original)
        assert "session_id" not in record and "jsonrpc" not in record
    asyncio.run(run())


def test_live_duplicate_joins_without_admission_even_during_drain_and_waiter_loss(tmp_path):
    async def run():
        ctl = controller()
        started, release = asyncio.Event(), asyncio.Event()
        store = inv.InvocationStore(tmp_path, "account", "old")
        lookup = inv.InvocationLookupMiddleware(store, read_safe=lambda *a: False)
        app = FastMCP("join", middleware=[lookup, lifecycle.DaemonLifecycleMiddleware(), inv.InvocationRetentionMiddleware()])
        calls = []
        @app.tool
        async def anchor(verb: str, params: dict) -> dict:
            calls.append(params)
            started.set()
            await release.wait()
            return {"handle": "created-once"}
        invocation = key()
        original = asyncio.create_task(app.call_tool("anchor", args("point.capture", {"name": "once"}, invocation=invocation)))
        await asyncio.wait_for(started.wait(), WAIT)
        original.cancel()  # Lost original reply must not cancel accepted work.
        with pytest.raises(asyncio.CancelledError):
            await original
        ctl._set_phase("draining")
        joined = asyncio.create_task(app.call_tool("anchor", args("point.capture", {"name": "once"}, invocation=invocation, intent="recover")))
        for _ in range(10):
            await asyncio.sleep(0)
        assert not joined.done() and len(ctl._tokens) == 1 and len(calls) == 1
        # Losing a second joiner's waiter must not cancel their shared future.
        other = asyncio.create_task(app.call_tool("anchor", args("point.capture", {"name": "once"}, invocation=invocation)))
        await asyncio.sleep(0)
        other.cancel()
        with pytest.raises(asyncio.CancelledError):
            await other
        release.set()
        result = await asyncio.wait_for(joined, WAIT)
        assert result.structured_content == {"handle": "created-once"}
        assert result.meta[inv.INVOCATION_META_KEY]["replayed"] is True
        await ctl.join_work()
        assert store.path(invocation).exists() and len(calls) == 1
    asyncio.run(run())


def test_conflict_missing_recover_and_refused_key_free(tmp_path):
    async def run():
        ctl = controller()
        app, effects, lookup = app_for(inv.InvocationStore(tmp_path, "account", "one"))
        invocation, missing, refused = key(), key(), key()
        original = await app.call_tool("anchor", args("point.capture", {"name": "one"}, invocation=invocation))
        conflict = await app.call_tool("anchor", args("point.capture", {"name": "other"}, invocation=invocation))
        assert conflict.is_error and conflict.structured_content["error"] == {
            "code": "invocation_key_conflict", "message": conflict.structured_content["error"]["message"],
            "retryable": False, "outcome": "not_sent", "invocation_id": invocation}
        ctl._set_phase("draining")
        recovered = await app.call_tool("anchor", args("point.capture", {"name": "one"}, invocation=invocation, intent="recover"))
        assert without_receipt(recovered) == without_receipt(original)
        unknown = await app.call_tool("anchor", args("point.capture", {"name": "missing"}, invocation=missing, intent="recover"))
        assert unknown.is_error and unknown.structured_content["error"]["code"] == "upstream_outcome_unknown"
        assert unknown.structured_content["error"]["reason"] == "not_found"
        assert unknown.structured_content["error"]["recovery"] == "read_back_before_retry"
        refusal = await app.call_tool("anchor", args("point.capture", {"name": "later"}, invocation=refused))
        assert refusal.is_error and refusal.structured_content["error"]["invocation_id"] == refused
        assert refusal.structured_content["error"]["outcome"] == "not_sent"
        assert json.loads(refusal.content[0].text) == refusal.structured_content
        assert refused not in lookup._invocations and not lookup.store.path(refused).exists()
        ctl._set_phase("running")
        await app.call_tool("anchor", args("point.capture", {"name": "later"}, invocation=refused))
        assert effects["nodes"] == ["one", "later"]
    asyncio.run(run())


def test_concurrent_first_arrivals_and_identical_arguments_different_keys(tmp_path):
    async def run():
        controller()
        app, effects, _ = app_for(inv.InvocationStore(tmp_path, "account", "one"))
        invocation = key()
        results = await asyncio.gather(*(app.call_tool("anchor", args("point.capture", {"name": "same"}, invocation=invocation)) for _ in range(20)))
        assert effects["nodes"] == ["same"]
        assert sum(not result.meta[inv.INVOCATION_META_KEY]["replayed"] for result in results) == 1
        await asyncio.gather(*(app.call_tool("anchor", args("point.capture", {"name": "same"}, invocation=key())) for _ in range(3)))
        assert effects["nodes"] == ["same"] * 4
    asyncio.run(run())


def test_recover_miss_while_running_has_zero_effect(tmp_path):
    async def run():
        controller()
        app, effects, lookup = app_for(inv.InvocationStore(tmp_path, "account", "one"))
        invocation = key()
        result = await app.call_tool("anchor", args("point.capture", {"name": "must not exist"}, invocation=invocation, intent="recover"))
        assert effects["nodes"] == [] and effects["calls"] == []
        assert result.structured_content["error"]["code"] == "upstream_outcome_unknown"
        assert invocation not in lookup._invocations and not lookup.store.path(invocation).exists()
    asyncio.run(run())


def test_read_safe_reexecutes_including_recover_without_storage(tmp_path):
    async def run():
        ctl = controller()
        app, effects, lookup = app_for(inv.InvocationStore(tmp_path, "account", "one"))
        invocation = key()
        for intent in ("invoke", "invoke", "recover"):
            result = await app.call_tool("anchor", args("read", invocation=invocation, intent=intent))
            assert not result.meta or inv.INVOCATION_META_KEY not in result.meta
        assert len(effects["calls"]) == 3 and not lookup.store.directory.exists() and not lookup._invocations
        ctl._set_phase("draining")
        refused = await app.call_tool("anchor", args("read", invocation=invocation))
        assert refused.structured_content["error"]["invocation_id"] == invocation
        assert refused.structured_content["error"]["outcome"] == "not_sent"
        assert len(effects["calls"]) == 3
    asyncio.run(run())


def test_registry_effects_not_family_names_decide_retention():
    from workflowy_mcp import server
    from workflowy_mcp.beacon_text import BeaconFindingsTextMiddleware
    from fastmcp.server.middleware.dereference import DereferenceRefsMiddleware
    assert [type(item) for item in server.mcp.middleware] == [
        inv.InvocationLookupMiddleware, lifecycle.DaemonLifecycleMiddleware,
        inv.InvocationRetentionMiddleware, BeaconFindingsTextMiddleware, DereferenceRefsMiddleware]
    assert inv.is_read_safe("node", {"verb": "read"})
    assert inv.is_read_safe("anchor", {"verb": "dock.peek"})
    assert inv.is_read_safe("system", {"verb": "job.status"})
    assert inv.is_read_safe("glimpse", {})
    assert inv.is_read_safe("lightning_rod", {"verb": "render_nodes"})
    assert inv.is_read_safe("beacon", {"verb": "describe"})
    for family, verb in (("node", "append_note"), ("anchor", "point.capture"), ("beacon", "map.refresh"),
                         ("system", "cache.refresh"), ("node", "made_up"), ("node", None), ("node", 3)):
        assert not inv.is_read_safe(family, {"verb": verb})


def test_string_object_carriers_and_zero_argument_shape(tmp_path):
    async def run():
        controller()
        store = inv.InvocationStore(tmp_path, "account", "one")
        lookup = inv.InvocationLookupMiddleware(store, read_safe=lambda *a: False)
        app = FastMCP("shapes", middleware=[lookup, lifecycle.DaemonLifecycleMiddleware(), inv.InvocationRetentionMiddleware()])
        seen = []
        @app.tool
        async def glimpse(verb: str | None = None, params: dict | str | None = None):
            seen.append((verb, params))
            return {"shape": params}
        for string in (False, True):
            invocation = key()
            carrier_only = args(None, invocation=invocation, string=string)
            carrier_only.pop("verb")
            result = await app.call_tool("glimpse", carrier_only)
            assert result.structured_content == {"shape": None}
        invocation = key()
        semantic = {"array": [3, 2, 1], "null": None, "text": "☃", "nested": {"_nexus": "semantic, not carrier"}}
        await app.call_tool("glimpse", args("run", semantic, invocation=invocation, string=True))
        replay = await app.call_tool("glimpse", args("run", semantic, invocation=invocation, string=False))
        assert replay.meta[inv.INVOCATION_META_KEY]["replayed"]
        assert seen[:2] == [(None, None)] * 2 and json.loads(seen[2][1]) == semantic and len(seen) == 3
    asyncio.run(run())


def test_receipt_off_loop_and_durable_before_work_release(tmp_path, monkeypatch):
    async def run():
        ctl = controller()
        entered, release = threading.Event(), threading.Event()
        original = inv.atomic_write_json_durable
        main_thread = threading.get_ident()
        def blocked(path, record):
            assert threading.get_ident() != main_thread
            entered.set()
            assert release.wait(WAIT)
            return original(path, record)
        monkeypatch.setattr(inv, "atomic_write_json_durable", blocked)
        app, effects, lookup = app_for(inv.InvocationStore(tmp_path, "account", "one"))
        invocation = key()
        call = asyncio.create_task(app.call_tool("anchor", args("point.capture", {"name": "one"}, invocation=invocation)))
        try:
            assert await asyncio.to_thread(entered.wait, WAIT)
            ctl._set_phase("draining")
            join = asyncio.create_task(ctl.join_work())
            await asyncio.sleep(0)
            assert not join.done() and not call.done() and len(ctl._tokens) == 1
            assert effects["nodes"] == ["one"] and not lookup.store.path(invocation).exists()
        finally:
            release.set()
        await asyncio.wait_for(call, WAIT)
        await asyncio.wait_for(join, WAIT)
        assert lookup.store.path(invocation).exists() and not ctl._tokens
    asyncio.run(run())


@pytest.mark.parametrize("verb", ["error", "partial"])
def test_errors_and_partial_ledgers_round_trip_exactly(tmp_path, verb):
    async def run():
        controller()
        store = inv.InvocationStore(tmp_path, "account", "one")
        app, effects, _ = app_for(store)
        async with Client(app, mode="legacy") as client:
            baseline = await client.call_tool_mcp("anchor", {"verb": verb, "params": {}})
            invocation = key()
            first = await client.call_tool_mcp("anchor", args(verb, invocation=invocation))
        reopened, successor_effects, _ = app_for(inv.InvocationStore(tmp_path, "account", "two"))
        async with Client(reopened, mode="legacy") as client:
            replay = await client.call_tool_mcp("anchor", args(verb, invocation=invocation, intent="recover"))
        assert first.content == baseline.content == replay.content
        assert first.is_error == baseline.is_error == replay.is_error
        assert first.structured_content == baseline.structured_content == replay.structured_content
        assert len(effects["calls"]) == 2 and not successor_effects["calls"]
    asyncio.run(run())


def test_failed_receipt_first_reply_survives_later_recovery_never_executes(tmp_path, monkeypatch):
    async def run():
        controller()
        app, effects, lookup = app_for(inv.InvocationStore(tmp_path, "account", "one"))
        async def fail(*a):
            raise OSError("disk full")
        monkeypatch.setattr(lookup.store, "retain", fail)
        invocation = key()
        first = await app.call_tool("anchor", args("point.capture", {"name": "once"}, invocation=invocation))
        assert first.structured_content["handle"] == "node-1"
        assert first.meta[inv.INVOCATION_META_KEY]["retained"] is False
        for intent in ("invoke", "recover"):
            unknown = await app.call_tool("anchor", args("point.capture", {"name": "once"}, invocation=invocation, intent=intent))
            assert unknown.is_error and unknown.structured_content["error"]["outcome"] == "unknown"
        assert effects["nodes"] == ["once"]
        successor, successor_effects, _ = app_for(inv.InvocationStore(tmp_path, "account", "two"))
        result = await successor.call_tool("anchor", args("point.capture", {"name": "once"}, invocation=invocation, intent="recover"))
        assert result.structured_content["error"]["reason"] == "not_found" and not successor_effects["calls"]
    asyncio.run(run())


@pytest.mark.parametrize("tombstone", [False, True])
def test_corrupt_and_expired_receipts_are_unknown_not_execution(tmp_path, tombstone):
    async def run():
        controller()
        store = inv.InvocationStore(tmp_path, "account", "one")
        app, effects, _ = app_for(store)
        invocation = key()
        arguments = args("point.capture", {"name": "once"}, invocation=invocation)
        stripped, _ = inv._strip(arguments)
        path = store.path(invocation)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"protocol": 1, "invocation_id": invocation,
                                   "fingerprint": inv.invocation_fingerprint("anchor", stripped),
                                   "classification": "receipt_expired"}) if tombstone else "{broken", encoding="utf-8")
        for intent in ("invoke", "recover"):
            arguments["params"]["_nexus"]["intent"] = intent
            result = await app.call_tool("anchor", arguments)
            assert result.structured_content["error"]["code"] == "upstream_outcome_unknown"
            if tombstone:
                assert result.structured_content["error"]["reason"] == "receipt_expired"
        assert not effects["calls"]
    asyncio.run(run())


def test_capability_and_unkeyed_compatibility(tmp_path):
    async def run():
        controller()
        app, effects, _ = app_for(inv.InvocationStore(tmp_path, "account", "one"))
        async with Client(app, mode="legacy") as client:
            assert client.initialize_result.meta[inv.INVOCATION_META_KEY] == {"protocol": 1}
            for _ in range(2):
                result = await client.call_tool_mcp("anchor", {"verb": "point.capture", "params": {"name": "intentional duplicate"}})
                assert not result.meta or inv.INVOCATION_META_KEY not in result.meta
        assert len(effects["nodes"]) == 2
        old = FastMCP("pre-P4")
        @old.tool(name="node")
        async def node(verb: str, params: dict):
            from workflowy_mcp import server
            from workflowy_mcp.mcp_api_registry import dispatch_operation
            # Real closed verb validation refuses the new carrier before its
            # (stubbed) handler, just as a rollback daemon does.
            return await dispatch_operation(server.NODE_REGISTRY, verb, params)
        async with Client(old, mode="legacy") as client:
            assert not client.initialize_result.meta or inv.INVOCATION_META_KEY not in client.initialize_result.meta
            result = await client.call_tool_mcp("node", args("append_note", {"node_handle": "n", "text": "x"}, invocation=key()))
            assert result.structured_content["error"]["code"] == "forbidden_parameter"
    asyncio.run(run())


def test_nested_unkeyed_dispatch_cannot_overwrite_parent_receipt(tmp_path):
    async def run():
        controller()
        store = inv.InvocationStore(tmp_path, "account", "one")
        app, effects, _ = app_for(store)
        @app.tool
        async def outer(verb: str, params: dict | None = None):
            await app.call_tool("anchor", {"verb": "point.capture", "params": {"name": "child"}})
            return {"outer": True}
        invocation = key()
        first = await app.call_tool("outer", args("run", invocation=invocation))
        replay = await app.call_tool("outer", args("run", invocation=invocation, intent="recover"))
        assert first.structured_content == replay.structured_content == {"outer": True}
        assert effects["nodes"] == ["child"]
    asyncio.run(run())


def test_receipt_includes_innermost_text_and_metadata(tmp_path):
    class FinalText(Middleware):
        async def on_call_tool(self, context, call_next):
            result = await call_next(context)
            return result.model_copy(update={"content": [TextContent(type="text", text="final presentation")], "meta": {"other": 42}})
    async def run():
        controller()
        store = inv.InvocationStore(tmp_path, "account", "one")
        app, _, _ = app_for(store, trailing=(FinalText(),))
        invocation = key()
        first = await app.call_tool("anchor", args("partial", invocation=invocation))
        record = await store.lookup(invocation)
        assert record["result"] == wire(first)
        assert record["result"]["content"][0]["text"] == "final presentation"
        assert first.meta["other"] == 42
    asyncio.run(run())
