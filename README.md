# Workflowy MCP tooling for total agent engagement

Eight simple MCP tools that connect any AI agent to your [Workflowy](https://workflowy.com). Start small: ask your agent what's on your to-do list. From there it can see and change anything in your outline:

- **Whole subtrees and tagged views**, each read as one Markdown document.
- **Markdown in and out of Git repositories**: a file becomes a node; a page, a list or a view becomes a file.
- **Source code documentation** built from a map of your code kept in Workflowy. Your repository gets plain Markdown; Workflowy stays invisible, behind the scenes.
- **Your to-dos, and your life**, kept in Workflowy and managed with your agent.

![Left: the call anchor(verb='dock.peek') on a to-do list, and its compact text reply: six open to-dos, one row each, and three completed ones hidden. Right: the same to-do list as a Workflowy outline, the finished items struck through.](docs-v2/assets/hero-todo-peek.png)

*"What's on my to-do list?" Left: the call your agent makes and the reply it reads: six open items, three finished ones hidden. Right: the same list in Workflowy, redrawn from the real nodes ([how the pictures are made](docs-v2/assets/src/README.md)).*

## Install

Three pieces, all on your machine: the tools (a local server), your agent's MCP entry, and a Chrome extension that links your open Workflowy tab.

**You need** Python 3.10 or newer, [uv](https://docs.astral.sh/uv/), git, Chrome and a Workflowy account.

### 1. Get the tools

```bash
git clone https://github.com/daniel347x/workflowy-nexus.git
uv tool install ./workflowy-nexus
```

That puts the `workflowy-mcp` command on your PATH. The clone also holds the browser extension and the [skill](skills/workflowy-mcp/SKILL.md), one short file that tells your agent what each tool is for. Copy the skill to `~/.claude/skills`, where Claude Code and OpenCode both look:

```bash
mkdir -p ~/.claude/skills
cp -r workflowy-nexus/skills/workflowy-mcp ~/.claude/skills/
```

### 2. Connect your agent

Get your API key at [workflowy.com/api-key](https://workflowy.com/api-key), then add the server.

<details>
<summary><strong>Claude Code</strong></summary>

```bash
claude mcp add --scope user workflowy --env WORKFLOWY_API_KEY=<your key> -- workflowy-mcp
```

</details>

<details>
<summary><strong>OpenCode</strong></summary>

In `~/.config/opencode/opencode.json`:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "workflowy": {
        "type": "local",
        "command": ["workflowy-mcp"],
        "environment": { "WORKFLOWY_API_KEY": "<your key>" }
      }
    }
  }
}
```

</details>

Start a new session and ask your agent to **ping the Workflowy tools**. The local server starts on first use, and `system(verb='ping')` answers `"ok": true` with `"registered_tool_count": 8`.

### 3. Connect Workflowy

1. In Chrome, open `chrome://extensions`, turn on **Developer mode**, click **Load unpacked** and choose `workflowy-nexus/workflowy-glimpse-cache/`.
2. On the new card (*NEXUS for Workflowy*), click **Details**, then **Extension options**. Paste the contents of `~/.config/workflowy-mcp/broker_token` (on Windows, `%LOCALAPPDATA%\workflowy-mcp\broker_token`) into **Broker token** and press Enter.
3. Open [workflowy.com](https://workflowy.com). A narrow rail appears at the right edge, and its dot lights up once it is connected.

<details>
<summary><strong>WSL, or a server you start yourself</strong></summary>

Start the server once and leave it running. With agents inside WSL, it runs on Windows, so do step 1 there.

```bash
WORKFLOWY_API_KEY=<your key> workflowy-mcp --transport http
```

In PowerShell: `$env:WORKFLOWY_API_KEY = "<your key>"; workflowy-mcp --transport http`. Then point each agent at it. Claude Code:

```bash
claude mcp add --scope user --transport http workflowy http://127.0.0.1:8766/mcp \
  --header "Authorization: Bearer $(cat ~/.config/workflowy-mcp/broker_token)"
```

OpenCode:

```json
{
  "mcp": {
    "servers": {
      "workflowy": {
        "type": "remote",
        "url": "http://127.0.0.1:8766/mcp",
        "oauth": false,
        "headers": { "Authorization": "Bearer {file:~/.config/workflowy-mcp/broker_token}" }
      }
    }
  }
}
```

From WSL, use the Windows host's address in place of `127.0.0.1` (`ip route | awk '/default/ {print $3}'`) and read the token from `/mnt/c/Users/<you>/AppData/Local/workflowy-mcp/broker_token`. Copy the skill inside WSL, where your agents run.

On Windows, HTTP runs as one logical daemon with two bound Python processes:
the public SDK listener answers startup discovery independently of busy tool
execution, while the original process remains the only client, cache and
writer. The URL, bearer, shim commands and stateless opt-in are unchanged.
Each process has its own PID-named log. Planned drain joins both; a crash of
either ends both and the next native attach follows the existing cold-start
path. Native non-Windows HTTP and full stdio remain single-process.
See [daemon architecture](docs/architecture/nexus-daemon-http.md) for ownership
and shutdown ordering.

</details>

## Try it

1. In Workflowy, put `#wfy-ns` at the end of a node's name, for example `To-dos #wfy-ns`, and add a few items under it. That node is now a **Dock**: a place your agent knows by name.
2. Tell your agent: **"Refresh my Workflowy cache."** It reads your outline once. Say it again whenever you have edited by hand.
3. Then ask:

| You say | Your agent calls |
|---|---|
| "What's on my to-do list?" | `anchor(verb='dock.peek', …)` |
| "Add 'call the plumber' to it." | `anchor(verb='point.capture', …)` |
| "GLIMPSE this." | `glimpse(verb='run')`, which reads exactly what you have open and expanded in Workflowy |

## What your agent can do

### Your to-do list

A to-do list is just a Dock: a node whose name ends in `#wfy-ns`. Your agent lists your Docks, picks the right one by name and reads its note to learn what belongs there, so you don't have to say where things go. It shows what's open (finished items stay hidden) or only the newest few, files new items, tags them and checks them off. The list exports as Markdown too: [todo-list.md](docs-v2/assets/examples/todo-list.md).

![Left: the call anchor(verb='point.capture') filing a new to-do, Call the plumber about the kitchen tap, with a note and the tag today, and its acknowledgement. Right: the to-do list as a Workflowy outline, with the new row highlighted.](docs-v2/assets/todo-capture.png)

*"Add 'call the plumber' to it." Left: the call, with a name, a note and a tag, and its acknowledgement. Right: the new row in the list, redrawn from the real nodes.*

### Any page, whole

Workflowy's nesting becomes heading levels and each note becomes body text, so any subtree reads as one Markdown document. `glimpse` with no parameters reads exactly what you have open and expanded right now; give it a node and it reads the whole page beneath. For a single node, `node` works the way your agent already works with files: read a window of lines, grep, edit by search and replace.

![Left: the call glimpse(verb='run') with the root handle of an example team's page, and the Markdown it returns, trimmed: the meeting notes, then the to-do list. Right: the top of the same document, rendered in the extension's Reader.](docs-v2/assets/subtree-read.png)

*Left: one call reads an example team's whole page: its meeting notes, then its to-do list. Right: the same document in the Reader, the extension's panel beside your outline.*

### Tagged views

Tag nodes wherever they live. One call then gathers every node under a root that carries the tag, in outline order, as one document; nothing is moved or copied. In the example workspace (a made-up team building a grocery-list app), `#offline` marks a design note, a QA task, a customer-feedback note and two meetings, spread over three branches.

![Left: the call glimpse(verb='run') with a render_spec of the tag offline under the workspace root, and its reply: the tagged nodes as one outline of headings. Right: the same rows and their parents as a Workflowy outline, the offline rows highlighted, in three branches of the example workspace.](docs-v2/assets/tagged-view.png)

*Left: one call, one tag, one root, and the view it returns. Right: the same rows where they live in Workflowy, redrawn from the real nodes.*

### Markdown in and out of Git

Any of these documents can go to a file instead of back to the agent: add `output_file` to the call, then commit the result. The other way, `anchor(verb='point.capture')` with `note_file` files a Markdown file as a node. Here a Dock of meeting notes becomes [meeting-notes.md](docs-v2/assets/examples/meeting-notes.md).

![Left: the call anchor(verb='dock.render') with an output_file, and its file-write summary. Right: the Markdown file it wrote, meeting-notes.md, rendered.](docs-v2/assets/markdown-export.png)

*Left: the call, with `output_file`, and its file-write summary. Right: the file it wrote, rendered.*

### Your code, mapped

A **beacon** is a short comment block above a function, naming the slices it belongs to. The mapper, Cartographer, reads your repository from disk into Workflowy: one node per file, and per function and class in Python, JavaScript, TypeScript and Vue; each label becomes a tag. A **beacon slice** is everything carrying one label, rendered as one document: signatures and beacon comments, without the bodies. Your agent reads the slice, then opens any function by name, live from disk, with `beacon(verb='snippet')`.

The example is from this repository itself. `#dock-peek` is a new slice, added for this page: the ten functions behind `anchor(verb='dock.peek')`, the call that read the to-do list at the top.

**As a Markdown file in Git.** One call writes the slice to [dock-peek-slice.md](docs-v2/assets/examples/dock-peek-slice.md), ready to commit.

![Left: the call lightning_rod(verb='render_tags') for the tag dock-peek, with repository_view and an output_file, and its file-write summary. Right: the Markdown file it wrote, dock-peek-slice.md, rendered: file paths, then each function's signature, labels and beacon comment.](docs-v2/assets/dock-peek-slice-md.png)

*Left: the call that writes the slice to a file. Right: the file, rendered: each function's signature, labels and beacon comment.*

**As a diagram of the component it describes** (HTML-report style, as in [Matt Pocock's skills](https://github.com/mattpocock/skills) and in my other agentic harness repository, opencode-companion, which uses Workflowy as a full agentic swarm and work-life harness). One self-contained page: [dock-peek-diagram.html](docs-v2/assets/dock-peek-diagram.html).

![Architecture diagram of the dock.peek component, in three bands: Entry, Peek and Output. The agent's call enters anchor(), passes through the shared dispatcher and the anchor registry's handler, and reaches _anchor_dock_peek_impl, which reads the Dock tags from the Workflowy tab, resolves the handle, checks the node is a Dock, walks its children in the nodes cache, sizes each row, applies the to-do rules and writes the compact text back to the agent.](docs-v2/assets/dock-peek-diagram.png)

**In Workflowy**, where the map lives.

![Left: the call glimpse(verb='estate') for the tag dock-peek under the repository's map root, headings only, and its trimmed reply. Right: the source map as a Workflowy outline: under server.py, six of the slice's ten functions, each tagged dock-peek; the other two files, mcp_api_registry.py and dock_peek_metrics.py, are folded.](docs-v2/assets/dock-peek-workflowy.png)

*Left: the same slice, asked for by tag. Right: the repository's map in Workflowy, redrawn from the real nodes: six of the slice's ten functions under `server.py`, the other two files folded.*

## The eight tools

Every call has one shape: `tool(verb='…', params={…})`. Wherever a call takes a node, any handle works: a full UUID, its first 8 hex characters (`63a894eb`) or an Anchor Point (`[ap:…]`). Each name links to a short page that ends with a table of all its verbs; [docs-v2](docs-v2/README.md) is the index.

| Tool | What it's for |
|---|---|
| [`node`](docs-v2/node/README.md) | Any node as a file: read it, grep it, edit it by search and replace. A note can hold a whole Markdown document. |
| [`anchor`](docs-v2/anchor/README.md) | Docks, the places in your outline where agents file things, and Anchor Points, permanent `[ap:…]` handles on nodes. |
| [`glimpse`](docs-v2/glimpse/README.md) | Renders any part of your outline as one Markdown document: what you have open, a whole page, a Dock, a tagged view. |
| [`lightning_rod`](docs-v2/lightning_rod/README.md) | One-off views: a search, a tag filter or a hand-picked list of nodes, rendered and then forgotten. |
| [`slice_group`](docs-v2/slice_group/README.md) | Saved views: a few tags under a root, kept under a name, reopened and searched by you and your agents. |
| [`tag`](docs-v2/tag/README.md) | Adds, removes and renames the `#tags` at the end of node names, on one node or a batch. |
| [`beacon`](docs-v2/beacon/README.md) | Your mapped code: any function by name, live from disk, and the labels that group functions into slices. |
| [`system`](docs-v2/system/README.md) | Health, cache and jobs: check the server is up, re-read your outline, watch a background job. |

## More, when you want it

You don't have to learn any of this up front: just ask your agent. The [skill](skills/workflowy-mcp/SKILL.md) tells it what each tool is for, and every tool has a `describe` verb that explains any of its other verbs, such as `anchor(verb='describe', params={'detail': 'full', 'of': 'dock.peek'})`.

| When you want | What there is | Where |
|---|---|---|
| A view you reopen by name | A **slice group** saves a few tags under a root. A word after a tag shapes the view: `--expand` brings a node's children along, `--suppress` folds a subtree away, `--deprecated` drops a node out. | [slice_group](docs-v2/slice_group/README.md) |
| Views combined | A **lens** joins views, tags and pages by union, intersection or difference without saving anything; `sift` searches inside one. | [slice_group](docs-v2/slice_group/README.md) |
| A one-off search | Boolean, glob or regex search under any node, rendered as one document. | [lightning_rod](docs-v2/lightning_rod/README.md) |
| A link that never breaks | An **Anchor Point** is a permanent `[ap:XXXXXX]` handle on a node. It survives moves and renames, and every tool accepts it. | [anchor](docs-v2/anchor/README.md) |
| An inbox, then order | File everything into one Dock, then move the keepers to topic Docks in one call, each with a line saying where it came from. Touch a set of to-dos to put them in working order. | [anchor](docs-v2/anchor/README.md) |
| Several views in one call | An **estate** renders views, Docks and pages together. | [glimpse](docs-v2/glimpse/README.md) |
| Your own repository mapped | Map a folder from disk into Workflowy, write beacon labels into source files, check and fix beacon blocks. | [beacon](docs-v2/beacon/README.md) |
| Archives | Export a subtree to a verified file; archived nodes stay readable by handle. | [node](docs-v2/node/README.md), [system](docs-v2/system/README.md) |
| Many agents, many tabs | One local server serves every agent session. Name a Workflowy tab and address it with `target_tab`. | [system](docs-v2/system/README.md) |
| Finished pages locked | Mark a page `#frozen` and every agent write to it is refused. | [node](docs-v2/node/README.md) |
| The Reader beside your outline | The extension shows you what your agent sees, with drawers for Docks, views and searches; keys and menus are in its Help. | [workflowy-glimpse-cache](workflowy-glimpse-cache/README.md) |
| A code map without Workflowy | `agent-kit/` packs the beacon-slice method as a standalone skill: Python and git only. | [agent-kit](agent-kit/README.md) |

## License

MIT: see [LICENSE](LICENSE). Made by Daniel Nissenbaum. Built with Workflowy, not by Workflowy.
