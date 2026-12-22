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


class WindowsFixture:
    def __init__(self, root):
        from n06_harness import Scenario
        from workflowy_mcp.daemon_launch import launch_daemon
        self.scenario = Scenario.create()
        self.root = self.scenario.root / "frontend"
        self.root.mkdir()
        self.port = int(self.scenario.env["WORKFLOWY_MCP_HTTP_PORT"])
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.token = self.scenario.env["WORKFLOWY_MCP_BEARER"]
        self.env = {**os.environ, **self.scenario.env, "WORKFLOWY_MCP_HTTP_STATELESS": "",
                    "WORKFLOWY_LOG_DIR": str(self.root / "logs")}
        self.process = launch_daemon(
            sys._base_executable, sys.executable,
            [sys.executable, "-I", str(Path(__file__).with_name("http_frontend_fixture.py")), str(self.root)],
            cwd=str(Path(__file__).resolve().parents[1]), env=self.env,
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
            metadata = (await client.session.discover()).meta
        tools = await client.list_tools()
        resources = await client.list_resources()
        templates = await client.list_resource_templates()
        prompts = await client.list_prompts()
        await client.ping()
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
