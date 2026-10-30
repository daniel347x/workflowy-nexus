"""I1-T4 / O2: pre-swap seeds and claim-owned worker lifetime/order."""
import asyncio
import contextvars
from pathlib import Path
import threading
import gc
import weakref

import pytest

from workflowy_mcp import cache_index as ci
from workflowy_mcp.coherence import refresh_authority as ra
from workflowy_mcp.coherence.errors import CacheViewError
from test_carried_index import equivalent, isolated_registry, rows, view
from test_coherence_s03_transition_cow import _make_client, _seed_lineage
from coherence_harness import s02_node, s02_make_export


def client_fixture(tmp_path, monkeypatch):
    client, _jobs, snapshots = _make_client(tmp_path, monkeypatch)
    _seed_lineage(client, snapshots)
    assert client._load_nodes_export_cache_from_disk()
    async def fetch(*a, **kw):
        return s02_make_export([s02_node("A", name="downloaded"), s02_node("B", name="child", parent_id="A")])
    monkeypatch.setattr("workflowy_mcp.client.api_client_etch.fetch_nodes_export_uncached", fetch)
    return client


def seeded(v):
    for name in ci._FAMILIES:
        assert ci.installed_facts(v, name) is not None, name
    equivalent(v)


def test_warm_seed_empty_context_before_swap_and_never_inside_mutex(tmp_path, monkeypatch):
    seen = []
    loop_thread = threading.get_ident()
    marker = contextvars.ContextVar("seed test", default="empty")
    marker.set("caller")
    original = ci._seed_data
    def worker(*args):
        seen.append((threading.get_ident(), marker.get()))
        return original(*args)
    monkeypatch.setattr(ci, "_seed_data", worker)
    client = client_fixture(tmp_path, monkeypatch)
    v = client._cache_view_publisher.capture()
    seeded(v)
    assert seen and all(thread != loop_thread and context == "empty" for thread, context in seen)
    assert ci._PENDING_STAGE is None
    assert all(spec.counters["seeds_installed"] >= 1 for spec in ci._FAMILIES.values())


@pytest.mark.parametrize("kind", ["full_refresh", "compat_patch"])
def test_claim_owners_prepare_before_terminal_write_and_seed_before_swap(tmp_path, monkeypatch, kind):
    client = client_fixture(tmp_path, monkeypatch)
    events = []
    original_status = ra._write_claim_status
    async def status(paths, claim, state, **kw):
        if state == "completed":
            assert ci._PENDING_STAGE is not None
            events.append("terminal-claim")
        return await original_status(paths, claim, state, **kw)
    monkeypatch.setattr(ra, "_write_claim_status", status)
    publisher = client._cache_view_publisher
    original_publish = publisher.publish_with_commit
    def publish(offer, **kw):
        assert ci._PENDING_STAGE is None
        seeded(offer)
        events.append("local-swap")
        return original_publish(offer, **kw)
    monkeypatch.setattr(publisher, "publish_with_commit", publish)
    async def scenario():
        if kind == "full_refresh":
            result = await client.refresh_nodes_export_cache(settle_seconds=0, require_new_fetch=True)
            assert result["final_publication_receipt"]["adopted"]
        else:
            result = await client.patch_nodes_export_snapshot_on_disk([{"id": "A", "note": "compat"}])
            assert result["success"]
    asyncio.run(scenario())
    assert events == ["terminal-claim", "local-swap"]
    assert ci._PENDING_STAGE is None


def test_seed_shares_value_diff_and_reordering_refresh_equivalence(monkeypatch):
    base = view(rows())
    equivalent(base)
    payload = {"nodes": [dict(record) for record in reversed(base.nodes_export["nodes"])]}
    calls = []
    original = ci.value_diff
    def counted(*args):
        result = original(*args)
        calls.append(result)
        return result
    monkeypatch.setattr(ci, "value_diff", counted)
    async def scenario():
        await ci.prepare_lineage_seed(payload)
        assert ci._PENDING_STAGE.payload is payload
        after = view(payload["nodes"], epoch=2)
        ci.install_lineage_seed(payload, after, "full_refresh")
        seeded(after)
        ci.install_lineage_seed(payload, after, "full_refresh")
        assert all(spec.counters["seeds_installed"] == 1 for spec in ci._FAMILIES.values())
    asyncio.run(scenario())
    assert len(calls) == 1
    assert not calls[0].replaced and calls[0].reordered


