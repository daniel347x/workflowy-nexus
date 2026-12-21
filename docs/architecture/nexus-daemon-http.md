# Daemon HTTP, startup negotiation and the stdio shim

Tags: `nexus-loading-flow`, `nexus--daemon`, `nexus--mcp-api`.
Supporting slices: `carto-refresh`, `ra-carto-jobs`, `ra-workflowy-cache`,
`carto-governance`, `nexus--broker`, `mci`.

This is the current architecture, not a fast-startup design. The application
baseline is `8ed8aac1c9d00994c1089e5f4c684fa52a456e73`. The executable
bodies in the six application files described below match the deployment's source
commit, `33b8e73cffaed1d5a12682d22d250108b2e277e2`. That deployment uses
Python 3.13.7, FastMCP 4.2.9, MCP SDK 2.3.0 and uvicorn 0.57.0. Dependency
behavior below was checked against that deployment, not assumed from the
checkout's older test environment.

## One execution domain, two entrances

```mermaid
flowchart TD
    subgraph Clients["MCP hosts; the host configuration chooses the transport"]
        Neon["Antigravity / Neon<br/>agy acp 1.6.1<br/>short MCP preload deadline"]
        Claude["Claude Code"]
        OpenCode["OpenCode"]
        Stdio["stdio MCP host<br/>Windows native or WSL"]
        Shim["shim.main / FastMCPProxy<br/>identity=upstream<br/>ShimOutcomeMiddleware"]
        Attach["HandshakingProxyClient<br/>fresh legacy upstream negotiation<br/>AttachState reads daemon metadata"]
        Stdio -->|"stdin / stdout"| Shim --> Attach
    end

    subgraph Windows["Windows daemon process; one account writer, client and cache"]
        subgraph Loop["asyncio loop owned by asyncio.run(run_http_daemon_async)"]
            HTTP["uvicorn / DrainedServer<br/>0.0.0.0:8766/mcp"]
            App["FastMCP HTTP app<br/>existing bearer auth and Host/Origin policy"]
            SDK["FastMCPStreamableHTTPSessionManager<br/>MCP Streamable HTTP transport / dispatcher"]
            Init["initialize / server/discover<br/>SDK negotiation and FastMCP result"]
            InitMeta["DaemonLifecycleMiddleware.on_initialize<br/>live controller.metadata()<br/>InvocationLookupMiddleware.on_initialize<br/>invocation protocol metadata"]
            Notify["notifications/initialized<br/>SDK connection readiness"]
            Lists["tools/list / resources/list / prompts/list<br/>FastMCP providers and transforms<br/>DereferenceRefsMiddleware follows NEXUS middleware<br/>no lifecycle work admission"]
            Lookup["tools/call<br/>InvocationLookupMiddleware"]
            Admission["DaemonLifecycleMiddleware<br/>admit_work / run_admitted<br/>whole admitted body is shielded"]
            Retention["InvocationRetentionMiddleware<br/>BeaconFindingsTextMiddleware"]
            Dispatch["registered tool / family entry<br/>dispatch_operation<br/>existing cache boundary and write governance"]
            Resource["resources/read / prompts/get<br/>same lifecycle admission<br/>registered resource / prompt handler"]
            Control["/mcp/_nexus/restart and /drain<br/>existing bearer<br/>DaemonLifecycle controller"]
            Job["_schedule_carto_job<br/>actual admitted asyncio child task"]
            Run["_run_carto_job / _execute_carto_job<br/>loop owns client, graph grant,<br/>HTTP sends and finalization"]
            Heavy["render, cache and broker orchestration on the same loop<br/>synchronous nodes-export response.json()<br/>lineage / COW view construction and CacheView.build<br/>coherence publication"]
            Offload["await run_carto_cpu<br/>empty Context; join exact future"]
            DataOffload["await cache_index._data_worker<br/>cache / render / archive data<br/>empty Context; join exact future"]
            Drain["controller quiescent -> EXITING<br/>request_exit sets server.should_exit"]
            Streams["DrainedServer pre-wait seam<br/>close legacy GET SSE streams<br/>close SDK subscriptions/listen handler"]
            HTTP --> App --> SDK
            SDK --> Init --> InitMeta
            SDK --> Notify
            SDK --> Lists
            SDK --> Lookup --> Admission --> Retention --> Dispatch
            SDK -->|"resource read / prompt get"| Admission
            Retention --> Resource
            App --> Control --> Drain --> Streams
            Dispatch -->|"map.refresh launch"| Job --> Run --> Offload
            Run -->|"graph and cache operations"| Heavy
            Heavy --> DataOffload
        end
        Worker["default thread executor<br/>data-only CPU and job-local disk phases<br/>no client, grant or publisher ownership"]
        GIL["one CPython GIL shared by loop and workers<br/>native code holding it can delay both"]
        Offload -->|"run_in_executor(None, ...)"| Worker
        Worker -->|"joined result or failure"| Offload
        DataOffload -->|"run_in_executor(None, ...)"| Worker
        Worker -->|"joined result or failure"| DataOffload
        Worker -.-> GIL
        HTTP -.-> GIL
        Heavy -.-> GIL
    end

    Neon -->|"direct Streamable HTTP<br/>WSL to Windows"| HTTP
    OpenCode -->|"direct Streamable HTTP<br/>WSL to Windows"| HTTP
    Claude -->|"HTTP configuration"| HTTP
    Claude -->|"stdio configuration"| Stdio
    Attach -->|"Streamable HTTP + bearer<br/>WSL to Windows or native loopback"| HTTP
    Attach -->|"eligible native replacement only"| Control
```

