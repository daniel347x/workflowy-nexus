# workflowy-nexus-mcp-tools

Private staging repo for NEXUS Core v1 (Workflowy MCP server + Cartographer/GLIMPSE integration).

Initial stub; layout and code will be migrated here from existing working trees.

## Release notes

**Salvageable subtrees retired (S06, Mutation Coherence Wave A).** The
emoji-prefixed "Notes salvage" feature (NotesSalvageContext, park/restore
moves, `🧩 Notes (salvaged)` relocation, and the emoji-based DELETE guard)
was retired before Mutation Coherence Wave B. Cartographer-mapped source
regions are disk-authoritative; unmatched Workflowy-only nodes beneath them
may be removed by F12+1. Keep durable commentary/captures outside mapped
source regions (or in supported disk-backed workflows). The developer vault
was verified to contain no salvageable subtrees, so no migration was
required. The detached WEAVE `enchanted`/`direct` worker modes and the JEWEL
UUID write-back machinery were removed in the same pass; the governed CARTO
worker supports exactly `carto_refresh` and `markdown_generate`.
