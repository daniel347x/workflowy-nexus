"""N07 control/offload safe points; scheduler/drain D01–D09 follow with wiring."""

from __future__ import annotations

import asyncio

import pytest

from n07_job_harness import ThreadGate, job_context, scrubbed_runtime, task_core_environment, claimed_task_environment, real_job_environment, launch_real_job, real_note_edit, wait_job_gate, reject_raw_job_cancel
from workflowy_mcp import carto_job_runtime as runtime


_D01_POINTS = (
    "before-freshness", "after-freshness", "preparation", "after-preparation", "body-complete",
    "parse", "planning", *(f"reconcile-{phase}" for phase in range(6)),
    "folder-between", "bulk-between", "phase-2-resolve-path", "phase-5-re-export",
    "phase-6-write-markdown", "phase-7-reapply-beacons", "phase-7.5-deduplicate",
    "phase8-refresh", "send", "publication",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("point", _D01_POINTS)
async def test_user_cancel_at_safe_points_never_interrupts_send(real_job_environment, monkeypatch, point):
    """D01: real jobs, named phase/decision heads and an actual HTTP/COW await.

    Inject the actual registered request delivery (with its real sentinel
    prerequisite) at each point. D02/D07 separately exercise the public cancel
    call. Nothing replaces parser/planner/reconcile/CRUD work with a sleep.
    """
    import json
    from workflowy_mcp import carto_job_governance as gov, markdown_generate_pipeline as pipeline
    from workflowy_mcp.client import api_client_nexus as nexus, workflowy_move_reconcile as driver
    from workflowy_mcp.mutation_locks import registry_held_regions
    env = real_job_environment
    entered, release = asyncio.Event(), asyncio.Event()
    requests, checkpoints = [], []
    checkpoint = runtime.CartoJobControl.checkpoint
    original_cpu = runtime.run_carto_cpu
    def request():
        if requests:
            return
        context = runtime.current_carto_job_context()
        job_id = context.job_control.presentation["id"]
        gov.create_cancellation_sentinel(job_id, "D01-fixture-delivery", env.jobs)
        env.trace("user-request", point)
        requests.append(job_id)
        context.job_control.request_user_cancel()
        entered.set()
    def observed_checkpoint(control, phase, **kwargs):
        checkpoints.append(phase)
        selected = phase == point
        if point == "folder-between":
            selected = phase == "folder:file-head" and checkpoints.count(phase) == 2
        if point == "bulk-between":
            # Bulk also checks once during preflight, before its first group.
            selected = phase == "bulk-file-group" and checkpoints.count(phase) == 3
        if selected and not control.finalizing:
            request()
        return checkpoint(control, phase, **kwargs)
    monkeypatch.setattr(runtime.CartoJobControl, "checkpoint", observed_checkpoint)
    async def observed_cpu(phase, function, *args, **kwargs):
        if (point == "parse" and phase == "file:source") or (point == "planning" and phase == "file:plan"):
            request()
        value = await original_cpu(phase, function, *args, **kwargs)
        if phase == "reconcile:advance" and point.startswith("reconcile-") and not requests:
            marker = f"[PHASE {point.rsplit('-', 1)[1]}]"
            if any(kind == "log" and marker in str(text) for kind, text, _ in value.diagnostics):
                request()
        return value
    for module in (env.server, nexus, pipeline, driver):
        monkeypatch.setattr(module, "run_carto_cpu", observed_cpu)
    async def send_gate(http_request):
        if point == "send" and not requests:
            request()
            await release.wait()
    env.send_gate = send_gate
    if point == "publication":
        env.patch_gate = lambda *args: request()
    family = ("folder" if point == "folder-between" else "bulk-groups" if point == "bulk-between" else
              "markdown" if point.startswith("phase") else
              "ast" if point in {"before-freshness", "after-freshness", "preparation", "after-preparation"} else "file")
    with reject_raw_job_cancel(env):
        ack = await launch_real_job(env, family)
        assert ack["success"], ack
        job_id, task = ack["job_id"], env.tasks[ack["job_id"]]
        control = env.controls[job_id]
        try:
            await wait_job_gate(env, entered, job_id=job_id)
            if point == "send":
                assert control.user_requested and not control.user_observed and not task.done()
                assert not [event for event in env.events if event["job"] == job_id and event["kind"] in {"cache-after", "finalizer-enter"}]
                await real_note_edit(env, "outside", "edit completed before cancelled send released")
                assert not task.done()
        finally:
            release.set()
            await task
    assert requests == [job_id], f"required safe point was not reached: {point}"
    assert control.user_observed and control.terminal_result["status"] == "cancelled", json.dumps(control.terminal_result, default=str)
    assert json.loads(next(env.jobs.glob("*.json")).read_text())["status"] == "cancelled"
    assert control.cpu_future is None and not registry_held_regions().regions
    assert not env.probe.violations
    events = [event for event in env.events if event["job"] == job_id]
    stop = next(index for index, event in enumerate(events) if event["kind"] == "user-request")
    assert not any(event["kind"] == "send" for event in events[stop + 1:]), "a send followed observed stop delivery"
    assert len([event for event in events if event["kind"] == "finalizer-enter"]) == 1
    if point == "before-freshness":
        assert not any(event["kind"] == "freshness" for event in events), "B0 ran after its safe stop point"
    if point in {"send", "publication"}:
        assert any(event["kind"] == "cache-after" for event in events)
        assert "LINE COUNT:" in env.client._cache_view_publisher.capture().nodes_by_id[env.ids["file"]]["note"]
    if point in {"folder-between", "bulk-between"}:
        assert control.terminal_result["result_summary"]["files_refreshed"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["file", "folder", "bulk-groups", "markdown", "phase8"])
@pytest.mark.parametrize("abandon", [False, True])
async def test_restart_stops_each_job_kind_at_registered_boundary(real_job_environment, monkeypatch, family, abandon):
    """D03: real N06 registration, complete real work, no user sentinel/probe."""
    import json
    import threading
    from workflowy_mcp import markdown_generate_pipeline as pipeline
    env = real_job_environment
    entered, release = asyncio.Event(), asyncio.Event()
    disk_release = threading.Event()
    loop = asyncio.get_running_loop()
    if family == "markdown":
        original = pipeline._write_generated_markdown
        def write(path, text=None, **kwargs):
            if kwargs.get("operation", "write") == "write":
                loop.call_soon_threadsafe(entered.set)
                assert disk_release.wait(10), "fixture did not release Markdown phase6"
            return original(path, text, **kwargs)
        monkeypatch.setattr(pipeline, "_write_generated_markdown", write)
    else:
        async def send_gate(request):
            if not entered.is_set():
                entered.set()
                await release.wait()
        env.send_gate = send_gate
    with reject_raw_job_cancel(env):
        ack = await launch_real_job(env, "markdown" if family == "phase8" else family)
        assert ack["success"], ack
        job_id, task = ack["job_id"], env.tasks[ack["job_id"]]
        control = env.controls[job_id]
        stop, registered = env.controller._job_stops[job_id]
        assert registered is task
        try:
            await wait_job_gate(env, entered, job_id=job_id)
            stop("D03-restart")
            assert control.restart_state["restart_id"] == "D03-restart" and not control.restart_state["observed"]
            assert control.user_cancel_requested() is False and not control.user_requested
            assert not list(env.jobs.glob(".cancel_requests/*.cancel")), "restart created a user sentinel"
            if abandon:
                stop(None)
                assert control.restart_state["restart_id"] is None
        finally:
            release.set()
            disk_release.set()
            await task
    terminal = control.terminal_result
    expected = {"completed", "completed_with_warnings"} if abandon else {"cancelled"}
    assert terminal["status"] in expected, json.dumps(terminal, default=str)
    assert control.restart_state["observed"] is (not abandon)
    assert not control.user_requested and not control.user_observed and control.cpu_future is None
    assert not list(env.jobs.glob(".cancel_requests/*.cancel")) and not env.probe.violations
    if family == "markdown":
        assert not env.probe.sends if not abandon else bool(env.probe.sends)
    else:
        assert env.probe.sends and any(event["kind"] == "cache-after" for event in env.events)
    if family in {"folder", "bulk-groups"}:
        assert terminal["result_summary"]["files_refreshed"] == (1 if not abandon else (2 if family == "bulk-groups" else 4))
    events = [event for event in env.events if event["job"] == job_id]
    assert events[-1]["kind"] == "grant-before-release" and events[-2]["kind"] == "finalizer-exit"
    assert all(event["held"] for event in events if event["kind"].startswith("finalizer"))
    if not abandon:
        assert terminal["result_summary"]["message"] == "Stopped at a safe job boundary for daemon restart; completed work is retained. Re-run the job if needed."
        stop(None)
        assert control.restart_state["observed"] and task.done(), "abandonment resumed an observed stop"


@pytest.mark.asyncio
async def test_cancel_during_cpu_joins_before_releasing_grant(real_job_environment, monkeypatch):
    """D02: stop the real parser future, not a simulated job body."""
    import threading
    from workflowy_mcp.client import api_client_nexus as nexus
    from workflowy_mcp.mutation_locks import registry_held_regions
    env = real_job_environment
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    original = nexus._prepare_carto_source_file
    def gated_source(path, *args, **kwargs):
        if str(path).endswith("/source.py"):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10), "fixture did not release real parser"
        return original(path, *args, **kwargs)
    monkeypatch.setattr(nexus, "_prepare_carto_source_file", gated_source)
    cancel = None
    with reject_raw_job_cancel(env):
        ack = await launch_real_job(env, "file")
        assert ack["success"], ack
        job_id, task = ack["job_id"], env.tasks[ack["job_id"]]
        control = env.controls[job_id]
        try:
            await wait_job_gate(env, entered, job_id=job_id)
            future = control.cpu_future
            assert future is not None and not future.done()
            cancel = asyncio.create_task(env.server._system_job_cancel_impl(job_id))
            for _ in range(1000):
                if control.user_requested:
                    break
                await asyncio.sleep(0.001)
            assert control.user_requested and not task.done() and control.cpu_future is future
            assert env.ids["file"] in {region.key for region in registry_held_regions().regions}
            assert not any(event["kind"] == "finalizer-enter" for event in env.events)
            await real_note_edit(env, "outside", "CPU remains outstanding")
            peer = await launch_real_job(env, "peer")
            assert peer["success"], peer
            await env.tasks[peer["job_id"]]
            assert not task.done() and control.cpu_future is future
        finally:
            release.set()
            await task
            if cancel:
                result = await cancel
        assert result["outcome"] == "cooperative" and task.done()
        assert control.terminal_result["status"] == "cancelled" and control.cpu_future is None
    assert not env.probe.violations
    assert not registry_held_regions().regions
    assert env.probe.nodes[env.ids["outside"]]["note"] == "CPU remains outstanding"


