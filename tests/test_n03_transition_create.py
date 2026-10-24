"""N03 G3: independent fake account, real sender/governor/region/cache/barrier.

Wire simulation is P0-prime s1/s3/s4/s6/s7 (2026-10-23): v1 stores one
name decode, LLM stores n directly, notes unchanged, listings not wire-sorted.
No test connects to an API or invokes the live probe harness.
"""
from __future__ import annotations

import asyncio
import copy
import html
import inspect
import json
import os
import textwrap
from contextlib import asynccontextmanager
from uuid import UUID

import httpx
import pytest

from test_carto_write_governor_phase_b import _real_governed_client
from test_n03_create_transport import PARENT, PREDECESSOR, CREATED
from workflowy_mcp.client import api_client_core as core
from workflowy_mcp.client.create_transport import PlacementIntent, SendStage
from workflowy_mcp.client.insert_capability import InsertCapabilityController, InsertCapabilityState
from workflowy_mcp.coherence import transition_create as tc
from workflowy_mcp.coherence.barrier import hard_stop_state, raise_global_dirty_barrier_async
from workflowy_mcp.coherence.cache_view import CacheView, CacheViewError
from workflowy_mcp.coherence.errors import CoherenceBarrierActiveError
from workflowy_mcp.coherence.operation_cache import cache_operation_boundary, create_isolated_context_task
from workflowy_mcp.coherence.schema import read_external_dirt, initialize_manifest_if_absent, new_bootstrap_manifest
from workflowy_mcp.models import AuthenticationError, NodeCreateRequest, NodeListRequest, OperationCancelledError, RateLimitError
from workflowy_mcp.mutation_lease_governance import build_region_child_set
from workflowy_mcp.mutation_locks import mutation_region_locks

OTHER = "c02cdc51-0000-4000-8000-000000000002"
GUI = "c02cdc51-0000-4000-8000-000000000003"
TAIL = "c02cdc51-0000-4000-8000-000000000004"


@pytest.fixture(autouse=True)
def mutants(monkeypatch):
    mutant = os.getenv("N03_G3_MUTANT")
    if not mutant:
        return
    owner, name, namespace = tc, "classify_create_attempt", vars(tc)
    changes = {
        "first_candidate": ('if len(matching) != 1:', 'if not matching:'),
        "missing_note": ('note = row.get("note")', 'note = row["note"]'),
        "empty_note": ('_decode_text(note, profile, field="note") or ""', '_decode_text(note, profile, field="note")'),
        "wire_order": ('owned.sort(key=lambda row: row["priority"])', 'pass'),
        "dirt_generation": ('generation=previous.generation + 1', 'generation=previous.generation'),
        "listing_evidence": ('if not evidence.get("recognized") or baseline.parent_uuid != parent_id:', 'if baseline.parent_uuid != parent_id:'),
        "a1": ('original_auth = response.response', 'await self.client._handle_response(response.response)'),
        "post_slot": ('await require_coherence_mutation_admission(self.paths, operation="create")', 'pass'),
        "stage_never": ('_send_stage.dispatch_started = True', 'pass'),
        "stage_early": ('await governor.recheck_before_send(ticket, cancel_check=cancel_check)', 'if _send_stage is not None:\n    _send_stage.dispatch_started = True\nawait governor.recheck_before_send(ticket, cancel_check=cancel_check)'),
    }
    if mutant == "serialization":
        from workflowy_mcp import mutation_locks
        monkeypatch.setattr(mutation_locks, "_scan_region_blockers", lambda *a, **kw: ())
        return
    if mutant == "cancel_cleanup":
        original = tc.TransitionCreateTransaction._joined_verification
        async def skip(self, *args, cancelled=None):
            if cancelled is not None:
                return tc.AttemptClassification(tc.CreateClassification.CONCLUSIVELY_ABSENT, args[0]), cancelled
            return await original(self, *args, cancelled=cancelled)
        monkeypatch.setattr(tc.TransitionCreateTransaction, "_joined_verification", skip)
        return
    if mutant in ("stage_never", "stage_early"):
        owner, name, namespace = core.WorkFlowyClientCore, "_send_workflowy_write", vars(core)
    elif mutant in ("a1", "post_slot"):
        owner = tc.TransitionCreateTransaction
        name = "create" if mutant == "a1" else "_preflight"
    elif mutant in ("wire_order", "dirt_generation", "empty_note"):
        name = {"wire_order": "_order", "dirt_generation": "record_external_additions", "empty_note": "_content"}[mutant]
    elif mutant in ("no_raise", "no_recovery", "no_dirty", "no_hold"):
        if mutant == "no_recovery":
            async def noop(): pass
            monkeypatch.setattr(tc, "_request_recovery", noop)
        elif mutant == "no_raise":
            from types import SimpleNamespace
            async def noop(*args, **kwargs):
                return SimpleNamespace(state=SimpleNamespace(generation=0))
            monkeypatch.setattr(tc, "raise_global_dirty_barrier_async", noop)
        else:
            monkeypatch.setattr(tc.TransitionCreateTransaction, "_dirty" if mutant == "no_dirty" else "_require_hold", lambda self: None)
        return
    source = textwrap.dedent(inspect.getsource(getattr(owner, name)))
    old, new = changes[mutant]
    if mutant == "stage_early":
        new = 'if _send_stage is not None:\n    ' + '_send_stage.dispatch_started = True\n' + old
        # Indent injected statements within the method, not at module level.
        new = new.replace('\n', '\n    ')
    assert source.count(old) == 1
    local = dict(namespace)
    exec(compile(source.replace(old, new, 1), "<n03-g3-mutant>", "exec"), local)
    monkeypatch.setattr(owner, name, local[name])


