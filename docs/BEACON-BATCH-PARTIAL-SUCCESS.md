# Beacon batch partial success — narrow policy addendum

## Decision and scope

`beacon.tags.ensure` and `beacon.tags.remove` now continue past ordinary
item-level resolution and returned preflight failures. Their legacy Lightning
Rod modes inherit the same behavior through `_lightning_rod_mutate_beacons`.

This supersedes only the older Q3/SPEC-v5 policy that an ordinary failed item
vetoes every other item before writing. The batch already supported partial
success for JIT/write failures; this extends that existing result contract to
earlier domain failures. No new parameter, mode, or response field is added.

**Explicit boundary agreed with Dan:** do not change the governor, coherence
migration, lease substrate, or the batch's lease acquisition/lifetime/cleanup.
This policy change can be included in the later coherence-system audit; it is
not a claim that the in-progress mutation/coherence integration is complete.

## Item-local outcomes

- An unresolved, ambiguous, or out-of-scope symbol keeps its error/candidate row
  and is never written. Other eligible items proceed.
- A returned preflight `outcome="failure"` (for example an invalid anchor,
  beacon identity conflict, or unsupported target) keeps its error row and is
  never sent to JIT planning or the writer. A conflicting beacon comment is
  NOT one of these failures (see Comment conflicts below).
- Preflight noops still skip writing. JIT failures/noops and commit failures
  retain their established per-item behavior.
- Successful items keep input order and are JIT-replanned against the current
  file, including prior same-batch writes. Final-hash checks and per-write
  atomic replacement remain.

The planner parses and fingerprints one immutable binary observation. The
executor parses its precheck observation, verifies owned byte splices in memory,
then delegates publication to `beacon_edits.commit_beacon_edit_plan`: binary
same-directory temp, flush/fsync, mode copy, final existence/hash check, replace.
Unchanged bytes (including BOM, mixed endings, controls and EOF) stay exact.
Proof failures carry expected/actual evidence as `plan_mismatch`; IO failures
carry `disk_write_failed`. Neither rolls back an earlier item. An uncooperative
save strictly between final hash and replace remains the bounded T2 race, not
an OS atomic compare-and-replace guarantee.

Tag deltas select current AST/heading attachments before considering duplicate
ids. Independently anchored copies remain writable; exact-id-only ambiguity
returns candidates on the plan/preflight seams (batch-ledger projection is a
separate integration surface). Executable operands pin the physical section, opener byte,
block hash and source anchor, so two copies are not a disk-target collision.
Incomplete claimed blocks are retained as extent evidence, never treated as
permission to create beside them. Detached orphans are reported and preserved
without blocking a genuine create.

Ordinary plan-path and all seven legacy language updates splice
only requested field values. Field order,
prefixes/wrappers, blank lines, implicit kind, role, snippets, show_span and
opaque unknown assignments remain byte-identical. A duplicated field returns
its occurrences as field-local candidates; independent fields can still land.
Known fields in incomplete blocks can be spliced without consuming their tail.
Whole-block deletion still requires owned destructive geometry.

## Comment conflicts (2R4E1P)

A different existing beacon comment is a WARNING, never an error, and never a
preflight failure. Under the default `comment_mode: fill` the requested
comment is not applied, the existing comment is kept, and the labels are still
ensured: the row carries `comment_outcome: "kept_existing_conflict"` plus a
`warning` naming both texts (existing vs requested), whatever its status
(committed or noop). The batch result reports kept conflicts in its top-level
`warnings` list and `detail.summary.comment_conflicts_kept`. The public
acknowledgement lifts the same list to its `warnings`. Re-running with
`comment_mode: replace` (explicit overwrite) or `comment_mode: append`
(extend) applies the requested text through the same pipeline; a comment-only
edit is `tags.ensure` with the label already present plus `replace`/`append`.
`tags.remove` accepts no comment or comment_mode.

For an existing block, label-only `preserve` reads disk only (including an
absent comment); `fill` on empty disk uses the requested text, never a stale
note fallback. Creates may seed a scoped `BEACON (` header comment. Header
reads stop at a blank line or `---`; span text/context/docstrings do not supply
fields. Note-derived comments are validated after transport decoding; a field
error preserves disk text while valid labels land. Accepted trailing commas,
brackets and whole quote pairs are quote-protected on serialization and compared
as parsed semantic text. Historical unquoted loss cannot be reconstructed.

The shared planner owns legacy `absolute_labels`: name-order canonical
dedupe, reported disk-only removals, additive headerless adoption, and explicit
note-comment authority with old/new conflicts (absence preserves disk). The
seven no-plan helpers consume the same physical selector,
planner and byte publisher. Vue uses section-owned records: legacy template/style
absolute updates and deletes remain supported; tags deltas stay script-only.
Markdown uses MD_PATH plus the caller's occurrence among all current headings;
creates retain a supplied note id, including a duplicate, minting only when none
is carried. Minted ids check every current record id (all sections, complete or
not); explicit plan sets also include already allocated creates. Repeated random
collisions fall back to deterministic numeric allocation, never a refused create.
Ordinary
synchronization still prefers an independently attached note id over
an unbacked cache ordinal. The opt-in
`intent="rehydrate"` restores the chosen heading's scoped id/kind/show_span/comment
and name labels even when another heading carries the same id. The roundtrip's
phase-7 caller still uses the absolute default until its separate migration.
Satisfied
legacy noops return a reason without writing; the protected F12 dispatcher still
maps every noop to unsuccessful until its separate integration change.
That success mapping is J's deferred R7 join, not an activated U03 gesture
change. The other protected joins R1–R6 remain deferred too (listed in
`BEACON-CHECK.md`). Duplicate-id reconciliation returns
`_beacon_reconcile_report` in the pure mapper; the protected refresh caller
does not yet project it. Candidate, diagnostic and field data can also be lost
in the batch's failure/noop/JIT projections until the U05/U09/J integration.

