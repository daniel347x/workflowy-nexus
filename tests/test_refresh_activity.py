"""Deterministic observation facts, coalescing and failure isolation, with inert work."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from workflowy_mcp.refresh_activity import RefreshActivityObservation, RefreshActivityPublisher
from workflowy_mcp.broker_protocol import REFRESH_ACTIVITY_CAPABILITY


class Clock:
    def __init__(self):
        self.wall, self.mono = 1_800_000_000.0, 100.0

    def advance(self, seconds):
        self.wall += seconds
        self.mono += seconds


def sample(clock, sequence=1, **facts):
    return {
        "schemaVersion": 1, "producerInstance": "producer-a", "sequence": sequence,
        "observedAt": datetime.fromtimestamp(clock.wall, timezone.utc).isoformat(),
        "facts": {"mapJobs": 1, "cache": "idle", "finalCachePending": False, **facts},
    }


def test_original_delivery_age_duplicates_and_read_purity():
    clock, owner = Clock(), object()
    observation = RefreshActivityObservation(wall=lambda: clock.wall, mono=lambda: clock.mono)
    first = {**sample(clock), "transportExtension": "Ignored fixture extension"}
    clock.advance(.1)
    assert observation.accept(owner, "producer-a", first)
    assert "transportExtension" not in observation._sample
    assert observation.read(owner, True)["ageMsUpperBound"] == pytest.approx(100)
    clock.advance(20)
    assert not observation.accept(owner, "producer-a", first)
    assert not observation.accept(owner, "producer-a", {**first, "sequence": 0})
    before = dict(vars(observation))
    old = observation.read(owner, True)
    assert vars(observation) == before
    assert old["availability"] == "old"
    assert old["ageMsUpperBound"] == pytest.approx(20100)
    assert old["source"]["observedAt"] == first["observedAt"]
    assert old["receivedAt"] != first["observedAt"]
    assert observation.accept(owner, "producer-a", sample(clock, 2, mapJobs=0))
    assert observation.read(owner, True)["facts"]["mapJobs"] == 0


@pytest.mark.parametrize("bad", ["future", "nan", "backward_wall", "backward_mono", "malformed"])
def test_invalid_clocks_and_bad_payload_are_never_recent(bad):
    clock, owner = Clock(), object()
    observation = RefreshActivityObservation(wall=lambda: clock.wall, mono=lambda: clock.mono)
    first = sample(clock)
    if bad == "future":
        clock.wall -= 1
    elif bad == "malformed":
        first["observedAt"] = "not a clock"
    if bad in ("future", "malformed"):
        assert not observation.accept(owner, "producer-a", first)
    else:
        assert observation.accept(owner, "producer-a", first)
        if bad == "nan":
            clock.mono = float("nan")
        elif bad == "backward_wall":
            clock.wall -= 1
        else:
            clock.mono -= 1
    out = observation.read(owner, True)
    assert out["availability"] == "unavailable" and out["facts"] is None


def test_exact_owner_instance_and_sequence_retirement():
    clock, a, b = Clock(), object(), object()
    observation = RefreshActivityObservation(wall=lambda: clock.wall, mono=lambda: clock.mono)
    assert observation.accept(a, "producer-a", sample(clock, 99))
    assert observation.read(b, True)["availability"] == "unavailable"
    assert not observation.accept(a, "producer-b", sample(clock, 100))
    assert observation.accept(b, "producer-b", {**sample(clock), "producerInstance": "producer-b"})
    observation.retire_if_owner(a)
    assert observation.read(b, True)["source"]["sequence"] == 1
    assert observation.read(b, False)["reason"] == "disconnected"
    observation.retire_if_owner(b)
    assert observation.read(b, True)["availability"] == "unavailable"
    assert RefreshActivityObservation().read(None, False)["reason"] == "no_producer"


def test_publisher_latest_value_backpressure_reconnect_and_failure():
    async def exercise():
        facts = {"mapJobs": 0, "cache": "idle", "finalCachePending": False}
        entered, release, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()
        frames = []

        class Connection:
            async def send(self, raw):
                frames.append(json.loads(raw))
                if len(frames) == 1:
                    entered.set()
                    await release.wait()
                else:
                    sent.set()

        publisher = RefreshActivityPublisher("producer-a", lambda: dict(facts))
        task = asyncio.create_task(publisher.serve(Connection()))
        await entered.wait()
        for i in range(1, 21):
            facts["mapJobs"] = i
            publisher.mark_changed()
        assert len(frames) == 1
        release.set()
        await sent.wait()
        assert len(frames) == 2
        assert frames[-1]["sample"]["facts"]["mapJobs"] == 20
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        class Failure:
            async def send(self, raw):
                assert json.loads(raw)["sample"]["sequence"] == 3
                raise OSError("Fixture publication failed")

        await publisher.serve(Failure())  # No exception, socket close or work cancellation.
        assert publisher.sequence == 3
        assert not task.get_loop().is_closed()
    asyncio.run(exercise())


@pytest.fixture
def authorities(monkeypatch):
    from workflowy_mcp import server as srv
    assert Path(srv.__file__).resolve() == Path(__file__).resolve().parents[1] / "src/workflowy_mcp/server.py"
    for name in ("_carto_inprocess_tasks", "_carto_job_controls", "_carto_final_obligations", "_carto_job_states"):
        monkeypatch.setattr(srv, name, {})
    for name in ("_carto_active_cache_jobs", "_carto_pending_terminal_cache_jobs", "_carto_final_live_attempts"):
        monkeypatch.setattr(srv, name, set())
    monkeypatch.setattr(srv, "_carto_jobs_quiescent_event", asyncio.Event())
    monkeypatch.setattr(srv, "_nodes_export_refresh_lock", asyncio.Lock())
    monkeypatch.setattr(srv, "_nodes_export_refresh_idle_event", asyncio.Event())
    monkeypatch.setattr(srv, "_nodes_export_refresh_state", "idle")
    monkeypatch.setattr(srv, "_nodes_export_refresh_task", None)
    monkeypatch.setattr(srv, "_nodes_export_refresh_pending_reasons", [])
    monkeypatch.setattr(srv, "_nodes_export_refresh_pending_kinds", [])
    monkeypatch.setattr(srv, "_nodes_export_refresh_pending_final_batches", {})
    monkeypatch.setattr(srv, "_nodes_export_refresh_pending_new_fetch", False)
    monkeypatch.setattr(srv, "_nodes_export_refresh_rerun_requested", False)
    monkeypatch.setattr(srv, "_refresh_activity_publisher", None)
    monkeypatch.setattr(srv, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(srv.daemon_lifecycle, "active_lifecycle", lambda: None)
    return srv


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
@pytest.mark.parametrize("resolution", ["receipt", "skip", "failed"])
def test_actual_task_count_terminal_final_responsibility_and_discharge(authorities, tmp_path, terminal, resolution):
    srv = authorities
    from workflowy_mcp.carto_job_runtime import CartoJobSpec, CartoJobControl, _freeze_job_data
    async def exercise():
        tasks = [asyncio.create_task(asyncio.Event().wait()) for _ in range(20)]
        try:
            for i, task in enumerate(tasks):
                srv._carto_inprocess_tasks[str(i)] = task
                srv._carto_job_controls[str(i)] = CartoJobControl(
                    task=task, presentation={"type": "CARTO_REFRESH"})
            extra = asyncio.create_task(asyncio.sleep(0))
            await extra
            srv._carto_inprocess_tasks["done"] = extra
            srv._carto_job_controls["done"] = CartoJobControl(task=extra, presentation={"type": "CARTO_REFRESH"})
            srv._carto_inprocess_tasks["other"] = tasks[0]
            srv._carto_job_controls["other"] = CartoJobControl(task=tasks[0], presentation={"type": "MARKDOWN"})
            assert srv._refresh_activity_snapshot() == {"mapJobs": 20, "cache": "idle", "finalCachePending": False}
            task = tasks[0]
            spec = CartoJobSpec("0", tmp_path / "0.json", None, "CARTO_REFRESH", "file", "root", "claim", "account")
            control = srv._carto_job_controls["0"]
            control.may_have_workflowy_effects = True
            srv._register_carto_final_obligation(spec)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            status = _freeze_job_data({"id": "0", "status": terminal, "type": "CARTO_REFRESH",
                                      "path": str(spec.job_file), "execution_model": "daemon_task"})
            srv._record_carto_task_terminal(spec, control, status)
            assert srv._refresh_activity_snapshot()["mapJobs"] == 19
            assert srv._refresh_activity_snapshot()["finalCachePending"] is True
            record = srv._carto_final_obligations["0"]
            record.state, record.attempt_token = "reserved", "attempt"
            obligation = {"job_id": "0", "incarnation": record.incarnation}
            receipt = {"status": "published", "publication_kind": "full_refresh", "new_fetch": True,
                       "adopted": True, "claim_id": "authority", "account_scope_id": "account",
                       "epoch_id": "epoch", "epoch_number": 1, "adopted_sequence": 0,
                       "base_snapshot_path": "/fixture/snapshot.json"}
            srv._finish_carto_final_batch_locked(
                [obligation], "attempt", receipt=receipt if resolution == "receipt" else None,
                skipped="cache_refresh_skip_toggle_active" if resolution == "skip" else None)
            assert srv._refresh_activity_snapshot()["finalCachePending"] is (resolution == "failed")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    asyncio.run(exercise())


def test_real_coordinator_marks_queued_running_rerun_idle_and_recovery(authorities, monkeypatch):
    srv, marks = authorities, []
    async def quiet(*a, **k):
        pass
    monkeypatch.setattr(srv, "_emit_nodes_export_cache_status", quiet)
    monkeypatch.setattr(srv, "_send_ws_json_best_effort", quiet)
    monkeypatch.setattr(srv, "_cache_refresh_should_skip", lambda: False)
    monkeypatch.setattr(srv, "_refresh_activity_publisher", SimpleNamespace(
        mark_changed=lambda: marks.append(srv._refresh_activity_snapshot())))
    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def refresh(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                entered.set()
                await release.wait()
            return {"success": True}
        monkeypatch.setattr(srv, "get_client", lambda: SimpleNamespace(refresh_nodes_export_cache=refresh))
        await srv._request_nodes_export_cache_refresh_async("first", source="fixture")
        task = srv._nodes_export_refresh_task
        await entered.wait()
        await srv._request_nodes_export_cache_refresh_async("second", source="fixture")
        release.set()
        await task
        assert [row["cache"] for row in marks] == ["queued", "running", "running", "queued", "running", "idle"]
        assert len(calls) == 2 and srv._nodes_export_refresh_idle_event.is_set()
        # A stale completion cannot clear a later coordinator.
        srv._nodes_export_refresh_task = replacement = object()
        await srv._recover_nodes_export_refresh_task(task)
        assert srv._nodes_export_refresh_task is replacement
        await srv._recover_nodes_export_refresh_task(replacement)
        assert marks[-1]["cache"] == "idle" and srv._nodes_export_refresh_task is None
    asyncio.run(exercise())


def test_scheduler_marks_actual_registration_and_matching_removal(authorities, monkeypatch, tmp_path):
    srv, marks = authorities, []
    from workflowy_mcp.carto_job_runtime import CartoJobSpec
    monkeypatch.setattr(srv, "_inprocess_restart_stops", {})
    monkeypatch.setattr(srv, "_refresh_activity_publisher", SimpleNamespace(
        mark_changed=lambda: marks.append(srv._refresh_activity_snapshot())))
    async def exercise():
        gate = asyncio.Event()
        async def runner(spec, control):
            await gate.wait()
        monkeypatch.setattr(srv, "_run_carto_job", runner)
        spec = CartoJobSpec("job", tmp_path / "job.json", None, "CARTO_REFRESH", "file", "root", "claim", "account")
        assert (await srv._schedule_carto_job(spec))["success"]
        assert marks[-1]["mapJobs"] == 1
        task = srv._carto_inprocess_tasks["job"]
        gate.set()
        await task
        await asyncio.sleep(0)
        assert marks[-1]["mapJobs"] == 0
        assert "job" not in srv._carto_job_controls
    asyncio.run(exercise())


@pytest.mark.parametrize("phase", ["starting", "draining"])
def test_existing_watcher_pulses_without_maintenance_during_holds(authorities, monkeypatch, phase):
    srv, marks = authorities, []
    monkeypatch.setattr(srv, "_carto_final_retry_event", asyncio.Event())
    monkeypatch.setattr(srv, "_refresh_activity_publisher", SimpleNamespace(mark_changed=lambda: marks.append(phase)))
    monkeypatch.setattr(srv.daemon_lifecycle, "active_lifecycle", lambda: SimpleNamespace(phase=phase))
    async def stop(seconds):
        assert seconds == 1
        raise asyncio.CancelledError
    monkeypatch.setattr(srv.asyncio, "sleep", stop)
    async def exercise():
        with pytest.raises(asyncio.CancelledError):
            await srv._carto_jobs_watcher_loop()
    asyncio.run(exercise())
    assert marks == [phase] and srv._carto_final_retry_event.is_set()


@pytest.mark.parametrize("capable", [True, False])
def test_actual_connection_capability_and_sender_failure_do_not_cancel_reader(authorities, monkeypatch, capable):
    srv = authorities
    import websockets
    from workflowy_mcp.broker_protocol import REFRESH_ACTIVITY_ACTION
    async def exercise():
        reading, release = asyncio.Event(), asyncio.Event()
        frames = []
        class Connection:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                pass
            async def send(self, raw):
                frames.append(json.loads(raw))
                if frames[-1].get("action") == REFRESH_ACTIVITY_ACTION:
                    raise OSError("Fixture sender failure")
            async def recv(self):
                return json.dumps({"type": "hello_ack", "accepted": True,
                                   "capabilities": [REFRESH_ACTIVITY_CAPABILITY] if capable else []})
        async def ensure():
            pass
        async def reader(conn):
            reading.set()
            await release.wait()
        monkeypatch.setattr(websockets, "connect", lambda *a, **k: Connection())
        monkeypatch.setattr(srv, "_ensure_broker_running", ensure)
        monkeypatch.setattr(srv, "websocket_handler", reader)
        monkeypatch.setattr(srv.daemon_lifecycle, "active_lifecycle",
                            lambda: SimpleNamespace(identity=SimpleNamespace(instance_id="producer-a")))
        task = asyncio.create_task(srv.connect_to_broker())
        await reading.wait()
        await asyncio.sleep(0)
        assert not task.done()
        assert frames[0]["producerInstance"] == "producer-a"
        assert sum(frame.get("action") == REFRESH_ACTIVITY_ACTION for frame in frames) == int(capable)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(exercise())