def row(identifier, name, priority, *, parent=PARENT, note=None):
    return dict(id=identifier, name=name, priority=priority, parent_id=parent, note=note)


class Account:
    """Literal ordered server state, never calls the production classifier."""
    def __init__(self, mode="ok", *, empty=False, omitted_note=False):
        self.rows = [] if empty else [row(PREDECESSOR, "left", 100), row(TAIL, "right", 200)]
        self.mode, self.omitted_note = mode, omitted_note
        self.calls, self.llm_count, self.v1_count, self.list_count = [], 0, 0, 0
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self.ids = []

    async def __call__(self, request):
        self.calls.append((request.method, request.url.path))
        if request.method == "GET":
            self.list_count += 1
            if self.mode == "listing_auth":
                return httpx.Response(401, json={})
            if self.mode == "malformed":
                return httpx.Response(200, json={"surprise": []})
            if self.mode == "list_cancel" and self.list_count == 1:
                self.entered.set()
                await self.release.wait()
            return httpx.Response(200, json={"nodes": list(reversed(copy.deepcopy(self.rows)))})
        body = json.loads(request.content)
        llm = request.url.path.endswith("/api/llm/doc/edit")
        if llm:
            self.llm_count += 1
            if isinstance(self.mode, int):
                return httpx.Response(self.mode, json={"message": "endpoint unavailable"})
            if self.mode == "listing_auth":
                return httpx.Response(401, json={})
            if self.mode == "wfb":
                return httpx.Response(403, text="WFB(3)")
            if self.mode == "rate":
                return httpx.Response(429, headers={"Retry-After": "3"}, json={})
            if self.mode == "read_required":
                return httpx.Response(400, json={"code": "read_required"})
            if self.mode == "op_error":
                return httpx.Response(200, json={"results": [{"op": "insert", "status": "error", "error": "not_found"}]})
            if self.mode in ("absent", "cancel_absent"):
                if self.mode.startswith("cancel"):
                    self.entered.set()
                    await self.release.wait()
                raise httpx.ReadTimeout("lost acknowledgement")
            item = body["operations"][0]["items"][0]
            name, note = item["n"], item.get("d", "")
            predecessor = body["operations"][0]["after"]
            index = next(i for i, r in enumerate(self.rows) if r["id"] == predecessor) + 1
        else:
            self.v1_count += 1
            name, note = html.unescape(body["name"]), body.get("note")
            index = 0 if body.get("position") == "top" else len(self.rows)
        identifier = str(UUID(int=UUID(CREATED).int + len(self.ids)))
        self.ids.append(identifier)
        self.rows.insert(index, row(identifier, name, 0, note=note))
        if llm and self.mode in ("two", "gui", "wrong"):
            if self.mode == "wrong":
                self.rows[index]["name"] = "unexpected stored bytes"
            else:
                self.rows.insert(index + 1, row(GUI, name if self.mode == "two" else "GUI distinct", 0, note=note))
        # Exhaustion model: renumber old rows too, without modifying timestamps.
        for i, r in enumerate(self.rows):
            r["priority"] = 100 * (i + 1)
        if self.omitted_note:
            for r in self.rows:
                if not r.get("note"):
                    r.pop("note", None)
        if llm and self.mode in ("cancel_committed", "cancel_ambiguous"):
            if self.mode == "cancel_ambiguous":
                self.rows[index]["name"] = "unknown content"
            self.entered.set()
            await self.release.wait()
        if llm and self.mode == "timeout":
            raise httpx.ReadTimeout("ack lost after commit")
        if not llm:
            return httpx.Response(200, json={"item_id": identifier})
        if self.mode == "schema":
            return httpx.Response(200, json={"new_schema": True})
        return httpx.Response(200, json={"results": [{"op": "insert", "status": "ok", "created": 1, "message": "additive"}]})


