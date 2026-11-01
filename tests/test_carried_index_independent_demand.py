"""WO-1: stored order labels survive independently demanded family histories.

Fresh kernels are test-only oracles. Unlike ``equivalent()``, these sequences
leave families undemanded between writes, and resume undemanded older pins.
Every successor copies changed records under the suite's CF-A01 deep freeze.
"""
from __future__ import annotations

import asyncio
import random

import pytest

# Import every registering module: a file-only run must cover all live families.
from workflowy_mcp import archive_store, cache_index as ci, dock_peek_metrics
from workflowy_mcp import f8_slice_policy, glimpse_since_policy
from workflowy_mcp.client import api_client_etch, api_client_nexus as nexus
from coherence_harness import s02_make_export, s02_node
from test_carried_index import canonical, fresh, isolated_registry, view
from test_coherence_s03_transition_cow import _make_client, _node_model, _seed_lineage
from test_i3_symbol_carry import canonical_symbols, outcome


def _live_families():
    names = tuple(name for name, spec in ci._FAMILIES.items() if spec.key_extra is None)
    assert set(names) == {
        ci.TOPOLOGY, "counts", "sizes", "identity", nexus.SYMBOLS,
        dock_peek_metrics.DOCK_CHILD_TOPOLOGY,
        glimpse_since_policy.POLICY_SCOPE_TOPOLOGY,
        f8_slice_policy.SELECTION_TOPOLOGY, f8_slice_policy.COLLECTOR_TOPOLOGY,
        api_client_etch.EXPORT_TOPOLOGY, nexus.BEACON_TWIN_TOPOLOGY,
        archive_store.ARCHIVE_TOPOLOGY,
    }
    assert len(names) == 12
    return names


def _warm(rows):
    current = view(rows)
    ci.install_lineage_seed(current.nodes_export, current, None)
    assert all(ci.installed_facts(current, name) is not None for name in _live_families())
    return current


async def _refresh_view(rows, epoch):
    payload = {"nodes": [dict(row) for row in rows]}
    await ci.prepare_lineage_seed(payload)
    assert ci._PENDING_STAGE is not None and ci._PENDING_STAGE.payload is payload
    current = view(payload["nodes"], epoch=epoch)
    ci.install_lineage_seed(payload, current, "full_refresh")
    assert all(ci.installed_facts(current, name) is not None for name in _live_families())
    return current


def _assert_symbols(current):
    rows = current.nodes_export["nodes"]
    assert rows is current.nodes_export.get("nodes")  # prove the carried resolver path
    # Deliberately call the real fallthrough before any canonicalization: the
    # ordinary-order pre-fix failure must be KeyError('c'), not a private lookup.
    absent = "wo1_absent_symbol_9e2a"
    assert nexus._resolve_symbol_candidates_sync(
        rows, None, absent, "auto", return_candidates_only=True,
        suppress_tags=None, view=current,
    ) == nexus._resolve_symbol_candidates_sync(
        rows, None, absent, "auto", return_candidates_only=True,
        suppress_tags=None, view=None,
    )
    actual, expected = ci.index_facts(current, nexus.SYMBOLS), fresh(current, nexus.SYMBOLS)
    assert canonical_symbols(actual) == canonical_symbols(expected)
    roots = list(actual.root_order.values())
    assert roots == [row["id"] for row in rows if row["id"] in expected.roots]
    assert len(roots) == len(set(roots))
    assert set(roots) == set(actual.roots) == set(actual.shards)
    assert list(actual.all_visits()) == list(expected.all_visits())
    for query in (
        {"symbol": absent},
        {"symbol": "f_"},  # contains fallback, including first-owner file_path
        {"symbol": "f_a", "symbol_kind": "ast"},
        {"symbol": "f_", "file_path": "a.py"},
        {"symbol": "f_", "suppress_tags": ["wfy-suppress"]},
        {"symbol": absent, "symbol_kind": "markdown", "suppress_tags": []},
    ):
        for candidates in (True, False):
            query = {**query, "candidates": candidates}
            assert outcome(current, query, carried=True) == outcome(current, query, carried=False), query


