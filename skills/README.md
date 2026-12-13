# Skills

[`workflowy-mcp`](workflowy-mcp/SKILL.md) gives your agent a couple of sentences on each of the eight Workflowy MCP tools, so it picks the right one when you mention Workflowy, a to-do list, a Dock or "GLIMPSE this".

## Install

From the folder you cloned the repository into, copy the skill into your personal skills folder. One copy serves both agents:

```bash
mkdir -p ~/.claude/skills && cp -r workflowy-nexus/skills/workflowy-mcp ~/.claude/skills/
```

- **Claude Code** loads it by itself when a request matches the skill's description, and you can call it directly with `/workflowy-mcp`.
- **OpenCode** reads `~/.claude/skills` too. It lists the skill to the model and loads it on demand through its `skill` tool; no configuration is needed.

For one project only, copy the folder into that repository's `.claude/skills/` instead. OpenCode's own folders, `~/.config/opencode/skills/` and `.opencode/skills/`, work as well.

The skill stays short on purpose: your agent gets the details of any tool by calling its `describe` verb. The tools themselves are explained in [docs-v2](../docs-v2/README.md).
