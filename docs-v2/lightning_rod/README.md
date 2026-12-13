# lightning_rod: one-off searches and picks

[Workflowy MCP tooling](../../README.md) › [The eight tools](../README.md) › lightning_rod

`lightning_rod` builds a view on the spot (a search, a tag filter, or a hand-picked list of nodes or functions), renders it as one document, and keeps nothing: no saved view, no tags written.

## What you'll use it for

**Search everything under a node.** AND, OR, -not, "quoted phrases" and globs, or a regex. With `'tier': 'context'` the hits come back as grep lines; by default they come back as a tree of the matching nodes.

```python
lightning_rod(verb='render_search', params={'root_handle': '63a894eb', 'query': 'basement OR signal', 'tier': 'context'})
```

```text
Matched 1 lines in 983b7baa-… "[ap:Q9Z518] Offline lists: sync design #offline":
> 1 | **Goal:** a list keeps working with no signal, and nothing typed in the aisle is lost.
Matched 1 lines in 53f88a6d-… "Offline QA in a basement supermarket #offline":
> 1 | Airplane mode is not enough: test where the signal really drops.
Matched 1 lines in 240683c8-… "\"My list disappears in the store\": 14 tickets this month #offline":
> 1 | > "No signal in the basement aisle, and my list was blank."
Matched 1 lines in 327b3183-… "Review the offline QA results #today":
> 1 | Sam's basement test; see the release checklist.
```

Four hits in one call: a design doc, a release checklist item, customer feedback and a to-do.

![Left: the render_search call for "basement OR signal" and its four matches. Right: the Pantry outline with the four matching rows highlighted, one of them a to-do.](../assets/rod-search.png)

*Right: the outline redrawn from the real Workflowy nodes. Left: the real call and reply.*

**See which tags are in use.** Before you build a view, `gather` lists every tag under a node:

```python
lightning_rod(verb='gather', params={'root_handle': '63a894eb'})
```

```text
#errand
#offline
#offline--deprecated
#offline--expand
#sharing
#today
#waiting
#wfy-ns
```

**Render a hand-picked list.** `render_nodes` renders the nodes you name, in one document. `render_symbols` does the same for functions in your mapped code, by name:

```python
lightning_rod(verb='render_symbols', params={'symbols': ['apply_dock_peek_recency', 'format_dock_peek_metrics'], 'root_handles': ['7834ca3d'], 'repository_view': True})
```

With `'repository_view': True` the result is clean Markdown you could commit beside the code; `render_tags` does the same for every function carrying a tag, like the [`#dock-peek` slice](../assets/examples/dock-peek-slice.md) on the [beacon page](../beacon/).

## Every operation

| Operation | Why you'd use it |
|---|---|
| `gather` | List the tags in use under a node. |
| `render_tags` | Render the nodes carrying some tags, without saving a view. |
| `render_search` | Search every node under a root and render the hits as a tree, or as grep lines with context. |
| `render_symbols` | Render a hand-picked list of code functions (by name), nodes or Anchor Points as one document. |
| `render_nodes` | The same, named for nodes: render one or several nodes by handle. |

**Usage tips for any verb:** ask your agent, or call `lightning_rod(verb='describe', params={'detail': 'full', 'of': '‹verb›'})`.
