"""Public Windows HTTP role of the existing NEXUS app, not another catalog.

The module entry reads its bootstrap and adopts the launcher's PID-bound output
before importing any third-party or server code. Ordinary imports expose the
SDK execution transform and role wiring for shared-logic tests.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import sys
from contextlib import asynccontextmanager
from functools import partial


def main() -> int:
    import argparse
    from .daemon_launch import _WindowsAPI

    parser = argparse.ArgumentParser(description="Serve the public NEXUS SDK app.")
    parser.add_argument("--bootstrap-handle", type=int, required=True)
    args = parser.parse_args()
    kernel = _WindowsAPI()
    kernel.noninheritable(args.bootstrap_handle)
    try:
        payload = json.loads(kernel.read_pipe(args.bootstrap_handle))
    finally:
        kernel.close(args.bootstrap_handle)
    for handle in payload["handles"].values():
        kernel.noninheritable(handle)
    kernel.clear_standard_inheritance()

    # This is the first non-stdlib import. Each process owns its own facade,
    # queue and file worker over its already-bound native output destination.
    from .daemon_output import install_daemon_output
    install_daemon_output()
    from .daemon_frontend import run_public_frontend
    asyncio.run(run_public_frontend(payload))
    return 0


# Under -m, adopt output above before loading the canonical SDK implementation
# below. Package __init__ is lazy; importing daemon_launch is stdlib-only.
if __name__ == "__main__":
    raise SystemExit(main())


import anyio
import httpx2
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.server.middleware import Middleware
from fastmcp.exceptions import FastMCPError
from fastmcp.server.providers.proxy import (
    ProxyClient,
    ProxyPrompt,
    ProxyResource,
    ProxyTool,
    _PROXY_TRANSPORT_ERRORS,
    _proxy_upstream_error,
)
from fastmcp.server.transforms import Transform
from mcp.shared.exceptions import MCPError

from .beacon_text import BeaconFindingsTextMiddleware
from .daemon_lifecycle import DaemonLifecycleMiddleware, DaemonMetadataMiddleware
from .invocations import (
    InvocationAdvertisementMiddleware,
    InvocationLookupMiddleware,
    InvocationRetentionMiddleware,
)


# @beacon[
#   id=daemon-frontend@ExecutionClient,
#   slice_labels=nexus-private-hop,
#   kind=ast,
#   comment=Fresh per-operation SDK context preserves received errors and marks only its own raw initial-connect failure with structured not-sent data; joins its SDK teardown without closing the shared pool.,
# ]
class _ExecutionClient(ProxyClient):
    """Own one operation's SDK cleanup and positively local initial-connect error."""

    async def __aenter__(self):
        try:
            return await super().__aenter__()
        except MCPError:
            raise
        except httpx2.ConnectError as exc:
            raise _not_sent_connect_error(exc) from exc
        except _PROXY_TRANSPORT_ERRORS as exc:
            raise _proxy_upstream_error(exc) from exc

    async def _await_with_session_monitoring(self, operation):
        # Exact-modern entry adopts a self-contained session without network
        # I/O. Connection establishment therefore happens on the first POST,
        # inside this SDK seam shared by tool/resource/prompt proxies. A
        # ConnectError is before-send; read/write/protocol failures are NOT.
        try:
            return await super()._await_with_session_monitoring(operation)
        except MCPError:
            raise
        except httpx2.ConnectError as exc:
            raise _not_sent_connect_error(exc) from exc

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        # SDK teardown can re-raise its session task's original connection
        # failure after monitoring has already surfaced the normalized error.
        # Preserve that same pre-send classification, without touching any
        # read/write failure or received backend MCPError.
        try:
            with anyio.CancelScope(shield=True):
                try:
                    return await super().__aexit__(exc_type, exc_val, exc_tb)
                finally:
                    # The same per-client SDK lock completes resource cleanup
                    # even if a native cancellation interrupted its first wait.
                    # No sibling session or raw transport is owned here.
                    await self.close()
        except MCPError:
            raise
        except httpx2.ConnectError as exc:
            raise _not_sent_connect_error(exc) from exc


