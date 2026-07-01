# 🔁 SESSION HANDOFF — Non-idempotent F12+1 (duplicate beacon id) + warning surfacing

**Repo:** `E:\__daniel347x\__Dan_Root\__repos\workflowy-nexus-mcp-tools`
**Branch:** `main` (all work below is committed + pushed)
**Beacon slice:** the FULL slice for this repo is being provided to you alongside this handoff.

---

## 🎯 The bug we were chasing (now root-caused and fixed)

**Symptom:** one particular file was **non-idempotent under F12+1** — every refresh reported
~52 reorderings + 1 create + 1 delete, forever, even when nothing changed. The "52 reorderings"
were a red herring: they are the cascade caused by ONE node being deleted + re-created
(re-create lands at top/bottom only, so all siblings get moved to restore order).

**Root cause (CONFIRMED, not theory):** an **intra-file duplicate beacon id**. Inside
`src/workflowy_mcp/client/api_client_nexus.py`, the `@beacon[...]` block above
`_prune_forest_since` had been copy-pasted with the SAME id as `workflowy_glimpse`:

```
id=auto-beacon@WorkFlowyClientNexus.workflowy_glimpse-33h8   # on BOTH nodes
```

Beacon ids are only required unique **within one file**. `reconcile_trees_cartographer`
matches identity by beacon id first, so the duplicate made the match ambiguous:
`_prune_forest_since` consumed the id, the real `workflowy_glimpse` node entered
`reconcile_tree` with `id=None` → logged `Checking if exists: None → CREATING new node` →
old node orphaned + DELETED → new node created at bottom → 52 reorder MOVES. Every run.
Never converges.

**Key false leads we ruled out (do NOT re-investigate):**
- It was NOT a whitening/whitespace asymmetry.
- It was NOT the symbol resolver returning cross-file ambiguity (that is BY DESIGN — passing
  only a symbol legitimately returns an ambiguous-candidates list; Dan relies on that).
- It was NOT the deprecated same-named file in the old repo. That file DOES share the same
  beacon id, but it lives in a suppressed/hidden subtree and never enters the file-scoped
  reconcile comparison set, so it did not cause the churn. (`reconcile_trees_cartographer`
  only compares WITHIN the one exported FILE subtree.)
- The `/nodes-export` "node not found in Workflowy UI" scare was a false alarm: Dan discovered
  the **undocumented `id:<uuid>` search prefix** in the Workflowy search bar; the surviving
  node resolves fine with it.

**The fix (already committed, commit `7354262`):** renamed the `_prune_forest_since` beacon to a
unique id/role:
```
id=auto-beacon@WorkFlowyClientNexus._prune_forest_since-33h8
role=_prune_forest_since(self, nodes, pivot_ts, sort_by, direction, cache_by_id)
```
Verified: `nexus_map_codebase.parse_python_beacon_blocks` on that file now reports
`duplicate_count 0`.

(Also cleaned up a stray file literally named `'` created by a shell-quoting slip — commit `83b08bc`.)

---

## ✅ What we built this session (COMMITTED + PUSHED, commit `740e63d`, all 47 tests pass)

Goal: never again silently churn on a duplicate beacon id — instead **detect it and surface it
loudly + persistently** in the UUID-explorer widget status bar; and make the whole
warning/error channel robust (never overwrite, accumulate).

Three files changed: `client/api_client_nexus.py`, `weave_worker.py`, `config.py`.

### 1. Duplicate-beacon-id DETECTION (client) — `api_client_nexus.py`
- New module-level helpers:
  - `_extract_beacon_id_from_note_local(note)` — self-contained reader of a note's `BEACON (…)`
    `id:` line (no cross-module import needed).
  - `_detect_duplicate_ether_beacon_ids(flat_nodes)` — groups the EXISTING Workflowy FILE
    subtree's nodes by beacon id; returns `{beacon_id: [{id,name,parent_id}, ...]}` for any id
    claimed by 2+ nodes. Empty dict = clean file.
