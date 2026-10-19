"""N07 control/offload safe points; scheduler/drain D01–D09 follow with wiring."""

from __future__ import annotations

import asyncio

import pytest

from n07_job_harness import ThreadGate, job_context, scrubbed_runtime, task_core_environment, claimed_task_environment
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


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "false", "raise"])
async def test_startup_marks_prior_daemon_tasks_without_resuming_or_blocking_serving(scrubbed_runtime, monkeypatch, failure):
    import json
    import threading
    from types import MappingProxyType
    from workflowy_mcp import server, carto_job_governance as gov
    from workflowy_mcp.coherence.operation_cache import current_operation_cache
    from workflowy_mcp.mutation_locks import MUTATION_LOCK_STATE
    jobs, loop_thread = scrubbed_runtime, threading.get_ident()
    interrupted = {"id": "interrupted", "type": "CARTO_REFRESH", "status": "running",
                   "execution_model": "daemon_task", "execution_owner": "launcher", "pid": 999999,
                   "cache_refresh_required": True, "claim_id": "old-claim", "progress": {"nodes_updated": 3}}
    terminal = {**interrupted, "id": "terminal", "status": "completed"}
    legacy = {"id": "legacy-adopted", "type": "CARTO_REFRESH", "status": "running",
              "execution_owner": "worker", "detached": True, "pid": 12345}
    for value in (interrupted, terminal, legacy):
        (jobs / f"{value['id']}.json").write_text(json.dumps(value))
    (jobs / "broken.json").write_text("not JSON")
    gov.create_cancellation_sentinel("interrupted", "fixture", jobs)
    original = server.merge_write_carto_job_status
    writes, warnings = [], []
    def writer(path, value):
        assert threading.get_ident() != loop_thread, "startup mark ran on loop"
        assert runtime.current_carto_job_context() is None and current_operation_cache(required=False) is None
        assert MUTATION_LOCK_STATE.get() is None
        writes.append(value["id"])
        if failure == "false":
            return False
        if failure == "raise":
            raise OSError("fixture read-only directory")
        return original(path, value)
    def forbidden(*args, **kwargs):
        raise AssertionError("startup resumed or PID-classified an old daemon task")
    monkeypatch.setattr(server, "merge_write_carto_job_status", writer)
    monkeypatch.setattr(server, "_get_carto_jobs_base_dir", lambda: str(jobs))
    monkeypatch.setattr(server, "_carto_startup_failed_jobs", MappingProxyType({}))
    monkeypatch.setattr(server, "log_event", lambda message, category: warnings.append(message))
    monkeypatch.setattr(server, "_schedule_carto_job", forbidden)
    monkeypatch.setattr(server, "inspect_carto_job_liveness", forbidden)
    await server._mark_abandoned_carto_tasks_at_startup()  # Failure MUST NOT escape this call.
    assert writes == ["interrupted"]
    memory = server._carto_startup_failed_jobs["interrupted"]
    assert memory["status"] == "failed" and memory["error_kind"] == "daemon_restarted"
    assert memory["error"] == "The previous daemon ended before this job completed. The job was not resumed; refresh the cache and re-run if needed."
    assert memory["progress"]["nodes_updated"] == 3 and memory["claim_id"] == "old-claim"
    assert "cancel" not in memory["status"] and gov.carto_cancel_requested(jobs / "interrupted.json")
    with pytest.raises(TypeError):
        memory["progress"]["nodes_updated"] = 4
    persisted = json.loads((jobs / "interrupted.json").read_text())
    assert persisted["status"] == ("running" if failure else "failed")
    assert json.loads((jobs / "terminal.json").read_text()) == terminal
    assert json.loads((jobs / "legacy-adopted.json").read_text()) == legacy
    assert len(warnings) == (2 if failure else 1) and all("WARNING" in message for message in warnings)
    assert any("broken.json" in message and "unknown" in message for message in warnings)
    if failure:
        assert any("interrupted" in message and str(jobs / "interrupted.json") in message for message in warnings)
    # Status and cancel honor startup memory even when disk remains nonterminal;
    # remove unrelated legacy records before poisoning their classifier too.
    (jobs / "legacy-adopted.json").unlink()
    (jobs / "terminal.json").unlink()
    result = await server._system_job_status_impl(job_id="interrupted")
    assert result["status"] == "failed" and result["error_kind"] == "daemon_restarted" and result["heartbeat"] is None
    monkeypatch.setattr(server, "cancel_carto_job", forbidden)
    cancel = await server._system_job_cancel_impl("interrupted")
    assert cancel["outcome"] == "already_terminal" and cancel["job_id"] == "interrupted"
    assert not server._carto_inprocess_tasks


