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
