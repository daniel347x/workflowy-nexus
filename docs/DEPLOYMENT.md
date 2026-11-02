# Windows NEXUS installation, start and update

Restarting an installation and choosing new code are separate operations. The
commands below live in this repository's `scripts` directory and run from
PowerShell 7, not as administrator. No command prompts or restarts an MCP host.

## First adoption and explicit updates

```powershell
& .\scripts\Update-WorkflowyNexus.ps1 -Revision main
# Or choose exactly one published commit:
& .\scripts\Update-WorkflowyNexus.ps1 -Revision <full-40-hex-sha>
```

This is also the one-command adoption path from an old uvx/cache installation:
no existing selected record is needed. The old daemon, shims and broker keep
running unchanged. `main` is queried **once**, and the resulting full SHA is
used for installation and recorded. Installation requires uv, Git and access to
the source/dependencies; subsequent starts do not. `-Source` accepts a Git URL
(with or without `git+`). Update-only source precedence is parameter,
`WORKFLOWY_NEXUS_SOURCE`, Desktop's preserved source env or legacy `--from`, then
the GitHub repository URL. An old `@ref` after `.git` is replaced by the explicit
revision. Private-source credentials formerly in Desktop's args are kept in
that entry's `env.WORKFLOWY_NEXUS_SOURCE`, not in the selected record.

The default deployment root is `%LOCALAPPDATA%\workflowy-nexus`; override it
with `-DeploymentRoot` or `WORKFLOWY_NEXUS_DEPLOYMENT_ROOT`. Each
`deploy\<sha>\` holds:

- `python\`: its **own base Python**, installed without global PATH/registry
  changes (default 3.13.7; `-PythonVersion` chooses for a new installation).
- `venv\`: installed NEXUS and all dependencies, copied rather than linked to
  uv's cache. The interpreter's base also stays inside this deployment.
- `requirements.lock`: the complete installed `uv pip freeze` export, including
  transitive versions and NEXUS's full Git SHA; `deployment.json` records its
  SHA-256, the Python version, source identity and executable paths.

Installation compiles bytecode, runs the credential-free CLI help, warms the
framework/parser imports and verifies the installed code's commit before
selection. It starts no daemon. A completed environment is **built once**:
choosing its SHA again reuses the same Python/dependencies, without resolution.
The export is a receipt of this installed set, not a promise that deleting the
deployment and resolving its unconstrained source anew reproduces those bytes.
Keep the deployment directory for exact rollback. Install scratch/cache lives
under this root too, separate from the ordinary uv cache and tool directory.

## Start/restart the selected installation

After the old daemon **process** has exited:

```powershell
& .\scripts\Start-WorkflowyNexusDaemon.ps1
```

This invokes the selected `venv\Scripts\python.exe -I -m workflowy_mcp
--transport http`, in a separate Windows console. It uses neither uv nor Git,
and works without Git on PATH or GitHub reachable. Python isolated mode keeps
the calling directory, user site and `PYTHONPATH` out of the installation.
API-key/config precedence remains parameter (`-ApiKey`, `-NexusConfig`),
environment, then the Claude Desktop `workflowy` env block. There is no source
fallback in start: `-Source` belongs only to update.

The script returns once the listener answers, or exits 1 with the child's exit
code in its error if the child exits before readiness. There is no new startup
deadline. An already-answering listener is left alone, not replaced; this case
does not claim that listener runs the selected SHA. `-DryRun` reports the
selection without spawning. HTTP port/dial-host environment settings still
apply (defaults 8766 / 127.0.0.1). The daemon starts its broker as usual.

**This is a start entry point, not the planned-drain restart command.** It does
not stop/drain anything or decide whether in-flight work has finished. The
operator restart coordinator owns draining and waiting for the old process to
exit before calling it. Merely closing a window is not that protocol.

## Read selection and roll back

```powershell
& .\scripts\Get-WorkflowyNexusDeployment.ps1 -AsJson
& .\scripts\Update-WorkflowyNexus.ps1 -Revision <previously-installed-full-sha>
```

The accessor prints JSON only on stdout; exit 0 means read, 1 means an error.
`<root>\selected.json` is the same script-readable schema (version 1): `commit`,
`environment_path`, `interpreter`, `shim_executable`, `python_runtime_path`,
`python_version`, `requirements_lock`, `requirements_sha256`, installation and
selection timestamps. It contains no API key or source credentials. Update and
start also exit 0 on success, 1 on error. Rollback to a completed installation
needs neither uv, Git nor network and also realigns host entries. No process is
stopped or restarted by selection. Verify the eventual daemon's
`system.ping.package_commit` against **selected.commit**, not today's moving
`origin/main`.

## Shim launch sources

Update aligns eligible native-Windows stdio entries to the selected
`workflowy-mcp-shim.exe`, removing uvx/Git launch args and retaining the env,
server key, type and unrelated settings. It reads/plans all JSON before writing,
replaces each file atomically and publishes `selected.json` last; an ordinary
write failure restores files already changed. It does not restart a host.

Discovered local sources:

- `%APPDATA%\Claude\claude_desktop_config.json` (`mcpServers`).
- `%USERPROFILE%\.claude.json` (root and per-project `mcpServers`).
- `%USERPROFILE%\.mcp.json`.
- A legacy TypingMind `mcp_servers_cache.json` beside the NEXUS config named by
  Desktop's `WORKFLOWY_NEXUS_CONFIG` (when present).
- Additional local JSON hosts passed via `-ShimConfigPath <path1>,<path2>`;
  `mcpServers` and VS Code-style `servers` containers are supported.

`-DesktopConfigPath` redirects Desktop discovery/settings for testing or a
nondefault profile. HTTP/SSE/remote entries, WSL/shell wrappers and deliberate
full-server transports are not rewritten. OpenCode and the headless Claude host
use direct HTTP, so have no eligible shim command to align. Windows Claude Code
permissions/settings are not launch sources; the `workflowy` server id stays
unchanged. No Codex config was present in the inspected Windows profile.

**Legacy TypingMind has another source:** its web-app-saved server list is sent
to the connector on `/start` and can replace the local boot-cache entry. It is
not a local JSON file this updater can edit. Align that saved Workflowy entry to
the same selected executable if using the legacy connector; a cache rewrite
alone does not align that later launch. The reboot wrapper's
`npx @typingmind/mcp <token>` command does not contain a Workflowy executable
itself. No web-app config or connector code is changed by these scripts.

## Cache repair is separate

`Clear-WorkflowyNexusCache.ps1` is optional repair of old uvx cache entries, not
an install/update prerequisite. Its existing in-use preflight still applies to
those archives. It does not sweep the selected deployment, and deleting or
pruning uv's ordinary cache cannot move the selected code/dependencies. Do not
delete a deployment directory you want to start or select again.
