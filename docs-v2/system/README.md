# system: health, cache, jobs

[Workflowy MCP tooling](../../README.md) › [The eight tools](../README.md) › system

`system` is the server's own housekeeping: check that it is up, load your outline from Workflowy, and watch or stop background jobs.

## What you'll use it for

**Is it working?**

```python
system(verb='ping', params={})
```

```json
{"ok": true, "package_name": "workflowy_mcp", "package_version": "1.0.1", "python_version": "3.13.7",
 "registered_tool_count": 8, "daemon": {"phase": "running", "platform": "win32"}, …}
```

**Load your outline.** The server works from its own copy of your outline. `cache.refresh` reads it from Workflowy: once after you install, and again after heavy editing by hand.

```python
system(verb='cache.refresh', params={})
```

**Watch or stop a background job.** Mapping a repository runs in the background. `job.status` lists what is running, and `job.cancel` asks a job to stop.

```python
system(verb='job.status', params={})
```

**Several Workflowy tabs?** With one tab open, every call finds it by itself. With several, give each tab a name in the browser extension and pass that name as `target_tab`. One server serves every agent session on your machine at once.

<details>
<summary><b>Running the server yourself (WSL, or any setup where you start it by hand)</b></summary>

Start the server once and leave it running; when your agents live in WSL, start it on Windows.

```bash
WORKFLOWY_API_KEY=<your key> workflowy-mcp --transport http
```

PowerShell: `$env:WORKFLOWY_API_KEY = "<your key>"; workflowy-mcp --transport http`

Then point each agent at it. Claude Code:

```bash
claude mcp add --scope user --transport http workflowy http://127.0.0.1:8766/mcp --header "Authorization: Bearer $(cat ~/.config/workflowy-mcp/broker_token)"
```

OpenCode, in `~/.config/opencode/opencode.json`:

```json
{ "mcp": { "servers": { "workflowy": {
  "type": "remote",
  "url": "http://127.0.0.1:8766/mcp",
  "oauth": false,
  "headers": { "Authorization": "Bearer {file:~/.config/workflowy-mcp/broker_token}" }
} } } }
```

From WSL, use the Windows host's address instead of `127.0.0.1` (`ip route | awk '/default/ {print $3}'`) and read the token from `/mnt/c/Users/<you>/AppData/Local/workflowy-mcp/broker_token`.

</details>

## Every operation

| Operation | Why you'd use it |
|---|---|
| `ping` | Check that the server is up and which version is running. |
| `broker.status` | See which browsers and Workflowy tabs are connected. |
| `config.get` | Read the settings: Dock tags, tag endings, defaults. |
| `cache.refresh` | Re-read your whole outline from Workflowy (the first time, or after heavy editing by hand). |
| `cache.counters` | Read the cache's counters, for diagnosing. |
| `job.status` | List running background jobs, or one job's details. |
| `job.cancel` | Ask a background job to stop. |
| `job.clear_history` | Clear the records of finished mapping jobs. |
| `archives.list` | List the export archives and whether each one is readable. |
| `archives.mount` | Tell an archive where to appear when its original parent is gone. |

**Usage tips for any verb:** ask your agent, or call `system(verb='describe', params={'detail': 'full', 'of': '‹verb›'})`.
