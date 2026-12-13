---
name: workflowy-mcp
description: Read and write the user's Workflowy with the eight Workflowy MCP tools (node, anchor, glimpse, lightning_rod, slice_group, tag, beacon, system) - to-do lists, notes and whole pages, tagged views, Markdown in and out of files, and source code mapped into Workflowy. Use when the user mentions Workflowy, a to-do list or inbox kept there, a Dock, "GLIMPSE this", a tagged view, a beacon slice of their code, or an [ap:…] handle.
---

# Workflowy MCP tooling

## node

Treat any node as a file: `read` a note whole or by line window, `search` one note or a whole subtree, and `edit` by search-and-replace (the reply is a diff). It also creates trees of nodes (`etch`), moves them, ticks off to-dos (`complete`) and exports a subtree to an archive file.

## anchor

A Dock is any node whose name ends in `#wfy-ns`: the user's to-do lists, inboxes and notebooks. `dock.peek` shows what is on one (`recent: N` for the newest few; done items stay hidden), `point.capture` files a new to-do or note under any node, and `dock.render` reads a whole Dock as Markdown or writes it to a file. `point.assign_id` gives a node a permanent `[ap:…]` handle that survives moves and renames.

## glimpse

Renders part of the outline as one Markdown document. When the user says "GLIMPSE this", call `glimpse(verb='run')` with no params: it reads exactly what they have expanded on screen. `root_handle` reads a whole page (for a Dock, use `anchor`'s `dock.render`), `render_spec: {'tags': […], 'root': …}` collects every node carrying those tags under a root, and `estate` renders several views in one call.

## lightning_rod

One-off views that save nothing: `render_search` searches everything under a node (AND, OR, -not, "phrases", globs, or a regex), `gather` lists the tags in use there, and `render_nodes` or `render_symbols` render a hand-picked list of nodes or code functions as one document.

## slice_group

Saved views: a few tags under one root, created once and reopened by name. `sift` searches only inside a view, and `render` takes a lens that combines views, tags and pages by union, intersection or difference without saving anything.

## tag

Adds, removes and renames the `#tags` at the end of node names, on one node or on many in one all-or-nothing `batch`. To clean a tag out of a subtree, run `purge.preview`, then `purge.apply`.

## beacon

Reads the user's source code that Cartographer has mapped into Workflowy: `snippet` prints one function or class by name, live from disk with file line numbers, ready to edit. Beacon labels group functions into slices by topic; `tags.ensure` and `tags.remove` write them into the source files, and `check` reports broken blocks. `map.refresh` is a heavy background job: one at a time, never in a loop.

## system

Housekeeping: `ping` checks that the server is up, and `cache.refresh` reads the user's whole outline from Workflowy (once after install, and after heavy editing by hand). `job.status` and `job.cancel` watch and stop background jobs.

## When unsure

Every call is `tool(verb='…', params={…})`, and every handle takes a node's UUID, its first 8 hex characters, or its `[ap:…]` Anchor Point. Before guessing a parameter, call `tool(verb='describe', params={'detail': 'full', 'of': '‹verb›'})`; `params={'detail': 'index'}` lists a tool's verbs, and a failed call names the exact describe call to run.
