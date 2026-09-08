# NEXUS plugin (Claude Code)

Workflowy-native context-management skills for coding agents. The plugin bundles the
NEXUS Workflowy MCP server (via `.mcp.json`) and provides the **Load GLIMPSE** skill —
the entry point that orients the agent in the Workflowy-backed workspace.

## Skills

- **load-glimpse** — the bootstrap. Reads the shared, read-only Workflowy tree that
  contains the full skill set, terminology, and guardrails for the NEXUS ecosystem.

## Requirements

This plugin **bundles the NEXUS Workflowy MCP server** via `.mcp.json` at the plugin
root, so installing the plugin also registers the tools the skills call. It launches the
server with `uvx` from this repo, so you need [`uv`](https://docs.astral.sh/uv/) installed.

Before installing, supply your per-user values as environment variables (the `.mcp.json`
references them as `${VAR}` and never stores secrets in the repo):

| Variable | What it is |
| --- | --- |
| `WORKFLOWY_API_KEY` | Your Workflowy API key |
| `WORKFLOWY_NEXUS_CONFIG` | Absolute path to your `workflowy_nexus.config.local.json` (copy `workflowy_nexus.config.example.json` and edit the paths) |

On Windows (persists to your user environment; restart the shell / Claude Code afterward):

```
setx WORKFLOWY_API_KEY "your-workflowy-api-key"
setx WORKFLOWY_NEXUS_CONFIG "C:\path\to\workflowy_nexus.config.local.json"
```

If the repo is private, make sure git can authenticate the `uvx` fetch (e.g.
`gh auth setup-git`). Once the repo is public this is unnecessary.

## Local install (dev)

From the `plugin/` directory (the marketplace root):

```
/plugin marketplace add ./plugin
/plugin install nexus@nexus-workflowy
```

Then invoke, e.g.:

```
/nexus:load-glimpse
```

Note: this plugin is source only. Nothing here runs until a user installs it; on install
Claude Code copies this directory into the per-user plugin cache.