@pytest.mark.asyncio
async def test_startup_directory_read_failure_warns_and_lifespan_orders_mark_before_jobs(scrubbed_runtime, monkeypatch):
    import ast
    from pathlib import Path
    from types import MappingProxyType
    from workflowy_mcp import server
    warnings = []
    broken = scrubbed_runtime / "not-a-directory"
    broken.write_text("fixture")
    monkeypatch.setattr(server, "_get_carto_jobs_base_dir", lambda: str(broken))
    monkeypatch.setattr(server, "_carto_startup_failed_jobs", MappingProxyType({}))
    monkeypatch.setattr(server, "log_event", lambda text, category: warnings.append(text))
    await server._mark_abandoned_carto_tasks_at_startup()
    assert not server._carto_startup_failed_jobs and len(warnings) == 1
    assert "WARNING" in warnings[0] and "unknown" in warnings[0] and str(broken) in warnings[0]
    tree = ast.parse(Path(server.__file__).read_text())
    lifespan = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "lifespan")
    sweep = [node.lineno for node in ast.walk(lifespan) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_sweep_carto_governance"]
    mark = [node.lineno for node in ast.walk(lifespan) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_mark_abandoned_carto_tasks_at_startup"]
    controller = [node.lineno for node in ast.walk(lifespan) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "DaemonLifecycle"]
    assert len(mark) == 1 and sweep[0] < mark[0] < controller[0], "startup can schedule jobs before W12 marking"


@pytest.mark.asyncio
@pytest.mark.parametrize("disk", ["missing", "malformed", "terminal", "forged-id"])
async def test_status_and_cancel_use_live_task_overlay_even_when_json_cannot_prove_it(claimed_task_environment, monkeypatch, disk):
    import json
    import os
    import threading
    from workflowy_mcp import server, carto_job_governance as gov
    from workflowy_mcp.coherence.operation_cache import current_operation_cache
    from workflowy_mcp.mutation_locks import MUTATION_LOCK_STATE
    from n05_region_harness import node_uuid
    env, loop_thread = claimed_task_environment, threading.get_ident()
    entered, release = asyncio.Event(), asyncio.Event()
    async def work(**kwargs):
        entered.set()
        await release.wait()
        return {"success": True}
    monkeypatch.setattr(env.client, "refresh_file_node_beacons", work, raising=False)
    ack = await server._start_carto_refresh_job(node_uuid("file"), "file")
    assert ack.get("success") is True, repr(ack)
    task, control = server._carto_inprocess_tasks[ack["job_id"]], server._carto_job_controls[ack["job_id"]]
    await asyncio.wait_for(entered.wait(), 10)
    from pathlib import Path
    path = Path(control.presentation["path"])
    control.progress["nodes_updated"] = 3
    before = server._carto_live_job_projection()
    control.progress["nodes_updated"] = 7
    assert before[ack["job_id"]]["progress"]["nodes_updated"] == 3
    if disk == "missing":
        path.unlink()
    elif disk == "malformed":
        path.write_text("invalid JSON")
    else:
        path.write_text(json.dumps({"id": "spoof" if disk == "forged-id" else ack["job_id"],
                                   "type": "CARTO_REFRESH", "status": "completed", "pid": -1,
                                   "detached": True, "cache_refresh_required": False}))
    scans, replies = [], []
    original_scan, original_cancel = server._scan_carto_job_inventory_locked, gov.cancel_carto_job
    def scan(*args, **kwargs):
        assert threading.get_ident() != loop_thread, "job inventory scanned on loop"
        assert current_operation_cache(required=False) is None and runtime.current_carto_job_context() is None
        assert MUTATION_LOCK_STATE.get() is None
        scans.append(kwargs["live_projection"])
        with pytest.raises(TypeError):
            kwargs["live_projection"]["forged"] = {}
        return original_scan(*args, **kwargs)
    def forbidden(*args, **kwargs):
        raise AssertionError("daemon task status/cancel used PID heartbeat or healer authority")
    monkeypatch.setattr(server, "_scan_carto_job_inventory_locked", scan)
    monkeypatch.setattr(server, "inspect_carto_job_liveness", forbidden)
    monkeypatch.setattr(server, "_read_carto_heartbeat_diagnostic", forbidden)
    monkeypatch.setattr(gov, "_claim_candidates_for_job", forbidden)
    async def cancel(*args, **kwargs):
        assert kwargs["task_done"]() is False and kwargs["task_job"]["id"] == ack["job_id"]
        return await original_cancel(*args, **kwargs, cooperative_timeout_seconds=0, identity_reader=forbidden)
    monkeypatch.setattr(server, "cancel_carto_job", cancel)
    class Socket:
        async def send(self, text):
            assert threading.get_ident() == loop_thread
            replies.append(json.loads(text))
    try:
        status = await server._system_job_status_impl(job_id=ack["job_id"])
        assert status["success"] and status["status"] == "running" and status["pid"] == os.getpid()
        assert status["heartbeat"] is None and status["detached"] is False and status["progress"]["nodes_updated"] == 7
        await server._handle_carto_list_jobs(Socket())
        assert [row["job_id"] for row in replies[0]["jobs"]] == [ack["job_id"]]
        result = await server._system_job_cancel_impl(ack["job_id"])
        assert result["outcome"] == "kill_refused_in_process_job" and result["status"] == "cancelling"
        assert control.user_requested and not task.done() and gov.carto_cancel_requested(path)
        assert json.loads(path.read_text())["progress"]["nodes_updated"] == 7
        assert len(scans) == 2
    finally:
        release.set()
        await task
    assert control.user_observed and not server._carto_inprocess_tasks


@pytest.mark.asyncio
async def test_unregistered_daemon_task_cancel_never_reaches_pid_escalation(scrubbed_runtime, monkeypatch):
    import json
    from types import MappingProxyType
    from workflowy_mcp import server
    (scrubbed_runtime / "stale.json").write_text(json.dumps({"id": "stale", "type": "CARTO_REFRESH",
        "execution_model": "daemon_task", "status": "running", "pid": 123456}))
    monkeypatch.setattr(server, "_carto_inprocess_tasks", {})
    monkeypatch.setattr(server, "_carto_startup_failed_jobs", MappingProxyType({}))
    monkeypatch.setattr(server, "_get_carto_jobs_base_dir", lambda: str(scrubbed_runtime))
    def forbidden(*args, **kwargs):
        raise AssertionError("unregistered daemon_task reached legacy process controller")
    monkeypatch.setattr(server, "cancel_carto_job", forbidden)
    result = await server._system_job_cancel_impl("stale")
    assert result["outcome"] == "already_terminal" and result["job_id"] == "stale"
