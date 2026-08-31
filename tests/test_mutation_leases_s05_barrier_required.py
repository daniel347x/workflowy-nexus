"""S05 §9.4 — barrier_required hard-stop global equivalence: the sole
hard_stop_state predicate treats a flagged (or unclassifiable) lease
artifact as equivalent to the hard barrier at every S04 boundary.
"""

from __future__ import annotations

import pytest
from mutation_lease_harness import (
    ACCOUNT_A,
    ACCOUNT_B,
    async_test,
    build_region_child_set,
    cache_of,
    make_lease,
    make_lease_env,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.coherence.admission import (
    barrier_refusal_extra,
    require_coherence_mutation_admission,
)
from workflowy_mcp.coherence.barrier import (
    hard_stop_state,
    read_coherence_boundary_status,
)
from workflowy_mcp.coherence.errors import CoherenceBarrierActiveError
from workflowy_mcp.coherence.read_advisory import (
    apply_coherence_advisory_to_text,
    apply_coherence_read_advisory,
    coherence_advisory_payload,
)


def _regions():
    return [build_region_child_set(
        "file", cache_by_id=cache_of(("vault", None), ("repo", "vault"), ("file", "repo"))
    )]


def _flag(env, **kwargs):
    return make_lease(env, regions=_regions(), phase="sent", barrier_required=True, **kwargs)


@async_test
async def test_hard_stop_state_equivalence_with_flagged_artifact(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = _flag(env)
    status = await hard_stop_state(env.paths)
    assert status.hard_dirty is True
    assert status.hard_generation == 0  # no manifest barrier was minted
    assert status.hard_dirty_equivalent == "barrier_required_artifact"
    assert len(status.blocking_artifacts) == 1
    assert lease.lease_id in status.blocking_artifacts[0]


@async_test
async def test_lock_free_boundary_status_also_equivalent(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    _flag(env)
    status = read_coherence_boundary_status(env.paths)
    assert status is not None
    assert status.hard_dirty is True
    assert status.hard_dirty_equivalent == "barrier_required_artifact"


@async_test
async def test_unclassifiable_lease_is_equivalent_too(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    directory = gov.governance_paths(env.jobs_root).mutation_leases_dir
    directory.mkdir(parents=True, exist_ok=True)
    broken = directory / "broken.lease.json"
    broken.write_text("{not json", encoding="utf-8")
    status = await hard_stop_state(env.paths)
    assert status.hard_dirty is True
    assert status.hard_dirty_equivalent == "unclassifiable_mutation_lease"
    assert status.blocking_artifacts == (str(broken),)


@async_test
async def test_mutation_refusal_under_equivalence_carries_fields(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    lease = _flag(env)
    with pytest.raises(CoherenceBarrierActiveError):
        await require_coherence_mutation_admission(env.paths, operation="test.mutate")
    # The refusal extra names the equivalence and the exact artifacts.
    status = await hard_stop_state(env.paths)
    extra = barrier_refusal_extra(status)
    assert extra["refresh_required"] is True
    assert extra["hard_dirty"] is True
    assert extra["hard_dirty_equivalent"] == "barrier_required_artifact"
    assert any(lease.lease_id in path for path in extra["blocking_artifacts"])


@async_test
async def test_read_advisory_fires_under_equivalence(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    _flag(env)
    status = await hard_stop_state(env.paths)
    advised = apply_coherence_advisory_to_text("payload text", status=status)
    assert advised.startswith("⚠️ COHERENCE FAILURE")
    assert advised.endswith("payload text")
    structured = apply_coherence_read_advisory({"preview_markdown": "# Doc"}, status=status)
    assert structured["coherence_advisory"]["hard_dirty_equivalent"] == "barrier_required_artifact"
    assert structured["coherence_advisory"]["blocking_artifacts"]
    assert structured["preview_markdown"].startswith("⚠️ COHERENCE FAILURE")
    payload = coherence_advisory_payload(status)["coherence_advisory"]
    assert payload["refresh_required"] is True
    assert payload["hard_dirty_equivalent"] == "barrier_required_artifact"


@async_test
async def test_clean_machine_is_byte_identical(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    status = await hard_stop_state(env.paths)
    assert status.hard_dirty is False
    assert status.hard_dirty_equivalent is None
    assert status.blocking_artifacts == ()
    assert apply_coherence_advisory_to_text("payload text", status=status) == "payload text"


@async_test
async def test_equivalence_is_account_scoped(tmp_path):
    """A barrier_required artifact in account B does NOT hard-stop account A
    (the equivalence binds to the manifest's account, like the barrier)."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    _flag(env, account=ACCOUNT_B)
    status = await hard_stop_state(env.paths)
    assert status.hard_dirty is False
    # ...while account B's own view hard-stops.
    from workflowy_mcp.coherence.paths import coherence_paths

    status_b = read_coherence_boundary_status(coherence_paths(ACCOUNT_B, jobs_root=env.jobs_root), required=False)
    # account B has no manifest — the equivalence still reports via the
    # inspector when a status exists; here there is none, so assert via the
    # inspector directly.
    tokens = mlg.mutation_barrier_required_tokens(env.jobs_root, account_scope_id=ACCOUNT_B)
    assert len(tokens.tokens) == 1
    assert status_b is None


@async_test
async def test_manifest_barrier_and_equivalence_compose(tmp_path):
    """With BOTH a manifest barrier and a flagged artifact, the status is
    hard-dirty with the barrier's generation AND the equivalence fields."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    _flag(env)
    from workflowy_mcp.coherence.barrier import raise_global_dirty_barrier

    raise_global_dirty_barrier(
        env.paths, reason_code="ambiguous_commit_outcome", transaction_id="tx-1"
    )
    status = await hard_stop_state(env.paths)
    assert status.hard_dirty is True
    assert status.hard_generation == 1
    assert status.hard_reason_code == "ambiguous_commit_outcome"
    assert status.hard_dirty_equivalent == "barrier_required_artifact"
