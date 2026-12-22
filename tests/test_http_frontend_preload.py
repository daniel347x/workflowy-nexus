"""Shared app/SDK parity and Windows public-process acceptance fixtures.

No test connects to the live daemon or Dan's Workflowy account. Windows-only
process witnesses use the production bootstrap rather than a fake Win32 layer.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import socket
import time
from pathlib import Path
from contextlib import asynccontextmanager
from functools import partial

import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.providers.proxy import ProxyPrompt, ProxyResource, ProxyTool

from workflowy_mcp.daemon_frontend import FrontendExecutionTransform, prepare_public_app
from workflowy_mcp.daemon_lifecycle import DaemonLifecycleMiddleware, SharedDaemonMetadata
from workflowy_mcp.invocations import (
    InvocationAdvertisementMiddleware, InvocationLookupMiddleware, InvocationRetentionMiddleware,
)


@asynccontextmanager
async def empty_lifespan(_app):
    yield


@pytest.mark.parametrize("profile, count", [("consolidated", 8), ("legacy", 43)])
@pytest.mark.parametrize("schema_mode", ["object", "union"])
def test_catalog_parity_profiles_and_schema_modes(profile, count, schema_mode):
    script = r"""
import asyncio, json
from contextlib import asynccontextmanager
from fastmcp import Client
from workflowy_mcp import server
from workflowy_mcp.daemon_frontend import prepare_public_app
from workflowy_mcp.daemon_lifecycle import SharedDaemonMetadata, DaemonMetadataMiddleware
from workflowy_mcp.invocations import InvocationAdvertisementMiddleware
@asynccontextmanager
async def empty(_app):
    yield
async def snapshot():
    async with Client(server.mcp, mode="legacy") as client:
        result = client.initialize_result
        return {
            "instructions": result.instructions,
            "tools": [x.model_dump(mode="json", by_alias=True) for x in await client.list_tools()],
            "resources": [x.model_dump(mode="json", by_alias=True) for x in await client.list_resources()],
            "templates": [x.model_dump(mode="json", by_alias=True) for x in await client.list_resource_templates()],
            "prompts": [x.model_dump(mode="json", by_alias=True) for x in await client.list_prompts()],
        }
async def run():
    server.mcp._lifespan = empty
    before = await snapshot()
    def forbidden_client():
        raise AssertionError("discovery contacted the private endpoint")
    prepare_public_app(server.mcp, metadata=SharedDaemonMetadata({}, 3600),
                       client_factory=forbidden_client, token="fixture-only")
    after = await snapshot()
    assert before == after
    assert server._client is None
    print(json.dumps({"count": len(after["tools"]), "resources": after["resources"],
                      "templates": after["templates"], "prompts": after["prompts"]}))
