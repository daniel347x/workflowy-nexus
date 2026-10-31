"""I3: carried symbol extraction, logical visits, live operands and disk syntax.

The golden is the pre-index oracle. Fresh-build equivalence is test-only;
production never compares carried facts with a rebuild.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import fields, is_dataclass, replace
import threading

import pytest

from carried_index_harness import Meter, make_view, successor
from test_cache_metrics import pinned, reset_carried_facts
from test_carried_index import fresh, isolated_registry
from test_symbol_resolution_index import build_corpus, QUERIES
from workflowy_mcp import cache_index as ci
from workflowy_mcp.client import api_client_nexus as nexus

ROOT = "00000000-0000-0000-0000-000000000001"
FILE = "00000000-0000-0000-0000-0000000000f1"
OTHER_FILE = "00000000-0000-0000-0000-0000000000f2"
MAPPED = "10000000-0000-0000-0000-000000000004"
FOLDER = "00000000-0000-0000-0000-0000000000d0"
HIDE = "00000000-0000-0000-0000-0000000000a0"


def test_i3_carried_resolver_matches_the_pre_index_golden(monkeypatch, isolated_registry):
    import json
    from pathlib import Path
    from test_symbol_resolution_index import _install, _run_queries

    view = make_view(build_corpus())
    client = _install(monkeypatch, view.nodes_export["nodes"])
    with pinned(view):
        answers = _run_queries(client)
    assert answers == json.loads((Path(__file__).parent / "symbol_index_golden.json").read_text())
    assert ci.installed_facts(view, nexus.SYMBOLS) is not None


def canonical_symbols(facts):
    """Compare orders, not incidental integer/Fraction source-order labels."""
    return (
        dict(facts.fields), dict(facts.keys), dict(facts.headers),
        tuple(facts.root_order.values()),
        {root: tuple(shard.values()) for root, shard in facts.shards.items()},
        {uid: tuple(root for _position, root in visits) for uid, visits in facts.node_visits.items()},
        dict(facts.path_directory), dict(facts.repositories), dict(facts.path_users),
        dict(facts.header_users), dict(facts.children),
        tuple(sorted(facts.source_ranks, key=facts.source_ranks.__getitem__)),
    )


def outcome(view, query, *, carried):
    try:
        result = nexus._resolve_symbol_candidates_sync(
            view.nodes_export["nodes"], query.get("file_path"), query["symbol"], query.get("symbol_kind", "auto"),
            return_candidates_only=query.get("candidates", True), suppress_tags=query.get("suppress_tags"),
            scope_root_ids=query.get("scope_root_ids"), view=view if carried else None,
        )
        if isinstance(result, tuple):
            # The map is an internal data operand, not serialized reply content.
            return result[:2] + result[3:]
        return result
    except Exception as error:
        return type(error).__name__, str(error)


@pytest.mark.parametrize("mutation", [
    "rm1", "rm2", "rm3", "rm4", "rm5", "rm6", "rm7", "rm8",
    "header", "root", "hide", "folder-name", "folder-path",
])
def test_i3_t1_t2_golden_queries_and_all_fact_orders_after_endpoint_changes(isolated_registry, mutation):
    before = make_view([*build_corpus(), {"id": "ordinary", "name": "ordinary", "note": "outside mapping"}])
    old = ci.index_facts(before, nexus.SYMBOLS)
    rows = list(before.nodes_export["nodes"])
    edits = {
        "rm1": {"ordinary": {"note": "edited"}},
        "rm2": {MAPPED: {"priority": -100}},
        "rm3": {MAPPED: {"parent_id": OTHER_FILE}},
        "rm6": {MAPPED: {"name": "ƒ changed()", "note": "AST_QUALNAME: changed\n"}},
        "header": {FILE: {"note": "Path: renamed.py"}},
        "root": {ROOT: {"note": "Root: /changed/repository"}},
        "hide": {HIDE: {"name": "visible now"}},
        "folder-name": {FOLDER: {"name": "📂 renamed"}},
        "folder-path": {FOLDER: {"note": "Path: renamed"}},
    }
    if mutation in edits:
        after = successor(before, edits[mutation])
    elif mutation == "rm4":
        after = make_view([*rows, {"id": "new", "name": "ƒ helper()", "note": "AST_QUALNAME: helper", "parent_id": FILE}])
    elif mutation == "rm5":
        after = make_view([row for row in rows if row["id"] not in {MAPPED, FOLDER}])
    elif mutation == "rm7":
        after = make_view([dict(row) for row in reversed(rows)], epoch=2)
    else:
        after = before  # archive-only activity does not publish a live view
    facts = ci.index_facts(after, nexus.SYMBOLS)
    assert canonical_symbols(facts) == canonical_symbols(fresh(after, nexus.SYMBOLS))
    if mutation in {"rm1", "rm2", "rm8"}:
        assert facts.fields is old.fields and facts.keys is old.keys
    queries = QUERIES + [
        {"symbol": "helper", "scope_root_ids": [OTHER_FILE]},
        {"symbol": "fetch_all", "scope_root_ids": [OTHER_FILE]},
        {"symbol": "fetch_all", "suppress_tags": ["wfy-suppress"], "scope_root_ids": [OTHER_FILE]},
    ]
    for query in queries:
        for candidates in (True, False):
            q = {**query, "candidates": candidates}
            assert outcome(after, q, carried=True) == outcome(after, q, carried=False), (mutation, q)
    assert ci.counters_snapshot()[nexus.SYMBOLS]["fresh_builds"] == 1


def legacy_visits(view):
    """Independent old per-root stack walk, including HIDE's root-only rule."""
    nodes, children = view.nodes_by_id, {}
    for row in view.nodes_export["nodes"]:
        parent = row.get("parent_id") or row.get("parentId")
        if parent:
            children.setdefault(str(parent), []).append(str(row["id"]))
    result = []
    for uid, row in nodes.items():
        if not nexus.parse_path_or_root_from_note(str(row.get("note") or row.get("no") or "")):
            continue
        current, seen, hidden = uid, set(), False
        while current and current not in seen:
            seen.add(current)
            record = nodes.get(current)
            if not record:
                break
            if nexus._symres_is_hide_cartographer_node(record):
                hidden = True
                break
            parent = record.get("parent_id") or record.get("parentId")
            current = str(parent) if parent else None
        if hidden:
            continue
        stack, seen = [uid], set()
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            if node in nodes:
                result.append((node, uid))
                stack.extend(children.get(node, ()))
    return result


