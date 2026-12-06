"""Actual broker adapters, exact primary ownership and isolated held-producer reads."""
from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest

from workflowy_mcp.broker import Broker, _handle_connection, _refresh_activity_http
from workflowy_mcp.broker_protocol import REFRESH_ACTIVITY_ACTION, REFRESH_ACTIVITY_PATH
from test_refresh_activity import Clock, sample


class Socket:
    state = SimpleNamespace(name="OPEN")


def test_registry_collision_promotion_late_teardown_and_pure_read():
    broker, a, b = Broker("fixture-token"), Socket(), Socket()
    clock = Clock()
    broker.refresh_activity.wall, broker.refresh_activity.mono = lambda: clock.wall, lambda: clock.mono
    assert broker.register_mcp(a, "same", "producer-a") == "same"
    owner_a = broker._refresh_activity_owner()
    assert broker.refresh_activity.accept(owner_a, "producer-a", sample(clock))
    assert broker.register_mcp(b, "same", "producer-b") == "same#2"
    assert broker.read_refresh_activity()["source"]["producerInstance"] == "producer-a"
    broker.unregister(a)
    assert broker.primary_mcp_id == "same#2"
    assert broker.read_refresh_activity()["availability"] == "unavailable"
    owner_b = broker._refresh_activity_owner()
    assert broker.refresh_activity.accept(owner_b, "producer-b",
                                         {**sample(clock), "producerInstance": "producer-b"})
    broker.unregister(a)
    assert broker.read_refresh_activity()["availability"] == "recent"
    # HTTP reads must not invoke the self-healing primary selector.
    broker.primary_mcp_ws = lambda: pytest.fail("A read attempted election")
    b.state = SimpleNamespace(name="CLOSED")
    assert broker.read_refresh_activity()["reason"] == "disconnected"
    broker.unregister(b)
    assert broker.read_refresh_activity()["reason"] == "no_producer"
    broker.register_mcp(Socket(), "old")
    assert broker.read_refresh_activity()["reason"] == "unsupported"
    assert Broker("fixture-token").read_refresh_activity()["availability"] == "unavailable"


def test_self_heal_retires_only_previous_witness_and_requires_new_sample():
    broker, a, b = Broker("fixture-token"), Socket(), Socket()
    clock = Clock()
    broker.register_mcp(a, "a", "producer-a")
    owner = broker._refresh_activity_owner()
    broker.refresh_activity.wall, broker.refresh_activity.mono = lambda: clock.wall, lambda: clock.mono
    assert broker.refresh_activity.accept(owner, "producer-a", sample(clock))
    broker.register_mcp(b, "b", "producer-b")
    del broker.mcp_clients["a"]  # Existing selector's missing-registration repair.
    assert broker.read_refresh_activity()["availability"] == "unavailable"
    assert broker.primary_mcp_id == "a"  # Pure read did not repair it.
    assert broker.primary_mcp_ws() is b
    assert broker.refresh_activity._owner is None


def test_http_hook_exact_path_authentication_and_no_cors():
    from websockets.datastructures import Headers
    broker = Broker("fixture-token")
    def request(path, auth=()):
        return SimpleNamespace(path=path, headers=Headers([("Authorization", value) for value in auth]))
    assert _refresh_activity_http(broker, None, request("/")) is None
    assert _refresh_activity_http(broker, None, request(REFRESH_ACTIVITY_PATH + "?x=1")) is None
    for auth in ((), ("Bearer wrong",), ("Bearer fixture-token", "Bearer fixture-token")):
        assert _refresh_activity_http(broker, None, request(REFRESH_ACTIVITY_PATH, auth)).status_code == 401
    response = _refresh_activity_http(broker, None, request(REFRESH_ACTIVITY_PATH, ("Bearer fixture-token",)))
    assert response.status_code == 200
    assert json.loads(response.body)["availability"] == "unavailable"
    assert response.headers["Cache-Control"] == "no-store"
    assert "Access-Control-Allow-Origin" not in response.headers


