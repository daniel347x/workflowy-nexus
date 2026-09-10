"""Stage2-17 (Waypoint A locked work order) — claim-schema cross-field
legality (CF-S04-H4) + PERMANENT_FENCE mutation sensitivity.

Two halves:

1. ``RefreshPublicationClaim.basis_head_seq`` cross-field legality, enforced
   at schema construction AND deserialization (``__post_init__``): the
   shipped lifecycle contract is that a ``checkpoint`` claim ALWAYS carries
   the journal head captured at acquisition (the checkpoint↔checkpoint
   dedupe-coverage input), and no other claim kind ever carries the field.

2. Mutation sensitivity of the two S05 caller-confinement fences that
   shipped without injection locks.  Per the PERMANENT_FENCE evidence-class
   rule, each fence is fed the prohibited production shape it claims to
   prevent and must FAIL in the predicted way:
   - the raw-acquire fence (A1c/H5a): a production caller of
     ``acquire_mutation_lease_set_async`` outside the fenced substrate;
   - the rebase-confinement fence (H5b): a production caller of
     ``rebase_during_admission`` / ``establish_admission_snapshot``
     outside the revalidated orchestrator.
   The single-epoch-writer fence already carries its own injection locks
   (tests/test_coherence_s04_fences.py: rogue writer, field-role
   violation, rogue construction, and the old-scan-misses proof) and is
   cited, not duplicated here.
"""

from __future__ import annotations

import pytest
from coherence_harness import ACCOUNT_A, NOW
from test_mutation_leases_s05_fences import _offenders_in

from workflowy_mcp.coherence import (
    COMPAT_PATCH_KIND,
    RefreshPublicationClaim,
    claim_with_updates,
    new_claim_id,
    new_epoch_id,
)
from workflowy_mcp.coherence.errors import CoherenceSchemaError

# ---------------------------------------------------------------------------
# Part 1 — basis_head_seq cross-field legality (CF-S04-H4)
# ---------------------------------------------------------------------------


def _claim_kwargs(refresh_kind: str, basis_head_seq: int | None) -> dict:
    return {
        "schema_version": 1,
        "account_scope_id": ACCOUNT_A,
        "claim_id": new_claim_id(),
        "owner_pid": 4242,
        "owner_pid_create_time": 1.5,
        "refresh_kind": refresh_kind,
        "status": "claimed",
        "cut_token": None,
        "requested_hard_generation": 0,
        "requested_external_generation": 0,
        "target_epoch_number": 2,
        "target_epoch_id": new_epoch_id(),
        "started_at": NOW,
        "updated_at": NOW,
        "result": None,
        "basis_head_seq": basis_head_seq,
    }


def test_checkpoint_claim_requires_basis_head_seq_at_construction():
    """CF-S04-H4: a checkpoint claim without the captured due head is
    illegal — construction fails closed."""
    with pytest.raises(CoherenceSchemaError, match="must carry basis_head_seq"):
        RefreshPublicationClaim(**_claim_kwargs("checkpoint", None))


def test_checkpoint_claim_requires_basis_head_seq_at_deserialization():
    """The same legality holds through from_dict (durable read path): a
    checkpoint payload missing the field fails closed."""
    payload = _claim_kwargs("checkpoint", None)
    with pytest.raises(CoherenceSchemaError, match="must carry basis_head_seq"):
        RefreshPublicationClaim.from_dict(payload)
    # Also when the key is entirely absent from the durable payload.
    del payload["basis_head_seq"]
    with pytest.raises(CoherenceSchemaError, match="must carry basis_head_seq"):
        RefreshPublicationClaim.from_dict(payload)


def test_full_refresh_claim_forbids_basis_head_seq():
    """A full-refresh-kind claim carrying the checkpoint-only field is
    illegal (construction AND deserialization)."""
    with pytest.raises(CoherenceSchemaError, match="forbidden.*checkpoint-only"):
        RefreshPublicationClaim(**_claim_kwargs("system", 7))
    with pytest.raises(CoherenceSchemaError, match="forbidden.*checkpoint-only"):
        RefreshPublicationClaim.from_dict(_claim_kwargs("manual", 7))


def test_compat_patch_claim_forbids_basis_head_seq():
    with pytest.raises(CoherenceSchemaError, match="forbidden.*checkpoint-only"):
        RefreshPublicationClaim(**_claim_kwargs(COMPAT_PATCH_KIND, 7))


def test_checkpoint_claim_with_basis_head_seq_roundtrips():
    """The legal shape: a checkpoint claim carrying the captured due head
    constructs, serializes, deserializes, and updates unchanged."""
    claim = RefreshPublicationClaim(**_claim_kwargs("checkpoint", 11))
    assert claim.basis_head_seq == 11
    restored = RefreshPublicationClaim.from_dict(claim.to_dict())
    assert restored == claim
    updated = claim_with_updates(claim, status="materializing")
    assert updated.basis_head_seq == 11
    assert updated.status == "materializing"


def test_non_checkpoint_claim_without_basis_head_seq_remains_valid():
    """Regression control: ordinary full-refresh claims (no field) are
    untouched by the new legality."""
    claim = RefreshPublicationClaim(**_claim_kwargs("system", None))
    assert claim.basis_head_seq is None
    assert RefreshPublicationClaim.from_dict(claim.to_dict()) == claim


