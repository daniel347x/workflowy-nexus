"""I6: stable archive decoration and the independent augmented lineage.

The fresh oracle is deliberately given no previous decoration.  Its values,
key order and wire bytes must agree while the carried path reuses objects.
"""
from __future__ import annotations

import json

import pytest

from workflowy_mcp import archive_store as archives, cache_index as ci
from workflowy_mcp.archive_context import ARCHIVE_RECORD_KEY
from workflowy_mcp.coherence import cache_view as cv
from workflowy_mcp import server  # noqa: F401 - register every reader family
from carried_index_harness import make_view, successor
from test_archive_store import _archive_bytes, _rec
from test_carried_index import canonical, fresh, isolated_registry  # noqa: F401


def _write(folder, filename, rows, *, date="2026-10-02T12:00:00Z"):
    (folder / filename).write_bytes(_archive_bytes(rows, node_id=rows[0]["id"], exported_at=date))


@pytest.fixture
def overlay_corpus(tmp_path, isolated_registry):
    _write(tmp_path, "a-active.json", [
        _rec("a", "[ap:AROOT] 🧱 Active", "p", parentId="p"),
        _rec("ac", "[ap:ACHILD] Child", "a", data={"nested": [1, 2]}),
    ])
    _write(tmp_path, "b-nested.json", [_rec("nested", "Nested", "ac")])
    _write(tmp_path, "c-orphan.json", [
        _rec("orphan", "Orphan", "missing", parentId="missing"),
        _rec("oc", "Orphan child", "orphan"),
    ])
    _write(tmp_path, "d-top.json", [_rec("top", "Top"), _rec("tc", "Top child", "top")])
    _write(tmp_path, "e-overlap-old.json", [
        _rec("old", "Old", "p"), _rec("shared", "[ap:SHARED] Old winner", "old"),
        _rec("old-tail", "Old tail", "old", priority=1),
    ])
    # Keep the superseded filename before its winner: the opposite order
    # triggers the existing footprint defect CF-202/CF-208, explicitly OUT
    # of I6. The superseded-state and overlapping-export coverage remain.
    _write(tmp_path, "0-superseded.json", [
        _rec("a", "Superseded", "p"), _rec("ac", "Superseded child", "a"),
    ], date="2026-10-01T12:00:00Z")
    # The newer overlapping export starts dormant. Deleting its live root
    # changes the winning file of an already-archived id (CF-213 / O1).
    _write(tmp_path, "z-overlap-new.json", [
        _rec("new", "New", "p"), _rec("shared", "[ap:SHARED] New winner", "new"),
    ], date="2026-10-03T12:00:00Z")
    store = archives.ArchiveStore(folder_provider=lambda: str(tmp_path))
    archives.set_archive_store_for_tests(store)
    store.ensure_loaded()  # all lineage demands use the same loaded generation
    try:
        yield tmp_path, store
    finally:
        archives.set_archive_store_for_tests(None)


def _initial():
    return make_view([
        _rec("p", "Parent"), _rec("q", "Other"),
        _rec("c", "Live child", "p", priority=3), _rec("m", "Moved subtree", "q"),
        *(_rec(f"n{i}", f"Node {i}", "m", priority=i) for i in range(110)),
        _rec("new", "Live exported root", "q"),
    ])


def _without(view, ids):
    return make_view([row for row in view.nodes_export["nodes"] if row["id"] not in ids])