def setup_client(tmp_path, account, *, forced=False, dirty=False):
    client, governor, clock = _real_governed_client(tmp_path, account)
    initialize_manifest_if_absent(client._coherence_paths(), new_bootstrap_manifest(governor.paths.account_scope_id))
    view = client._cache_view_publisher.capture()
    client._cache_view_publisher.publish(CacheView.build(
        epoch_number=0, epoch_id="f" * 32, adopted_sequence=0,
        nodes_export={"nodes": [row(PARENT, "parent", 100, parent=None), *copy.deepcopy(account.rows)]},
        account_scope_id=view.account_scope_id,
    ))
    client._insert_capability = InsertCapabilityController(governor.paths.account_scope_id, clock=lambda: clock.value, v1_only=lambda: forced)
    if dirty:
        client._mark_nodes_export_dirty([PARENT])
    sleeps = []
    async def sleep(seconds, operation):
        client._raise_if_operation_cancelled(operation)
        sleeps.append((seconds, operation))
        clock.advance(seconds)
        await asyncio.sleep(0)
        client._raise_if_operation_cancelled(operation)
    client._sleep_with_operation_cancel = sleep
    return client, governor, clock, sleeps


@asynccontextmanager
async def transaction(client):
    async with cache_operation_boundary(client, "n03-test"):
        async with mutation_region_locks(client=client, operation_label="n03-test", region_factory=lambda s: (
            build_region_child_set(PARENT, cache_by_id=s.nodes_by_id),
        )) as grant:
            yield tc.TransitionCreateTransaction(client, PARENT, grant)


@pytest.fixture
def recovery(monkeypatch):
    calls = []
    async def scheduled(): calls.append("fresh recovery scheduled")
    monkeypatch.setattr(tc, "_request_recovery", scheduled)
    return calls


@pytest.mark.parametrize("mode", ["ok", "timeout", "schema", "absent", "read_required", "op_error", 401, 403, 404, 405, 410, 501, 307, 308])
def test_verified_one_attempt_or_absent_then_v1(tmp_path, recovery, mode):
    async def run():
        account = Account(mode)
        client, _, _, sleeps = setup_client(tmp_path, account)
        async with client._client:
            async with transaction(client) as tx:
                result = await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours", note=""), PlacementIntent.after(PREDECESSOR))
                assert result.classification == tc.CreateClassification.COMMITTED
                assert account.llm_count == 1
                fallback = mode not in ("ok", "timeout", "schema")
                assert account.v1_count == int(fallback)
                assert result.reorder_required == fallback
                assert result.created_ids == (CREATED,)
                assert result.order_witness.ordered_child_ids == ((PREDECESSOR, TAIL, CREATED) if fallback else (PREDECESSOR, CREATED, TAIL))
                assert account.list_count == 1 + int(fallback)
                assert len([s for s, _ in sleeps if s == 1.0]) >= account.list_count
                assert PARENT in client._capture_view_and_dirty()[1]
                cached = client._capture_view_and_dirty()[0].nodes_by_id
                assert CREATED in cached
                cache_rows = client._capture_view_and_dirty()[0].nodes_export["nodes"]
                assert sum(r["id"] == CREATED for r in cache_rows) == 1
                assert await tx.conclude() == result.order_witness
            state = client._insert_capability.snapshot().state
            assert state == (InsertCapabilityState.DEGRADED_UNTIL if mode == "schema" or isinstance(mode, int) else
                             InsertCapabilityState.UNKNOWN if fallback else InsertCapabilityState.AVAILABLE)
            assert not recovery
    asyncio.run(run())