def _not_sent_connect_error(exc: httpx2.ConnectError) -> MCPError:
    """Preserve FastMCP's code/message; describe only this never-sent attempt."""
    normalized = _proxy_upstream_error(exc)
    return MCPError(
        code=normalized.code, message=normalized.message,
        data={"code": "upstream_not_sent", "outcome": "not_sent", "retryable": True},
    )


# @beacon[
#   id=daemon-frontend@BorrowedTransport,
#   slice_labels=nexus-private-hop,
#   kind=ast,
#   comment=Borrows the serving owner's raw private HTTP transport without owning its close; forwards requests and response streams unchanged.,
# ]
class _BorrowedTransport(httpx2.AsyncBaseTransport):
    """Only the serving scope enters and closes the raw HTTP transport."""

    def __init__(self, transport):
        self._transport = transport

    async def handle_async_request(self, request):
        return await self._transport.handle_async_request(request)

    async def aclose(self):
        pass


# @beacon[
#   id=daemon-frontend@unbounded_http_client,
#   slice_labels=nexus-private-hop,
#   kind=ast,
#   comment=Creates a fresh unbounded HTTP client with isolated headers auth cookies and hooks over a non-owning private transport borrow.,
# ]
def _unbounded_http_client(*, transport, **kwargs):
    kwargs["timeout"] = httpx2.Timeout(None)
    kwargs["transport"] = _BorrowedTransport(transport)
    return httpx2.AsyncClient(**kwargs)


# @beacon[
#   id=daemon-frontend@execution_client_factory,
#   slice_labels=nexus-private-hop,
#   kind=ast,
#   comment=Creates a fresh modern SDK context for each execution operation over the supplied borrowed HTTP factory; no initialize catalog fetch or shared session.,
# ]
def execution_client_factory(url: str, token: str, *, httpx_client_factory):
    """One fresh modern SDK context over an explicitly borrowed raw transport."""
    def client():
        return _ExecutionClient(
            StreamableHttpTransport(
                url, headers={"authorization": f"Bearer {token}"},
                httpx_client_factory=httpx_client_factory,
            ),
            mode="2026-07-28", init_timeout=0, timeout=0,
        )
    return client


# @beacon[
#   id=daemon-frontend@FrontendExecutionTransform,
#   slice_labels=nexus-loading-flow,nexus--daemon,nexus--mcp-api,nexus-private-hop,
#   kind=ast,
#   comment=Lists retain the actual local declarations and transforms; execution lookups replace resolved components with SDK proxies over fresh private clients. Declared factory signatures select upstream identity at both supported dependency versions; no local business body or catalog fetch runs.,
# ]
class FrontendExecutionTransform(Transform):
    """Substitute execution, not declarations or SDK validation/session policy."""

    def __init__(self, client_factory):
        self._client_factory = client_factory
        # Capability selection is made once, not by probing a call and retrying.
        self._factories = {}
        for kind, factory in (
            ("tool", ProxyTool.from_mcp_tool),
            ("resource", ProxyResource.from_mcp_resource),
            ("prompt", ProxyPrompt.from_mcp_prompt),
        ):
            options = {"identity": "upstream"} if "identity" in inspect.signature(factory).parameters else {}
            self._factories[kind] = (factory, options)

    def _proxy(self, kind, declaration):
        factory, options = self._factories[kind]
        return factory(self._client_factory, declaration, **options)

    async def get_tool(self, name, call_next, *, version=None):
        tool = await call_next(name, version=version)
        return self._proxy("tool", tool.to_mcp_tool()) if tool is not None else None

    async def get_resource(self, uri, call_next, *, version=None):
        resource = await call_next(uri, version=version)
        return self._proxy("resource", resource.to_mcp_resource()) if resource is not None else None

    async def get_prompt(self, name, call_next, *, version=None):
        prompt = await call_next(name, version=version)
        return self._proxy("prompt", prompt.to_mcp_prompt()) if prompt is not None else None


