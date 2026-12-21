# Multi-node reads: cache projections and serving-loop ownership

Tags: `slices`, `glimpse-render`, `ra-workflowy-cache`, `mci`,
`ra-carto-jobs`, `node-ops`, `nexus--mcp-api`.

This is the **current implementation** of the complete Track 4 route migration,
building on the cleared `5be8d799` ground truth. Lens and sift projection,
cache Stage 1, shared render and grep tails, node/Dock search, metadata,
Dock inventories, purge previews, presentation, symbols, SCRY/export and
mutation-read planning now join data workers. The route inventory names each
data boundary and the original effect owner that remains on the loop.

The three existing Markdown modal compose rails now use that same owner,
not copied-Context `to_thread`. Their existing implementations and shared
context builder are pure class utilities with required map/view operands;
the instance `_modal_cache_nodes_by_id` remains the loop acquisition owner.
The diagnostic forest walk is joined too. Scoped Lightning's durable raw
and slice base projections also join their existing Stage-1 selectors.
The related transport diagram is
[Daemon HTTP](nexus-daemon-http.md); the effectful refresh controller is in
[Cartographer refresh](carto-refresh.md). Neither diagram means that an
`async def` runs in a worker.

## Ownership summary

```mermaid
flowchart TD
    Entry["Existing read or mutation-read owner"]
    Pin["Loop: exact operation view and captured operands"]
    Resolve["Loop: root and recipe-order atom resolution<br/>scope, service, correction and disclosure writers"]
    General["cache_index._data_worker<br/>one submission / empty Context / exact-future join"]
    Carto["run_carto_cpu policy adapter<br/>task check / phase / exact-future binder / failure latch"]
    Data["Worker: existing projection / algebra / sift / grep<br/>sort / focus / metrics / composer / rows"]
    Finish["Original loop owner<br/>advisory / response / existing mutation authority"]
    File["Joined requested file write<br/>chosen advised text or clean repository document"]
    Entry --> Pin --> Resolve --> General --> Data --> Finish
    Carto --> General
    Pin -. "same immutable references; no account copy" .-> Data
    Finish --> General --> File
```

## Incident-path data and effect boundaries

```mermaid
flowchart TD
    Boundary["dispatch_operation / cache_operation_boundary"]
    Archive["Loop: archive decision and operation state<br/>joined ensure_loaded and hydration"]
    Stage0["Loop: origin-specific configuration and handle resolution"]
    Atoms["Loop: evaluate_lens_for_read<br/>iter_lens_atoms / _resolve_lens_atom in recipe order"]
    Eval["Worker: evaluate_lens<br/>Stage 1 / effective-leaf algebra"]
    Tree["Worker: build_lens_result_tree"]
    Sift["Worker: build_selected_subtree_from_forest<br/>unchanged smart / regex predicate"]
    Other["Loop: raw root / saved slice / Lightning owner"]
    Select["Worker: Stage-1 selector / slice funnel<br/>curated pivot / tag gather and serializer"]
    Stage2["Loop: _render_stage2_read"]
    Render["Worker: render_stage2_filter_sort<br/>sort / since / focus / metrics / composition / rows"]
    Grep["Loop: _render_sift_grep_result"]
    Report["Worker: _project_sift_grep_result<br/>documents / controls / search_note_documents"]
    Search["Loop: node.search / anchor.search<br/>resolution / Dock validation / scope notes"]
    Walk["Worker: _project_node_search / _project_anchor_search<br/>scope walk / completion / matching / report"]
    Metadata["Loop: metadata, Dock inventory and peek owners<br/>acquisition / validation / vocabulary / scope"]
    MetaData["Worker: metadata and ancestor composition<br/>inventory rows / peek metrics and recency"]
    Purge["Loop: _purge_preview_impl<br/>family and root resolution"]
    PurgeData["Worker: _project_purge_preview<br/>occurrences / shared use / fingerprint"]
    Deliver["Loop: existing advisory and result shaping<br/>joined requested file delivery"]
    Finalizer["Loop, still in boundary: archive footer and banner"]
    Boundary --> Archive --> Stage0
    Stage0 --> Atoms --> Eval --> Tree --> Sift
    Stage0 --> Other --> Select
    Sift --> Stage2 --> Render --> Deliver
    Select --> Stage2
    Sift --> Grep --> Report --> Deliver
    Select --> Grep
    Stage0 --> Search --> Walk --> Deliver
    Stage0 --> Metadata --> MetaData --> Deliver
    Stage0 --> Purge --> PurgeData --> Deliver
    Deliver --> Finalizer
```

Every worker receives the exact map and explicit `CacheView` operand.
Effectful `LensEvalContext` resolvers are removed from the data handoff.
Caller-private maps explicitly carry `view=None`; they do not masquerade
as operation-pinned maps.

## Existing authorities retained