@pytest.mark.parametrize("forced", [False, True])
def test_a2_omitted_note_commits_on_both_transports(tmp_path, forced):
    async def run():
        account = Account(omitted_note=True)
        client, _, _, _ = setup_client(tmp_path, account, forced=forced)
        async with client._client, transaction(client) as tx:
            result = await tx.create(NodeCreateRequest(parent_id=PARENT, name="empty", note=""), PlacementIntent.after(PREDECESSOR))
            assert result.created_ids == (CREATED,)
            assert result.transport == ("v1" if forced else "llm")
            assert len(account.ids) == 1
    asyncio.run(run())


def test_a1_listing_auth_propagates_original_without_barrier(tmp_path, recovery):
    async def run():
        account = Account("listing_auth")
        client, _, _, _ = setup_client(tmp_path, account)
        async with client._client, transaction(client) as tx:
            with pytest.raises(AuthenticationError):
                await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"), PlacementIntent.after(PREDECESSOR))
            assert account.llm_count == account.list_count == 1
            assert not account.v1_count and not recovery
            assert not (await hard_stop_state(client._coherence_paths())).hard_dirty
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["two", "wrong", "malformed"])
def test_ambiguity_raises_refuses_and_requests_healing(tmp_path, recovery, mode):
    async def run():
        account = Account(mode)
        client, _, _, _ = setup_client(tmp_path, account)
        async with client._client:
            async with transaction(client) as tx:
                with pytest.raises(CoherenceBarrierActiveError, match="outcome is unknown.*no fallback.*system.cache.refresh") as caught:
                    await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"), PlacementIntent.after(PREDECESSOR))
                assert caught.value.reason_code == "ambiguous_commit_outcome"
                assert (await hard_stop_state(client._coherence_paths())).hard_dirty
                assert caught.value.dirty_generation == 1
                assert recovery == ["fresh recovery scheduled"]
                assert account.llm_count == 1 and not account.v1_count
                with pytest.raises(CoherenceBarrierActiveError):
                    await tx.create(NodeCreateRequest(parent_id=PARENT, name="later"), PlacementIntent.after(PREDECESSOR))
                assert account.llm_count == 1
    asyncio.run(run())


def test_gui_distinct_commits_renumber_is_not_dirt(tmp_path):
    async def run():
        for mode in ("ok", "gui"):
            account = Account(mode)
            client, _, _, _ = setup_client(tmp_path / mode, account)
            async with client._client, transaction(client) as tx:
                result = await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"), PlacementIntent.after(PREDECESSOR))
                assert result.created_ids == (CREATED,)
                dirt = read_external_dirt(client._coherence_paths())
                assert dirt.active == (mode == "gui")
                assert dirt.generation == int(mode == "gui")
                assert result.order_witness.priority_by_id[TAIL] != 200
                assert GUI in result.order_witness.ordered_child_ids if mode == "gui" else GUI not in result.order_witness.ordered_child_ids
                assert not (await hard_stop_state(client._coherence_paths())).hard_dirty
    asyncio.run(run())