## Batch-global refusals remain

Malformed requests, invalid root scope, required cache/resolver failure,
unexpected **raised** preflight exceptions, duplicate-resolved UUIDs, and
disk-target collisions retain their existing batch-wide refusal behavior.
Raised preflight exceptions are deliberately not treated as ordinary returned
planner rejections: they may represent cache/infrastructure failures.

The existing lease call remains **one atomic acquisition over all eligible
file footprints** after preflight, with same-file deduplication. Any lease
refusal still prevents every eligible write. There is no per-file admission
loop, no fallback without a lease, no extra retry, and no relaxation of global
governance/coherence checks. Acquisition, release, cancellation, and cleanup
code are unchanged. This remains an in-request disk batch, not a new detached
job; it performs no Workflowy mutation, cache patch, or automatic map refresh.

## The atomic opt-in ([ap:LPC157] residue)

`atomic: true` (batch-level, `beacon.tags.ensure` and `beacon.tags.remove`;
default `false`) restores the old strict all-or-nothing gate for callers who
want it: when ANY item fails preflight (unresolved/ambiguous symbol, returned
planner rejection, disk-target collision), every other row becomes
`not_run_due_to_batch_preflight_failure` with zero writes and no lease. The
veto runs after Phase C and before lease acquisition; the failing item keeps
its error row. A mid-batch commit failure is still reported per item — each
  write uses a final hash check and atomic replacement, and no batch rollback exists. The default
(false) keeps the per-item partial-success behavior this document describes.

## The one-line summary ([ap:LPC157] residue)

The batch result carries a top-level `summary_line` (surfaced as
`detail.summary_line` on the public acknowledgement), for example:
`5 committed · 0 noop · 1 failed (sym: beacon_identity_conflict — <reason>)`.
With exactly one failed item the parenthesized detail names its symbol,
`error_kind`, and a bounded reason; with several it lists the distinct
failure kinds. `detail.summary` keeps the counts.

`beacon_identity_conflict` means the cached identity does not identify the
current physical target. Inspect the returned candidate/anchor evidence; a
refresh is not a required step and does not itself resolve a swapped identity.

## Reading the existing result

The public acknowledgement keeps the full ledger under `detail`:

- `success=true` only when every row is committed or noop.
- `changed=true` when at least one operation committed, even if `success=false`.
- `detail.partial_success=true` for mixed successful/failed item outcomes when
  a batch-global refusal did not abort preflight.
- A noop is a successful end-state, so noop + failure can be partial success
  with `changed=false` and no writes.
- `detail.summary` reports committed/noop/preflight-failure/commit-failure
  counts; `detail.results` has one ordered row per normalized operation.
- `detail.summary_line` condenses the ledger into one actable line.
- `detail.files_changed` lists only committed files, deduplicated.

Inspect the ledger rather than interpreting `success=false` as zero writes.
Address the reported errors and retry failed/not-run items, not already
committed/noop items. A global safety refusal still requires resolving that
condition first; do not repeatedly re-fire against a live lease conflict.

## Review and regression surface

Behavior changes are confined to item-failure gating in
`server._lightning_rod_mutate_beacons`, the comment-mode plumbing through
`lightning_rod_mutation_spec` / `beacon_mutation_contract` /
`_compute_beacon_write_plan`, and the comment defense-in-depth in
`_execute_beacon_write_plan` (which now honours the plan's kept decision
instead of re-refusing it). The client preflight method's reduction of a plan
to its outcome dict is unchanged except that a noop outcome now also carries
the plan's `comment_outcome`/`comment_warning` (the kept-conflict warning
must reach the batch row). The [ap:LPC157] residue adds the `atomic` opt-in
(normalizer → orchestrator veto before lease acquisition), the top-level
`summary_line`. Physical selection and delta edit planning live in the shared
pure mapper module; `_compute_beacon_write_plan` projects their evidence.
Registry text advertises the partial-success policy. No other
batch operation adopts it implicitly:
`tag.batch`, merge/purge, node edits, F12 pipelines, and governance retain their
own contracts.

`tests/test_lightning_rod_mutation_modes.py` covers the 50-item/one-failure case,
ensure/remove/final-label deletion, failure positions, complete ordered ledgers,
same-file JIT sequencing, all-failure/noop cases, public acknowledgement,
unexpected preflight exceptions, one multi-file lease refusal with zero writes,
and cancellation cleanup. Existing duplicate/collision, JIT/CAS, dispatcher,
and governance regressions remain part of validation. Lease-observer test
doubles test caller sequencing only; they do not replace the governor's own
unchanged safety tests.
