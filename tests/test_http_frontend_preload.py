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