- `refresh_file_node_beacons` (the incremental F12+1 path) now runs the detector **right after
  `flat_nodes` is fetched, BEFORE reconcile**. For each duplicate it:
  - appends a structured warning to a new local `refresh_warnings` list
    (`{type:"duplicate_ether_beacon_id", severity:"warning", file_node_id, beacon_id, matches, message}`),
  - logs it via `_log_to_file_helper(f"WARNING: …", "reconcile")` AND `log_event(f"WARNING: …", "BEACON")`,
  - does NOT abort (refresh still completes; wrapped in try/except so detection can never break F12).
- On the success return, `result["warnings"]` / `result["warning_count"]` are attached.

### 2. Folder aggregation (client) — `refresh_folder_cartographer_sync`
- New `refresh_warnings: list` accumulator; each per-file result's `warnings` are extended in;
  the folder result now returns `warnings` + `warning_count`.

### 3. Worker escalation (worker) — `weave_worker.py` CARTO_REFRESH finalization
- Harvests `result["warnings"]`, **accumulates onto** any existing `job["warnings"]` (never
  overwrites; capped at 200), sets `job["warning_count"]` + mirrors into `result_summary`,
  logs each via `log_worker("WARNING: …", "CARTO")`.
- Tri-state final status precedence: **`cancelled` > `completed_with_warnings` > `completed`**.
  When warnings exist and the job wasn't cancelled → status becomes `completed_with_warnings`.

### 4. Persistence hardening (shared writer) — `config.py` `merge_write_carto_job_status`
This is the single guarded writer every CARTO status write funnels through. Added:
- **Warning stickiness:** an incoming plain `completed` can no longer downgrade an on-disk
  `completed_with_warnings`.
- **Warning accumulation:** on-disk `warnings` are MERGED with incoming ones (structural
  de-dup, cap 200) so a warning-blind later write can NEVER drop earlier warnings. This is what
  makes multiple warnings **persist/concatenate** rather than overwrite.
- `cancelled`/`failed` still win for status, but the accumulated warnings list is preserved
  through them.

Verified with a standalone harness (detector; blind-finalize non-downgrade + non-drop; second
distinct warning accumulates to 2; cancelled-beats-warnings-but-keeps-warnings) and full
`pytest` (47 passed).

---

## 📊 How the widget renders warnings (answer to Dan's question)

The UUID-explorer status bar renders **from structured job JSON fields**, NOT by parsing the log:
`glimpse-cache-client.js` reads `job.status` + `job.warning_count` and shows, in yellow/orange:

```
⚠️ [completed_with_warnings: 4] <label> <progress…>
```

So **multiple warnings are reported as a COUNT, not a concatenated string.** The individual
warning message strings live in `job["warnings"]` (structured) and in the reconcile/worker log —
they are NOT currently shown inline in the bar, and there is no tooltip exposing them. The GC
sweep already **exempts** `completed_with_warnings` (and `failed`) from auto-cleanup, so the
warning bar persists until the user manually clears the job — exactly the "forces it to the
forefront" behavior Dan wants.

---

## 📋 REMAINING TODOs FOR THIS NEW SESSION

### TODO 1 — Confirm the warning reaches the RIGHT location (status bar) ✅ believed DONE, must VERIFY end-to-end
Status from this session's work: the warning IS written to the log (`log_event`/`log_to_file`)
AND — more importantly for the status bar — it is carried as **structured JSON** up through
`refresh_file_node_beacons` → `refresh_folder_cartographer_sync` → `weave_worker` finalize →
`merge_write_carto_job_status`, which sets `job["status"]="completed_with_warnings"` +
`job["warning_count"]`. That is the exact channel `glimpse-cache-client.js` reads to paint the
yellow status bar. So the plumbing is believed complete.

