> **A real beacon slice from this project itself:** the new `#dock-peek` slice of this repository, the ten functions behind `anchor(verb='dock.peek')`. Everything below is the tool's own output, saved unchanged.\
> Made with `lightning_rod(verb='render_tags', params={'root_handle': '7834ca3d', 'tags': ['dock-peek'], 'repository_view': True, 'headings_only': True, 'output_file': '/mnt/c/tmp/9EKHYS/assets-a2/render/dock-peek-slice.md'})`, where `7834ca3d` is this repository's source map in Workflowy.

# `src/workflowy_mcp/dock_peek_metrics.py`

## function `build_source_metrics_for_ids(nodes_by_id, node_ids)`

Labels: mci-cache-index, glimpse-render, nexus--anchors, dock-peek

The four numbers on each peek row and render heading (children, descendants, own size, subtree size) for exactly the ids asked, counted over each node's whole cached subtree, completed and hidden nodes included; an unknown id stays unknown, never zero.

## function `apply_dock_peek_recency(rows)`

Labels: nexus--mcp-api, nexus--anchors, dock-peek

The to-do rules, in one place for both output shapes: completed rows are hidden unless include_completed=true; recent=N keeps the N newest rows by modified (or created) time; sort_by and sort_direction only order the rows that were kept; missing timestamps sink last.

## function `format_dock_peek_metrics(metrics)`

Labels: nexus--anchors, dock-peek

Formats the four metrics as ' ▸N · desc:N · self:size · tree:size', the same suffix on dock.peek rows, the Dock header and render headings.

# `src/workflowy_mcp/mcp_api_registry.py`

## async function `dispatch_operation(registry: OperationRegistry, verb: Any, params: Any, error_logger, operation_boundary, mutation_admission, exception_mapper, result_finalizer, operation_invoker)`

Labels: nexus--mcp-api, ra-coherence, dock-peek

One dispatcher behind all eight tools: validates the verb and its params, admits writes, runs the handler inside the cache boundary, and when a known verb fails adds one help line naming that verb's exact describe call (typed search-literal errors return their short remedy instead).

# `src/workflowy_mcp/server.py`

## async function `_resolve_generic_node_handle(node_id: str)`

Labels: handle-resolution, dock-peek

Turns what the agent passed (a full UUID, its 8-hex first segment, a unique longer prefix or an [ap:...] Anchor Point) into one node UUID; plain-node slots never accept a source-code symbol.

## async function `_resolve_note_session_config(target_tab)`

Labels: nexus--config, nexus--anchors, dock-peek

Asks the connected Workflowy tab for the extension's settings: which tags mark an Anchor Dock (#wfy-ns by default), the global tags and the default parent. Fails loudly with NoLiveWorkflowyTabError when no tab is connected; the raw reply also teaches the daemon the extension's archive folder.

## function `_render_dock_peek_raw_text()`

Labels: nexus--mcp-api, nexus--anchors, dock-peek

Writes the compact text an agent reads back from dock.peek: a header naming the Dock, the selection and how many completed rows were hidden, then one row per item with its AP-ID or short handle, its full name with tags, the Dock and completed markers and the four metrics.

## async function `_anchor_dock_peek_impl(dock_handle: str, target_tab)`

Labels: nexus--mcp-api, nexus--anchors, dock-peek

dock.peek: checks the handle is an Anchor Dock, walks its direct children (every level with recursive=true, stopping at nested Docks unless descend_policy='all') and gives each row its four size metrics; one recency policy then picks the rows and one serializer writes the compact text (detail='full' returns JSON).

## function `build_anchor_registry()`

Labels: nexus--mcp-api, nexus--anchors, dock-peek

Registers the anchor tool's verbs, dock.peek among them, with their parameters, documentation and handlers; this registry is the one source for dispatch, describe and schemas. Only dock.render registers include_rows.

## async function `anchor(verb: str, params)`

Labels: nexus--anchors, dock-peek

The public anchor tool: every anchor(verb=..., params=...) call, dock.peek included, enters here and goes to the one shared dispatcher.