# @beacon[
#   id=daemon-frontend@FrontendProxyErrorMiddleware,
#   slice_labels=nexus-loading-flow,nexus--daemon,nexus--mcp-api,nexus-private-hop,
#   kind=ast,
#   comment=Public-only SDK adapter restores an original MCPError only from the explicit cause of FastMCP's tool-body wrapper. Backend isError results and every other failure pass unchanged; resource and prompt bodies already preserve MCPError and gain no relay hook.,
# ]
class FrontendProxyErrorMiddleware(Middleware):
    """Preserve typed proxy errors outside FastMCP's tool-body masking seam."""

    async def on_call_tool(self, context, call_next):
        try:
            return await call_next(context)
        except FastMCPError as exc:
            if isinstance(exc.__cause__, MCPError):
                raise exc.__cause__ from None
            raise


@asynccontextmanager
async def _public_lifespan(_app):
    """No Workflowy client, cache, broker, guard, receipt store or work owner."""
    yield


# @beacon[
#   id=daemon-frontend@prepare_public_app,
#   slice_labels=nexus-private-hop,
#   kind=ast,
#   comment=Wires the explicit public role onto the existing eager app before SDK startup using metadata-only middleware and execution proxies. It creates no Workflowy client cache receipt store or local execution owner.,
# ]
def prepare_public_app(mcp, *, metadata, client_factory, token: str):
    """Wire the explicitly selected public role before any SDK lifespan entry."""
    mcp._lifespan = _public_lifespan
    middleware = []
    for item in mcp.middleware:
        if isinstance(item, InvocationLookupMiddleware):
            middleware.append(InvocationAdvertisementMiddleware())
        elif isinstance(item, DaemonLifecycleMiddleware):
            middleware.append(DaemonMetadataMiddleware(metadata))
        elif not isinstance(item, (InvocationRetentionMiddleware, BeaconFindingsTextMiddleware)):
            middleware.append(item)
    mcp.middleware = middleware
    mcp.add_middleware(FrontendProxyErrorMiddleware())
    mcp.add_transform(FrontendExecutionTransform(client_factory))
    mcp.auth = StaticTokenVerifier(
        tokens={token: {"client_id": "workflowy-mcp-local-mesh", "scopes": []}},
    )
    return mcp


# @beacon[
#   id=daemon-frontend@close_notification_streams,
#   slice_labels=nexus-loading-flow,nexus--daemon,nexus--mcp-api,
#   kind=ast,
#   comment=The one planned-drain SDK close seam ends real standalone legacy GET streams and the modern ListenHandler; accepted POST delivery and final SDK teardown retain uvicorn's unbounded task wait in each serving role.,
# ]
def close_notification_streams(app, path: str):
    """Extract the existing SDK close implementation; do not close reply transports."""
    for route in app.routes:
        if getattr(route, "path", None) != path:
            continue
        endpoint = route.endpoint
        while not hasattr(endpoint, "session_manager"):
            endpoint = endpoint.app
        manager = endpoint.session_manager
        for transport in list(manager._server_instances.values()):
            transport.close_standalone_sse_stream()
        listen_entry = manager.app.get_request_handler("subscriptions/listen")
        if listen_entry is not None:
            listen_entry.handler.close()


# @beacon[
#   id=daemon-frontend@install_control_forwarding,
#   slice_labels=nexus-private-hop,
#   kind=ast,
#   comment=Forwards unchanged drain and restart HTTP requests through fresh clients borrowing the serving owner's same private transport; no retry or fabricated success.,
# ]
def _install_control_forwarding(mcp, private_url: str, path: str, *, httpx_client_factory):
    from starlette.responses import Response
    # These are HTTP hop headers, not additional auth or origin policy.
    hop_headers = {"host", "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
                   "te", "trailer", "transfer-encoding", "upgrade", "content-length"}

    @mcp.custom_route(path.rstrip("/") + "/_nexus/restart", methods=["GET", "POST"])
    @mcp.custom_route(path.rstrip("/") + "/_nexus/drain", methods=["GET", "POST"])
    async def control(request):
        suffix = request.url.path[len(path.rstrip("/")):]
        async with httpx_client_factory() as client:
            response = await client.request(
                request.method, private_url.rstrip("/") + suffix,
                params=request.query_params, content=await request.body(),
                headers={key: value for key, value in request.headers.items() if key.lower() not in hop_headers},
            )
        return Response(
            response.content, status_code=response.status_code,
            headers={key: value for key, value in response.headers.items()
                     if key.lower() not in hop_headers | {"content-encoding"}},
        )


