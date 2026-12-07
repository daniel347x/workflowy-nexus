# Cartographer refresh

Tags: `carto-refresh`; supporting slices: `carto-fwd-source`, `ra-reconcile`,
`ra-carto-jobs`, `ra-workflowy-cache`, `carto-governance`,
`carto-fwd-markdown`, `nexus-path-resolution-logic`.

The focused `carto-refresh` slice follows a folder request through its last
graph write and any required cache refresh. This is the as-built C11.2
architecture. The supporting slices cover parser, reconciliation, cache and
governance internals. The before-diagram remains in Git history at
`abb119d` and the cleared ground truth at `fceb2e2`.

```mermaid
flowchart TD
    MCP["beacon.map.refresh / legacy refresh / F12 folder"]
    Start["_start_carto_refresh_job"]
    Admit["launch_carto_refresh_job<br/>negative exact-intent gate"]
    Pre["_carto_select_snapshot<br/>one coalesced preflight nodes-export refresh<br/>or existing user skip toggle"]
    Basis["_carto_select_live_basis<br/>borrow publisher-current view and manifest identity"]
    Hold["CARTO admission and _schedule_carto_job<br/>one actual daemon task, complete graph grant"]
    Run["_run_carto_job / _execute_carto_job<br/>post-freshness operation cache pin"]
    Folder["refresh_folder_cartographer_sync<br/>cached global and scoped subtree projections"]
    Plan["_plan_carto_folder_groups<br/>path migration writes, existing and missing FILE inventory"]
    Ignore["_CartoFolderDiskState<br/>ancestor .nexusignore rules and reloads"]
    File["refresh_file_node_beacons<br/>cached FILE subtree and path facts"]
    Probe["observe_carto_source<br/>one byte hash, semantic mapping version<br/>current tree versus successful receipt"]
    Skip["completed unchanged row<br/>no hygiene, parse, reconcile, artifact or graph send"]
    Prepare["_prepare_carto_source_file / prepare_beacon_source<br/>claimed C0, alias and duplicate-group hygiene<br/>then final source snapshot"]
    Parse["map_source_snapshot<br/>Python / JS / TS / Vue / Markdown / spans / plain leaves<br/>shared mapping and findings observation"]
    Seed["_plan_carto_file_refresh<br/>retain failed scopes, merge FILE header<br/>seed identities against Workflowy tree"]
    Reconcile["reconcile_tree / _reconcile_steps<br/>data decisions off loop, graph sends on loop"]
    Receipt["complete, valid, unambiguous desired tree<br/>returned UUIDs and desired sibling order<br/>one post-map count and MAP-RECEIPT update"]
    Send["_send_workflowy_write<br/>existing grant, pacing, breaker and cancellation<br/>latch possible effects immediately before dispatch"]
    Missing["missing FILE deletion pass"]
    Walk["_scan_carto_folder_disk<br/>os.walk, ignore pruning and whitelist"]
    Discover["new FILE candidates"]
    New["recursive FILE and symbol creation<br/>record every returned UUID in desired tree"]
    Evidence["job-owned evidence rows and bounded summaries"]
    Exit["_finalize_carto_task<br/>terminal proof, cooldown, grant release"]
    Final["_deliver_carto_final_obligations<br/>coalesced final export only after a send was attempted"]
    Export["refresh_nodes_export_cache / run_full_refresh<br/>fetch and write candidate"]
    Publish["publish_epoch<br/>one off-loop candidate read and epoch publication<br/>private handoff only to consuming owner"]
    Materialize["materialize_current_payload<br/>reuse exact manifest base and replay surviving tail<br/>off-loop owned materialization, local view adoption"]

    MCP --> Start --> Admit --> Pre --> Basis --> Hold --> Run --> Folder
    Pre --> Export
    Folder --> Plan --> Ignore --> File --> Probe
    Probe -- "receipt matches" --> Skip --> Evidence
    Probe -- "mapping needed" --> Prepare --> Parse
    Parse -- "existing FILE" --> Seed --> Reconcile
    Plan -- "Path migration" --> Send
    Seed -- "diagnostics" --> Send
    Reconcile -- "create / update / move / delete" --> Send
    Reconcile -- "complete witness and valid projection" --> Receipt --> Send
    File --> Evidence
    File -- "next existing FILE" --> Ignore
    Ignore -- "after existing FILEs" --> Missing --> Walk --> Discover
    Missing --> Send
    Discover --> Prepare
    Parse -- "new FILE" --> New
    New -- "FILE and symbol creates" --> Send
    New --> Evidence
    New -- "whole recursive creation succeeded" --> Receipt
    Evidence --> Exit --> Final --> Export
    Export --> Publish --> Materialize
```

## Interfaces and ownership

- Every ingress reaches the same governed admission and daemon task. A
  prepared request takes its B0 freshness selection inside that task; an
  ordinary request selects PRE before admission. Execution uses its own
  post-freshness operation boundary, not the request handler's old pin.
- Folder topology, disk walking, source preparation and reconcile decisions
  are sequential joined worker phases. The owning loop retains the client,
  cancellation controller, graph grant and all HTTP sends. Q3 disk leases,
  CARTO claims, account pacing, breaker state and cooldowns are not parser
  responsibilities.