def test_i3_logical_visits_preserve_cycles_root_order_and_first_owner(isolated_registry):
    rows = [
        {"id": "repo", "note": "Root: /one", "parent_id": "c"},
        {"id": "a", "note": "Path: a.py", "parent_id": "repo"},
        {"id": "b", "name": "ƒ same()", "note": "AST_QUALNAME: same", "parent_id": "a"},
        {"id": "c", "note": "Path: c.py", "parent_id": "b"},
        {"id": "hidden", "name": "HIDE CARTOGRAPHER", "parent_id": "repo"},
        {"id": "hidden-file", "note": "Path: hidden.py", "parent_id": "hidden"},
        {"id": "h", "name": "ƒ still_visited()", "parent_id": "hidden-file"},
    ]
    before = make_view(rows)
    assert list(ci.index_facts(before, nexus.SYMBOLS).all_visits()) == legacy_visits(before)
    expected = outcome(before, {"symbol": "same"}, carried=True)
    assert expected["candidates"][0]["file_path"] == "/one"
    after = make_view(list(reversed(before.nodes_export["nodes"])), epoch=2)
    facts = ci.index_facts(after, nexus.SYMBOLS)
    assert list(facts.all_visits()) == legacy_visits(after)
    assert canonical_symbols(facts) == canonical_symbols(fresh(after, nexus.SYMBOLS))
    assert outcome(after, {"symbol": "same"}, carried=True) == outcome(after, {"symbol": "same"}, carried=False)


