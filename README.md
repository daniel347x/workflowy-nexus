# workflowy-nexus-mcp-tools

Private staging repo for NEXUS Core v1 (Workflowy MCP server + Cartographer/GLIMPSE integration).

Initial stub; layout and code will be migrated here from existing working trees.

## Export one note as a Markdown file

```json
{"verb":"read","params":{"node_handle":"[ap:K7M2QF]","output_file":"E:\\notes\\specification.md"}}
```

Call this through the `node` tool. `output_file` writes **only the node's
Markdown note string**: no name banner, generated heading, descendants,
system advisory, or Markdown rendering/reformatting. It uses the same
canonical one-layer Workflowy wire decoding as an ordinary `node.read`;
literal Markdown/HTML source, indentation, line endings, and trailing
whitespace are otherwise preserved. No metadata stripping or extra newline.

The file is strict UTF-8 without a BOM. Its parent directory must already
exist. An existing destination is replaced atomically only after encoding
and writing succeed; an encoding/write failure leaves it untouched. No
lossy replacement of invalid Unicode is performed.

The tool returns a small acknowledgement (`output_file`, `node_id`,
`bytes_written`, `encoding`, `success`), not the document. Any active system
advisory remains on that acknowledgement, **never in the exported file**.
`output_file` requires `as_raw_node=true` (the default); combining it with
structured-node mode is rejected. Omit `output_file` (or pass `null`) for
the unchanged ordinary read behavior. UUIDs, unique prefixes, and AP-IDs
use the existing shared handle resolver. No cache/journal writes or
render-pipeline changes are introduced by this artifact-delivery option.

## SCRY includes the requested root's note

`node(verb="scry", params={"root_handle": "[ap:K7M2QF]"})` returns the
requested root's full note at `root.note`, plus its descendants. Size limits
reserve the root even when it occurs after descendants in the flat cache;
a retained child can no longer silently become the reported root.

With `output_file` pointing to a `.json` file, the existing SCRY exporter
preserves its children-only `nodes` layout and adds `export_root_note`
alongside `export_root_id` / `export_root_name`. The companion Markdown
includes the root note before the children, using the same fenced-note
format as child notes. Original/backup artifacts retain it too. Root
content comes from the same subtree snapshot, with no additional live GET.
Existing Dock guards, coherence advisories, and child numbering are unchanged.

SCRY remains a structured subtree export. For **only one note's Markdown
string**, without system framing or export metadata, use `node.read` with
`output_file` as described above.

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
