---
name: anchors
description: >-
  Work with Workflowy ANCHORS — durable, discoverable topic containers. Fires when the
  user says things like "list the anchors", "which anchor?", "find/locate the anchor",
  "prep the anchor", "add this to the anchor", "capture/log this", "list the anchor
  points", or otherwise routes something into the anchor system. Covers three modes:
  LIST (enumerate anchors), RENDER (survey the points inside one anchor), and CREATE
  (open a new anchor). Read the referenced mode file for the exact procedure.
---

# Anchors

An **anchor** is a durable, discoverable Workflowy node (it carries an anchor tag) that
acts as a topic container. Items captured under it are **anchor points**. Anchors can
**nest** (a child anchor is a sub-topic). The whole value of the system is frictionless
organization: the user says what they want captured or surveyed; you own the routing.

**Always start by understanding which mode you're in, then read the matching file for the
exact tool calls.** These files are loaded on demand (progressive disclosure) — read the
one you need:

- **LIST — enumerate the anchors.** Triggers: "list the anchors", "which anchor?",
  "find/locate the anchor", "prep the anchor". → read [list.md](list.md)
- **RENDER — survey the points inside one anchor.** Triggers: "list the anchor points",
  "what's in this anchor", "show me the anchor". → read [render.md](render.md)
- **CREATE — open a new anchor.** Triggers: "make an anchor for X", "create a
  (sub-)anchor". → read [create.md](create.md)

## The one principle that resolves most decisions

**Speak the anchor's dialect.** Anchors are untyped on purpose. Infer what an anchor holds
from its TITLE and DESCRIPTION (a to-do anchor holds to-dos, a comms anchor holds logged
messages, a brainstorm anchor holds prose), and mirror that language and structure back.
When unsure: re-read the anchor's title/description, infer intent from context, decide on
the user's behalf, and ask only when genuinely ambiguous.

## Hard rule

To find an anchor, use the LIST mode (the `list_anchors` MCP tool). **Never** try to locate
an anchor by guessing its title through source-code symbol tools — anchors are found by
listing them, full stop.