def test_i3_mapped_sequences_orphans_and_header_dependencies(isolated_registry):
    import random

    rng = random.Random(3603)
    current = make_view(build_corpus())
    ci.index_facts(current, nexus.SYMBOLS)
    for step in range(24):
        rows = list(current.nodes_export["nodes"])
        if step % 6 == 0:
            rng.shuffle(rows)
            after = make_view(rows, epoch=step + 2)
        elif step % 6 == 1:
            after = successor(current, {FOLDER: {"parent_id": "missing"}})
        elif step % 6 == 2:
            after = make_view([*rows, {"id": "missing", "note": f"Root: /orphan-{step}"}]) if "missing" not in current.nodes_by_id else successor(current, {"missing": {"note": f"Root: /orphan-{step}"}})
        elif step % 6 == 3:
            after = successor(current, {FOLDER: {"parent_id": ROOT, "name": f"📂 folder-{step}"}})
        elif step % 6 == 4:
            after = successor(current, {FILE: {"note": f"Path: file-{step}.py"}, MAPPED: {"parent_id": OTHER_FILE}})
        else:
            after = successor(current, {HIDE: {"name": "HIDE CARTOGRAPHER" if step % 12 == 5 else "visible"}})
        facts = ci.index_facts(after, nexus.SYMBOLS)
        assert canonical_symbols(facts) == canonical_symbols(fresh(after, nexus.SYMBOLS)), step
        assert list(facts.all_visits()) == legacy_visits(after), step
        current = after


def test_i3_t3_extraction_counts_and_actual_resolver_rebuild_mutant(monkeypatch, isolated_registry):
    before = make_view([*build_corpus(), {"id": "ordinary", "note": "outside"}])
    ci.index_facts(before, nexus.SYMBOLS)
    seen, extract = [], nexus._SymbolResolutionIndex._fields_for

    def counted(node):
        seen.append(node["id"])
        return extract(node)

    monkeypatch.setattr(nexus._SymbolResolutionIndex, "_fields_for", staticmethod(counted))
    for uid, edit, expected in (("ordinary", {"note": "rm1"}, []),
                                (MAPPED, {"priority": -1}, []),
                                (MAPPED, {"note": "AST_QUALNAME: changed"}, [MAPPED])):
        after = successor(before, {uid: edit})
        seen.clear()
        ci.index_facts(after, nexus.SYMBOLS)
        assert seen == expected
        before = after
    real = nexus._resolve_symbol_candidates_sync

    def whole_build_mutant(*args, **kwargs):
        kwargs["view"] = None  # actually substitutes the private whole fresh kernel
        return real(*args, **kwargs)

    seen.clear()
    expected = outcome(before, {"symbol": "helper"}, carried=True)
    assert seen == []
    monkeypatch.setattr(nexus, "_resolve_symbol_candidates_sync", whole_build_mutant)
    assert outcome(before, {"symbol": "helper"}, carried=True) == expected
    with pytest.raises(AssertionError):
        assert seen == [], "a same-view read re-extracted mapped records"
    assert set(seen) == set(ci.installed_facts(before, nexus.SYMBOLS).fields)


def test_i3_facts_retain_no_source_container_or_view(isolated_registry):
    view = make_view(build_corpus())
    facts = ci.index_facts(view, nexus.SYMBOLS)
    forbidden = {id(view), id(view.nodes_export), id(view.nodes_export["nodes"]), id(view.nodes_by_id),
                 *(id(record) for record in view.nodes_by_id.values())}

    def assert_pure(candidate):
        seen, stack = set(), [candidate]
        while stack:
            value = stack.pop()
            assert id(value) not in forbidden
            if id(value) in seen:
                continue
            seen.add(id(value))
            if is_dataclass(value):
                stack.extend(getattr(value, item.name) for item in fields(value))
            elif isinstance(value, Mapping):
                # FactMap's dataclass/AVL payload is followed above; inspect
                # any other immutable Mapping containers by their payloads too.
                stack.extend(value.keys())
                stack.extend(value.values())
            elif isinstance(value, (tuple, list, frozenset, set)):
                stack.extend(value)
        assert seen

    assert_pure(facts)
    planted = replace(facts, fields=ci.FactMap.from_items([
        *facts.fields.items(), ("planted-source-record", view.nodes_by_id[FILE]),
    ]))
    with pytest.raises(AssertionError):
        assert_pure(planted)


def test_i3_fresh_and_carry_never_observe_disk(monkeypatch, isolated_registry):
    def forbidden(*args, **kwargs):
        pytest.fail("disk observation entered carried syntax")

    for name in ("exists", "isfile", "realpath"):
        monkeypatch.setattr(nexus.os.path, name, forbidden)
    before = make_view(build_corpus())
    ci.index_facts(before, nexus.SYMBOLS)
    after = successor(before, {ROOT: {"note": "Root: /changed"}, FOLDER: {"name": "📂 renamed"}})
    assert canonical_symbols(ci.index_facts(after, nexus.SYMBOLS)) == canonical_symbols(fresh(after, nexus.SYMBOLS))