@pytest.mark.parametrize("where", ["recheck", "cancel_committed", "cancel_absent", "cancel_ambiguous", "list_cancel"])
@pytest.mark.parametrize("cooperative", [False, True])
def test_cancellation_boundary_and_join_under_hold(tmp_path, monkeypatch, recovery, where, cooperative):
    async def run():
        account = Account("malformed" if where == "recheck" else where)
        client, governor, _, _ = setup_client(tmp_path, account)
        cancelled = [False]
        rechecked = asyncio.Event()
        actual_preflight = tc.TransitionCreateTransaction._preflight
        hooks = []
        async def preflight(self):
            await actual_preflight(self)
            hooks.append("checked")
            if len(hooks) == 2:
                # Entry admission is first; the sole after-ticket callback is
                # second. The unchanged REAL recheck now blocks on its mutex.
                await governor._schedule.lock.acquire()
                rechecked.set()
        if where == "recheck":
            monkeypatch.setattr(tc.TransitionCreateTransaction, "_preflight", preflight)
        async def work():
            with core.operation_cancel_scope(lambda: cancelled[0]):
                async with transaction(client) as tx:
                    try:
                        await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"), PlacementIntent.after(PREDECESSOR))
                    except (asyncio.CancelledError, OperationCancelledError, CoherenceBarrierActiveError):
                        assert tx.held_region.is_active
                        raise
        async with client._client:
            task = asyncio.create_task(work())
            await asyncio.wait_for((rechecked if where == "recheck" else account.entered).wait(), 5)
            if cooperative:
                cancelled[0] = True
                if where == "recheck":
                    governor._schedule.lock.release()
                account.release.set()
            else:
                task.cancel()
                account.release.set()
            expected = CoherenceBarrierActiveError if where == "cancel_ambiguous" else (OperationCancelledError if cooperative else asyncio.CancelledError)
            try:
                with pytest.raises(expected):
                    await task
            finally:
                if where == "recheck" and governor._schedule.lock.locked():
                    governor._schedule.lock.release()
            assert account.v1_count == 0
            if where == "recheck":
                assert account.llm_count == account.list_count == 0
                assert not recovery
            else:
                assert account.llm_count == 1 and account.list_count >= 1
                if where in ("cancel_committed", "list_cancel"):
                    assert CREATED in client._capture_view_and_dirty()[0].nodes_by_id
                    assert PARENT in client._capture_view_and_dirty()[1]
                assert bool(recovery) == (where == "cancel_ambiguous")
    asyncio.run(run())


def test_post_slot_barrier_blocks_llm_http(tmp_path, monkeypatch):
    async def run():
        account = Account()
        client, governor, _, _ = setup_client(tmp_path, account)
        waiting, release = asyncio.Event(), asyncio.Event()
        acquire = governor.acquire_write_slot
        async def delayed(*args, **kwargs):
            ticket = await acquire(*args, **kwargs)
            waiting.set()
            await release.wait()
            return ticket
        monkeypatch.setattr(governor, "acquire_write_slot", delayed)
        async def work():
            async with transaction(client) as tx:
                return await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"), PlacementIntent.after(PREDECESSOR))
        async with client._client:
            task = asyncio.create_task(work())
            await asyncio.wait_for(waiting.wait(), 5)
            await raise_global_dirty_barrier_async(client._coherence_paths(), reason_code="ambiguous_commit_outcome", transaction_id="other-task")
            release.set()
            with pytest.raises(CoherenceBarrierActiveError):
                await task
            assert account.llm_count == account.v1_count == account.list_count == 0
            assert client._insert_capability.snapshot().state == InsertCapabilityState.UNKNOWN
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["wfb", "rate"])
def test_shared_lane_errors_have_no_listing_fallback_or_capability_change(tmp_path, mode):
    from workflowy_mcp.models.errors import AccountWriteBlockedError
    async def run():
        account = Account(mode)
        client, governor, clock, _ = setup_client(tmp_path, account)
        async with client._client, transaction(client) as tx:
            with pytest.raises(AccountWriteBlockedError if mode == "wfb" else RateLimitError):
                await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"), PlacementIntent.after(PREDECESSOR))
            assert account.llm_count == 1 and account.v1_count == account.list_count == 0
            assert client._insert_capability.snapshot().state == InsertCapabilityState.UNKNOWN
            if mode == "rate":
                assert (await governor.snapshot())["governor"]["next_slot_at"] >= clock.value + 3
    asyncio.run(run())


