"""S05 §15/§18.8 — the measured latency contract: uncontended
acquire+release p95 ≤ 100ms on the reference local filesystem, sweep cost
separately reported, phase-write costs, long-lived conflict refusal, and
the mocked rapid-capture overhead comparison against the P0 budget.  No
event-loop synchronous sleep; no network of any kind in lease admission.
"""

from __future__ import annotations

import statistics
import time

import pytest
from mutation_lease_harness import (
    ACCOUNT_A,
    async_test,
    build_region_child_set,
    cache_of,
    live_identity,
    make_lease,
    make_lease_env,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg

_CACHE = cache_of(
    ("vault", None),
    ("repo", "vault"),
    ("file", "repo"),
    ("f1", "file"),
    ("g", "vault"),
)


def _regions(key="file"):
    return [build_region_child_set(key, cache_by_id=_CACHE)]


async def _acquire(env, key="file", **kwargs):
    return await mlg.acquire_mutation_lease_set_async(
        account_scope_id=env.account,
        operation_kind="bench_op",
        regions=_regions(key),
        jobs_root=env.jobs_root,
        cache_by_id=_CACHE,
        **kwargs,
    )


def _percentile(samples: list[float], pct: float) -> float:
    ordered = sorted(samples)
    index = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[index]


def _report(label: str, samples: list[float]) -> dict[str, float]:
    stats = {
        "p50": _percentile(samples, 50),
        "p95": _percentile(samples, 95),
        "max": max(samples),
        "median": statistics.median(samples),
    }
    print(
        f"\nLATENCY {label}: p50={stats['p50']*1000:.1f}ms "
        f"p95={stats['p95']*1000:.1f}ms max={stats['max']*1000:.1f}ms n={len(samples)}"
    )
    return stats


@async_test
async def test_uncontended_acquire_release_p95(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    # Warm the filesystem caches.
    handle = await _acquire(env, key="g")
    await mlg.release_mutation_lease_set_async(handle, disposition="nothing_sent", jobs_root=env.jobs_root)
    samples: list[float] = []
    keys = ["file", "g", "f1"]
    for index in range(100):
        started = time.perf_counter()
        handle = await _acquire(env, key=keys[index % len(keys)])
        await mlg.release_mutation_lease_set_async(
            handle, disposition="nothing_sent", jobs_root=env.jobs_root
        )
        samples.append(time.perf_counter() - started)
    stats = _report("acquire+release (empty dir)", samples)
    assert stats["p95"] <= 0.100, f"acquire+release p95 {stats['p95']*1000:.1f}ms exceeds 100ms"


@async_test
async def test_acquire_release_with_representative_artifacts(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    identity = live_identity()
    # Representative existing CARTO/Q3 artifacts (claims, tombstones, Q3) —
    # rooted at "g" so the bench keys (file/f1) stay conflict-free.
    for index in range(4):
        footprint = gov.compute_footprint(None, "g", _CACHE, kind="file")
        claim = gov.build_claim(
            job_id=f"job-{index}",
            job_type="CARTO_REFRESH",
            dedupe_key=f"{index}" * 64,
            account_scope_id=env.account,
            footprint=footprint,
            launcher="agent",
            parent_job_id=None,
            launcher_pid=identity.pid,
            pid=identity.pid,
            pid_create_time=identity.create_time,
            pid_start_ticks=identity.start_ticks,
            pid_boot_id=identity.boot_id,
            handoff_state="running",
            spawn_started_at=None,
            execution_owner="launcher",
        )
        gov.write_claim(claim, env.jobs_root)
        tombstone = gov.build_tombstone_from_claim(claim)
        gov.write_tombstone_max_merge(tombstone, env.jobs_root)
        gov.write_q3_lease(
            gov.build_q3_lease(
                lease_id=f"{index}" * 32,
                account_scope_id=env.account,
                footprint=footprint,
                pid=identity.pid,
                pid_create_time=identity.create_time,
                pid_start_ticks=identity.start_ticks,
                pid_boot_id=identity.boot_id,
            ),
            env.jobs_root,
        )
    samples: list[float] = []
    keys = ["file", "f1"]
    for index in range(60):
        started = time.perf_counter()
        handle = await _acquire(env, key=keys[index % len(keys)])
        await mlg.release_mutation_lease_set_async(
            handle, disposition="nothing_sent", jobs_root=env.jobs_root
        )
        samples.append(time.perf_counter() - started)
    stats = _report("acquire+release (CARTO/Q3 artifacts)", samples)
    assert stats["p95"] <= 0.100


@async_test
async def test_sweep_cost_reported_separately(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    samples: list[float] = []
    for _ in range(60):
        started = time.perf_counter()
        gov.sweep_region_governance(env.jobs_root)
        samples.append(time.perf_counter() - started)
    stats = _report("sweep_region_governance (per acquisition)", samples)
    # P0 measured ~8ms median on an idle directory; assert the same order.
    assert stats["p95"] <= 0.050


@async_test
async def test_phase_write_cycle_cost(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    from mutation_lease_harness import append_tx, effects_create, node

    samples: list[float] = []
    for index in range(30):
        handle = await _acquire(env)
        started = time.perf_counter()
        await mlg.mark_mutation_sent(handle, jobs_root=env.jobs_root)
        await mlg.mark_mutation_verified(handle, "canonical_get", jobs_root=env.jobs_root)
        record, _ = append_tx(env, handle.transaction_id, effects_create(node(f"n-{index}")))
        await mlg.mark_mutation_journaled(
            handle, record.sequence, record.transaction_id, jobs_root=env.jobs_root
        )
        await mlg.release_mutation_lease_set_async(
            handle, disposition="journaled", jobs_root=env.jobs_root
        )
        samples.append(time.perf_counter() - started)
    stats = _report("phase cycle sent->verified->journaled->release", samples)
    assert stats["p95"] <= 0.100


@async_test
async def test_long_lived_conflict_refusal_is_immediate(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(env, regions=_regions(), hold_mode="long_lived")
    samples: list[float] = []
    for _ in range(20):
        started = time.perf_counter()
        with pytest.raises(mlg.MutationLeaseConflictError):
            await _acquire(env)
        samples.append(time.perf_counter() - started)
    stats = _report("long-lived conflict refusal", samples)
    assert stats["p95"] <= 0.050


@async_test
async def test_mocked_rapid_capture_overhead_vs_p0_budget(tmp_path):
    """End-to-end mocked public-v1 single-create with/without the lease
    substrate (no real Workflowy writes): the median lease overhead must
    stay ≤ max(100ms, 10% of the P0 end-to-end capture median (~1.2s))."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    from mutation_lease_harness import append_tx, effects_create, node

    async def mocked_send() -> None:
        # The pure-transport P0 create is ~0.25s; the GOVERNED write lane is
        # ~1.0s.  The lease adds nothing to either — simulate the pure POST.
        await asyncio_sleep(0.001)

    async def asyncio_sleep(seconds: float) -> None:
        import asyncio

        await asyncio.sleep(seconds)

    async def capture_without_lease(index: int) -> None:
        await mocked_send()

    async def capture_with_lease(index: int) -> None:
        result = await mlg.acquire_revalidated_mutation_lease_async(
            client=env.client,
            operation_label="bench-capture",
            operation_kind="create",
            region_factory=lambda snapshot: [
                build_region_child_set("file", cache_by_id=snapshot.nodes_by_id)
            ],
            transaction_id=f"{index:032d}"[:32].replace("0", "a", 1) if False else f"{index:032x}",
            jobs_root=env.jobs_root,
        )
        handle = result.handle
        await mlg.mark_mutation_sent(handle, jobs_root=env.jobs_root)
        await mocked_send()
        await mlg.mark_mutation_verified(handle, "mock_post_listing", jobs_root=env.jobs_root)
        record, _ = append_tx(env, handle.transaction_id, effects_create(node(f"cap-{index}")))
        await mlg.mark_mutation_journaled(
            handle, record.sequence, record.transaction_id, jobs_root=env.jobs_root
        )
        await mlg.release_mutation_lease_set_async(
            handle, disposition="journaled", jobs_root=env.jobs_root
        )

    with_samples: list[float] = []
    without_samples: list[float] = []
    for index in range(20):
        started = time.perf_counter()
        await capture_without_lease(index)
        without_samples.append(time.perf_counter() - started)
        started = time.perf_counter()
        await capture_with_lease(index)
        with_samples.append(time.perf_counter() - started)
    overhead = [
        with_samples[index] - without_samples[index] for index in range(len(with_samples))
    ]
    stats = _report("mocked capture lease overhead (per-op deltas)", overhead)
    budget = max(0.100, 0.10 * 1.2)
    assert stats["median"] <= budget, (
        f"median lease overhead {stats['median']*1000:.1f}ms exceeds the P0 budget {budget*1000:.1f}ms"
    )
    assert stats["p95"] <= budget * 2


@async_test
async def test_rapid_capture_two_agent_handoff(tmp_path):
    """§15.2: routine two-agent same-region contention completes BOTH
    operations within the configured wait budget under a sub-second holder."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    first = await _acquire(env)

    async def holder_release_after(delay: float) -> None:
        import asyncio

        await asyncio.sleep(delay)
        await mlg.release_mutation_lease_set_async(
            first, disposition="nothing_sent", jobs_root=env.jobs_root
        )

    import asyncio

    releaser = asyncio.create_task(holder_release_after(0.15))
    started = time.perf_counter()
    second = await mlg._acquire_lease_with_bounded_wait_async(
        account_scope_id=env.account,
        operation_kind="bench_op",
        regions=_regions(),
        jobs_root=env.jobs_root,
        cache_by_id=_CACHE,
        wait_seconds=3.0,
        poll_seconds=0.02,
    )
    total = time.perf_counter() - started
    await releaser
    assert second.lease_id
    assert total < 3.0
    print(f"\nLATENCY two-agent handoff: {total*1000:.1f}ms total for the waiter")
