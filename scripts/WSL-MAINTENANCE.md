# WSL Workflowy cache maintenance

Canonical scripts are in this directory; no Obsidian copy is needed.

From PowerShell (first ensure conductors/workers are idle):

```powershell
wsl bash -lc "bash /mnt/e/__daniel347x/__Dan_Root/__repos/workflowy-nexus-mcp-tools/scripts/Clear-WorkflowyNexusCache-wsl.sh --dry-run"
wsl bash -lc "bash /mnt/e/__daniel347x/__Dan_Root/__repos/workflowy-nexus-mcp-tools/scripts/Clear-WorkflowyNexusCache-wsl.sh --stop-opencode --kill-mcp --yes"
```

The shell entry point runs adjacent `workflowy_wsl_maintenance.py` using system
Python, never Python from the cache being removed. Shutdown runs even if there
are zero cache entries. Process identity uses executable + argument positions,
not text embedded in shell commands. Counts distinguish MCP from its uvx wrapper.

`--kill-mcp` stops identified WSL Workflowy MCP servers, uvx wrappers, and brokers
(including Python `-m workflowy_mcp.broker`). A port number alone never authorizes
a kill. Known detached workers or other users of selected cache entries refuse
maintenance **before** any service shutdown. SIGTERM is bounded; survivors cause
refusal rather than SIGKILL. A second preflight runs before deletion. Keep MCP
hosts stopped until maintenance finishes; the snapshots are not a system-wide
lock against unrelated applications starting processes.

Windows processes/cache are untouched. `--kill-windows-broker` is now explicitly
refused: stop Windows hosts and close their broker window manually. The routine
Windows script `Clear-WorkflowyNexusCache.ps1` is unchanged by this repair.

## Restart order matters in this installation

WSL's configured broker destination is the Windows host's gateway address,
**not automatic bidirectional Windows/WSL broker failover**. After clearing both
sides, start the Windows MCP connector/broker **first**, then:

```powershell
wsl bash -lc "bash /mnt/e/__daniel347x/__Dan_Root/__repos/opencode-companion/scripts/restart_oc_server.sh"
```

The companion repo's launcher detaches the OpenCode process itself, redirects
all three standard descriptors, waits for HTTP health, and explicitly initializes
and checks `/mcp`. It returns without a background wrapper holding the caller's
pipe. No outer `setsid`, `&`, or `sleep 45` is required. You can close PowerShell
after it reports readiness. Broker reachability, MCP connection and tab
registration are separate facts; HTTP 200 from `/session` alone proves none of
the latter. Verify tabs with `system.broker.status` when needed.

## Tests

```sh
python3 scripts/test_workflowy_wsl_maintenance.py -v
```

Tests cover empty/missing cache shutdown, dry-run, package-scoped deletion,
foreign dangling links, exact process classification, worker blockers, unknown
listeners, PID reuse and a real isolated dummy broker's termination. No live
cache or production services are touched by the tests.