@pytest.mark.parametrize("damage", ["id", "priority", "name", "duplicate", "tie", "wrong_parent", "placement"])
def test_raw_evidence_never_manufactures_identity(damage):
    baseline = tc._order(PARENT, [row(PREDECESSOR, "left", 100), row(TAIL, "right", 300)])
    addition = row(CREATED, "ours", 200)
    rows = [*baseline.rows, addition]
    if damage in ("id", "priority", "name"):
        addition.pop(damage)
    elif damage == "duplicate": rows.append(dict(addition))
    elif damage == "tie": addition["priority"] = 100
    elif damage == "wrong_parent": addition["parent_id"] = OTHER
    else: addition["priority"] = 400
    verdict = tc.classify_create_attempt(PARENT, baseline, {"recognized": True, "rows": rows}, "ours", None, PlacementIntent.after(PREDECESSOR))
    assert verdict.classification == tc.CreateClassification.AMBIGUOUS


def test_empty_baseline_malformed_envelope_and_legacy_default(tmp_path):
    async def run():
        account = Account("malformed", empty=True)
        client, _, _, _ = setup_client(tmp_path, account)
        async with client._client:
            nodes, total = await client.list_nodes(NodeListRequest(parentId=PARENT))
            assert nodes == [] and total == 0
            evidence = {}
            await client.list_nodes(NodeListRequest(parentId=PARENT), _listing_evidence=evidence)
            assert not evidence["recognized"]
            verdict = tc.classify_create_attempt(PARENT, tc._order(PARENT, []), evidence, "ours", None, PlacementIntent.bottom())
            assert verdict.classification == tc.CreateClassification.AMBIGUOUS
    asyncio.run(run())


def test_foreign_and_inactive_hold_cannot_supply_baseline(tmp_path):
    async def run():
        account = Account()
        client, _, _, _ = setup_client(tmp_path, account)
        async with client._client:
            async with transaction(client) as tx:
                grant = tx.held_region
            with pytest.raises(CacheViewError, match="active"):
                await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"), PlacementIntent.after(PREDECESSOR))
            assert not account.calls and not grant.is_active
    asyncio.run(run())


def test_dirty_baseline_and_patch_failure_preserve_verified_result(tmp_path, monkeypatch):
    async def run():
        account = Account()
        client, _, _, _ = setup_client(tmp_path, account, dirty=True)
        def failed(*args): raise RuntimeError("publish unavailable")
        monkeypatch.setattr(client, "_apply_create_to_nodes_export_cache", failed)
        async with client._client, transaction(client) as tx:
            result = await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"), PlacementIntent.after(PREDECESSOR))
            assert result.created_ids == (CREATED,)
            assert account.list_count == 2 and account.llm_count == 1
            assert PARENT in client._capture_view_and_dirty()[1]
    asyncio.run(run())