- `capture_operation_cache` and `cache_operation_boundary` capture and retain
  one immutable generation. `pinned_view(obj)` proves the exact container by
  identity on the owning task; it does not compare content, reload a
  snapshot, or copy the account.
- `cache_index._data_worker` is now the **one submission and join
  implementation** shared by general read-data work and `run_carto_cpu`.
  It submits to the default executor in an empty `Context`, shields and
  joins the exact future through repeated cancellation, and gives a worker
  failure precedence over waiter cancellation. Keyword operands remain
  plain data; `_on_submit` is a loop-only binder called before awaiting.
- With no Cartographer control, `run_carto_cpu` gives an ordinary read no
  stronger interpreter isolation or scheduling guarantee than
  `_data_worker`. In a real Cartographer context it checks the original
  owning task, forbids a second unjoined data future, retains that future
  on the control, records the phase and first worker failure, then runs the
  cooperative checkpoint only after the worker joins. Export inside a
  refresh already exercises that branch. `_data_worker` has no such latch
  or checkpoint. The policy adapter delegates to the general owner; neither is a
  separate pool or a second cache authority.
- `export_nodes_impl` already makes that handoff to `_project_cached_export`.
  Its client, snapshot proof, dirty checks and refresh policy stay on the
  loop. Scoped selection uses the supplied view's carried topology. A
  whole-vault export aliases the published node list.
- `index_facts_async` prepares carried facts off-loop for heavy misses and
  archive read views. The subsequent traversal, regex matching, sorting and
  composition are joined separately on migrated routes, not presumed
  off-loop merely because their facts were prepared.
- Dock inventory `WorkFlowyClientNexus.list_note_sessions` already joins its
  data-only `_project_note_sessions` worker through `_data_worker`.
  Symbol projection's scan and tier read rails also join `_data_worker`.
  Formal UUID/AP resolution and the separately captured live symbol view
  remain distinct; no read resolver coroutine runs on a private worker loop.

## The boundaries that cannot be moved wholesale

| Boundary | Current responsibility |
| --- | --- |
| `_build_lens_stage0_snapshot_from_config` | Builds the one snapshot and effectful resolver closures. `evaluate_lens_for_read` calls them on the original loop in recipe order before the data handoff. |
| `evaluate_lens` and `build_lens_result_tree` | Pure workers use the explicit view and exact map. The one recursive projection/algebra engine consumes ordinary resolved atom operands; no resolver callback or implicit pinned proof reaches it. |
| `_invoke_archive_overlay` | Hydrates originals in the existing data worker, records elision disclosure on the operation, installs the request's read view, and invokes the handler inside `archive_operation_scope`. No original note body becomes a new published cache. |
| `render_stage2_filter_sort` / `_render_stage2_read` | Pure data implementation uses class utilities and explicit-view metrics and repository projection. The async owner applies advisories and chooses file bytes only after joining. Early, empty-window and stale-focus returns carry no delivery text. Repository files keep their separate clean document; ordinary files keep advised screen bytes. |
| `_render_sift_grep_result` | Joins `_project_sift_grep_result`, including document production, controls, lazy matching and the one report formatter; then applies loop-owned advisory and delivery policy. |
| Metadata, Dock inventory and peek | Live acquisition, resolution, vocabulary and scope recording stay on the loop. Row assembly, source queries, ancestor composition, peek recency and domain serialization join the data owner with explicit views. |
| `_purge_preview_impl` | Resolves the family and root on the loop before joining the complete occurrence plan, shared-use report and fingerprint producer; no mutation is moved into the worker. |
| `_handle_render_slice_modal` | Keeps correlated config reads and ordered root/lens/symbol resolution on the loop. Joins `_project_slice_modal_document` for selection, curated pivot, Stage 2, metrics, canonical rows and row pre-rendering before the unchanged reply. |
| `_handle_render_markdown_modal` | Joins diagnostic traversal and the existing snapshot, row-list and view class utilities with explicit map/view operands; reply ownership stays on the loop. Its multi-row mode delegates to the joined DOM composition owner. |
| `_glimpse_dispatch_dom_capture` and scoped DOM Lightning | Join normalization, occurrence-exact domain re-root, forest selection/gather and `_project_dom_capture_document` composition. Browser acquisition, cache acquisition, advisories and replies stay on the loop. `cache_sourced` explicitly controls provenance; requested files join only after the loop selects the advised bytes. |
| `workflowy_scry` / `bulk_export_to_file_impl` | Cached export selection stays joined. Explicit live traversal and ancestor reads still await the real client. Selected archive restoration records disclosure on the loop. Pure class utilities join hierarchy, depth, completeness, preview, terrain and Markdown composition. The loop applies the captured advisory before joining serialization and the four requested file writes. |
| `_node_export_impl` / `_write_node_export_archive` | One cached selection stays joined. The loop captures source markers and export time; the data implementation joins archive formatting, verification, atomic writing and byte read-back with pure hierarchy utilities. The original loop retains catalog installation and its warning-only policy before acknowledging. |
| Freeze and mutation paths | Freeze admission, write backstops, cache publication and the refresh controller remain with their existing owners. They are not read-projection work and are not moved by putting a read walk in a worker. |

