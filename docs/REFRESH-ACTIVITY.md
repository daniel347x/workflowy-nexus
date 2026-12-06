# Refresh activity observation

`refresh_activity.py` owns ephemeral observation, not refresh admission, cache
construction, publication, final responsibility or render delivery. The daemon
collects actual non-done `CARTO_REFRESH` tasks with their matching controls, the
existing coordinator phase, and `_carto_has_final_responsibility()`. Terminal map
status and final cache work remain separate. No job-history file is a live oracle.

## Wire contract

The existing MCP hello adds `producerInstance` from `DaemonLifecycle.identity`.
The broker's acknowledgement advertises `refresh_activity/1`. Only a capable
connection gets `action: refresh_activity_snapshot` and a full `sample`:

```json
{
  "schemaVersion": 1,
  "producerInstance": "daemon instance",
  "sequence": 1,
  "observedAt": "2026-12-06T09:00:00.000000Z",
  "facts": {"mapJobs": 1, "cache": "running", "finalCachePending": true}
}
```

The publisher has one dirty indication and one connection-owned sender. It
seeds each capable connection, rebuilds immediately before sending, and keeps
its increasing sequence across reconnects. Existing coherent lifecycle marks
and the existing one-second watcher tick wake it. Work never waits for telemetry.
No new await is inserted into cache preparation, CAS, replay or publication.
Publication failure stops only the sender; connection teardown cancels it.
It is not tracked admitted work and cannot block drain.

The broker consumes samples only from the authenticated actual current primary
registration, bound to that hello's instance. Existing selection policy is
unchanged. Selection/teardown retires the exact former witness synchronously;
late teardown cannot erase a replacement. Duplicate/older sequences do not
renew original clocks. A replacement needs a new full sample.

`GET /_nexus/refresh-activity` uses the existing broker listener's public HTTP
hook, requires its existing Bearer token, grants no CORS, and answers only from
broker-local observation. It never elects a primary or calls back to the daemon.
Unrelated WebSocket upgrades, routing and ping settings are unchanged.

The v1 reply has `brokerInstance`, `availability` (`recent`, `old`, `unavailable`),
`source` (`producerInstance`, `sequence`, original `observedAt`), `receivedAt`,
`ageMsUpperBound`, `freshForMs: 5000` and `facts`. Unavailable has null facts and
source and a reason (`no_producer`, `disconnected`, `unsupported`, `clock_unknown`,
`read_failed` or `bad_payload`). No read renews an observation.

At broker assembly, age includes same-host UTC delivery age plus the larger
valid wall/monotonic elapsed interval since receipt. Invalid or backward clocks
mean unavailable. The App and browser each advance the bound by their **whole**
local request-to-adoption interval, again using the larger valid local clock.
This can over-age evidence, deliberately; it cannot make delayed evidence new.
Only the current pending View watcher retains a maximum across repeated reads
of the same broker/producer/sample identity. The App remains stateless.

## Meaning and activation

An accepted active sample followed by a daemon loop/GIL stall remains readable
in the separate broker, with honest age. A stall before publication can only
yield unavailable or earlier historical evidence. Recent means reported within
the five-second observation window, not instantaneous liveness. Old positive
evidence must be dated. Quiet, terminal or completed cache work never proves a
particular waiting render has arrived, nor establishes the cause of every wait.

New daemon code and new **broker** code both need loading. A normal warm daemon
restart reuses a resident broker and does not activate this broker change.
An older broker or producer disables observation only, never ordinary View.
The App reads from WSL, so it reaches the broker only when the broker binds
beyond loopback (`WORKFLOWY_BROKER_HOST`, DEPLOYMENT.md); otherwise the read
reports unavailable. No new bind, firewall rule, credential copy, restart,
refresh or activation is performed by this code.
Capability/instance is not a Git-source or answering-process receipt.
