# Anchors — RENDER mode (survey the points inside one anchor)

**Goal:** cheaply survey everything inside a single anchor — a titles-only map of its
points at every depth — WITHOUT descending into nested sub-anchors, and without pulling
every note body.

## Procedure

Use a server-side, headings-only GLIMPSE rooted at the anchor, with the descend policy set
to stop at child anchors:

```
workflowy_glimpse(
  root_uuid = "<the anchor's UUID or its [ap:XXXXXX] handle>",
  headings_only = true,
  as_markdown = true,
  descend_policy = "stop_at_child_anchors"
)
```

Why each flag:
- **root_uuid** — scopes the render to this one anchor (server-side; no human expansion needed).
- **headings_only** — titles only, no note bodies. This is what slashes the token cost while
  still listing every point at every nesting depth.
- **descend_policy = "stop_at_child_anchors"** — treats nested sub-anchors as suppressed
  subtree roots: they show up as boundaries but are NOT descended into, so you see only the
  points that belong to THIS anchor, not the contents of its sub-anchors.

## Getting the root

- If you have the anchor's `[ap:XXXXXX]` handle, pass it directly as `root_uuid`.
- Otherwise run LIST mode (`list_anchors`) first to obtain the anchor + its root.

## After surveying

Read specific note bodies only for the handful of points you actually need (re-GLIMPSE that
point, or read it by UUID) — don't pull every body up front.

## Notes / maintenance

- `descend_policy` is a global GLIMPSE behavior; it is NOT tied to a slice group.
- Flag names are current as of authoring; if the MCP surface is collapsed later, this call is
  the one place to update.
