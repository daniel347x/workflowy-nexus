# node: any node as a file

[Workflowy MCP tooling](../../README.md) › [The eight tools](../README.md) › node

`node` lets your agent read, search and edit a Workflowy node the way it already works with files. A node's note can hold a whole Markdown document, so a design doc, a meeting page or a checklist is something your agent can open, grep and change.

## What you'll use it for

**Read a page.** The whole note comes back by default; `offset` and `limit` read a window of numbered lines.

```python
node(verb='read', params={'node_handle': '983b7baa'})
```

```text
[name: not editable] [ap:Q9Z518] Offline lists: sync design #offline

**Goal:** a list keeps working with no signal, and nothing typed in the aisle is lost.

- Every edit is saved on the phone first, then queued.
- The queue syncs the moment the phone is back online.
- Two people changed the same item? The last edit wins; a delete wins over an edit.
…
```

**Search one note or a whole subtree.** Like grep: numbered lines, with context if you want it. Here, every place Priya comes up in the team's notes:

```python
node(verb='search', params={'root_handle': '63a894eb', 'query': 'Priya', 'context_lines': 0})
```

```text
Matched 1 lines in f447d8b8-… "[ap:0QN6MB] Mon Oct 19 · Planning: offline is the 2.0 headline #offline":
1 | **Decision:** offline lists are the 2.0 headline; sharing moves to 2.1 if offline slips. Owners: Priya (sync), Sam (QA).

Matched 1 lines in 0e137545-… "[ap:LP6AKR] Wed Oct 21 · Design review: how offline edits merge #offline--expand":
1 | Priya walked through the queue-and-merge design ([ap:Q9Z518]). Two rules agreed, one question open.
```

**Edit by search-and-replace.** Your agent changes a phrase, not the whole note, and the reply is a short diff of exactly what changed.

```python
node(verb='edit', params={'node_handle': '983b7baa', 'note_search': 'The last edit wins', 'note_replace': 'The newest edit wins'})
```

**Tick off a to-do.** `complete` keeps the item and its history (`uncomplete` brings it back). In the same family, `etch` creates a whole tree of nodes in one call and `move` files a node somewhere else.

```python
node(verb='complete', params={'node_handle': 'b2d80f08'})
```

```json
{"success": true, "operation": "node.complete", "changed": true,
 "detail": {"id": "b2d80f08-…", "name": "Book the dentist for March #today", "completed": true, …}}
```

![Left: the node.complete call and its reply. Right: the To-dos list, with "Book the dentist for March" struck through.](../assets/todo-complete.png)

*Right: the outline redrawn from the real Workflowy nodes. Left: the real call and reply.*

## Every operation

| Operation | Why you'd use it |
|---|---|
| `read` | Read a node's whole note, or a window of numbered lines. |
| `search` | Grep one note or a whole subtree, with numbered hits and context. |
| `edit` | Change a node's name or note by search-and-replace, a list of edits, or a whole new note; the reply is a diff. |
| `append_note` | Add text to the end of a note (how a long note is written in parts). |
| `prepend_note` | Add text to the start of a note. |
| `etch` | Create a whole tree of nodes in one call. |
| `move` | Move a node under a new parent. |
| `complete` | Mark a node (a to-do) done, keeping its history. |
| `uncomplete` | Bring a completed node back. |
| `delete` | Delete a node and everything under it, for good. |
| `update_emoji` | Replace or remove the emoji at the start of a node's name. |
| `prepend_emoji` | Add an emoji in front of the existing leading emojis. |
| `append_emoji` | Add an emoji after the existing leading emojis, before the title. |
| `export` | Save a node and everything under it (or the whole account) to one verified archive file. |
| `scry` | Read a whole subtree from the server's copy of your outline, whatever is expanded on screen. |
| `children` | List a node's direct children with their details, completed ones included. |
| `ancestors` | Show where a node lives: its chain of parents, with markers for mapped files and folders. |
| `resolve` | Get all of a node's identifiers (UUID, short handle, Anchor Point), for a citation. |

### Freezing pages (multi-agent work)

| Operation | Why you'd use it |
|---|---|
| `freeze` | Mark finished pages `#frozen` so every agent write to them is refused. |
| `unfreeze` | Reopen a frozen page, with a reason. |
| `pin` | Mark a page that will still be written, so it cannot be frozen. |
| `unpin` | Remove a pin, with a reason. |
| `freeze.status` | See which pages are frozen or pinned, by whom and why. |
| `freeze.verify` | Check whether frozen pages changed since they were frozen. |
| `freeze.reaffirm` | Keep pages frozen after a refused write or a hand edit, and restart their clock. |
| `freeze.release` | Record that a stopped program's frozen pages may later be moved. |
| `freeze.release_revoked` | Take such a release back. |
| `activity` | List every agent write, accepted or refused, under one program's root since a date. |

**Usage tips for any verb:** ask your agent, or call `node(verb='describe', params={'detail': 'full', 'of': '‹verb›'})`.