# @beacon[
#   id=daemon-frontend@run_public_frontend,
#   slice_labels=nexus-loading-flow,nexus--daemon,nexus--mcp-api,nexus-private-hop,
#   kind=ast,
#   comment=Owns the one private transport through accepted-response and SDK teardown drain; closes it before the existing terminal execution-job disarm.,
# ]
async def run_public_frontend(payload):
    """No execution lifespan, death watcher, retry, heartbeat or session-ID map."""
    import threading
    import fastmcp
    import uvicorn
    from fastmcp.server.mixins.transport import _resolve_allowed_hosts_for_run
    from fastmcp.utilities.logging import temporary_log_level
    from sse_starlette.sse import AppStatus

    from . import server as declarations
    from .daemon_launch import _WindowsAPI
    from .daemon_lifecycle import SharedDaemonMetadata
    from .daemon_output import current_output_owner, uvicorn_log_config
    from .windows_accept import install_accept_retry

    if payload["role"] != "public":
        raise ValueError("the frontend bootstrap requires the explicit public role")
    handles = payload["handles"]
    kernel = _WindowsAPI()
    metadata = SharedDaemonMetadata.from_handles(payload["identity"], handles["metadata"], handles["semaphore"])
    options = payload["public_options"]
    path, host, port = options["path"], options["host"], options["port"]
    async with httpx2.AsyncHTTPTransport(
        retries=0, http1=True, http2=False,
        limits=httpx2.Limits(
            max_connections=None, max_keepalive_connections=None, keepalive_expiry=5.0,
        ),
    ) as transport:
        httpx_client_factory = partial(_unbounded_http_client, transport=transport)
        mcp = prepare_public_app(
            declarations.mcp, metadata=metadata, token=payload["token"],
            client_factory=execution_client_factory(
                payload["private_url"], payload["token"], httpx_client_factory=httpx_client_factory,
            ),
        )
        _install_control_forwarding(
            mcp, payload["private_url"], path, httpx_client_factory=httpx_client_factory,
        )
        loop = asyncio.get_running_loop()
        install_accept_retry(loop)
        protection = fastmcp.settings.http_host_origin_protection
        resolved_hosts = _resolve_allowed_hosts_for_run(
            host=host, host_origin_protection=protection, allowed_hosts=options.get("allowed_hosts"),
            configured_allowed_hosts=fastmcp.settings.http_allowed_hosts,
        )
        app = mcp.http_app(
            path=path, transport="http", stateless_http=options.get("stateless_http"),
            host_origin_protection=protection, allowed_hosts=resolved_hosts,
        )
        planned = False

        class PublicServer(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets=sockets)
                if self.started:
                    kernel.set_event(handles["listener_ready"])

            async def _wait_tasks_to_complete(self):
                if planned:
                    close_notification_streams(app, path)
                await super()._wait_tasks_to_complete()

        config = uvicorn.Config(
            app, host=host, port=port, log_level="debug", log_config=uvicorn_log_config(),
            lifespan="on", timeout_graceful_shutdown=None, ws="websockets-sansio",
        )
        http_server = PublicServer(config)

        def request_exit():
            nonlocal planned
            # The event is a wake only; the sole phase fact was published before it.
            if metadata.metadata()["phase"] != "exiting":
                raise RuntimeError("planned frontend exit did not follow EXITING publication")
            planned = True
            AppStatus.disable_automatic_graceful_drain()
            http_server.should_exit = True

        def wait_planned_exit():
            kernel.wait(handles["planned_exit"])
            loop.call_soon_threadsafe(request_exit)

        # A one-shot native event wait, not a continuing health/death observer.
        # On an unplanned serving failure this daemon thread ends with the process;
        # asyncio.run must not wait forever for a blocked default-executor future.
        waiter = threading.Thread(target=wait_planned_exit, name="nexus-planned-exit", daemon=True)
        waiter.start()
        with temporary_log_level(None):
            async with mcp._lifespan_manager():
                await http_server.serve()
    if not planned:
        raise RuntimeError("public frontend stopped without completing a planned drain")
    await asyncio.to_thread(waiter.join)
    owner = current_output_owner()
    if owner is not None:
        await asyncio.to_thread(owner.drain)
    metadata.close()
    kernel.close(handles["planned_exit"])
    kernel.close(handles["listener_ready"])
    # Terminal disarm, never an exception/finally cleanup: all SDK serving,
    # readers, accepted replies and the one-shot waiter have finished now.
    kernel.configure_job(handles["execution_job"], kill_on_close=False)
    kernel.close(handles["execution_job"])


