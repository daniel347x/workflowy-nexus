# Daemon HTTP, startup negotiation and the stdio shim

Tags: `nexus-loading-flow`, `nexus--daemon`, `nexus--mcp-api`.
Supporting slices: `carto-refresh`, `ra-carto-jobs`, `ra-workflowy-cache`,
`carto-governance`, `nexus--broker`, `mci`.

## Windows HTTP: one logical daemon, two interpreters

The native execution process remains the only Workflowy client, cache, writer
guard and broker peer. Its public SDK transport runs in a separate interpreter
and GIL. The execution process listens only on an actual kernel-assigned
loopback endpoint; its bound address is passed once at bootstrap, not rediscovered.

```mermaid
flowchart TD
    Clients["Antigravity / Neon, Claude Code, OpenCode"]
    Stdio["native or WSL stdio host -> unchanged shim"]
    subgraph Front["Public frontend process; separate interpreter and GIL"]
        HTTP["same public URL / bearer / host policy"]
        SDK["real FastMCP app and SDK session manager"]
        Discover["legacy initialize / initialized<br/>modern discover<br/>all catalog lists / ping"]
        Catalog["one shared declaration source<br/>actual providers / transforms / dereference"]
        Meta["metadata-only hooks<br/>SharedDaemonMetadata.metadata()"]
        Streams["legacy GET / DELETE<br/>modern subscriptions/listen"]
        Forward["execution lookup transform<br/>SDK ProxyTool / ProxyResource / ProxyPrompt"]
        HTTP --> SDK
        SDK --> Discover --> Catalog
        Discover --> Meta
        SDK --> Streams
        SDK --> Forward
    end
    subgraph Exec["Existing execution process; one client, cache, writer and broker peer"]
        Private["private loopback SDK execution endpoint<br/>modern per-request interface"]
        Pipeline["invocation lookup -> lifecycle admission<br/>retention -> Beacon text -> existing handlers"]
        Control["existing drain / restart controller"]
        State["single controller-owned shared metadata record"]
        Work["jobs / views / cache publication / broker"]
        Threads["existing run_carto_cpu and _data_worker"]
        Private --> Pipeline --> Work --> Threads
        Private --> Control
        Control -->|"actual phase writes"| State
    end
    Clients --> HTTP
    Stdio --> HTTP
    Meta -->|"direct coherent read, not worker RPC"| State
    Forward -->|"fresh SDK execution client; no public session-ID map"| Private
    HTTP -->|"unchanged control requests"| Control
    Control -->|"publish EXITING, then event; close streams and join child"| Streams
    Jobs["two reciprocal kernel Job objects<br/>sole peer handles; no death watcher"] -.-> Front
    Jobs -.-> Exec
```

Both interpreters import the existing eager `server.mcp`, including the one
registration source, instructions, profile/schema selection and transforms.
Only the execution instance enters `server.lifespan`. Before SDK startup the
public instance selects a lightweight lifespan, replaces NEXUS execution
middleware with its metadata-only bases, and installs
`FrontendExecutionTransform`. Normal SDK middleware, including schema
dereferencing, remains in place. One public-only error relay restores an
original `MCPError` only when it is the explicit cause of FastMCP's tool-body
wrapper. It leaves backend `isError` results and all other failures untouched.
Resources and prompts already preserve `MCPError`, so they gain no relay hook.
Lists use local declarations; execution
lookups substitute SDK proxies. No local business body runs in the frontend.

The public app owns actual SDK sessions, credentials, initialization state,
legacy GET/DELETE and modern listen channels. Discovery does not contact the
private endpoint. Execution uses a fresh SDK modern client with no private
initialization/list exchange, public-to-private session map, imposed deadline,
automatic replay or new admission gate. The current stateless opt-in is
unchanged. Both roles retain the existing static bearer verifier; the private
hop does not impose public Host/Origin policy again. Control requests forward
their body and reply to the execution controller without a new policy.
Fresh execution and control clients borrow one serving-lifetime raw HTTP
transport; protocol state remains per operation. See the focused
[`nexus-private-hop.md`](nexus-private-hop.md) ownership and error-data diagram.

## Metadata has one owner and one read implementation

`DaemonLifecycle.metadata()` delegates to `SharedDaemonMetadata.metadata()`.
The controller's `_set_phase` is the sole transition writer. Identity and
restart-path facts are immutable bootstrap data; phase, restart UUID and drain
bound are coherent scalars in an unnamed page-file-backed mapping under a
one-count unnamed semaphore. The public interpreter receives a read-only
mapping capability. The record lock encloses only a scalar copy, not parsing,
I/O, a worker RPC, a tool, a drain wait or a future join.