def _assert_family(current, name):
    if name == nexus.SYMBOLS:
        _assert_symbols(current)
        return
    actual, expected = ci.index_facts(current, name), fresh(current, name)
    assert canonical(name, actual) == canonical(name, expected), name
    if name == "counts":
        # dict(facts) loses order and cannot witness the counts face of WO-1.
        assert list(actual) == list(expected)
        assert list(actual.copy().items()) == list(expected.copy().items())
    elif name == f8_slice_policy.SELECTION_TOPOLOGY:
        assert dict(actual.sibling_ranks) == dict(expected.sibling_ranks)


def _ordinary_rows():
    return [
        s02_node("root", name="Map", note="Root: /wo1"),
        *(row for uid in "abc" for row in (
            s02_node(uid, name=f"{uid}.py", note=f"Path: {uid}.py", parent_id="root"),
            s02_node(f"sym-{uid}", name=f"f_{uid}()", note=f"AST_QUALNAME: f_{uid}\n", parent_id=uid),
        )),
        s02_node("dock", name="dock"),
    ]


def test_wo1_ordinary_create_topology_refresh_file_delete_then_fallthrough(
    tmp_path, monkeypatch, isolated_registry,
):
    """Real bridge and refresh owners; no older view is demanded or retained."""
    client, _jobs, snapshots = _make_client(tmp_path, monkeypatch)
    _seed_lineage(client, snapshots, nodes=_ordinary_rows())
    assert client._load_nodes_export_cache_from_disk()
    publisher = client._cache_view_publisher
    assert ci.installed_facts(publisher.capture(), nexus.SYMBOLS) is not None

    client._apply_create_to_nodes_export_cache(_node_model("x", name="agent note", parentId="dock"))
    current = publisher.capture()
    assert current.nodes_export["nodes"][-1]["id"] == "x"
    ci.index_facts(current, ci.TOPOLOGY)
    assert ci.installed_facts(current, nexus.SYMBOLS) is None
    assert ci.installed_facts(current, "counts") is None
    del current

    original = _ordinary_rows()
    exported = [original[0], s02_node("x", name="agent note", parent_id="dock"), *original[1:]]

    async def fetch(*args, **kwargs):
        return s02_make_export(exported)

    monkeypatch.setattr(api_client_etch, "fetch_nodes_export_uncached", fetch)
    result = asyncio.run(client.refresh_nodes_export_cache(settle_seconds=0, require_new_fetch=True))
    assert result["final_publication_receipt"]["adopted"]
    assert ci.installed_facts(publisher.capture(), nexus.SYMBOLS) is not None

    client._apply_delete_to_nodes_export_cache("c")
    current = publisher.capture()
    assert "c" not in current.nodes_by_id
    _assert_symbols(current)
    _assert_family(current, "counts")

    exported = [row for row in exported if row["id"] not in {"c", "sym-c"}]
    result = asyncio.run(client.refresh_nodes_export_cache(settle_seconds=0, require_new_fetch=True))
    assert result["final_publication_receipt"]["adopted"]
    current = publisher.capture()
    _assert_symbols(current)
    _assert_family(current, "counts")
    assert all(spec.counters["unexpected_fresh_builds"] == 0 for spec in ci._FAMILIES.values())


@pytest.mark.parametrize("family", ["counts", nexus.SYMBOLS])
def test_wo1_old_pin_topology_then_live_deletes_keep_each_family(family, isolated_registry):
    records = {uid: {"id": uid, "name": uid,
                     **({"note": f"Path: /wo1/{uid}.py"} if uid in "ac" else {})}
               for uid in "abcx"}
    initial = _warm([records[uid] for uid in "abc"])
    old_pin = view([*initial.nodes_export["nodes"], records["x"]])
    current = asyncio.run(_refresh_view([records[uid] for uid in "bacx"], 2))
    assert ci.installed_facts(old_pin, ci.TOPOLOGY) is None
    ci.index_facts(old_pin, ci.TOPOLOGY)
    assert ci.installed_facts(old_pin, "counts") is None
    assert ci.installed_facts(old_pin, nexus.SYMBOLS) is None
    for removed in "ba":
        current = view([row for row in current.nodes_export["nodes"] if row["id"] != removed], epoch=2)
        _assert_family(current, family)
    current = asyncio.run(_refresh_view(current.nodes_export["nodes"], 3))
    _assert_family(current, family)
    assert all(spec.counters["unexpected_fresh_builds"] == 0 for spec in ci._FAMILIES.values())


