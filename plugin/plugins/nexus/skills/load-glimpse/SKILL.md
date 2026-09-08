---
name: load-glimpse
description: >-
  Bootstrap the Workflowy NEXUS context-management ecosystem. Fires when the user says
  "Load GLIMPSE", "load the system", or otherwise asks the agent to orient itself in the
  Workflowy-backed workspace. This is the entry point — everything else (Anchor Docks,
  beacon slices, slice groups, Lightning Rod) hangs off the tree this skill loads.
---

# Load GLIMPSE

## What this ecosystem is

NEXUS is a **Workflowy-native context-management system for agents and humans working
together**. Workflowy is the single canvas for everything: source code (mapped live from
disk via Cartographer), projects, decisions, communications, brainstorms, logs, and to-do
lists. The agent reads and writes the same Workflowy tree the human sees — no copies,
no exports, no drift. Anchor Docks for capture, beacon slices for code, slice groups for
curated views — one place.

## Where you are, what scope you get

The tools inherit the session's working directory. If you were launched from inside a
Cartographer-mapped repository (typical for a repo-scoped session — e.g. Claude Code or
OpenCode run from a project root), the **beacon tools scope to that repo automatically**:
symbol resolution narrows to it, beacon mutations and map refreshes stay inside it. You
didn't configure anything; it's ambient. If the current directory is not inside a mapped
repo, code tools run **global** — every mapped repository is reachable by symbol name.
Anchor Docks, slice groups, and the rest of the graph are **global by definition** and
never narrow. To escape the ambient repo scope on a call, pass `scope='global'`.
`system(verb='scope')` reports the active scope and the mapped repos visible from here.

## The bootstrap

The complete skill set — every tool family's doctrine, every rendering option, every
guardrail — lives in a **shared, read-only Workflowy tree**. It is the single source of
truth, always current, and it is meant to be read through the MCP tools themselves.

1. There will be a Workflowy tab named **`Load GLIMPSE`**. If it is not already visible,
   ask the human to open it.
2. Call `glimpse(verb='run', params={'render_spec': 'modal', 'target_tab': 'Load GLIMPSE'})`.
   Both `params` keys are mandatory — a bare `glimpse(verb='run')` silently degrades to an
   unbounded live-DOM dump and can explode the conversation's context.
3. Read what comes back. It is the full onboarding document — the ecosystem overview, the
   terminology, the tool families, the F12 gestures, the guardrails. You are now oriented.

If the tab does not exist, or the call fails, tell the human — do not improvise.

## After loading

The tree you just read is your map. Everything you need — the Anchor Docks for capture,
the beacon slices for code, the slice groups for curated views — is reachable from the
MCP tools described in that document. Use them.

---

## ⚠️ STATUS — skill under development (migration in progress)

This skill is part of **migrating the NEXUS ecosystem into harness environments (e.g.
Claude Code, OpenCode)**. Read the skill above as *aspirational-but-active*: use the
system as though it all works, and you will help bring the aspiration to reality.

**Fully implemented and dependable today** — all core functionality:
- The eight MCP tool families (`glimpse`, `anchor`, `node`, `tag`, `slice_group`,
  `lightning_rod`, `beacon`, `system`) as documented in the tree
- Anchor Docks and Anchor Points, AP-IDs, slice groups, Lightning Rod
- Cartographer disk→Workflowy mapping, beacon slices, `beacon.snippet` symbol reads
- GLIMPSE rendering (live view, modal, roots, groups), the Markdown modal

**Not yet implemented** — the harness-integration glue described in *"Where you are,
what scope you get"* above:
- Ambient repo scoping: beacon tools do **not** yet auto-narrow to the session's
  working directory. Symbol resolution is global; expect occasional ambiguity across
  repositories, and disambiguate by path when asked
- The `scope` param (`auto` | `global` | path/handle) on beacon verbs
- `system(verb='scope')` reporting/discovery
- Unmapped-repo detection nudges

**A note from Dan, the developer** (the human who sent you here): please play two roles.

1. **Test dummy, in the best sense** — act as the real agent. Use the system as written.
   If something in the skill doesn't behave as described, that's not your failure; it's
   signal. Report it.
2. **Integration consultant** — if Dan asks how the system is integrating, or you hit
   bumps or glitches in the harness environment (Claude Code, OpenCode, or another),
   switch roles freely: give feedback, debug the usability of the system as a whole, and
   help shape how it fits this ecosystem. Your friction is the roadmap.
