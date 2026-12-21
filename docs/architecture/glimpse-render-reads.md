# Multi-node reads: cache projections and serving-loop ownership

Tags: `slices`, `glimpse-render`, `ra-workflowy-cache`, `mci`,
`ra-carto-jobs`, `node-ops`, `nexus--mcp-api`.

This is the **current implementation**, inspected at `8ed8aac1` and
rechecked after the comment-only `d16133ab` update, not the off-loop design.
The related transport diagram is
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
    Hydrate["await cache_index._data_worker<br/>archive hydration into request-owned read view"]
    Context["archive_operation_scope<br/>_OPERATION_CACHE_SNAPSHOT.archive.state<br/>scope / served-node / elision bookkeeping"]
    Stage0["Origin-specific async Stage 0<br/>config and broker waits<br/>shared handle resolution"]
    Lens["_project_render_lens_from_cache<br/>await prepare_selection_topology<br/>then synchronous evaluate_lens"]
    LensRoots["Current atom: Stage-0 resolver closures<br/>archive scope / service / corrections"]
    LensAtom["Current atom: synchronous Stage-1 projection<br/>effective-leaf extraction"]
    Tree["build_lens_result_tree<br/>effective-leaf algebra and connective tree"]
    Sift["build_selected_subtree_from_forest<br/>build_search_predicate / rx.search"]
    Other["_glimpse_root_uuid_from_cache<br/>_glimpse_slice_group_from_cache<br/>_lightning_rod_from_cache"]
    Symbols["_lightning_rod_render_symbols<br/>joined resolution phases, then own synchronous selection"]
    Scoped["_project_slice_base_tree_for_scoped_lightning<br/>own raw or slice base projection"]
    Stage1["Synchronous Stage 1<br/>build_slice_subtree_from_cache<br/>build_selected_subtree_from_cache<br/>build_stage1_base_tree / gather_tags_in_subtree"]
    Tail["Synchronous render_stage2_filter_sort<br/>get_client; sort / since / focus<br/>materializer / composer / canonical rows"]
    Modal["Modal siblings<br/>same Stage-1 primitives and Stage-2 preparation<br/>composition / rows / pre-rendered row views"]
    Grep["Synchronous _render_sift_grep_result<br/>_sift_grep_documents / search_note_documents"]
    Search["_node_search_impl / _anchor_search_impl<br/>loop-side resolution and awaited facts"]
    Preview["_purge_preview_impl<br/>tag and slice-group preview<br/>own synchronous plan / occurrence walk / fingerprint"]
    Peek["_anchor_dock_peek_impl<br/>own synchronous recursive rows / metrics / recency"]
    Merge["_merge_slice_groups / _merge_persist_lens_impl<br/>synchronous read planning / simulation / verification"]
    Writes["Existing Q4 tag mutation and configuration commit<br/>not a read projection"]
    Walk["Synchronous scoped traversal<br/>completed exclusion / document selection<br/>_note_grep_report"]
    Export["export_nodes_impl<br/>loop-side snapshot and dirty policy"]
    CPU["await carto_job_runtime.run_carto_cpu<br/>export and Cartographer-aware data seam"]
    ExportData["_project_cached_export<br/>explicit CacheView; scoped OR RAW children<br/>whole-vault list remains an alias"]
    Scry["workflowy_scry / bulk_export_to_file_impl<br/>live traversal awaits, when explicitly selected"]
    ScryTail["Synchronous hierarchy / depth / preview / file tail<br/>selected archive notes hydrated separately"]
    Deliver["Existing advisory / file / modal / response shaping"]
    Finalizer["MCP result finalizer, still in boundary<br/>scope roots feed left-out footer<br/>served handles and loaded elisions feed banner"]
    Loop["Daemon serving loop<br/>all unmarked synchronous boxes execute here"]
    Facts["index_facts_async<br/>heavy or archive misses use cache_index._data_worker<br/>prepared facts do not offload their consumer"]
    General["cache_index._data_worker<br/>general joined empty-Context data seam<br/>same default executor, no Cartographer control latch"]

    MCP --> Boundary
    WS --> Boundary
    Boundary --> Pin --> Archive
    Archive --> Hydrate --> Context --> Stage0
    Archive --> Context
    Pin --> Stage0
    Stage0 --> Lens --> LensRoots --> LensAtom
    LensAtom -- "next atom in the same synchronous evaluation" --> Lens
    Lens -- "all atoms combined" --> Tree --> Sift
    Stage0 --> Other --> Stage1 --> Tail
    Stage0 --> Symbols --> Stage1
    Stage0 --> Scoped --> Stage1
    Stage0 --> Modal
    Lens --> Facts
    Other --> Facts
    Search --> Facts
    Facts --> General
    Hydrate -. "same module" .-> General
    Sift --> Tail
    Sift --> Grep
    Stage1 --> Grep
    Stage0 --> Search --> Walk
    Stage0 --> Preview --> Deliver
    Stage0 --> Peek --> Deliver
    Stage0 --> Merge --> Stage1
    Merge --> Writes
    Stage0 --> Export --> CPU --> ExportData
    ExportData --> Deliver
    ExportData --> Scry --> ScryTail
    Tail --> Deliver
    Grep --> Deliver
    Walk --> Deliver
    Modal --> Deliver
    ScryTail --> Deliver
    Deliver -- "MCP results only" --> Finalizer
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
- There are currently **two executor-submission modules**, not one
  universal data funnel. `cache_index._data_worker` is the general read-side
  joined, empty-Context default-executor seam. `index_facts_async`, archive
  hydration, Dock inventory, SCRY note restoration and archive catalog
  background preparation use it. `run_carto_cpu` separately implements the
  same future-join mechanics, with a phase name, keyword arguments and
  Cartographer job-control policy around them.
