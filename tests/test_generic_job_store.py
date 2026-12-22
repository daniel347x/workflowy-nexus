"""Generic UUID jobs: terminal durability inside the admitted child and lazy history."""
from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest

from workflowy_mcp import daemon_lifecycle as lifecycle, generic_jobs as jobs, invocations as inv, server


@pytest.fixture(autouse=True)
def private_jobs(monkeypatch, tmp_path):
    lifecycle.set_active_lifecycle(None)
    monkeypatch.setattr(server, "_jobs", {})
    monkeypatch.setattr(server, "_get_carto_jobs_base_dir", lambda: str(tmp_path))
    monkeypatch.setattr(jobs, "storage_identity", lambda: (tmp_path, "account", "old"))
    monkeypatch.setattr(server, "get_client", lambda: object())
    from workflowy_mcp.coherence import operation_cache, admission
    @asynccontextmanager
    async def boundary(*a, **kw):
        yield
    async def admit(*a, **kw):
        pass
    monkeypatch.setattr(operation_cache, "cache_operation_boundary", boundary)
    monkeypatch.setattr(admission, "require_coherence_mutation_admission", admit)
    fault = os.environ.get("D4_TEST_MUTATION")
    if fault == "counter_job_ids":
        monkeypatch.setattr(jobs, "new_generic_job_id", lambda kind: kind + "-1")
    elif fault == "no_job_record":
        async def forget(*args):
            pass
        monkeypatch.setattr(jobs.GenericJobStore, "write", forget)
    yield
    lifecycle.set_active_lifecycle(None)


def test_ids_unique_across_stores_and_instances():
    seen = set()
    for _ in range(2):  # independent incarnations have no shared counter
        for kind in ("etch", "tag-purge", "slice-group-purge", "merge"):
            for _ in range(50):
                job_id = jobs.new_generic_job_id(kind)
                assert re.fullmatch(re.escape(kind) + r"-[0-9a-f]{32}", job_id)
                assert job_id not in seen
                seen.add(job_id)


@pytest.mark.parametrize("kind", ["etch", "purge", "merge"])
def test_runner_persists_each_state_and_full_terminal_answer(tmp_path, monkeypatch, kind):
    async def run():
        ctl = lifecycle.DaemonLifecycle()
        ctl.start()
        lifecycle.set_active_lifecycle(ctl)
        states = []
        original = jobs.GenericJobStore.write
        async def observed(self, job):
            states.append(job["status"])
            await original(self, job)
            assert ctl._current_token() is not None
        monkeypatch.setattr(jobs.GenericJobStore, "write", observed)
        async def work(job_id):
            return {"success": True, "ledger": [{"handle": "created"}], "job_id": job_id}
        launch = await server._start_background_job(kind, {"private": "never persist"}, work)
        jid = launch["job_id"]
        # The initial record is already on disk when the launch is answered.
        assert (tmp_path / ".generic-jobs" / f"{jid}.json").exists()
        await server._jobs[jid]["_task"]
        await ctl.join_work()
        assert states == ["pending", "running", "completed"]
        path = tmp_path / ".generic-jobs" / f"{jid}.json"
        record = json.loads(path.read_text())
        assert record["result"]["ledger"] == [{"handle": "created"}]
        assert record["account_scope"] == "account" and record["instance_id"] == "old"
        assert "payload" not in record and not any(field.startswith("_") for field in record)
        assert "never persist" not in path.read_text()
        # Discard all live state. Exact-id status uses the reopened store,
        # never the Cartographer scan or another new job.
        server._jobs.clear()
        monkeypatch.setattr(jobs, "storage_identity", lambda: (tmp_path, "account", "successor"))
        result = await server._system_job_status_impl(jid, view="detail")
        assert result["status"] == "completed" and result["result"] == record["result"]
        assert result["job_id"] == jid
        cancelled = await server._system_job_cancel_impl(jid)
        assert not cancelled["success"] and cancelled["status"] == "completed"
    asyncio.run(run())


def test_foreign_nonterminal_projection_is_lazy_no_rewrite_or_resume(tmp_path):
    async def run():
        old = jobs.GenericJobStore(tmp_path, "account", "old")
        jid = jobs.new_generic_job_id("etch")
        await old.write({"job_id": jid, "kind": "etch", "status": "running", "result": {"partial": ["keep"]}})
        before = old.path(jid).read_bytes()
        new = jobs.GenericJobStore(tmp_path, "account", "new")
        record = await new.lookup(jid)
        assert record["status"] == "failed" and record["error_kind"] == "daemon_restarted"
        assert record["outcome"] == "unknown" and record["recovery"] == "reconcile"
        assert record["result"] == {"partial": ["keep"]}
        assert before == old.path(jid).read_bytes()
        assert (await old.lookup(jid))["status"] == "running"
        assert await jobs.GenericJobStore(tmp_path, "other-account", "new").lookup(jid) is None
    asyncio.run(run())