def test_i3_o1_file_root_doubling_has_flat_query_setup(monkeypatch, isolated_registry):
    shapes = []
    for count in (30_000, 60_000):
        reset_carried_facts()
        gauge = Meter()
        with monkeypatch.context() as mp, gauge.active(mp):
            view = make_view([*build_corpus(), *(
                {"id": f"file-{i}", "note": f"Path: /unrelated/{i}.py", "name": f"{i}.py"}
                for i in range(count))])
            ci.index_facts(view, nexus.SYMBOLS)
            with gauge.phase("same"):
                for path in (None, "server.py", "repo/server.py", "/nbbw/repo/server.py"):
                    answer = outcome(view, {"symbol": "Client.fetch", "file_path": path}, carried=True)
                    assert answer["match_count"] == 1
            counts = gauge.phase_counts("same")
            assert counts["row_iter"] == counts["map_iter"] == counts["account_copies"] == 0
            assert counts["field_reads"] < 200
            shapes.append(counts)
    assert shapes[0] == shapes[1]


def test_i3_path_fallback_appears_without_a_new_view(tmp_path, isolated_registry):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "actual").mkdir()
    before = make_view([
        {"id": "root", "note": f"Root: {repo}"},
        {"id": "folder", "name": "📂 actual", "note": "Path: stale", "parent_id": "root"},
        {"id": "file", "name": "🐍 target.py", "note": "Path: target.py", "parent_id": "folder"},
        {"id": "symbol", "name": "ƒ target()", "note": "AST_QUALNAME: target", "parent_id": "file"},
    ])
    facts = ci.index_facts(before, nexus.SYMBOLS)
    query = {"symbol": "target", "symbol_kind": "ast", "file_path": str(repo / "actual" / "target.py")}
    first = outcome(before, query, carried=True)
    assert first == outcome(before, query, carried=False)
    assert isinstance(first, tuple) and "no FILE node" in first[1]
    (repo / "actual" / "target.py").write_text("def target(): pass\n", encoding="utf-8")
    second = outcome(before, query, carried=True)
    assert second == outcome(before, query, carried=False)
    assert second["match_count"] == 1
    assert ci.installed_facts(before, nexus.SYMBOLS) is facts
    assert set(facts.file_root_ids(query["file_path"])) == {"file"}


def test_i3_exact_stage_fallthrough_logs_once_and_keeps_full_pass(monkeypatch, isolated_registry):
    before = make_view(build_corpus())
    log = []
    monkeypatch.setattr(nexus._ClientLogger, "info", lambda self, message, *args, **kw: log.append((message, args)))
    assert outcome(before, {"symbol": "Client.fetch"}, carried=True)["match_count"] == 1
    assert log == []
    answer = outcome(before, {"symbol": "etch_a"}, carried=True)
    assert answer == outcome(before, {"symbol": "etch_a"}, carried=False)
    assert len(log) == 2  # exactly one for each of those two fallthrough calls
    assert all(row[0] == "symbol exact-stage fallthrough: symbol=%r kind=%r file_path=%r" for row in log)
    facts = ci.installed_facts(before, nexus.SYMBOLS)
    assert list(facts.all_visits()) == legacy_visits(before)