@pytest.mark.asyncio
@pytest.mark.parametrize("distortion", ["terminal-json", "missing-claim", "past-window"])
async def test_cancel_ack_uses_task_completion_not_status_or_pid(real_job_environment, monkeypatch, distortion):
    """D07: public cancellation while an actual governed HTTP await is live."""
    import json
    from workflowy_mcp import carto_job_governance as gov
    env = real_job_environment
    entered, release = asyncio.Event(), asyncio.Event()
    async def gated_send(request):
        if not entered.is_set():
            entered.set()
            await release.wait()
    env.send_gate = gated_send
    def forbidden(*args, **kwargs):
        raise AssertionError("daemon task cancellation reached process authority")
    with reject_raw_job_cancel(env):
        ack = await launch_real_job(env, "file")
        assert ack["success"], ack
        job_id, task = ack["job_id"], env.tasks[ack["job_id"]]
        control = env.controls[job_id]
        try:
            await wait_job_gate(env, entered, job_id=job_id)
            path = next(env.jobs.glob("*.json"))
            if distortion == "terminal-json":
                row = json.loads(path.read_text())
                row["status"] = "completed"
                path.write_text(json.dumps(row))
            elif distortion == "missing-claim":
                for claim in gov.governance_paths(env.jobs).claims_dir.glob("*.json"):
                    claim.unlink()
            with monkeypatch.context() as traps:
                traps.setattr("psutil.Process", forbidden)
                traps.setattr("os.kill", forbidden)
                pending = await env.server._system_job_cancel_impl(job_id)
                assert pending["outcome"] == "kill_refused_in_process_job", pending
                assert pending["status"] == "cancelling" and pending["cancellation_requested"] is True
                assert pending["message"] == "Cancellation requested; the daemon task will stop at its next safe point. No process was killed. Poll system.job.status."
                assert control.user_requested and not control.user_observed and not task.done()
                assert not any(event["kind"] in {"cache-after", "finalizer-enter"} for event in env.events)
                repeated = asyncio.create_task(env.server._system_job_cancel_impl(job_id))
                release.set()
                await task
                cooperative = await repeated
                assert cooperative["outcome"] in {"cooperative", "already_terminal"} and task.done()
        finally:
            release.set()
            await task
    assert control.terminal_result["status"] == "cancelled", json.dumps(control.terminal_result, default=str)
    events = [event["kind"] for event in env.events if event["job"] == job_id]
    assert events.index("response") < events.index("cache-after") < events.index("finalizer-enter")
    assert events.count("send") == 1 and not env.probe.violations


