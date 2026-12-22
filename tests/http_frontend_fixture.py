"""Disposable execution owner for real Windows frontend/HTTP tests.

Only test files and the fake N06 account are used. No production test switch,
tool registration path, or additional daemon is installed by this fixture.
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

from workflowy_mcp.daemon_output import install_daemon_output
install_daemon_output()

from fastmcp.tools.base import ToolResult
from fastmcp.server.middleware import Middleware
from mcp.shared.exceptions import MCPError
from mcp_types import ImageContent, TextContent

from workflowy_mcp import daemon_lifecycle, server, server_bootstrap
from workflowy_mcp.config import get_server_config
from workflowy_mcp.daemon import run_http_daemon

ROOT: Path
NESTED = False
OUTER_JOB = None
JOIN_ORIGINAL_HTTP_APP = None


def _private_event(root, event, **fields):
    with (Path(root) / "private-events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"event": event, "pid": os.getpid(), **fields}) + "\n")


def install_private_observers(root, payload):
    """Pause real resource/reply tails in the copied native test installation."""
    from workflowy_mcp import daemon_frontend as frontend
    from workflowy_mcp.daemon_launch import _WindowsAPI
    root = Path(root)
    raw_transport = frontend.httpx2.AsyncHTTPTransport
    owners = []

    class ObservedOwner(raw_transport):
        async def __aenter__(self):
            result = await super().__aenter__()
            owners.append(self)
            _private_event(root, "pool entered")
            return result

        async def __aexit__(self, *exc):
            _private_event(root, "pool close started")
            await super().__aexit__(*exc)
            _private_event(root, "pool close finished")

    frontend.httpx2.AsyncHTTPTransport = ObservedOwner
    original_borrow_close = frontend._BorrowedTransport.aclose
    claimed = False

    async def borrowed_close(borrower):
        nonlocal claimed
        if (root / "hold-sdk").exists() and not claimed:
            claimed = True
            _private_event(root, "SDK cleanup held")
            (root / "sdk-held").touch()
            while not (root / "release-sdk").exists():
                await asyncio.sleep(0.01)
        await original_borrow_close(borrower)

    frontend._BorrowedTransport.aclose = borrowed_close
    original_client_close = frontend._ExecutionClient.close

    async def client_close(client):
        await original_client_close(client)
        _private_event(root, "SDK resources released")

    frontend._ExecutionClient.close = client_close
    original_configure = _WindowsAPI.configure_job

    def configure(kernel, handle, *, kill_on_close):
        result = original_configure(kernel, handle, kill_on_close=kill_on_close)
        if handle == payload["handles"]["execution_job"] and not kill_on_close:
            _private_event(root, "terminal disarm")
        return result

    _WindowsAPI.configure_job = configure
    join_stages = {}
    public_connections = {}
    if (root / "join-mode").exists():
        import uvicorn
        from uvicorn.protocols.http.h11_impl import H11Protocol
        original_config = uvicorn.Config

        class JoinProtocol(H11Protocol):
            def connection_made(self, transport):
                public_connections[transport.get_extra_info("peername")] = transport
                super().connection_made(transport)

        def config(*args, **kwargs):
            return original_config(*args, **{**kwargs, "http": JoinProtocol})
        uvicorn.Config = config

    class ReplyTail:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if (root / "join-mode").exists() and scope["type"] == "http" and scope["method"] == "POST":
                chunks = []
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunks.append(message.get("body", b""))
                    if not message.get("more_body"):
                        break
                body = b"".join(chunks)
                envelope = json.loads(body)
                arguments = envelope.get("params", {}).get("arguments", {})
                params = arguments.get("params") or {}
                case = params.get("join_case") if isinstance(params, dict) else None
                restore = lambda: None
                drop_reply = False
                witness = None
                baseline = None
                if envelope.get("method") == "tools/call" and case in {"initial collision", "earlier loss"}:
                    carrier = params["_nexus"]
                    key, intent = carrier["invocation_id"], carrier["intent"]
                    _private_event(root, "public invocation attempt", case=case, carrier=carrier)
                    stage = join_stages.get(key, 0)
                    collide = stage == (0 if case == "initial collision" else 1)
                    drop_reply = case == "earlier loss" and stage == 0
                    join_stages[key] = stage + 1
                    if collide:
                        from urllib.parse import urlsplit
                        from test_http_frontend_preload import _seed_time_wait, _force_one_private_connect
                        target_url = urlsplit(payload["private_url"])
                        target = (target_url.hostname, target_url.port)
                        # Close idle sockets, not the serving owner or its pool.
                        # This recover attempt must need a new real connection.
                        for connection in list(owners[0]._pool.connections):
                            await connection.aclose()
                        port, rows = await _seed_time_wait(target)
                        baseline = _join_private_counts(root)
                        witness, restore = _force_one_private_connect(target, port)
                        _private_event(root, "join collision armed", case=case, carrier=carrier, time_wait=rows)
                delivered = False
                async def replay():
                    nonlocal delivered
                    if not delivered:
                        delivered = True
                        return {"type": "http.request", "body": body}
                    return await receive()
                response_parts = []
                from windows_modern_listen import _SseParser
                reply_parser = _SseParser()
                reply_json = bytearray()
                reply_is_sse = False
                reply_dropped = False
                async def observed_send(message):
                    nonlocal reply_is_sse, reply_dropped
                    if drop_reply:
                        if reply_dropped:
                            return
                        if message["type"] == "http.response.start":
                            reply_is_sse = dict(message.get("headers", [])).get(
                                b"content-type", b"",
                            ).startswith(b"text/event-stream")
                        if message["type"] == "http.response.body":
                            body_part = message.get("body", b"")
                            if reply_is_sse:
                                payloads = [json.loads(frame["data"]) for frame in reply_parser.feed(body_part)]
                            else:
                                reply_json.extend(body_part)
                                payloads = [json.loads(reply_json)] if not message.get("more_body") else []
                            for reply in payloads:
                                if reply.get("id") == envelope["id"] and "result" in reply:
                                    # Withhold every public response byte until
                                    # the real matching result proves execution
                                    # and receipt completion. Losing headers
                                    # earlier cancels SDK work; forwarding them
                                    # first creates an incomplete chunked reply.
                                     assert _join_private_counts(root)[1] == 1
                                    public_connections[scope["client"]].close()
                                    reply_dropped = True
                                    _private_event(root, "public reply dropped", carrier=carrier)
                                    return
                        # The earlier-loss fault discards headers and progress
                        # too, but keeps private execution running to its result.
                        return
                    if message["type"] == "http.response.body":
                        response_parts.append(message.get("body", b""))
                    await send(message)
                try:
                    await self.app(scope, replay, observed_send)
                finally:
                    restore()
                    if witness is not None:
                        _private_event(
                            root, "join collision completed", native=witness, before=baseline,
                            after=_join_private_counts(root),
                            reply=b"".join(response_parts).decode("utf-8"),
                        )
                return
            barrier = False
            async def observed_receive():
                nonlocal barrier
                message = await receive()
                if b'"pool_barrier"' in message.get("body", b""):
                    barrier = True
                return message
            await self.app(scope, observed_receive, send)
            if barrier and (root / "hold-reply").exists():
                _private_event(root, "reply tail held")
                (root / "reply-held").touch()
                while not (root / "release-reply").exists():
                    await asyncio.sleep(0.01)
                _private_event(root, "reply tail released")

    from workflowy_mcp import server as declarations
    if (root / "join-mode").exists():
        # The copied registration source is imported in both interpreters.
        # The explicit public bootstrap removes only the execution observer;
        # public attempts have their separate ledger below.
        declarations.mcp.http_app = JOIN_ORIGINAL_HTTP_APP
    original_http_app = declarations.mcp.http_app

    def http_app(*args, **kwargs):
        if (root / "fail-public-app").exists():
            raise RuntimeError("Disposable failure before public app construction")
        app = original_http_app(*args, **kwargs)
        app.add_middleware(ReplyTail)
        return app
    declarations.mcp.http_app = http_app


def _join_private_counts(root):
    root = Path(root)
    return [
        len((root / name).read_text(encoding="utf-8").splitlines()) if (root / name).exists() else 0
        for name in ("private-requests.jsonl", "effects")
    ]


def install_join_execution_observer(root):
    """Record every complete private HTTP request before real SDK dispatch."""
    global JOIN_ORIGINAL_HTTP_APP
    original_http_app = server.mcp.http_app
    JOIN_ORIGINAL_HTTP_APP = original_http_app

    class Requests:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                return await self.app(scope, receive, send)
            chunks = []
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                chunks.append(message.get("body", b""))
                if not message.get("more_body"):
                    break
            body = b"".join(chunks)
            envelope = json.loads(body) if body else {}
            with (Path(root) / "private-requests.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({
                    "http_method": scope["method"], "path": scope["path"], "rpc": envelope,
                }) + "\n")
            delivered = False
            async def replay():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": body}
                return await receive()
            await self.app(scope, replay, send)

    def http_app(*args, **kwargs):
        app = original_http_app(*args, **kwargs)
        app.add_middleware(Requests)
        return app
    server.mcp.http_app = http_app


def configure_root(root, *, nested=False):
    global ROOT, NESTED
    ROOT, NESTED = Path(root), nested
    ROOT.mkdir(parents=True, exist_ok=True)
    assert os.environ["WORKFLOWY_API_KEY"] == "n06-fake-account-a"
    assert int(os.environ["WORKFLOWY_MCP_HTTP_PORT"]) not in (8765, 8766)
    if (ROOT / "join-mode").exists():
        install_join_execution_observer(ROOT)


# Test-only observation of actual returned handles. The real launch still
# supplies every handle, job, output binding and construction wait.
from workflowy_mcp import daemon_launch
_actual_launch = daemon_launch.launch_public_frontend


def observed_launch(metadata, **kwargs):
    started = time.perf_counter()
    child = _actual_launch(metadata, **kwargs)
    (ROOT / "frontend.json").write_text(json.dumps({
        "execution_pid": os.getpid(), "public_pid": child.child.pid,
        "frontend_job": child.frontend_job, "metadata": metadata.mapping_handle,
        "semaphore": metadata.semaphore_handle, "planned_exit": child.planned_exit,
        "listener_ready": child.listener_ready, "outer_job": OUTER_JOB,
        "base_executable": sys._base_executable, "venv_executable": sys.executable,
        "cwd": os.getcwd(), "public_log": child.child.log_path,
        "construction_s": time.perf_counter() - started,
    }), encoding="utf-8")
    return child


daemon_launch.launch_public_frontend = observed_launch

def fixture_clock():
    path = ROOT / "clock-offset"
    return time.monotonic() + (float(path.read_text()) if path.exists() else 0)


@asynccontextmanager
async def fixture_lifespan(app):
    global OUTER_JOB
    if NESTED:
        kernel = daemon_launch._WindowsAPI()
        OUTER_JOB = kernel.create_job()
        limits = daemon_launch._JobExtendedLimits()
        limits.basic.flags = 0x2000  # No silent breakaway in this outer fixture job.
        assert kernel.dll.SetInformationJobObject(OUTER_JOB, 9, ctypes.byref(limits), ctypes.sizeof(limits))
        kernel.assign_current_process(OUTER_JOB)
    server_bootstrap.acquire_single_writer_guard(get_server_config())
    ctl = daemon_lifecycle.DaemonLifecycle(
        shared_metadata=getattr(app, "_nexus_shared_metadata", False),
        drained_record_path=ROOT / "drained.json",
        clock=fixture_clock,
    )
    daemon_lifecycle.set_active_lifecycle(ctl)
    ctl.start()
    (ROOT / "execution.json").write_text(json.dumps({"pid": os.getpid(), "daemon": ctl.metadata()}), encoding="utf-8")
    try:
        yield
    finally:
        daemon_lifecycle.set_active_lifecycle(None)
        ctl.shared_metadata.close()
        if (ROOT / "private-events.jsonl").exists():
            _private_event(ROOT, "private lifespan stopped")


server.mcp._lifespan = fixture_lifespan


class FixtureProtocolErrors(Middleware):
    async def on_call_tool(self, context, call_next):
        verb = (context.message.arguments or {}).get("verb")
        if verb == "protocol_error":
            raise MCPError(-32077, "fixture protocol failure", data={"fixture": ["complete", 7]})
        if verb == "connect_error":
            import socket
            import httpx2
            from functools import partial
            from workflowy_mcp.daemon_frontend import execution_client_factory, _unbounded_http_client
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            async with httpx2.AsyncHTTPTransport() as owner:
                factory = execution_client_factory(
                    f"http://127.0.0.1:{port}/mcp", "fixture",
                    httpx_client_factory=partial(_unbounded_http_client, transport=owner),
                )
                async with factory() as client:
                    await client._await_with_session_monitoring(client.session.call_tool("system", {}))
        return await call_next(context)

    async def on_read_resource(self, context, call_next):
        if (ROOT / "resource-protocol-error").exists():
            raise MCPError(-32078, "fixture resource protocol failure", data={"fixture": "resource"})
        return await call_next(context)


server.mcp.add_middleware(FixtureProtocolErrors())


@server.mcp.tool(name="system")
async def fixture_system(verb: str, params: dict | str | None = None):
    if verb == "block":
        (ROOT / "effect-started").touch()
        while not (ROOT / "release-effect").exists():
            await asyncio.sleep(0.01)
        return {"worker_pid": os.getpid()}
    if verb == "large_reply":
        return ToolResult(content="large response " * 600000, structured_content={"worker_pid": os.getpid()})
    if verb == "pool_barrier":
        _private_event(ROOT, "execution body finished")
        return {"worker_pid": os.getpid(), "body_finished": True}
    if verb in {"hold_loop", "hold_gil", "hold_metadata_lock"}:
        ctl = daemon_lifecycle.active_lifecycle()
        if verb == "hold_metadata_lock":
            ctl.shared_metadata._kernel.wait(ctl.shared_metadata.semaphore_handle)
        (ROOT / "hold-started").write_text(verb, encoding="utf-8")
        if verb == "hold_gil":
            sleep = ctypes.PyDLL("kernel32", use_last_error=True).Sleep
            sleep.argtypes, sleep.restype = [ctypes.c_uint32], None
            sleep(8000)
        else:
            time.sleep(8)
        if verb == "hold_metadata_lock":
            ctl.shared_metadata._kernel.release_semaphore(ctl.shared_metadata.semaphore_handle)
        return {"held": verb}
    if verb in {"effect", "lose_outcome", "slow_effect"}:
        with (ROOT / "effects").open("a", encoding="utf-8") as stream:
            stream.write(verb + "\n")
        if verb == "lose_outcome":
            os._exit(17)
        if verb == "slow_effect":
            (ROOT / "effect-started").touch()
            await asyncio.sleep(2)
        return ToolResult(
            content=[
                TextContent(type="text", text="complete result " * 25000),
                ImageContent(type="image", data="AA==", mime_type="image/png"),
            ],
            structured_content={"params": params, "worker_pid": os.getpid()},
            meta={"fixture": "retained upstream metadata"},
        )
    if verb == "error_result":
        return ToolResult(is_error=True, content="fixture failure", structured_content={"error": "fixture"}, meta={"fixture": "error metadata"})
    return {"params": params, "worker_pid": os.getpid()}


@server.mcp.resource("workflowy://outline")
def fixture_outline() -> str:
    return "Outline from execution PID " + str(os.getpid())


def run_single():
    from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
    from workflowy_mcp.daemon import http_bind_host, http_port, http_path, shared_token
    from workflowy_mcp.daemon_output import uvicorn_log_config
    server.mcp.auth = StaticTokenVerifier(
        tokens={shared_token(): {"client_id": "workflowy-mcp-local-mesh", "scopes": []}},
    )
    asyncio.run(server.mcp.run_http_async(
        host=http_bind_host(), port=http_port(), path=http_path(), stateless_http=False,
        show_banner=False, uvicorn_config={"log_config": uvicorn_log_config(), "ws": "websockets-sansio"},
    ))


if __name__ == "__main__":
    configure_root(sys.argv[1], nested="nested" in sys.argv[2:])
    if "single" in sys.argv[2:]:
        run_single()
    else:
        run_http_daemon(server.mcp)
