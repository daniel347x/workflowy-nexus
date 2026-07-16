# Anchors — LIST mode

**Goal:** enumerate the active anchors so you (or the user) can route a capture, or find
the right anchor to work in.

## Procedure

Call the MCP tool:

```
list_anchors
```

(No arguments needed in the single-tab case. Pass `target_tab` only if multiple Workflowy
tabs are connected and the broker asks you to disambiguate.)

It returns every **global** anchor in Workflowy visual order, each with:
- its full root→node **path** (so a terse name like "Current — June 2026" is intelligible),
- its **description** (the node's note, metadata-stripped),
- the distinct **#tags** found among its descendants.

Local anchors (anchor tag carrying the `--local` postfix) are intentionally excluded.

## Using the result

Match by **title + description** — speak the anchor's dialect (see the parent `SKILL.md`).
Pick the anchor whose dialect fits what the user is capturing. Decide on the user's behalf;
ask only if two or more anchors are genuinely, equally plausible.

## "Prep the anchor" = stop at the launchpad

If the user said "prep" (not "capture"), do NOT capture yet:
1. `list_anchors` → identify the right anchor.
2. Confirm the dialect + the slice/comm tag new items should carry (infer from the anchor's
   name/description and its sibling tags).
3. Report readiness and wait: "Ready: anchor X, dialect Y, items will be tagged Z."

## Notes / maintenance

- Tool/flag names here are current as of authoring. If the underlying anchor MCP tools are
  later collapsed into a single flagged tool, update THIS call — it's the one line to change.