def _sequence():
    current = _initial()
    yield "initial", current
    for label, edits in (
        ("RM1-note", {"n0": {"note": "growth 📊" * 600}}),
        ("RM2-priority", {"c": {"priority": 9}}),
        ("RM3-subtree-move", {"m": {"parent_id": "p"}}),
    ):
        current = successor(current, edits)
        yield label, current
    current = make_view([*current.nodes_export["nodes"],
                         *(_rec(f"add{i}", "Etched", "q") for i in range(20))])
    yield "RM4-create-etch", current
    current = _without(current, {f"n{i}" for i in range(50, 100)})
    yield "RM5-delete", current
    current = successor(current, {"n0": {"note": "AST_QUALNAME: mapped\nbody"}})
    yield "RM6-mapped-note", current
    current = successor(current, {"p": {"parent_id": "q"}})
    yield "planted-parent-moved", current
    parent = current.nodes_by_id["p"]
    current = _without(current, {"p"})
    yield "planted-parent-deleted", current
    current = make_view([*current.nodes_export["nodes"], parent])
    yield "planted-parent-restored", current
    current = make_view([*current.nodes_export["nodes"], _rec("ac", "Restored child", "q")])
    yield "archived-id-restored-live", current
    current = _without(current, {"ac"})
    yield "archived-id-deleted-again", current
    exported_root = current.nodes_by_id["new"]
    current = _without(current, {"new"})
    yield "overlap-newer-root-deleted", current
    current = make_view([*current.nodes_export["nodes"], exported_root])
    yield "overlap-newer-root-restored", current
    current = make_view([*current.nodes_export["nodes"], _rec("new-child", "New child", "p", priority=13)])
    yield "live-child-created", current
    current = successor(current, {"c": {"priority": 16}})
    yield "live-child-reprioritized", current
    current = make_view([*current.nodes_export["nodes"], _rec("new-top", "New top", priority=50)])
    yield "top-level-create", current
    current = successor(current, {"n0": {"note": "irrelevant final write"}})
    yield "irrelevant-final", current


