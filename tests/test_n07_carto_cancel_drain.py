"""N07 control/offload safe points; scheduler/drain D01–D09 follow with wiring."""

from __future__ import annotations

import asyncio

import pytest

from n07_job_harness import ThreadGate, job_context, scrubbed_runtime
from workflowy_mcp import carto_job_runtime as runtime


@pytest.mark.asyncio
async def test_runtime_requests_observe_only_safe_owner_checkpoint(scrubbed_runtime):
    restart = {"restart_id": "restart-test", "observed": False}
    control = runtime.CartoJobControl(task=asyncio.current_task(), restart_state=restart)
    assert control.restart_state is restart
    assert not control.user_cancel_requested()
    control.checkpoint("active-send")
    assert not restart["observed"]
    restart["restart_id"] = None  # N06 abandons before observation.
    control.checkpoint("file-head", restart_boundary=True)
    assert not restart["observed"]
    async def foreign():
        with pytest.raises(RuntimeError, match="owning task"):
            control.checkpoint("foreign")
    await asyncio.create_task(foreign())
    assert control.phase == "file-head"
    restart["restart_id"] = "restart-next"
    with pytest.raises(asyncio.CancelledError, match="restart boundary"):
        control.checkpoint("file-head", restart_boundary=True)
    assert restart["observed"] and not control.user_cancel_requested()
    restart["restart_id"] = None  # An observed stop never resumes.
    with pytest.raises(asyncio.CancelledError, match="restart boundary"):
        control.checkpoint("file-head", restart_boundary=True)
    user = runtime.CartoJobControl(task=asyncio.current_task())
    user.request_user_cancel()
    user.request_user_cancel()
    assert user.user_cancel_requested() and not user.user_observed
    with pytest.raises(asyncio.CancelledError, match="user cancellation"):
        user.checkpoint("after-patch")
    assert user.user_observed and user.phase == "after-patch"


@pytest.mark.asyncio
async def test_runtime_cpu_cooperative_cancel_joins_exact_disk_future(scrubbed_runtime):
    gate = ThreadGate(scrubbed_runtime / "joined.txt")
    control = runtime.CartoJobControl()
    exited = []
    async def run():
        control.task = asyncio.current_task()
        with runtime.carto_job_scope(job_context(scrubbed_runtime, control)):
            try:
                await runtime.run_carto_cpu("disk", gate.write)
            finally:
                exited.append(gate.finished.is_set())
        pytest.fail("cooperative stop was not observed at the CPU return boundary")
    task = asyncio.create_task(run())
    try:
        await gate.wait_entered()
        exact = control.cpu_future
        assert exact is not None and not exact.done()
        control.request_user_cancel()
        outside = asyncio.create_task(asyncio.sleep(0, result="outside progressed"))
        assert await outside == "outside progressed"
        assert not task.done() and control.cpu_future is exact
        assert not control.user_observed and not exited and not gate.path.exists()
    finally:
        gate.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert exited == [True] and gate.path.read_text() == "joined disk work"
    assert gate.calls == 1 and exact.done() and not exact.cancelled()
    assert control.cpu_future is None and control.user_observed
    assert runtime.current_carto_job_context() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["ap_core", "root_parent", "inbox_parent"])
