"""S05 Remediation Chain 2 (A3) — the locked §15.3 production timing
diagnostics (work order WO-S05-WHOLE-SESSION-AUDIT-002).

ONE bounded internal timing record type (``MutationLeaseTimingRecord``)
covers revalidated acquisition (additive ``timings`` result field + one
structured log event), phase transitions, and release (one structured log
event each).  Every emitted record carries ALL locked keys —
``adoption_ms``, ``region_derivation_ms``, ``admission_sweep_ms``,
``waited_ms``, ``phase_write_ms``, ``release_ms`` — populated and
non-negative, with injected clocks where appropriate.  The existing
aggregate latency acceptance tests in ``test_mutation_leases_s05_latency.py``
are retained unchanged and run in the same battery.
"""

from __future__ import annotations

import json
import logging

import pytest
from mutation_lease_harness import (
    ACCOUNT_A,
    async_test,
    build_region_child_set,
    cache_of,
    make_lease_env,
    node,
)

from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.mutation_lease_governance import (
    MutationLeaseTimingRecord,
    acquire_mutation_lease_set_async,
    acquire_revalidated_mutation_lease_async,
)

_NODES = [node("vault"), node("repo", parent_id="vault"), node("file", parent_id="repo")]
_CACHE = cache_of(("vault", None), ("repo", "vault"), ("file", "repo"))

_LOCKED_KEYS = {
    "adoption_ms",
    "region_derivation_ms",
    "admission_sweep_ms",
    "waited_ms",
    "phase_write_ms",
    "release_ms",
}

_LOGGER_NAME = "workflowy_mcp.mutation_lease_governance"


def _regions():
    return [build_region_child_set("file", cache_by_id=_CACHE)]


def _factory(snapshot):
    return [build_region_child_set("file", cache_by_id=snapshot.nodes_by_id)]


def _fake_clock(state: dict) -> callable:
    def fake_monotonic() -> float:
        state["now"] += 0.001
        return state["now"]

    return fake_monotonic


def _timing_events(caplog, operation: str) -> list[dict]:
    events: list[dict] = []
    marker = f"operation={operation} "
    for record in caplog.records:
        message = record.getMessage()
        if "mutation_lease_timing" not in message or marker not in message:
            continue
        events.append(json.loads(message.split(marker, 1)[1]))
    return events


@async_test
async def test_acquisition_result_carries_all_timing_keys_nonnegative(tmp_path):
    """A3: the revalidated acquisition's additive internal result field
    carries every locked §15.3 key, populated and non-negative."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    result = await acquire_revalidated_mutation_lease_async(
        client=env.client,
        operation_label="timing-acquisition",
        operation_kind="create",
        region_factory=_factory,
        transaction_id="1" * 32,
        jobs_root=env.jobs_root,
    )
    assert isinstance(result.timings, MutationLeaseTimingRecord)
    payload = result.timings.to_dict()
    assert set(payload) == _LOCKED_KEYS
    assert all(isinstance(value, float) for value in payload.values())
    assert all(value >= 0.0 for value in payload.values())
    # Uncontended first acquisition: no contention rounds occurred.
    assert result.contention_count == 0
    await mlg.release_mutation_lease_set_async(
        result.handle, disposition="nothing_sent", jobs_root=env.jobs_root
    )


@async_test
async def test_acquisition_timings_with_injected_clock_are_deterministic(tmp_path):
    """A3: with an injected monotonic clock, every measured acquisition span
    (adoption, region derivation, the admission sweep) reflects the injected
    time — deterministic, never wall-clock-dependent."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    clock = {"now": 0.0}
    result = await acquire_revalidated_mutation_lease_async(
        client=env.client,
        operation_label="timing-acquisition-injected",
        operation_kind="create",
        region_factory=_factory,
        transaction_id="2" * 32,
        jobs_root=env.jobs_root,
        monotonic_fn=_fake_clock(clock),
    )
    payload = result.timings.to_dict()
    assert set(payload) == _LOCKED_KEYS
    # Every measured span called the injected clock twice (start + end), so
    # each populated span is a positive multiple of the 1ms injected step.
    assert payload["adoption_ms"] > 0.0  # a fresh T1 adoption was measured
    assert payload["region_derivation_ms"] > 0.0
    # Chain 2 Round 2 (F1): the injected clock is now forwarded through the
    # bounded-wait adapter into the raw acquisition helper, so the initial
    # sweep's measured span is EXACTLY one injected 1ms step (start+end) —
    # strictly deterministic, never a wall-clock measurement.
    assert payload["admission_sweep_ms"] == pytest.approx(1.0, abs=1e-9)
    assert payload["phase_write_ms"] == 0.0  # no phase write at acquisition
    assert payload["release_ms"] == 0.0
    await mlg.release_mutation_lease_set_async(
        result.handle, disposition="nothing_sent", jobs_root=env.jobs_root
    )


