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
        prepare_public_app(
            app, metadata=SharedDaemonMetadata({}, 3600),
            client_factory=execution_client_factory(f"http://127.0.0.1:{port}/mcp", "fixture"),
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
        self.token = "private-hop-fixture"

    async def __aenter__(self):
        import httpx2
        import uvicorn
        from uvicorn.protocols.http.h11_impl import H11Protocol
        from workflowy_mcp import daemon_frontend as frontend
        from fastmcp.client.transports import StreamableHttpTransport

        fixture = self
        self.backend = FastMCP("private execution fixture")
        self.public = FastMCP("public declaration fixture")

        @self.backend.tool()
        async def effect(label: str) -> dict:
            self.effects.append(label)
            return {"label": label}

        @self.public.tool()
        async def effect(label: str) -> dict:
            raise AssertionError("The public interpreter ran a business body.")

        class ObservedProtocol(H11Protocol):
            def connection_made(self, transport):
                fixture.connections.append(transport.get_extra_info("peername"))
                super().connection_made(transport)

        private_app = self.backend.http_app(path="/mcp", stateless_http=True)

        async def observed_app(scope, receive, send):
            if scope["type"] == "http":
                self.requests.append({
                    "method": scope["method"], "client": scope.get("client"),
                    "headers": dict(scope["headers"]),
                })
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
        self.original_http_factory = frontend._unbounded_http_client

        def http_factory(**kwargs):
            client = self.original_http_factory(**kwargs)
            self.http_clients.append(client)
            return client

        # Before the ownership refactor the production factory obtains this
        # function directly. G1 replaces this temporary test wiring with its
        # required explicit borrowed factory argument, not an unpooled fallback.
        frontend._unbounded_http_client = http_factory
        factory = frontend.execution_client_factory(self.private_url, self.token)

        def recorded_factory():
            client = factory()
            self.sdk_clients.append(client)
            return client

        self.factory = recorded_factory
        self.metadata = SharedDaemonMetadata({}, 3600)
        prepare_public_app(
            self.public, metadata=self.metadata, client_factory=self.factory, token=self.token,
        )
        address = await serve(self.public.http_app(path="/mcp", stateless_http=True))
        self.url = f"http://127.0.0.1:{address[1]}/mcp"
        self.client = Client(StreamableHttpTransport(
            self.url, headers={"authorization": "Bearer " + self.token},
        ), mode="2026-07-28", init_timeout=0, timeout=0)
        return self

    async def __aexit__(self, *exc):
        from workflowy_mcp import daemon_frontend as frontend
        frontend._unbounded_http_client = self.original_http_factory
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


class WindowsFixture:
    def __init__(self, root, *, stateless=False, single=False, nested=False, installed=False,
                 start_script=False, bind_host="127.0.0.1"):
        from n06_harness import Scenario
        from workflowy_mcp.daemon_launch import launch_daemon
        self.scenario = Scenario.create()
        self.root = self.scenario.root / "frontend"
        self.root.mkdir()
        self.port = int(self.scenario.env["WORKFLOWY_MCP_HTTP_PORT"])
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.token = self.scenario.env["WORKFLOWY_MCP_BEARER"]
        self.env = {**os.environ, **self.scenario.env, "WORKFLOWY_MCP_HTTP_STATELESS": "1" if stateless else "",
                    "WORKFLOWY_LOG_DIR": str(self.root / "logs"), "WORKFLOWY_MCP_HTTP_HOST": bind_host}
        self.interpreter = Path(sys.executable)
        self.overlay = self.deployment = None
        if installed:
            from http_frontend_native_harness import make_installation
            self.interpreter, self.overlay, self.deployment = make_installation(self.root, nested=nested)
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