def test_i3_live_worker_operand_empty_context_and_large_carry_off_loop(monkeypatch, isolated_registry):
    from functools import partial
    import contextvars
    from coherence_harness import make_boundary_capable
    from workflowy_mcp.coherence.operation_cache import current_operation_cache, cache_operation_boundary

    before = make_view(build_corpus())
    ci.index_facts(before, nexus.SYMBOLS)
    rows = list(before.nodes_export["nodes"])
    rows.extend({"id": f"added-{i}", "parent_id": FILE, "name": f"ƒ added_{i}()",
                 "note": f"AST_QUALNAME: added_{i}"} for i in range(600))
    after = make_view(rows)
    client = make_boundary_capable(object.__new__(nexus.WorkFlowyClientNexus), nodes=[])
    client._capture_view_and_dirty = lambda: (after, frozenset())
    loop_thread, threads = threading.get_ident(), []
    carry = ci._FAMILIES[nexus.SYMBOLS].patch_facts

    def counted_carry(*args):
        assert current_operation_cache(required=False) is None
        threads.append(threading.get_ident())
        return carry(*args)

    monkeypatch.setattr(ci._FAMILIES[nexus.SYMBOLS], "patch_facts", counted_carry)
    to_thread, proof = asyncio.to_thread, ci.pinned_view

    async def empty_worker(function, *args, **kwargs):
        return await to_thread(contextvars.Context().run, partial(function, *args, **kwargs))

    def loop_proof(*args):
        assert threading.get_ident() == loop_thread, "worker used a Context proof"
        return proof(*args)

    monkeypatch.setattr(asyncio, "to_thread", empty_worker)
    monkeypatch.setattr(ci, "pinned_view", loop_proof)

    async def scenario():
        async with cache_operation_boundary(client, "i3-symbols"):
            answer = await client.read_uuid_from_symbol(None, "added_599")
            assert answer["match_count"] == 1
            assert ci.installed_facts(after, nexus.SYMBOLS) is not None
            assert await ci.index_facts_async(after, nexus.SYMBOLS) is ci.installed_facts(after, nexus.SYMBOLS)

    asyncio.run(scenario())
    assert threads and loop_thread not in threads
    assert ci.counters_snapshot()[nexus.SYMBOLS]["fresh_builds"] == 1


def test_i3_symbols_warm_and_refresh_seed_use_the_same_kernel(isolated_registry):
    before = make_view(build_corpus())
    ci.install_lineage_seed(before.nodes_export, before, None)
    assert canonical_symbols(ci.installed_facts(before, nexus.SYMBOLS)) == canonical_symbols(fresh(before, nexus.SYMBOLS))
    after = successor(before, {FOLDER: {"name": "📂 renamed", "note": "Path: renamed"}})
    asyncio.run(ci.prepare_lineage_seed(after.nodes_export))
    ci.install_lineage_seed(after.nodes_export, after, "full_refresh")
    assert canonical_symbols(ci.installed_facts(after, nexus.SYMBOLS)) == canonical_symbols(fresh(after, nexus.SYMBOLS))
    assert ci.counters_snapshot()[nexus.SYMBOLS]["seeds_installed"] == 2


def test_i3_q2_environment_expansion_is_syntax_not_disk(tmp_path, monkeypatch, isolated_registry):
    monkeypatch.setenv("I3_PATH_SEGMENT", "expanded")
    root = tmp_path / "expanded"
    root.mkdir()
    target = root / "file.py"
    target.write_text("def needle(): pass\n", encoding="utf-8")
    view = make_view([
        {"id": "root", "note": f"Root: {tmp_path}/$I3_PATH_SEGMENT"},
        {"id": "file", "note": "Path: file.py", "parent_id": "root"},
        {"id": "fn", "name": "needle", "note": "AST_QUALNAME: needle", "parent_id": "file"},
    ])
    with monkeypatch.context() as mp:
        def no_disk(*args, **kwargs):
            pytest.fail("Q2 expansion observed disk during a family build")
        for name in ("exists", "isfile", "realpath"):
            mp.setattr(nexus.os.path, name, no_disk)
        facts = ci.index_facts(view, nexus.SYMBOLS)
    query = {"symbol": "needle", "symbol_kind": "ast", "file_path": str(target)}
    assert outcome(view, query, carried=True) == outcome(view, query, carried=False)
    assert outcome(view, query, carried=True)["match_count"] == 1
    assert facts.mapped_header_ids([str(target)]) == ("file",)
    assert facts.mapped_header_ids([f"{tmp_path}/$I3_PATH_SEGMENT/file.py"]) == ("file",)


def old_fix_answer(cache, requested):
    """The old exact-file / longest-folder rule over its original full pass."""
    from workflowy_mcp import beacon_fix as fix
    from beacon_findings import canonical_beacon_file
    import os
    key = canonical_beacon_file(os.path.realpath(requested))
    entries = fix.mapped_path_index(cache)
    exact = [entry for entry in entries if entry["kind"] == "file" and entry["canonical_file"] == key]
    if exact:
        return exact[0]
    folders = [entry for entry in entries if entry["kind"] == "folder" and (
        key == entry["canonical_file"] or key.startswith(entry["canonical_file"].rstrip("/\\") + "/"))]
    return max(folders, key=lambda entry: len(entry["canonical_file"]), default=None)