- With no Cartographer control, `run_carto_cpu` gives an ordinary read no
  stronger interpreter isolation or scheduling guarantee than
  `_data_worker`. In a real Cartographer context it checks the original
  owning task, forbids a second unjoined data future, retains that future
  on the control, records the phase and first worker failure, then runs the
  cooperative checkpoint only after the worker joins. Export inside a
  refresh already exercises that branch. `_data_worker` has no such latch
  or checkpoint. Both modules use the same default executor; neither is a
  separate pool or a second cache authority.
- `export_nodes_impl` already makes that handoff to `_project_cached_export`.
  Its client, snapshot proof, dirty checks and refresh policy stay on the
  loop. Scoped selection uses the supplied view's carried topology. A
  whole-vault export aliases the published node list.
- `index_facts_async` prepares carried facts off-loop for heavy misses and
  archive read views. The subsequent traversal, regex matching, sorting and
  composition are still synchronous at the listed call sites.
- Dock inventory `WorkFlowyClientNexus.list_note_sessions` already joins its
  data-only `_project_note_sessions` worker through `_data_worker`.
  Symbol projection also has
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

## Route inventory, including read phases inside mutations

The first diagram's initial inventory omitted several callers. The
complete disposition of those additional routes is below. A shared
primitive does not mean its caller already offloads it.

