"""Wide selection carries must not allocate an AVL path for every rank."""
from __future__ import annotations

import random

import pytest

from workflowy_mcp import cache_index as ci, f8_slice_policy as policy
from test_carried_index import fresh, isolated_registry, view


def facts_equal(actual, expected):
    assert dict(actual.children) == dict(expected.children)
    assert dict(actual.sibling_ranks) == dict(expected.sibling_ranks)


def carry_inputs(before, after):
    base = fresh(before, policy.SELECTION_TOPOLOGY)
    changes = ci.identity_order_diff(before, after)
    deps = {ci.TOPOLOGY: fresh(after, ci.TOPOLOGY)}
    return base, changes, deps, after, before


def test_fact_map_batch_is_immutable_and_updates_win_over_removals():
    original = ci.FactMap.from_items((str(i), i) for i in range(200))
    expected = dict(original)
    updates = [(str(i), -i) for i in range(80)] + [("new", None), ("new", 42)]
    removals = [str(i) for i in range(60, 140)] + ["absent", "new"]
    for key in removals:
        expected.pop(key, None)
    expected.update(updates)
    result = original.with_changes(updates, removals=removals)
    assert dict(result) == expected
    assert list(result) == sorted(expected)
    assert dict(original) == {str(i): i for i in range(200)}
    assert original.with_changes({}) is original


def test_fact_map_sparse_batch_keeps_unaffected_tree_and_does_not_scan(monkeypatch):
    original = ci.FactMap.from_items((f"{i:05}", i) for i in range(1024))

    def forbidden(*args):
        raise AssertionError("A sparse immutable patch must not scan the map")

    with monkeypatch.context() as patch:
        patch.setattr(ci.FactMap, "items", forbidden)
        result = original.with_changes({"00000": -1}, removals=("00001",))
        assert result["00000"] == -1
        assert "00001" not in result
        assert result._root.right is original._root.right
    assert original["00000"] == 0 and original["00001"] == 1


def test_fact_map_wide_batch_builds_final_cells_without_point_updates(monkeypatch):
    original = ci.FactMap.from_items((f"{i:05}", i) for i in range(1024))
    updates = {f"{i:05}": -i for i in range(512, 1536)}

    def forbidden(*args):
        raise AssertionError("A wide immutable patch must build final cells once")

    with monkeypatch.context() as patch:
        patch.setattr(ci.FactMap, "set", forbidden)
        patch.setattr(ci.FactMap, "discard", forbidden)
        result = original.with_changes(updates, removals=(f"{i:05}" for i in range(256)))
    expected = {f"{i:05}": i for i in range(256, 1024)}
    expected.update(updates)
    assert dict(result) == expected
    assert len(original) == 1024


@pytest.mark.parametrize("case", ("archive composition", "wide sibling reorder"))
def test_wide_selection_carry_allocates_only_final_rank_cells(
    isolated_registry, monkeypatch, case,
):
    before_rows = [{"id": "root"}, *(
        {"id": f"live-{i:05}", "parent_id": "root", "priority": i}
        for i in range(1024)
    )]
    if case == "archive composition":
        after_rows = [*before_rows, *(
            {"id": f"archive-{i:05}", "parent_id": f"archive-parent-{i // 8}",
             "priority": i % 8}
            for i in range(1024)
        )]
    else:
        after_rows = [*before_rows[:-1], {**before_rows[-1], "priority": -1}]
    before, after = view(before_rows), view(after_rows, epoch=2)
    inputs = carry_inputs(before, after)
    expected = fresh(after, policy.SELECTION_TOPOLOGY)
    branches = []
    branch = ci._branch

    def counted(*args, **kwargs):
        branches.append(None)
        return branch(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ci, "_branch", counted)
        actual = policy._carry_selection_topology(*inputs)
    facts_equal(actual, expected)
    assert len(branches) <= 4 * len(after.nodes_by_id), (
        "The carry allocated transient AVL paths for the wide rank update",
        len(branches),
    )
    facts_equal(inputs[0], fresh(before, policy.SELECTION_TOPOLOGY))


def test_small_append_keeps_old_rank_cells_and_never_scans_unrelated_map(
    isolated_registry, monkeypatch,
):
    before_rows = [{"id": "root"}, *(
        {"id": f"n-{i:05}", "parent_id": "root", "priority": i}
        for i in range(1024)
    )]
    before = view(before_rows)
    after = view([*before_rows, {"id": "new", "parent_id": "root", "priority": 1024}])
    inputs = carry_inputs(before, after)
    calls = []
    point_set = ci.FactMap.set

    def counted(self, key, value):
        calls.append(key)
        return point_set(self, key, value)

    def forbidden(*args):
        raise AssertionError("A small append must not scan an unrelated fact map")

    with monkeypatch.context() as patch:
        patch.setattr(ci.FactMap, "set", counted)
        patch.setattr(ci.FactMap, "items", forbidden)
        actual = policy._carry_selection_topology(*inputs)
    facts_equal(actual, fresh(after, policy.SELECTION_TOPOLOGY))
    assert len(calls) <= 3, "Unchanged sibling ranks were discarded and reinserted"
    assert actual.sibling_ranks["new"] == 1024


def test_note_only_next_epoch_shares_both_selection_maps(isolated_registry):
    before = view([
        {"id": "root"},
        {"id": "child", "parent_id": "root", "priority": 2, "note": "Before"},
    ])
    after = view([
        before.nodes_by_id["root"],
        {**before.nodes_by_id["child"], "note": "After"},
    ], epoch=2)
    inputs = carry_inputs(before, after)
    actual = policy._carry_selection_topology(*inputs)
    assert actual.children is inputs[0].children
    assert actual.sibling_ranks is inputs[0].sibling_ranks


def test_selection_batch_matches_fresh_across_moves_removals_and_source_order(
    isolated_registry,
):
    rng = random.Random(510)
    rows = [{"id": "root"}, {"id": "other"}, *(
        {"id": f"n-{i:03}", "parent_id": "root" if i % 2 else "other",
         "priority": [None, "unknown", 1, 1, -2, float("nan")][i % 6]}
        for i in range(80)
    )]
    before = view(rows)
    actual = fresh(before, policy.SELECTION_TOPOLOGY)
    for step in range(24):
        rows = list(before.nodes_export["nodes"])
        chosen = rng.randrange(2, len(rows))
        rows[chosen] = {**rows[chosen], "parent_id": rng.choice(("root", "other", "")),
                        "priority": rng.choice((None, "unknown", -3, 0, 4))}
        if step % 3 == 0:
            rows.pop(rng.randrange(2, len(rows)))
        rows.append({"id": f"add-{step}", "parent_id": "root", "priority": step % 3})
        if step % 4 == 0:
            rng.shuffle(rows)
        after = view(rows, epoch=step + 2)
        deps = {ci.TOPOLOGY: fresh(after, ci.TOPOLOGY)}
        actual = policy._carry_selection_topology(
            actual, ci.identity_order_diff(before, after), deps, after, before,
        )
        facts_equal(actual, fresh(after, policy.SELECTION_TOPOLOGY))
        before = after