- `export_nodes_impl` inside the job projects the pinned in-memory cache.
  Calling it for each FILE is not another physical nodes-export download or
  snapshot-file load. PRE and the terminal obligation are the expensive
  full-export operations.
- An owned full refresh reads its newly written candidate once, off-loop,
  for durable-disk verification. `publish_epoch` keeps all existing lineage
  checks and hands the parsed envelope only to a requesting operation owner.
  `_own_full_refresh` and `run_compat_patch` reuse that exact manifest base for
  surviving-tail replay. A different base selects its normal read. Every
  owner clears its handoff on success, failure and cancellation; publication
  metadata and non-consuming checkpoint callers retain no large envelope.
- Existing FILEs are processed before the disk walk discovers new FILEs.
  Existing ignored FILEs are deliberately left in place. Missing FILEs
  follow the existing root-validity and deletion policies.
- A matching successful receipt skips before claimed hygiene or parsing.
  Source observation, receipt comparison, tree projection and version
  preparation run in joined data workers. A needed map receives that same
  byte observation; existing hygiene publications and changed witnesses still
  select their final snapshot through the existing preparation policy.
- `map_source_snapshot` preserves one byte observation through line counts,
  language outlines, beacons and diagnostics. Failed whole-file outlines
  retain the existing subtree; partial Vue failures retain their scopes.
- FILE headers contain `Path:`, `LINE COUNT:` and one `MAP-RECEIPT:` JSON line.
  The existing header seam owns the grammar and preserves the unowned suffix.
  The receipt contains source, semantic mapping-version, native-path and
  desired-tree hashes plus its schema and count. No raw path enters its JSON
  transport. Preview parsing hides only that owned line; body lookalikes stay
  body text, and the agent kit uses the same generated parser.
- The mapping version fingerprints loaded parser/beacon code and explicitly
  selected refresh/reconcile code and literal constants, plus Python and
  parser dependency versions. It excludes source locations, line tables,
  docstrings, memo state and unrelated GLIMPSE/Dock methods. A different
  deployment directory is not a mapping change.
- Reconciliation seeds UUIDs and then runs the shared strict incremental
  engine. A real run returns `None` both on completion and on a delete
  threshold or cooperative cancellation stop. Its diagnostic summary names
  the stop, but the returned value is not a completion witness. The refresh
  requests a private marker which only the final applied exit sets. A receipt
  additionally requires a valid whole-file projection without ambiguity or
  retained scopes. Header and receipt publish together after that gate.
- Bare-v1 creates can enter the transition cache without an observed
  priority, and move cache effects change parent edges without updating
  priority. That cache cannot certify the next export's actual sibling
  order. The engine mutates created source nodes with their returned UUIDs;
  the receipt fingerprints that completed desired tree. The next export is
  projected into actual sibling ranks, not server-specific priority numbers.
- The current S06 implementation has no emoji-based Notes salvage.
  Unrequested annotation nodes beneath mapped files follow ordinary strict
  reconciliation; the older Workflowy feature description is stale here.
  The engine compares normalized names and notes, compares completion for
  update selection, and ignores layout data in equality. The refresh's
  update wrapper writes names, notes and optional layout, not completion.
- Completion, layout, timestamps and the FILE root's preserved name/prose do
  not participate in the tree fingerprint. All descendant names, notes,
  membership, edges and order do; a Workflowy edit or deletion therefore
  selects disk mapping again. Existing `.nexusignore` decisions still run
  first; ignored mapped subtrees remain untouched.
- Per-mutation cache effects and unobserved-create dirty marks remain.
  Unconditional successful-FILE and zero-create-folder dirty marks are gone.
  The common HTTP sender, not dispatch or preparation, marks possible graph
  effects immediately before sending. An uncertain send keeps the existing
  final-export obligation; a zero-send job has none. The finalizer's ownership,
  cooldown and grant-release ordering is unchanged.
- Reuse rows are normal completed successes with empty warning/event/finding
  lists, zero node counters and an explicit reuse/check target. Folder
  summaries distinguish `files_skipped_unchanged` and `source_files_hashed`
  from actual mapped files. An unchanged run is not a skipped/failed job.

## Focused slice inventory

The `carto-refresh` entry points and consequential multi-step symbols are:
`launch_carto_refresh_job`, `_start_carto_refresh_job`,
`_carto_select_snapshot`, `_carto_select_live_basis`, `_run_carto_job`,
`_execute_carto_job`, `refresh_folder_cartographer_sync`,
`_plan_carto_folder_groups`, `_CartoFolderDiskState`,
`_scan_carto_folder_disk`, `refresh_file_node_beacons`,
`_prepare_carto_source_file`, `prepare_beacon_source`,
`map_source_snapshot`, `_plan_carto_file_refresh`, `reconcile_tree`,
`_send_workflowy_write`, `_finalize_carto_task`,
`_deliver_carto_final_obligations`, `refresh_nodes_export_cache`,
`_own_full_refresh`, `run_compat_patch`, `publish_epoch`, and
`materialize_current_payload`.

New consequential symbols are `cartographer_mapping_version`,
`observe_carto_source`, `desired_tree_digest`, `current_tree_digest`,
`_file_note_header`, `reconcile_node_content`, and the refresh completion
marker in `_reconcile_steps`. Their beacons carry the same focused tag.

This inventory is carried until the Conductor's next map refresh. No map
refresh is needed to read the committed source or this diagram.