@pytest.mark.asyncio
async def test_repeated_cancel_does_not_race_terminal_artifact_replace(real_job_environment, monkeypatch):
    """Deterministically order two real writes at their shared atomic temp path.

    No failure is injected: the terminal writer has completed its JSON temp;
    a repeated public cancel completes its ordinary status write; then the
    first writer proceeds to its original replace. Both use the actual writer.
    """
    import json
    import threading
    from workflowy_mcp import carto_job_governance as gov, config
    env = real_job_environment
    send_entered, send_release = asyncio.Event(), asyncio.Event()
    terminal_entered, repeat_entered, repeat_written = asyncio.Event(), asyncio.Event(), asyncio.Event()
    terminal_release = threading.Event()
    loop = asyncio.get_running_loop()
    local = threading.local()
    original_replace = config.os.replace
    original_writer = env.server.merge_write_carto_job_status
    original_request = gov._write_task_cancellation_request
    requests, replacements = [], []

    async def held_send(request):
        if not send_entered.is_set():
            send_entered.set()
            await send_release.wait()
    env.send_gate = held_send
    def terminal_writer(path, payload):
        local.terminal = payload.get("status") == "cancelled"
        try:
            return original_writer(path, payload)
        finally:
            local.terminal = False
    def replace(source, destination):
        if getattr(local, "terminal", False) and not terminal_entered.is_set():
            replacements.append((str(source), str(destination), "terminal"))
            loop.call_soon_threadsafe(terminal_entered.set)
            assert terminal_release.wait(10), "fixture did not release terminal replace"
        elif getattr(local, "repeated", False) and str(destination).endswith(".json"):
            replacements.append((str(source), str(destination), "request"))
        return original_replace(source, destination)
    def cancellation_request(*args, **kwargs):
        requests.append(True)
        local.repeated = len(requests) == 2
        if local.repeated:
            loop.call_soon_threadsafe(repeat_entered.set)
        try:
            value = original_request(*args, **kwargs)
        finally:
            local.repeated = False
        if len(requests) == 2:
            loop.call_soon_threadsafe(repeat_written.set)
        return value
    monkeypatch.setattr(env.server, "merge_write_carto_job_status", terminal_writer)
    monkeypatch.setattr(config.os, "replace", replace)
    monkeypatch.setattr(gov, "_write_task_cancellation_request", cancellation_request)
    first = repeated = None
    with reject_raw_job_cancel(env):
        ack = await launch_real_job(env, "file")
        assert ack["success"], ack
        job_id, task = ack["job_id"], env.tasks[ack["job_id"]]
        control = env.controls[job_id]
        try:
            await wait_job_gate(env, send_entered, job_id=job_id)
            first = asyncio.create_task(env.server._system_job_cancel_impl(job_id))
            for _ in range(1000):
                if control.user_requested:
                    break
                await asyncio.sleep(0.001)
            assert control.user_requested
            send_release.set()
            await wait_job_gate(env, terminal_entered, job_id=job_id)
            repeated = asyncio.create_task(env.server._system_job_cancel_impl(job_id))
            await wait_job_gate(env, repeat_entered, job_id=job_id)
            assert not repeat_written.is_set(), "second write passed the held writer transaction"
        finally:
            send_release.set()
            terminal_release.set()
            await task
            for request in (first, repeated):
                if request is not None:
                    result = await request
                    assert result["outcome"] == "cooperative", result
    assert len(requests) == 2
    assert repeat_written.is_set() and len({source for source, _, _ in replacements}) == 2, replacements
    assert control.terminal_result["status"] == "cancelled", json.dumps({
        "terminal": control.terminal_result, "replacements": replacements}, default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["cancel-first", "terminal-first"])