@pytest.mark.parametrize("early", [True, False])
def test_cancel_before_or_during_runner_records_cancelled(tmp_path, monkeypatch, early):
    async def run():
        began = asyncio.Event()
        called = []
        states = []
        original_write = jobs.GenericJobStore.write
        async def observe(store, job):
            states.append(job["status"])
            return await original_write(store, job)
        monkeypatch.setattr(jobs.GenericJobStore, "write", observe)
        async def work(jid):
            called.append(jid)
            began.set()
            await asyncio.Event().wait()
        if early:
            from workflowy_mcp.coherence import operation_cache
            release, scheduled = asyncio.Event(), asyncio.Event()
            real_spawn = operation_cache.create_isolated_context_task
            def held(coro, *, name=None):
                async def body():
                    await release.wait()
                    return await coro
                task = real_spawn(body(), name=name)
                scheduled.set()
                return task
            monkeypatch.setattr(operation_cache, "create_isolated_context_task", held)
            launch = asyncio.create_task(server._start_background_job("etch", {}, work))
            await asyncio.wait_for(scheduled.wait(), 15)
            jid = next(iter(server._jobs))
        else:
            ack = await server._start_background_job("etch", {}, work)
            jid = ack["job_id"]
            await asyncio.wait_for(began.wait(), 15)
        result = await server._system_job_cancel_impl(jid)
        assert result["status"] == "cancelling"
        if early:
            release.set()
            assert (await asyncio.wait_for(launch, 15))["job_id"] == jid
        await server._jobs[jid]["_task"]
        stored = await jobs.generic_job_store().lookup(jid)
        assert stored["status"] == "cancelled" and stored["finished_at"]
        assert states[-2:] == ["cancelling", "cancelled"]
        if early:
            assert not called
    asyncio.run(run())


def test_failed_result_and_exception_are_retained_with_partial_ledgers(tmp_path):
    async def run():
        async def partial(jid):
            return {"success": False, "ledger": [{"created": "keep"}], "error": "failed after a prefix"}
        async def fail(jid):
            raise ValueError("ordinary failure")
        for work in (partial, fail):
            ack = await server._start_background_job("purge", {}, work)
            jid = ack["job_id"]
            await server._jobs[jid]["_task"]
            stored = await jobs.generic_job_store().lookup(jid)
            assert stored["status"] == "failed"
            if work is partial:
                assert stored["result"]["ledger"] == [{"created": "keep"}]
            else:
                assert "ordinary failure" in stored["error"]
    asyncio.run(run())


def test_job_terminal_write_holds_admitted_child(tmp_path, monkeypatch):
    async def run():
        ctl = lifecycle.DaemonLifecycle()
        ctl.start()
        lifecycle.set_active_lifecycle(ctl)
        writing, release = asyncio.Event(), asyncio.Event()
        original = jobs.GenericJobStore.write
        async def block(self, job):
            if job["status"] == "completed":
                writing.set()
                await release.wait()
            return await original(self, job)
        monkeypatch.setattr(jobs.GenericJobStore, "write", block)
        async def work(jid):
            return {"success": True}
        ack = await server._start_background_job("merge", {}, work)
        await asyncio.wait_for(writing.wait(), 15)
        ctl._set_phase("draining")
        join = asyncio.create_task(ctl.join_work())
        await asyncio.sleep(0)
        assert not join.done() and ctl._tokens
        # Work is finished even though its final publication is still joined.
        # A second cancel must not replace the real terminal state with a
        # new cancelling flag or interrupt that publication.
        cancel = await server._system_job_cancel_impl(ack["job_id"])
        assert not cancel["success"] and server._jobs[ack["job_id"]]["status"] == "completed"
        release.set()
        await asyncio.wait_for(join, 15)
        assert (await jobs.generic_job_store().lookup(ack["job_id"]))["status"] == "completed"
    asyncio.run(run())


def test_keyed_async_launch_replays_one_job_and_retains_origin(tmp_path):
    from fastmcp import FastMCP
    async def run():
        ctl = lifecycle.DaemonLifecycle()
        ctl.start()
        lifecycle.set_active_lifecycle(ctl)
        store = inv.InvocationStore(tmp_path, "account", "old")
        app = FastMCP("async", middleware=[inv.InvocationLookupMiddleware(store, read_safe=lambda *a: False),
                                           lifecycle.DaemonLifecycleMiddleware(), inv.InvocationRetentionMiddleware()])
        calls = []
        @app.tool
        async def node(verb: str, params: dict | None = None):
            async def work(jid):
                calls.append(jid)
                return {"success": True, "created": "one"}
            return await server._start_background_job("etch", {}, work)
        invocation = "nxi1-" + str(uuid4())
        arguments = {"verb": "etch", "params": {"_nexus": {"protocol": 1, "invocation_id": invocation, "intent": "invoke"}}}
        first = await app.call_tool("node", arguments)
        jid = first.structured_content["job_id"]
        await ctl.join_work()
        server._jobs.clear()
        # New lookup, no memory receipt and no job task.
        app.middleware[0] = inv.InvocationLookupMiddleware(inv.InvocationStore(tmp_path, "account", "new"), read_safe=lambda *a: False)
        arguments["params"]["_nexus"]["intent"] = "recover"
        replay = await app.call_tool("node", arguments)
        assert replay.structured_content == first.structured_content
        assert calls == [jid]
        stored = await jobs.generic_job_store().lookup(jid)
        assert stored["invocation_id"] == invocation and stored["result"]["created"] == "one"
    asyncio.run(run())