`_node_search_impl` has two deliberately different inputs: one live note
read, or a pinned subtree. The subtree branch walks OR-truthy scoped child
buckets, prunes completed descendants and feeds the same grep formatter.
`_anchor_search_impl` first validates the Dock and live vocabulary, then
uses the canonical Stage-1 walk and that formatter. Neither branch performs
a live GET for every cached descendant.

## Route inventory, including read phases inside mutations

The cleared contract covers every route below. Each caller joins its own
data phases; a shared primitive alone is not evidence that a caller offloads it.

| Origin | Current route |
| --- | --- |
| Lens, sift, `slice_group.render`, `merge.render`, lens estate entries | Joined atom projection/algebra, connective tree, forest sift and scaffold classification; recipe-order resolution and disclosure remain on the loop. Joined render and grep tails. |
| Raw-root, saved slice and override, `anchor.dock.render` | Joined Stage 1, optional curated pivot and shared Stage 2; acquisition, boundaries and delivery policy remain on the loop. |
| Lightning `render_search`, `render_tags`, `gather` | Joined full selector or slice funnel, predicates and render/grep tails; gather joins its tag-domain serializer rather than a fake node renderer. |
| `node.search`, `anchor.search` | Joined whole producer and shared formatter, including completed exclusion, controls and lazy document consumption. Live note acquisition, Dock checks and scope writers remain on the loop. |
| Lightning Rod `render_symbols` / `render_nodes` | Ordered UUID/AP/archive/correction decisions stay on the loop. Joined symbol scan, scope/suppression, expansion, LCA/report, final selector, tier extraction/composition and shared Stage 2 receive explicit formal/live views and cancellation events. The pure Layer-4 static utility shares one sync/async error decorator with the legacy async adapter; no multi-node read uses a private event loop or live-client callback. |
| `slice_group.merge.render` | The registry's `_merge_render` delegates to `_render_recipe`, then the drawn `_lightning_rod_render_lens`; it does **not** call the mutating `_merge_slice_groups`. |
| `_merge_slice_groups` | Joins its own per-group Stage-1/effective-leaf algebra, LCA/start ordering, coverage, collision, private-overlay simulation, expected spine, operation/report assembly and fresh verification through the existing policy functions. Actual Q4 tag sends, post-write capture and generated-group persistence stay in the original coroutine with unchanged holds. |
| `_merge_persist_lens_impl` | Joins lens evaluation/materialization, expected ids, unpersistable-leaf walks, coverage, collision, private-overlay simulation, operation/report assembly and fresh verification. `_tag_batch_impl`, every existing hold, post-write capture and the locked T2 configuration commit remain with the original loop owner. |
| `_project_slice_base_tree_for_scoped_lightning` | Joins its own raw-root or slice Stage-1 call after loop-side acquisition, stored-root resolution and fact preparation. The scoped presentation owner now joins the later occurrence-exact domain re-root and forest selection too. |
| `simulate_merge_projection` | A synchronous policy helper loops over the requested starts, calls `build_stage1_base_tree` on the supplied private overlay or explicit verification view, and walks the resulting ids. Both merge mutation owners call it; `verify_merge_projection` reuses it on the fresh source. |
| Recursive `anchor.dock.peek` | `_anchor_dock_peek_impl` joins `_project_dock_peek` for the stack walk, explicit-view metrics, recency, scoped collisions and compact/full formatting. Identity facts are demanded at their original point in the worker. It does not use Stage 1 or Stage 2. |
| `anchor.dock.render` | Reaches `_glimpse_root_uuid_from_cache`; a push instead reaches `_glimpse_push_slice_to_modal` and the browser Apply path. |
| Browser Apply, modal refresh and rows | The existing Markdown snapshot, rows-only and single-view rails remain joined. Apply-slice now joins its complete document producer, including Stage 1, curated pivot, Stage 2, canonical rows and row pre-rendering; multi-row DOM composition joins the DOM producer. Transport and snapshot installation remain on the loop. |
| DOM capture, scoped DOM Lightning and live GLIMPSE | Forest computation is joined through the shared owner. DOM capture uses `_project_dom_capture_document`; live GLIMPSE uses `_project_live_glimpse_document` at both normal and output-file fallback sites. Scoped selection and gather call their existing pure primitives directly. Acquisition and explicit `cache_sourced` provenance remain unchanged. |
| Dock inventory, children, ancestors, point/Dock headers and live outline | Existing joined inventory is retained; remaining compact serialization and full-row aliases are now joined. Direct-child rows, ancestor and mirror walks, the shared explicit-view ancestor composer, point headers and the live outline formatter all join data phases. Live notes and reply frames stay on the loop. |
| SCRY, including file mode | Joined cached export and selected archive restoration retained. Joined source-order size selection, hierarchy, completeness/depth, preview, terrain and Markdown composition, serialization and requested file work. Live acquisition, selected archive disclosure and advisory applicability stay on the loop. |
| `node.export`, including verified files | `_project_cached_export` stays joined through the delegating Cartographer adapter with no second selector. Archive formatting, verification, atomic writing and byte read-back join the shared data owner; source markers and export time are captured on the loop, which retains catalog installation and warnings. |
| `tag.purge.preview` | Reaches `_purge_preview_impl`; after loop-side config and resolution it joins `_project_purge_preview`, including explicit-view occurrence/scope walks, shared-use report and fingerprint. |
| `slice_group.purge.preview` | Reaches that same owner and producer, selecting the stored group's families and inherited root on the loop before handing ordinary data to the shared worker. |