def _isolated_broker(pipe):
    os.environ["WORKFLOWY_FILE_LOGGING"] = "0"
    async def run():
        import websockets
        broker = Broker("fixture-token")
        async def handler(ws):
            await _handle_connection(broker, ws)
        async with websockets.serve(
            handler, "127.0.0.1", 0, ping_interval=None,
            process_request=lambda conn, req: _refresh_activity_http(broker, conn, req),
        ) as listener:
            pipe.send(listener.sockets[0].getsockname()[1])
            await asyncio.to_thread(pipe.recv)
    asyncio.run(run())


def _held_producer(pipe, port):
    async def run():
        import websockets
        async with websockets.connect(f"ws://127.0.0.1:{port}", ping_interval=None) as ws:
            await ws.send(json.dumps({"action": "hello", "role": "mcp", "client_id": "held",
                                     "token": "fixture-token", "producerInstance": "producer-a"}))
            ack = json.loads(await ws.recv())
            assert "refresh_activity/1" in ack["capabilities"]
            from datetime import datetime, timezone
            first = {"schemaVersion": 1, "producerInstance": "producer-a", "sequence": 1,
                     "observedAt": datetime.now(timezone.utc).isoformat(),
                     "facts": {"mapJobs": 1, "cache": "running", "finalCachePending": True}}
            await ws.send(json.dumps({"action": REFRESH_ACTIVITY_ACTION, "sample": first}))
            await ws.send(json.dumps({"action": "ping"}))
            assert json.loads(await ws.recv())["action"] == "pong"  # Ordered acceptance before hold.
            pipe.send("The producer loop is held after publication")
            assert pipe.recv() == "release"  # Deliberately blocks this interpreter's serving loop.
    asyncio.run(run())


def test_real_http_returns_while_synthetic_producer_loop_is_held():
    """Ordering proof with two disposable peers, not production latency evidence."""
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    broker = ctx.Process(target=_isolated_broker, args=(child,))
    producer = None
    broker.start()
    try:
        assert parent.poll(20), "The isolated broker did not start"
        port = parent.recv()
        producer_parent, producer_child = ctx.Pipe()
        producer = ctx.Process(target=_held_producer, args=(producer_child, port))
        producer.start()
        assert producer_parent.poll(20), "The isolated producer did not publish"
        assert producer_parent.recv() == "The producer loop is held after publication"
        url = f"http://127.0.0.1:{port}{REFRESH_ACTIVITY_PATH}"
        with urllib.request.urlopen(urllib.request.Request(
            url, headers={"Authorization": "Bearer fixture-token"}), timeout=10) as response:
            out = json.load(response)
        assert producer.is_alive()  # It hasn't been released to serve any callback.
        assert out["facts"] == {"mapJobs": 1, "cache": "running", "finalCachePending": True}
        assert out["source"]["sequence"] == 1 and out["availability"] in ("recent", "old")
        # A normal authenticated WebSocket peer still has ordinary ping routing;
        # an unregistered role claim cannot contribute an observation.
        async def foreign():
            import websockets
            async with websockets.connect(f"ws://127.0.0.1:{port}", ping_interval=None) as ws:
                await ws.send(json.dumps({"action": REFRESH_ACTIVITY_ACTION, "sample": {}}))
                await ws.send(json.dumps({"action": "ping"}))
                assert json.loads(await ws.recv())["action"] == "pong"
        asyncio.run(foreign())
        producer_parent.send("release")
        producer.join(10)
        assert producer.exitcode == 0
    finally:
        if producer is not None and producer.is_alive():
            producer.terminate()
            producer.join(10)
        if broker.is_alive():
            parent.send("stop")
            broker.join(10)
        if broker.is_alive():
            broker.terminate()
            broker.join(10)
        assert broker.exitcode == 0
