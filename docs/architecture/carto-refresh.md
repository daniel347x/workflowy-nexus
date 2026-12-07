# Cartographer refresh

Tags: `carto-refresh`; supporting slices: `carto-fwd-source`, `ra-reconcile`,
`ra-carto-jobs`, `ra-workflowy-cache`, `carto-governance`,
`carto-fwd-markdown`, `nexus-path-resolution-logic`.

This is the current, source-verified architecture before C11.2. The focused
`carto-refresh` slice follows a folder request through its last graph write
and the cache refresh that follows it. The supporting slices cover the
parser, reconciliation, cache and governance implementations in more depth.

```mermaid
flowchart TD
    MCP["beacon.map.refresh / legacy refresh / F12 folder"]
    Start["_start_carto_refresh_job"]
    Admit["launch_carto_refresh_job<br/>negative exact-intent gate"]
    Pre["_carto_select_snapshot<br/>one coalesced preflight nodes-export refresh<br/>or existing user skip toggle"]
    Basis["_carto_select_live_basis<br/>borrow publisher-current view and manifest identity"]
    Hold["CARTO admission and _schedule_carto_job<br/>one actual daemon task, complete graph grant"]
    Run["_run_carto_job / _execute_carto_job<br/>post-freshness operation cache pin<br/>marks possible graph effects before doing work"]
    Folder["refresh_folder_cartographer_sync<br/>cached global and scoped subtree projections"]
    Plan["_plan_carto_folder_groups<br/>path migration writes, existing and missing FILE inventory"]
    Ignore["_CartoFolderDiskState<br/>ancestor .nexusignore rules and reloads"]
    File["refresh_file_node_beacons<br/>cached FILE subtree, path facts and hierarchy"]
    Prepare["_prepare_carto_source_file / prepare_beacon_source<br/>claimed C0, alias and duplicate-group hygiene<br/>then final source snapshot"]
    Parse["map_source_snapshot<br/>Python / JS / TS / Vue / Markdown / spans / plain leaves<br/>shared mapping and findings observation"]
    Seed["_plan_carto_file_refresh<br/>retain failed scopes, merge FILE header<br/>seed identities against Workflowy tree"]
    Reconcile["reconcile_tree / _reconcile_steps<br/>data decisions off loop, graph sends on loop"]
    Send["_send_workflowy_write<br/>existing grant, pacing, breaker and cancellation"]
    Missing["missing FILE deletion pass"]
    Walk["_scan_carto_folder_disk<br/>os.walk, ignore pruning and whitelist"]
    New["new FILE preparation and recursive subtree creation"]
    Evidence["job-owned evidence rows and bounded summaries"]
    Exit["_finalize_carto_task<br/>terminal proof, cooldown, grant release"]
    Final["_deliver_carto_final_obligations<br/>coalesced final nodes-export refresh"]
    Export["refresh_nodes_export_cache / run_full_refresh<br/>fetch and write candidate"]
    Publish["publish_epoch<br/>first candidate-file read and epoch publication"]
    Materialize["materialize_current_payload<br/>second candidate-file read and surviving-tail replay<br/>local view adoption"]

    MCP --> Start --> Admit --> Pre --> Basis --> Hold --> Run --> Folder
    Pre --> Export
    Folder --> Plan --> Ignore --> File --> Prepare --> Parse --> Seed --> Reconcile
    Plan -- "Path migration" --> Send
    Seed -- "diagnostics and changed FILE header" --> Send
    Reconcile -- "create / update / move / delete" --> Send
    File --> Evidence
    File -- "next existing FILE" --> Ignore
    Ignore -- "after existing FILEs" --> Missing --> Walk --> New
    Missing --> Send
    New --> Prepare
    New -- "FILE and symbol creates" --> Send
    New --> Evidence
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
- An owned full refresh currently reads its newly written candidate twice:
  `publish_epoch` parses it for lineage validation, then `_own_full_refresh`
  calls `materialize_current_payload`, which loads the same manifest base
  again before replaying the surviving journal tail. `run_compat_patch`
  performs the same publication and second-load sequence after preparing its
  narrow cache patch. This is distinct from the second network fetch caused
  by the terminal obligation.
- Existing FILEs are processed before the disk walk discovers new FILEs.
  Existing ignored FILEs are deliberately left in place. Missing FILEs
  follow the existing root-validity and deletion policies.
- Claimed preparation currently lets each optional hygiene adapter read its
  own source snapshot. It then reads a final snapshot shared by the mapper
  and findings analyzer. Thus an unchanged supported source file is still
  read and parsed on every refresh, often more than once.
- `map_source_snapshot` preserves one byte observation through line counts,
  language outlines, beacons and diagnostics. Failed whole-file outlines
  retain the existing subtree; partial Vue failures retain their scopes.
- FILE headers contain `Path:` and `LINE COUNT:`. The header merger drops
  legacy `Source-SHA1:` values. No successful-map content receipt exists.
- Reconciliation seeds UUIDs and then runs the shared strict incremental
  engine. A real run returns `None` both on completion and on a delete
  threshold or cooperative cancellation stop. Its diagnostic summary names
  the stop, but the returned value is not a completion witness.
- Bare-v1 creates can enter the transition cache without an observed
  priority, and move cache effects change parent edges without updating
  priority. That cache cannot certify the next export's actual sibling
  order. The engine mutates created source nodes with their returned UUIDs.
- The current S06 implementation has no emoji-based Notes salvage.
  Unrequested annotation nodes beneath mapped files follow ordinary strict
  reconciliation; the older Workflowy feature description is stale here.
  The engine compares normalized names and notes, compares completion for
  update selection, and ignores layout data in equality. The refresh's
  update wrapper writes names, notes and optional layout, not completion.
- Graph mutations update the transition cache. The FILE method additionally
  marks its FILE dirty after every successful return, including a no-op.
  The folder's creation arm marks the root dirty even with no candidates.
- `_execute_carto_job` marks every refresh as possibly mutating before
  invoking the client. Consequently a no-op refresh still leaves a final
  full-export obligation. The finalizer owns that obligation independently
  of status-file history.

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

This inventory is carried until the Conductor's next map refresh. No map
refresh is needed to read the committed source or this diagram.
