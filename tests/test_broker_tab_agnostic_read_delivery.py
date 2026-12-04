"""Exercise bounded config-read delivery through the real broker wire interface.

These are isolated sockets, not production browser acceptance. The historical
View trace IDs identify the two failure shapes being replayed, not recovered
historical broker request IDs or selected endpoints.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from workflowy_mcp import broker as brk


class Socket:
    """A live duplex socket with explicit inbound frames and recorded sends."""

    def __init__(self):
        self.sent = []
        self.inbox = asyncio.Queue()
        self.changed = asyncio.Event()
        self.on_send = None
        self.fail_requests = False

    def feed(self, frame):
        self.inbox.put_nowait(None if frame is None else json.dumps(frame))

    async def send(self, raw):
        frame = json.loads(raw)
        if self.fail_requests and frame.get("target_endpoint_id"):
            raise RuntimeError("Isolated browser send failed")
        self.sent.append(frame)
        self.changed.set()
        if self.on_send:
            self.on_send(self, frame)

    async def close(self):
        self.feed(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        raw = await self.inbox.get()
        if raw is None:
            raise StopAsyncIteration
        return raw

    async def wait_for(self, predicate):
        async def wait():
            while True:
                self.changed.clear()
                for frame in self.sent:
                    if predicate(frame):
                        return frame
                await self.changed.wait()
        return await asyncio.wait_for(wait(), 2)


def ghost(frame):
    return {
        "success": False,
        "code": "unknown_endpoint",
        "request_id": frame["request_id"],
        "target_endpoint_id": frame["target_endpoint_id"],
        "error": (
            "Service worker has no live tab for target_endpoint_id; "
            "tab should re-register."
        ),
    }


def success(frame):
    return {
        "action": frame["action"] + "_result",
        "success": True,
        "request_id": frame["request_id"],
        "expand_groups": [{"id": "configured", "prefixes": ["kept"]}],
        "f8_global_never_expand_tags": ["private"],
    }


def exchange(request, respond, *, default=None, endpoints=None, separate=False,
             fail_first_send=False):
    """Run one actual MCP request, then capture state before socket teardown."""
    async def run():
        broker = brk.Broker("isolated-token")
        browsers = [Socket(), Socket()] if separate else [Socket()]
        tasks = []
        mcp = Socket()
        try:
            for index, browser in enumerate(browsers):
                browser.feed({
                    "action": "hello", "role": "browser",
                    "connection_id": f"browser-{index}", "token": "isolated-token",
                })
                tasks.append(asyncio.create_task(brk._handle_connection(broker, browser)))
                await browser.wait_for(lambda f: f.get("type") == "hello_ack")
            rows = endpoints if endpoints is not None else [
                ("a-ghost", "ghost", "https://status.workflowy.com/"),
                ("b-live", "live", "https://workflowy.com/"),
            ]
            for index, (eid, alias, url) in enumerate(rows):
                browser = browsers[min(index, len(browsers) - 1)]
                broker.register_endpoint(browser, eid, alias, alias, url, eid)
            if default:
                assert broker.set_default_endpoint(default)[0] == "set"
            if fail_first_send:
                browsers[0].fail_requests = True
            for browser in browsers:
                browser.on_send = lambda ws, frame: (
                    respond(ws, frame, browsers)
                    if frame.get("action") == request["action"]
                    and frame.get("target_endpoint_id") else None
                )
            mcp.feed({
                "action": "hello", "role": "mcp", "client_id": "test-mcp",
                "token": "isolated-token",
            })
            mcp.feed(request)
            tasks.append(asyncio.create_task(brk._handle_connection(broker, mcp)))
            reply = await mcp.wait_for(
                lambda f: f.get("request_id") == request["request_id"]
            )
            snapshot = {
                "reply": reply, "default": broker.default_endpoint_id,
                "pending": dict(broker.pending),
                "read_deliveries": dict(getattr(broker, "_read_deliveries", {})),
            }
            return browsers, mcp, broker, snapshot
        finally:
            for socket in [*browsers, mcp]:
                socket.feed(None)
            await asyncio.gather(*tasks)
    return asyncio.run(run())


def miss_then_answer(ws, frame, _browsers):
    ws.feed(ghost(frame) if frame["target_endpoint_id"] == "a-ghost" else success(frame))


@pytest.mark.parametrize("historical_trace", [
    "2297486afcf34b9294a6ae979b13e7e9",
    "aeaa1c834b274e1387cef2332d3981c6",
])
def test_historical_map_miss_shape_then_live_read(historical_trace, monkeypatch):
    logs = []
    monkeypatch.setattr(brk, "_log", logs.append)
    request = {
        "action": "get_slice_group_config", "request_id": "isolated-" + historical_trace,
        "tab_optional": True,
    }
    browsers, mcp, _broker, snapshot = exchange(request, miss_then_answer)
    assert snapshot["reply"] == {**success(request), "request_id": request["request_id"]}
    forwarded = [f for f in browsers[0].sent if f.get("action") == request["action"]]
    assert [f["target_endpoint_id"] for f in forwarded] == ["a-ghost", "b-live"]
    assert len({f["request_id"] for f in forwarded}) == 2
    assert request["request_id"] not in {f["request_id"] for f in forwarded}
    assert len([f for f in mcp.sent if f.get("request_id") == request["request_id"]]) == 1
    assert not snapshot["pending"] and not snapshot["read_deliveries"]
    assert any(request["request_id"] in line and "a-ghost" in line for line in logs)
    assert any(request["request_id"] in line and "b-live" in line for line in logs)


@pytest.mark.parametrize("action", ["get_extension_settings", "get_slice_group_config"])
def test_only_known_config_reads_advance(action):
    request = {"action": action, "request_id": "read", "tab_optional": True}
    _, _, _, snapshot = exchange(request, miss_then_answer)
    assert snapshot["reply"]["success"] is True


@pytest.mark.parametrize("target", [
    {"target_tab": "ghost"}, {"target_endpoint_id": "a-ghost"},
    {"target_alias": "ghost"}, {"tab_optional": False},
])
def test_explicit_targets_and_tab_specific_reads_never_advance(target):
    request = {
        "action": "get_slice_group_config", "request_id": "fixed",
        "tab_optional": True, **target,
    }
    browsers, _, _, snapshot = exchange(request, miss_then_answer, default="a-ghost")
    assert snapshot["reply"]["code"] == "unknown_endpoint"
    forwarded = [f for f in browsers[0].sent if f.get("action") == request["action"]]
    assert len(forwarded) == 1
    assert forwarded[0]["request_id"] == request["request_id"]
    assert snapshot["default"] == "a-ghost"


@pytest.mark.parametrize("action", ["set_slice_groups", "extract_dom", "future_action"])
def test_tab_optional_flag_cannot_replay_a_write_or_unknown_action(action):
    request = {"action": action, "request_id": "not-a-read", "tab_optional": True}
    browsers, _, _, snapshot = exchange(request, miss_then_answer)
    assert snapshot["reply"]["code"] == "unknown_endpoint"
    assert len([f for f in browsers[0].sent if f.get("action") == action]) == 1


def test_default_is_first_and_is_not_reassigned_after_its_map_miss():
    request = {"action": "get_slice_group_config", "request_id": "default", "tab_optional": True}
    browsers, _, _, snapshot = exchange(
        request, lambda ws, f, _: ws.feed(
            ghost(f) if f["target_endpoint_id"] == "z-default" else success(f)
        ), default="z-default", endpoints=[
            ("a-live", "live", "https://workflowy.com/"),
            ("z-default", "preferred", "https://workflowy.com/"),
        ],
    )
    assert snapshot["reply"]["success"] is True
    assert snapshot["default"] == "z-default"
    assert [f["target_endpoint_id"] for f in browsers[0].sent
            if f.get("action") == request["action"]] == ["z-default", "a-live"]


def test_ordinary_durable_read_error_is_not_retried():
    request = {"action": "get_slice_group_config", "request_id": "durable-error", "tab_optional": True}
    browsers, _, _, snapshot = exchange(
        request, lambda ws, f, _: ws.feed({
            "request_id": f["request_id"], "success": False,
            "error": "Durable storage read failed",
        }),
    )
    assert snapshot["reply"]["error"] == "Durable storage read failed"
    assert len([f for f in browsers[0].sent if f.get("action") == request["action"]]) == 1


def test_all_candidates_miss_once_and_final_failure_keeps_logical_correlation():
    request = {"action": "get_slice_group_config", "request_id": "exhausted", "tab_optional": True}
    browsers, _, _, snapshot = exchange(request, lambda ws, f, _: ws.feed(ghost(f)))
    forwarded = [f for f in browsers[0].sent if f.get("action") == request["action"]]
    assert [f["target_endpoint_id"] for f in forwarded] == ["a-ghost", "b-live"]
    assert snapshot["reply"]["code"] == "unknown_endpoint"
    assert snapshot["reply"]["request_id"] == "exhausted"
    assert not snapshot["pending"] and not snapshot["read_deliveries"]


def test_zero_live_endpoints_preserves_existing_error_without_synthetic_settings():
    request = {"action": "get_slice_group_config", "request_id": "zero", "tab_optional": True}
    _, _, _, snapshot = exchange(request, miss_then_answer, endpoints=[])
    assert snapshot["reply"]["code"] == "no_browser_connected"
    assert "expand_groups" not in snapshot["reply"]


def test_zero_proven_workspaces_does_not_install_an_admission_heuristic():
    request = {"action": "get_slice_group_config", "request_id": "strays", "tab_optional": True}
    _, _, _, snapshot = exchange(request, miss_then_answer, endpoints=[
        ("a-ghost", "status", "https://status.workflowy.com/"),
        ("b-live", "blog", "https://blog.workflowy.com/"),
    ])
    assert snapshot["reply"]["success"] is True


def test_failed_socket_send_can_advance_a_read_but_not_a_write():
    for action, expected in [("get_slice_group_config", True), ("set_slice_groups", False)]:
        request = {"action": action, "request_id": action, "tab_optional": True}
        browsers, _, _, snapshot = exchange(
            request, lambda ws, f, _: ws.feed(success(f)),
            separate=True, fail_first_send=True,
        )
        assert snapshot["reply"]["success"] is expected
        assert bool([f for f in browsers[1].sent if f.get("action") == action]) is expected


def test_old_attempt_and_foreign_socket_cannot_consume_current_attempt(monkeypatch):
    saved = []
    logs = []
    monkeypatch.setattr(brk, "_log", logs.append)
    def respond(ws, frame, browsers):
        if frame["target_endpoint_id"] == "a-ghost":
            saved.append(frame)
            ws.feed(ghost(frame))
        else:
            browsers[0].feed(success(saved[0]))  # Late answer from retired attempt.
            browsers[0].feed({
                **success(frame), "expand_groups": [{"id": "wrong-sender"}],
            })
            ws.feed({**ghost(frame), "target_endpoint_id": "a-ghost"})
            ws.feed(success(frame))
    request = {"action": "get_slice_group_config", "request_id": "correlated", "tab_optional": True}
    _, mcp, _, snapshot = exchange(request, respond, separate=True)
    assert snapshot["reply"]["success"] is True
    assert snapshot["reply"]["expand_groups"] == [{"id": "configured", "prefixes": ["kept"]}]
    assert len([f for f in mcp.sent if f.get("request_id") == "correlated"]) == 1
    assert sum("Ignoring" in line for line in logs) >= 3


def test_origin_departure_discards_delivery_and_late_reply_is_not_new_work(monkeypatch):
    logs = []
    monkeypatch.setattr(brk, "_log", logs.append)
    async def run():
        broker = brk.Broker("isolated-token")
        browser, mcp = Socket(), Socket()
        tasks = []
        try:
            browser.feed({
                "action": "hello", "role": "browser", "connection_id": "origin-test",
                "token": "isolated-token",
            })
            tasks.append(asyncio.create_task(brk._handle_connection(broker, browser)))
            await browser.wait_for(lambda f: f.get("type") == "hello_ack")
            broker.register_endpoint(browser, "live", None, None, None, "physical")
            mcp.feed({
                "action": "hello", "role": "mcp", "client_id": "origin",
                "token": "isolated-token",
            })
            mcp.feed({
                "action": "get_slice_group_config", "request_id": "departing",
                "tab_optional": True,
            })
            tasks.append(asyncio.create_task(brk._handle_connection(broker, mcp)))
            forwarded = await browser.wait_for(
                lambda f: f.get("action") == "get_slice_group_config"
            )
            assert "departing" in broker.pending
            assert "departing" in broker._read_deliveries
            mcp.feed(None)
            await tasks[-1]
            assert not broker.pending and not broker._read_deliveries
            assert not broker._pending_deadline
            browser.feed(success(forwarded))
            browser.feed({"action": "ping"})
            await browser.wait_for(lambda f: f.get("action") == "pong")
            assert any("Ignoring retired" in line for line in logs)
            assert not [f for f in mcp.sent if f.get("request_id") == "departing"]
            # Existing expiry removes retained attempt IDs without a new timer.
            for wire_id, (logical_id, _deadline) in list(broker._read_attempts.items()):
                broker._read_attempts[wire_id] = (logical_id, 0)
            broker.sweep_pending()
            assert not broker._read_attempts
        finally:
            browser.feed(None)
            mcp.feed(None)
            await asyncio.gather(*tasks)
    asyncio.run(run())


def test_no_reply_or_existing_pending_expiry_does_not_replay(monkeypatch):
    async def run():
        broker = brk.Broker("isolated-token")
        browser, mcp = Socket(), Socket()
        tasks = []
        try:
            browser.feed({
                "action": "hello", "role": "browser", "connection_id": "silent-test",
                "token": "isolated-token",
            })
            tasks.append(asyncio.create_task(brk._handle_connection(broker, browser)))
            await browser.wait_for(lambda f: f.get("type") == "hello_ack")
            for eid in ("first", "second"):
                broker.register_endpoint(browser, eid, None, None, None, eid)
            mcp.feed({
                "action": "hello", "role": "mcp", "client_id": "silent",
                "token": "isolated-token",
            })
            mcp.feed({
                "action": "get_slice_group_config", "request_id": "silent-read",
                "tab_optional": True,
            })
            tasks.append(asyncio.create_task(brk._handle_connection(broker, mcp)))
            await browser.wait_for(lambda f: f.get("action") == "get_slice_group_config")
            broker._pending_deadline["silent-read"] = 0
            mcp.feed({"action": "broker_status", "request_id": "after-expiry"})
            await mcp.wait_for(lambda f: f.get("request_id") == "after-expiry")
            assert not broker._read_deliveries and not broker.pending
            assert len([f for f in browser.sent
                        if f.get("action") == "get_slice_group_config"]) == 1
            assert not [f for f in mcp.sent if f.get("request_id") == "silent-read"]
        finally:
            browser.feed(None)
            mcp.feed(None)
            await asyncio.gather(*tasks)
    asyncio.run(run())


def test_concurrent_origins_keep_exact_correlation_after_advancement():
    async def run():
        broker = brk.Broker("isolated-token")
        browser = Socket()
        mcps = [Socket(), Socket()]
        tasks, waiting = [], []
        def respond(ws, frame):
            if frame.get("action") != "get_slice_group_config":
                return
            if frame["target_endpoint_id"] == "a-ghost":
                ws.feed(ghost(frame))
            else:
                waiting.append(frame)
                if len(waiting) == 2:
                    for held in reversed(waiting):
                        ws.feed({**success(held), "case": held["case"]})
        try:
            browser.feed({
                "action": "hello", "role": "browser", "connection_id": "concurrent",
                "token": "isolated-token",
            })
            tasks.append(asyncio.create_task(brk._handle_connection(broker, browser)))
            await browser.wait_for(lambda f: f.get("type") == "hello_ack")
            for eid in ("a-ghost", "b-live"):
                broker.register_endpoint(browser, eid, None, None, None, eid)
            browser.on_send = respond
            for index, mcp in enumerate(mcps):
                mcp.feed({
                    "action": "hello", "role": "mcp", "client_id": f"origin-{index}",
                    "token": "isolated-token",
                })
                mcp.feed({
                    "action": "get_slice_group_config", "request_id": f"logical-{index}",
                    "case": index, "tab_optional": True,
                })
                tasks.append(asyncio.create_task(brk._handle_connection(broker, mcp)))
            for index, mcp in enumerate(mcps):
                reply = await mcp.wait_for(
                    lambda f, i=index: f.get("request_id") == f"logical-{i}"
                )
                assert reply["case"] == index
                assert not [f for f in mcp.sent
                            if f.get("request_id") == f"logical-{1 - index}"]
            assert not broker.pending and not broker._read_deliveries
        finally:
            for socket in [browser, *mcps]:
                socket.feed(None)
            await asyncio.gather(*tasks)
    asyncio.run(run())


def test_real_duplicate_marker_still_requests_regeneration():
    async def run():
        broker = brk.Broker("isolated-token")
        browser = Socket()
        browser.feed({
            "action": "hello", "role": "browser", "connection_id": "duplicate-test",
            "token": "isolated-token",
        })
        task = asyncio.create_task(brk._handle_connection(broker, browser))
        try:
            await browser.wait_for(lambda f: f.get("type") == "hello_ack")
            broker.register_endpoint(browser, "cloned", None, None, None, "physical-1")
            browser.feed({
                "action": "endpoint_register", "endpoint_id": "cloned",
                "tab_marker": "physical-2",
            })
            collision = await browser.wait_for(lambda f: f.get("type") == "endpoint_collision")
            assert collision["endpoint_id"] == "cloned"
            browser.feed({
                "action": "endpoint_register", "endpoint_id": "regenerated",
                "tab_marker": "physical-2",
            })
            await browser.wait_for(lambda f: f.get("type") == "default_endpoint_changed")
            browser.feed(None)
            await task
            assert len([f for f in browser.sent if f.get("type") == "endpoint_collision"]) == 1
        finally:
            browser.feed(None)
            await task
    asyncio.run(run())
