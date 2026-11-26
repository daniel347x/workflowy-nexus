"""Test-only legacy GET, modern listen and accepted POST delivery witnesses."""
from __future__ import annotations

import asyncio
import atexit
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import time


ANSWER = {"answer": "U11_ACCEPTED_REPLY_COMPLETE", "padding": "x" * 262144, "unicode": "雪"}


def event(lane: Path, kind: str, **values) -> None:
    with (lane / f"idle-events-{os.getpid()}.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"kind": kind, "pid": os.getpid(), "qpc": time.perf_counter(),
                                 "wall": time.time(), **values}) + "\n")


# @beacon[
#   id=windows-idle-streams@configure,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Observes legacy sessions modern listen buffers and the real runner wait on a private native daemon; an admitted reply has a fixture-held wire tail beyond zero work while both notification channels remain open and no product shutdown policy is replaced.,
# ]
def configure(server, lane: Path) -> None:
    """Keep the real app, work accounting and shutdown; delay only a fixture reply."""
    import uvicorn
    from sse_starlette.sse import AppStatus

    app = None
    runner = None
    controller = None
    callback_reached = asyncio.Event()

    def snapshot():
        sessions = []
        modern_listens = 0
        if app is not None:
            for route in app.routes:
                if getattr(route, "path", None) != "/mcp":
                    continue
                endpoint = route.endpoint
                while not hasattr(endpoint, "session_manager"):
                    endpoint = endpoint.app
                manager = endpoint.session_manager
                if manager is not None:
                    listen_entry = manager.app.get_request_handler("subscriptions/listen")
                    if listen_entry is not None:
                        modern_listens = len(listen_entry.handler._streams)
                    for sid, transport in list(manager._server_instances.items()):
                        deadline = transport.idle_scope.deadline if transport.idle_scope else None
                        sessions.append({
                            "session_id": sid, "requests_in_flight": transport._requests_in_flight,
                            "standalone_get": "_GET_stream" in transport._request_streams,
                            "idle_deadline": "infinite" if deadline == math.inf else deadline,
                            "terminated": transport.is_terminated,
                        })
        connections = []
        if runner is not None:
            for connection in list(runner.server_state.connections):
                cycle = getattr(connection, "cycle", None)
                scope = getattr(cycle, "scope", {}) or {}
                headers = dict(scope.get("headers", []))
                connections.append({"method": scope.get("method"), "path": scope.get("path"),
                                    "mcp_method": headers.get(b"mcp-method", b"").decode(),
                                    "response_complete": getattr(cycle, "response_complete", None)})
        ctl = controller or server.daemon_lifecycle.active_lifecycle()
        return {"sessions": sessions, "modern_listens": modern_listens, "connections": connections,
                "asgi_tasks": len(runner.server_state.tasks) if runner else None,
                "lifecycle": ctl.snapshot() if ctl is not None else None}

    original_server = uvicorn.Server

    class ObservedServer(original_server):
        def __init__(self, config):
            nonlocal runner
            super().__init__(config)
            runner = self

        async def _wait_tasks_to_complete(self):
            event(lane, "inherited wait entered", snapshot=snapshot(),
                  timeout_graceful_shutdown=self.config.timeout_graceful_shutdown)
            await super()._wait_tasks_to_complete()
            event(lane, "inherited wait returned", snapshot=snapshot())

    # Observation in this throwaway interpreter only. The production runner's
    # local subclass still owns selective closure; this class does not close it.
    uvicorn.Server = ObservedServer
    original_callback = server.daemon_lifecycle.DaemonLifecycle.set_exit_callback

    def observed_callback(ctl, callback):
        nonlocal controller
        controller = ctl

        def post_drain():
            path = ctl.drained_record_path
            event(lane, "post-drain callback before", snapshot=snapshot(),
                  automatic_sse_drain=AppStatus.enable_automatic_graceful_drain,
                  drained_record=json.loads(path.read_text()) if path and path.exists() else None)
            callback()
            callback_reached.set()
            event(lane, "post-drain callback after",
                  automatic_sse_drain=AppStatus.enable_automatic_graceful_drain)

        return original_callback(ctl, post_drain)

    server.daemon_lifecycle.DaemonLifecycle.set_exit_callback = observed_callback

    @server.mcp.tool(name="d2_idle_reply")
    async def accepted_reply() -> dict:
        event(lane, "accepted body started", snapshot=snapshot())
        (lane / "idle-body-started").write_text("accepted fixture body")
        while not (lane / "idle-release-body").exists():
            await asyncio.sleep(0.02)
        event(lane, "accepted body returned", snapshot=snapshot())
        return ANSWER

    @server.mcp.tool(name="d2_idle_metrics")
    async def idle_metrics() -> dict:
        return snapshot()

    original_app = server.mcp.http_app

    class ReplyTailApp:
        def __init__(self, inner):
            self.app = inner

        def __getattr__(self, name):
            return getattr(self.app, name)

        async def __call__(self, scope, receive, send):
            tagged = (scope["type"] == "http" and scope["method"] == "POST"
                      and dict(scope.get("headers", [])).get(b"x-d2-idle-reply") == b"1")
            held = False

            async def delayed_send(message):
                nonlocal held
                if (tagged and not held and message["type"] == "http.response.body"
                        and b"U11_ACCEPTED_REPLY_COMPLETE" in message.get("body", b"")):
                    held = True
                    event(lane, "accepted wire tail held", snapshot=snapshot())
                    try:
                        # Fixture latency, not a shutdown deadline or product
                        # gate. The body has returned; its POST is still owned.
                        await callback_reached.wait()
                        await asyncio.sleep(1.0)
                    except BaseException as error:
                        event(lane, "accepted wire tail interrupted", error=type(error).__name__)
                        raise
                    event(lane, "accepted wire tail released", snapshot=snapshot())
                await send(message)
                if tagged and message["type"] == "http.response.body" and not message.get("more_body", False):
                    event(lane, "accepted POST response complete", snapshot=snapshot())

            return await self.app(scope, receive, delayed_send if tagged else send)

    def observed_app(*args, **kwargs):
        nonlocal app
        app = original_app(*args, **kwargs)
        return ReplyTailApp(app)

    server.mcp.http_app = observed_app
    event(lane, "fixture installed", frameworks={name: importlib.metadata.version(name)
          for name in ("uvicorn", "mcp", "fastmcp", "sse-starlette", "httpx")},
          daemon_path=__import__("workflowy_mcp.daemon", fromlist=["daemon"]).__file__,
          answer_sha256=hashlib.sha256(json.dumps(ANSWER, sort_keys=True).encode()).hexdigest())
    atexit.register(lambda: event(lane, "interpreter finalization", snapshot=snapshot()))


