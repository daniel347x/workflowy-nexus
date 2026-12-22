# Public frontend to private execution

Tags: `nexus-private-hop`.
Supporting tags: `nexus-loading-flow`, `nexus--daemon`, `nexus--mcp-api`.
The logical daemon and native lifetime diagram is
[`nexus-daemon-http.md`](nexus-daemon-http.md).

## Current production path

The separate public interpreter retains local SDK discovery and fresh
per-operation protocol state. Only its raw private HTTP transport is shared.

```mermaid
flowchart TD
    Caller["Public MCP client"]
    subgraph Public["Separate public interpreter"]
        SDK["Real SDK app and public sessions"]
        Local["Local declarations, discovery and shared metadata read"]
        Transform["Unchanged execution lookup transform"]
        PerCall["Fresh SDK session, HTTP client, cookies, hooks and relay context"]
        Borrow["Per-client non-owning transport adapter"]
        Pool["One serving-lifetime private HTTP transport pool; no aggregate cap"]
        Controls["Fresh control HTTP clients through the same borrowed factory"]
        Normalize["Own raw initial ConnectError only; existing code and message plus data"]
        Relay["Existing typed tool error relay"]
        SDK --> Local
        SDK --> Transform --> PerCall --> Borrow --> Pool
        SDK --> Controls --> Borrow
        PerCall --> Normalize --> Relay
    end
    Private["Private loopback SDK execution endpoint"]
    Work["One execution and receipt owner"]
    Caller --> SDK
    Pool -->|"No startup exchange; operation or control request"| Private --> Work
    Relay -->|"upstream_not_sent for this never-sent attempt only"| Caller
    Drain["Accepted responses and per-operation SDK exits, then public SDK lifespan return"]
    Close["Serving owner closes the raw pool"]
    Disarm["Existing terminal job disarm and frontend exit"]
    Join["Execution joins actual frontend, then stops private endpoint"]
    SDK --> Drain --> Close --> Disarm --> Join
```

`execution_client_factory` creates a fresh SDK client for each tool, resource
or prompt operation. It pins the private modern protocol, with initialization
and execution timers disabled. Exact-modern adoption performs no network
startup exchange. `StreamableHttpTransport.connect_session` creates and enters
a fresh HTTP client, installs its own session-response hook, then closes that
client at SDK exit. `_unbounded_http_client` creates a fresh non-closing
`_BorrowedTransport` over the serving owner's transport and sets all HTTP
timeouts to `None`. Headers, auth, cookies, hooks, capabilities and relay
context remain client-local; the raw pool owns sockets and scheduling only.
Serial operations reuse TCP connections without sharing SDK sessions.

The control routes require the same borrowed HTTP factory as execution.
Each request still gets a fresh client. Forwarding preserves method, query,
body, status and end-to-end headers while filtering hop headers. The SDK's
redirect option remains client-local; controls retain their existing default.
Neither path adds a retry, deadline or admission rule.

`run_public_frontend` owns exactly one `AsyncHTTPTransport`, with `retries=0`,
HTTP/1 enabled, HTTP/2 disabled, and both connection-count limits `None`.
The existing HTTPX idle expiry remains 5 seconds. No optional unpooled
factory path, shared `AsyncClient`, shared `ProxyClient` or session map remains.

The SDK proxy owns per-operation forwarded headers, authentication and relay
context. The public interpreter executes no local business body. Lists and
discovery use the real public app and never fetch the private catalog.
`FrontendProxyErrorMiddleware` restores only an explicit `MCPError` cause of a
FastMCP tool-body wrapper; complete backend error results remain results.

## Error and shutdown ownership

`_ExecutionClient` normalizes proxy entry failures through FastMCP's existing
`_proxy_upstream_error`. Its operation-monitoring and teardown seams normalize
raw `httpx2.ConnectError`, preserving an already received `MCPError` first.
`_not_sent_connect_error` retains the existing normalized numeric code and
message and adds exactly:

```json
{"code": "upstream_not_sent", "outcome": "not_sent", "retryable": true}
```

This fact belongs only to the fresh exact-modern operation's local initial
connect, before HTTP Core writes the operation POST. No current registered
input-required continuation producer adds another private exchange. A changed
producer, protocol or SDK error seam requires targeted revalidation. Received
errors and results, read/write/protocol loss and SSE resumption are not new
not-sent evidence. No cause, error prose, log, missing receipt or port scan
supplies production send state, and the frontend never replays an operation.

The independent Windows reproduction identifies an outgoing initial-connect
tuple collision, not the incoming WinError 64 accept defect addressed by
`windows_accept.install_accept_retry`. That accept repair remains unchanged.

Planned shutdown is owned by `run_public_frontend`: uvicorn waits for accepted
responses and each operation's shielded SDK exit and `Client.close()` complete;
the public SDK lifespan exits; the owner closes the pool; the planned-exit
waiter joins; output drains; metadata and event handles close; then the
execution-job handle is terminally disarmed. An already inert,
identity-guarded SDK stopper Task need not be explicitly joined.
`run_windows_execution` keeps the private endpoint alive until the actual
frontend process joins. Startup or unplanned serving exceptions unwind the
pool but never reach normal terminal disarm. Unexpected process death retains
reciprocal kernel Job containment, without replay or a user-mode death watcher.

## Source anchors

- `daemon_frontend.py`: `_ExecutionClient`, `_not_sent_connect_error`,
  `_BorrowedTransport`, `_unbounded_http_client`,
  `execution_client_factory`, `FrontendExecutionTransform`,
  `FrontendProxyErrorMiddleware`, `prepare_public_app`,
  `_install_control_forwarding`, `close_notification_streams`,
  `run_public_frontend`, `run_windows_execution`.
- Both supported library pairs create and close the HTTP client inside
  `StreamableHttpTransport.connect_session`: FastMCP 4.0.5 / MCP SDK 2.2.0,
  and FastMCP 4.2.10 / MCP SDK 2.4.0.
- The companion's single structured error reader and sticky recovery are documented in
  `opencode-companion/docs/architecture/opc-workflowy-recovery.md`.
