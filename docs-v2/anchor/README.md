# anchor: Docks and Anchor Points

[Workflowy MCP tooling](../../README.md) › [The eight tools](../README.md) › anchor

A **Dock** is any node whose name ends in `#wfy-ns`: a place where you and your agents keep things, such as a to-do list, an inbox or a meeting-notes page. Make one by adding `#wfy-ns` to a node's name, or ask your agent (`dock.create`). `anchor` shows what is in a Dock, files new items into it and reads it whole. It also gives any node an **Anchor Point**: a permanent `[ap:…]` handle that survives moves and renames.

## What you'll use it for

**See what's on your to-do list.** `dock.peek` lists a Dock's items, one line each; done items stay hidden. Add `'recent': 3` for just the three most recently touched.

```python
anchor(verb='dock.peek', params={'dock_handle': 'ae999b30'})
```

```text
📋 To-dos #wfy-ns ▸9 · desc:11 · self:90B · tree:519B — 6 children · 3 completed hidden · …
> Things to do this week. #today for today, #errand for out of the house.

[327b3183] Review the offline QA results #today ▸0 · desc:0 · self:83B · tree:83B
[62bda26e] Renew passport #errand ▸0 · desc:0 · self:59B · tree:59B
[17bd32c1] Buy coffee filters #errand #today ▸0 · desc:0 · self:33B · tree:33B
[68114f21] Send Noor the sharing invite copy #waiting ▸0 · desc:0 · self:42B · tree:42B
[1b682877] Plan Saturday ▸2 · desc:2 · self:13B · tree:47B
[6b7bd4d1] Call the plumber about the kitchen tap #today ▸0 · desc:0 · self:85B · tree:85B
```

The four numbers on each line are its direct children, all its descendants, its own size and its whole subtree's size.

![Left: the dock.peek call on the To-dos Dock and its one-line-per-item reply. Right: the same to-do list as a Workflowy outline.](../assets/hero-todo-peek.png)

*Right: the outline redrawn from the real Workflowy nodes. Left: the real call and reply.*

**Add a to-do or a note.** `point.capture` files it under any node, with tags if you like.

```python
anchor(verb='point.capture', params={'parent_handle': 'ae999b30', 'name': 'Call the plumber about the kitchen tap', 'content': 'Drip under the sink; ask about Saturday.', 'tags': ['today']})
```

```json
{"success": true, "operation": "anchor.point.capture", "changed": true,
 "detail": {"nodes_created": 1, "root_node_ids": ["6b7bd4d1-…"], "tags_applied": [{"tags_added": ["#today"], …}], …}}
```

![Left: the point.capture call that adds "Call the plumber about the kitchen tap" and its reply. Right: the To-dos list with the new item highlighted.](../assets/todo-capture.png)

*Right: the outline redrawn from the real Workflowy nodes. Left: the real call and reply.*

**Read a whole Dock as one document, or save it as Markdown.** `dock.render` returns the Dock and everything in it as Markdown. Add `output_file` and it writes the file instead, ready to commit to a Git repository.

```python
anchor(verb='dock.render', params={'dock_handle': 'fd146557'})
```

```markdown
# 📝 Meeting notes #wfy-ns

One node per meeting: date, topic, decisions. Recaps are written right after the call.

## [ap:0QN6MB] Mon Oct 19 · Planning: offline is the 2.0 headline #offline

**Decision:** offline lists are the 2.0 headline; sharing moves to 2.1 if offline slips. Owners: Priya (sync), Sam (QA).
…
```

Two Docks saved this way: [meeting-notes.md](../assets/examples/meeting-notes.md) (knowledge work) and [todo-list.md](../assets/examples/todo-list.md) (the to-do list above).

![Left: the dock.render call that writes the Meeting notes Dock to a Markdown file. Right: that file, meeting-notes.md, rendered.](../assets/markdown-export.png)

**Give a node a permanent handle.** `point.assign_id` puts an `[ap:…]` Anchor Point at the start of a node's name. Every tool takes it wherever a handle goes, so one note can cite another and the reference keeps working after either one moves.

```python
anchor(verb='point.assign_id', params={'node_handle': '6b7bd4d1'})
```

## Every operation

| Operation | Why you'd use it |
|---|---|
| `dock.list` | List your Docks (starred ones by default), each with the first line of its description. |
| `dock.peek` | See a Dock's items, or just the newest few, without reading everything; done items stay hidden unless you ask. |
| `dock.render` | Read a whole Dock as one Markdown document, or write it to a file. |
| `dock.get_description` | Read one Dock's description: the note that says what goes there. |
| `dock.create` | Make a new Dock. |
| `dock.update` | Rename a Dock, change its description, or star it or mark it local. |
| `dock.promote` | Turn an existing node into a Dock. |
| `dock.demote` | Make a Dock an ordinary node again, keeping everything in it. |
| `point.capture` | File a new note or to-do under any node, from text, a Markdown file or a whole tree. |
| `point.read` | Read any node with a header saying where it lives, its handle and its sizes. |
| `point.extract` | Move line ranges out of a long note into new nodes you can cite. |
| `point.assign_id` | Give a node a permanent `[ap:…]` handle. |
| `point.remove_id` | Take a node's `[ap:…]` handle away. |
| `point.resolve` | Look up a handle's identifiers, for a citation. |
| `point.touch` | Set a working order: the touched items lead `dock.peek` with `recent`, in priority order. |
| `point.promote` | Move (or copy) items from an inbox into topic Docks in one call, each with a line saying where it came from. |
| `search` | Grep inside one Dock. |

**Usage tips for any verb:** ask your agent, or call `anchor(verb='describe', params={'detail': 'full', 'of': '‹verb›'})`.