`DaemonMetadataMiddleware` supplies the existing initialize/discover metadata
in both roles. `InvocationAdvertisementMiddleware` advertises protocol 1 at
initialize only, preserving the existing discover behavior. Invocation lookup,
reservations and durable receipts run once, in execution.

## Native launch and lifetime

Start and native shim launch still enter the execution process through launch
contract v1. The frontend launch deepens the same native file-binding sequence:
actual base image, venv argv zero, copied child-only environment and cwd,
detached/suspended creation, explicit inherited capabilities, PID-bound append
files and non-inherited file custody before resume. Each interpreter adopts
its own output facade. No new deployment selection or firewall rule is added.

Two unnamed `KILL_ON_JOB_CLOSE` Job objects bind the peers. The frontend is
atomically assigned to its job in suspended `CreateProcessW`; execution owns
that job's sole handle. The child inherits the sole execution-job handle
before execution assigns itself and resumes the child. All originals are
non-inheritable; spawn-only duplicates transfer only the named capabilities.
The child never receives its own containing-job handle. Actual death of
either peer terminates the other in the kernel, including inside a GIL hold
or semaphore wait. Neither peer supervises or restarts the other.

Construction joins the bootstrap write and actual listener-ready event off
the execution loop. The successor's one recovery refresh remains STARTING
and begins only after the public listener is ready. Cold import-to-listen is
not shortened by this architecture.

## Planned drain and restart

1. The existing synchronous admission cut publishes DRAINING. Accepted
   bodies, children and finalizers finish; new execution receives the existing
   typed restarting outcome. Public discovery remains SDK-owned.
2. At actual quiescence, execution writes the drained record and publishes
   EXITING before setting the planned-exit event, outside the record lock.
3. The public interpreter's one-shot native event waiter schedules its local
   shutdown. It disables automatic SSE drain before setting `should_exit`.
   `close_notification_streams` gracefully closes legacy GET streams and the
   modern `ListenHandler`, then uvicorn retains its unbounded accepted-response
   wait. The private endpoint stays alive throughout proxy reply teardown.
4. Public serving, accepted replies, per-operation SDK cleanup and the public
   SDK lifespan finish before the serving owner closes its private HTTP pool.
   Only after that close, the readers and the waiter finish does the frontend
   terminally disarm the execution job and exit. This disarm is not in exception
   cleanup; a failed pool close does not reach it.
5. Execution joins the actual child process off-loop, then disables its own
   automatic SSE drain, stops the private server, tears down its full lifespan
   and releases the writer guard. There is no accepted-response shutdown timer.

An unexpected frontend exit is cold failure, just like execution death.
Admitted work can be interrupted; no result or durable receipt is invented.
The existing native next-start/attach path self-heals after the OS releases
the dead execution owner's guard. No forwarded effect is resent here.

## Supported single-process paths

```mermaid
flowchart LR
    NonWindows["native non-Windows HTTP"] --> Single["existing SDK / uvicorn loop"]
    Single --> Full["one full execution lifespan"]
    FullStdio["explicit full stdio"] --> Full
    Single --> Close["same planned stream-close seam<br/>unbounded accepted-response wait"]
```

Non-Windows HTTP stays supported and single-process, including its existing
startup latency under load. Full stdio is unchanged. These paths do not gain
the Windows interpreter-isolation guarantee.

The stdio shim remains unchanged: WSL is attach-only, eligible native loopback
shims retain installed identity/affinity and spawn/replace behavior, and every
forwarded operation keeps its one-send outcome contract. The shim consumes
the execution owner's live identity and phase through the public SDK app.

## Source anchors

- `daemon.py`: `run_http_daemon`, `run_http_daemon_async`, non-Windows `DrainedServer`.
- `daemon_frontend.py`: bootstrap `main`, `prepare_public_app`,
  `FrontendExecutionTransform`, `execution_client_factory`,
  `run_public_frontend`, `run_windows_execution`, `close_notification_streams`.
- `daemon_launch.py`: `launch_daemon`, `_launch_bound_process`,
  `launch_public_frontend`, `FrontendProcess`, `_WindowsAPI`.
- `daemon_lifecycle.py`: `SharedDaemonMetadata`, `DaemonLifecycle._set_phase`,
  `DaemonMetadataMiddleware`, `DaemonLifecycleMiddleware`, control routes.
- `invocations.py`: `InvocationAdvertisementMiddleware`,
  `InvocationLookupMiddleware`, `InvocationRetentionMiddleware`.
- `server.py`: eager app construction, registration and execution `lifespan`.
- `shim.py`: unchanged `AttachState`, `HandshakingProxyClient`,
  `ShimOutcomeMiddleware`, `main`.

The execution loop still owns jobs, leases, publication and broker traffic.
Existing data-only thread work shares that interpreter's GIL; the public SDK
does not. This boundary is not a claim that mapping caused every historical
stall, nor a promise that ordinary tool execution becomes fast.
