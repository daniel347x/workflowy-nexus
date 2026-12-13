# beacon: your code, mapped

[Workflowy MCP tooling](../../README.md) › [The eight tools](../README.md) › beacon

Cartographer maps a code repository into Workflowy: one node per folder, file and function (and per heading in Markdown files), refreshed from disk whenever you ask. `beacon` reads that code by name, live from disk with line numbers, and manages **beacon labels**: a small comment block above a function that tags it with a topic. Every function carrying a label, across all files, is that label's **slice**: one compact map of one part of the code.

## What you'll use it for

**Read one function by name.** Your agent gets the function live from disk, with file line numbers, ready to edit. No file path needed.

```python
beacon(verb='snippet', params={'source_handle': 'format_dock_peek_metrics'})
```

```text
[snippet: …\src\workflowy_mcp\dock_peek_metrics.py | lines 542-559 of 559 | 18 lines, 851 bytes, ~284 tokens]
542 | # @beacon[
543 | #   id=auto-beacon@format_dock_peek_metrics-ci81,
544 | #   role=format_dock_peek_metrics,
545 | #   slice_labels=nexus--anchors,dock-peek,
546 | #   kind=ast,
547 | #   comment=Formats the four metrics as ' ▸N · desc:N · self:size · tree:size', the same suffix on dock.peek rows, the Dock header and render headings.,
548 | # ]
549 | def format_dock_peek_metrics(metrics: Mapping[str, int] | None) -> str:
550 |     """The same four-field suffix for peek rows and the Dock header."""
…
```

Lines 542–548 are its beacon block: its labels, and the one-line comment a slice shows beside it.

**See one part of the code at once: a slice.** The example here is a new slice, `#dock-peek`, added to this repository for these pages: the ten functions behind `anchor(verb='dock.peek')`, which is how your agent reads your to-do list. Rendered as Markdown, a slice is a file you can commit beside the code ([dock-peek-slice.md](../assets/examples/dock-peek-slice.md)):

![Left: the call that renders the #dock-peek slice as Markdown. Right: the committed file dock-peek-slice.md, rendered.](../assets/dock-peek-slice-md.png)

The same ten functions as a component diagram ([open the HTML version](../assets/dock-peek-diagram.html)):

![Component diagram of the ten #dock-peek functions: the anchor tool and the shared dispatcher, the peek itself with the outline cache, and the code that writes the compact reply back to the agent.](../assets/dock-peek-diagram.png)

And the same slice in Workflowy, where each function is a node tagged `#dock-peek` under its file. Here `server.py` is open with six of the ten; the two smaller files, folded, hold the other four:

![Left: the glimpse call for the #dock-peek tag under the source map. Right: the source map as a Workflowy outline: server.py open, with its six #dock-peek functions highlighted, and mcp_api_registry.py and dock_peek_metrics.py folded, holding the other four.](../assets/dock-peek-workflowy.png)

*Right: the outline redrawn from the real Workflowy nodes. Left: the real call and reply.*

(The same method works without Workflowy: [`agent-kit/`](../../agent-kit/README.md) is a stand-alone code-map skill in the spirit of [Matt Pocock's skills](https://github.com/mattpocock/skills). My other agentic harness repository, opencode-companion, runs a whole agent swarm, and my work life, on Workflowy this way.)

**Label functions into a slice.** `tags.ensure` writes labels, and a comment if you give one, into the beacon block above each named function, creating the block when there is none. `check` then reports any block that is broken. Workflowy shows the new labels after the next map refresh.

```python
beacon(verb='tags.ensure', params={'root_handles': ['7834ca3d'], 'operations': [
    {'symbol': 'format_dock_peek_metrics', 'tags': ['dock-peek']}]})
```

## Every operation

| Operation | Why you'd use it |
|---|---|
| `snippet` | Read one function or class live from disk by name, with file line numbers. |
| `resolve` | Find the mapped node(s) for a symbol name, a UUID or an Anchor Point. |
| `check` | Report every beacon problem in a file, a folder or a whole repository, without writing. |
| `fix` | Apply chosen fixes for problems that `check` reported. |
| `tags.ensure` | Write slice labels (and a comment) into the beacon block above named functions. |
| `tags.remove` | Remove slice labels from named functions. |
| `sync_node` | Write one node's current beacon labels from Workflowy back to disk. |
| `map.refresh` | Re-map a file or folder from disk into Workflowy (a heavy background job: one at a time). |

**Usage tips for any verb:** ask your agent, or call `beacon(verb='describe', params={'detail': 'full', 'of': '‹verb›'})`.