@async_test
async def test_acquisition_emits_one_structured_log_event(tmp_path, caplog):
    """A3: the acquisition also emits ONE structured log event carrying all
    locked keys (the same single record type — no second timing authority)."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
        result = await acquire_revalidated_mutation_lease_async(
            client=env.client,
            operation_label="timing-acquisition-log",
            operation_kind="create",
            region_factory=_factory,
            transaction_id="3" * 32,
            jobs_root=env.jobs_root,
        )
    events = _timing_events(caplog, "acquisition")
    assert len(events) == 1
    assert set(events[0]) == _LOCKED_KEYS
    assert all(value >= 0.0 for value in events[0].values())
    await mlg.release_mutation_lease_set_async(
        result.handle, disposition="nothing_sent", jobs_root=env.jobs_root
    )


@async_test
async def test_phase_transition_emits_timing_log_event(tmp_path, caplog):
    """A3: a phase transition emits the structured timing event with every
    locked key; phase_write_ms reflects the injected clock."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    handle = await acquire_mutation_lease_set_async(
        account_scope_id=env.account,
        operation_kind="create",
        regions=_regions(),
        transaction_id="4" * 32,
        jobs_root=env.jobs_root,
        cache_by_id=_CACHE,
    )
    clock = {"now": 0.0}
    with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
        await mlg.mark_mutation_sent(
            handle, jobs_root=env.jobs_root, monotonic_fn=_fake_clock(clock)
        )
    events = _timing_events(caplog, "phase_write:sent")
    assert len(events) == 1
    payload = events[0]
    assert set(payload) == _LOCKED_KEYS
    assert all(value >= 0.0 for value in payload.values())
    assert payload["phase_write_ms"] > 0.0
    # The lease is now at 'sent'; nothing was ever sent, so the resolved
    # conclusively_not_committed disposition is the correct cleanup.
    await mlg.release_mutation_lease_set_async(
        handle, disposition="conclusively_not_committed", jobs_root=env.jobs_root
    )


@async_test
async def test_release_emits_timing_log_event(tmp_path, caplog):
    """A3: a release emits the structured timing event with every locked
    key; release_ms reflects the injected clock."""
    env = make_lease_env(tmp_path, ACCOUNT_A, nodes=_NODES)
    handle = await acquire_mutation_lease_set_async(
        account_scope_id=env.account,
        operation_kind="create",
        regions=_regions(),
        transaction_id="5" * 32,
        jobs_root=env.jobs_root,
        cache_by_id=_CACHE,
    )
    clock = {"now": 0.0}
    with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
        await mlg.release_mutation_lease_set_async(
            handle,
            disposition="nothing_sent",
            jobs_root=env.jobs_root,
            monotonic_fn=_fake_clock(clock),
        )
    events = _timing_events(caplog, "release")
    assert len(events) == 1
    payload = events[0]
    assert set(payload) == _LOCKED_KEYS
    assert all(value >= 0.0 for value in payload.values())
    assert payload["release_ms"] > 0.0