def _random_rows():
    return [
        {"id": "root", "name": "[ap:ROOT] Map", "note": "Root: /wo1"},
        {"id": "hide", "name": "HIDE CARTOGRAPHER", "parent_id": "root"},
        {"id": "dock", "name": "[ap:DOCK] dock"},
        *(row for number in range(12) for row in (
            {"id": f"file-{number}", "name": f"file-{number}.py", "note": f"Path: file-{number}.py",
             "parent_id": "root", "priority": number},
            {"id": f"sym-{number}", "name": f"f_{number}() #wfy-suppress" if number % 3 == 0 else f"f_{number}()",
             "note": f"AST_QUALNAME: f_{number}", "parent_id": f"file-{number}"},
        )),
        *({"id": f"note-{number}", "name": "[ap:DUP] note", "note": "é📊", "parent_id": "dock"}
          for number in range(8)),
    ]


def _without_subtree(rows, root):
    removed = {root}
    while True:
        children = {row["id"] for row in rows if row.get("parent_id") in removed} - removed
        if not children:
            return [row for row in rows if row["id"] not in removed]
        removed.update(children)


@pytest.mark.parametrize("seed", range(40))
def test_wo1_randomized_independent_live_and_old_pin_demands(seed, isolated_registry):
    rng = random.Random(seed)
    families = _live_families()
    current = _warm(_random_rows())
    older = []  # Strong references: older pins must outlive their weak entries.
    epoch = 1
    operations = ["create", "edit", "priority", "move", "hide-move", "delete-file", "refresh"]
    opening = rng.sample(operations, len(operations))
    exercised, demanded = set(), set()
    for step in range(160):
        rows = list(current.nodes_export["nodes"])
        operation = opening[step] if step < len(opening) else rng.choice(operations)
        exercised.add(operation)
        files = [row["id"] for row in rows if row["id"].startswith("file-")]
        if operation == "create":
            uid = f"file-new-{step}"
            rows.extend([
                {"id": uid, "name": f"{uid}.py", "note": f"Path: {uid}.py", "parent_id": "root"},
                {"id": f"sym-new-{step}", "name": f"f_new_{step}()", "note": f"AST_QUALNAME: f_new_{step}",
                 "parent_id": uid},
                {"id": f"note-new-{step}", "name": "new note", "parent_id": "dock"},
            ])
        elif operation in {"edit", "priority"}:
            index = rng.randrange(len(rows))
            change = ({"note": rows[index].get("note", "") + f"\nedit {step}"} if operation == "edit"
                      else {"priority": rng.randrange(-3, 10)})
            rows[index] = {**rows[index], **change}
        elif operation == "move":
            indices = [i for i, row in enumerate(rows) if row["id"].startswith(("sym-", "note-"))]
            index = rng.choice(indices)
            rows[index] = {**rows[index], "parent_id": rng.choice(["dock", *files])}
        elif operation == "hide-move" and files:
            uid = rng.choice(files)
            rows = [{**row, "parent_id": "root" if row.get("parent_id") == "hide" else "hide"}
                    if row["id"] == uid else row for row in rows]
        elif operation == "delete-file" and len(files) > 2:
            rows = _without_subtree(rows, rng.choice(files))

        older = (older + [current])[-6:]
        if operation == "refresh":
            rng.shuffle(rows)
            epoch += 1
            current = asyncio.run(_refresh_view(rows, epoch))
        else:
            current = view(rows, epoch=epoch)
        # A genuinely independent subset, not equivalent() at every write.
        # Fresh builds never install facts or advance another family's base.
        targets = [(current, name) for name in rng.sample(families, rng.randint(1, 3))]
        if rng.random() < 0.45:
            pinned = rng.choice(older)
            targets.extend((pinned, name) for name in rng.sample(families, rng.randint(1, 2)))
        for target, name in targets:
            demanded.add(name)
            try:
                _assert_family(target, name)
            except Exception as error:
                raise AssertionError((seed, step, operation, name, target is current)) from error
    # Some families have deliberately skipped many intervening views.
    for name in families:
        _assert_family(current, name)
    assert exercised == set(operations)
    assert demanded == set(families)
    assert all(spec.counters["unexpected_fresh_builds"] == 0 for spec in ci._FAMILIES.values())
