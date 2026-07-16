# Anchors — CREATE mode

**Goal:** open a new anchor (topic container), or a nested sub-anchor.

## Procedure

Call the MCP tool:

```
create_anchor(
  description = "<the topic phrase -> becomes the node NAME>",
  detail      = "<1-2 sentences -> becomes the node NOTE>",
  parent_uuid = "<optional; omit to use the configured default anchors parent>",
  local       = false
)
```

## Placement — the decision that matters

1. **Explicit parent given** ("add the anchor beneath <X>") → create it there.
2. **Unspecified → NEST FIRST.** Look hard for an existing anchor this new topic naturally
   belongs *under* as a sub-topic (use LIST mode, speak the dialects). Nesting is free and
   keeps related things together.
3. **Default location — fallback only.** If no good parent exists, omit `parent_uuid` and the
   configured default parent is used.

In cases 2 and 3: don't ask — do it and say where you put it.

## LOCAL vs GLOBAL

- `local = false` (default): a GLOBAL anchor — a genuine top-level topic discoverable via LIST.
- `local = true`: a LOCAL sub-anchor — still nests and still bounds a survey, but is HIDDEN
  from the top-level anchor listing. Use for organizational sub-buckets whose only job is to
  swallow related points inside a parent. Rule of thumb: "would I want this to show up when
  someone lists all anchors?" If no → `local = true`.

## Do NOT

- Do not hand-write the anchor tag into a captured content item's name (that would mint a
  spurious sub-anchor). Anchor tags belong only on real anchors.