**What to VERIFY (do this with TODO 2's live test):** that a real F12+1 folder run with a
duplicate present actually lands `completed_with_warnings` + a non-zero `warning_count` in the
CARTO job JSON, and that the widget shows the yellow bar. If it does NOT:
- Check the CARTO job JSON under
  `%LOCALAPPDATA%\workflowy-mcp\cartographer_jobs\<timestamp>_<jobid>.json` for
  `status` + `warning_count` + `warnings`.
- Confirm `refresh_file_node_beacons` was on the INCREMENTAL path (the detection was added
  there; the legacy `_refresh_file_node_beacons_legacy` fallback does NOT have it — acceptable
  since legacy is an error-path fallback, but note it if the run fell back).
- Remember the deploy dance: this only takes effect after the uv cache is cleared + hosts
  restarted (`Clear-WorkflowyNexusCache.ps1`), since production runs from the pushed commit via
  `uvx`, not from the local `.venv`.

**Multiple-warnings question (answered, no code needed unless Dan wants it):** they surface as a
COUNT in the bar (`… : N`), with the full messages in `job["warnings"]` + the log. This is fine
for now per Dan. OPTIONAL nicety if desired later: add a hover `title` tooltip on the
`completed_with_warnings` label span in `glimpse-cache-client.js` that joins the
`job.warnings[].message` strings (cap the length) so the messages are visible on hover without a
log dive. Not required.

### TODO 2 — Re-introduce the duplicate to TEST the warning path (Dan's explicit request)
Temporarily put the duplicate beacon id BACK so a real F12+1 exercises the new warning:
- In `src/workflowy_mcp/client/api_client_nexus.py`, the `_prune_forest_since` beacon block
  currently reads `id=auto-beacon@WorkFlowyClientNexus._prune_forest_since-33h8`. Change that id
  (and ideally the `role`) back to the `workflowy_glimpse` duplicate:
  `id=auto-beacon@WorkFlowyClientNexus.workflowy_glimpse-33h8` so it once again collides with the
  real `workflowy_glimpse` beacon block.
- Deploy (commit+push, clear uv cache, restart hosts), then run F12+1 on this file (or the
  folder). EXPECT: the job goes `completed_with_warnings` with `warning_count>=1` and the widget
  shows the yellow ⚠️ bar; the reconcile log shows the `WARNING: Duplicate beacon id …` line.
- ⚠️ AFTER the test passes, **REVERT** the duplicate back to the unique id
  (`_prune_forest_since-33h8`) so the file is idempotent again. Do NOT leave the duplicate in.

---

## 🧵 Other loose ends from the session

- **Parse/syntax-error logging (worth a quick check, separate concern):** Dan is unsure whether
  the Cartographer PARSE-ERROR path writes the actual error message / line number / stack trace
  to the LOG (vs only creating the visible `🚨 Parse error` Workflowy node). If it only creates
  the node, then as visible warning-nodes get de-emphasized, syntax-error visibility could be
  lost. Suggested follow-up: confirm the parse-error sentinel path in `nexus_map_codebase`
  (`map_codebase` / `parse_file_outline` error handling) ALSO emits the error text via
  `log_event`/stderr so it reaches the status-bar/log channel. NOT done this session.

- **Visible warning-NODES are intentionally de-prioritized** for THIS class of problem (the
  duplicate-id case): the log→status-bar channel is the preferred surface now. But visible
  warning nodes remain valuable specifically for SYNTAX/parse errors (see the loose end above).
  `_prepend_duplicate_beacon_id_warning_nodes` in `nexus_map_codebase` still exists and creates a
  `🚨 Duplicate beacon ID (PY): …` node for duplicate `@beacon` blocks found IN SOURCE CONTENT;
  that is a different (source-side) detector from the new EXISTING-Workflowy-subtree detector we
  added. Both are fine to coexist.

- **Deploy reminder:** production runs via `uvx --from git+…` from the pushed commit. Local
  `.venv` is for `pytest` only. After any code change: commit+push (auto, done), then the user
  clears the uv cache (`Clear-WorkflowyNexusCache.ps1`) with all MCP hosts shut down and
  restarts them. The four repo-ROOT modules (`markdown_roundtrip.py`, `nexus_map_codebase.py`,
  `beacon_obtain_code_snippet.py`, `glimpse_deploy_trampoline.py`) are copied (not linked) into
  the test `.venv`, so re-run `pip install -e .` before local tests if you edit any of THEM
  (we did not this session).

---

## 🔖 Commits this session (all on `main`, pushed)
- `7354262` — Fix duplicate beacon id on prune forest since (the actual root-cause fix)
- `83b08bc` — Remove accidental stray quote file
- `740e63d` — Surface duplicate-beacon-id as F12 warning; make CARTO warnings persistent and accumulating
