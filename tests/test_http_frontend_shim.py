"""Unchanged native and WSL stdio shims against a disposable public frontend."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from test_http_frontend_preload import WindowsFixture
from http_frontend_native_harness import observe_process, stamp
from workflowy_mcp.daemon_identity import DAEMON_META_KEY

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="real Windows frontend and WSL boundary")


async def catalog_and_effect(client, fixture, expected):
    daemon = client.initialize_result.meta[DAEMON_META_KEY]
    assert daemon == expected
    assert daemon["phase"] == "running"
    assert daemon["restart_path"] == "/mcp/_nexus/restart"
    assert len(await client.list_tools()) == 8
    assert [str(resource.uri) for resource in await client.list_resources()] == ["workflowy://outline"]
    assert await client.list_prompts() == []
    result = await client.call_tool_mcp("system", {"verb": "effect", "params": {}})
    assert result.structured_content["worker_pid"] == fixture.process.pid
    assert (fixture.root / "effects").read_text().splitlines() == ["effect"]
    return daemon


def native_transport(fixture, name):
    return StdioTransport(
        command=str(fixture.interpreter), args=["-m", "workflowy_mcp.shim"],
        env=fixture.env, cwd=str(fixture.root), keep_alive=False,
        log_file=fixture.root / (name + ".log"),
    )


def test_native_shim_replaces_disposable_installation_without_replaying():
    fixture = WindowsFixture(None, installed=True)
    old_public = None
    try:
        async def run():
            nonlocal old_public
            await fixture.wait_file("frontend.json")
            facts = json.loads((fixture.root / "frontend.json").read_text(encoding="utf-8"))
            old_public = observe_process(facts["public_pid"], facts["public_log"])
            expected = json.loads((fixture.root / "execution.json").read_text(encoding="utf-8"))["daemon"]
            async with Client(native_transport(fixture, "native-old-shim"), mode="legacy",
                              timeout=0, init_timeout=120) as client:
                before = await catalog_and_effect(client, fixture, expected)
            stamp(fixture.overlay, "b" * 40, 20)
            async with Client(native_transport(fixture, "native-upgraded-shim"), mode="legacy",
                              timeout=0, init_timeout=120) as client:
                after = client.initialize_result.meta[DAEMON_META_KEY]
                assert after["commit"] == "b" * 40
                assert after["instance_id"] != before["instance_id"]
                await asyncio.to_thread(fixture.wait_exit)
                assert fixture.process.poll() == 0
                assert old_public.poll() == 0
                # A real request after the shim's native replacement sees the
                # successor owner; the earlier effect was not sent again.
                result = await client.call_tool_mcp("system", {"verb": "ping", "params": {}})
                new_pid = result.structured_content["worker_pid"]
                assert new_pid != fixture.process.pid
                fixture.process.close()
                fixture.process = observe_process(new_pid, fixture.root / "logs" / f"workflowy-mcp-server-{new_pid}.log")
                assert (fixture.root / "effects").read_text().splitlines() == ["effect"]
        asyncio.run(run())
    finally:
        if old_public is not None:
            old_public.close()
        fixture.cleanup()


def test_wsl_attach_only_shim_observes_native_restart_and_both_exits():
    import httpx
    fixture = WindowsFixture(None, installed=True, bind_host="0.0.0.0")
    public = None
    try:
        route = subprocess.run(
            ["wsl.exe", "--exec", "ip", "-4", "route", "show", "default"],
            capture_output=True, text=True, check=True, timeout=30,
        ).stdout.split()
        gateway = route[route.index("via") + 1]
        # This interpreter is the worktree's own ext4 test environment, never
        # an installed live daemon or a new Linux full-server fallback.
        python = "/home/daniel347x/.cache/wnmt-tests/fz1jv9-t1b/.venv/bin/python"
        args = ["--exec", "env",
                "WORKFLOWY_MCP_HTTP_DIAL_HOST=" + gateway,
                "WORKFLOWY_MCP_HTTP_PORT=" + str(fixture.port),
                "WORKFLOWY_MCP_HTTP_PATH=/mcp",
                "WORKFLOWY_MCP_BEARER=" + fixture.token,
                "WORKFLOWY_BROKER_TOKEN=" + fixture.token,
                "WORKFLOWY_MCP_SHIM_CALL_TIMEOUT_S=0",
                "NO_PROXY=" + gateway + ",127.0.0.1,localhost",
                python, "-m", "workflowy_mcp.shim"]
        transport = StdioTransport(
            command="wsl.exe", args=args, env=fixture.env, keep_alive=False,
            log_file=fixture.root / "wsl-shim.log",
        )
        async def run():
            nonlocal public
            await fixture.wait_file("frontend.json")
            facts = json.loads((fixture.root / "frontend.json").read_text(encoding="utf-8"))
            public = observe_process(facts["public_pid"], facts["public_log"])
            expected = json.loads((fixture.root / "execution.json").read_text(encoding="utf-8"))["daemon"]
            async with Client(transport, mode="legacy", timeout=0, init_timeout=120) as client:
                before = await catalog_and_effect(client, fixture, expected)
                from workflowy_mcp.shim import SHIM_META_KEY
                assert client.initialize_result.meta[SHIM_META_KEY]["replacement_capable"] is False
                async with fixture.client() as direct:
                    block = asyncio.create_task(direct.call_tool_mcp("system", {"verb": "block", "params": {}}))
                    await fixture.wait_file("effect-started")
                    stamp(fixture.overlay, "b" * 40, 20)
                    async def native_replacement():
                        async with Client(native_transport(fixture, "native-replacement"), mode="legacy",
                                          timeout=0, init_timeout=120) as upgraded:
                            assert upgraded.initialize_result.meta[DAEMON_META_KEY]["commit"] == "b" * 40
                            reply = await upgraded.call_tool_mcp("system", {"verb": "ping", "params": {}})
                            return reply.structured_content["worker_pid"]
                    replacement = asyncio.create_task(native_replacement())
                    # The incapable WSL participant deliberately waits for a
                    # native participant's successor, rather than starting one.
                    # Observe the real controller cut while admitted work holds.
                    async with httpx.AsyncClient(timeout=10) as control:
                        deadline = time.monotonic() + 30
                        while True:
                            reply = (await control.get(
                                fixture.url + "/_nexus/restart",
                                headers={"Authorization": "Bearer " + fixture.token},
                            )).json()
                            if reply["phase"] == "draining":
                                break
                            if replacement.done():
                                replacement.result()
                            assert time.monotonic() < deadline
                            await asyncio.sleep(0.02)
                    observation = asyncio.create_task(client.call_tool_mcp("system", {"verb": "ping", "params": {}}))
                    await asyncio.sleep(0.1)
                    (fixture.root / "release-effect").touch()
                    await block
                    new_pid = await asyncio.wait_for(replacement, 120)
                    result = await asyncio.wait_for(observation, 60)
                    assert not result.is_error
                    assert result.structured_content["worker_pid"] == new_pid
                await asyncio.to_thread(fixture.wait_exit)
                assert fixture.process.poll() == 0
                assert public.poll() == 0
                assert (fixture.root / "effects").read_text().splitlines() == ["effect"]
                fixture.process.close()
                fixture.process = observe_process(new_pid, fixture.root / "logs" / f"workflowy-mcp-server-{new_pid}.log")
        asyncio.run(run())
    finally:
        if public is not None:
            public.close()
        fixture.cleanup()
