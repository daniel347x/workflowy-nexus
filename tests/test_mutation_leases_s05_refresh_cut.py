"""S05 §18.7 + §10.4(W1) — RefreshCutToken v2, exact-token clearing after a
successful full refresh, post-cut survival, and successor coverage for
uncovered barrier_required tokens.
"""

from __future__ import annotations

import asyncio

import pytest
from mutation_lease_harness import (
    ACCOUNT_A,
    NOW,
    async_test,
    build_region_child_set,
    cache_of,
    make_lease,
    make_lease_env,
    node,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.coherence.refresh_authority import run_compat_patch, run_full_refresh
from workflowy_mcp.coherence.schema import (
    REFRESH_CUT_SCHEMA_VERSION,
    RefreshCutToken,
    read_manifest,
    read_refresh_claim,
)

_NODES = [node("vault"), node("repo", parent_id="vault"), node("file", parent_id="repo")]


def _regions():
    return [build_region_child_set(
        "file",
        cache_by_id=cache_of(("vault", None), ("repo", "vault"), ("file", "repo")),
    )]


def _flag(env, **kwargs):
    return make_lease(env, regions=_regions(), phase="sent", barrier_required=True, **kwargs)


def _files(env):
    directory = gov.governance_paths(env.jobs_root).mutation_leases_dir
    return list(directory.glob("*.lease.json")) if directory.exists() else []


def _fetch(payload=None, callback=None):
    async def fetch():
        if callback is not None:
            callback()
        return {"nodes": [dict(n) for n in (payload or _NODES)]}

    return fetch


# ---------------------------------------------------------------------------
# Schema: v1 compat + v2 round-trip
# ---------------------------------------------------------------------------


def test_v1_cut_reads_as_empty_token_set():
    v1 = {
        "schema_version": 1,
        "account_scope_id": ACCOUNT_A,
        "epoch_number": 3,
        "epoch_id": "e" * 32,
        "journal_head_seq": 9,
        "hard_barrier_generation": 2,
        "external_dirt_generation": 1,
        "captured_at": NOW,
    }
    cut = RefreshCutToken.from_dict(v1)
    assert cut.barrier_required_lease_ids == ()
    assert cut.schema_version == REFRESH_CUT_SCHEMA_VERSION
    # ...and it serializes as v2 with the empty tuple.
    assert cut.to_dict()["barrier_required_lease_ids"] == []
    assert cut.to_dict()["schema_version"] == REFRESH_CUT_SCHEMA_VERSION


def test_v2_roundtrip_and_strictness():
    cut = RefreshCutToken(
        schema_version=REFRESH_CUT_SCHEMA_VERSION,
        account_scope_id=ACCOUNT_A,
        epoch_number=3,
        epoch_id="e" * 32,
        journal_head_seq=9,
        hard_barrier_generation=2,
        external_dirt_generation=1,
        captured_at=NOW,
        barrier_required_lease_ids=("1" * 32, "2" * 32),
    )
    decoded = RefreshCutToken.from_dict(cut.to_dict())
    assert decoded == cut
    # Unknown future version fails closed.
    from workflowy_mcp.coherence.errors import UnsupportedCoherenceSchemaError

    with pytest.raises(UnsupportedCoherenceSchemaError):
        RefreshCutToken.from_dict({**cut.to_dict(), "schema_version": 99})
    # Unsorted/duplicate token sets fail closed.
    from workflowy_mcp.coherence.errors import CoherenceSchemaError

    with pytest.raises(CoherenceSchemaError):
        RefreshCutToken(
            schema_version=REFRESH_CUT_SCHEMA_VERSION,
            account_scope_id=ACCOUNT_A,
            epoch_number=3,
            epoch_id="e" * 32,
            journal_head_seq=9,
            hard_barrier_generation=2,
            external_dirt_generation=1,
            captured_at=NOW,
            barrier_required_lease_ids=("2" * 32, "1" * 32),
        )


# ---------------------------------------------------------------------------
# Exact-token clearing after a successful full refresh
# ---------------------------------------------------------------------------


@async_test
async def test_token_captured_before_cut_clears_after_refresh(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease = _flag(env)
    outcome = await run_full_refresh(
        paths=env.paths,
        fetch=_fetch(),
        refresh_kind="recovery",
        settle_seconds=0.0,
        snapshot_dir=env.snapshot_dir,
    )
    assert outcome.status == "published"
    assert lease.lease_id in outcome.barrier_required_cleared
    assert outcome.barrier_required_clear_failed is False
    assert _files(env) == []
    # The machine is no longer hard-stopped (and no ordinary barrier
    # generation was ever minted for this token).
    assert read_manifest(env.paths).dirty_status.active is False
    status = mlg.mutation_barrier_required_tokens(env.jobs_root, account_scope_id=env.account)
    assert status.tokens == ()


@async_test
async def test_no_ordinary_barrier_generation_required_for_cleanup(tmp_path):
    """§10.3: exact covered token cleanup works even when no ordinary
    barrier generation was minted at all."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    _flag(env)
    assert read_manifest(env.paths).dirty_status.active is False
    outcome = await run_full_refresh(
        paths=env.paths,
        fetch=_fetch(),
        refresh_kind="system",
        settle_seconds=0.0,
        snapshot_dir=env.snapshot_dir,
    )
    assert outcome.barrier_required_cleared
    assert read_manifest(env.paths).dirty_status.active is False


@async_test
async def test_token_created_after_capture_survives(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    late = {"lease": None}

    def create_late_flag():
        late["lease"] = _flag(env)

    outcome = await run_full_refresh(
        paths=env.paths,
        fetch=_fetch(callback=create_late_flag),
        refresh_kind="system",
        settle_seconds=0.0,
        snapshot_dir=env.snapshot_dir,
    )
    assert outcome.status == "published"
    assert outcome.barrier_required_cleared == ()
    # The post-cut token survives and keeps hard-stopping.
    assert _files(env) != []
    tokens = mlg.mutation_barrier_required_tokens(env.jobs_root, account_scope_id=env.account)
    assert tokens.tokens == (late["lease"].lease_id,)


@async_test
async def test_replacement_or_mismatch_token_survives(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease = _flag(env)
    # Rewrite the artifact with the flag removed before the refresh: the
    # exact (lease_id + barrier_required=true) verification must preserve it.
    original = mlg.read_mutation_lease_set(_files(env)[0])
    updated = original.with_updates(barrier_required=False)
    mlg.write_mutation_lease_set(updated, env.jobs_root)
    outcome = await run_full_refresh(
        paths=env.paths,
        fetch=_fetch(),
        refresh_kind="system",
        settle_seconds=0.0,
        snapshot_dir=env.snapshot_dir,
    )
    assert outcome.barrier_required_cleared == ()
    survivors = _files(env)
    assert len(survivors) == 1
    assert mlg.read_mutation_lease_set(survivors[0]).lease_id == lease.lease_id


@async_test
async def test_failed_refresh_clears_none(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease = _flag(env)

    async def failing_fetch():
        raise RuntimeError("simulated export failure")

    with pytest.raises(RuntimeError, match="simulated export failure"):
        await run_full_refresh(
            paths=env.paths,
            fetch=failing_fetch,
            refresh_kind="system",
            settle_seconds=0.0,
            snapshot_dir=env.snapshot_dir,
        )
    survivors = _files(env)
    assert len(survivors) == 1
    assert mlg.read_mutation_lease_set(survivors[0]).lease_id == lease.lease_id
    tokens = mlg.mutation_barrier_required_tokens(env.jobs_root, account_scope_id=env.account)
    assert tokens.tokens == (lease.lease_id,)


@async_test
async def test_compat_patch_clears_none(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease = _flag(env)
    outcome = await run_compat_patch(
        paths=env.paths,
        patches=[{"id": "file", "name": "renamed-file"}],
        snapshot_dir=env.snapshot_dir,
    )
    assert outcome.status == "published"
    survivors = _files(env)
    assert len(survivors) == 1
    assert mlg.read_mutation_lease_set(survivors[0]).lease_id == lease.lease_id


def test_clearing_call_site_is_full_refresh_only():
    """§10.3/§19: the clearing authority is invoked at exactly ONE production
    site (the owning full refresh) — checkpoint and compat patch can never
    clear barrier_required tokens."""
    from pathlib import Path

    source = (Path(__file__).parent.parent / "src" / "workflowy_mcp" / "coherence" / "refresh_authority.py").read_text(encoding="utf-8")
    # Exactly ONE import + exactly ONE call, and the call lives in the
    # owning full refresh (never in checkpoint/compat paths).
    assert source.count("clear_covered_barrier_required_tokens(") == 1
    assert source.count("clear_covered_barrier_required_tokens") == 2
    assert "clear_covered_barrier_required_tokens(\n                    _jobs_root(paths)," in source


# ---------------------------------------------------------------------------
# W1 (§10.4) — successor coverage for uncovered tokens
# ---------------------------------------------------------------------------


@async_test
async def test_w1_uncovered_token_serializes_successor_not_dedupe(tmp_path):
    """A join candidate whose motivating LIVE barrier_required lease id is
    NOT in the active refresh's captured cut is NOT deduped: it waits and
    acquires exactly one serialized successor, whose cut covers the token
    and clears it."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    gate = asyncio.Event()

    async def parked_fetch():
        await gate.wait()
        return {"nodes": [dict(n) for n in _NODES]}

    owner_task = asyncio.create_task(
        run_full_refresh(
            paths=env.paths,
            fetch=parked_fetch,
            refresh_kind="system",
            settle_seconds=0.0,
            snapshot_dir=env.snapshot_dir,
        )
    )
    # Wait until the owner's claim is ACTIVE with its (tokenless) cut.
    for _ in range(200):
        claim = read_refresh_claim(env.paths)
        if claim is not None and not claim.is_terminal:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("owner refresh never became active")
    assert claim.cut_token is not None
    assert claim.cut_token.barrier_required_lease_ids == ()

    # NOW the blocking artifact appears — after the active cut was captured.
    late = _flag(env)

    joiner_task = asyncio.create_task(
        run_full_refresh(
            paths=env.paths,
            fetch=_fetch(),
            refresh_kind="recovery",
            settle_seconds=0.0,
            snapshot_dir=env.snapshot_dir,
            poll_seconds=0.02,
        )
    )
    await asyncio.sleep(0.1)
    assert not joiner_task.done()  # NOT deduped onto the owner: it waits.
    gate.set()
    owner_outcome, joiner_outcome = await asyncio.gather(owner_task, joiner_task)
    assert owner_outcome.status == "published"
    assert owner_outcome.barrier_required_cleared == ()
    # The successor published its own epoch with a cut covering the token.
    assert joiner_outcome.status == "published"
    assert joiner_outcome.successor_refresh_performed is True
    assert late.lease_id in joiner_outcome.barrier_required_cleared
    assert _files(env) == []
    assert read_manifest(env.paths).epoch_number == owner_outcome.epoch_number + 1


@async_test
async def test_w1_covered_token_joins_and_winner_clears(tmp_path):
    """The flip side: a requester whose token IS in the active cut JOINS the
    active refresh (one download, both succeed) and the winner clears it."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    lease = _flag(env)
    gate = asyncio.Event()

    async def parked_fetch():
        await gate.wait()
        return {"nodes": [dict(n) for n in _NODES]}

    owner_task = asyncio.create_task(
        run_full_refresh(
            paths=env.paths,
            fetch=parked_fetch,
            refresh_kind="recovery",
            settle_seconds=0.0,
            snapshot_dir=env.snapshot_dir,
        )
    )
    for _ in range(200):
        claim = read_refresh_claim(env.paths)
        if claim is not None and not claim.is_terminal:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("owner refresh never became active")
    assert claim.cut_token is not None
    assert claim.cut_token.barrier_required_lease_ids == (lease.lease_id,)

    joiner_task = asyncio.create_task(
        run_full_refresh(
            paths=env.paths,
            fetch=_fetch(),
            refresh_kind="system",
            settle_seconds=0.0,
            snapshot_dir=env.snapshot_dir,
            poll_seconds=0.02,
        )
    )
    await asyncio.sleep(0.05)
    gate.set()
    owner_outcome, joiner_outcome = await asyncio.gather(owner_task, joiner_task)
    assert owner_outcome.status == "published"
    assert lease.lease_id in owner_outcome.barrier_required_cleared
    assert joiner_outcome.status == "joined"
    assert joiner_outcome.deduplicated is True
    assert lease.lease_id in joiner_outcome.barrier_required_cleared
    assert _files(env) == []