These mutation consumers are included to expose the real read work, not
to describe them as read-only tools. Their pre-mutation and post-mutation
projections are distinct phases on the appropriate captured views. Their
HTTP writes, holds, post-write view capture and configuration commit belong
to the original mutation owner.

All migrated rows keep their existing algorithms and feature semantics;
they are not disabled, narrowed, capped or timed out. The F8 expansion-plan
controller remains outside this unit as a control over the visible GUI tree.

## The archive scope fact

`note_archive_scope` writes no separate ContextVar. It gets the current
task's `OperationCacheSnapshot.archive`, whose `ArchiveOperationContext`
contains one mutable per-invocation `ArchiveOperationState`. It adds
deduplicated root ids to that state's locked `_scope_roots` list.
`archive_operation_scope` installs and resets the archive-bearing snapshot
through the existing `_OPERATION_CACHE_SNAPSHOT`.

`evaluate_lens_for_read` resolves every atom in recipe order on the loop,
so all scope writes finish before the projection worker begins. The pure
engine receives resolved roots, canonical identities, prefixes and
diagnostic operands, not the resolver closures. Successful results are
unchanged; on an already failing request, the first fault and later-atom
bookkeeping may differ. No step protocol or second compatibility driver
exists.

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

## Cancellation, activation and evidence

The admitted body and its cache boundary remain alive until the exact data
future joins, even after repeated cancellation. `DaemonLifecycle.run_admitted`
still shields that body. A planned restart keeps its existing drain budget
and failed-attempt behavior rather than cancelling accepted work; successful
exit still requires quiescence. No worker timeout, queue or new limit is added.

Native regex calls still share the GIL, including the measured 4.22-second
and 1.24-second archive calls above. The thread-only increment is the
explicitly accepted scope; Track 1's isolated startup responder is a separate
backstop, not a guarantee supplied by this change.

Focused evidence lives in `tests/test_read_projection_offload.py`, alongside
the affected existing semantic suites. It checks a real fast family call
during a heavy Python sift, independent exact views across publication,
no worker authority or private-map fallback, preserved archive-scope footers,
recipe-order resolution, one submission body, Cartographer policy and
repeated cancellation through real lifecycle drain accounting.

Nothing goes live until integration and **Dan restarts the Workflowy MCP
daemon**. This worker does not restart it or refresh the source map.

## Presentation data and effect boundaries

```mermaid
flowchart TD
    Modal["Loop: Apply-slice config and ordered resolution"]
    ModalData["Worker: _project_slice_modal_document<br/>selection / pivot / Stage 2 / rows / row pre-renders"]
    DOM["Loop: DOM source and best-effort cache acquisition"]
    Scoped["Worker: existing scoped domain / selector / gather primitives"]
    DOMData["Worker: _project_dom_capture_document<br/>shared preparation / focus / materializer / composer / rows"]
    Live["Loop: correlated live GLIMPSE acquisition"]
    LiveData["Worker: _project_live_glimpse_document<br/>normal and output-file fallback"]
    Finish["Loop: explicit provenance / advisory / snapshot and reply ownership"]
    File["Joined requested Markdown writing"]
    Modal --> ModalData --> Finish
    DOM --> Scoped --> DOMData --> Finish
    DOM --> DOMData
    Live --> LiveData --> Finish
    Finish --> File
```

The pure producers receive the original operation map and explicit view by
identity, or an explicit private-map `None` view. They never reacquire a
client or copy request Context. Normal live GLIMPSE heading facts still cover
its retained source forest; its existing fallback scopes facts after pruning.
Full live mode remains structural document order. DOM empty-window and stale
focus returns carry no delivery permission. No second materializer or composer
was added.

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