| Origin | Current route |
| --- | --- |
| Lightning Rod `render_symbols` / `render_nodes` | `_lightning_rod_render_symbols` has joined resolution phases, but its final `build_selected_subtree_from_cache` call is synchronous on the loop, followed by the drawn `render_stage2_filter_sort`. |
| `slice_group.merge.render` | The registry's `_merge_render` delegates to `_render_recipe`, then the drawn `_lightning_rod_render_lens`; it does **not** call the mutating `_merge_slice_groups`. |
| `_merge_slice_groups` | The older mutating merge owner has its own synchronous per-group Stage-1 projection, coverage, collision, private-overlay simulation and fresh verification. Actual Q4 tag sends and generated-group persistence stay in that effectful orchestrator. |
| `_merge_persist_lens_impl` | The current recursive persistence owner synchronously calls `evaluate_lens`, `build_lens_result_tree`, tag-plan and collision walks, private-overlay simulation and fresh verification. `_tag_batch_impl` and the later locked T2 configuration commit are its mutations, not projection work. |
| `_project_slice_base_tree_for_scoped_lightning` | Own synchronous raw-root or slice Stage-1 call on the loop after its existing acquisition and fact preparation; it does not call either MCP root/slice originator. |
| `simulate_merge_projection` | A synchronous policy helper loops over the requested starts, calls `build_stage1_base_tree` on the supplied private overlay or explicit verification view, and walks the resulting ids. Both merge mutation owners call it; `verify_merge_projection` reuses it on the fresh source. |
| Recursive `anchor.dock.peek` | Own synchronous stack walk, row metrics, recency selection, collision queries and compact/full formatting in `_anchor_dock_peek_impl`. It does not pass through Stage 1 or Stage 2. |
| `anchor.dock.render` | Reaches `_glimpse_root_uuid_from_cache`; a push instead reaches `_glimpse_push_slice_to_modal` and the browser Apply path. |
| `lightning_rod.gather` | Reaches `_lightning_rod_from_cache`, whose own synchronous branch calls `gather_tags_in_subtree` and the separate tag-domain `render_tags_outline` serializer. |
| `tag.purge.preview` | Reaches `_purge_preview_impl`; after loop-side config and resolution it synchronously compiles `plan_tag_family_purge`, including the occurrence scope walk, shared-use report and fingerprint. |
| `slice_group.purge.preview` | Reaches that same `_purge_preview_impl`, selecting the stored group's families and inherited root before the same synchronous compiler. |

These mutation consumers are included to expose the real read work, not
to describe them as read-only tools. Their pre-mutation and post-mutation
projections are distinct phases on the appropriate captured views. Their
HTTP writes, holds, post-write view capture and configuration commit belong
to the original mutation owner.

## The archive scope fact

`note_archive_scope` writes no separate ContextVar. It gets the current
task's `OperationCacheSnapshot.archive`, whose `ArchiveOperationContext`
contains one mutable per-invocation `ArchiveOperationState`. It adds
deduplicated root ids to that state's locked `_scope_roots` list.
`archive_operation_scope` installs and resets the archive-bearing snapshot
through the existing `_OPERATION_CACHE_SNAPSHOT`.

Inside `evaluate_lens`, the current atom's resolver records this fact,
then that atom projects. The next atom resolves only afterwards. The
feedback edge in the diagram is this existing synchronous interleaving,
not a worker or an async effect driver.

After the handler, but before the operation boundary resets, the MCP
result finalizer calls `_apply_archive_footer`. In fallback mode, for the
flag verbs and a successful result, `_archive_left_out_count` intersects
`state.scope_roots` with the pinned footprint's planted archive chains to
count omitted archives. Include mode has no left-out footer. Elision
disclosure is **not** read from scope roots: `_apply_archive_banner`
separately reads `overlay.elided_ids` and `state.loaded_elision_count`.
The same banner also reads the distinct `state.served` handle ledger.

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

### Hydrated archive originals

The live-note sample above contained **no hydrated archive originals**.
An additional offline run used the existing archive format parser and
visibility classifier in a separate Windows CPython 3.13.7 process,
against all 662 listed archive files and the 76,942-node live snapshot
at 17:56:14 UTC. It did not call `ensure_loaded`, synchronize the catalog
or contact the daemon. Classification found 580 active files, 81
superseded and one dormant. There were 14 resident elided records, all
14 visible in active archives.

The largest original note was 15,992,627 UTF-8 bytes, node
`588b800c-18e1-4cf2-8afe-a750cd3217d5`, in
`program-conversation-view-6MU3WV-unit-U27-oversized-353.json`.
The next largest were 2,181,844, 1,831,040, 1,738,472 and 1,724,943
bytes, in the U23 oversized archive.