async def test_terminal_status_survives_both_cancel_replace_orders(real_job_environment, monkeypatch, order):
    """28QK3G: second writer blocks BEFORE its merge read, in both orders.

    Obtain a real task's terminal payload, then order the ONE actual writer's
    two transactions over its pre-terminal fixture row. No live job remains to
    heal a stale overwrite after either pair. Only explicit paths/value data
    enter these workers; no error/return/status is injected into the writer.
    """
    import json
    import threading
    from workflowy_mcp import carto_job_governance as gov, config
    env = real_job_environment
    loop, local = asyncio.get_running_loop(), threading.local()
    send_entered, send_release = asyncio.Event(), asyncio.Event()
    async def held_send(request):
        if not send_entered.is_set():
            send_entered.set()
            await send_release.wait()
    env.send_gate = held_send
    cancellation = None
    with reject_raw_job_cancel(env):
        ack = await launch_real_job(env, "file")
        assert ack["success"], ack
        job_id, task = ack["job_id"], env.tasks[ack["job_id"]]
        control = env.controls[job_id]
        try:
            await wait_job_gate(env, send_entered, job_id=job_id)
            cancellation = asyncio.create_task(env.server._system_job_cancel_impl(job_id))
            for _ in range(1000):
                if control.user_requested:
                    break
                await asyncio.sleep(0.001)
            assert control.user_requested
        finally:
            send_release.set()
            await task
            if cancellation is not None:
                assert (await cancellation)["outcome"] == "cooperative"
    assert control.terminal_result["status"] == "cancelled", control.terminal_result
    path = next(env.jobs.glob("*.json"))
    terminal = json.loads(json.dumps(control.terminal_result))
    request = {**terminal, "status": "cancelling"}
    path.write_text(json.dumps(request))  # The row BOTH orders start from.
    original_open, original_replace = config.Path.open, config.os.replace
    entered = {label: asyncio.Event() for label in ("terminal", "request")}
    released = {label: threading.Event() for label in entered}
    second_started, second_read = asyncio.Event(), threading.Event()
    first_label, second_label = (("terminal", "request") if order == "terminal-first" else ("request", "terminal"))
    trace = []
    def opened(target, mode="r", *args, **kwargs):
        label = getattr(local, "label", None)
        if target == path and mode == "r" and label is not None:
            trace.append({"writer": label, "event": "read"})
            if label == second_label:
                second_read.set()
        return original_open(target, mode, *args, **kwargs)
    def replace(source, destination):
        label = getattr(local, "label", None)
        if label is None or destination != path:
            return original_replace(source, destination)
        trace.append({"writer": label, "event": "temp-ready", "source": str(source), "destination": str(destination)})
        loop.call_soon_threadsafe(entered[label].set)
        assert released[label].wait(10), f"fixture did not release {label} replace"
        value = original_replace(source, destination)
        trace.append({"writer": label, "event": "replaced"})
        return value
    def write(label, payload):
        local.label = label
        if label == second_label:
            loop.call_soon_threadsafe(second_started.set)
        try:
            return config.merge_write_carto_job_status(path, payload)
        finally:
            local.label = None
    monkeypatch.setattr(config.Path, "open", opened)
    monkeypatch.setattr(config.os, "replace", replace)
    payloads = {"terminal": terminal, "request": request}
    first = asyncio.create_task(runtime.run_carto_cpu("fixture-first-status", write, first_label, payloads[first_label]))
    second = None
    try:
        await asyncio.wait_for(entered[first_label].wait(), 10)
        second = asyncio.create_task(runtime.run_carto_cpu("fixture-second-status", write, second_label, payloads[second_label]))
        await asyncio.wait_for(second_started.wait(), 10)
        await asyncio.sleep(0.050)  # Test-only contention observation, never a product bound.
        blocked_before_read = not second_read.is_set()
        released[first_label].set()
        assert await first is True
        await asyncio.wait_for(entered[second_label].wait(), 10)
        released[second_label].set()
        assert await second is True
    finally:
        for gate in released.values():
            gate.set()
        await asyncio.gather(*(future for future in (first, second) if future is not None))
    persisted = json.loads(path.read_text())
    assert control.terminal_result["status"] == persisted["status"] == "cancelled", json.dumps({
        "order": order, "actual_terminal": control.terminal_result,
        "disk": persisted, "trace": trace}, default=str)
    assert blocked_before_read, f"second writer read before the first transaction released: {trace}"
    ready = [event for event in trace if event["event"] == "temp-ready" and not event["source"].endswith(".cancel-corrective.tmp")]
    assert len({event["source"] for event in ready}) == 2 and len({event["destination"] for event in ready}) == 1, trace