# ---------------------------------------------------------------------------
# Part 2 — fence mutation sensitivity (PERMANENT_FENCE discipline)
# ---------------------------------------------------------------------------

_ORCHESTRATOR_MODULE = "workflowy_mcp/mutation_lease_governance.py"

# The prohibited production shape the A1c/H5a raw-acquire fence claims to
# prevent: a production mutation funnel acquiring a lease DIRECTLY through
# the raw primitive, bypassing the ADOPT→LEASE→REVALIDATE orchestrator.
_PROHIBITED_RAW_ACQUIRE_SHAPE = '''\
"""A hypothetical production mutation funnel (prohibited shape)."""

from workflowy_mcp.mutation_lease_governance import acquire_mutation_lease_set_async


async def mutate_without_revalidation(client, regions, transaction_id):
    handle = await acquire_mutation_lease_set_async(
        client=client,
        regions=regions,
        transaction_id=transaction_id,
    )
    return handle
'''

# The prohibited production shape the H5b rebase-confinement fence claims
# to prevent: a mid-operation journal re-adoption outside the orchestrator.
_PROHIBITED_REBASE_SHAPE = '''\
"""A hypothetical production consumer (prohibited shape)."""

from workflowy_mcp.coherence.operation_cache import (
    establish_admission_snapshot,
    rebase_during_admission,
)


async def mid_operation_readmit(client, snapshot):
    await rebase_during_admission(client, snapshot)
    return await establish_admission_snapshot(client, snapshot)
'''

# Control shape: the SAME calls made by the fenced orchestrator itself —
# must NOT be flagged (the fence fires on caller location, not vocabulary).
_ORCHESTRATOR_SHAPED_CONTROL = '''\
from workflowy_mcp.mutation_lease_governance import acquire_mutation_lease_set_async
from workflowy_mcp.coherence.operation_cache import rebase_during_admission


async def orchestrator_acquire(client, regions):
    await rebase_during_admission(client)
    return await acquire_mutation_lease_set_async(client, regions)
'''


# @beacon[
#   id=auto-beacon@test_raw_acquire_fence_catches_injected_production_bypass-tnid,
#   role=test_raw_acquire_fence_catches_injected_production_bypass,
#   slice_labels=mci-harness-tests,
#   kind=ast,
# ]
def test_raw_acquire_fence_catches_injected_production_bypass():
    """Introduce the prohibited production shape → the raw-acquire fence
    flags it; restore (orchestrator-shaped control) → clean."""
    offenders = _offenders_in(
        [("workflowy_mcp/server.py", _PROHIBITED_RAW_ACQUIRE_SHAPE)],
        {"acquire_mutation_lease_set_async"},
        allowed_modules={_ORCHESTRATOR_MODULE},
    )
    assert offenders, "raw-acquire fence missed an injected production bypass"
    assert any("acquire_mutation_lease_set_async" in hit for hit in offenders)

    clean = _offenders_in(
        [(_ORCHESTRATOR_MODULE, _ORCHESTRATOR_SHAPED_CONTROL)],
        {"acquire_mutation_lease_set_async"},
        allowed_modules={_ORCHESTRATOR_MODULE},
    )
    assert clean == [], "raw-acquire fence false-fired on the fenced orchestrator"


# @beacon[
#   id=auto-beacon@test_rebase_seam_fence_catches_injected_production_bypass-ua53,
#   role=test_rebase_seam_fence_catches_injected_production_bypass,
#   slice_labels=mci-harness-tests,
#   kind=ast,
# ]
def test_rebase_seam_fence_catches_injected_production_bypass():
    """Introduce the prohibited production shape → the rebase-confinement
    fence flags BOTH seam names; orchestrator-shaped control → clean."""
    offenders = _offenders_in(
        [("workflowy_mcp/server.py", _PROHIBITED_REBASE_SHAPE)],
        {"rebase_during_admission", "establish_admission_snapshot"},
        allowed_modules={_ORCHESTRATOR_MODULE},
    )
    assert offenders, "rebase-confinement fence missed an injected production bypass"
    assert any("rebase_during_admission" in hit for hit in offenders)
    assert any("establish_admission_snapshot" in hit for hit in offenders)

    clean = _offenders_in(
        [(_ORCHESTRATOR_MODULE, _ORCHESTRATOR_SHAPED_CONTROL)],
        {"rebase_during_admission", "establish_admission_snapshot"},
        allowed_modules={_ORCHESTRATOR_MODULE},
    )
    assert clean == [], "rebase-confinement fence false-fired on the fenced orchestrator"


def test_fences_hold_on_current_production_tree():
    """The companion direction of the introduce-and-restore discipline:
    with no prohibited shape present, both fences report zero offenders on
    the real production tree (re-verified here alongside the S05 fences)."""
    from test_mutation_leases_s05_fences import _offenders_for

    assert _offenders_for(
        {"acquire_mutation_lease_set_async"},
        allowed_modules={_ORCHESTRATOR_MODULE},
    ) == []
    assert _offenders_for(
        {"rebase_during_admission", "establish_admission_snapshot"},
        allowed_modules={_ORCHESTRATOR_MODULE},
    ) == []