def test_stage_uses_payload_is_not_equal_content_or_recycled_id():
    payload = {"nodes": rows()}
    async def scenario():
        await ci.prepare_lineage_seed(payload)
        equal = {"nodes": list(payload["nodes"])}
        other = view(equal["nodes"])
        ci.install_lineage_seed(equal, other, "full_refresh")
        assert ci._PENDING_STAGE.payload is payload
        assert ci.installed_facts(other, "sizes") is None
        ci.drop_lineage_seed(equal)
        assert ci._PENDING_STAGE.payload is payload
        ci.drop_lineage_seed(payload)
        assert ci._PENDING_STAGE is None
    asyncio.run(scenario())


def test_reordering_refresh_preserves_siblings_but_updates_account_rank_order():
    original = [{"id": "r"}, {"id": "p", "parent_id": "r"}, {"id": "q", "parent_id": "r"},
                {"id": "a", "parent_id": "p"}, {"id": "b", "parent_id": "q"},
                {"id": "c", "parent_id": "p"}, {"id": "bridge-appended", "parent_id": "q", "priority": 2}]
    base = view(original)
    equivalent(base)
    export = [original[i] for i in (0, 1, 3, 5, 2, 4, 6)]
    target = view([dict(row) for row in export], epoch=2)
    changes = ci.value_diff(base, target)
    assert changes.reordered and not changes.replaced and not changes.order_changed
    async def scenario():
        payload = {"nodes": [dict(row) for row in export]}
        await ci.prepare_lineage_seed(payload)
        ci.install_lineage_seed(payload, target, "full_refresh")
        equivalent(target)
        topo = ci.index_facts(target, ci.TOPOLOGY)
        assert topo.owned_children() == ci.index_facts(base, ci.TOPOLOGY).owned_children()
        assert tuple(sorted(topo.source_ranks, key=topo.source_ranks.__getitem__)) == tuple(row["id"] for row in export)
        # A row first seen at the export precedes an earlier bridge append.
        later_payload = {"nodes": [*export[:4], {"id": "first-at-refresh", "parent_id": "q", "priority": 1}, *export[4:]]}
        await ci.prepare_lineage_seed(later_payload)
        later = view(later_payload["nodes"], epoch=3)
        ci.install_lineage_seed(later_payload, later, "full_refresh")
        equivalent(later)
        topo = ci.index_facts(later, ci.TOPOLOGY)
        assert topo.source_ranks["first-at-refresh"] < topo.source_ranks["bridge-appended"]
    asyncio.run(scenario())


def test_losing_cas_merged_offer_dies_and_winner_carries_from_seeded_offer(tmp_path, monkeypatch):
    client = client_fixture(tmp_path, monkeypatch)
    from test_coherence_s03_transition_cow import _node_model
    client._apply_update_to_nodes_export_cache(_node_model("B", name="own sparse write"))
    before = client._cache_view_publisher.capture()
    equivalent(before)
    payload = {"nodes": [dict(record) for record in before.nodes_export["nodes"]]}
    payload["nodes"][1]["name"] = "beta"
    publisher = client._cache_view_publisher
    publish, attempts = publisher.publish_with_commit, []
    def lose_once(offer, **kwargs):
        attempts.append(weakref.ref(offer))
        if len(attempts) == 1:
            raise CacheViewError("planted losing attempt")
        return publish(offer, **kwargs)
    monkeypatch.setattr(publisher, "publish_with_commit", lose_once)
    async def scenario():
        await ci.prepare_lineage_seed(payload)
        winner = client._publish_lineage_view(payload, epoch_number=before.epoch_number + 1, epoch_id="c" * 32,
                                              adopted_sequence=0, snapshot_timestamp="now",
                                              account_scope_id=client._safe_account_scope_id(),
                                              ownership="transferred", publication_kind="full_refresh")
        assert winner.nodes_by_id["B"]["name"] == "own sparse write"
        equivalent(winner)
    asyncio.run(scenario())
    gc.collect()
    assert len(attempts) == 2 and attempts[0]() is None and attempts[1]() is publisher.capture()
    assert ci._PENDING_STAGE is None


