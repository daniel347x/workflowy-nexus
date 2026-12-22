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


def configure_root(root, *, nested=False):
    global ROOT, NESTED
    ROOT, NESTED = Path(root), nested
    ROOT.mkdir(parents=True, exist_ok=True)
    assert os.environ["WORKFLOWY_API_KEY"] == "n06-fake-account-a"
    assert int(os.environ["WORKFLOWY_MCP_HTTP_PORT"]) not in (8765, 8766)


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
