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


import httpx2
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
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


class _ExecutionClient(ProxyClient):
    """Normalize connection-entry failures only; never catch or retry a send."""

    async def __aenter__(self):
        try:
            return await super().__aenter__()
        except MCPError:
            raise
        except _PROXY_TRANSPORT_ERRORS as exc:
            raise _proxy_upstream_error(exc) from exc


def _unbounded_http_client(**kwargs):
    kwargs["timeout"] = httpx2.Timeout(None)
    return httpx2.AsyncClient(**kwargs)


def execution_client_factory(url: str, token: str):
    """One fresh modern SDK execution connection, without a startup exchange."""
    def client():
        return _ExecutionClient(
            StreamableHttpTransport(
                url, headers={"Authorization": f"Bearer {token}"},
                httpx_client_factory=_unbounded_http_client,
            ),
            mode="2026-07-28", init_timeout=0, timeout=0,
        )
    return client


# @beacon[
#   id=daemon-frontend@FrontendExecutionTransform,
#   slice_labels=nexus-loading-flow,nexus--daemon,nexus--mcp-api,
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


@asynccontextmanager
async def _public_lifespan(_app):
    """No Workflowy client, cache, broker, guard, receipt store or work owner."""
    yield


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
    mcp.add_transform(FrontendExecutionTransform(client_factory))
    mcp.auth = StaticTokenVerifier(
        tokens={token: {"client_id": "workflowy-mcp-local-mesh", "scopes": []}},
    )
    return mcp
