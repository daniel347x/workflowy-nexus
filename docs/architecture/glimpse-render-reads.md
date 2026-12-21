# Multi-node reads: cache projections and serving-loop ownership

Tags: `slices`, `glimpse-render`, `ra-workflowy-cache`, `mci`,
`ra-carto-jobs`, `node-ops`, `nexus--mcp-api`.

This is the **current implementation**, inspected at `8ed8aac1`, not the
off-loop design. The related transport diagram is
[Daemon HTTP](nexus-daemon-http.md); the effectful refresh controller is in
[Cartographer refresh](carto-refresh.md). Neither diagram means that an
`async def` runs in a worker.

## Current path

```mermaid
flowchart TD
    MCP["MCP family call"]
    WS["Browser Apply / modal / row / scoped Lightning"]
    Boundary["dispatch_operation / _ws_cache_boundary<br/>one operation capture"]
    Pin["OperationCacheSnapshot<br/>exact immutable CacheView and dirty set"]
    Archive["_mcp_archive_operation_invoker<br/>_invoke_archive_overlay"]
    Hydrate["Existing archive data worker<br/>request-owned hydrated read view"]
    Context["archive_operation_scope<br/>scope / served-node / elision bookkeeping"]
    Stage0["Origin-specific async Stage 0<br/>config and broker waits<br/>shared handle resolution"]
    Lens["_project_render_lens_from_cache<br/>await prepare_selection_topology<br/>then synchronous evaluate_lens"]
    LensRoots["Stage-0 resolver closures called during evaluation<br/>archive scope / service / corrections"]
    Tree["build_lens_result_tree<br/>effective-leaf algebra and connective tree"]
    Sift["build_selected_subtree_from_forest<br/>build_search_predicate / rx.search"]
    Other["_glimpse_root_uuid_from_cache<br/>_glimpse_slice_group_from_cache<br/>_lightning_rod_from_cache"]
    Stage1["Synchronous Stage 1<br/>build_slice_subtree_from_cache<br/>build_selected_subtree_from_cache<br/>build_stage1_base_tree / gather_tags_in_subtree"]
    Tail["Synchronous render_stage2_filter_sort<br/>get_client; sort / since / focus<br/>materializer / composer / canonical rows"]
    Modal["Modal siblings<br/>same Stage-1 primitives and Stage-2 preparation<br/>composition / rows / pre-rendered row views"]
    Grep["Synchronous _render_sift_grep_result<br/>_sift_grep_documents / search_note_documents"]
    Search["_node_search_impl / _anchor_search_impl<br/>loop-side resolution and awaited facts"]
    Walk["Synchronous scoped traversal<br/>completed exclusion / document selection<br/>_note_grep_report"]
    Export["export_nodes_impl<br/>loop-side snapshot and dirty policy"]
    CPU["await run_carto_cpu<br/>empty Context; retain and join exact future"]
    ExportData["_project_cached_export<br/>explicit CacheView; scoped OR RAW children<br/>whole-vault list remains an alias"]
    Scry["workflowy_scry / bulk_export_to_file_impl<br/>live traversal awaits, when explicitly selected"]
    ScryTail["Synchronous hierarchy / depth / preview / file tail<br/>selected archive notes hydrated separately"]
    Deliver["Existing advisory / file / modal / response shaping"]
    Loop["Daemon serving loop<br/>all unmarked synchronous boxes execute here"]
    Facts["index_facts_async<br/>heavy or archive misses use existing data worker<br/>a prepared index does not offload its consumer"]

    MCP --> Boundary
    WS --> Boundary
    Boundary --> Pin --> Archive
    Archive --> Hydrate --> Context --> Stage0
    Archive --> Context
    Pin --> Stage0
    Stage0 --> Lens --> LensRoots --> Tree --> Sift
    Stage0 --> Other --> Stage1 --> Tail
    Stage0 --> Modal
    Lens --> Facts
    Other --> Facts
    Search --> Facts
    Sift --> Tail
    Sift --> Grep
    Stage1 --> Grep
    Stage0 --> Search --> Walk
    Stage0 --> Export --> CPU --> ExportData
    ExportData --> Deliver
    ExportData --> Scry --> ScryTail
    Tail --> Deliver
    Grep --> Deliver
    Walk --> Deliver
    Modal --> Deliver
    ScryTail --> Deliver
    Loop -. "executes, not a separate process" .-> Stage1
    Loop -.-> Sift
    Loop -.-> Tail
    Loop -.-> Walk
    Loop -.-> ScryTail
```