# @beacon[
#   id=windows-idle-streams@minimal-wire-neighbor,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Runs a credential-free private Linux wire neighbor with the real HTTP runner lifecycle and MCP SDK; reuses the retained-GET and delayed-POST fixture without claiming native Windows qualification.,
# ]
def run_minimal(port: int, lane: Path) -> None:
    """Credential-free Linux wire neighbor using the exact runner and controller."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from fastmcp import FastMCP
    from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
    from workflowy_mcp import daemon, daemon_lifecycle

    ctl = daemon_lifecycle.DaemonLifecycle(drained_record_path=lane / "drained.json")

    @asynccontextmanager
    async def lifespan(_mcp):
        daemon_lifecycle.set_active_lifecycle(ctl)
        ctl.start()
        try:
            yield {}
        finally:
            await ctl.join_work()
            daemon_lifecycle.set_active_lifecycle(None)

    mcp = FastMCP("Private U11 wire neighbor", lifespan=lifespan,
                  middleware=[daemon_lifecycle.DaemonLifecycleMiddleware()])
    mcp.auth = StaticTokenVerifier(tokens={"d2-native-fixture-bearer": {"client_id": "private", "scopes": []}})
    configure(SimpleNamespace(mcp=mcp, daemon_lifecycle=daemon_lifecycle), lane)
    asyncio.run(daemon.run_http_daemon_async(mcp, token="d2-native-fixture-bearer",
                                           host="127.0.0.1", port=port, path="/mcp", stateless_http=False))


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    args = parser.parse_args()
    run_minimal(args.port, args.scratch)
