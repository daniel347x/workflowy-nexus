# Public frontend to private execution

Tags: `nexus-private-hop`.
Supporting tags: `nexus-loading-flow`, `nexus--daemon`, `nexus--mcp-api`.
The logical daemon and native lifetime diagram is
[`nexus-daemon-http.md`](nexus-daemon-http.md).

## Current production path

This diagram describes `daemon_frontend.py` at commit
`3cd60b312fcd47ef22094c5f982f5fb5498f9c22`. It is current-state
documentation, not the proposed connection-pool repair.

```mermaid
flowchart TD
    Caller["Public MCP client"]
    subgraph Public["Separate public interpreter"]
        SDK["Real SDK app and public sessions"]
        Local["Local declarations, discovery and shared metadata read"]
        Transform["FrontendExecutionTransform"]
        Factory["execution_client_factory"]
        PerCall["Fresh _ExecutionClient and StreamableHttpTransport per operation"]
        HTTP["Fresh _unbounded_http_client and its own HTTPX pool"]
        Errors["_ExecutionClient normalization and FrontendProxyErrorMiddleware"]
        Controls["_install_control_forwarding: fresh HTTP client and pool per request"]
        Serve["run_public_frontend: serve and SDK lifespan drain"]
        Disarm["Terminal execution-job disarm"]
        SDK --> Local
        SDK --> Transform --> Factory --> PerCall --> HTTP
        PerCall --> Errors
        SDK --> Controls
        Serve --> Disarm
    end
    Backend["Private loopback SDK endpoint"]
    Execution["Sole execution owner: invocation lookup, admission, effects and receipts"]
    Caller --> SDK
    HTTP -->|"Modern operation POST; no initialize or catalog fetch"| Backend
    Controls -->|"GET or POST drain and restart; preserve body and reply"| Backend
    Backend --> Execution
    Errors -->|"Existing RPC code and message; no local not-sent data"| Caller
    PerCall -->|"SDK exit closes its HTTP client and pool"| Serve
    Execution -->|"EXITING publication, then planned-exit event"| Serve
```

`execution_client_factory` creates a fresh SDK client for each tool, resource
or prompt operation. It pins the private modern protocol, with initialization
and execution timers disabled. Exact-modern adoption performs no network
startup exchange. `StreamableHttpTransport.connect_session` creates and enters
a fresh HTTP client, installs its own session-response hook, then closes that
client at SDK exit. `_unbounded_http_client` sets all HTTP timeouts to `None`;
it supplies no transport, so each client owns a separate default HTTPX pool.
Serial operations therefore cannot reuse a pool across SDK contexts.

The control routes separately construct `httpx2.AsyncClient(timeout=None)` for
each request. Their HTTP forwarding preserves method, query, body, status and
end-to-end headers while filtering hop headers. They impose no new deadline,
admission rule or retry.

The SDK proxy owns per-operation forwarded headers, authentication and relay
context. The public interpreter executes no local business body. Lists and
discovery use the real public app and never fetch the private catalog.
`FrontendProxyErrorMiddleware` restores only an explicit `MCPError` cause of a
FastMCP tool-body wrapper; complete backend error results remain results.

## Error and shutdown ownership

`_ExecutionClient` normalizes proxy entry failures through FastMCP's existing
`_proxy_upstream_error`. Its operation-monitoring and teardown seams normalize
raw `httpx2.ConnectError` the same way, preserving an already received
`MCPError`. The resulting local connection error has numeric code `-32603`
and the existing connection-failure message, but no structured not-sent data.
The message itself is not evidence of whether an operation was sent.

The independent Windows reproduction identifies an outgoing initial-connect
tuple collision, not the incoming WinError 64 accept defect addressed by
`windows_accept.install_accept_retry`. That accept repair remains unchanged.

Planned shutdown is owned by `run_public_frontend`: uvicorn waits for accepted
responses; the SDK lifespan exits; the planned-exit waiter joins; output drains;
metadata and event handles close; then the execution-job handle is terminally
disarmed. `run_windows_execution` keeps the private endpoint alive until the
actual frontend process joins. No serving-lifetime private HTTP pool exists
in this current path. Unexpected process death retains reciprocal kernel Job
containment, without replay or a user-mode death watcher.

## Source anchors

- `daemon_frontend.py`: `_ExecutionClient`, `_unbounded_http_client`,
  `execution_client_factory`, `FrontendExecutionTransform`,
  `FrontendProxyErrorMiddleware`, `prepare_public_app`,
  `_install_control_forwarding`, `close_notification_streams`,
  `run_public_frontend`, `run_windows_execution`.
- Both supported library pairs create and close the HTTP client inside
  `StreamableHttpTransport.connect_session`: FastMCP 4.0.5 / MCP SDK 2.2.0,
  and FastMCP 4.2.10 / MCP SDK 2.4.0.
- The companion's current reader is documented separately in
  `opencode-companion/docs/architecture/opc-workflowy-recovery.md`.
