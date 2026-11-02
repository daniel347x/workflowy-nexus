"""I4: carried footprint equivalence, scoped work and corpus generations."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextvars
from dataclasses import replace
import threading
import time

import pytest

from workflowy_mcp import archive_store as archives, cache_index as ci
from workflowy_mcp.archive_context import ARCHIVE_RECORD_KEY, ArchiveOperationState
from workflowy_mcp.server import _archive_left_out_count
from carried_index_harness import Meter, account_rows, leaf_id, make_view, successor
from test_archive_store import _archive_bytes, _rec
from test_carried_index import isolated_registry, fresh

ROOT = "abcd0000-0000-4000-8000-000000000001"
CHILD = "abcd0000-0000-4000-8000-000000000002"
NESTED = "abcd0001-0000-4000-8000-000000000003"


def write_archive(folder, name="a.json", root=ROOT, parent="parent", *, title="[ap:ARC1] Archive"):
    rows = [_rec(root, name=title, parent_id=parent)]
    if root == ROOT:
        rows.append(_rec(CHILD, name="[ap:ARC2] Child", parent_id=root))
    path = folder / name
    path.write_bytes(_archive_bytes(rows, node_id=root))
    return path


@pytest.fixture
def corpus(tmp_path, isolated_registry):
    write_archive(tmp_path)
    write_archive(tmp_path, "nested.json", NESTED, CHILD, title="[ap:NEST1] Nested")
    store = archives.ArchiveStore(folder_provider=lambda: str(tmp_path))
    archives.set_archive_store_for_tests(store)
    try:
        yield tmp_path, store
    finally:
        archives.set_archive_store_for_tests(None)


def live_rows():
    return [_rec("parent", name="Parent"), _rec("other", name="Other"),
            _rec("child", parent_id="parent", priority=3),
            *(_rec(f"n{i}", parent_id="other", priority=i) for i in range(120))]


def assert_equivalent(store, view):
    actual = store.footprint_for(view)
    assert dict(actual) == dict(fresh(view, "archive"))
    assert dict(ci.index_facts(view, archives.ARCHIVE_TOPOLOGY)) == dict(fresh(view, archives.ARCHIVE_TOPOLOGY))
    return actual


@pytest.mark.parametrize("mutation", range(1, 9))
def test_i4_t4_rm1_rm8_and_augmented_equivalence(corpus, mutation):
    folder, store = corpus
    before = make_view(live_rows())
    original = assert_equivalent(store, before)
    if mutation == 1:
        after = successor(before, {"n0": {"note": "growth 📊" * 600}})
    elif mutation == 2:
        after = successor(before, {"child": {"priority": 9.8}})
    elif mutation == 3:
        after = successor(before, {"parent": {"parent_id": "other"}})
    elif mutation == 4:
        after = make_view([*before.nodes_export["nodes"], *(_rec(f"add{i}", parent_id="parent") for i in range(20))])
    elif mutation == 5:
        after = make_view([row for row in before.nodes_export["nodes"] if row["id"] not in {"parent", "child"}])
    elif mutation == 6:
        after = successor(before, {"n0": {"note": "AST_QUALNAME: mapped\nbody"}})
    elif mutation == 7:
        after = make_view([dict(row) for row in reversed(before.nodes_export["nodes"])])
    else:
        # RM8 changes only the corpus; the exact live view stays pinned.
        write_archive(folder, "new.json", "abcd0002-0000-4000-8000-000000000004", "other")
        after = before
    carried = assert_equivalent(store, after)
    assert_equivalent(store, before)  # old pinned reads remain valid
    if mutation == 1:
        assert carried.visible_ids is original.visible_ids
        assert carried.planted_chains is original.planted_chains
    overlay = store.overlay_for(after)
    if overlay is not None:
        augmented = overlay.augmented_view
        assert ci._ENTRIES[id(augmented)].base() is after
        live_base = ci._FAMILIES["archive"].base
        assert_equivalent(store, augmented)
        assert ci._FAMILIES["archive"].base is live_base
        assert set(ci.index_facts(augmented, "archive").marked_ids) == set(overlay.by_id)


def test_i4_t4_multiview_chains_markers_and_parent_display(corpus):
    _, store = corpus
    current = make_view(live_rows())
    first = assert_equivalent(store, current)
    assert first.planted_chains[str(_ / "nested.json")] == frozenset({CHILD, ROOT, "parent"})
    for index in range(12):
        current = successor(current, {
            "parent": {"name": f"Parent {index}", "parent_id": "other" if index % 2 else None},
            "n0": {ARCHIVE_RECORD_KEY: {"state": "active"} if index % 2 else None},
            "child": {"priority": index},
        })
        if not index % 2:
            current = make_view([
                {key: value for key, value in row.items() if key != ARCHIVE_RECORD_KEY}
                if row["id"] == "n0" else row for row in current.nodes_export["nodes"]
            ])
        facts = assert_equivalent(store, current)
        assert ("n0" in facts.marked_ids) == bool(index % 2)
        assert next(row for row in facts.files if row.name == "a.json").planted_under_name == f"Parent {index}"


def test_i4_visibility_carry_reads_only_changed_overlap_components(corpus, monkeypatch):
    folder, store = corpus
    write_archive(folder, "disjoint.json", "dddddddd-0000-4000-8000-000000000004", "other")
    before = make_view(live_rows())
    assert_equivalent(store, before)
    visited = []
    actual = archives._visible_records_of
    def counted(item, claimed):
        visited.append(item["name"])
        return actual(item, claimed)
    monkeypatch.setattr(archives, "_visible_records_of", counted)
    after = make_view([*before.nodes_export["nodes"], _rec(CHILD, parent_id="other")])
    carried = store.footprint_for(after)
    assert visited == ["a.json"]
    assert CHILD not in carried.visible_ids
    assert NESTED in carried.visible_ids  # now planted under the restored live child
    assert carried.planted_chains[str(folder / "nested.json")] == frozenset({CHILD, "other"})
    assert dict(carried) == dict(fresh(after, "archive"))


def test_i4_corpus_facts_are_immutable_and_share_parse_records(corpus):
    _, store = corpus
    view = make_view(live_rows())
    facts = store.footprint_for(view)
    item = next(iter(facts.corpus.values()))
    first = item["document"]["nodes"][0]
    assert first is item["records_by_id"][first["id"]]
    with pytest.raises(TypeError):
        first["name"] = "mutated"
    with pytest.raises(TypeError):
        facts.corpus["new-file"] = {}


@pytest.mark.parametrize("event", ("add", "remove", "change", "remount"))
def test_i4_t3_rm8_no_live_publication(corpus, event):
    folder, store = corpus
    view = make_view(live_rows())
    before = assert_equivalent(store, view)
    live_identity = ci.index_facts(view, "identity")
    if event == "add":
        write_archive(folder, "new.json", "dddddddd-0000-4000-8000-000000000004", "other")
    elif event == "remove":
        (folder / "a.json").unlink()
    elif event == "change":
        write_archive(folder, title="[ap:NEWCORE] changed archive")
    else:
        store.write_mount_parent("a.json", "other")
    after = assert_equivalent(store, view)
    assert after.generation != before.generation
    assert ci.index_facts(view, "identity") is live_identity
    state = ArchiveOperationState()
    state.note_scope_roots(["parent"])
    assert _archive_left_out_count(after, state) == _archive_left_out_count(fresh(view, "archive"), state)
    for handle in (ROOT, ROOT[:8], CHILD, NESTED, "absent00"):
        assert store.lookup(handle, "uuid", live_view=view) == archives._lookup_uuid(fresh(view, "archive"), handle, exact_only=False)
    assert store.all_ap_cores() == dict(store.all_ap_cores())
    with pytest.raises(TypeError):
        store.all_ap_cores()["NOPE"] = "cannot mutate"


def test_i4_directory_exact_prefix_case_hyphens_shadow_and_no_sort(corpus, monkeypatch):
    _, store = corpus
    view = make_view(live_rows())
    facts = assert_equivalent(store, view)
    assert archives._lookup_uuid(facts, ROOT, exact_only=False) == ROOT
    assert archives._lookup_uuid(facts, ROOT.upper().replace("-", ""), exact_only=True) == ROOT
    assert archives._lookup_uuid(facts, ROOT[:7], exact_only=False) is None
    assert archives._lookup_uuid(facts, ROOT[:8], exact_only=False) is None  # two ids
    assert archives._lookup_uuid(facts, NESTED[:8], exact_only=False) == NESTED
    assert archives._lookup_uuid(facts, NESTED[:8], exact_only=True) is None
    def forbidden(*args, **kwargs):
        raise AssertionError("lookup sorted visible ids")
    monkeypatch.setattr(archives, "sorted", forbidden, raising=False)
    assert archives._lookup_uuid(facts, NESTED[:8], exact_only=False) == NESTED
    monkeypatch.delattr(archives, "sorted")
    restored = make_view([*view.nodes_export["nodes"], _rec(CHILD, name="restored live")])
    restored_facts = assert_equivalent(store, restored)
    assert CHILD not in restored_facts.visible_ids
    assert store.lookup(CHILD, "uuid", live_view=restored, exact_only=True) is None


def test_i4_topology_falsy_or_and_exact_sibling_max(corpus):
    _, store = corpus
    rows = [_rec("none", priority=5), _rec("zero", parent_id=0, priority=7),
            _rec("false", parent_id=False, priority=11), _rec("empty", parent_id="", priority=13),
            _rec("bool-priority", priority=True), _rec("text-priority", priority="1000"),
            _rec("camel", parent_id=None, parentId="parent", priority=8.9),
            _rec("snake", parent_id="parent", parentId="other", priority=6), _rec("parent")]
    view = make_view(rows)
    topology = ci.index_facts(view, archives.ARCHIVE_TOPOLOGY)
    def old_max(parent):
        best = -1
        for row in view.nodes_by_id.values():
            raw = row.get("parent_id") or row.get("parentId")
            if (bool(raw) if parent is None else raw != parent):
                continue
            priority = row.get("priority")
            if isinstance(priority, bool) or not isinstance(priority, (int, float)):
                continue
            best = max(best, int(priority))
        return best
    for parent in (None, "parent", "other", "empty-group"):
        assert archives._archive_sibling_max(view, topology, parent) == old_max(parent)
    assert archives._archive_sibling_max(view, topology, None) == 13
    assert archives._archive_sibling_max(view, topology, "parent") == 8
    assert_equivalent(store, view)


def test_i4_no_parse_or_classification_under_mutex(corpus, monkeypatch):
    folder, store = corpus
    real_parse, real_classify = store._parse_file, store._classify
    visits = []
    def checked(function):
        def run(*args, **kwargs):
            assert store._mutex.acquire(blocking=False), "CPU work holds archive mutex"
            store._mutex.release()
            visits.append(function.__name__)
            return function(*args, **kwargs)
        return run
    monkeypatch.setattr(store, "_parse_file", checked(real_parse))
    monkeypatch.setattr(store, "_classify", checked(real_classify))
    view = make_view(live_rows())
    assert store.inventory(view)
    assert store.overlay_for(view)
    assert set(visits) == {"_parse_file", "_classify"}
    # A slow changed-file parse in another thread does not own the mutex.
    started, release = threading.Event(), threading.Event()
    thread = threading.get_ident()
    def slow(*args, **kwargs):
        if threading.get_ident() != thread:
            started.set()
            assert release.wait(10)
        return real_parse(*args, **kwargs)
    monkeypatch.setattr(store, "_parse_file", slow)
    write_archive(folder, title="[ap:CHANGED] Longer changed title")
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(contextvars.Context().run, store.ensure_loaded)
        try:
            assert started.wait(10)
            assert store._mutex.acquire(blocking=False)
            store._mutex.release()
            assert store.all_ap_cores().get("CHANGED")
        finally:
            release.set()
        future.result(timeout=10)


def test_i4_t6_startup_load_uses_handed_view_in_empty_context(corpus, monkeypatch):
    _, store = corpus
    caller = contextvars.ContextVar("i4-startup-caller", default=None)
    caller.set("must not reach the data worker")
    loop_thread = threading.get_ident()
    threads = []
    parse = store._parse_file
    def observed(*args, **kwargs):
        assert caller.get() is None
        assert threading.get_ident() != loop_thread
        assert store._mutex.acquire(blocking=False)
        store._mutex.release()
        threads.append(threading.get_ident())
        return parse(*args, **kwargs)
    monkeypatch.setattr(store, "_parse_file", observed)
    view = make_view(live_rows())
    started = time.perf_counter()
    facts = asyncio.run(ci._data_worker(archives.load_archive_facts, view))
    elapsed = time.perf_counter() - started
    assert len(threads) == 2
    assert facts is ci.installed_facts(view, "archive")
    assert facts.visible_ids and elapsed >= 0  # recorded, never a speed gate
    print(f"I4-T6 startup load: {elapsed:.6f}s; worker threads={threads}")


def test_i4_deferred_priority_preserves_old_lookup_and_hint_failure_scope(corpus):
    _, store = corpus
    view = make_view([_rec("parent"), _rec("bad", parent_id="parent", priority=float("inf"))])
    assert_equivalent(store, view)  # composition/startup never raises
    assert store.lookup(ROOT, "uuid", live_view=view) is None
    assert store.miss_lookup(ROOT, "uuid", live_view=view) == (None, None)
    assert store.ap_hint_facts(view) == {"state": "A", "folder": "", "n": 0}
    with pytest.raises(OverflowError):
        store.overlay_for(view)  # only this consumer replays its old scoped error


def test_i4_irrelevant_write_and_queries_flat_at_account_doubling(corpus, monkeypatch):
    _, store = corpus
    samples = []
    for leaves in (30_000, 60_000):
        ci._ENTRIES.clear()
        for family in ci._FAMILIES.values():
            family.base = None
            family.augmented_base = None
        # I6 carries decoration across live views too. Reset the ONE holder
        # with the registry so both account sizes measure the same cold query,
        # not a cold 30k composition against a warm 60k composition.
        store._overlay_slot = None
        gauge = Meter()
        with monkeypatch.context() as mp, gauge.active(mp):
            before = make_view([*account_rows(leaves), _rec("parent")])
            store.footprint_for(before)
            after = successor(before, {leaf_id(0): {"note": "ordinary write"}})
            gauge.reset()
            asyncio.run(ci.index_facts_async(after, "archive"))
            with gauge.phase("query"):
                assert store.ap_hint_facts(after)["n"] == 2
                assert store.lookup(NESTED[:8], "uuid", live_view=after) == NESTED
                assert store.overlay_for(after)
            patch, query = gauge.phase_counts("patch"), gauge.phase_counts("query")
            assert patch["row_iter"] == patch["map_iter"] == patch["account_copies"] == 0
            assert query["row_iter"] == query["map_iter"] == query["account_copies"] == 0
            samples.append((patch, query))
    assert samples[0] == samples[1]


def test_i4_old_overlay_account_walk_and_uuid_sort_mutants_are_red(corpus, monkeypatch):
    _, store = corpus
    gauge = Meter()
    with gauge.active(monkeypatch):
        view = make_view([*account_rows(128), _rec("parent")])
        facts = store.footprint_for(view)
        with gauge.phase("new"):
            assert store._build_overlay(view, facts) is not None
        assert gauge.phase_counts("new")["map_iter"] == 0
        original = store._build_overlay
        def old_scan(live_view, footprint=None):
            # 4e2db4a's removed _live_sibling_max account walk, planted back
            # in the real overlay owner; outputs remain the same.
            best = -1
            for node in live_view.nodes_by_id.values():
                node_parent = node.get("parent_id") or node.get("parentId")
                if node_parent != "parent":
                    continue
                priority = node.get("priority")
                if isinstance(priority, bool) or not isinstance(priority, (int, float)):
                    continue
                best = max(best, int(priority))
            return original(live_view, footprint)
        monkeypatch.setattr(store, "_build_overlay", old_scan)
        with gauge.phase("mutant"):
            assert store._build_overlay(view, facts).records == original(view, facts).records
        with pytest.raises(AssertionError):
            assert gauge.phase_counts("mutant")["map_iter"] == 0

    calls = []
    def counted_sorted(values, *args, **kwargs):
        calls.append(len(values))
        return sorted(values, *args, **kwargs)
    monkeypatch.setattr(archives, "sorted", counted_sorted, raising=False)
    assert archives._lookup_uuid(facts, NESTED[:8], exact_only=False) == NESTED
    assert calls == []
    current = archives._lookup_uuid
    def old_sort(footprint, supplied, *, exact_only):
        # 4e2db4a's per-query sorted(overlay.visible_ids), same answer.
        archives.sorted(footprint.visible_ids)
        return current(footprint, supplied, exact_only=exact_only)
    monkeypatch.setattr(archives, "_lookup_uuid", old_sort)
    assert archives._lookup_uuid(facts, NESTED[:8], exact_only=False) == NESTED
    with pytest.raises(AssertionError):
        assert calls == []


def test_i4_standalone_store_reuses_marker_facts_and_scan_mutant_is_red(corpus, monkeypatch):
    folder, _store = corpus
    # A separately constructed injected store keeps its own archive answers,
    # but must not introduce another per-call walk of the handed live view.
    private_store = archives.ArchiveStore(folder_provider=lambda: str(folder))
    samples = []
    for leaves in (30_000, 60_000):
        gauge = Meter()
        with monkeypatch.context() as mp, gauge.active(mp):
            view = make_view([*account_rows(leaves), _rec("parent")])
            private_store.footprint_for(view)
            gauge.reset()
            with gauge.phase("same-private-store"):
                assert private_store.lookup(NESTED[:8], "uuid", live_view=view) == NESTED
            query = gauge.phase_counts("same-private-store")
            assert query["map_lookup"] < 200
            assert query["map_iter"] < 200
            samples.append(query)
    assert samples[0] == samples[1]
    actual = archives._compose_archive
    def old_marker_scan(store, view, deps, *, markers=None):
        return actual(store, view, deps, markers=None if store is private_store else markers)
    monkeypatch.setattr(archives, "_compose_archive", old_marker_scan)
    gauge = Meter()
    with gauge.active(monkeypatch):
        view = make_view([*account_rows(512), _rec("parent")])
        private_store.footprint_for(view)
        with gauge.phase("mutant"):
            assert private_store.lookup(NESTED[:8], "uuid", live_view=view) == NESTED
        with pytest.raises(AssertionError):
            assert gauge.phase_counts("mutant")["map_lookup"] < 200


# --- I4 M20: all four map kinds, loop/handed worker, real old-scan mutants ---

@pytest.mark.parametrize("kind", ("live", "augmented", "private", "no-overlay"))
@pytest.mark.parametrize("worker", (False, True))
def test_i4_m20_four_maps_flat_private_and_old_scan_mutants(corpus, monkeypatch, kind, worker):
    from workflowy_mcp import archive_context as context
    from workflowy_mcp.client import api_client_nexus as nexus
    from test_cache_metrics import pinned, reset_carried_facts

    _, store = corpus
    live_id = ROOT[:-1] + "f"
    samples = []
    for leaves in (30_000, 60_000):
        reset_carried_facts()
        gauge = Meter()
        with monkeypatch.context() as mp, gauge.active(mp):
            source = [*account_rows(leaves), _rec("parent"), _rec(live_id)]
            if kind == "no-overlay":
                # Marker authority without any decorated overlay, even a None marker.
                source.append(_rec(ROOT, **{ARCHIVE_RECORD_KEY: None}))
            live = make_view(source)
            view = store.overlay_for(live).augmented_view if kind in {"augmented", "private"} else live
            nodes = view.nodes_by_id
            operand = None if kind == "private" else view if worker else ...
            facts = store.footprint_for(view)
            expected = frozenset(uid for uid, node in nodes.items() if context.is_archive_record(node))
            assert set(facts.marked_ids) == expected
            assert bool(expected) == (kind != "live")
            ci.index_facts(view, "identity")
            gauge.reset()
            loop_thread = threading.get_ident()
            proof = ci.pinned_view

            def loop_only(*args):
                assert threading.get_ident() == loop_thread, "worker Context proof"
                return proof(*args)

            mp.setattr(ci, "pinned_view", loop_only)

            def queries(phase):
                with gauge.phase(phase):
                    partition = nexus._archive_keys_of(nodes, view=operand)
                    assert set(partition) == expected
                    # The old store leg has NO live view in an empty worker
                    # Context. R8 hands marker data, never changes that store leg.
                    assert context.is_exact_archived_id(ROOT, nodes, view=operand) == (kind != "live" or not worker)
                    answers = []
                    for universe in ("auto", "live", "archive"):
                        for handle in (live_id, ROOT, ROOT[:8], NESTED[:8], "eeeeeeee", ROOT[:-1] + "e"):
                            answer = nexus.resolve_uuid_like_node_handle(handle, nodes, universe=universe, view=operand)
                            assert answer["nodes_by_id"] is nodes
                            answers.append({key: value for key, value in answer.items() if key != "nodes_by_id"})
                    return answers

            def run(phase):
                with pinned(view):
                    if worker:
                        with ThreadPoolExecutor(max_workers=1) as pool:
                            return pool.submit(contextvars.Context().run, queries, phase).result(timeout=30)
                    return queries(phase)

            answer = run("query")
            counts = gauge.phase_counts("query")
            if kind == "private":
                assert counts["map_iter"] >= len(nodes)
            else:
                assert counts["map_iter"] == counts["row_iter"] == counts["account_copies"] == 0
                samples.append((counts, answer))
                # Plant the actual old private marker kernel into the real owner.
                current = nexus._archive_keys_of
                def old_partition(nodes, *, view=...):
                    return current(nodes, view=None)  # unchanged 4e2db4a private scan
                mp.setattr(nexus, "_archive_keys_of", old_partition)
                assert run("partition-mutant") == answer
                with pytest.raises(AssertionError):
                    assert gauge.phase_counts("partition-mutant")["map_iter"] == 0
                mp.setattr(nexus, "_archive_keys_of", current)
                # The shave consumer also used to scan every record independently.
                exact = context.is_exact_archived_id
                def old_shave(supplied, nodes_by_id=None, *, view=...):
                    return exact(supplied, nodes_by_id, view=None)
                mp.setattr(context, "is_exact_archived_id", old_shave)
                assert run("shave-mutant") == answer
                with pytest.raises(AssertionError):
                    assert gauge.phase_counts("shave-mutant")["map_iter"] == 0
    if kind != "private":
        assert samples[0] == samples[1]


def test_i4_m20_marker_case_exact_store_and_unproven_copy(corpus, monkeypatch):
    from workflowy_mcp import archive_context as context
    from workflowy_mcp.client import api_client_nexus as nexus
    from test_cache_metrics import pinned

    _, store = corpus
    marked = "AaBbCcDd-0000-4000-8000-000000000005"
    view = make_view([_rec(marked, **{ARCHIVE_RECORD_KEY: None}), _rec("parent")])
    ci.index_facts(view, "archive")
    with pinned(view):
        assert context.is_exact_archived_id(marked, view.nodes_by_id)
        assert context.is_exact_archived_id("[" + marked.replace("-", "") + "]", view.nodes_by_id)
        assert not context.is_exact_archived_id(marked.lower(), view.nodes_by_id)
        assert not context.is_exact_archived_id(marked[:8], view.nodes_by_id)
        assert context.is_exact_archived_id(ROOT, view.nodes_by_id)  # unchanged exact store leg
        assert not context.is_exact_archived_id(NESTED[:8], view.nodes_by_id)
        # A copied/hand-built map must never borrow the pinned map's partition,
        # even when handed that view: identity, not equality or content.
        copied = dict(view.nodes_by_id)
        copied[ROOT] = _rec(ROOT, **{ARCHIVE_RECORD_KEY: {}})
        assert nexus._archive_keys_of(copied) == frozenset({marked, ROOT})
        assert nexus._archive_keys_of(copied, view=view) == frozenset({marked, ROOT})
        assert context.is_exact_archived_id(ROOT, copied, view=view)
    assert store._overlay_slot is None  # the exact test never decorates


@pytest.mark.parametrize("consumer", ("partition", "exact"))
def test_i4_m20_standalone_import_registers_its_family(consumer):
    """A pinned client-only consumer must not require importing server first."""
    import subprocess
    import sys
    code = '''
from workflowy_mcp.client import api_client_nexus as nexus
from workflowy_mcp.archive_context import is_exact_archived_id
from workflowy_mcp.coherence.cache_view import CacheView
from workflowy_mcp.coherence.operation_cache import OperationCacheSnapshot, _OPERATION_CACHE_SNAPSHOT
v = CacheView.build(epoch_number=1, epoch_id="client-only", adopted_sequence=0,
                    nodes_export={"nodes": [{"id": "n", "name": "live"}]})
token = _OPERATION_CACHE_SNAPSHOT.set(OperationCacheSnapshot("test", "client-only", v, v.nodes_export, v.nodes_by_id))
try:
    FIRST_QUERY
finally:
    _OPERATION_CACHE_SNAPSHOT.reset(token)
'''
    code = code.replace("FIRST_QUERY", "assert not nexus._archive_keys_of(v.nodes_by_id)" if consumer == "partition"
                        else 'assert not is_exact_archived_id("00000000-0000-4000-8000-000000000001", v.nodes_by_id)')
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