def test_status_temp_paths_are_unique_for_each_guarded_invocation(scrubbed_runtime, monkeypatch):
    """JFIE0S: check BOTH ordinary and corrective identities, even serialized."""
    import json
    from pathlib import Path
    from workflowy_mcp import config, carto_job_governance as gov
    path = scrubbed_runtime / "status-fixture.json"
    gov.create_cancellation_sentinel("status-fixture", "fixture", scrubbed_runtime)
    original_replace, paths = config.os.replace, []
    def replace(source, destination):
        if destination == path:
            paths.append(Path(source))
        return original_replace(source, destination)
    monkeypatch.setattr(config.os, "replace", replace)
    for count in (1, 2):
        assert config.merge_write_carto_job_status(path, {
            "id": "status-fixture", "status": "running", "progress": {"nodes_updated": count},
        }) is True
        assert json.loads(path.read_text())["status"] == "cancelling"
    assert len(paths) == len(set(paths)) == 4, paths
    assert sum(item.name.endswith(".cancel-corrective.tmp") for item in paths) == 2
    assert all(item.parent == path.parent and item.name.endswith(".tmp") for item in paths)
    assert not list(scrubbed_runtime.glob("*.tmp"))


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
@pytest.mark.parametrize("first_write_failure", [False, True])
async def test_startup_marks_abandoned_tasks_failed_without_resuming(scrubbed_runtime, monkeypatch, first_write_failure):
    """D08: include a failed first mark, then a distinct startup-memory table."""
    import json
    from types import MappingProxyType
    from workflowy_mcp import server
    original_writer = server.merge_write_carto_job_status
    await test_startup_marks_prior_daemon_tasks_without_resuming_or_blocking_serving(
        scrubbed_runtime, monkeypatch, "false" if first_write_failure else None)
    path = scrubbed_runtime / "interrupted.json"
    before = json.loads(path.read_text())
    assert before["status"] == ("running" if first_write_failure else "failed")
    old_memory = server._carto_startup_failed_jobs
    monkeypatch.setattr(server, "_carto_startup_failed_jobs", MappingProxyType({}))
    monkeypatch.setattr(server, "merge_write_carto_job_status", original_writer)
    await server._mark_abandoned_carto_tasks_at_startup()
    persisted = json.loads(path.read_text())
    assert persisted["status"] == "failed" and persisted["error_kind"] == "daemon_restarted"
    assert persisted["progress"] == before["progress"] and persisted["claim_id"] == before["claim_id"]
    assert server._carto_startup_failed_jobs is not old_memory
    if first_write_failure:
        assert server._carto_startup_failed_jobs["interrupted"]["error_kind"] == "daemon_restarted"
    else:
        assert persisted == before and not server._carto_startup_failed_jobs, "second start overwrote terminal history"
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
@pytest.mark.parametrize("disk", ["missing", "malformed", "terminal", "forged-id", "malformed-progress"])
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
    assert server._carto_live_job_projection()[ack["job_id"]]["status"] == "preparing"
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
                                   "detached": True, "cache_refresh_required": False,
                                   "progress": "invalid" if disk == "malformed-progress" else {}}))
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