def test_failed_preparer_publishes_correct_unseeded_view(tmp_path, monkeypatch, caplog):
    client = client_fixture(tmp_path, monkeypatch)
    def broken(*args):
        raise RuntimeError("planted seed failure")
    monkeypatch.setattr(ci, "_seed_data", broken)
    result = asyncio.run(client.refresh_nodes_export_cache(settle_seconds=0))
    assert result["success"]
    v = client._cache_view_publisher.capture()
    assert ci.installed_facts(v, "sizes") is None and ci._PENDING_STAGE is None
    equivalent(v)
    assert "preparer failed" in caplog.text


@pytest.mark.parametrize("kind", ["full_refresh", "compat_patch"])
@pytest.mark.parametrize("where", ["preparer", "contended-terminal"])
def test_cancellation_joins_worker_or_contended_terminal_and_drops_stage(tmp_path, monkeypatch, kind, where):
    client = client_fixture(tmp_path, monkeypatch)
    async def scenario():
        staged, lock_acquired = asyncio.Event(), asyncio.Event()
        release_lock = asyncio.Event()
        worker_entered, worker_release, worker_exited = threading.Event(), threading.Event(), threading.Event()
        locker = None
        original_prepare, original_worker = ci.prepare_lineage_seed, ci._seed_data
        async def hold_lock():
            async with ra.coherence_lock_async(client._coherence_paths()):
                lock_acquired.set()
                await release_lock.wait()
        async def prepare(payload):
            nonlocal locker
            await original_prepare(payload)
            staged.set()
            if where == "contended-terminal":
                locker = asyncio.create_task(hold_lock())
                await lock_acquired.wait()
        def worker(*args):
            worker_entered.set()
            try:
                assert worker_release.wait(10)
                return original_worker(*args)
            finally:
                worker_exited.set()
        monkeypatch.setattr(ci, "prepare_lineage_seed", prepare)
        if where == "preparer":
            monkeypatch.setattr(ci, "_seed_data", worker)
        command = client.refresh_nodes_export_cache(settle_seconds=0) if kind == "full_refresh" else client.patch_nodes_export_snapshot_on_disk([{"id": "A", "name": "patch"}])
        owner = asyncio.create_task(command)
        if where == "preparer":
            assert await asyncio.to_thread(worker_entered.wait, 10)
        else:
            await staged.wait()
            await lock_acquired.wait()
            await asyncio.sleep(0)
            assert ci._PENDING_STAGE is not None
        owner.cancel()
        await asyncio.sleep(0)
        if where == "preparer":
            assert not owner.done()  # exact executor future is still joined
            worker_release.set()
        else:
            assert ci._PENDING_STAGE is None  # drop precedes failed-claim await
            release_lock.set()
        with pytest.raises(asyncio.CancelledError):
            await owner
        if locker:
            await locker
        if where == "preparer":
            assert worker_exited.is_set()
        assert ci._PENDING_STAGE is None
        assert ra._read_publication_record(client._coherence_paths()).is_terminal
    asyncio.run(scenario())


def test_cas_exhaustion_drops_pending_stage(tmp_path, monkeypatch):
    client = client_fixture(tmp_path, monkeypatch)
    def lose(*args, **kwargs):
        raise CacheViewError("planted CAS loss")
    monkeypatch.setattr(client._cache_view_publisher, "publish_with_commit", lose)
    with pytest.raises(CacheViewError, match="publication raced"):
        asyncio.run(client.refresh_nodes_export_cache(settle_seconds=0))
    assert ci._PENDING_STAGE is None


