"""S05 §18.2 (waiting) — bounded lease-vs-lease contention: short leases
serialize through cancel-aware polling OUTSIDE admission.mutex; long-held
conflicts refuse with retry_after; no event-loop blocking sleep anywhere.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from mutation_lease_harness import (
    ACCOUNT_A,
    async_test,
    build_region_child_set,
    cache_of,
    make_lease,
    make_lease_env,
)

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.mutation_lease_governance import (
    MutationLeaseConflictError,
    _acquire_lease_with_bounded_wait_async,
    acquire_mutation_lease_set_async,
)

_CACHE = cache_of(("vault", None), ("repo", "vault"), ("file", "repo"), ("f1", "file"))


def _regions():
    return [build_region_child_set("file", cache_by_id=_CACHE)]


async def _acquire(env, **kwargs):
    return await acquire_mutation_lease_set_async(
        account_scope_id=env.account,
        operation_kind="test_op",
        regions=_regions(),
        jobs_root=env.jobs_root,
        cache_by_id=_CACHE,
        **kwargs,
    )


@async_test
async def test_short_vs_short_serializes_and_both_succeed(tmp_path):
    """Routine same-parent two-agent capture: the second waits (outside the
    mutex) and acquires after the first releases — invisibly, no dedupe."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    first = await _acquire(env)
    contention: dict = {}

    async def waiter():
        return await _acquire_lease_with_bounded_wait_async(
            account_scope_id=env.account,
            operation_kind="test_op",
            regions=_regions(),
            jobs_root=env.jobs_root,
            cache_by_id=_CACHE,
            wait_seconds=3.0,
            poll_seconds=0.02,
            contention=contention,
        )

    task = asyncio.create_task(waiter())
    await asyncio.sleep(0.1)  # the waiter is polling outside admission.mutex
    assert not task.done()
    await mlg.release_mutation_lease_set_async(
        first, disposition="nothing_sent", jobs_root=env.jobs_root
    )
    second = await asyncio.wait_for(task, timeout=3.0)
    assert second.lease_id != first.lease_id
    assert contention["contention_count"] >= 1
    assert contention["waited_seconds"] >= 0.05