def test_real_coalescer_old_cut_survives_then_fresh_recovery_heals(tmp_path, monkeypatch):
    from workflowy_mcp import server
    from workflowy_mcp.coherence.refresh_authority import run_full_refresh
    from coherence_harness import RecordedSleep, s02_make_export
    async def run():
        account = Account("two")
        client, _, _, _ = setup_client(tmp_path, account)
        fetching, release = asyncio.Event(), asyncio.Event()
        outcomes, demands = [], []
        async def refresh(*, refresh_kind="system", require_new_fetch=False):
            demands.append((refresh_kind, require_new_fetch))
            async def fetch():
                if len(demands) == 1:
                    fetching.set()
                    await release.wait()
                return s02_make_export([row(PARENT, "parent", 100, parent=None), *account.rows])
            outcome = await run_full_refresh(paths=client._coherence_paths(), fetch=fetch,
                refresh_kind=refresh_kind, require_new_fetch=require_new_fetch, settle_seconds=0,
                snapshot_dir=tmp_path / "snapshots", sleep=RecordedSleep())
            outcomes.append(outcome)
            return {"success": True}
        async def noop(*args, **kwargs): pass
        monkeypatch.setattr(client, "refresh_nodes_export_cache", refresh)
        monkeypatch.setattr(server, "get_client", lambda: client)
        monkeypatch.setattr(server, "_emit_nodes_export_cache_status", noop)
        monkeypatch.setattr(server, "_send_ws_json_best_effort", noop)
        monkeypatch.setattr(server, "_nodes_export_refresh_lock", asyncio.Lock())
        monkeypatch.setattr(server, "_nodes_export_refresh_idle_event", asyncio.Event())
        for name, value in {"_nodes_export_refresh_task": None, "_nodes_export_refresh_state": "idle",
                "_nodes_export_refresh_rerun_requested": False, "_nodes_export_refresh_pending_reasons": [],
                "_nodes_export_refresh_pending_kinds": [], "_nodes_export_refresh_pending_new_fetch": False,
                "_nodes_export_refresh_pending_final_batches": {}}.items():
            monkeypatch.setattr(server, name, value)
        async with client._client:
            await server._request_nodes_export_cache_refresh_async("old cut", source="n03-test")
            worker = server._nodes_export_refresh_task
            await asyncio.wait_for(fetching.wait(), 5)
            try:
                async with transaction(client) as tx:
                    with pytest.raises(CoherenceBarrierActiveError):
                        await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"), PlacementIntent.after(PREDECESSOR))
                    status = await hard_stop_state(client._coherence_paths())
                    assert status.hard_dirty
                    from workflowy_mcp.coherence.read_advisory import coherence_advisory_payload
                    advisory = coherence_advisory_payload(status)["coherence_advisory"]
                    assert "system.cache.refresh" in advisory["message"]
                    assert advisory["reason_code"] == "ambiguous_commit_outcome"
                    assert server._nodes_export_refresh_rerun_requested
                    assert server._nodes_export_refresh_pending_new_fetch
            finally:
                release.set()
                await worker
            assert len(outcomes) == 2
            assert not outcomes[0].hard_barrier_cleared
            assert outcomes[1].hard_barrier_cleared
            assert demands == [("system", False), ("recovery", True)]
            assert not (await hard_stop_state(client._coherence_paths())).hard_dirty
    asyncio.run(run())


def test_identical_daemon_creates_serialize_on_real_parent_region(tmp_path):
    async def run():
        account = Account("cancel_committed")
        client, _, _, _ = setup_client(tmp_path, account)
        async def work():
            async with transaction(client) as tx:
                result = await tx.create(NodeCreateRequest(parent_id=PARENT, name="same"), PlacementIntent.after(PREDECESSOR))
                await tx.conclude()
                return result
        async with client._client:
            first = create_isolated_context_task(work())
            await asyncio.wait_for(account.entered.wait(), 5)
            second = create_isolated_context_task(work())
            await asyncio.sleep(0)
            assert account.llm_count == 1
            account.release.set()
            results = await asyncio.gather(first, second)
            assert {r.created_ids[0] for r in results} == {CREATED, OTHER}
            assert account.llm_count + account.v1_count == 2
            assert len(account.ids) == len(set(account.ids)) == 2
    asyncio.run(run())


@pytest.mark.parametrize("parent", [None, "inbox"])
def test_special_parent_uses_v1_without_capability_probe(tmp_path, parent):
    from workflowy_mcp.mutation_lease_governance import ReservedMutationParent
    async def run():
        rows, sends = [], []
        async def server(request):
            if request.method == "GET": return httpx.Response(200, json=rows)
            sends.append(request.url.path)
            body = json.loads(request.content)
            rows.append(row(CREATED, html.unescape(body["name"]), 100, parent=parent))
            return httpx.Response(200, json={"item_id": CREATED})
        client, _, _, _ = setup_client(tmp_path, server_account := Account())
        await client._client.aclose()
        client._client = httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(server))
        reserved = ReservedMutationParent.ROOT if parent is None else ReservedMutationParent.INBOX
        async with client._client, cache_operation_boundary(client, "special-parent"):
            async with mutation_region_locks(client=client, operation_label="special-parent", region_factory=lambda s: (build_region_child_set(reserved, cache_by_id=s.nodes_by_id),)) as grant:
                tx = tc.TransitionCreateTransaction(client, parent, grant)
                result = await tx.create(NodeCreateRequest(parent_id=parent, name="special"), PlacementIntent.bottom())
                assert result.transport == "v1" and result.created_ids == (CREATED,)
                assert client._insert_capability.snapshot().state == InsertCapabilityState.UNKNOWN
                assert sends and not any("llm" in path for path in sends)
    asyncio.run(run())