asyncio.run(run())
"""
    env = {**os.environ, "WORKFLOWY_MCP_PROFILE": profile, "WORKFLOWY_MCP_PARAMS_SCHEMA": schema_mode}
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(result.stdout.strip().splitlines()[-1])
    assert data["count"] == count
    assert [r["uri"] for r in data["resources"]] == ["workflowy://outline"]
    assert data["templates"] == data["prompts"] == []


def test_public_wiring_preserves_sdk_middleware_without_execution_authority():
    from fastmcp.server.middleware import Middleware
    from workflowy_mcp.beacon_text import BeaconFindingsTextMiddleware
    extra = Middleware()
    app = FastMCP("fixture", lifespan=empty_lifespan, middleware=[
        InvocationLookupMiddleware(), DaemonLifecycleMiddleware(),
        InvocationRetentionMiddleware(), BeaconFindingsTextMiddleware(), extra,
    ])
    sdk = [item for item in app.middleware if item not in app.middleware[:4]]
    prepare_public_app(app, metadata=SharedDaemonMetadata({}, 3600), client_factory=lambda: None, token="fixture")
    assert type(app.middleware[0]) is InvocationAdvertisementMiddleware
    assert not any(isinstance(item, (InvocationLookupMiddleware, DaemonLifecycleMiddleware,
                                    InvocationRetentionMiddleware, BeaconFindingsTextMiddleware)) for item in app.middleware)
    assert all(item in app.middleware for item in sdk)
    assert extra in app.middleware


def test_execution_lookup_substitutes_all_proxy_types_and_preserves_declarations():
    async def run():
        app = FastMCP("fixture", lifespan=empty_lifespan)
        @app.tool(meta={"fixture": "tool"})
        def example(value: str) -> str:
            raise AssertionError("a local body ran")
        @app.resource("fixture://resource", meta={"fixture": "resource"})
        def resource() -> str:
            raise AssertionError("a local body ran")
        @app.prompt(meta={"fixture": "prompt"})
        def prompt(value: str) -> str:
            raise AssertionError("a local body ran")
        tool = await app.get_tool("example")
        resource_decl = await app.get_resource("fixture://resource")
        prompt_decl = await app.get_prompt("prompt")
        app.add_transform(FrontendExecutionTransform(lambda: None))
        public_tool = await app.get_tool("example")
        public_resource = await app.get_resource("fixture://resource")
        public_prompt = await app.get_prompt("prompt")
        assert isinstance(public_tool, ProxyTool)
        assert isinstance(public_resource, ProxyResource)
        assert isinstance(public_prompt, ProxyPrompt)
        assert public_tool.to_mcp_tool() == tool.to_mcp_tool()
        assert public_resource.to_mcp_resource() == resource_decl.to_mcp_resource()
        assert public_prompt.to_mcp_prompt() == prompt_decl.to_mcp_prompt()
        assert await app.get_tool("missing") is None
    asyncio.run(run())

def test_private_pre_send_connection_failure_is_a_typed_protocol_error():
    import httpx2
    from mcp.shared.exceptions import MCPError
    from workflowy_mcp.daemon_frontend import execution_client_factory
    async def run():
        # An actual unused local socket address, not a fake transport exception.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        app = FastMCP("fixture", lifespan=empty_lifespan)
        @app.tool()
        def effect() -> str:
            raise AssertionError("a local body ran")
        async with httpx2.AsyncHTTPTransport() as owner:
            from workflowy_mcp.daemon_frontend import _unbounded_http_client
            prepare_public_app(
                app, metadata=SharedDaemonMetadata({}, 3600),
                client_factory=execution_client_factory(
                    f"http://127.0.0.1:{port}/mcp", "fixture",
                    httpx_client_factory=partial(_unbounded_http_client, transport=owner),
                ),
                token="fixture",
            )
            async with Client(app, mode="2026-07-28") as client:
                with pytest.raises(MCPError) as error:
                    await client.call_tool_mcp("effect", {})
                assert error.value.code == -32603
                assert "Client failed to connect:" in str(error.value)
    asyncio.run(run())


class PrivateHop:
    """Real disposable public and private SDK HTTP apps, with socket witnesses."""

    def __init__(self):
        self.requests, self.effects, self.connections = [], [], []
        self.sdk_clients, self.http_clients = [], []
        self.protocols, self.raw_data, self.capabilities = {}, [], {}
        self.controls = []
        self.release = asyncio.Event()
        self.resource_error = self.prompt_error = False
        self.token = "private-hop-fixture"

    async def __aenter__(self):
        import httpx2
        import uvicorn
        from uvicorn.protocols.http.h11_impl import H11Protocol
        from workflowy_mcp import daemon_frontend as frontend
        from fastmcp.client.transports import StreamableHttpTransport
        from fastmcp.server.middleware import Middleware
        from fastmcp.server.dependencies import get_context
        from fastmcp.tools.base import ToolResult
        from mcp.shared.exceptions import MCPError
        from mcp_types import ImageContent, TextContent
        from starlette.responses import Response

        fixture = self
        self.backend = FastMCP("private execution fixture")
        self.public = FastMCP("public declaration fixture")

        @self.backend.tool()
        async def effect(label: str) -> dict:
            self.effects.append(label)
            self.capabilities[label] = get_context().session.client_capabilities.model_dump(
                mode="json", exclude_none=True,
            )
            if label.startswith("hold "):
                await self.release.wait()
            if label == "rich result":
                return ToolResult(
                    content=[TextContent(type="text", text="complete result " * 25000),
                             ImageContent(type="image", data="AA==", mime_type="image/png")],
                    structured_content={"label": label, "complete": True},
                    meta={"fixture": {"nested": [1, "complete"]}},
                )
            if label == "error result":
                return ToolResult(
                    is_error=True, content="backend error result",
                    structured_content={"label": label}, meta={"fixture": "error metadata"},
                )
            return {"label": label}

        @self.public.tool()
        async def effect(label: str) -> dict:
            raise AssertionError("The public interpreter ran a business body.")

        @self.backend.resource("fixture://private")
        def resource() -> str:
            return "complete private resource"

        @self.public.resource("fixture://private")
        def public_resource() -> str:
            raise AssertionError("The public interpreter ran a resource body.")

        @self.backend.prompt(name="prompt")
        def prompt(value: str) -> str:
            return "complete private prompt " + value

        @self.public.prompt(name="prompt")
        def public_prompt(value: str) -> str:
            raise AssertionError("The public interpreter ran a prompt body.")

        class Errors(Middleware):
            async def on_call_tool(self, context, call_next):
                label = (context.message.arguments or {}).get("label")
                if label == "received same prose":
                    raise MCPError(-32603, "Client failed to connect: All connection attempts failed")
                if label == "received nested":
                    raise MCPError(-32077, "backend error", data={"arbitrary": {"nested": [7, None]}})
                return await call_next(context)

            async def on_read_resource(self, context, call_next):
                if fixture.resource_error:
                    raise MCPError(-32078, "backend resource", data={"family": "resource"})
                return await call_next(context)

            async def on_get_prompt(self, context, call_next):
                if fixture.prompt_error:
                    raise MCPError(-32079, "backend prompt", data={"family": "prompt"})
                return await call_next(context)

        self.backend.add_middleware(Errors())

        @self.backend.custom_route("/mcp/_nexus/drain", methods=["GET", "POST"])
        @self.backend.custom_route("/mcp/_nexus/restart", methods=["GET", "POST"])
        async def control(request):
            body = await request.body()
            self.controls.append((request.method, request.url.path, request.url.query, body))
            return Response(
                body + b" unchanged", status_code=207,
                headers={"x-private-control": request.method, "content-encoding": "identity"},
            )

        class ObservedProtocol(H11Protocol):
            def connection_made(self, transport):
                fixture.connections.append(transport.get_extra_info("peername"))
                fixture.protocols[transport.get_extra_info("peername")] = self
                super().connection_made(transport)

            def data_received(self, data):
                fixture.raw_data.append(data)
                super().data_received(data)

        private_app = self.backend.http_app(path="/mcp", stateless_http=True)

        async def observed_app(scope, receive, send):
            if scope["type"] == "http":
                chunks = []
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunks.append(message.get("body", b""))
                    if not message.get("more_body"):
                        break
                body = b"".join(chunks)
                envelope = json.loads(body) if body.startswith(b"{") else {}
                self.requests.append({
                    "method": scope["method"], "client": scope.get("client"),
                    "headers": dict(scope["headers"]), "body": body, "rpc": envelope,
                })
                delivered = False

                async def replay():
                    nonlocal delivered
                    if not delivered:
                        delivered = True
                        return {"type": "http.request", "body": body}
                    return await receive()

                label = envelope.get("params", {}).get("arguments", {}).get("label")
                if label == "sse resume":
                    self.effects.append(label)
                    # Stop only this disposable listener. The response asks for
                    # connection close, so resumption must really reconnect.
                    for listener in self.servers[0].servers:
                        listener.close()
                    await send({"type": "http.response.start", "status": 200, "headers": [
                        (b"content-type", b"text/event-stream"), (b"connection", b"close"),
                    ]})
                    await send({"type": "http.response.body", "body": (
                        b'id: private-event-1\nretry: 1\nevent: message\n'
                        b'data: {"jsonrpc":"2.0","method":"notifications/message",'
                        b'"params":{"level":"info","data":"resumption fixture"}}\n\n'
                    )})
                    return
                if label in {"lost reply", "protocol loss"}:
                    async def lose_reply(message):
                        if message["type"] == "http.response.start":
                            protocol = self.protocols[scope["client"]]
                            if label == "protocol loss":
                                protocol.transport.write(b"not an HTTP response\r\n\r\n")
                            protocol.transport.close()
                    await private_app(scope, replay, lose_reply)
                    return
                await private_app(scope, replay, send)
                return
            await private_app(scope, receive, send)

        self.servers, self.tasks, self.sockets = [], [], []

        async def serve(app, *, private=False):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sock.listen(256)
            sock.setblocking(False)
            self.sockets.append(sock)
            address = sock.getsockname()
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="critical", access_log=False, lifespan="on",
                ws="none", http=ObservedProtocol if private else "h11",
                timeout_keep_alive=5,
            ))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            self.servers.append(server)
            self.tasks.append(task)
            while not server.started:
                if task.done():
                    await task
                await asyncio.sleep(0.01)
            return address

        self.target = await serve(observed_app, private=True)
        self.private_url = f"http://127.0.0.1:{self.target[1]}/mcp"
        self.owner = httpx2.AsyncHTTPTransport(
            retries=0, limits=httpx2.Limits(max_connections=None, max_keepalive_connections=None),
        )
        await self.owner.__aenter__()
        def http_factory(**kwargs):
            client = frontend._unbounded_http_client(transport=self.owner, **kwargs)
            self.http_clients.append(client)
            return client
        self.http_factory = http_factory
        factory = frontend.execution_client_factory(
            self.private_url, self.token, httpx_client_factory=http_factory,
        )

        def recorded_factory():
            client = factory()
            self.sdk_clients.append(client)
            return client

        self.factory = recorded_factory
        self.metadata = SharedDaemonMetadata({}, 3600)
        prepare_public_app(
            self.public, metadata=self.metadata, client_factory=self.factory, token=self.token,
        )
        frontend._install_control_forwarding(
            self.public, self.private_url, "/mcp", httpx_client_factory=http_factory,
        )
        address = await serve(self.public.http_app(path="/mcp", stateless_http=True))
        self.url = f"http://127.0.0.1:{address[1]}/mcp"
        self.client = self.public_client()
        return self

    def public_client(self, *, headers=None, **kwargs):
        import httpx2
        from fastmcp.client.transports import StreamableHttpTransport

        def public_http(**options):
            return httpx2.AsyncClient(
                **{**options, "timeout": httpx2.Timeout(None)},
                limits=httpx2.Limits(max_connections=None, max_keepalive_connections=None),
            )

        return Client(StreamableHttpTransport(
            self.url, headers={"authorization": "Bearer " + self.token, **(headers or {})},
            httpx_client_factory=public_http,
        ), mode="2026-07-28", init_timeout=0, timeout=0, **kwargs)

    async def __aexit__(self, *exc):
        for server in reversed(self.servers):
            server.should_exit = True
        await asyncio.gather(*self.tasks)
        await self.owner.__aexit__(*exc)
        self.metadata.close()
        for sock in self.sockets:
            sock.close()


def _time_wait_rows(port, target):
    """Read the real Windows IPv4 TCP table, restricted to one exact tuple."""
    import ctypes
    import struct
    size = ctypes.c_ulong()
    api = ctypes.windll.iphlpapi.GetExtendedTcpTable
    assert api(None, ctypes.byref(size), False, socket.AF_INET, 5, 0) == 122
    buffer = ctypes.create_string_buffer(size.value)
    assert api(buffer, ctypes.byref(size), False, socket.AF_INET, 5, 0) == 0
    rows = []
    for index in range(struct.unpack_from("<I", buffer)[0]):
        state, local_ip, local_port, remote_ip, remote_port, _ = struct.unpack_from(
            "<6I", buffer, 4 + index * 24,
        )
        local = (socket.inet_ntoa(struct.pack("<I", local_ip)), socket.ntohs(local_port & 65535))
        remote = (socket.inet_ntoa(struct.pack("<I", remote_ip)), socket.ntohs(remote_port & 65535))
        if local == ("127.0.0.1", port) and remote == target:
            rows.append({"state": state, "local": local, "remote": remote})
    return rows


async def _seed_time_wait(target):
    """Actively close one disposable connection; do not exhaust the port pool."""
    _, writer = await asyncio.open_connection(*target)
    port = writer.get_extra_info("sockname")[1]
    writer.close()
    await writer.wait_closed()
    deadline = time.monotonic() + 5
    while True:
        rows = _time_wait_rows(port, target)
        if any(row["state"] == 11 for row in rows):
            return port, rows
        assert time.monotonic() < deadline, ("No exact TIME_WAIT precondition", rows)
        await asyncio.sleep(0.02)


def _force_one_private_connect(target, port):
    """Bind one known tuple, then run the unchanged native ConnectEx completion."""
    import ctypes
    loop = asyncio.get_running_loop()
    proactor = loop._proactor
    original = proactor.connect
    witness = {}
    winsock = ctypes.WinDLL("Ws2_32.dll")
    winsock.WSAGetOverlappedResult.argtypes = (
        ctypes.c_size_t, ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_int, ctypes.POINTER(ctypes.c_ulong),
    )
    winsock.WSAGetOverlappedResult.restype = ctypes.c_int
    winsock.WSAGetLastError.restype = ctypes.c_int

    def connect(sock, address):
        if address != target:
            return original(sock, address)
        proactor.connect = original
        sock.bind(("0.0.0.0", port))
        witness["bound"] = sock.getsockname()
        witness["tuple"] = _time_wait_rows(port, target)
        future = original(sock, address)
        overlapped = next(ov for f, ov, _, _ in proactor._cache.values() if f is future)

        def completed(done):
            error = None if done.cancelled() else done.exception()
            witness["winerror"] = getattr(error, "winerror", None)
            witness["exception"] = repr(error)
            transferred, flags = ctypes.c_ulong(), ctypes.c_ulong()
            ok = winsock.WSAGetOverlappedResult(
                sock.fileno(), overlapped.address, ctypes.byref(transferred), False,
                ctypes.byref(flags),
            )
            witness["wsaerror"] = 0 if ok else winsock.WSAGetLastError()

        future.add_done_callback(completed)
        return future

    proactor.connect = connect
    return witness, lambda: setattr(proactor, "connect", original)


@pytest.mark.skipif(sys.platform != "win32", reason="Requires native Windows ConnectEx and TIME_WAIT")
def test_private_time_wait_connect_failure_has_not_sent_data():
    from mcp.shared.exceptions import MCPError

    async def run():
        async with PrivateHop() as hop:
            port, rows = await _seed_time_wait(hop.target)
            baseline = (len(hop.requests), len(hop.effects))
            witness, restore = _force_one_private_connect(hop.target, port)
            try:
                async with hop.client as client:
                    with pytest.raises(MCPError) as error:
                        await client.call_tool_mcp("effect", {"label": "must not execute"})
                    rpc = error.value.error.model_dump(mode="json", exclude_none=True)
                    assert witness.get("winerror") == 52, witness
                    assert witness.get("wsaerror") == 10048, witness
                    assert (len(hop.requests), len(hop.effects)) == baseline
                    # Prove the listener and the subsequent unforced operation
                    # before reaching the intentionally failing data assertion.
                    result = await client.call_tool_mcp("effect", {"label": "fresh connection"})
                    assert result.structured_content == {"label": "fresh connection"}
                    assert len(hop.effects) == baseline[1] + 1
                    print(json.dumps({
                        "time_wait": rows, "native": witness, "rpc": rpc,
                        "baseline": baseline, "failed_attempt_delta": [0, 0],
                        "unforced_effects": hop.effects,
                    }), flush=True)
                    assert rpc["code"] == -32603
                    assert rpc["message"] == "Client failed to connect: All connection attempts failed"
                    assert rpc.get("data") == {
                        "code": "upstream_not_sent", "outcome": "not_sent", "retryable": True,
                    }, "The real initial ConnectEx failure is missing structured not-sent data."
            finally:
                restore()
    asyncio.run(run())


def test_private_serial_calls_reuse_transport_with_fresh_sdk_contexts():
    async def run():
        async with PrivateHop() as hop:
            async with hop.client as client:
                for index in range(20):
                    result = await client.call_tool_mcp("effect", {"label": f"serial {index}"})
                    assert result.structured_content == {"label": f"serial {index}"}
                    await asyncio.sleep(1 / 30)
            assert len(hop.sdk_clients) == len(hop.http_clients) == 20
            assert len({id(item) for item in hop.sdk_clients}) == 20
            assert len({id(item.cookies) for item in hop.http_clients}) == 20
            assert len({id(item.event_hooks) for item in hop.http_clients}) == 20
            print(json.dumps({"operations": 20, "accepted_connections": hop.connections}), flush=True)
            assert len(hop.connections) == 1, "Serial operations still own separate TCP pools."
    asyncio.run(run())


def test_private_concurrent_calls_keep_context_and_no_aggregate_cap():
    import httpx2
    from fastmcp.server.providers.proxy import ProxyClient

    async def run():
        async with PrivateHop() as hop:
            async def distinct(index):
                options = {"roots": ["file:///private-fixture-a"]} if index == 0 else {}
                async with hop.public_client(headers={"x-private-trace": str(index)}, **options) as client:
                    return await client.call_tool_mcp("effect", {"label": f"context {index}"})
            results = await asyncio.gather(distinct(0), distinct(1))
            assert [result.structured_content for result in results] == [
                {"label": "context 0"}, {"label": "context 1"},
            ]
            operation_requests = [row for row in hop.requests if row["method"] == "POST"]
            assert {row["headers"][b"x-private-trace"] for row in operation_requests} == {b"0", b"1"}
            assert all(row["headers"][b"authorization"] == b"Bearer private-hop-fixture"
                       for row in operation_requests)
            assert "roots" in hop.capabilities["context 0"]
            if hasattr(ProxyClient, "_mirror_front_capabilities"):
                assert "roots" not in hop.capabilities["context 1"]
            else:
                # The supported floor declares its relay handlers rather than
                # mirroring front capability values. Preserve that SDK policy;
                # distinct callback and request-context ownership still bind
                # each relay to its own caller.
                assert hop.capabilities["context 0"] == hop.capabilities["context 1"]
            assert hop.sdk_clients[0]._proxy_rc_ref is not hop.sdk_clients[1]._proxy_rc_ref
            assert (hop.sdk_clients[0]._session_kwargs["list_roots_callback"]
                    is not hop.sdk_clients[1]._session_kwargs["list_roots_callback"])

            # Drive auth, hooks and cookie jars through the actual shared raw
            # pool against the same real HTTP observer, not an ASGI transport.
            seen_hooks = [[], []]
            async def observe(index, response):
                seen_hooks[index].append(response.status_code)
            clients = [
                hop.http_factory(
                    headers={"x-http-trace": str(index)}, cookies={"private": str(index)},
                    auth=httpx2.BasicAuth(f"user{index}", f"password{index}"),
                    event_hooks={"response": [partial(observe, index)]},
                ) for index in range(2)
            ]
            for index, client in enumerate(clients):
                async with client:
                    response = await client.get(hop.private_url + "/_nexus/drain")
                    assert response.status_code == 207
                assert seen_hooks[index] == [207]
            rows = hop.requests[-2:]
            assert [row["headers"][b"cookie"] for row in rows] == [b"private=0", b"private=1"]
            assert rows[0]["headers"][b"authorization"] != rows[1]["headers"][b"authorization"]
            assert clients[0].cookies is not clients[1].cookies
            assert clients[0].event_hooks["response"] is not clients[1].event_hooks["response"]

            async with hop.public_client() as client:
                tasks = []
                try:
                    for index in range(101):
                        tasks.append(asyncio.create_task(
                            client.call_tool_mcp("effect", {"label": f"hold {index}"}),
                        ))
                        await asyncio.sleep(1 / 30)
                    deadline = time.monotonic() + 10
                    while len([label for label in hop.effects if label.startswith("hold ")]) < 101:
                        assert time.monotonic() < deadline, (
                            "The last operation did not enter while earlier requests were held",
                            len(hop.effects),
                        )
                        await asyncio.sleep(0.01)
                    assert all(not task.done() for task in tasks)
                    assert len(set(row["client"] for row in hop.requests
                                   if row["rpc"].get("method") == "tools/call")) >= 101
                    # HTTP Core represents a public None limit internally as
                    # sys.maxsize. The held 101st request is the behavioral proof.
                    assert hop.owner._pool._max_connections == sys.maxsize
                    assert hop.owner._pool._max_keepalive_connections == sys.maxsize
                finally:
                    hop.release.set()
                    results = await asyncio.gather(*tasks)
                assert [result.structured_content["label"] for result in results] == [
                    f"hold {index}" for index in range(101)
                ]
    asyncio.run(run())


def test_private_cancelled_borrow_does_not_close_sibling_or_owner(monkeypatch):
    import anyio
    from workflowy_mcp.daemon_frontend import _ExecutionClient

    async def run():
        async with PrivateHop() as hop:
            cleanup_entered, release_cleanup = asyncio.Event(), asyncio.Event()
            a_client, b_client = hop.factory(), hop.factory()
            original_close = _ExecutionClient.close
            raw_close, closes = hop.owner._pool.aclose, []

            async def observed_owner_close():
                closes.append("owner")
                await raw_close()
            monkeypatch.setattr(hop.owner._pool, "aclose", observed_owner_close)

            async def held_close(client):
                if client is a_client:
                    cleanup_entered.set()
                    await release_cleanup.wait()
                await original_close(client)
            monkeypatch.setattr(_ExecutionClient, "close", held_close)

            scope_ready = asyncio.Event()
            scopes = []
            async def a():
                with anyio.CancelScope() as scope:
                    scopes.append(scope)
                    scope_ready.set()
                    async with a_client:
                        await a_client.call_tool_mcp("effect", {"label": "hold A"})
            async def b():
                async with b_client:
                    return await b_client.call_tool_mcp("effect", {"label": "hold B"})
            a_task, b_task = asyncio.create_task(a()), asyncio.create_task(b())
            try:
                await scope_ready.wait()
                deadline = time.monotonic() + 10
                while not {"hold A", "hold B"} <= set(hop.effects):
                    assert time.monotonic() < deadline
                    await asyncio.sleep(0.01)
                scopes[0].cancel()
                await asyncio.wait_for(cleanup_entered.wait(), 10)
                assert not a_task.done()
                assert closes == []
                hop.release.set()
                assert (await b_task).structured_content == {"label": "hold B"}
                async with hop.factory() as later:
                    assert (await later.call_tool_mcp("effect", {"label": "later"})).structured_content == {
                        "label": "later",
                    }
                assert not a_task.done()
                assert closes == []
            finally:
                release_cleanup.set()
                hop.release.set()
                await asyncio.gather(a_task, b_task, return_exceptions=True)
            assert a_client._session_state.session_task is None
            assert b_client._session_state.session_task is None
            assert closes == []
        assert closes == ["owner"]
    asyncio.run(run())


def test_private_received_errors_and_results_are_preserved(monkeypatch):
    import httpx2
    from mcp.shared.exceptions import MCPError
    from workflowy_mcp.daemon_frontend import _ExecutionClient
    from fastmcp.server.providers.proxy import ProxyClient

    async def run():
        async with PrivateHop() as hop:
            async with hop.client as client:
                for label, code, message, data in (
                    ("received same prose", -32603, "Client failed to connect: All connection attempts failed", None),
                    ("received nested", -32077, "backend error", {"arbitrary": {"nested": [7, None]}}),
                ):
                    before = len(hop.requests)
                    with pytest.raises(MCPError) as caught:
                        await client.call_tool_mcp("effect", {"label": label})
                    assert len(hop.requests) == before + 1
                    assert hop.requests[-1]["rpc"]["params"]["arguments"]["label"] == label
                    assert caught.value.code == code and caught.value.message == message
                    assert caught.value.error.data == data
                rich = await client.call_tool_mcp("effect", {"label": "rich result"})
                assert len(rich.content[0].text) == len("complete result " * 25000)
                assert rich.content[1].type == "image" and rich.content[1].data == "AA=="
                assert rich.structured_content == {"label": "rich result", "complete": True}
                assert rich.meta["fixture"] == {"nested": [1, "complete"]}
                error_result = await client.call_tool_mcp("effect", {"label": "error result"})
                assert error_result.is_error
                assert error_result.structured_content == {"label": "error result"}
                assert error_result.meta["fixture"] == "error metadata"
                assert (await client.read_resource("fixture://private"))[0].text == "complete private resource"
                assert (await client.get_prompt("prompt", {"value": "value"})).messages[0].content.text == (
                    "complete private prompt value"
                )
                hop.resource_error = hop.prompt_error = True
                with pytest.raises(MCPError) as resource_error:
                    await client.read_resource("fixture://private")
                assert resource_error.value.code == -32078
                assert resource_error.value.error.data == {"family": "resource"}
                with pytest.raises(MCPError) as prompt_error:
                    await client.get_prompt("prompt", {"value": "value"})
                assert prompt_error.value.code == -32079
                assert prompt_error.value.error.data == {"family": "prompt"}

            # A typed received envelope remains authoritative even with a
            # misleading network cause at each local normalization boundary.
            received = MCPError(-32603, "Client failed to connect: All connection attempts failed",
                                data={"received": True})
            received.__cause__ = httpx2.ConnectError("incidental refused socket")
            async def raise_received(*args):
                if len(args) > 1 and hasattr(args[-1], "close"):
                    args[-1].close()
                raise received
            for seam, args in (
                ("__aenter__", ()), ("_await_with_session_monitoring", (asyncio.sleep(0),)),
                ("__aexit__", (None, None, None)),
            ):
                with monkeypatch.context() as patch:
                    patch.setattr(ProxyClient, seam, raise_received)
                    async def closed(_):
                        return None
                    patch.setattr(_ExecutionClient, "close", closed)
                    own = hop.factory()
                    with pytest.raises(MCPError) as caught:
                        await getattr(own, seam)(*args)
                    assert caught.value is received
    asyncio.run(run())


@pytest.mark.parametrize("loss", ["partial write", "lost reply", "protocol loss", "sse resume"])
def test_private_post_send_and_sse_resumption_never_become_not_sent(loss, monkeypatch):
    from mcp.shared.exceptions import MCPError
    import httpcore2
    from httpcore2._backends.anyio import AnyIOStream

    async def run():
        async with PrivateHop() as hop:
            injected = []
            original_write = AnyIOStream.write
            async def partial_write(stream, buffer, timeout=None):
                if (loss == "partial write" and stream.get_extra_info("server_addr") == hop.target
                        and b'"partial write"' in buffer):
                        injected.append(buffer)
                        await original_write(stream, buffer[:len(buffer) // 2], timeout=timeout)
                        await stream.aclose()
                        raise httpcore2.WriteError("Disposable partial request write loss")
                return await original_write(stream, buffer, timeout=timeout)
            monkeypatch.setattr(AnyIOStream, "write", partial_write)
            try:
                async with hop.client as client:
                    try:
                        result = await asyncio.wait_for(
                            client.call_tool_mcp("effect", {"label": loss}), 20,
                        )
                    except MCPError as error:
                        data = error.error.data
                        assert not isinstance(data, dict) or data.get("code") != "upstream_not_sent"
                    else:
                        assert result.is_error
            except MCPError as error:
                data = error.error.data
                assert not isinstance(data, dict) or data.get("code") != "upstream_not_sent"
            if loss == "partial write":
                assert len(injected) == 1
                assert len([data for data in hop.raw_data if data.startswith(b"POST ")]) == 1
                assert hop.effects == []
            else:
                calls = [row for row in hop.requests if row["rpc"].get("method") == "tools/call"]
                assert len(calls) == 1
                assert hop.effects == [loss]
                assert calls[0]["rpc"]["params"]["arguments"]["label"] == loss
    asyncio.run(run())


def test_private_controls_borrow_same_owner_and_preserve_http():
    import httpx2
    from workflowy_mcp.daemon_frontend import _BorrowedTransport

    async def run():
        async with PrivateHop() as hop:
            async with httpx2.AsyncClient(timeout=None) as wire, hop.client as execution:
                for path in ("drain", "restart"):
                    for method in ("GET", "POST"):
                        body = f"{method} {path}".encode()
                        reply = await wire.request(
                            method, hop.url + "/_nexus/" + path + "?query=unchanged",
                            content=body, headers={"authorization": "Bearer " + hop.token},
                        )
                        assert reply.status_code == 207
                        assert reply.content == body + b" unchanged"
                        assert reply.headers["x-private-control"] == method
                        assert "content-encoding" not in reply.headers
                        assert hop.controls[-1] == (
                            method, "/mcp/_nexus/" + path, "query=unchanged", body,
                        )
                        result = await execution.call_tool_mcp("effect", {"label": f"{method} {path}"})
                        assert result.structured_content["label"] == f"{method} {path}"
                assert len(hop.controls) == 4
                assert len(hop.http_clients) == 8
                assert len({id(client) for client in hop.http_clients}) == 8
                assert all(isinstance(client._transport, _BorrowedTransport)
                           and client._transport._transport is hop.owner for client in hop.http_clients)
                assert all(client.timeout == httpx2.Timeout(None) for client in hop.http_clients)
                assert len(hop.connections) == 1
    asyncio.run(run())


class WindowsFixture:
    def __init__(self, root, *, stateless=False, single=False, nested=False, installed=False,
                 start_script=False, bind_host="127.0.0.1", private_hop_observers=False,
                 fail_public_app=False, join=False):
        from n06_harness import Scenario
        from workflowy_mcp.daemon_launch import launch_daemon
        self.scenario = Scenario.create()
        self.root = self.scenario.root / "frontend"
        self.root.mkdir()
        if join:
            (self.root / "join-mode").touch()
        elif private_hop_observers:
            for name in (("fail-public-app",) if fail_public_app else ("hold-sdk", "hold-reply")):
                (self.root / name).touch()
        self.port = int(self.scenario.env["WORKFLOWY_MCP_HTTP_PORT"])
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.token = self.scenario.env["WORKFLOWY_MCP_BEARER"]
        self.env = {**os.environ, **self.scenario.env, "WORKFLOWY_MCP_HTTP_STATELESS": "1" if stateless else "",
                    "WORKFLOWY_LOG_DIR": str(self.root / "logs"), "WORKFLOWY_MCP_HTTP_HOST": bind_host}
        self.interpreter = Path(sys.executable)
        self.overlay = self.deployment = None
        if installed:
            from http_frontend_native_harness import make_installation
            self.interpreter, self.overlay, self.deployment = make_installation(
                self.root, nested=nested, private_hop_observers=private_hop_observers,
            )
            argv = [str(self.interpreter), "-I", "-m", "workflowy_mcp", "--transport", "http"]
            cwd = str(self.interpreter.parent.parent)
        else:
            argv = [sys.executable, "-I", str(Path(__file__).with_name("http_frontend_fixture.py")),
                    str(self.root), *(["single"] if single else []), *(["nested"] if nested else [])]
            cwd = str(Path(__file__).resolve().parents[1])
        if start_script:
            assert installed
            from http_frontend_native_harness import observe_process
            result = subprocess.run([
                "powershell.exe", "-NoProfile", "-File",
                str(Path(__file__).resolve().parents[1] / "scripts" / "Start-WorkflowyNexusDaemon.ps1"),
                "-DeploymentRoot", str(self.deployment), "-ApiKey", self.env["WORKFLOWY_API_KEY"],
                "-NexusConfig", self.env["WORKFLOWY_NEXUS_CONFIG"],
                "-DesktopConfigPath", str(self.root / "never-desktop-config.json"),
            ], env=self.env, capture_output=True, text=True, timeout=120)
            assert result.returncode == 0, result.stdout + result.stderr + self.logs()
            self.start_output = result.stdout
            pid = json.loads((self.root / "execution.json").read_text(encoding="utf-8"))["pid"]
            self.process = observe_process(pid, self.root / "logs" / f"workflowy-mcp-server-{pid}.log")
        else:
            self.process = launch_daemon(
                sys._base_executable, str(self.interpreter), argv, cwd=cwd, env=self.env,
                log_directory=str(self.root / "logs"),
            )
        if fail_public_app:
            return
        deadline = time.monotonic() + 120
        while True:
            if self.process.poll() is not None:
                self.fail("execution owner exited before the public bind")
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    break
            except OSError:
                assert time.monotonic() < deadline, self.logs()
                time.sleep(0.02)

    def logs(self):
        return "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in (self.root / "logs").glob("*.log"))

    def fail(self, message):
        raise AssertionError(message + "\n" + self.logs())

    def client(self, mode="legacy"):
        from fastmcp.client.transports import StreamableHttpTransport
        return Client(
            StreamableHttpTransport(self.url, headers={"Authorization": "Bearer " + self.token}),
            mode=mode, init_timeout=0, timeout=0,
        )

    async def wait_file(self, name):
        deadline = time.monotonic() + 30
        while not (self.root / name).exists():
            assert time.monotonic() < deadline, self.logs()
            await asyncio.sleep(0.01)

    def wait_exit(self):
        deadline = time.monotonic() + 60
        while self.process.poll() is None:
            assert time.monotonic() < deadline, self.logs()
            time.sleep(0.02)

    def cleanup(self):
        import psutil
        try:
            if self.process.poll() is None:
                psutil.Process(self.process.pid).terminate()
                self.wait_exit()
        finally:
            self.process.close()


@pytest.fixture
def windows_fixture(tmp_path):
    if sys.platform != "win32":
        pytest.skip("real Windows public process, native launch and reciprocal jobs")
    fixture = WindowsFixture(tmp_path)
    try:
        yield fixture
    finally:
        fixture.cleanup()


async def discovery_sequence(fixture, mode):
    started = time.perf_counter()
    async with fixture.client(mode) as client:
        if mode == "legacy":
            metadata = client.initialize_result.meta
        else:
            metadata = (await client.session.send_discover(mode)).get("_meta")
        tools = await client.list_tools()
        resources = await client.list_resources()
        templates = await client.list_resource_templates()
        prompts = await client.list_prompts()
        if mode == "legacy":
            await client.ping()
        else:
            # The installed SDK deliberately has no modern ping handler.
            # Preserve its local method-not-found response, not a new parser.
            from mcp.shared.exceptions import MCPError
            with pytest.raises(MCPError) as error:
                await client.ping()
            assert error.value.code == -32601
        assert len(tools) == 8
        assert [str(r.uri) for r in resources] == ["workflowy://outline"]
        assert templates == prompts == []
    return time.perf_counter() - started, metadata


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
def test_legacy_startup_is_independent_of_execution_loop(windows_fixture, mode):
    fixture = windows_fixture
    async def run():
        async with fixture.client() as client:
            hold = asyncio.create_task(client.call_tool("system", {"verb": "hold_loop", "params": {}}))
            await fixture.wait_file("hold-started")
            elapsed, _ = await discovery_sequence(fixture, mode)
            assert elapsed < 2, (elapsed, fixture.logs())
            assert not hold.done()
            await hold
    asyncio.run(run())


def test_native_gil_hold_does_not_delay_public_startup(windows_fixture):
    fixture = windows_fixture
    async def run():
        async with fixture.client() as client:
            hold = asyncio.create_task(client.call_tool("system", {"verb": "hold_gil", "params": {}}))
            await fixture.wait_file("hold-started")
            for mode in ("legacy", "2026-07-28"):
                elapsed, _ = await discovery_sequence(fixture, mode)
                assert elapsed < 2, (elapsed, fixture.logs())
            assert not hold.done()
            await hold
    asyncio.run(run())


def test_execution_is_remote_and_not_replayed(windows_fixture):
    fixture = windows_fixture
    async def run():
        async with fixture.client() as client:
            for params in ({}, '{"message": "runtime string"}', None):
                result = await client.call_tool_mcp("system", {"verb": "effect", "params": params})
                assert result.structured_content == {"params": params, "worker_pid": fixture.process.pid}
                assert len(result.content[0].text) == len("complete result " * 25000)
                assert result.content[1].type == "image"
                assert result.meta["fixture"] == "retained upstream metadata"
            error = await client.call_tool_mcp("system", {"verb": "error_result", "params": {}})
            assert error.is_error
            assert error.structured_content == {"error": "fixture"}
            assert error.meta["fixture"] == "error metadata"
            resource = await client.read_resource("workflowy://outline")
            assert resource[0].text == "Outline from execution PID " + str(fixture.process.pid)
        assert (fixture.root / "effects").read_text().splitlines() == ["effect"] * 3
    asyncio.run(run())


def test_planned_drain_joins_public_reply_and_both_processes(windows_fixture):
    import httpx
    import psutil
    fixture = windows_fixture
    async def run():
        async with fixture.client() as client:
            from workflowy_mcp.daemon_identity import DAEMON_META_KEY
            instance = client.initialize_result.meta[DAEMON_META_KEY]["instance_id"]
            child_pids = [p.pid for p in psutil.Process(fixture.process.pid).children()]
            assert len(child_pids) == 1
            call = asyncio.create_task(client.call_tool_mcp("system", {"verb": "slow_effect", "params": {}}))
            await fixture.wait_file("effect-started")
            async with httpx.AsyncClient(timeout=None) as control:
                reply = await control.post(
                    fixture.url + "/_nexus/drain",
                    headers={"Authorization": "Bearer " + fixture.token},
                    json={"protocol": 1, "expected_instance_id": instance},
                )
                assert reply.status_code == 202, reply.text
            result = await call
            assert result.structured_content["worker_pid"] == fixture.process.pid
            assert len(result.content[0].text) == len("complete result " * 25000)
        await asyncio.to_thread(fixture.wait_exit)
        assert fixture.process.poll() == 0, fixture.logs()
        assert not any(psutil.pid_exists(pid) for pid in child_pids)
        assert (fixture.root / "drained.json").is_file()
    asyncio.run(run())


@pytest.mark.parametrize("peer", ["execution", "public"])
def test_process_failure_is_cold_failure_without_replay(windows_fixture, peer):
    import psutil
    fixture = windows_fixture
    children = psutil.Process(fixture.process.pid).children()
    assert len(children) == 1
    public = children[0]
    if peer == "execution":
        psutil.Process(fixture.process.pid).kill()
    else:
        public.kill()
    fixture.wait_exit()
    public.wait(timeout=60)
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", fixture.port), timeout=0.5)
    assert not (fixture.root / "effects").exists()


def test_public_session_channels_and_stateless_opt_in(windows_fixture):
    import httpx
    fixture = windows_fixture
    async def run():
        async with httpx.AsyncClient(timeout=30) as wire:
            headers = {"Authorization": "Bearer " + fixture.token, "Accept": "application/json, text/event-stream"}
            response = await wire.post(fixture.url, headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                           "clientInfo": {"name": "fixture", "version": "1"}},
            })
            assert response.status_code == 200
            session = response.headers["mcp-session-id"]
            headers.update({"Mcp-Session-Id": session, "MCP-Protocol-Version": "2025-11-25"})
            initialized = await wire.post(fixture.url, headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
            assert initialized.status_code == 202
            for request_id in (2, 3):
                result = await wire.post(fixture.url, headers=headers, json={
                    "jsonrpc": "2.0", "id": request_id, "method": "tools/list", "params": {},
                })
                assert result.status_code == 200 and b'"tools"' in result.content
            get_headers = {**headers, "Accept": "text/event-stream"}
            async with wire.stream("GET", fixture.url, headers=get_headers) as get:
                assert get.status_code == 200
                assert get.headers["content-type"].startswith("text/event-stream")
            deleted = await wire.delete(fixture.url, headers=headers)
            assert deleted.status_code == 200
        # Compare the actual single-process SDK. The floor app does not
        # register listen; the deployed SDK acknowledges and closes it.
        from mcp.client.subscriptions import listen
        from mcp.shared.exceptions import MCPError
        async def listen_outcome(target):
            async with target.client("2026-07-28") as modern:
                try:
                    async with listen(modern.session, tools_list_changed=True) as subscription:
                        assert subscription is not None
                        return "acknowledged"
                except MCPError as error:
                    return error.error.model_dump(mode="json", by_alias=True, exclude_none=True)
        baseline = WindowsFixture(None, single=True)
        try:
            assert await listen_outcome(fixture) == await listen_outcome(baseline)
        finally:
            baseline.cleanup()
        stateless = WindowsFixture(None, stateless=True)
        try:
            for mode in ("legacy", "2026-07-28"):
                elapsed, _ = await discovery_sequence(stateless, mode)
                assert elapsed < 2
            async with httpx.AsyncClient(timeout=10) as wire:
                response = await wire.post(stateless.url, headers={
                    "Authorization": "Bearer " + stateless.token, "Accept": "application/json, text/event-stream",
                }, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-11-25", "capabilities": {},
                    "clientInfo": {"name": "fixture", "version": "1"},
                }})
                assert response.status_code == 200 and "mcp-session-id" not in response.headers
        finally:
            stateless.cleanup()
    asyncio.run(run())


def test_live_metadata_during_busy_execution(windows_fixture):
    import httpx
    from workflowy_mcp.daemon_identity import DAEMON_META_KEY
    fixture = windows_fixture
    async def run():
        async with fixture.client() as client:
            initial = client.initialize_result.meta[DAEMON_META_KEY]
            block = asyncio.create_task(client.call_tool("system", {"verb": "block", "params": {}}))
            await fixture.wait_file("effect-started")
            try:
                async with httpx.AsyncClient(timeout=None) as control:
                    response = await control.post(
                        fixture.url + "/_nexus/drain", headers={"Authorization": "Bearer " + fixture.token},
                        json={"protocol": 1, "expected_instance_id": initial["instance_id"]},
                    )
                    assert response.status_code == 202
                elapsed, draining = await discovery_sequence(fixture, "legacy")
                assert elapsed < 2
                shared = draining[DAEMON_META_KEY]
                assert shared["phase"] == "draining" and shared["restart_id"]
                assert shared["instance_id"] == initial["instance_id"]
                assert shared["drain_timeout_s"] == initial["drain_timeout_s"]
                (fixture.root / "clock-offset").write_text("4000", encoding="utf-8")
                deadline = time.monotonic() + 10
                while True:
                    _, running = await discovery_sequence(fixture, "2026-07-28")
                    if running[DAEMON_META_KEY]["phase"] == "running":
                        break
                    assert time.monotonic() < deadline
                    await asyncio.sleep(0.05)
                assert running[DAEMON_META_KEY]["restart_id"] is None
                assert not block.done()
            finally:
                (fixture.root / "release-effect").touch()
                await block
    asyncio.run(run())


def test_outcome_loss_does_not_resend(windows_fixture):
    fixture = windows_fixture
    async def run():
        try:
            async with fixture.client() as client:
                with pytest.raises(Exception):
                    await client.call_tool_mcp("system", {"verb": "lose_outcome", "params": {}})
        except Exception:
            # SDK session teardown may surface the same cold connection loss.
            pass
        await asyncio.to_thread(fixture.wait_exit)
        assert (fixture.root / "effects").read_text().splitlines() == ["lose_outcome"]
    asyncio.run(run())


@pytest.mark.parametrize("peer", ["execution", "public"])
@pytest.mark.parametrize("hold", ["hold_gil", "hold_metadata_lock"])
def test_kernel_death_binding_ignores_gil_and_record_waits(windows_fixture, peer, hold):
    import psutil
    fixture = windows_fixture
    async def run():
        public = psutil.Process(fixture.process.pid).children()[0]
        try:
            async with fixture.client() as client:
                call = asyncio.create_task(client.call_tool_mcp("system", {"verb": hold, "params": {}}))
                await fixture.wait_file("hold-started")
                victim = psutil.Process(fixture.process.pid) if peer == "execution" else public
                victim.kill()
                with pytest.raises(Exception):
                    await call
        except Exception:
            pass  # Expected cold session/teardown failure, never a retry.
        await asyncio.to_thread(fixture.wait_exit)
        await asyncio.to_thread(public.wait, timeout=30)
        assert not (fixture.root / "effects").exists()
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
def test_typed_errors_and_error_results_match_single_process_wire(windows_fixture, mode):
    from mcp.shared.exceptions import MCPError
    from uuid import uuid4
    fixture = windows_fixture
    single = WindowsFixture(None, single=True)
    invocation_id = "nxi1-" + str(uuid4())
    async def snapshot(target):
        results = []
        async with target.client(mode) as client:
            for verb in ("protocol_error", "connect_error"):
                with pytest.raises(MCPError) as error:
                    await client.call_tool_mcp("system", {"verb": verb, "params": {}})
                results.append(error.value.error.model_dump(mode="json", by_alias=True, exclude_none=True))
            result = await client.call_tool_mcp("system", {"verb": "error_result", "params": {
                "_nexus": {"protocol": 1, "invocation_id": invocation_id, "intent": "invoke"},
            }})
            assert result.is_error
            assert result.meta["workflowy-nexus/invocation"]["invocation_id"] == invocation_id
            wire_result = result.model_dump(mode="json", by_alias=True, exclude_none=True)
            if mode == "legacy":
                # Conductor M-35154: this one SDK-owned, extensible envelope
                # key is compatible; every application metadata key stays.
                wire_result.get("_meta", {}).pop("io.modelcontextprotocol/serverInfo", None)
            results.append(wire_result)
            (target.root / "resource-protocol-error").touch()
            with pytest.raises(MCPError) as error:
                await client.read_resource("workflowy://outline")
            results.append(error.value.error.model_dump(mode="json", by_alias=True, exclude_none=True))
        return results
    try:
        async def run():
            assert await snapshot(fixture) == await snapshot(single)
        asyncio.run(run())
    finally:
        single.cleanup()


@pytest.mark.skipif(sys.platform != "win32", reason="Requires the real native frontend and execution pair")
@pytest.mark.parametrize("fail_before_serve", [False, True])
def test_private_pool_close_follows_reply_and_sdk_drain_before_disarm(fail_before_serve, monkeypatch):
    import httpx2
    import psutil
    from workflowy_mcp.daemon_identity import DAEMON_META_KEY
    fixture = WindowsFixture(
        None, installed=True, private_hop_observers=True, fail_public_app=fail_before_serve,
    )
    native_connections = []

    def events():
        path = fixture.root / "private-events.jsonl"
        return [json.loads(line)["event"] for line in path.read_text().splitlines()] if path.exists() else []

    async def run():
        proactor = asyncio.get_running_loop()._proactor
        original_connect = proactor.connect

        def observed_connect(sock, target):
            future = original_connect(sock, target)
            row = {"target": target, "local": sock.getsockname()}
            native_connections.append(row)
            def completed(done):
                error = None if done.cancelled() else done.exception()
                row["winerror"] = getattr(error, "winerror", None)
                row["error"] = repr(error)
            future.add_done_callback(completed)
            return future
        monkeypatch.setattr(proactor, "connect", observed_connect)
        if fail_before_serve:
            await asyncio.to_thread(fixture.wait_exit)
            observed = events()
            assert observed.count("pool entered") == 1
            assert observed.count("pool close started") == observed.count("pool close finished") == 1
            assert "terminal disarm" not in observed
            return
        async with fixture.client("2026-07-28") as client:
            identity = (await client.session.send_discover("2026-07-28"))["_meta"][DAEMON_META_KEY]
            # SDK result validation can lazily list tools after a reply.
            # Finish that ordinary local discovery before planned shutdown;
            # this witness awaits an accepted reply, not a new post-exit call.
            assert any(tool.name == "system" for tool in await client.list_tools())
            call = asyncio.create_task(client.call_tool_mcp("system", {"verb": "pool_barrier", "params": {}}))
            try:
                await fixture.wait_file("sdk-held")
                assert "execution body finished" in events()
                assert "pool close started" not in events()
                async with httpx2.AsyncClient(timeout=None) as control:
                    response = await control.post(
                        fixture.url + "/_nexus/drain",
                        headers={"authorization": "Bearer " + fixture.token},
                        json={"protocol": 1, "expected_instance_id": identity["instance_id"]},
                    )
                assert response.status_code == 202
                assert psutil.pid_exists(fixture.process.pid)
                assert "pool close started" not in events()
                (fixture.root / "release-sdk").touch()
                await fixture.wait_file("reply-held")
                assert (await call).structured_content["body_finished"]
                observed = events()
                assert "SDK resources released" in observed
                assert "pool close started" not in observed
                assert psutil.pid_exists(fixture.process.pid)
            finally:
                (fixture.root / "release-sdk").touch()
                (fixture.root / "release-reply").touch()
                await asyncio.gather(call, return_exceptions=True)
        await asyncio.to_thread(fixture.wait_exit)
        assert fixture.process.poll() == 0, fixture.logs()
        observed = events()
        assert observed.count("pool close started") == observed.count("pool close finished") == 1
        expected = [
            "execution body finished", "SDK cleanup held", "SDK resources released",
            "reply tail held", "reply tail released", "pool close started",
            "pool close finished", "terminal disarm", "private lifespan stopped",
        ]
        assert [observed.index(event) for event in expected] == sorted(observed.index(event) for event in expected)
    try:
        asyncio.run(run())
    except BaseException:
        print(json.dumps({"native_connections": native_connections, "events": events()}), flush=True)
        print(fixture.logs(), flush=True)
        raise
    finally:
        fixture.cleanup()


@pytest.mark.skipif(sys.platform != "win32", reason="Requires the real Windows producer and WSL companion child")
@pytest.mark.parametrize("adapter", ["http", "view-http", "fastmcp", "sdk"])
@pytest.mark.parametrize("join_case", ["initial collision", "earlier loss"])
def test_companion_recovers_real_private_connect_failure_once(adapter, join_case):
    import hashlib
    import shutil
    from workflowy_mcp import daemon_frontend
    checkout = os.environ.get("NEXUS_JOIN_COMPANION")
    interpreter = os.environ.get("NEXUS_JOIN_PY")
    if not checkout or not interpreter:
        pytest.skip("The explicit joined companion checkout and pair interpreter are not selected")
    routes = json.loads(subprocess.check_output(
        ["wsl.exe", "--exec", "ip", "-j", "route", "show", "default"], text=True, timeout=30,
    ))
    gateway = routes[0]["gateway"]
    fixture = WindowsFixture(
        None, installed=True, private_hop_observers=True, join=True, bind_host="0.0.0.0",
    )
    evidence = Path(os.environ["NEXUS_JOIN_EVIDENCE"]) / (
        adapter + "-" + join_case.replace(" ", "-") + "-" + str(fixture.process.pid)
    )
    evidence.mkdir(parents=True)
    source_root = Path(__file__).resolve().parents[1]
    sources = {
        "worktree_frontend": Path(daemon_frontend.__file__),
        "copied_frontend": fixture.overlay / "workflowy_mcp" / "daemon_frontend.py",
        "copied_server": fixture.overlay / "workflowy_mcp" / "server.py",
        "fixture_identity": fixture.overlay / "workflowy_mcp" / "_build_identity.py",
        "native_copy_harness": Path(__file__).with_name("http_frontend_native_harness.py"),
        "fixture_module": Path(__file__).with_name("http_frontend_fixture.py"),
    }
    (evidence / "native-source.json").write_text(json.dumps({
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source_root, text=True).strip(),
        "tree": subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=source_root, text=True).strip(),
        "launcher_interpreter": sys.executable, "base_interpreter": sys._base_executable,
        "fixture_interpreter": str(fixture.interpreter), "fixture_identity_is_synthetic": True,
        "companion_checkout": checkout, "companion_interpreter": interpreter,
        "files": {name: {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                  for name, path in sources.items()},
    }, indent=2), encoding="utf-8")
    config = fixture.root / "companion-join.json"
    config.write_text(json.dumps({
        "endpoint": f"http://{gateway}:{fixture.port}/mcp", "token": fixture.token,
        "adapter": adapter, "join_case": join_case,
    }), encoding="utf-8")
    config_wsl = "/mnt/" + str(config)[0].lower() + str(config)[2:].replace("\\", "/")
    try:
        result = subprocess.run([
            "wsl.exe", "--cd", checkout, "--exec", "env", "OC_PY=" + interpreter,
            "OC_NEXUS_JOIN_CONFIG=" + config_wsl,
            "bash", "scripts/run_tests.sh",
            "scripts/test_workflowy_invocation.py::test_external_nexus_private_not_sent_recovery", "-s",
        ], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
        (evidence / "companion.log").write_text(result.stdout + result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stdout + result.stderr + fixture.logs()
        observed = [json.loads(line) for line in (fixture.root / "private-events.jsonl").read_text().splitlines()]
        attempts = [row["carrier"] for row in observed if row["event"] == "public invocation attempt"]
        assert len({row["invocation_id"] for row in attempts}) == 1
        assert [row["intent"] for row in attempts] == (
            ["invoke", "invoke"] if join_case == "initial collision" else ["invoke", "recover", "recover"]
        )
        collisions = [row for row in observed if row["event"] == "join collision completed"]
        assert len(collisions) == 1
        collision = collisions[0]
        assert collision["native"]["winerror"] == 52 and collision["native"]["wsaerror"] == 10048
        assert collision["before"] == collision["after"]
        wire = collision["reply"]
        payloads = [line[5:].strip() for line in wire.splitlines() if line.startswith("data:")]
        error = json.loads(payloads[-1] if payloads else wire)["error"]
        assert error["code"] == -32603
        assert error["data"] == {"code": "upstream_not_sent", "outcome": "not_sent", "retryable": True}
        records = [json.loads(line) for line in (fixture.root / "private-requests.jsonl").read_text().splitlines()]
        assert len(records) == (1 if join_case == "initial collision" else 2)
        assert all(row["http_method"] == "POST" and row["path"] == "/mcp" for row in records)
        requests = [row["rpc"] for row in records]
        assert all(row["method"] == "tools/call" for row in requests)
        assert (fixture.root / "effects").read_text().splitlines() == ["effect"]
        assert {row["params"]["arguments"]["params"]["_nexus"]["invocation_id"] for row in requests} == {
            attempts[0]["invocation_id"],
        }
    finally:
        for name in ("private-events.jsonl", "private-requests.jsonl", "effects"):
            source = fixture.root / name
            if source.exists():
                shutil.copy2(source, evidence / name)
        (evidence / "native.log").write_text(fixture.logs(), encoding="utf-8")
        fixture.cleanup()