def _wire(records):
    return json.dumps(records, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _keys(overlay):
    roots = {entry.path: set(entry.root_ids) for entry in overlay.files}
    result = {}
    for uid, record in overlay.by_id.items():
        provenance = record[ARCHIVE_RECORD_KEY]
        path = provenance["archive_file"]
        key = (provenance["state"],)
        if uid in roots[path]:
            key += (record["parent_id"], record["priority"])
        result[path, uid] = key
    return result


def _assert_overlay(actual, expected):
    assert actual is not None and expected is not None
    for field in ("records", "by_id", "visible_ids", "ap_index", "provenance",
                  "files", "store_generation", "planted_chains"):
        assert getattr(actual, field) == getattr(expected, field), field
    assert [list(row.items()) for row in actual.records] == [list(row.items()) for row in expected.records]
    assert _wire(actual.records) == _wire(expected.records)
    for uid in actual.by_id:
        assert list(actual.by_id[uid].items()) == list(expected.by_id[uid].items())


def _observe_decoration(monkeypatch):
    calls = []
    original = archives._archive_marked_name

    def counted(*args):
        calls.append(args[0])
        return original(*args)

    monkeypatch.setattr(archives, "_archive_marked_name", counted)
    return calls


@pytest.mark.parametrize("freeze", (True, False), ids=("freeze-on", "freeze-off"))
def test_i6_t1_records_keys_bytes_and_exact_decoration_work(overlay_corpus, monkeypatch, freeze):
    _, store = overlay_corpus
    original_freeze = cv.is_test_deep_freeze_active()
    cv.set_test_deep_freeze(freeze)
    try:
        calls = _observe_decoration(monkeypatch)
        previous, previous_keys = None, {}
        overlap_winners = []
        for label, live in _sequence():
            calls.clear()
            actual = store.overlay_for(live)
            decorated = len(calls)
            expected = store._build_overlay(live)
            _assert_overlay(actual, expected)
            keys = _keys(expected)
            changed = {key for key, value in keys.items() if previous_keys.get(key) != value}
            assert decorated == len(changed), (label, decorated, changed)
            for (path, uid), key in keys.items():
                if previous_keys.get((path, uid)) == key:
                    assert actual.by_id[uid] is previous.by_id[uid], (label, uid)
                assert actual.augmented_view.nodes_by_id[uid] is actual.by_id[uid], (label, uid)
                assert isinstance(actual.by_id[uid], cv._FrozenDict) is freeze
            if label == "irrelevant-final":
                for field in ("records", "by_id", "visible_ids", "ap_index", "provenance"):
                    assert getattr(actual, field) is getattr(previous, field), field
            if label in ("initial", "overlap-newer-root-deleted"):
                overlap_winners.append(actual.provenance["shared"]["archive_file"])
            if label == "initial":
                assert {entry.state for entry in actual.files} >= {"active", "orphaned", "dormant", "superseded"}
                assert "parentId" in actual.by_id["a"] and "parentId" not in actual.by_id["top"]
            previous, previous_keys = actual, keys
        assert overlap_winners[0] != overlap_winners[1]
    finally:
        cv.set_test_deep_freeze(original_freeze)


def _assert_families(view):
    assert set(ci._FAMILIES) == {
        ci.TOPOLOGY, "counts", "sizes", "identity", "symbols", "archive",
        "topology:ARCHIVE_OR:RAW", "topology:KEY_TEXT:RAW", "topology:OR:RAW",
        "topology:OR_RAW_EQUAL:RAW", "topology:OR_TRUTHY:RAW",
        "topology:SNAKE:RAW", "topology:SNAKE:ZERO_STABLE",
    }
    memo = {}
    for name in ci._FAMILIES:
        assert canonical(name, ci.index_facts(view, name)) == canonical(name, fresh(view, name, memo)), name


def test_i6_t4_older_pinned_and_interleaved_views(overlay_corpus, monkeypatch):
    _, store = overlay_corpus
    first = _initial()
    second = _without(first, {"p", "new"})
    calls = _observe_decoration(monkeypatch)
    previous, previous_keys = None, {}
    for live in (first, second, first, second, first):
        calls.clear()
        overlay = store.overlay_for(live)
        decorated = len(calls)
        expected = store._build_overlay(live)
        _assert_overlay(overlay, expected)
        keys = _keys(expected)
        assert decorated == sum(previous_keys.get(key) != value for key, value in keys.items())
        for (path, uid), key in keys.items():
            if previous_keys.get((path, uid)) == key:
                assert overlay.by_id[uid] is previous.by_id[uid]
        assert overlay.live_view is live
        assert ci._ENTRIES[id(overlay.augmented_view)].base() is live
        _assert_families(overlay.augmented_view)
        previous, previous_keys = overlay, keys


def test_i6_t2_every_family_matches_fresh_on_its_augmented_lineage(overlay_corpus):
    _, store = overlay_corpus
    for label, live in _sequence():
        _assert_families(live)
        live_bases = {name: family.base for name, family in ci._FAMILIES.items()}
        augmented = store.overlay_for(live).augmented_view
        _assert_families(augmented)
        for name, family in ci._FAMILIES.items():
            assert family.augmented_base[0] is augmented, (label, name)
            assert family.base is live_bases[name], (label, name)
            assert not ci._ENTRIES[id(family.base[0])].augmented
        assert ci._ENTRIES[id(augmented)].base() is live


def test_i6_t3_change_sets_compositions_and_one_shared_endpoint_diff(overlay_corpus, monkeypatch):
    _, store = overlay_corpus
    calls = _observe_decoration(monkeypatch)
    carried, order_calls = [], []
    order_delta = ci._order_delta

    def observed_order(old, new):
        order_calls.append((old, new))
        return order_delta(old, new)

    monkeypatch.setattr(ci, "_order_delta", observed_order)
    for name, family in ci._FAMILIES.items():
        original = family.patch_facts

        def observed(facts, changes, deps, target, base, *, _name=name, _original=original):
            if ci._ENTRIES[id(target)].augmented:
                carried.append((_name, changes, target, base))
            return _original(facts, changes, deps, target, base)

        monkeypatch.setattr(family, "patch_facts", observed)

    previous = None
    for label, live in _sequence():
        _assert_families(live)
        calls.clear()
        overlay = store.overlay_for(live)
        decorated = len(calls)
        target = overlay.augmented_view
        carried.clear()
        order_calls.clear()
        _assert_families(target)
        if previous is not None:
            old_ids = tuple(row["id"] for row in previous.nodes_export["nodes"])
            new_ids = tuple(row["id"] for row in target.nodes_export["nodes"])
            before, after = previous.nodes_by_id, target.nodes_by_id
            expected_adds, expected_removes = set(after) - set(before), set(before) - set(after)
            expected_replaced = {uid for uid in set(before) & set(after) if before[uid] is not after[uid]}
            expected_reordered = dict(order_delta(old_ids, new_ids))
            assert len(carried) == len(ci._FAMILIES)
            assert len(order_calls) == 1 and order_calls[0] == (old_ids, new_ids), label
            for name, changes, view, base in carried:
                assert view is target and base is previous, (label, name)
                assert set(changes.adds) == expected_adds
                assert set(changes.removes) == expected_removes
                assert set(changes.replaced) == expected_replaced
                assert dict(changes.reordered) == expected_reordered, (label, name)
            if label == "overlap-newer-root-deleted":
                assert "shared" in expected_replaced and "shared" in expected_reordered
                assert "new" in expected_replaced and "new" not in expected_adds | expected_removes
            if label == "irrelevant-final":
                assert decorated == 0
                assert expected_replaced == {"n0"} and not expected_adds | expected_removes | set(expected_reordered)
        for family in ci._FAMILIES.values():
            assert family.counters["augmented_compositions"] == 1, (label, family.name)
            assert family.counters["fresh_builds"] == 1, (label, family.name)
            assert family.counters["unexpected_fresh_builds"] == 0
        previous = target

    # CF-213: replacement alone does not imply an order crossing. Moving an
    # id between the live and archive portions can leave its row in place.
    before = make_view([_rec("retained"), _rec("moved")])
    after = make_view([before.nodes_by_id["retained"], _rec("moved", "📦 moved", _nexus_archive={"state": "active"})])
    changes = ci.identity_order_diff(before, after)
    assert set(changes.replaced) == {"moved"} and not changes.reordered
    assert "augmented_compositions=1" in ci.counters_suffix()


def test_i6_t5_refresh_keys_generation_and_store_replacement(overlay_corpus, monkeypatch):
    folder, store = overlay_corpus
    calls = _observe_decoration(monkeypatch)
    live = _initial()
    _assert_families(live)
    previous = store.overlay_for(live)
    _assert_families(previous.augmented_view)
    builds = {name: family.counters["fresh_builds"] for name, family in ci._FAMILIES.items()}
    for label in ("same", "parent-move", "below-maximum-child", "maximum-child", "parent-deleted"):
        rows = [dict(row) for row in live.nodes_export["nodes"]]
        if label == "parent-move":
            rows = [{**row, "parent_id": "q"} if row["id"] == "p" else row for row in rows]
        elif label == "below-maximum-child":
            rows.append(_rec("below-max", "Discovered below maximum", "p", priority=1))
        elif label == "maximum-child":
            rows.append(_rec("new-max", "Discovered maximum", "p", priority=77))
        elif label == "parent-deleted":
            rows = [row for row in rows if row["id"] != "p"]
        live = make_view(rows)  # RM7: full replacement, not shared live records
        calls.clear()
        overlay = store.overlay_for(live)
        decorated = len(calls)
        expected = store._build_overlay(live)
        _assert_overlay(overlay, expected)
        old_keys, keys = _keys(previous), _keys(expected)
        changed = {key for key, value in keys.items() if old_keys.get(key) != value}
        assert decorated == len(changed), (label, decorated, changed)
        if label in ("same", "parent-move", "below-maximum-child"):
            assert not changed
        if label == "maximum-child":
            assert {uid for _, uid in changed} == {"a", "old"}
        for (path, uid), key in keys.items():
            assert (overlay.by_id[uid] is previous.by_id[uid]) is (old_keys.get((path, uid)) == key)
        augmented = overlay.augmented_view
        changes = ci.identity_order_diff(previous.augmented_view, augmented)
        assert len(changes.replaced) >= len(set(live.nodes_by_id) & set(previous.live_view.nodes_by_id))
        _assert_families(augmented)
        previous = overlay

    _write(folder, "new-generation.json", [_rec("added-archive", "New generation", "q")])
    for replacement in (False, True):
        if replacement:
            store = archives.ArchiveStore(folder_provider=lambda: str(folder))
            archives.set_archive_store_for_tests(store)
        calls.clear()
        overlay = store.overlay_for(live)
        assert len(calls) == len(overlay.records)
        assert all(overlay.by_id[uid] is not previous.by_id[uid] for uid in set(previous.by_id) & set(overlay.by_id))
        _assert_overlay(overlay, store._build_overlay(live))
        _assert_families(overlay.augmented_view)
        previous = overlay
    assert {name: family.counters["fresh_builds"] for name, family in ci._FAMILIES.items()} == builds


def test_i6_t1_unresolved_root_key_is_never_reusable(overlay_corpus, monkeypatch):
    from dataclasses import replace

    _, store = overlay_corpus
    live = _initial()
    facts = store.footprint_for(live)
    # A deliberately deferred cell whose scoped replay succeeds: the special
    # key must still prevent root reuse even though its numeric value repeats.
    facts = replace(facts, sibling_max=facts.sibling_max.set("p", ci.UNRESOLVED))
    monkeypatch.setattr(store, "footprint_for", lambda view: facts)
    calls = _observe_decoration(monkeypatch)
    first = store.overlay_for(live)
    calls.clear()
    second = store.overlay_for(successor(live, {"n0": {"note": "unrelated"}}))
    assert len(calls) == 2  # only the two roots planted under p
    for uid in first.by_id:
        assert (first.by_id[uid] is second.by_id[uid]) is (uid not in {"a", "old"})
    _assert_overlay(second, store._build_overlay(live))


@pytest.mark.parametrize("freeze", (True, False), ids=("freeze-on", "freeze-off"))
def test_i6_t1_kernel_fresh_and_reuse_without_slot_policy(overlay_corpus, monkeypatch, freeze):
    """The owned decoration output can be proved independently of slot admission.

    This complements T1's real-accessor test above by isolating ownership
    and immutable sharing of the builder's completed decoration output.
    """
    _, store = overlay_corpus
    original_freeze = cv.is_test_deep_freeze_active()
    cv.set_test_deep_freeze(freeze)
    try:
        calls = _observe_decoration(monkeypatch)
        previous, state, previous_keys = None, {}, {}
        for label, live in _sequence():
            next_state = {}
            original_bytes = _wire(previous.records) if previous is not None else None
            calls.clear()
            actual = store._build_overlay(live, previous=(previous, state), decoration=next_state)
            decorated = len(calls)
            expected = store._build_overlay(live)
            _assert_overlay(actual, expected)
            keys = _keys(expected)
            assert decorated == sum(previous_keys.get(key) != value for key, value in keys.items()), label
            if previous is not None:
                assert _wire(previous.records) == original_bytes
            for (path, uid), key in keys.items():
                if previous_keys.get((path, uid)) == key:
                    assert actual.by_id[uid] is previous.by_id[uid], (label, uid)
                assert actual.augmented_view.nodes_by_id[uid] is actual.by_id[uid]
            if label == "irrelevant-final":
                for field in ("records", "by_id", "visible_ids", "ap_index", "provenance"):
                    assert getattr(actual, field) is getattr(previous, field)
            assert next_state is not state
            previous, state, previous_keys = actual, next_state, keys
    finally:
        cv.set_test_deep_freeze(original_freeze)


def test_i6_t3_unchanged_file_id_tuples_are_not_compared(overlay_corpus):
    """O(files + roots) skips even a value comparison of shared corpus tuples."""
    from dataclasses import replace

    class NoCompareTuple(tuple):
        def __eq__(self, other):
            raise AssertionError("unchanged file ids were compared instead of shared by identity")

    _, store = overlay_corpus
    live = _initial()
    facts = store.footprint_for(live)
    facts = replace(facts, per_file_ids=ci.FactMap.from_items(
        (path, NoCompareTuple(ids)) for path, ids in facts.per_file_ids.items()))
    state = {}
    first = store._build_overlay(live, facts, decoration=state)
    next_state = {}
    second = store._build_overlay(successor(live, {"n0": {"note": "irrelevant"}}), facts,
                                  previous=(first, state), decoration=next_state)
    assert second.records is first.records and second.by_id is first.by_id