## What is already first-class

- `capture_operation_cache` and `cache_operation_boundary` capture and retain
  one immutable generation. `pinned_view(obj)` proves the exact container by
  identity on the owning task; it does not compare content, reload a
  snapshot, or copy the account.
- `run_carto_cpu` already accepts immutable view references and owned data.
  It submits to the default executor with a fresh empty `Context`, shields
  the retained future, and joins that exact future before returning or
  observing cancellation. It creates no writer or separate cache.
- `export_nodes_impl` already makes that handoff to `_project_cached_export`.
  Its client, snapshot proof, dirty checks and refresh policy stay on the
  loop. Scoped selection uses the supplied view's carried topology. A
  whole-vault export aliases the published node list.
- `index_facts_async` prepares carried facts off-loop for heavy misses and
  archive read views. The subsequent traversal, regex matching, sorting and
  composition are still synchronous at the listed call sites.
- Dock inventory `WorkFlowyClientNexus.list_note_sessions` already joins its
  data-only `_project_note_sessions` worker. Symbol projection also has
  joined data phases. These are precedents, not reasons to add another
  executor or wrap an entire tool coroutine.

## The boundaries that cannot be moved wholesale

| Boundary | Current responsibility |
| --- | --- |
| `_build_lens_stage0_snapshot_from_config` | Builds a snapshot-backed context, but its resolver closures also record archive scope, invoke archive-aware resolution and record or discard handle corrections. `evaluate_lens` calls them while evaluating atoms. Transport-free does not mean free of task-local effects. |
| `evaluate_lens` and `build_lens_result_tree` | Borrow an exactly pinned map on the loop; otherwise copy a caller-private map. Their current implicit `pinned_view` proof must not simply run in an empty worker Context. The Stage-1 primitives already accept explicit worker views. |
| `_invoke_archive_overlay` | Hydrates originals in the existing data worker, records elision disclosure on the operation, installs the request's read view, and invokes the handler inside `archive_operation_scope`. No original note body becomes a new published cache. |
| `render_stage2_filter_sort` | Calls `get_client`, uses the client's pure class utilities, proves the view implicitly for repository projection, queries scoped source facts, applies task-local coherence advisories and optionally writes the requested file. Its whole body is not currently a data-only worker. |
| `_render_sift_grep_result` | Uses the one line matcher and report formatter, then applies the operation's advisory and delivers the requested file or in-memory shape. |
| `_handle_render_slice_modal` | Owns correlated config reads, archive/root bookkeeping, modal snapshot storage and reply frames around inline projection, composition, row construction and optional per-row pre-rendering. |
| `_glimpse_dispatch_dom_capture` and scoped DOM Lightning | Consume a browser-owned captured forest, not another account cache. DOM acquisition and broker replies belong to the loop; the supplied forest's projection and composition are data work. `cache_sourced` explicitly controls advisory provenance. |
| `workflowy_scry` / `bulk_export_to_file_impl` | Cached export selection already offloads. Explicit live traversal still awaits the real client. Selected archive restoration records disclosure on the loop. Hierarchy, preview and delivery-file construction remain synchronous afterwards. |
| `_node_export_impl` / `_write_node_export_archive` | The cached selection already offloads. Archive formatting, verification, atomic file writing and catalog installation are a separate delivery tail, not another nodes-export fetch or cache publication. |
| Freeze and mutation paths | Freeze admission, write backstops, cache publication and the refresh controller remain with their existing owners. They are not read-projection work and are not moved by putting a read walk in a worker. |