async def test_typed_only_hold_blocks_drain_without_work_token(scrubbed_runtime, monkeypatch, kind):
    """D04: real typed holds alone keep the real N06 drain probe busy."""
    from types import SimpleNamespace
    from n05_region_harness import region_client
    from workflowy_mcp import daemon_lifecycle as lifecycle, mutation_locks as locks, server
    from workflowy_mcp import mutation_lease_governance as regions
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary

    monkeypatch.setenv(lifecycle.DRAIN_TIMEOUT_ENV, "3600")
    monkeypatch.setenv(lifecycle._CALL_TIMEOUT_ENV, "0")
    monkeypatch.setattr(locks, "_LOCKS", locks._RegionRegistry())
    controller = lifecycle.DaemonLifecycle(identity=SimpleNamespace(warnings=()))
    controller.register_drain_probe("node_locks", server._node_locks_drain_busy)
    assert not controller._tokens and not controller._background and not controller._busy()
    client = region_client(scrubbed_runtime)
    def factory(snapshot):
        if kind == "ap_core":
            return (regions.build_region_ap_core("N07D04"),)
        parent = (regions.ReservedMutationParent.ROOT if kind == "root_parent"
                  else regions.ReservedMutationParent.INBOX)
        return (regions.build_region_child_set(parent, cache_by_id=snapshot.nodes_by_id),)
    async with cache_operation_boundary(client, "n07-typed-only-drain"):
        async with locks.mutation_region_locks(
            client=client, operation_label="n07-typed-only-drain", region_factory=factory,
        ):
            assert locks.registry_held_keys() == frozenset(), "fixture accidentally held an ordinary UUID"
            assert not controller._tokens and not controller._background, "ordinary work masked the drain probe"
            assert server._node_locks_drain_busy(), "typed-only hold disappeared from drain"
            assert controller._busy(), "drain ignored its registered typed observer"
        assert not server._node_locks_drain_busy() and not controller._busy()
    assert not locks._LOCKS.holders and not locks._LOCKS.waiters


@pytest.mark.asyncio
async def test_runtime_repeated_waiter_cancellation_joins_original_future(scrubbed_runtime):
    gate = ThreadGate(scrubbed_runtime / "joined-after-cancel.txt")
    control = runtime.CartoJobControl()
    exited = []
    async def run():
        control.task = asyncio.current_task()
        with runtime.carto_job_scope(job_context(scrubbed_runtime, control)):
            try:
                return await runtime.run_carto_cpu("disk", gate.write)
            finally:
                exited.append(gate.finished.is_set())
    task = asyncio.create_task(run())
    try:
        await gate.wait_entered()
        exact = control.cpu_future
        # Test injection only: production user/restart fronts never call this.
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not task.done(), "waiter cancellation detached the disk worker"
            assert control.cpu_future is exact and not exact.cancelled()
        assert not exited and gate.calls == 1
    finally:
        gate.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert exited == [True] and gate.finished.is_set() and gate.path.exists()
    assert exact.done() and not exact.cancelled() and control.cpu_future is None
    assert runtime.current_carto_job_context() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["pending", "cooperative", "already-done"])
async def test_registered_cancel_branch_ignores_terminal_json_and_pid(scrubbed_runtime, monkeypatch, case):
    """D07 primitive: actual task completion, never presentation or claim absence."""
    import json
    from workflowy_mcp import carto_job_governance as gov
    job_file = scrubbed_runtime / "job.json"
    job_file.write_text(json.dumps({"id": "task-proof", "type": "CARTO_REFRESH",
                                  "execution_model": "daemon_task", "status": "completed"}))
    release = asyncio.Event()
    task = asyncio.create_task(release.wait())
    requested = []
    def request_stop():
        requested.append(True)
        if case == "cooperative":
            release.set()
    def forbidden(*args, **kwargs):
        raise AssertionError("registered task cancellation used claim/PID/process authority")
    monkeypatch.setattr(gov, "_claim_candidates_for_job", forbidden)
    async def yield_to_task(seconds):
        await asyncio.sleep(0)
    if case == "already-done":
        release.set()
        await task
    try:
        result = await gov.cancel_carto_job(
            job_file, requested_by="n07-fixture", jobs_root=scrubbed_runtime,
            task_cancel=request_stop, task_done=task.done,
            cooperative_timeout_seconds=0 if case == "pending" else 5,
            sleep_fn=yield_to_task, identity_reader=forbidden,
        )
        if case == "pending":
            assert not task.done() and requested == [True]
            assert result["outcome"] == "kill_refused_in_process_job"
            assert result["status"] == "cancelling" and result["cancellation_requested"] is True
            assert result["message"] == "Cancellation requested; the daemon task will stop at its next safe point. No process was killed. Poll system.job.status."
        else:
            assert task.done()
            assert result["outcome"] == ("cooperative" if case == "cooperative" else "already_terminal")
            assert requested == ([True] if case == "cooperative" else [])
        assert gov.carto_cancel_requested(job_file) is (case != "already-done")
    finally:
        release.set()
        await task