The arrows describe call paths and ownership, not separate worker processes.
There is no independent startup responder. HTTP handling, negotiation, list
serialization, control routes and admitted work all need the daemon loop.
An asynchronous Cartographer job is a task on that loop, not a separate
execution domain. Its data phases already use the default thread executor.
See [Cartographer refresh](carto-refresh.md) for the refresh pipeline itself.

## Session and handshake ownership

```mermaid
sequenceDiagram
    participant Host as MCP host
    participant Shim as stdio shim, when used
    participant HTTP as uvicorn and SDK session manager
    participant MCP as FastMCP and middleware
    participant Life as DaemonLifecycle
    Note over Host,HTTP: Direct HTTP omits the shim; stdio has a separate front connection.
    Host->>Shim: initialize, for a stdio connection
    Shim->>HTTP: fresh upstream initialize, mode=legacy
    HTTP->>MCP: SDK initialize handler
    MCP->>Life: metadata(), after call_next
    Life-->>MCP: source identity, instance, phase, restart fields
    Note over MCP: InvocationLookupMiddleware also merges invocation protocol 1.
    MCP-->>HTTP: negotiated result, instructions and metadata
    HTTP-->>Shim: response, with mcp-session-id in stateful mode
    Shim->>HTTP: notifications/initialized; SDK may open legacy GET SSE
    Note over Shim: AttachState compares identity and affinity before forwarding.<br/>Proxy metadata forwards upstream identity and namespaced metadata.<br/>ShimOutcomeMiddleware adds shim diagnostics.
    Shim-->>Host: front initialize result
    Host->>Shim: tools/list, resources/list or prompts/list
    Shim->>HTTP: fresh backend connection and requested listing
    HTTP->>MCP: provider listing with registered transforms
    MCP-->>Host: listing, through the shim when used
    Note over Host,HTTP: Subsequent direct HTTP requests use the SDK's negotiated session.<br/>A shim backend operation is not the same session as its stdio front.
```

- `run_http_daemon` attaches `StaticTokenVerifier` using the broker's shared
  secret. The NEXUS flag `WORKFLOWY_MCP_HTTP_STATELESS`, when truthy, passes
  `stateless_http=True`. Otherwise the argument is left unset and FastMCP
  resolves its own setting; the shipped default is stateful. The running
  legacy handshake returns `mcp-session-id`.
- In the stateful handshake-era path, the SDK creates and owns the transport,
  session ID, initialization state and credential binding. Later POST, GET
  and DELETE requests reach that transport through the same manager. In
  stateless mode it creates a per-request transport without a session ID;
  FastMCP does not expose the standalone GET route in that mode.
- The deployed SDK also routes modern protocol headers to its modern
  per-request entry, supporting `server/discover` and `subscriptions/listen`.
  It is not correct to treat every client as an identical legacy handshake.
  NEXUS's handshaking shim explicitly sets its backend client to `mode=legacy`.
- `DaemonLifecycleMiddleware.on_initialize` and `on_discover` merge the
  active controller's current metadata without calling `admit_work`.
  `InvocationLookupMiddleware.on_initialize` independently merges invocation
  protocol 1. It does not override `on_discover`.
- Listings and `notifications/initialized` do not go through lifecycle work
  admission. This does not put them on a different loop or exempt them from
  loop blocking. The tool catalog comes from the actual registration profile,
  tool metadata and schema transforms, not the operation registry alone.
  FastMCP appends its own `DereferenceRefsMiddleware` after the four NEXUS
  middlewares; it can inline references in published list schemas.
- Resources are not uniformly empty: `get_outline` registers
  `workflowy://outline`. Its listing is discovery; reading it is admitted
  work. Prompt retrieval is also an admitted path even when no prompt is
  currently registered.

## The shim boundary