`_node_search_impl` has two deliberately different inputs: one live note
read, or a pinned subtree. The subtree branch walks OR-truthy scoped child
buckets, prunes completed descendants and feeds the same grep formatter.
`_anchor_search_impl` first validates the Dock and live vocabulary, then
uses the canonical Stage-1 walk and that formatter. Neither branch performs
a live GET for every cached descendant.

## Observed stall and the GIL

The December 21 stack samples of Windows PID 110644 identify MainThread,
active with the GIL, in
`_project_render_lens_from_cache -> build_selected_subtree_from_forest ->
build_search_predicate._regex_pred -> rx.search`. Recursion depths differ
between samples, so the operation was traversing different branches. The
samples do not time an individual regex call or identify its query.

Ordinary Python computation in an executor yields the GIL periodically;
it no longer monopolizes the serving loop for an entire traversal. That
does **not** make a native regex call preemptible. In CPython `v3.13.7`,
`Modules/_sre/sre.c`, `_sre_SRE_Pattern_search_impl` calls `sre_search`
without releasing the GIL; neither that file nor `sre_lib.h` has a
GIL-release wrapper. A long individual match can delay every Python
thread. Thread offload is neither a universal latency bound nor native
crash isolation. It is not the independent startup responder.

An offline check used Windows CPython 3.13.7 and the 100 largest notes in
the 86,611-node snapshot at 17:10:09 UTC, before the sampled incident.
The largest note had 1,044,939 characters. Ten realistic regex patterns
were searched once per note with `IGNORECASE | DOTALL`: simple refresh
phrases, the thread/refresh/cache history unions, and `map.*refresh`,
`main.*thread`, `worker.*process`, `coherence.*barrier`.

Across 1,000 calls, the maximum was **0.413838 seconds**, for
`worker.*process` on a 389,761-character target; total matching time was
4.645357 seconds. No call exceeded one second. The exact incident query
was not present in the dumps or daemon log. This is a measured sample,
not a bound on other patterns, archive contents or future notes.

Snapshot filename:
`20261221-121009-153524_pid110644_nodes_export_snapshot.json`.
SHA-256:
`01434c2333c0ee5815b489953860df6799eccbaa54e6ed5f5d4574e938458186`.

## Source landmarks

- `server.py`: `_mcp_archive_operation_invoker`,
  `_invoke_archive_overlay`, `_build_lens_stage0_snapshot_from_config`,
  `_project_render_lens_from_cache`, `_lightning_rod_render_lens`,
  `_lightning_rod_from_cache`, `_glimpse_slice_group_from_cache`,
  `_glimpse_root_uuid_from_cache`, `render_stage2_filter_sort`,
  `_render_sift_grep_result`, `_node_search_impl`, `_anchor_search_impl`,
  `_handle_render_slice_modal`, `_glimpse_dispatch_dom_capture`,
  `_handle_render_lightning_dom_capture`, `_node_export_impl`,
  `_write_node_export_archive`.
- `lens_engine.py`: `evaluate_lens`, `build_lens_result_tree`.
- `f8_slice_policy.py`: the Stage-1 selectors, expansion plan and explicit
  view parameters; `lightning_rod_search.py`: `build_search_predicate`.
- `cache_index.py`: `pinned_view`, `index_facts`, `index_facts_async`;
  `coherence/operation_cache.py`: the operation boundary and archive scope.
- `client/api_client_etch.py`: `export_nodes_impl`,
  `_project_cached_export`, `bulk_export_to_file_impl`;
  `client/api_client_nexus.py`: `workflowy_scry` and the shared materializer.
- `carto_job_runtime.py`: `run_carto_cpu`.
