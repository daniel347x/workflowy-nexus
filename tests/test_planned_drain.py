"""D2: operator admission cut, durable marker, successor refresh and real SSE exit.

All process fixtures have fake credentials, isolated runtime roots and ephemeral
ports. Timeouts below are test hang guards, never product work/exit deadlines.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from pathlib import Path

import httpx
import pytest
from fastmcp import Client, FastMCP

from n06_harness import Scenario, SETUP_WAIT, cleanup, collect, touch, wait_for_file
from test_n06_daemon_restart import fixture_identity, restart_body
from workflowy_mcp import daemon_lifecycle as lifecycle


def drain_body(ctl, **extra):
    return {"protocol": 1, "expected_instance_id": ctl.identity.instance_id, **extra}


@pytest.fixture(autouse=True)
def private_runtime(monkeypatch):
    scenario = Scenario.create()
    scenario.install_environment(monkeypatch)
    lifecycle.set_active_lifecycle(None)
    # Test-only neutralizations produce receipts proving each new witness is
    # sensitive to its rule, without editing/stashing production source.
    mutation = os.environ.get("D2_TEST_MUTATION")
    if mutation == "omit-drained-record":
        from workflowy_mcp.coherence import durable_io
        monkeypatch.setattr(durable_io, "atomic_write_json_durable", lambda path, payload: Path(path))
    elif mutation == "skip-startup-refresh":
        async def skip(self, refresh):
            self.drained_record_path.unlink(missing_ok=True)
            self.start()
        monkeypatch.setattr(lifecycle.DaemonLifecycle, "start_after_drain", skip)
    yield scenario
    lifecycle.set_active_lifecycle(None)


@pytest.mark.parametrize("first", ["operator", "shim"])
def test_operator_and_shim_join_one_synchronous_cut_and_deadline(first):
    async def run():
        ctl = lifecycle.DaemonLifecycle(identity=fixture_identity(), exit_callback=lambda: None)
        ctl.start()
        held = ctl.admit_work("queued-before-cut")
        status, reply = (ctl.request_drain(drain_body(ctl)) if first == "operator"
                         else ctl.request_restart(restart_body(ctl)))
        assert status == 202 and reply["accepted"] and reply["phase"] == "draining"
        assert reply["pid"] == os.getpid() and reply["retry_after"] == 30
        deadline = ctl._attempt.deadline
        with pytest.raises(lifecycle.RestartingError):
            ctl.admit_work("after-cut")
        # Even an equal/older shim joins an operator drain; no version gate can
        # cause a second attempt, reset its deadline or pretend no restart.
        for body in (restart_body(ctl), restart_body(ctl, source_time=1)):
            code, joined = ctl.request_restart(body)
            assert code == 202 and not joined["accepted"] and joined["restart_id"] == reply["restart_id"]
        code, joined = ctl.request_drain(drain_body(ctl, drain_timeout_s=99999))
        assert code == 202 and not joined["accepted"] and ctl._attempt.deadline == deadline
        code, _ = ctl.request_drain({**drain_body(ctl), "expected_instance_id": "e" * 32})
        assert code == 409
        async def queued():
            async with ctl.operation_scope("queued-child-boundary"):
                return "whole"
        assert await ctl.run_admitted(held, queued()) == "whole"
        assert (await asyncio.wait_for(ctl.wait_restart(reply["restart_id"]), 10))["phase"] == "exiting"
    asyncio.run(run())


def test_operator_route_reuses_bearer_cas_and_long_poll(private_runtime):
    async def run():
        ctl = lifecycle.DaemonLifecycle(identity=fixture_identity(), exit_callback=lambda: None)
        ctl.start()
        lifecycle.set_active_lifecycle(ctl)
        app = FastMCP("D2-control-fixture")
        lifecycle.install_daemon_control_routes(app, "fixture-bearer", "/custom/_nexus/restart")
        url = "http://127.0.0.1:" + private_runtime.env["WORKFLOWY_MCP_HTTP_PORT"]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.http_app()), base_url=url) as client:
            path = "/custom/_nexus/drain"
            assert (await client.get(path)).status_code == 401
            headers = {"Authorization": "Bearer fixture-bearer"}
            snapshot = (await client.get(path, headers=headers)).json()
            assert snapshot["pid"] == os.getpid() and snapshot["phase"] == "running"
            assert (await client.post(path, headers=headers, json={**drain_body(ctl), "expected_instance_id": "b" * 32})).status_code == 409
            for invalid in (None, [], {"protocol": True}, {**drain_body(ctl), "drain_timeout_s": True}):
                assert (await client.post(path, headers=headers, json=invalid)).status_code == 400
            held = ctl.admit_work("before-POST")
            response = await client.post(path, headers=headers, json=drain_body(ctl))
            assert response.status_code == 202 and response.json()["accepted"]
            assert ctl.phase == "draining"  # No scheduler turn is needed for the cut.
            assert (await client.get("/custom/_nexus/restart", headers=headers)).json() == ctl.snapshot()
            async def finish():
                return None
            await ctl.run_admitted(held, finish())
            result = await client.get(path, headers=headers, params={"wait": "1", "restart_id": response.json()["restart_id"]})
            assert result.json()["phase"] == "exiting"
    asyncio.run(run())


@pytest.mark.parametrize("write_fails", [False, True])
def test_drained_marker_is_after_join_durable_before_exiting_and_failure_does_not_gate(tmp_path, monkeypatch, capsys, write_fails):
    from workflowy_mcp.coherence import durable_io
    record = tmp_path / ".lifecycle" / ("a" * 32) / "drained.json"
    entered, release = threading.Event(), threading.Event()
    write = durable_io.atomic_write_json_durable
    order = []
    async def run():
        ctl = lifecycle.DaemonLifecycle(identity=fixture_identity(), drained_record_path=record,
                                        exit_callback=lambda: order.append(("exit", ctl.phase)))
        ctl.start()
        def observed(path, value):
            order.append(("write", ctl.phase, ctl.snapshot()["active_work"]))
            entered.set()
            assert release.wait(10)
            if write_fails:
                raise OSError("D2 injected record failure")
            return write(path, value)
        monkeypatch.setattr(durable_io, "atomic_write_json_durable", observed)
        child_started, finish = asyncio.Event(), asyncio.Event()
        async def child():
            child_started.set()
            await finish.wait()
            order.append(("finalized",))
        async def parent():
            ctl.spawn_admitted_child("final-delivery", child())
        token = ctl.admit_work("accepted-parent")
        parent_wait = ctl.run_admitted(token, parent())
        _, attempt = ctl.request_drain(drain_body(ctl))
        try:
            await parent_wait
            await child_started.wait()
            assert not record.exists() and not entered.is_set()
            finish.set()
            assert await asyncio.to_thread(entered.wait, 10)
            assert ctl.phase == "draining" and not record.exists() and order == [("finalized",), ("write", "draining", 0)]
            # The disk future is off-loop and joined, not a detached write.
            assert await asyncio.sleep(0, result="loop progresses") == "loop progresses"
        finally:
            finish.set()
            release.set()
        await asyncio.wait_for(ctl.wait_restart(attempt["restart_id"]), 10)
        assert order[-1] == ("exit", "exiting")
        assert record.exists() is (not write_fails)
        if not write_fails:
            saved = json.loads(record.read_text())
            assert saved["protocol"] == 1 and saved["instance_id"] == ctl.identity.instance_id and saved["drained_at"] > 0
    asyncio.run(run())
    if write_fails:
        assert "could not write the drained record" in capsys.readouterr().err


@pytest.mark.parametrize("outcome", ["success", "failed", "absent"])
def test_real_lifespan_successor_uses_one_coalesced_full_refresh_before_running(private_runtime, monkeypatch, outcome):
    from workflowy_mcp import server, carto_job_governance as gov
    from workflowy_mcp.client import api_client_core as core, api_client_etch as etch
    from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus
    from workflowy_mcp.models import WorkFlowyNode
    from workflowy_mcp.coherence import read_manifest
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
    from test_coherence_s03_closure_repairs import _seed_lineage

    root = private_runtime.root
    jobs, snapshots = root / "jobs", root / "snapshots"
    jobs.mkdir(); snapshots.mkdir()
    monkeypatch.setattr(gov, "get_jobs_root", lambda jobs_root=None: jobs)
    monkeypatch.setattr(core, "get_runtime_subdir", lambda *parts: snapshots if parts == ("nodes_export_cache",) else root.joinpath(*parts))
    monkeypatch.setattr(server.server_bootstrap, "acquire_single_writer_guard", lambda config: None)
    monkeypatch.setattr(server, "setup_logging", lambda config: None)
    async def idle():
        await asyncio.Event().wait()
    async def no_history():
        pass
    monkeypatch.setattr(server, "connect_to_broker", idle)
    monkeypatch.setattr(server, "_carto_jobs_watcher_loop", idle)
    monkeypatch.setattr(server, "_mark_abandoned_carto_tasks_at_startup", no_history)
    async def no_browser(*args, **kwargs):
        pass
    monkeypatch.setattr(server, "_send_ws_json_best_effort", no_browser)
    api = server.get_server_config(reload=True).get_api_config()
    scope = gov.derive_account_scope_id(api.base_url, api.api_key.get_secret_value())
    record = jobs / ".lifecycle" / scope / "drained.json"
    base = {"id": "d2000000-0000-4000-8000-000000000001", "name": "base", "parent_id": None}
    created = {"id": "d2000000-0000-4000-8000-000000000002", "name": "[ap:D2FRESH] acknowledged", "parent_id": base["id"]}

    async def run():
        async def resolve(client, handle):
            async with cache_operation_boundary(client, "D2-handle-resolution"):
                return await client.resolve_node_handle(handle, allow_uuid=True, allow_symbol=False, allow_anchor_point=True, prefer="uuid")
        # Each parameter is a distinct process-start model and event loop.
        monkeypatch.setattr(server, "_nodes_export_refresh_lock", asyncio.Lock())
        monkeypatch.setattr(server, "_nodes_export_refresh_idle_event", asyncio.Event())
        monkeypatch.setattr(server, "_nodes_export_refresh_task", None)
        monkeypatch.setattr(server, "_nodes_export_refresh_state", "idle")
        monkeypatch.setattr(server, "_nodes_export_refresh_rerun_requested", False)
        monkeypatch.setattr(server, "_nodes_export_refresh_pending_reasons", [])
        monkeypatch.setattr(server, "_nodes_export_refresh_pending_kinds", [])
        monkeypatch.setattr(server, "_nodes_export_refresh_pending_new_fetch", False)
        monkeypatch.setattr(server, "_nodes_export_refresh_pending_final_batches", {})
        # Same eager cache publication used after a CREATE acknowledgement;
        # the manifest intentionally still names the old base.
        old = WorkFlowyClientNexus(api)
        paths = _seed_lineage(old, snapshots, [base])
        assert old._load_nodes_export_cache_from_disk()
        old._apply_create_to_nodes_export_cache(WorkFlowyNode(**created), parent_id=base["id"])
        resolved = await resolve(old, "[ap:D2FRESH]")
        assert resolved["resolved_uuid"] == created["id"]
        before = read_manifest(paths, required=True)
        ctl = lifecycle.DaemonLifecycle(identity=fixture_identity(), drained_record_path=record, exit_callback=lambda: None)
        ctl.start()
        if outcome != "absent":
            _, attempt = ctl.request_drain(drain_body(ctl))
            await asyncio.wait_for(ctl.wait_restart(attempt["restart_id"]), 10)
        await old.close()
        successor = WorkFlowyClientNexus(api)
        assert created["id"] not in successor._cache_view_publisher.capture().nodes_by_id
        monkeypatch.setattr(server, "WorkFlowyClient", lambda *args, **kwargs: successor)
        monkeypatch.setattr(successor, "_refresh_settle_seconds", lambda value: 0)
        entered, finish = asyncio.Event(), asyncio.Event()
        fetches, receipts = [], []
        async def fetch(client, **kwargs):
            assert client is successor
            fetches.append(True)
            entered.set()
            await finish.wait()
            if outcome == "failed":
                raise OSError("D2 fake export failure")
            return {"nodes": [base, created]}
        monkeypatch.setattr(etch, "fetch_nodes_export_uncached", fetch)
        refresh = successor.refresh_nodes_export_cache
        async def observed_refresh(**kwargs):
            assert kwargs == {"refresh_kind": "recovery", "require_new_fetch": True}
            result = await refresh(**kwargs)
            receipts.append(result)
            return result
        monkeypatch.setattr(successor, "refresh_nodes_export_cache", observed_refresh)
        try:
            async with server.lifespan(None):
                active = lifecycle.active_lifecycle()
                if outcome == "absent":
                    assert active.phase == "running" and not fetches
                    return
                await asyncio.wait_for(entered.wait(), 10)
                assert active.phase == "starting" and active.snapshot()["status"] == "restarting"
                assert record.exists() and active._busy()
                effects = []
                async def handler(context):
                    effects.append(True)
                from types import SimpleNamespace
                refused = await lifecycle.DaemonLifecycleMiddleware().on_call_tool(SimpleNamespace(method="tools/call"), handler)
                assert refused.is_error and refused.structured_content["error"]["outcome"] == "not_sent" and not effects
                finish.set()
                async def running():
                    while active.phase != "running":
                        await asyncio.sleep(0.001)
                await asyncio.wait_for(running(), 10)
                assert not record.exists() and fetches == [True]
                view = successor._cache_view_publisher.capture()
                after = read_manifest(paths, required=True)
                if outcome == "success":
                    assert after.epoch_number == before.epoch_number + 1
                    assert receipts[0]["final_publication_receipt"]["publication_kind"] == "full_refresh"
                    for handle in (created["id"], "[ap:D2FRESH]"):
                        result = await resolve(successor, handle)
                        assert result["resolved_uuid"] == created["id"]
                else:
                    assert created["id"] not in view.nodes_by_id and after.epoch_id == before.epoch_id
                    assert not receipts  # The real worker logged its failed refresh.
        finally:
            finish.set()
            await successor.close()
    asyncio.run(run())


_PROCESS_JOB = r'''
if '--transport' in sys.argv and 'http' in sys.argv:
    from workflowy_mcp.coherence import admission
    async def clean_fixture_barrier(*args, **kwargs):
        pass  # Fake account has no mutation; preserve the real admitted runner.
    admission.require_coherence_mutation_admission = clean_fixture_barrier
    @server.mcp.tool(name='d2_test_launch')
    async def launch() -> dict:
        async def job(job_id):
            record('job-started')
            (lane / 'job-started').write_text('started', encoding='utf-8')
            while not (lane / 'release-job').exists():
                await asyncio.sleep(0.02)
            record('job-completed')
            return {'completed': True}
        return await server._start_background_job('d2-fixture', {}, job)
    from workflowy_mcp.coherence import durable_io
    durable = durable_io.atomic_write_json_durable
    def observed_durable(path, payload, **kwargs):
        value = durable(path, payload, **kwargs)
        if str(path).endswith('/drained.json') or str(path).endswith('\\drained.json'):
            assert daemon_lifecycle.active_lifecycle().phase == 'draining'
            record('drained-durable', path=str(path))
            (lane / 'drained-path').write_text(str(path), encoding='utf-8')
        return value
    durable_io.atomic_write_json_durable = observed_durable
'''


# @beacon[
#   id=restart-safe@real-idle-sse-exit-proof,
#   role=test_real_daemon_operator_drain_finishes_job_and_exits_with_idle_get_sse: process-death witness,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Real package and Uvicorn process keeps a stateful idle GET SSE open while an accepted async job drains; requires whole completion durable marker then actual process exit without closing the client first.,
# ]
def test_real_daemon_operator_drain_finishes_job_and_exits_with_idle_get_sse(private_runtime):
    scenario = private_runtime
    lane = scenario.lane("upgrade")
    overlay = scenario.installation_overlay("d2", commit="a" * 40, source_time=10)
    boot = overlay / "sitecustomize.py"
    boot.write_text(boot.read_text() + _PROCESS_JOB, encoding="utf-8")
    environment = scenario.overlay_environment(overlay)
    environment["WORKFLOWY_MCP_HTTP_STATELESS"] = "0"
    process = scenario.start_overlay(environment)

    async def run():
        assert await asyncio.to_thread(wait_for_file, lane / "ready-a", SETUP_WAIT)
        from workflowy_mcp.daemon import daemon_url
        url = daemon_url()
        headers = {"Authorization": "Bearer n06-fake-broker-token"}
        async with Client(url, auth="n06-fake-broker-token", mode="legacy", timeout=0) as client:
            # Explicit second idle stream proves GET/SSE is open; don't rely on
            # the SDK's background GET succeeding invisibly.
            async with httpx.AsyncClient(timeout=None, headers={**headers, "Accept": "application/json, text/event-stream"}) as http:
                initialized = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "D2-idle-stream", "version": "1"},
                }})
                assert initialized.status_code == 200
                http.headers["Mcp-Session-Id"] = initialized.headers["Mcp-Session-Id"]
                assert (await http.post(url, json={"jsonrpc": "2.0", "method": "notifications/initialized"})).status_code == 202
                async with http.stream("GET", url) as idle:
                    assert idle.status_code == 200 and idle.headers["content-type"].startswith("text/event-stream")
                    launched = await client.call_tool_mcp("d2_test_launch", {})
                    assert not launched.is_error and launched.structured_content["job_id"]
                    assert await asyncio.to_thread(wait_for_file, lane / "job-started", 10)
                    snapshot = (await http.get(url + "/_nexus/drain")).json()
                    assert snapshot["pid"] == process.pid
                    response = await http.post(url + "/_nexus/drain", json={"protocol": 1, "expected_instance_id": snapshot["instance_id"]})
                    assert response.status_code == 202 and response.json()["phase"] == "draining"
                    refused = await client.call_tool_mcp("n06_test_write", {"value": "refused"})
                    assert refused.is_error and refused.structured_content["error"]["code"] == "restarting"
                    assert not (lane / "drained-path").exists() and process.poll() is None
                    touch(lane / "release-job")
                    # The process must exit while idle/client contexts remain
                    # open. Merely observing a dark listener cannot pass.
                    assert await asyncio.to_thread(process.wait, 20) == 0
                    marker = Path((lane / "drained-path").read_text())
                    assert json.loads(marker.read_text())["instance_id"] == snapshot["instance_id"]
                    events = [json.loads(line) for line in (lane / "events-a").read_text().splitlines()]
                    kinds = [event["kind"] for event in events]
                    assert kinds.index("job-completed") < kinds.index("drained-durable") < kinds.index("exit-request") < kinds.index("client-close")
                    assert not any(event["kind"] == "effect" for event in events)
    try:
        asyncio.run(run())
    finally:
        touch(lane / "release-job")
        touch(lane / "quit")
        cleanup(process)
        if process.returncode != 0:
            output = collect(process)
            print("D2_DAEMON_STDERR", output.stderr)