def test_i3_q1_exact_fix_hit_uses_only_directory_and_hidden_headers(tmp_path, monkeypatch, isolated_registry):
    from workflowy_mcp import beacon_fix as fix
    from beacon_findings import canonical_beacon_file
    path = tmp_path / "hit.py"
    path.write_text("x = 1\n", encoding="utf-8")
    view = make_view([
        {"id": "hide", "name": "HIDE CARTOGRAPHER"},
        {"id": "file", "parent_id": "hide", "note": f"Path: {path}"},
    ])
    facts = ci.index_facts(view, nexus.SYMBOLS)
    assert "file" not in facts.roots and "file" in facts.headers
    expected = old_fix_answer(view.nodes_by_id, str(path))
    monkeypatch.setattr(fix, "mapped_path_index", lambda *a: pytest.fail("exact FILE walked headers"))
    assert fix._requested_path_entries(view.nodes_by_id, [str(path)], facts=facts) == {
        canonical_beacon_file(str(path)): expected}


def test_i3_q1_alias_retarget_folder_and_miss_keep_full_pass(tmp_path, monkeypatch, isolated_registry):
    from workflowy_mcp import beacon_fix as fix
    from beacon_findings import canonical_beacon_file
    import os
    one, two, link = tmp_path / "one.py", tmp_path / "two.py", tmp_path / "link.py"
    one.write_text("one = 1\n", encoding="utf-8")
    two.write_text("two = 2\n", encoding="utf-8")
    link.symlink_to(one)
    view = make_view([
        {"id": "root", "note": f"Root: {tmp_path}"},
        {"id": "alias", "note": f"Path: {link}", "parent_id": "root"},
    ])
    facts = ci.index_facts(view, nexus.SYMBOLS)
    original, scans, logs = fix.mapped_path_index, [], []
    def scan(cache):
        scans.append(cache)
        return original(cache)
    monkeypatch.setattr(fix, "mapped_path_index", scan)
    monkeypatch.setattr(nexus._ClientLogger, "info", lambda self, msg, *a, **kw: logs.append((msg, a)))
    for requested in (str(one), str(tmp_path / "unmapped.py"), str(tmp_path)):
        expected = old_fix_answer(view.nodes_by_id, requested)
        scans.clear(); logs.clear()
        answer = fix._requested_path_entries(view.nodes_by_id, [requested, requested], facts=facts)
        assert answer[canonical_beacon_file(os.path.realpath(requested))] == expected
        assert len(scans) == 1 and len(logs) == 2
        assert all(row[0] == "beacon.fix directory fallthrough: requested_path=%r stage=%s" for row in logs)
    link.unlink()
    link.symlink_to(two)
    expected = old_fix_answer(view.nodes_by_id, str(two))
    scans.clear(); logs.clear()
    assert fix._requested_path_entries(view.nodes_by_id, [str(two)], facts=facts)[canonical_beacon_file(str(two))] == expected
    assert len(scans) == len(logs) == 1
    assert ci.installed_facts(view, nexus.SYMBOLS) is facts


def test_i3_q1_same_disk_alias_tie_is_the_ruled_residual(tmp_path, isolated_registry):
    from workflowy_mcp import beacon_fix as fix
    from beacon_findings import canonical_beacon_file
    actual, alias = tmp_path / "actual.py", tmp_path / "alias.py"
    actual.write_text("x = 1\n", encoding="utf-8")
    alias.symlink_to(actual)
    view = make_view([
        {"id": "earlier-alias", "note": f"Path: {alias}"},
        {"id": "direct-file", "note": f"Path: {actual}"},
    ])
    assert old_fix_answer(view.nodes_by_id, str(actual))["node_id"] == "earlier-alias"
    answer = fix._requested_path_entries(view.nodes_by_id, [str(actual)], facts=ci.index_facts(view, nexus.SYMBOLS))
    assert answer[canonical_beacon_file(str(actual))]["node_id"] == "direct-file"


def test_i3_q1_private_archive_marked_map_keeps_its_old_answer(tmp_path):
    from workflowy_mcp import beacon_fix as fix
    from beacon_findings import canonical_beacon_file
    target = tmp_path / "private.py"
    target.write_text("x = 1\n", encoding="utf-8")
    private = {"archived": {"id": "archived", "note": f"Path: {target}", "_nexus_archive": True}}
    assert fix._requested_path_entries(private, [str(target)])[canonical_beacon_file(str(target))] == old_fix_answer(private, str(target))
