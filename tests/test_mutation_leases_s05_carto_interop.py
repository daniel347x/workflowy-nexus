"""S05 §18.4 — symmetric CARTO↔mutation-lease interoperation and the A1c
head-currency gate: typed overlap both directions, refuse-never-queue,
continuation-parent non-bypass, and stale-basis revalidation.
"""

from __future__ import annotations

import pytest
from mutation_lease_harness import (
    ACCOUNT_A,
    ACCOUNT_B,
    append_tx,
    async_test,
    build_region_ap_core,
    build_region_child_set,
    build_region_exact_node,
    build_region_subtree,
    cache_of,
    effects_create,
    live_identity,
    make_lease,
    make_lease_env,
    node,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg

_CACHE = cache_of(
    ("vault", None),
    ("repo", "vault"),
    ("file", "repo"),
    ("f1", "file"),
    ("g", "vault"),
    ("p", "g"),
)


def _claim_kwargs(env, footprint, **overrides):
    identity = live_identity()
    kwargs = {
        "job_id": "job-x",
        "job_type": "CARTO_REFRESH",
        "dedupe_key": "c" * 64,
        "account_scope_id": env.account,
        "footprint": footprint,
        "launcher": "agent",
        "parent_job_id": None,
        "launcher_pid": identity.pid,
        "pid": identity.pid,
        "pid_create_time": identity.create_time,
        "pid_start_ticks": identity.start_ticks,
        "pid_boot_id": identity.boot_id,
        "handoff_state": "running",
        "spawn_started_at": None,
        "execution_owner": "launcher",
    }
    kwargs.update(overrides)
    return kwargs


def _write_claim(env, root_uuid="file", **overrides):
    footprint = gov.compute_footprint(None, root_uuid, _CACHE, kind="file")
    return gov.write_claim(gov.build_claim(**_claim_kwargs(env, footprint, **overrides)), env.jobs_root)


def _admit_kwargs(env, root_uuid="g", **overrides):
    footprint = gov.compute_footprint(None, root_uuid, _CACHE, kind="file")
    payload = {"id": "job-candidate", "type": "CARTO_REFRESH"}
    kwargs = {
        "job_file": env.jobs_root / "job-candidate.json",
        "job_payload": payload,
        "job_type": "CARTO_REFRESH",
        "dedupe_key": "b" * 64,
        "account_scope_id": env.account,
        "footprint": footprint,
        "launcher": "agent",
        "parent_job_id": None,
        "prepared": False,
        "jobs_root": env.jobs_root,
    }
    kwargs.update(overrides)
    return kwargs


# ---------------------------------------------------------------------------
# Lease blocked by CARTO claims (the detailed matrix)
# ---------------------------------------------------------------------------


@async_test
async def test_claim_blocks_exact_node_and_child_set_and_subtree(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    _write_claim(env, root_uuid="repo")
    for regions in (
        [build_region_exact_node("f1", cache_by_id=_CACHE)],
        [build_region_child_set("file", cache_by_id=_CACHE)],
        [build_region_subtree("file", cache_by_id=_CACHE)],
        [build_region_subtree("vault", cache_by_id=_CACHE)],
    ):
        with pytest.raises(mlg.MutationLeaseConflictError) as exc_info:
            await mlg.acquire_mutation_lease_set_async(
                account_scope_id=env.account,
                operation_kind="test_op",
                regions=regions,
                jobs_root=env.jobs_root,
                cache_by_id=_CACHE,
            )
        assert exc_info.value.conflict["owner_kind"] == "carto_claim"


@async_test
async def test_unrelated_claim_and_ap_only_permit(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    _write_claim(env, root_uuid="repo")
    handle = await mlg.acquire_mutation_lease_set_async(
        account_scope_id=env.account,
        operation_kind="test_op",
        regions=[build_region_exact_node("p", cache_by_id=_CACHE)],
        jobs_root=env.jobs_root,
        cache_by_id=_CACHE,
    )
    assert handle.lease_id
    ap = await mlg.acquire_mutation_lease_set_async(
        account_scope_id=env.account,
        operation_kind="test_op",
        regions=[build_region_ap_core("AAA111")],
        jobs_root=env.jobs_root,
        cache_by_id=_CACHE,
    )
    assert ap.lease_id


# ---------------------------------------------------------------------------
# CARTO blocked by mutation leases (the reverse direction)
# ---------------------------------------------------------------------------


@async_test
async def test_mutation_lease_blocks_carto_with_retry_after(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(env, regions=[build_region_child_set("file", cache_by_id=_CACHE)])
    with pytest.raises(gov.AdmissionRefusal) as exc_info:
        gov.admit_carto_job_locked(
            **_admit_kwargs(env, root_uuid="file", live_mutation_lease_view=_CACHE)
        )
    assert exc_info.value.kind == "overlap_conflict"
    assert exc_info.value.details["retry_after"] == pytest.approx(1.0)
    conflict = exc_info.value.details["conflict"]
    assert conflict["owner_kind"] == "mutation_lease"
    assert conflict["phase"] == "acquired"
    # CARTO never waits/queues/dedupes onto a lease: a single structured
    # refusal, no job artifact created.
    assert not (env.jobs_root / "job-candidate.json").exists()


@async_test
async def test_carto_admission_refuses_without_view_when_leases_live(tmp_path):
    """A1/H2c: live mutation leases + no rehydration view → fail closed."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(env, regions=[build_region_child_set("file", cache_by_id=_CACHE)])
    with pytest.raises(gov.AdmissionRefusal) as exc_info:
        gov.admit_carto_job_locked(**_admit_kwargs(env, root_uuid="g"))
    assert exc_info.value.kind == "governance_state_unclassifiable"


@async_test
async def test_continuation_parent_exception_cannot_bypass_lease(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    _write_claim(env, root_uuid="file", job_id="parent-job", job_type="CARTO_MARKDOWN_GENERATE")
    # A live mutation lease over the SAME region the continuation child wants.
    make_lease(env, regions=[build_region_child_set("file", cache_by_id=_CACHE)])
    with pytest.raises(gov.AdmissionRefusal) as exc_info:
        gov.admit_carto_job_locked(
            **_admit_kwargs(
                env,
                root_uuid="file",
                parent_job_id="parent-job",
                live_mutation_lease_view=_CACHE,
            )
        )
    assert exc_info.value.details["conflict"]["owner_kind"] == "mutation_lease"


@async_test
async def test_cross_account_lease_does_not_block_carto(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(
        env,
        regions=[build_region_child_set("file", cache_by_id=_CACHE)],
        account=ACCOUNT_B,
    )
    admission = gov.admit_carto_job_locked(
        **_admit_kwargs(env, root_uuid="file", live_mutation_lease_view=_CACHE)
    )
    assert admission["success"] is True


@async_test
async def test_ap_only_lease_does_not_block_carto(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(env, regions=[build_region_ap_core("AAA111")])
    admission = gov.admit_carto_job_locked(
        **_admit_kwargs(env, root_uuid="file", live_mutation_lease_view=_CACHE)
    )
    assert admission["success"] is True


# ---------------------------------------------------------------------------
# A1c head-currency gate
# ---------------------------------------------------------------------------


@async_test
async def test_carto_head_gate_refuses_stale_basis(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    append_tx(env, "1" * 32, effects_create(node("T1")))
    with pytest.raises(gov.AdmissionRefusal) as exc_info:
        gov.admit_carto_job_locked(
            **_admit_kwargs(
                env,
                root_uuid="g",
                footprint_basis_sequence=0,
                footprint_basis_epoch_id=env.manifest.epoch_id,
                live_mutation_lease_view=_CACHE,
            )
        )
    assert exc_info.value.kind == "head_basis_stale"
    assert exc_info.value.details["conflict"]["current_head"] == 1


@async_test
async def test_carto_head_gate_epoch_change_is_stale(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    from workflowy_mcp.coherence.schema import manifest_with_updates, new_epoch_id, write_manifest

    write_manifest(
        env.paths,
        manifest_with_updates(
            env.manifest,
            epoch_number=1,
            epoch_id=new_epoch_id(),
            previous_epoch_id=env.manifest.epoch_id,
        ),
        expected_epoch_id=env.manifest.epoch_id,
        expected_head_seq=0,
    )
    with pytest.raises(gov.AdmissionRefusal) as exc_info:
        gov.admit_carto_job_locked(
            **_admit_kwargs(
                env,
                root_uuid="g",
                footprint_basis_sequence=0,
                footprint_basis_epoch_id=env.manifest.epoch_id,
                live_mutation_lease_view=_CACHE,
            )
        )
    assert exc_info.value.kind == "head_basis_stale"


@async_test
async def test_adopt_fn_revalidates_and_admits(tmp_path):
    """The A1c wrapper flow: stale basis → refusal → adopt_fn adoption → the
    wrapper re-derives the footprint from the fresh view → admitted."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    append_tx(env, "2" * 32, effects_create(node("T1")))

    async def adopt_fn():
        adoption = await env.client._adopt_coherence_head()
        return {
            "view": dict(adoption.view.nodes_by_id),
            "basis_sequence": adoption.view.adopted_sequence,
            "basis_epoch_id": adoption.view.epoch_id,
        }

    admission = await gov.admit_carto_job(
        **_admit_kwargs(
            env,
            root_uuid="g",
            footprint_basis_sequence=0,
            footprint_basis_epoch_id=env.manifest.epoch_id,
            live_mutation_lease_view=_CACHE,
            adopt_fn=adopt_fn,
        )
    )
    assert admission["success"] is True
    # The fresh claim's footprint was re-derived from the rebased view.
    assert admission["claim"]["root_uuid"] == "g"


@async_test
async def test_adopt_fn_second_stale_surfaces_refusal(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    append_tx(env, "3" * 32, effects_create(node("T1")))

    async def adopt_fn():
        # Adopts nothing new: the manifest head stays ahead of the basis the
        # wrapper is given (we hand back the STALE markers deliberately).
        return {
            "view": dict(_CACHE),
            "basis_sequence": 0,
            "basis_epoch_id": env.manifest.epoch_id,
        }

    with pytest.raises(gov.AdmissionRefusal) as exc_info:
        await gov.admit_carto_job(
            **_admit_kwargs(
                env,
                root_uuid="g",
                footprint_basis_sequence=0,
                footprint_basis_epoch_id=env.manifest.epoch_id,
                live_mutation_lease_view=_CACHE,
                adopt_fn=adopt_fn,
            )
        )
    assert exc_info.value.kind == "head_basis_stale"


@async_test
async def test_head_gate_inert_without_basis_or_current(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    append_tx(env, "4" * 32, effects_create(node("T1")))
    # No basis supplied → pre-S05 behavior (the gate is opt-in threading).
    admission = gov.admit_carto_job_locked(**_admit_kwargs(env, root_uuid="g"))
    assert admission["success"] is True
    # A current basis passes even with journal activity (a free region).
    admission2 = gov.admit_carto_job_locked(
        **_admit_kwargs(
            env,
            root_uuid="f1",
            dedupe_key="a" * 64,
            job_payload={"id": "job-candidate-2", "type": "CARTO_REFRESH"},
            job_file=env.jobs_root / "job-candidate-2.json",
            footprint_basis_sequence=1,
            footprint_basis_epoch_id=env.manifest.epoch_id,
            live_mutation_lease_view=_CACHE,
        )
    )
    assert admission2["success"] is True
