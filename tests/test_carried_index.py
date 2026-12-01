"""I1: endpoint carry equivalence, registry identity and deferred cells.

These synthetic fixtures are independent of the real-snapshot measurement.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextvars
import gc
import random
import threading
import weakref

import pytest

from workflowy_mcp import cache_index as ci
from workflowy_mcp.coherence.cache_view import CacheView, unpopulated_cache_view
from workflowy_mcp.dock_peek_metrics import build_dock_peek_index
from test_cache_metrics import pinned, legacy_index


@pytest.fixture(autouse=True)
def isolated_registry():
    saved = dict(ci._FAMILIES)
    ci._PENDING_STAGE = None
    ci._ENTRIES.clear()
    for family in saved.values():
        family.base = None
        family.augmented_base = None
        family.counters = dict.fromkeys(family.counters, 0)
    yield
    ci._PENDING_STAGE = None
    ci._ENTRIES.clear()
    ci._FAMILIES.clear()
    ci._FAMILIES.update(saved)
    for family in saved.values():
        family.base = None
        family.augmented_base = None


def view(rows, epoch=1):
    return CacheView.build(nodes_export={"nodes": rows}, epoch_number=epoch,
                          epoch_id=f"e{epoch}", adopted_sequence=0, ownership="transferred")


def fresh(v, family, memo=None):
    memo = {} if memo is None else memo
    if family not in memo:
        spec = ci._FAMILIES[family]
        memo[family] = spec.build(v, {dep: fresh(v, dep, memo) for dep in spec.depends})
    return memo[family]


def canonical(family, facts):
    if family == ci.TOPOLOGY:
        return (facts.owned_children(), dict(facts.parents),
                tuple(sorted(facts.source_ranks, key=facts.source_ranks.__getitem__)),
                dict(facts.raw_children), dict(facts.unresolved_parents))
    if family == "sizes":
        return {uid: cell.metrics() for uid, cell in facts.items()}
    if family == "identity":
        return (facts.owned_collisions(), dict(facts.ap_cores), dict(facts.normalized_ids), dict(facts.membership))
    if family == "symbols":
        from test_i3_symbol_carry import canonical_symbols
        return canonical_symbols(facts)
    return dict(facts)


def equivalent(v):
    # I2's registered reader variants participate in the same endpoint and
    # CI-PATHS oracle, not merely the original four I1 families.
    for family in ci._FAMILIES:
        assert canonical(family, ci.index_facts(v, family)) == canonical(family, fresh(v, family)), family


def rows():
    return [{"id": "root", "name": "[ap:ROOT] Root"},
            {"id": "other", "name": "Other"},
            *({"id": f"n{i:03}", "parent_id": "root" if i < 8 else f"n{i % 8:03}",
               "name": f"Node {i}", "note": "é📊", "priority": i % 3} for i in range(100)),
            {"id": "abcdef01-1111-4111-8111-111111111111", "parent_id": "root", "name": "[ap:ABC] A"},
            {"id": "abcdef01-2222-4222-8222-222222222222", "parent_id": "root", "name": "[ap:ABC] B"}]


@pytest.mark.parametrize("mutation", range(1, 9))
def test_rm1_rm8_endpoint_equivalence(mutation):
    before = view(rows())
    equivalent(before)
    changed = list(before.nodes_export["nodes"])
    if mutation in (1, 6):
        changed[2] = {**changed[2], "note": "AST_QUALNAME: mapped\n" + "growth 📊" * 600}
    elif mutation == 2:
        changed[2] = {**changed[2], "priority": -1}
    elif mutation == 3:
        changed[2] = {**changed[2], "parent_id": "other"}
    elif mutation == 4:
        changed.extend({"id": f"added{i}", "parent_id": "root", "name": "new"} for i in range(20))
    elif mutation == 5:
        changed = [row for row in changed if row["id"] not in {"n000", *(f"n{i:03}" for i in range(8, 100, 8))}]
    elif mutation == 7:
        changed = [dict(row) for row in changed]
        changed.reverse()
    else:
        # RM8 with no live publication cannot touch a live family's facts.
        assert all(ci.index_facts(before, family) is ci.installed_facts(before, family) for family in ci._FAMILIES)
        changed.append({"id": "planted-parent", "name": "archive mount parent"})
    after = view(changed, epoch=2 if mutation == 7 else 1)
    equivalent(after)
    equivalent(before)
    assert all(spec.counters["fresh_builds"] == 1 for spec in ci._FAMILIES.values())


def test_many_view_sequences_and_reorder_neighbours():
    rng = random.Random(41)
    current = view(rows())
    equivalent(current)
    for step in range(35):
        changed = list(current.nodes_export["nodes"])
        index = rng.randrange(2, 90)
        changed[index] = {**changed[index], "note": f"write-{step}", "priority": rng.randrange(5)}
        if step % 4 == 0:
            rng.shuffle(changed)
        after = view(changed)
        changes = ci.identity_order_diff(current, after)
        for uid, (previous, following) in changes.reordered.items():
            ids = [row["id"] for row in changed]
            pos = ids.index(uid)
            assert previous == (ids[pos - 1] if pos else None)
            assert following == (ids[pos + 1] if pos + 1 < len(ids) else None)
        equivalent(after)
        current = after


def test_parent_added_for_existing_orphans_and_cycle_repair():
    before = view([{"id": "a", "parent_id": "absent", "name": "child"},
                   {"id": "cycle", "parent_id": "cycle", "note": "bad"}])
    equivalent(before)
    after = view([before.nodes_by_id["a"], {"id": "cycle", "name": "repaired"},
                  {"id": "absent", "name": "parent"}])
    equivalent(after)
    assert ci.index_facts(after, "sizes")["absent"].descendant_count == 1


def test_diff_shared_by_families_and_equal_markers_not_reused(monkeypatch):
    before = view(rows())
    equivalent(before)
    after = view([{**record, "note": "changed"} if record["id"] == "n000" else record
                  for record in before.nodes_export["nodes"]])
    calls = []
    original = ci._order_delta
    def counted(*args):
        calls.append(args)
        return original(*args)
    monkeypatch.setattr(ci, "_order_delta", counted)
    for family in ci._FAMILIES:
        ci.index_facts(after, family)
    assert len(calls) == 1
    assert ci.index_facts(after, "sizes")["n000"].self_bytes != ci.index_facts(before, "sizes")["n000"].self_bytes


def test_derived_views_never_advance_a_family_base():
    base = view(rows())
    equivalent(base)
    live = view([*base.nodes_export["nodes"], {"id": "live"}], epoch=2)
    equivalent(live)
    derived = view([*base.nodes_export["nodes"], {"id": "overlay", "parent_id": "root"}])
    ci.note_derived_view(derived, base=base)
    equivalent(derived)
    assert all(spec.base[0] is live for spec in ci._FAMILIES.values())
    assert ci._ENTRIES[id(derived)].diffs[id(base)][0]() is base


def test_augmented_views_advance_only_their_own_per_family_lineage():
    """I6-P3: staggered demands cannot borrow another family's augmented base.

    The ordinary derived-view cell above stays unchanged: G5-13 still tries
    its indexed explicit base first, and advances neither strong lineage.
    """
    calls = {name: [] for name in ("augmented-a", "augmented-b")}

    def register(name):
        def build(v, deps):
            return tuple(row["id"] for row in v.nodes_export["nodes"])

        def carry(facts, changes, deps, v, base):
            calls[name].append(base)
            return build(v, deps)

        return ci.register_family(name, build=build, patch=carry)

    left, right = (register(name) for name in calls)
    live = view([{"id": "live"}])
    for name in calls:
        ci.index_facts(live, name)
    first = view([*live.nodes_export["nodes"], {"id": "archive"}])
    ci.note_derived_view(first, base=live, augmented=True)
    ci.index_facts(first, left.name)
    assert left.augmented_base[0] is first and right.augmented_base is None
    second_live = view([*live.nodes_export["nodes"], {"id": "new-live"}], epoch=2)
    for name in calls:
        ci.index_facts(second_live, name)
    second = view([*second_live.nodes_export["nodes"], first.nodes_by_id["archive"]], epoch=2)
    ci.note_derived_view(second, base=second_live, augmented=True)
    for name in calls:
        ci.index_facts(second, name)
    assert calls[left.name][-1] is first
    assert calls[right.name][-1] is second_live  # its first augmented demand
    assert left.augmented_base[0] is right.augmented_base[0] is second
    assert left.base[0] is right.base[0] is second_live
    assert ci._ENTRIES[id(second)].base() is second_live
    assert ci._ENTRIES[id(second)].augmented

    # An unindexed explicit live base cannot send an established augmented
    # lineage back through the live corpus-sized composition.
    unindexed = view([*second_live.nodes_export["nodes"], {"id": "unindexed"}], epoch=3)
    third = view([*unindexed.nodes_export["nodes"], first.nodes_by_id["archive"]], epoch=3)
    ci.note_derived_view(third, base=unindexed, augmented=True)
    ci.index_facts(third, left.name)
    assert calls[left.name][-1] is second
    assert left.augmented_base[0] is third and right.augmented_base[0] is second

    own_write = view([*live.nodes_export["nodes"], {"id": "own-write"}])
    ci.note_derived_view(own_write, base=live)
    for name in calls:
        ci.index_facts(own_write, name)
        assert calls[name][-1] is live
    assert left.augmented_base[0] is third and right.augmented_base[0] is second
    assert left.base[0] is right.base[0] is second_live
    for family in (left, right):
        assert family.counters["augmented_compositions"] == 1


def test_extra_only_calls_patch_with_empty_changes():
    generation = [0]
    calls = []
    ci.register_family("toy", build=lambda v, d: generation[0],
                       patch=lambda facts, changes, d, v, b: calls.append(changes) or generation[0],
                       key_extra=lambda: generation[0])
    v = view(rows())
    assert ci.index_facts(v, "toy") == 0
    generation[0] = 1
    assert ci.index_facts(v, "toy") == 1
    assert len(calls) == 1 and len(calls[0]) == 0


def test_weak_lifetime_recycled_id_and_single_strong_base():
    old = view(rows())
    equivalent(old)
    key, reference = id(old), weakref.ref(old)
    newer = view([dict(row) for row in old.nodes_export["nodes"]])
    equivalent(newer)
    del old
    gc.collect()
    assert reference() is None and key not in ci._ENTRIES
    stale = ci._Entry(reference, facts={("counts", None): "wrong"})
    ci._ENTRIES[id(newer)] = stale
    assert ci.index_facts(newer, "counts") != "wrong"
    assert ci._ENTRIES[id(newer)].reference() is newer


def test_duplicate_threads_first_complete_install_wins():
    barrier = threading.Barrier(2)
    def build(v, d):
        barrier.wait(timeout=10)
        return (object(),)
    ci.register_family("threads", build=build, patch=lambda *a: ())
    v = view(rows())
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(contextvars.Context().run, ci.index_facts, v, "threads") for _ in range(2)]
        left, right = [future.result(timeout=15) for future in futures]
    assert left is right
    assert ci._FAMILIES["threads"].counters["views_indexed"] == 1


def test_empty_sentinel_does_not_advance_base():
    sentinel = unpopulated_cache_view()
    equivalent(sentinel)
    assert all(spec.base is None for spec in ci._FAMILIES.values())


@pytest.mark.parametrize("bad", ["cycle", "surrogate", "priority", "cycle-priority"])
def test_deferred_cells_keep_scoped_failure_type_text_and_recover(bad):
    broken = {"id": "bad", "parent_id": "bad" if bad.startswith("cycle") else "bad-root", "note": "\ud800" if bad == "surrogate" else "x"}
    if bad in ("priority", "cycle-priority"):
        broken["priority"] = 10 ** 1000
    v = view([{"id": "good", "name": "good"}, {"id": "bad-root"}, broken])
    equivalent(v)  # fresh/indexing must never raise
    with pinned(v) as nodes:
        expected_good = {"good": {"child_count": 0, "descendant_count": 0, "self_bytes": 4, "subtree_bytes": 4}}
        assert build_dock_peek_index(nodes, "good")[1] == expected_good
        target = "bad" if bad.startswith("cycle") else "bad-root"
        # Load the frozen original scoped definition in the RED harness too;
        # the local pure kernel is its single moved definition in production.
        from workflowy_mcp.cache_index import source_metrics_kernel, counts_kernel, ordered_children_kernel, _sort_children
        try:
            _raw, ordered = ordered_children_kernel(nodes)
            source_metrics_kernel(nodes, target, counts_kernel(nodes), ordered, {})
        except Exception as expected:
            with pytest.raises(type(expected)) as actual:
                build_dock_peek_index(nodes, target)
            assert str(actual.value) == str(expected)
        else:
            # A huge integer is still a numeric priority. The shared key no
            # longer converts it to float, so this case has no scoped failure.
            assert bad == "priority"
            assert build_dock_peek_index(nodes, target)[1][target]["child_count"] == 1
    repaired = view([{"id": "good", "name": "good"}, {"id": "bad-root"}, {"id": "bad", "parent_id": "bad-root", "note": "fixed"}])
    equivalent(repaired)


def test_heavy_async_accessor_is_empty_context_joined_worker():
    thread = threading.get_ident()
    seen = []
    marker = contextvars.ContextVar("test marker", default="empty")
    marker.set("loop")
    ci.register_family("heavy", build=lambda v, d: seen.append((threading.get_ident(), marker.get())) or (1,),
                       patch=lambda *a: (2,), heavy=True)
    v = view(rows())
    assert asyncio.run(ci.index_facts_async(v, "heavy")) == (1,)
    assert seen[0][0] != thread and seen[0][1] == "empty"
    assert asyncio.run(ci.index_facts_async(v, "heavy")) == (1,)
    assert len(seen) == 1