`shim.main` does a TCP reachability check before starting its stdio server.
TCP acceptance is not an MCP handshake or a responsive-event-loop check.
Its client factory constructs `HandshakingProxyClient` for backend operations.
The proxy's metadata middleware opens an upstream connection while answering
front initialization, and list providers open one when fetching a listing.
The backend client negotiates before the forwarding method runs. For a tool
call there is one base send: an outcome lost after forwarding is reported as
unknown, never automatically resent by the shim.

The daemon URL uses `WORKFLOWY_MCP_HTTP_DIAL_HOST`, not its wildcard bind
address. WSL shims attach to the Windows daemon and neither start a local
full server nor replace the Windows process. A native shim may spawn only
for a native loopback destination; replacement also requires the existing
identity and affinity negotiation. The shim consumes `instance_id`, `phase`,
`restart_id`, `restart_path`, the drain bound and installed source identity
from the daemon's initialization metadata. These are operational inputs,
not optional decoration on a static initialize reply.

## Planned drain and restart

The controller owns `STARTING -> RUNNING -> DRAINING -> EXITING`.
A failed or timed-out drain attempt returns to `RUNNING` without cancelling
accepted work. New tool calls, resource reads and prompt gets are refused
with the existing typed restarting outcome outside `RUNNING`; accepted
bodies, admitted children and their finalizers remain accounted for.
Initialization and lists stay available in principle, but still need the
loop to run.

Only after actual work and registered probes are quiescent does the
controller publish the drained record and request exit. `DrainedServer`
then closes standalone legacy GET notification streams in the SDK transport
map and the registered modern `ListenHandler`. It retains uvicorn's
unbounded response/task wait and the normal lifespan teardown so an
accepted POST reply is not cut off. On a planned successor start, lifespan
yields with phase `STARTING` while one recovery refresh runs; admission
opens after that refresh and marker consumption, with the existing warm
cache behavior on refresh failure.

## Scheduling and the GIL

`_schedule_carto_job` registers an admitted child on the current loop.
`_run_carto_job` owns the post-freshness cache boundary and complete graph
grant through `_execute_carto_job` and the one finalizer. `run_carto_cpu`
submits only data work through `run_in_executor(None, ...)`, using a fresh
empty `contextvars.Context`, and joins the exact future before proceeding.
Cancellation does not kill its worker thread or release the job early.

`cache_index._data_worker` uses that same default executor, not another
pool. It joins cache/index, archive and full-refresh data work without
Cartographer's task-control interface. `index_facts_async` offloads heavy
misses; installed hits and some light misses remain inline. Startup captures
the immutable view and dirty-ID set on the loop before passing the explicit
view to archive preparation in a data worker.

The full-refresh path still calls `response.json()` synchronously, builds
and validates lineage/COW views including `CacheView.build`, and performs
coherence publication on its owning loop. Canonicalization, replay,
candidate serialization and substantial index preparation already offload.
These are source execution boundaries, not measurements assigning an
incident's elapsed time to those phases.

This distinguishes two possible delays without diagnosing a particular
incident: synchronous work on the loop prevents that loop from servicing
HTTP; native code holding the shared GIL can delay Python on both the loop
and executor threads. Merely seeing `async def` or a thread offload proves
neither responsiveness nor GIL release. This diagram makes no claim that
`map.refresh` caused every observed preload timeout.

## Source anchors

- `daemon.py`: `run_http_daemon`, `run_http_daemon_async`, nested
  `DrainedServer`, `http_dial_host`, `shared_token`, `is_daemon_listening`.
- `daemon_lifecycle.py`: `DaemonLifecycle.metadata`, `admit_work`,
  `run_admitted`, `start_after_drain`, `_coordinate_restart`,
  `DaemonLifecycleMiddleware`, `install_daemon_control_routes`.
- `shim.py`: `main`, `AttachState`, `HandshakingProxyClient`,
  `ShimOutcomeMiddleware`.
- `invocations.py`: `InvocationLookupMiddleware`,
  `InvocationRetentionMiddleware`.
- `server.py`: `lifespan`, FastMCP construction and middleware order,
  `_workflowy_tool`, `_profile_tool`, `_schedule_carto_job`,
  `_run_carto_job`, `_execute_carto_job`, `get_outline`.
- `carto_job_runtime.py`: module GIL warning and `run_carto_cpu`.
- `cache_index.py`: `_data_worker`, `index_facts_async`.
- `client/api_client_core.py`: `_handle_response`,
  `_publish_lineage_view`, `refresh_nodes_export_cache`.
- `coherence/cache_view.py`: `CacheView.build`;
  `coherence/operation_cache.py`: `publish_local_cache_view`.
- Deployed dependencies: FastMCP `server/http.py`,
  `server/providers/proxy.py`, `client/client.py`; MCP SDK
  `server/streamable_http_manager.py`, `client/session.py` and
  `client/streamable_http.py`.