from test_n07_carto_final_refresh import final_environment


@pytest.mark.asyncio
async def test_final_refresh_handoff_remains_accounted_during_drain(final_environment, monkeypatch):
    from n05_region_harness import node_uuid
    from workflowy_mcp import daemon_lifecycle as lifecycle
    from workflowy_mcp.daemon_identity import InstalledIdentity
    from workflowy_mcp.mutation_locks import held_mutation_lock_regions
    from test_n07_carto_final_refresh import receipt, settle
    env, srv, exits, fetches = final_environment, final_environment.server, [], []
    ctl = lifecycle.DaemonLifecycle(
        identity=InstalledIdentity("1.0.1", "a" * 40, 10, "git", "linux", "test-host", "a" * 32),
        exit_callback=lambda: exits.append("exit"))
    ctl.start()  # Local controller only: no daemon, transport or server starts.
    monkeypatch.setattr(lifecycle, "active_lifecycle", lambda: ctl)
    ctl.register_drain_probe("node_locks", srv._node_locks_drain_busy)
    ctl.register_drain_probe("daemon_tasks", lambda: any(srv._daemon_drain_snapshot().values()))
    entered, finish_work, second, publish = (asyncio.Event() for _ in range(4))
    async def work(**kwargs):
        assert held_mutation_lock_regions()
        entered.set()
        await finish_work.wait()
        return {"success": True, "nodes_updated": 1}
    async def refresh(**kwargs):
        assert not held_mutation_lock_regions(), "delivery borrowed the job's graph grant"
        fetches.append(kwargs)
        if len(fetches) == 1:
            return {"success": False, "error": "fixture first terminal fetch failed"}
        second.set()
        await publish.wait()
        return {"success": True, "final_publication_receipt": receipt()}
    monkeypatch.setattr(env.client, "refresh_file_node_beacons", work, raising=False)
    monkeypatch.setattr(env.client, "refresh_nodes_export_cache", refresh, raising=False)
    monkeypatch.setattr(srv, "_ensure_carto_final_delivery", env.live_final_delivery)
    ack = await srv._start_carto_refresh_job(node_uuid("file"), "file")
    assert ack["success"], ack
    task = srv._carto_inprocess_tasks[ack["job_id"]]
    await entered.wait()
    record = srv._carto_final_obligations[ack["job_id"]]
    busy_samples, actual_busy = [], ctl._busy
    def busy(attempt=None):
        result = actual_busy(attempt)
        finished = record.state == "published" and task.done() and not srv._daemon_drain_snapshot()["carto_final_delivery"]
        busy_samples.append((result, finished))
        assert result or finished, "zero-count drain gap before terminal delivery finished"
        return result
    monkeypatch.setattr(ctl, "_busy", busy)
    status, attempt = ctl.request_restart({"protocol": 1, "expected_instance_id": ctl.identity.instance_id,
        "target_identity": {"package_version": "1.0.1", "commit": "b" * 40, "commit_time": 20},
        "requester": {"platform": "linux", "hostname": "TEST-HOST", "is_wsl": False}, "drain_timeout_s": 3600})
    assert status == 202 and attempt["accepted"]
    async def watcher_tick():
        class TickFinished(Exception):
            pass
        async def one_sleep(seconds):
            assert seconds == 1.0
            raise TickFinished
        with monkeypatch.context() as patch:
            patch.setattr(srv.asyncio, "sleep", one_sleep)
            with pytest.raises(TickFinished):
                await srv._carto_jobs_watcher_loop()
    try:
        finish_work.set()
        await task
        await settle(lambda: record.state == "pending" and len(fetches) == 1)
        delivery = srv._carto_final_delivery_task
        assert delivery is not None and delivery in ctl._background and not exits
        assert ctl.phase == "draining" and not srv._node_locks_drain_busy()
        assert srv._daemon_drain_snapshot()["carto_final_delivery"]
        await watcher_tick()  # Real existing tick in drain; no sweep or GC.
        await asyncio.wait_for(second.wait(), 10)
        assert not exits and ctl._busy() and record.state == "reserved"
        publish.set()
        await settle(lambda: record.state == "published")
        assert not exits, "drain forgot the still-registered delivery task"
        await watcher_tick()
        await delivery
        await asyncio.wait_for(ctl.wait_restart(attempt["restart_id"]), 10)
        assert exits == ["exit"] and ctl.phase == "exiting"
        assert len(fetches) == 2 and all(call == {"refresh_kind": "system", "require_new_fetch": True} for call in fetches)
        assert busy_samples and all(result or done for result, done in busy_samples)
    finally:
        monkeypatch.setattr(ctl, "_busy", actual_busy)
        finish_work.set()
        publish.set()
        await task
        coordinator = srv._nodes_export_refresh_task
        if coordinator is not None:
            await asyncio.gather(coordinator, return_exceptions=True)
        if record.state != "published":
            # Fixture cleanup after a planted fault, not a production transition.
            record.state = "irrelevant"
            srv._carto_final_live_attempts.clear()
        srv._carto_final_retry_event.set()
        delivery = srv._carto_final_delivery_task
        if delivery is not None:
            await delivery