@pytest.mark.parametrize("returned", ["equal", "regression"])
def test_nonpublication_returns_install_nothing_and_callers_drop_stage(tmp_path, monkeypatch, returned):
    client = client_fixture(tmp_path, monkeypatch)
    current = client._cache_view_publisher.capture()
    original = client._publish_lineage_view
    current = original({"nodes": [dict(row) for row in current.nodes_export["nodes"]]},
                       epoch_number=10, epoch_id="a" * 32, adopted_sequence=0,
                       snapshot_timestamp="now", account_scope_id=client._safe_account_scope_id(), publication_kind="test")
    equivalent(current)
    installed = {name: spec.counters["seeds_installed"] for name, spec in ci._FAMILIES.items()}
    if returned == "equal":
        def equal(payload, **kwargs):
            kwargs.update(epoch_number=current.epoch_number, epoch_id=current.epoch_id, adopted_sequence=current.adopted_sequence)
            return original(payload, **kwargs)
        monkeypatch.setattr(client, "_publish_lineage_view", equal)
    asyncio.run(client.refresh_nodes_export_cache(settle_seconds=0))
    assert client._cache_view_publisher.capture() is current
    assert ci._PENDING_STAGE is None
    assert installed == {name: spec.counters["seeds_installed"] for name, spec in ci._FAMILIES.items()}


def test_full_refresh_worker_inherits_foreign_carto_owner_but_seed_is_installed(tmp_path, monkeypatch, caplog):
    from workflowy_mcp import carto_job_runtime as runtime
    from workflowy_mcp.coherence.operation_cache import create_isolated_context_task
    client = client_fixture(tmp_path, monkeypatch)
    installed = {name: spec.counters["seeds_installed"] for name, spec in ci._FAMILIES.items()}
    async def scenario():
        control = runtime.CartoJobControl(task=asyncio.current_task())
        context = runtime.CartoJobContext(Path("job.json"), Path("."), None, control)
        with runtime.carto_job_scope(context):
            async def final_delivery():
                assert runtime.current_carto_job_context() is context
                assert asyncio.current_task() is not control.task
                return await client.refresh_nodes_export_cache(settle_seconds=0, require_new_fetch=True)
            result = await create_isolated_context_task(final_delivery())
        assert result["final_publication_receipt"]["adopted"]
        seeded(client._cache_view_publisher.capture())
    asyncio.run(scenario())
    assert all(spec.counters["seeds_installed"] == installed[name] + 1 for name, spec in ci._FAMILIES.items())
    assert "preparer failed" not in caplog.text


def test_bad_cells_seed_and_warm_start_without_failing_unrelated_reads(tmp_path, monkeypatch):
    from workflowy_mcp.dock_peek_metrics import build_dock_peek_index
    from test_cache_metrics import pinned
    client = client_fixture(tmp_path, monkeypatch)
    payload = {"nodes": [{"id": "good", "name": "good"}, {"id": "cycle", "parent_id": "cycle"},
                         {"id": "bad", "note": "\ud800"}]}
    # None is the real warm-start kind; the same one-statement seam joins it.
    result = client._publish_lineage_view(payload, epoch_number=10, epoch_id="d" * 32, adopted_sequence=0,
                                          snapshot_timestamp="now", account_scope_id=client._safe_account_scope_id(), ownership="transferred")
    seeded(result)
    with pinned(result) as nodes:
        assert build_dock_peek_index(nodes, "good")[1]["good"]["self_bytes"] == 4
        with pytest.raises(ValueError, match="Cycle in Dock peek source topology at 'cycle'"):
            build_dock_peek_index(nodes, "cycle")
        with pytest.raises(UnicodeEncodeError):
            build_dock_peek_index(nodes, "bad")