All ten patterns were searched over every visible original, using the
same target-text helper and `IGNORECASE | DOTALL`: 140 calls completed.
Two individual calls exceeded one second. `main.*thread` took
**4.219120 seconds** on node
`87db3e4a-8aca-4e86-982e-f65ed915829f` (1,831,040 note bytes,
1,823,858 target characters), and **1.235776 seconds** on node
`d28ceeed-1a4d-4701-9849-09c2b9b6325e` (1,066,347 note bytes).
Both are in
`program-conversation-view-6MU3WV-unit-U23-oversized-353.json`.
This is an ordinary wildcard pattern, not a nested-quantifier stress
case. It demonstrates a real residual native-call stall; it does not
identify the original incident query or impose a bound on other calls.

| Pattern | Maximum single call, seconds |
| --- | ---: |
| `map\.refresh` | 0.096614 |
| `map refresh` | 0.012123 |
| Thread / event-loop / GIL history union | 0.111738 |
| Refresh / job / barrier history union | 0.015551 |
| Thread / foreground / process history union | 0.099098 |
| Cache / journal / epoch history union | 0.003335 |
| `map.*refresh` | 0.003411 |
| `main.*thread` | 4.219120 |
| `worker.*process` | 0.073657 |
| `coherence.*barrier` | 0.093910 |

The snapshot was
`20261221-125614-124528_pid110644_nodes_export_snapshot.json`,
SHA-256
`0ea9aabbf03733fad18d7264ed10c5cef9b3cef4435429ef88f82f7fc91e3d64`.
The U23 original's pinned whole-file SHA-256 was
`6328d1fefac71f9a5ba45afa9c34e9bb135424a8dbd0a7ec66980a8722efbcf9`;
the U27 original's was
`f6d67a53cca83cf494776d6508b0a51eedee805234845e886cadf4a9e05b9298`.
Only metadata and timing results are recorded here, not original notes.

## Source landmarks

- `server.py`: `_mcp_archive_operation_invoker`,
  `_invoke_archive_overlay`, `_build_lens_stage0_snapshot_from_config`,
  `_project_render_lens_from_cache`, `_lightning_rod_render_lens`,
  `_lightning_rod_from_cache`, `_glimpse_slice_group_from_cache`,
  `_glimpse_root_uuid_from_cache`, `render_stage2_filter_sort`,
  `_render_sift_grep_result`, `_node_search_impl`, `_anchor_search_impl`,
  `_handle_render_slice_modal`, `_glimpse_dispatch_dom_capture`,
  `_handle_render_lightning_dom_capture`, `_node_export_impl`,
  `_write_node_export_archive`, `_lightning_rod_render_symbols`,
  `_project_slice_base_tree_for_scoped_lightning`,
  `_merge_slice_groups`, `_merge_persist_lens_impl`,
  `_purge_preview_impl`, `_anchor_dock_peek_impl`.
- `lens_engine.py`: `evaluate_lens`, `build_lens_result_tree`.
- `f8_slice_policy.py`: the Stage-1 selectors, expansion plan and explicit
  view parameters; `lightning_rod_search.py`: `build_search_predicate`.
- `cache_index.py`: `_data_worker`, `pinned_view`, `index_facts`,
  `index_facts_async`;
  `coherence/operation_cache.py`: the operation boundary and archive scope.
- `client/api_client_etch.py`: `export_nodes_impl`,
  `_project_cached_export`, `bulk_export_to_file_impl`;
  `client/api_client_nexus.py`: `workflowy_scry` and the shared materializer.
- `carto_job_runtime.py`: `run_carto_cpu`.
- `merge_slice_groups_policy.py`: `simulate_merge_projection`,
  `verify_merge_projection`; `archive_context.py` and `server.py`:
  `note_archive_scope`, `ArchiveOperationState`,
  `_mcp_operation_result_finalizer`, `_apply_archive_footer`,
  `_archive_left_out_count`, `_apply_archive_banner`.