@async_test
async def test_wait_budget_expiry_returns_typed_refusal(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(env, regions=_regions())  # holder stays acquired
    sleeps: list[float] = []

    async def recording_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monotonic = {"now": 0.0}

    def fake_monotonic() -> float:
        monotonic["now"] += 0.05
        return monotonic["now"]

    with pytest.raises(MutationLeaseConflictError) as exc_info:
        await _acquire_lease_with_bounded_wait_async(
            account_scope_id=env.account,
            operation_kind="test_op",
            regions=_regions(),
            jobs_root=env.jobs_root,
            cache_by_id=_CACHE,
            wait_seconds=0.2,
            poll_seconds=0.05,
            sleep_fn=recording_sleep,
            monotonic_fn=fake_monotonic,
        )
    assert exc_info.value.conflict["waited_seconds"] >= 0.2
    assert sleeps  # the wait really polled, outside the mutex


@async_test
async def test_short_conflict_expiry_carries_configured_retry_after(tmp_path):
    """Chain 2 (A2) regression: at wait-budget expiry the short-lease conflict
    result carries the CONFIGURED mutation_lease_retry_after_seconds, the
    waited duration, the contention count, and a waitable/refusal state
    consistent with the wait having ended (no hidden continuation).  The
    immediate long-lived refusal behavior is locked separately below."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(env, regions=_regions())  # short holder stays acquired
    monotonic = {"now": 0.0}

    def fake_monotonic() -> float:
        monotonic["now"] += 0.05
        return monotonic["now"]

    async def noop_sleep(seconds: float) -> None:
        return None

    with pytest.raises(MutationLeaseConflictError) as exc_info:
        await _acquire_lease_with_bounded_wait_async(
            account_scope_id=env.account,
            operation_kind="test_op",
            regions=_regions(),
            jobs_root=env.jobs_root,
            cache_by_id=_CACHE,
            wait_seconds=0.2,
            poll_seconds=0.05,
            sleep_fn=noop_sleep,
            monotonic_fn=fake_monotonic,
        )
    configured = float(mlg._governance_config().mutation_lease_retry_after_seconds)
    assert exc_info.value.retry_after == pytest.approx(configured)
    assert exc_info.value.conflict["waited_seconds"] >= 0.2
    assert exc_info.value.conflict["contention_count"] >= 1
    # The bounded wait has ENDED: not marked waitable any longer.
    assert exc_info.value.waitable is False


@async_test
async def test_cancellation_during_wait(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(env, regions=_regions())
    calls = {"count": 0}

    def cancel_check() -> bool:
        calls["count"] += 1
        return calls["count"] >= 2

    with pytest.raises(gov.MutexWaitCancelledError):
        await _acquire_lease_with_bounded_wait_async(
            account_scope_id=env.account,
            operation_kind="test_op",
            regions=_regions(),
            jobs_root=env.jobs_root,
            cache_by_id=_CACHE,
            wait_seconds=5.0,
            poll_seconds=0.01,
            cancel_check=cancel_check,
        )


@async_test
async def test_long_lived_holder_refuses_immediately(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(env, regions=_regions(), hold_mode="long_lived")
    started = time.monotonic()
    with pytest.raises(MutationLeaseConflictError) as exc_info:
        await _acquire_lease_with_bounded_wait_async(
            account_scope_id=env.account,
            operation_kind="test_op",
            regions=_regions(),
            jobs_root=env.jobs_root,
            cache_by_id=_CACHE,
            wait_seconds=5.0,
            poll_seconds=0.01,
        )
    assert time.monotonic() - started < 1.0  # no hidden multi-minute wait
    assert exc_info.value.waitable is False
    assert exc_info.value.retry_after is not None


@async_test
async def test_long_lived_request_against_live_overlap_refuses(tmp_path):
    """§13.3: a long-lived request against any live overlap refuses
    immediately unless the conflict disappears before its single admission."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(env, regions=_regions())  # short holder, still live
    with pytest.raises(MutationLeaseConflictError) as exc_info:
        await _acquire_lease_with_bounded_wait_async(
            account_scope_id=env.account,
            operation_kind="test_op",
            regions=_regions(),
            hold_mode="long_lived",
            jobs_root=env.jobs_root,
            cache_by_id=_CACHE,
            wait_seconds=5.0,
            poll_seconds=0.01,
        )
    assert exc_info.value.waitable is False


@async_test
async def test_no_event_loop_blocking_sleep_in_wait_or_acquire(tmp_path, monkeypatch):
    """The §7.3 adapter polls with asyncio.sleep only — time.sleep is never
    called on the event-loop thread anywhere in the lease path."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_CACHE.values())
    make_lease(env, regions=_regions())

    def forbidden_sync_sleep(seconds):
        raise AssertionError(f"sync time.sleep called on the event loop: {seconds}")

    monkeypatch.setattr(mlg.time, "sleep", forbidden_sync_sleep)
    monkeypatch.setattr(gov.time, "sleep", forbidden_sync_sleep)
    with pytest.raises(MutationLeaseConflictError):
        await _acquire_lease_with_bounded_wait_async(
            account_scope_id=env.account,
            operation_kind="test_op",
            regions=_regions(),
            jobs_root=env.jobs_root,
            cache_by_id=_CACHE,
            wait_seconds=0.1,
            poll_seconds=0.01,
        )
    # A plain uncontended acquisition (a free region) also never blocks.
    handle = await acquire_mutation_lease_set_async(
        account_scope_id=env.account,
        operation_kind="test_op",
        regions=[build_region_child_set("f1", cache_by_id=_CACHE)],
        jobs_root=env.jobs_root,
        cache_by_id=_CACHE,
    )
    assert handle.lease_id
