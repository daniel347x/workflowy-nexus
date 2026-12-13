# The eight tools

[Workflowy MCP tooling](../README.md) › The eight tools

Your agent works with Workflowy through eight tools. Every call has the same shape, `tool(verb='…', params={…})`, and every handle takes a node's UUID, its first 8 hex characters (`983b7baa`), or its permanent `[ap:…]` Anchor Point.

| Tool | What it's for |
|---|---|
| [node](node/) | Any node as a file: read, search, edit, create, move, complete, export. |
| [anchor](anchor/) | Docks (your to-do lists, inboxes and notebooks) and permanent `[ap:…]` handles. |
| [glimpse](glimpse/) | See what the agent sees: any part of your outline as one Markdown document. |
| [lightning_rod](lightning_rod/) | One-off searches and hand-picked selections that save nothing. |
| [slice_group](slice_group/) | Saved views, and lenses that combine views, tags and pages. |
| [tag](tag/) | Add, remove and rename the `#tags` on nodes, one or many at a time. |
| [beacon](beacon/) | Your code, mapped: read any function by name and group functions into slices. |
| [system](system/) | Health, the outline cache and background jobs. |

Each page shows the main uses with example calls, most with their real replies, then lists every operation in one table. The examples run on a small example workspace (a team building Pantry, a shared grocery-list app) and its to-do list.

Your agent learns the eight tools from the skill [`workflowy-mcp`](../skills/workflowy-mcp/SKILL.md); [skills/](../skills/) says how to install it for Claude Code and OpenCode.

**Usage tips for any verb:** ask your agent, or call `‹tool›(verb='describe', params={'detail': 'full', 'of': '‹verb›'})`.