def test_unpopulated_cache_after_hold_keeps_verified_uuid_and_order(tmp_path):
    async def run():
        account = Account()
        client, _, _, _ = setup_client(tmp_path, account)
        async with client._client, transaction(client) as tx:
            from workflowy_mcp.coherence.cache_view import unpopulated_cache_view
            client._cache_view_publisher.publish(unpopulated_cache_view())
            result = await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"), PlacementIntent.after(PREDECESSOR))
            assert result.created_ids == (CREATED,)
            assert result.order_witness.ordered_child_ids == (PREDECESSOR, CREATED, TAIL)
            assert account.llm_count == 1 and account.v1_count == 0
    asyncio.run(run())


@pytest.mark.parametrize("raw", [False, True])
def test_cancel_before_send_has_no_listing_dirt_or_barrier(tmp_path, raw):
    async def run():
        account = Account()
        client, _, _, _ = setup_client(tmp_path, account)
        async def work():
            with core.operation_cancel_scope(lambda: True):
                async with transaction(client) as tx:
                    await tx.create(NodeCreateRequest(parent_id=PARENT, name="never"), PlacementIntent.after(PREDECESSOR))
        async with client._client:
            if raw:
                task = asyncio.create_task(work())
                task.cancel()
                with pytest.raises(asyncio.CancelledError): await task
            else:
                with pytest.raises(OperationCancelledError): await work()
            assert not account.calls
            assert not client._capture_view_and_dirty()[1]
            assert not (await hard_stop_state(client._coherence_paths())).hard_dirty
    asyncio.run(run())


def test_empty_parent_malformed_post_listing_raises_after_one_v1(tmp_path, recovery):
    async def run():
        account = Account("malformed", empty=True)
        client, _, _, _ = setup_client(tmp_path, account)
        async with client._client, transaction(client) as tx:
            with pytest.raises(CoherenceBarrierActiveError):
                await tx.create(NodeCreateRequest(parent_id=PARENT, name="uncertain"), PlacementIntent.bottom())
            assert account.v1_count == account.list_count == 1 and not account.llm_count
            assert recovery == ["fresh recovery scheduled"]
    asyncio.run(run())


def test_gui_dirt_after_old_cut_survives_until_fresh_fetch(tmp_path):
    from coherence_harness import RecordedSleep, s02_make_export
    from workflowy_mcp.coherence.refresh_authority import run_full_refresh
    async def run():
        account = Account("gui")
        client, _, _, _ = setup_client(tmp_path, account)
        started, release = asyncio.Event(), asyncio.Event()
        async def fetch():
            started.set()
            await release.wait()
            return s02_make_export([row(PARENT, "parent", 100, parent=None), *account.rows])
        args = dict(paths=client._coherence_paths(), fetch=fetch, settle_seconds=0,
                    snapshot_dir=tmp_path / "snapshots", sleep=RecordedSleep())
        async with client._client:
            old = asyncio.create_task(run_full_refresh(**args))
            await asyncio.wait_for(started.wait(), 5)
            try:
                async with transaction(client) as tx:
                    await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"), PlacementIntent.after(PREDECESSOR))
            finally:
                release.set()
                await old
            dirt = read_external_dirt(client._coherence_paths())
            assert dirt.active and dirt.generation == 1
            await run_full_refresh(**args, require_new_fetch=True)
            assert not read_external_dirt(client._coherence_paths()).active
    asyncio.run(run())