# @beacon[
#   id=daemon-frontend@run_windows_execution,
#   slice_labels=nexus-loading-flow,nexus--daemon,nexus--mcp-api,nexus-private-hop,
#   kind=ast,
#   comment=Windows logical runner keeps the sole full execution lifespan on its private kernel-bound socket, constructs the reciprocal public interpreter off-loop, and releases successor recovery only after listener readiness. Planned exit joins the actual public process before stopping the private SDK and releasing execution ownership.,
# ]
async def run_windows_execution(mcp, *, token, host, port, path, allowed_hosts=None, stateless_http=None):
    """One guarded execution lifespan, private SDK bind and joined public child."""
    import socket
    import uvicorn
    from fastmcp.utilities.logging import temporary_log_level
    from sse_starlette.sse import AppStatus

    from .daemon_launch import launch_public_frontend
    from .daemon_lifecycle import active_lifecycle, install_daemon_control_routes
    from .daemon_output import current_output_owner, uvicorn_log_config
    from .windows_accept import install_accept_retry

    install_accept_retry(asyncio.get_running_loop())
    # Explicit runner-to-lifespan construction inputs, never inferred role.
    mcp._nexus_shared_metadata = True
    mcp._nexus_listener_ready = asyncio.Event()
    install_daemon_control_routes(mcp, token, path.rstrip("/") + "/_nexus/restart")
    app = mcp.http_app(
        path=path, transport="http", stateless_http=stateless_http,
        host_origin_protection=False,
    )
    frontend = None
    join_task = None
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        sock.setblocking(False)
        private_port = sock.getsockname()[1]
        with temporary_log_level(None):
            async with mcp._lifespan_manager():
                controller = active_lifecycle()
                if controller is None:
                    raise RuntimeError("the Windows HTTP execution lifespan did not install its controller")

                class ExecutionServer(uvicorn.Server):
                    async def startup(self, sockets=None):
                        nonlocal frontend
                        await super().startup(sockets=sockets)
                        if not self.started:
                            return
                        frontend = await asyncio.to_thread(
                            launch_public_frontend, controller.shared_metadata,
                            private_url=f"http://127.0.0.1:{private_port}{path}",
                            token=token, public_options={
                                "host": host, "port": port, "path": path,
                                "allowed_hosts": allowed_hosts, "stateless_http": stateless_http,
                            },
                        )
                        def planned_exit():
                            nonlocal join_task
                            frontend.request_planned_exit()
                            async def join_then_stop():
                                await asyncio.to_thread(frontend.join)
                                AppStatus.disable_automatic_graceful_drain()
                                http_server.should_exit = True
                            join_task = asyncio.create_task(join_then_stop(), name="nexus-public-join")
                        controller.set_exit_callback(planned_exit)
                        mcp._nexus_listener_ready.set()

                    async def _wait_tasks_to_complete(self):
                        if controller.phase == "exiting":
                            close_notification_streams(app, path)
                        await super()._wait_tasks_to_complete()

                config = uvicorn.Config(
                    app, host="127.0.0.1", port=private_port, log_level="debug",
                    log_config=uvicorn_log_config(), lifespan="on",
                    timeout_graceful_shutdown=None, ws="websockets-sansio",
                )
                http_server = ExecutionServer(config)

                await http_server.serve(sockets=[sock])
                if join_task is not None:
                    await join_task
    finally:
        sock.close()
        if frontend is not None:
            frontend.close()
        owner = current_output_owner()
        if owner is not None:
            await asyncio.to_thread(owner.drain)
