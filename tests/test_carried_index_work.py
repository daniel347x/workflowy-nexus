"""Permanent carried-index work contract: I1-I4 and I6 phases, fenced by I5.

All units use one instrumented reading of the published payload
(``tests/carried_index_harness.py``): the CF-A01 frozen containers count the
source records a reader actually touches, per phase.

  * **CF-189** -- the count belongs to the published containers, so a helper
    that never imports ``cache_index`` and is handed only ``view.nodes_by_id``
    is observed record-for-record.
  * **I1-T7** -- at 30k and 60k unrelated nodes the account-wide diff is
    pointer-only (no field parse, no encode, no sort) and may scale, while the
    change-sized patch and the scoped same-view reads are *identical* counter
    dicts across the doubling and perform no owned whole-map copy.
  * **I1-T10** -- at 6 and 18 writes/minute of virtual time every write's first
    demand is a carry, an unchanged re-read moves no counter, and no family
    builds twice.
  * **I1-T6** -- marked
    ``timing``: heavy families are served by the async accessor off the event
    loop *before* the synchronous size/header/peek builders run, unrelated
    derived families are not eagerly patched by a mapped-note or live-name
    change, and the heartbeat's largest gap is recorded and printed -- never
    asserted against wall clock.

The production modules import nothing from the harness; with the meter
inactive nothing is counted. I1's cells read facts directly; I2-T2 extends the
same instrument across actual peek, point headers, headings, ancestors, subtree
search and depth-zero SCRY, including warm reads and exact/prefix/AP handles.
The real M20 archive partition is separately attributed to I4, never stubbed.
I3-T3 measures changed-only symbol extraction and the real snippet fronts;
I4-T8 doubles the fallback footer/peek scenario, and I4-M20 compares both first
and warm resolution plus archive patches. I6 adds archive-including carries
after writes, source-rank growth and a real archived read-write-read witness.
Every ordinary endpoint diff stays
pointer-only and is paid at most once per base/view pair; cache-hit accessor
calls are not miscounted as fresh diffs. Times are recorded, never product caps.
The complementary S03 construction rule and CF-189's three neutralizable
plants live in test_i5_construction_fence.py/test_i5_recurrence_acceptance.py.
"""
from __future__ import annotations

import asyncio
import json
import threading

import pytest

from workflowy_mcp import cache_index as ci
from workflowy_mcp import dock_peek_metrics as dock
from workflowy_mcp.coherence import cache_view as cv
from test_cache_metrics import pinned
from test_carried_index import isolated_registry  # noqa: F401 - re-exported fixture

from carried_index_harness import (
    COUNTER_KEYS,
    MAPPED_NOTE,
    Heartbeat,
    Meter,
    TARGET_ROOT,
    UUID_A,
    UUID_B,
    account_rows,
    leaf_id,
    make_view,
    planted_loop,
    scoped_queries,
    successor,
)

def families() -> tuple[str, ...]:
    """The registered families at call time (registration is mutable)."""
    return tuple(ci._FAMILIES)


def zeroed() -> dict[str, int]:
    return dict.fromkeys(COUNTER_KEYS, 0)


def _assert_pointer_only_diffs(gauge):
    """One paid endpoint walk per exact pair; cached diff calls may be free.

    The existing kernel visits each endpoint map once to compare pointers and
    at most twice to recover source order, and each endpoint row list at most
    once. This is a source-visit budget for a test, never a wall-clock gate or
    a production cap. No record field, encode, sort or owned copy belongs here.
    """
    paid = set()
    for record in gauge.diff_records:
        counts = record["counts"]
        for key in ("field_reads", "encodes", "sorts", "sorted_ids", "account_copies"):
            assert counts[key] == 0, record
        if counts["map_iter"] or counts["row_iter"]:
            pair = (record["base"], record["view"])
            assert pair not in paid, f"endpoint pair was diffed twice: {record}"
            paid.add(pair)
            assert counts["map_iter"] <= 3 * (record["base_nodes"] + record["view_nodes"]), record
            assert counts["row_iter"] <= record["base_rows"] + record["view_rows"], record
    return paid


def _assert_no_fresh_rebuilds(gauge, seeded):
    """No family rebuild is hidden behind another unit's attributed phase."""
    assert gauge.phase_counts("fresh") == zeroed()
    state = ci.counters_snapshot()
    for name, counts in state.items():
        assert counts["fresh_builds"] == seeded[name]["fresh_builds"], name
        assert counts["unexpected_fresh_builds"] == 0, name
    return state


def reset_carried_baseline() -> None:
    """Per-measurement baseline: drop the lineage and zero the family counters.

    Same idiom as the ``isolated_registry`` fixture (and for the same reason):
    each account size must be seeded from an empty registry, or an unseeded
    fresh build would be charged against the previous measurement.
    """
    for family in ci._FAMILIES.values():
        family.base = None
        family.augmented_base = None
        family.counters = dict.fromkeys(family.counters, 0)


@pytest.fixture
def meter(monkeypatch):
    """Count published-container visits for one test, then restore everything."""
    assert cv.is_test_deep_freeze_active(), (
        "the carried-index meter counts the CF-A01 frozen payload; the session "
        "conftest fixture must have enabled deep freeze"
    )
    gauge = Meter()
    with gauge.active(monkeypatch):
        yield gauge


# ---------------------------------------------------------------------------
# CF-189 · O1: source-record counting is a property of the payload
# ---------------------------------------------------------------------------
def test_cf189_planted_account_loop_is_counted_on_the_container(meter, isolated_registry):
    """A helper nobody instrumented still pays, because the payload counts.

    This is the sanity test for the whole harness: if the counters lived in
    ``cache_index`` helpers instead of the containers, this loop would read
    zero while the module's own kernels looked expensive.
    """
    view = make_view(account_rows(64))
    before = ci.counters_snapshot()

    meter.reset()
    with meter.phase("planted"):
        visits = planted_loop(view.nodes_by_id)
    counts = meter.phase_counts("planted")
    assert visits > 0
    assert counts["map_iter"] == len(view.nodes_by_id)
    assert counts["field_reads"] == len(view.nodes_by_id)
    assert counts["map_lookup"] == 0
    assert counts["row_iter"] == 0
    # No family was demanded: the count is not a module-helper counter.
    assert ci.counters_snapshot() == before

    # The very same helper over plain containers is unobserved.
    plain = {f"plain-{index}": {"id": f"plain-{index}", "name": "x"} for index in range(8)}
    meter.reset()
    with meter.phase("plain"):
        assert planted_loop(plain) == 8
    assert meter.phase_counts("plain") == zeroed()

    # Ordinary copies and export-row loops are observed at their source too.
    meter.reset()
    with meter.phase("copy"):
        copied = dict(view.nodes_by_id)
        exported = list(view.nodes_export["nodes"])
    assert len(copied) == len(exported) == len(view.nodes_by_id)
    assert meter.phase_counts("copy")["map_iter"] == len(copied)
    assert meter.phase_counts("copy")["row_iter"] == len(exported)
    with pytest.raises(TypeError):
        view.nodes_by_id["not-allowed"] = {}


# ---------------------------------------------------------------------------
# I1-T7: phased structure at 30k and 60k unrelated nodes
# ---------------------------------------------------------------------------
def _measure_carried_read(meter, leaves):
    """Seed one account, demand one changed successor, then read scoped facts."""
    base = make_view(account_rows(leaves))
    with meter.phase("fresh"):
        for family in families():
            ci.index_facts(base, family)
    seeded = ci.counters_snapshot()
    for family in families():
        assert seeded[family]["fresh_builds"] == 1, family
        assert ci.installed_facts(base, family) is not None, family

    # One note replacement on an unrelated node and one live name change on the
    # requested subtree: every other record keeps its proxy identity.
    after = successor(base, {
        leaf_id(0): {"note": MAPPED_NOTE},
        "target-a": {"name": "[ap:TGA] Target A renamed"},
    })
    meter.reset()
    for family in families():
        ci.index_facts(after, family)  # first demand: carry, never a build
    patch = meter.phase_counts("patch")
    diff = meter.phase_counts("diff")
    assert meter.phase_counts("fresh") == zeroed(), "a carry reached a fresh builder"
    carried = ci.counters_snapshot()
    assert len(_assert_pointer_only_diffs(meter)) == 1
    for family in families():
        assert carried[family]["carries"] == 1, family
        assert carried[family]["fresh_builds"] == 1, family
        assert carried[family]["unexpected_fresh_builds"] == 0, family

    # The ChangeSet returned for the same pair is still lazy: no neighbourhood
    # parse happened during the account-wide phase (which is why field_reads
    # above is zero), and the cached delta hands back an unenriched envelope.
    changes = ci.identity_order_diff(base, after)
    assert "_neighbourhoods" not in changes.__dict__, (
        "ChangeSet neighbourhoods must only be parsed when a patch asks for them"
    )

    meter.reset()
    with meter.phase("same"):
        observed = scoped_queries(after)
    assert meter.phase_counts("fresh") == zeroed(), "a same-view read reached a fresh builder"
    assert ci.counters_snapshot() == carried
    return {
        "leaves": leaves,
        "patch": patch,
        "diff": diff,
        "same": meter.phase_counts("same"),
        "observed": observed,
        "after": after,
    }


def test_i1_t7_pointer_diff_scales_but_patch_and_scoped_reads_do_not(meter, isolated_registry):
    small = _measure_carried_read(meter, 30_000)
    small.pop("after")
    reset_carried_baseline()  # release the 30k lineage before the 60k pass
    large = _measure_carried_read(meter, 60_000)

    for record in (small, large):
        diff, patch, same = record["diff"], record["patch"], record["same"]
        # Account-wide phase: records are compared by identity and row order.
        assert diff["field_reads"] == 0
        assert diff["encodes"] == 0
        assert diff["sorts"] == 0
        assert diff["account_copies"] == 0
        # ...and it really does walk the account (that is the pointer diff).
        assert diff["map_iter"] >= record["leaves"]
        assert diff["row_iter"] >= record["leaves"]

        # Change-sized patch: no account map iteration, no row scan, no copy.
        assert patch["map_iter"] == 0
        assert patch["row_iter"] == 0
        assert patch["account_copies"] == 0
        # Two touched records, two self sizes, four encoded source strings.
        assert patch["encodes"] == 4
        # A note/name change re-encodes but never re-sorts a sibling list.
        assert patch["sorts"] == 0
        assert patch["sorted_ids"] == 0
        assert patch["field_reads"] > 0

        # Scoped same-view reads touch no account-sized container at all.
        assert same == zeroed()

    # Exactly the same priced work at twice the account size.
    assert large["patch"] == small["patch"]
    assert large["same"] == small["same"]
    assert large["observed"] == small["observed"]

    observed = large["observed"]
    assert observed["count_target"] == 3
    assert observed["count_leaf"] == 0
    assert observed["children_target"] == ("target-c", "target-b", "target-a")
    assert observed["prefix"] == (UUID_A, UUID_B)
    assert observed["sizes_target"]["child_count"] == 3
    assert observed["sizes_target"]["descendant_count"] == 5
    assert observed["sizes_leaf"]["child_count"] == 0
    assert observed["sizes_leaf"]["self_bytes"] == (
        len("Leaf 0".encode("utf-8")) + len(MAPPED_NOTE.encode("utf-8"))
    )

    # A priority change DOES re-sort -- but only the affected sibling group,
    # never the account.
    probe = successor(large["after"], {"target-c": {"priority": 7}})
    meter.reset()
    for family in families():
        ci.index_facts(probe, family)
    resort = meter.phase_counts("patch")
    assert resort["sorts"] == 1
    assert resort["sorted_ids"] == 3  # target-root's three children
    assert resort["map_iter"] == 0
    print("I1-T7 record: " + json.dumps({
        "small": small, "large": {k: v for k, v in large.items() if k != "after"},
        "priority_patch": resort,
    }, sort_keys=True))


# ---------------------------------------------------------------------------
# I1-T10: hit rate under virtual write load
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("rate", (6, 18))
def test_i1_t10_every_write_first_demand_is_a_carry(rate, meter, isolated_registry):
    """Virtual time only: no sleeping, no wall clock, deterministic counters."""
    minutes = 10
    writes = rate * minutes
    leaves = 64
    current = make_view(account_rows(leaves))
    with meter.phase("seed"):
        for family in families():
            ci.index_facts(current, family)
    seeded = ci.counters_snapshot()
    for family in families():
        assert seeded[family]["fresh_builds"] == 1, family

    clock_seconds = 0.0
    for step in range(1, writes + 1):
        clock_seconds += 60.0 / rate  # virtual time
        current = successor(current, {leaf_id((step * 7) % leaves): {"note": f"write-{step}"}})
        meter.reset()
        for family in families():
            facts = ci.index_facts(current, family)  # the write's first demand
            assert facts is ci.installed_facts(current, family), family
        state = ci.counters_snapshot()
        assert len(_assert_pointer_only_diffs(meter)) == 1
        for family in families():
            assert state[family]["carries"] == step, family
            assert state[family]["fresh_builds"] == 1, family
            assert state[family]["unexpected_fresh_builds"] == 0, family
        # An unchanged re-read is a pure hit: no counter moves.
        for family in families():
            ci.index_facts(current, family)
        assert ci.counters_snapshot() == state

    assert clock_seconds == pytest.approx(writes * 60.0 / rate)
    assert writes / (clock_seconds / 60.0) == pytest.approx(rate)
    print("I1-T10 record: " + json.dumps({
        "rate": rate, "minutes": minutes, "writes": writes,
        "virtual_seconds": clock_seconds, "counters": ci.counters_snapshot(),
    }, sort_keys=True))


# ---------------------------------------------------------------------------
# I1-T6: async-accessor ordering, patch threads, recorded heartbeat
# ---------------------------------------------------------------------------
def _toy_family(meter, name, stats):
    """A registered stand-in for an expensive derived index (symbols/archives)."""

    def build(view, deps):
        stats["build"] += 1
        return ()

    def patch(base, changes, deps, view, base_view):
        stats["patch"] += 1
        return base

    return meter.wrap_family(ci.register_family(name, build=build, patch=patch))


@pytest.mark.timing
def test_i1_t6_async_heavy_first_patch_threads_and_recorded_heartbeat(
    meter, isolated_registry,
):
    loop_thread = threading.get_ident()
    real_families = families()
    heavy = tuple(name for name in real_families if ci._FAMILIES[name].heavy)
    light = tuple(name for name in real_families if not ci._FAMILIES[name].heavy)

    symbol_stats = {"build": 0, "patch": 0}
    archive_stats = {"build": 0, "patch": 0}
    _toy_family(meter, "toy-symbol", symbol_stats)
    _toy_family(meter, "toy-archive", archive_stats)

    base = make_view(account_rows(30_000))
    big_note = "AST_QUALNAME: mapped\n" + "growth 📊" * 600
    # Fixture construction is not reader work: prepare both immutable
    # successors before starting the event-loop ticker.
    mapped = successor(base, {leaf_id(index): {"note": big_note} for index in range(100)})
    archive_relevant = successor(mapped, {"target-a": {"name": "[ap:TGA] Target A live"}})
    targets = (mapped, archive_relevant)
    steps = len(targets)
    peek_scopes = []

    async def scenario():
        from workflowy_mcp.ancestor_path import build_ancestor_path_document
        for view in targets:
            # The async accessor serves every heavy family BEFORE any
            # synchronous size/header/peek builder runs.
            for family in real_families:
                await ci.index_facts_async(view, family)
                assert ci.installed_facts(view, family) is not None, family
            settled = ci.counters_snapshot()
            with meter.phase("peek"):
                with pinned(view) as nodes:
                    header = build_ancestor_path_document(
                        [{"id": TARGET_ROOT, "name": "Requested subtree"}], nodes,
                        markers=False, standalone=False,
                    )
                    assert header["path"][0]["metrics"]["child_count"] == 3
                    ordered, metrics = dock.build_dock_peek_index(nodes, TARGET_ROOT)
            # The synchronous builders performed no family work at all.
            assert ci.counters_snapshot() == settled
            assert ordered[TARGET_ROOT] == ("target-c", "target-b", "target-a")
            assert metrics[TARGET_ROOT]["child_count"] == 3
            peek_scopes.append(len(metrics))

    beat = Heartbeat()
    async def observed():
        # Fresh baseline work is a separate phase, not the first-read carry.
        for family in (*real_families, "toy-symbol", "toy-archive"):
            await ci.index_facts_async(base, family)
        beat.start()
        await asyncio.sleep(0)  # ticker is running before the first miss
        try:
            await scenario()
        finally:
            await beat.stop()
    asyncio.run(observed())
    assert len(_assert_pointer_only_diffs(meter)) == steps

    peek = meter.phase_counts("peek")
    threads = {name: sorted(set(ids)) for name, ids in meter.patch_threads.items()}
    evidence = {
        "heavy_families": list(heavy),
        "light_families": list(light),
        "loop_thread": loop_thread,
        "patch_threads": threads,
        "toy_symbol": dict(symbol_stats),
        "toy_archive": dict(archive_stats),
        "heartbeat": beat.record(),
        "peek_owned_copies_total": peek["account_copies"],
        "peek_owned_copies_per_build": peek["account_copies"] // max(len(peek_scopes), 1),
        "peek_scopes": peek_scopes[:3],
    }
    meter.notes["i1_t6"] = evidence
    print("I1-T6 record: " + json.dumps(evidence, sort_keys=True))

    # Flags honored in whichever direction the registry declares them.
    for name in heavy:
        assert threads.get(name), f"heavy family {name} was never patched"
        assert loop_thread not in threads[name], f"{name} patched on the event loop"
    for name in light:
        assert all(tid == loop_thread for tid in threads.get(name, ())), name
    # Neither change eagerly patches unrelated derived families.
    assert symbol_stats == {"build": 1, "patch": 0}
    assert archive_stats == {"build": 1, "patch": 0}
    # Every family was served by the accessor before the builders ran.
    assert len(peek_scopes) == steps
    for family in families():
        assert ci.counters_snapshot()[family]["unexpected_fresh_builds"] == 0, family
    # I2 removed the legacy full-map copies; the same ownership meter now
    # rejects them rather than merely recording that interim cost.
    assert peek["account_copies"] == 0
    # Heartbeat recorded, never a wall-clock assertion.
    assert beat.finished_at is not None


# ---------------------------------------------------------------------------
# I2-T2: real read verbs, one shared loop, interleaved COW publications
# ---------------------------------------------------------------------------
def _i2_read_environment(monkeypatch, meter, current, *, fixture=None):
    """Fake external IO only; keep every reader, resolver and index owner real."""
    import contextvars
    from functools import partial
    from unittest.mock import AsyncMock
    from coherence_harness import make_boundary_capable
    from workflowy_mcp import server
    from workflowy_mcp.client import api_client_etch as etch, api_client_nexus as nexus
    from workflowy_mcp.coherence.operation_cache import current_operation_cache

    client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=[])
    client._capture_view_and_dirty = lambda: (current[0], frozenset())
    client.get_node = AsyncMock(side_effect=AssertionError("these reads are cache-backed"))
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_rate_limiter", None)
    monkeypatch.setattr(server, "get_ws_connection", lambda: (None, None))
    monkeypatch.setattr(server, "_resolve_note_session_config", AsyncMock(return_value=(["dock"], [], None, {})))
    monkeypatch.setattr(server, "_resolve_slice_group_config", AsyncMock(return_value=(
        [], None, {"auto_expand": "expand", "suppress": "suppress", "deprecated": "deprecated"}, [], {})))
    if fixture is None:
        monkeypatch.setattr(server, "_read_live_node_note", AsyncMock(return_value=(None, "needle root")))
    else:
        async def live_note(node_id, *, decode_note=True):
            record = fixture["live"].get(str(node_id))
            if record is None:
                return None, "needle root"
            return server.WorkFlowyNode.model_validate({"id": str(node_id), **record}), record["note"]

        async def acquire(targets, **kwargs):
            return [{"path": target["path"]} for target in targets]

        async def release(*args, **kwargs):
            return None

        monkeypatch.setattr(server, "_read_live_node_note", live_note)
        monkeypatch.setattr(server, "_beacon_symbol_suppress_tags", AsyncMock(return_value=[]))
        monkeypatch.setattr(server, "_carto_account_scope", lambda: "carried-index-scope")
        monkeypatch.setattr(server, "_governance_jobs_root", lambda: "unused-by-io-double")
        monkeypatch.setattr(server, "acquire_q3_leases_async", acquire)
        monkeypatch.setattr(server, "_release_q3_leases_preserving_primary", release)
        monkeypatch.setattr(server, "release_q3_leases_async", release)
    monkeypatch.setattr(nexus, "_log_glimpse_to_file", lambda *a, **kw: None)
    archive_keys = nexus._archive_keys_of

    def attributed_archive_keys(nodes, *, view=...):
        # Real M20, charged by its owner. Nothing is removed or silently mocked.
        with meter.phase("I4:M20"):
            return archive_keys(nodes, view=view)

    monkeypatch.setattr(nexus, "_archive_keys_of", attributed_archive_keys)
    if fixture is not None:
        from workflowy_mcp import beacon_fix as fix
        for owner, name, phase in ((nexus._SymbolResolutionIndex, "_fields_for", "I3:symbol-index"),
                                   (nexus, "_resolve_symbol_candidates_sync", "I3:symbol-resolution"),
                                   (fix, "_requested_path_entries", "I3:M35-directory"),
                                   (fix, "mapped_path_index", "I3:M35-fallthrough")):
            actual = getattr(owner, name)

            def attributed(*args, _actual=actual, _phase=phase, **kwargs):
                with meter.phase(_phase):
                    return _actual(*args, **kwargs)

            monkeypatch.setattr(owner, name, attributed)
    to_thread = asyncio.to_thread

    async def measured_thread(function, *args, **kwargs):
        label = meter._label()
        def run():
            with meter.phase(label):
                return function(*args, **kwargs)
        return await to_thread(run)

    async def cpu(label, function, *args, **kwargs):
        # The export still crosses its actual empty-Context data seam, with its
        # explicit view. Carry/diff wrappers retain their own named phases.
        assert label == "export:project"
        assert args[2] is current_operation_cache().view
        phase = meter._label()
        def run():
            with meter.phase(phase):
                return contextvars.Context().run(partial(function, *args, **kwargs))
        return await to_thread(run)

    monkeypatch.setattr(asyncio, "to_thread", measured_thread)
    monkeypatch.setattr(etch, "run_carto_cpu", cpu)
    if fixture is not None:
        async def nexus_cpu(label, function, *args, **kwargs):
            phase = meter._label()

            def run():
                with meter.phase(phase):
                    return contextvars.Context().run(partial(function, *args, **kwargs))

            return await to_thread(run)

        actual_await = nexus._await_thread_to_completion

        async def joined(function, *args):
            phase = meter._label()

            def run(*inner):
                with meter.phase(phase):
                    return function(*inner)

            return await actual_await(run, *args)

        monkeypatch.setattr(nexus, "run_carto_cpu", nexus_cpu)
        monkeypatch.setattr(nexus, "_await_thread_to_completion", joined)
        monkeypatch.setattr(fix, "_await_thread_to_completion", joined)
    return client


async def _i2_read_verb_round(client, *, snippets=False):
    from carried_index_harness import I2_ROOT
    from workflowy_mcp import server
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary

    replies = []
    for handle in (I2_ROOT, I2_ROOT[:8], "[ap:I2ROOT]"):
        async with cache_operation_boundary(client, "i2:combined-read-verbs"):
            peek = await server._anchor_dock_peek_impl(handle, detail="full")
            assert peek["root_metrics"]["child_count"] == 3
            point = await server._anchor_point_read_impl(handle)
            assert "▸3" in point
            headings = await server._glimpse_run_impl(
                root_uuid=handle, headings_only=True, as_markdown=True, allow_anchor_dock=True)
            assert isinstance(headings, str) and "Requested subtree" in headings
            ancestors = await server._node_ancestors_impl(handle, markers=False, detail="full")
            assert len(ancestors["rows"]) == 2
            search = await server._node_search_impl(root_handle=handle, query="needle")
            assert "needle root" in search
            scry = await client.workflowy_scry(handle, depth=0, size_limit=4)
            assert scry["success"] and scry["node_count"] == 4
            replies.append((peek, point, headings, ancestors, search, scry))
    if snippets:
        replies.append(await _i2_snippet_verb_round(client))
    return replies


async def _i2_snippet_verb_round(client):
    """Real beacon UUID/name fronts and render-symbols' snippet tier, both witnesses."""
    from carried_index_harness import BATCH_SYMBOL_ID, MD_SECOND_SYMBOL_ID, SOURCE_REPO_ID
    from workflowy_mcp import server
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary

    replies = []
    async with cache_operation_boundary(client, "i2:combined-snippet-verbs"):
        for handle in (BATCH_SYMBOL_ID, MD_SECOND_SYMBOL_ID):
            by_uuid = await server._beacon_snippet_impl(handle)
            assert isinstance(by_uuid, str) and ("def batch_target" in by_uuid or "# Same" in by_uuid)
            replies.append(by_uuid)
        for name in ("carried@batch_target", "carried@same"):
            by_name = await server._beacon_snippet_impl(name)
            assert isinstance(by_name, str) and ("def batch_target" in by_name or "# Same" in by_name)
            replies.append(by_name)
        tier = await server._lightning_rod_render_symbols(
            symbols=[BATCH_SYMBOL_ID, MD_SECOND_SYMBOL_ID], root_uuids=[SOURCE_REPO_ID],
            tier="context", context_lines=2, tail_lines=0)
        assert tier["success"] and "def batch_target" in tier["preview_markdown"]
        assert "# Same" in tier["preview_markdown"] and "WARNING" not in tier["preview_markdown"]
        replies.append(tier)
    return replies


def _assert_i2_read_phase(counts):
    for name in ("row_iter", "map_iter", "account_copies", "encodes", "sorts", "sorted_ids"):
        assert counts[name] == 0, counts


def _i2_writer_fixture(tmp_path):
    from workflowy_mcp.beacon_integrity import check_beacon_file

    repo = tmp_path / "fixture-repo"
    repo.mkdir(parents=True)
    def block(name, comment=True):
        return (f"# @beacon[\n# id=carried@{name},\n# slice_labels=keep,\n# kind=ast,\n"
                + ("# comment=Own.,\n" if comment else "") + f"# ]\ndef {name}():\n    return 1\n\n")
    (repo / "source.py").write_text(block("sync_target") + block("batch_target"), encoding="utf-8")
    (repo / "fixme.py").write_text(block("fix_target", False), encoding="utf-8")
    (repo / "source.md").write_text("# Same\nfirst\n\n<!--\n@beacon[\nid=carried@same,\nslice_labels=one,\nkind=ast,\ncomment=Own.,\n]\n-->\n# Same\nsecond\n", encoding="utf-8")
    finding = next(row for row in check_beacon_file(str(repo / "fixme.py")) if row["code"] == "empty_comment")
    return {"repo": str(repo), "live": {}, "fix_item": {
        "finding_id": finding["finding_id"], "observed": json.loads(json.dumps(finding["observed"])),
        "resolution": "replace_comment", "params": {"member": 0, "comment": "Chosen."},
        "file_path": str(repo / "fixme.py")}}


async def _i2_write_verb_round(client, fixture, *, step):
    """Real sync/fix/batch routes interleaved with the ordinary read fronts."""
    from carried_index_harness import SYNC_SYMBOL_ID, MD_SECOND_SYMBOL_ID, SOURCE_REPO_ID
    from workflowy_mcp import server
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
    from test_lightning_rod_mutation_modes import _spec_for

    fixture["live"][SYNC_SYMBOL_ID] = {"name": "sync_target #keep" if step == 0 else f"sync_target #keep #step{step}",
                                       "note": "AST_QUALNAME: sync_target\n"}
    async with cache_operation_boundary(client, "i2:combined-write-verbs"):
        sync = await server._beacon_sync_node_impl(SYNC_SYMBOL_ID)
        fix = await server._beacon_fix_impl({"items": [dict(fixture["fix_item"])], "dry_run": True})
        spec = _spec_for("ensure_beacons", symbols=["batch_target", MD_SECOND_SYMBOL_ID],
                         tags=[f"step{step}"], roots=[SOURCE_REPO_ID])
        batch = await server._lightning_rod_mutate_beacons(spec=spec)
    return {"sync": sync, "fix": fix, "batch": batch}


def _i2_snippet_account_rows(leaves, fixture):
    """Extend the existing writer account with its actual on-disk beacon identity."""
    from carried_index_harness import BATCH_SYMBOL_ID, i2_read_verb_rows

    rows = i2_read_verb_rows(leaves, source_root=fixture["repo"])
    for row in rows:
        if row["id"] == BATCH_SYMBOL_ID:
            row["note"] += "BEACON (AST)\nid: carried@batch_target\nkind: ast\n"
    return rows


@pytest.mark.timing
@pytest.mark.parametrize("rate", (6, 18))
def test_i2_t2_real_read_verbs_phased_at_write_rates(monkeypatch, isolated_registry, rate, tmp_path):
    """B4: compare work, never time; heartbeat is recorded without a threshold."""

    records = []
    for leaves in (30_000, 60_000):
        fixture = _i2_writer_fixture(tmp_path / f"rate-{rate}-{leaves}")
        reset_carried_baseline()
        gauge = Meter()
        with monkeypatch.context() as mp, gauge.active(mp):
            current = [make_view(_i2_snippet_account_rows(leaves, fixture))]
            client = _i2_read_environment(mp, gauge, current, fixture=fixture)
            samples = []

            async def scenario():
                # Initial replacement demand is the seed, not an ordinary carry.
                await _i2_read_verb_round(client, snippets=True)
                await _i2_write_verb_round(client, fixture, step=0)
                seeded = ci.counters_snapshot()
                used = {name for name, counts in seeded.items() if counts["fresh_builds"]}
                assert used
                assert all(seeded[name]["fresh_builds"] == 1 for name in used)
                beat = Heartbeat()
                beat.start()
                clock = 0.0
                for step in range(1, rate + 1):  # one virtual minute
                    clock += 60.0 / rate
                    current[0] = successor(current[0], {leaf_id(0): {"note": f"write-{step}"}})
                    gauge.reset()
                    with gauge.phase("write-first"):
                        wrote = await _i2_write_verb_round(client, fixture, step=step)
                    with gauge.phase("first"):
                        first = await _i2_read_verb_round(client, snippets=True)
                    state = _assert_no_fresh_rebuilds(gauge, seeded)
                    assert len(_assert_pointer_only_diffs(gauge)) == 1
                    for name in used:
                        assert state[name]["fresh_builds"] == 1, name
                        assert state[name]["carries"] == step, name
                        assert state[name]["unexpected_fresh_builds"] == 0, name
                    with gauge.phase("same"):
                        assert await _i2_read_verb_round(client, snippets=True) == first
                    assert ci.counters_snapshot() == state, "warm-copy read demanded another build/carry"
                    with gauge.phase("write-same"):
                        rewrote = await _i2_write_verb_round(client, fixture, step=step)
                    assert ci.counters_snapshot() == state, "warm writer demanded another build/carry"
                    first_counts, same = gauge.phase_counts("first"), gauge.phase_counts("same")
                    _assert_i2_read_phase(first_counts)
                    _assert_i2_read_phase(same)
                    patch, diff = gauge.phase_counts("patch"), gauge.phase_counts("diff")
                    assert patch["row_iter"] == patch["map_iter"] == patch["account_copies"] == 0
                    assert patch["encodes"] == 2  # the one unrelated note replacement
                    assert patch["sorts"] == patch["sorted_ids"] == 0
                    assert diff["field_reads"] == diff["encodes"] == diff["sorts"] == diff["account_copies"] == 0
                    assert diff["map_iter"] >= leaves and diff["row_iter"] >= leaves
                    assert gauge.phase_counts("I4:M20")["map_iter"] == 0
                    assert wrote["sync"]["changed"] is True and rewrote["sync"]["changed"] is False
                    assert wrote["fix"] == rewrote["fix"] and not wrote["fix"]["changed"]
                    assert wrote["fix"]["detail"]["rows"][0]["status"] == "preview"
                    assert [row["status"] for row in wrote["batch"]["results"]] == ["committed", "committed"]
                    assert [row["status"] for row in rewrote["batch"]["results"]] == ["noop", "noop"]
                    write_first, write_same = gauge.phase_counts("write-first"), gauge.phase_counts("write-same")
                    _assert_i2_read_phase(write_first)
                    _assert_i2_read_phase(write_same)
                    assert gauge.phase_counts("I3:M35-directory")["map_iter"] == 0
                    assert gauge.phase_counts("I3:M35-fallthrough") == zeroed(), "an exact FILE fell through"
                    assert gauge.phase_counts("I3:symbol-index") == zeroed(), "RM1 re-extracted a mapped record"
                    attributed = {phase: gauge.phase_counts(phase) for phase in (
                        "I4:M20", "I3:symbol-index", "I3:symbol-resolution",
                        "I3:M35-directory", "I3:M35-fallthrough",
                    )}
                    for counts in attributed.values():
                        _assert_i2_read_phase(counts)
                    samples.append({"first": first_counts, "same": same, "patch": patch,
                                    "write_first": write_first, "write_same": write_same,
                                    "attributed": attributed})
                await beat.stop()
                assert clock == pytest.approx(60.0)
                return {"used": sorted(used), "families": ci.counters_snapshot(), "heartbeat": beat.record()}

            evidence = asyncio.run(scenario())
            records.append({"leaves": leaves, "rate": rate, "samples": samples, **evidence})
    assert records[0]["samples"] == records[1]["samples"]
    print("I2-T2 real-verb record: " + json.dumps(records, sort_keys=True))


@pytest.mark.parametrize("origin", ["peek", "point", "headings", "ancestors", "search", "scry",
                                  "snippet-uuid", "snippet-symbol", "snippet-tier"])
def test_i2_t2_real_read_verb_witness_rejects_each_old_copy(monkeypatch, isolated_registry, origin, tmp_path):
    from workflowy_mcp import server

    fixture = _i2_writer_fixture(tmp_path)
    reset_carried_baseline()
    gauge = Meter()
    with gauge.active(monkeypatch):
        current = [make_view(_i2_snippet_account_rows(80, fixture))]
        client = _i2_read_environment(monkeypatch, gauge, current, fixture=fixture)
        expected = asyncio.run(_i2_read_verb_round(client, snippets=True))
        gauge.reset()
        with gauge.phase("same"):
            assert asyncio.run(_i2_read_verb_round(client, snippets=True)) == expected
        _assert_i2_read_phase(gauge.phase_counts("same"))
        owner = client if origin in {"scry", "snippet-uuid", "snippet-symbol"} else server
        name = {"peek": "_anchor_dock_peek_impl", "point": "_anchor_point_read_impl",
                "headings": "_glimpse_run_impl", "ancestors": "_node_ancestors_impl",
                 "search": "_node_search_impl", "scry": "workflowy_scry",
                 "snippet-uuid": "beacon_get_code_snippet", "snippet-symbol": "read_text_snippet_by_symbol",
                 "snippet-tier": "_apply_render_symbols_tier"}[origin]
        original = getattr(owner, name)

        async def mutant(*args, **kwargs):
            dict(current[0].nodes_by_id)
            return await original(*args, **kwargs)

        monkeypatch.setattr(owner, name, mutant)
        with gauge.phase("mutant"):
            assert asyncio.run(_i2_read_verb_round(client, snippets=True)) == expected
        with pytest.raises(AssertionError):
            _assert_i2_read_phase(gauge.phase_counts("mutant"))


@pytest.mark.parametrize("origin", ["sync", "fix", "batch"])
def test_i2_t2_writer_witness_rejects_each_old_copy(monkeypatch, isolated_registry, origin, tmp_path):
    from carried_index_harness import i2_read_verb_rows
    from workflowy_mcp import server

    fixture = _i2_writer_fixture(tmp_path)
    reset_carried_baseline()
    gauge = Meter()
    with gauge.active(monkeypatch):
        current = [make_view(i2_read_verb_rows(80, source_root=fixture["repo"]))]
        client = _i2_read_environment(monkeypatch, gauge, current, fixture=fixture)
        asyncio.run(_i2_write_verb_round(client, fixture, step=0))
        gauge.reset()
        with gauge.phase("same"):
            expected = asyncio.run(_i2_write_verb_round(client, fixture, step=0))
        _assert_i2_read_phase(gauge.phase_counts("same"))
        name = {"sync": "_beacon_sync_node_impl", "fix": "_beacon_fix_impl", "batch": "_lightning_rod_mutate_beacons"}[origin]
        actual = getattr(server, name)

        async def old_copy(*args, **kwargs):
            dict(current[0].nodes_by_id)
            return await actual(*args, **kwargs)

        monkeypatch.setattr(server, name, old_copy)
        with gauge.phase("mutant"):
            assert asyncio.run(_i2_write_verb_round(client, fixture, step=0)) == expected
        with pytest.raises(AssertionError):
            _assert_i2_read_phase(gauge.phase_counts("mutant"))


# --- I4-T8: the real fallback peek prepares the archive family before its handler.
@pytest.mark.timing
def test_i4_t8_first_peek_carries_archive_off_loop_and_keeps_footer(
    monkeypatch, isolated_registry, tmp_path,
):
    import time
    from carried_index_harness import I2_ROOT, i2_read_verb_rows
    from test_archive_carried_index import ROOT as ARCHIVED_ROOT, write_archive
    from workflowy_mcp import archive_store as archives, server
    from workflowy_mcp.archive_texts import archives_left_out_footer

    write_archive(tmp_path, parent=I2_ROOT)
    loop_thread = threading.get_ident()
    records = []
    try:
        for leaves in (30_000, 60_000):
            started = time.perf_counter()  # price the added 60k pass, never gate it
            reset_carried_baseline()
            store = archives.ArchiveStore(folder_provider=lambda: str(tmp_path))
            archives.set_archive_store_for_tests(store)
            gauge, beat, evidence = Meter(), Heartbeat(), []
            with monkeypatch.context() as mp, gauge.active(mp):
                rows = i2_read_verb_rows(leaves)
                # Doubling must be unrelated to BOTH endpoints of the move:
                # otherwise account-root's legitimately touched sibling bucket
                # grows with the fixture and is not a fixed-size change.
                for row in rows:
                    if row["id"].startswith("bucket-"):
                        row["parent_id"] = "unrelated-container"
                rows.append({"id": "unrelated-container", "parent_id": "account-root", "name": "Unrelated"})
                current = [make_view(rows)]
                client = _i2_read_environment(mp, gauge, current)
                async def peek():
                    return await server.anchor(verb="dock.peek", params={"dock_handle": I2_ROOT})
                async def scenario():
                    initial = await peek()
                    assert archives_left_out_footer(1) in str(initial)
                    seeded = ci.counters_snapshot()
                    assert seeded["archive"]["fresh_builds"] == 1
                    beat.start()
                    try:
                        for step, kind in enumerate(("irrelevant", "parent-move", "restored-id"), 1):
                            if kind == "irrelevant":
                                current[0] = successor(current[0], {leaf_id(0): {"note": "ordinary write"}})
                            elif kind == "parent-move":
                                current[0] = successor(current[0], {I2_ROOT: {"parent_id": "bucket-0000000"}})
                            else:
                                current[0] = make_view([*current[0].nodes_export["nodes"], {
                                    "id": ARCHIVED_ROOT, "parent_id": I2_ROOT, "name": "restored live root",
                                }])
                            gauge.reset()
                            with gauge.phase("peek-first"):
                                result = await peek()
                            footer = archives_left_out_footer(1)
                            assert (footer in str(result)) == (kind != "restored-id")
                            assert ci.installed_facts(current[0], "archive") is not None
                            counters = _assert_no_fresh_rebuilds(gauge, seeded)
                            assert len(_assert_pointer_only_diffs(gauge)) == 1
                            assert counters["archive"]["fresh_builds"] == 1
                            assert counters["archive"]["carries"] == step
                            assert counters["archive"]["unexpected_fresh_builds"] == 0
                            patch = gauge.phase_counts("patch")
                            assert patch["row_iter"] == patch["account_copies"] == 0
                            assert patch["map_iter"] < 200  # changed archive metadata only, not live ids
                            if kind == "irrelevant":
                                assert patch["map_iter"] == 0
                            first = gauge.phase_counts("peek-first")
                            _assert_i2_read_phase(first)
                            with gauge.phase("peek-same"):
                                assert await peek() == result
                            same = gauge.phase_counts("peek-same")
                            _assert_i2_read_phase(same)
                            assert ci.counters_snapshot() == counters
                            assert store._overlay_slot is None, "a fallback footer decorated records"
                            for family, threads in gauge.patch_threads.items():
                                if ci._FAMILIES[family].heavy:
                                    assert loop_thread not in threads, family
                            evidence.append({"change": kind, "first": first, "same": same,
                                             "patch": patch, "counters": counters["archive"]})
                    finally:
                        await beat.stop()
                asyncio.run(scenario())
                assert len(gauge.patch_threads["archive"]) == 3
                records.append({"leaves": leaves, "samples": evidence, "heartbeat": beat.record(),
                                "archive_threads": gauge.patch_threads["archive"],
                                "elapsed_s": time.perf_counter() - started})
        assert records[0]["samples"] == records[1]["samples"]
        print("I4-T8 record: " + json.dumps({"loop_thread": loop_thread, "records": records}, sort_keys=True))
    finally:
        archives.set_archive_store_for_tests(None)


# --- WO-1: real augmented handlers never carry a family on the shared loop ---
# Import before isolated_registry takes its catalog snapshot, including when
# this file is selected alone. The observer must cover ALL production families.
from workflowy_mcp import server as _wo1_server_registration  # noqa: F401


def _wo1_observe_family_work(monkeypatch):
    """Record both callback kinds and loop-side synchronous accessor readiness."""
    import time

    assert set(ci._FAMILIES) == {
        ci.TOPOLOGY, "counts", "sizes", "identity", "symbols", "archive",
        "topology:ARCHIVE_OR:RAW", "topology:KEY_TEXT:RAW",
        "topology:OR:RAW", "topology:OR_RAW_EQUAL:RAW",
        "topology:OR_TRUTHY:RAW", "topology:SNAKE:RAW",
        "topology:SNAKE:ZERO_STABLE",
    }
    loop_thread = threading.get_ident()
    evidence = {"loop_thread": loop_thread, "calls": [], "sync_reads": []}

    def augmented(view):
        entry = ci._ENTRIES.get(id(view))
        return entry is not None and entry.reference() is view and entry.derived

    for family in ci._FAMILIES.values():
        for kind in ("build", "patch_facts"):
            actual = getattr(family, kind)

            def observed(*args, _actual=actual, _kind=kind, _family=family.name):
                view = args[0] if _kind == "build" else args[3]
                derived = augmented(view)
                started = time.perf_counter()
                try:
                    return _actual(*args)
                finally:
                    evidence["calls"].append({
                        "family": _family, "kind": _kind, "augmented": derived,
                        "view_id": id(view), "thread": threading.get_ident(),
                        "ms": (time.perf_counter() - started) * 1000,
                        "changes": None if _kind == "build" else len(args[1]),
                    })

            monkeypatch.setattr(family, kind, observed)

    synchronous = ci.index_facts

    def observed_sync(view, family):
        if augmented(view) and threading.get_ident() == loop_thread:
            evidence["sync_reads"].append({
                "family": family, "ready": ci.installed_facts(view, family) is not None,
            })
        return synchronous(view, family)

    monkeypatch.setattr(ci, "index_facts", observed_sync)
    monkeypatch.setattr(dock, "index_facts", observed_sync)
    return evidence


def _wo1_assert_augmented_workers(evidence):
    """Structural witness only: neither a time budget nor a family allowlist."""
    augmented = [call for call in evidence["calls"] if call["augmented"]]
    assert augmented, evidence
    assert not [call for call in augmented if call["thread"] == evidence["loop_thread"]], evidence
    assert evidence["sync_reads"], "the real handlers never reached synchronous consumers"
    assert all(read["ready"] for read in evidence["sync_reads"]), evidence
    assert not any(call["family"] == "symbols" for call in augmented), evidence


@pytest.mark.timing
def test_wo1_augmented_real_handlers_carry_and_build_off_loop(
    monkeypatch, isolated_registry, tmp_path, capsys,
):
    """Cold fallback AND include paths, patch AND build, through the real invoker."""
    import time
    from carried_index_harness import I2_ROOT, i2_read_verb_rows
    from test_archive_carried_index import ROOT as ARCHIVED_ROOT, CHILD, write_archive
    from test_archive_store import _archive_bytes, _rec
    from workflowy_mcp import archive_store as archives, server
    from workflowy_mcp.archive_texts import archives_left_out_footer

    write_archive(tmp_path, parent=I2_ROOT)
    nested = "abcd0002-0000-4000-8000-000000000003"
    (tmp_path / "large.json").write_bytes(_archive_bytes([
        _rec(nested, name="Large archive", parent_id=CHILD),
        *(_rec(f"abcd0003-0000-4000-8000-{index:012x}", parent_id=nested)
          for index in range(4096)),
    ], node_id=nested))
    records = []
    try:
        for cold_sizes in (False, True):
            for verb in ("point.read", "dock.peek"):
                reset_carried_baseline()
                store = archives.ArchiveStore(folder_provider=lambda: str(tmp_path))
                archives.set_archive_store_for_tests(store)
                with monkeypatch.context() as mp:
                    current = [make_view(i2_read_verb_rows(256))]
                    live_note = server._read_live_node_note
                    _i2_read_environment(mp, Meter(), current)
                    # Keep the real archive note branch too; a live GET is an
                    # error in this fixture, not a replacement for the handler.
                    mp.setattr(server, "_read_live_node_note", live_note)
                    store.footprint_for(current[0])
                    if not cold_sizes:
                        ci.index_facts(current[0], "sizes")
                    # One ordinary COW note publication; no fixture row mutates.
                    current[0] = successor(current[0], {leaf_id(0): {"note": "ordinary write"}})
                    evidence = _wo1_observe_family_work(mp)

                    async def read():
                        if verb == "point.read":
                            return await server.anchor(verb=verb, params={"node_handle": ARCHIVED_ROOT})
                        return await server.anchor(verb=verb, params={
                            "dock_handle": I2_ROOT, "include_archives": True, "detail": "full",
                        })

                    async def scenario():
                        started = time.perf_counter()
                        answer = await read()
                        evidence["sequence"] = [verb]
                        evidence["elapsed_ms"] = (time.perf_counter() - started) * 1000
                        overlay = store._overlay_slot[2]
                        evidence["overlay_records"] = len(overlay.records)
                        assert evidence["overlay_records"] == 4099
                        if verb == "point.read":
                            assert isinstance(answer, str) and "📦" in answer
                            assert " ▸1 · desc:4098 · self:" in answer
                            assert ARCHIVED_ROOT[:8] in answer
                        else:
                            assert answer["success"], answer
                            assert answer["root_metrics"]["child_count"] == 4
                            archived = next(row for row in answer["rows"] if row["uuid"] == ARCHIVED_ROOT)
                            assert archived["descendant_count"] == 4098
                            assert not answer.get("archives_left_out"), answer
                        assert archives_left_out_footer(2) not in str(answer)
                        settled = len(evidence["calls"])
                        assert await read() == answer  # exact warm reply/footer bytes
                        assert len(evidence["calls"]) == settled
                        if verb == "point.read":
                            # The ordered pair on ONE post-write view, in
                            # addition to the independently cold include case.
                            included = await server.anchor(verb="dock.peek", params={
                                "dock_handle": I2_ROOT, "include_archives": True, "detail": "full",
                            })
                            assert included["success"] and included["root_metrics"]["child_count"] == 4
                            assert any(row["uuid"] == ARCHIVED_ROOT for row in included["rows"])
                            assert len(evidence["calls"]) == settled
                            evidence["sequence"].append("dock.peek include_archives=true")

                    asyncio.run(scenario())
                    augmented_sizes = [call for call in evidence["calls"]
                                       if call["augmented"] and call["family"] == "sizes"]
                    assert len(augmented_sizes) == 1, evidence
                    assert augmented_sizes[0]["kind"] == ("build" if cold_sizes else "patch_facts")
                    records.append({"verb": verb, "cold_sizes": cold_sizes, **evidence})
        with capsys.disabled():
            print("WO-1 synthetic record: " + json.dumps(records, sort_keys=True))
        for evidence in records:
            _wo1_assert_augmented_workers(evidence)

        # The derived mark alone is NOT the scheduling rule: G5-13's own-write
        # overlay and live light misses must still finish without yielding.
        reset_carried_baseline()
        base = make_view(i2_read_verb_rows(8))
        ci.index_facts(base, "sizes")
        live = successor(base, {leaf_id(0): {"note": "live control"}})
        own_write = successor(base, {leaf_id(0): {"note": "G5-13 control"}})
        ci.note_derived_view(own_write, base=base)
        threads = []
        with monkeypatch.context() as mp:
            actual = ci._FAMILIES["sizes"].patch_facts

            def observed_light(*args):
                threads.append(threading.get_ident())
                return actual(*args)

            mp.setattr(ci._FAMILIES["sizes"], "patch_facts", observed_light)

            async def controls():
                yielded = []
                for target in (live, own_write):
                    ci.index_facts(target, "counts")  # dependencies ready, light miss cold
                    with pinned(target):
                        asyncio.get_running_loop().call_soon(yielded.append, True)
                        await ci.index_facts_async(target, "sizes")
                        assert not yielded, "a live/G5-13 light miss suspended"
                        await ci.index_facts_async(target, "sizes")
                        assert not yielded, "an exact installed hit suspended"

            asyncio.run(controls())
        assert threads == [threading.get_ident()] * 2
        assert not ci._FAMILIES["sizes"].heavy
    finally:
        archives.set_archive_store_for_tests(None)


@pytest.mark.timing
def test_wo1_real_snapshot_archived_point_read_record(
    monkeypatch, isolated_registry, capsys,
):
    """Read-only R-A1 replay through the actual invoker; record, never gate time."""
    import hashlib
    from pathlib import Path
    import time
    from workflowy_mcp import archive_store as archives, server

    snapshot = Path("/mnt/c/tmp/mci-087/i2/snapshot.json")
    corpus = Path("/mnt/c/tmp/mci-100/i4/corpus")
    if not snapshot.is_file() or not corpus.is_dir():
        pytest.skip("WO-1 read-only real snapshot/corpus evidence fixtures are not installed")
    raw = snapshot.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    assert digest == "8dc942e2e8a2f82cf130866d593b66425a66451430743109df284e3cd69150da"
    data = json.loads(raw)
    archived = "f3e0fb3b-af40-4853-9349-2a2e580d75d4"
    store = archives.ArchiveStore(folder_provider=lambda: str(corpus))
    archives.set_archive_store_for_tests(store)
    try:
        payload = data["nodes_export"]
        before = cv.CacheView.build(nodes_export=payload, epoch_number=data["epoch_number"],
            epoch_id=data["epoch_id"], adopted_sequence=data.get("incorporated_through_seq") or 0,
            account_scope_id=data.get("account_scope_id"), ownership="transferred")
        ci.install_lineage_seed(payload, before, None)
        archives.load_archive_facts(before)
        current = [successor(before, {next(iter(before.nodes_by_id)): {"note": "one ordinary live write"}})]
        live_note = server._read_live_node_note
        _i2_read_environment(monkeypatch, Meter(), current)
        monkeypatch.setattr(server, "_read_live_node_note", live_note)
        evidence = _wo1_observe_family_work(monkeypatch)
        overlay_times, worker_waits = [], []
        overlay_for, data_worker = store.overlay_for, ci._data_worker

        def observed_overlay(view):
            started = time.perf_counter()
            try:
                return overlay_for(view)
            finally:
                overlay_times.append((time.perf_counter() - started) * 1000)

        async def observed_worker(*args):
            started = time.perf_counter()
            try:
                return await data_worker(*args)
            finally:
                worker_waits.append((time.perf_counter() - started) * 1000)

        monkeypatch.setattr(store, "overlay_for", observed_overlay)
        monkeypatch.setattr(ci, "_data_worker", observed_worker)

        async def read():
            started = time.perf_counter()
            answer = await server.anchor(verb="point.read", params={"node_handle": archived})
            return answer, (time.perf_counter() - started) * 1000

        answer, elapsed_ms = asyncio.run(read())
        overlay = store._overlay_slot[2]
        metrics = ci.installed_facts(overlay.augmented_view, "sizes")[archived].metrics()
        expected = {"child_count": 10, "descendant_count": 6961,
                    "self_bytes": 66, "subtree_bytes": 119402283}
        assert metrics == expected
        assert isinstance(answer, str) and "📦" in answer and " ▸10 · desc:6961 · self:66B · tree:113.9MiB" in answer
        calls, loop_thread = evidence["calls"], evidence["loop_thread"]
        evidence.update(snapshot_sha256=digest, live_nodes=len(before.nodes_by_id),
            overlay_records=len(overlay.records), target_metrics=metrics,
            elapsed_ms=elapsed_ms, awaited_data_worker_ms=sum(worker_waits),
            loop_side_elapsed_ms=elapsed_ms - sum(worker_waits),
            overlay_for_loop_ms=sum(overlay_times),
            loop_ms_augmented_callbacks=sum(call["ms"] for call in calls
                if call["augmented"] and call["thread"] == loop_thread),
            worker_ms_augmented_callbacks=sum(call["ms"] for call in calls
                if call["augmented"] and call["thread"] != loop_thread),
            base_reference={"commit": "2b63f5f", "all_on_loop_ms": 410,
                            "source": "R-A1 exploratory reference; not remeasured here"})
        with capsys.disabled():
            print("WO-1 real-data record: " + json.dumps(evidence, sort_keys=True))
        _wo1_assert_augmented_workers(evidence)
    finally:
        archives.set_archive_store_for_tests(None)


# --- I6: archive-including carries, stable decoration and real-data witness ---
def _i6_observe_overlay_work(monkeypatch, store):
    """Bracket existing loop work; no production timing hook or alternate path.

    The spread interval runs from the existing property's entry to the
    constructor's post-init entry: both shallow spreads plus constructor
    entry, excluding the test-only deep freeze. Times are recorded, not gated.
    """
    import time
    from workflowy_mcp import archive_store as archives

    record = {"decorated": 0, "overlay_for_ms": [], "spread_interval_ms": [],
              "worker_waits_ms": [], "augmented_views": [], "overlay": None}
    marked_name, overlay_for = archives._archive_marked_name, store.overlay_for
    augmented = archives.ArchiveOverlay.augmented_view.fget
    post_init, worker = cv.CacheView.__post_init__, ci._data_worker
    constructing = []

    def decorated(*args):
        record["decorated"] += 1
        return marked_name(*args)

    def overlay(view):
        started = time.perf_counter()
        try:
            result = overlay_for(view)
            record["overlay"] = result
            return result
        finally:
            record["overlay_for_ms"].append((time.perf_counter() - started) * 1000)

    def compose(self):
        cold = not self._augmented_holder
        if cold:
            constructing.append(time.perf_counter())
        try:
            view = augmented(self)
            if cold:
                record["augmented_views"].append(view)
            return view
        finally:
            if cold:
                constructing.pop()

    def constructed(self):
        if constructing:
            record["spread_interval_ms"].append((time.perf_counter() - constructing[-1]) * 1000)
        return post_init(self)

    async def awaited(*args):
        started = time.perf_counter()
        try:
            return await worker(*args)
        finally:
            record["worker_waits_ms"].append((time.perf_counter() - started) * 1000)

    monkeypatch.setattr(archives, "_archive_marked_name", decorated)
    monkeypatch.setattr(store, "overlay_for", overlay)
    monkeypatch.setattr(archives.ArchiveOverlay, "augmented_view", property(compose))
    monkeypatch.setattr(cv.CacheView, "__post_init__", constructed)
    monkeypatch.setattr(ci, "_data_worker", awaited)
    return record


@pytest.mark.timing
def test_i6_t6_archive_including_phases_and_rank_growth(
    monkeypatch, isolated_registry, tmp_path, capsys,
):
    """E4: fixed archive corpus at doubled live size; CF-207 is recorded only."""
    from carried_index_harness import I2_ROOT, i2_read_verb_rows
    from test_archive_carried_index import ROOT as ARCHIVED_ROOT
    from test_archive_store import _archive_bytes, _rec
    from workflowy_mcp import archive_store as archives, server

    (tmp_path / "fixed.json").write_bytes(_archive_bytes([
        _rec(ARCHIVED_ROOT, "[ap:I6ARCH] Fixed archive", I2_ROOT),
        *(_rec(f"a6a60000-0000-4000-8000-{index:012x}", "Archived child", ARCHIVED_ROOT)
          for index in range(64)),
    ], node_id=ARCHIVED_ROOT))
    records = []
    try:
        for leaves in (30_000, 60_000):
            reset_carried_baseline()
            ci._ENTRIES.clear()
            store = archives.ArchiveStore(folder_provider=lambda: str(tmp_path))
            archives.set_archive_store_for_tests(store)
            gauge = Meter()
            with monkeypatch.context() as mp, gauge.active(mp):
                current = [make_view(i2_read_verb_rows(leaves))]
                live_note = server._read_live_node_note
                _i2_read_environment(mp, gauge, current)
                mp.setattr(server, "_read_live_node_note", live_note)
                work = _wo1_observe_family_work(mp)
                observed = _i6_observe_overlay_work(mp, store)

                async def reads():
                    include = await server.anchor(verb="dock.peek", params={
                        "dock_handle": I2_ROOT, "include_archives": True, "detail": "full",
                    })
                    point = await server.anchor(verb="point.read", params={"node_handle": ARCHIVED_ROOT})
                    assert include["success"] and isinstance(point, str) and "📦" in point
                    return include, point

                async def scenario():
                    first = await reads()
                    seeded = ci.counters_snapshot()
                    current[0] = successor(current[0], {leaf_id(0): {"note": "I6 unrelated live write"}})
                    gauge.reset()
                    work["calls"].clear()
                    work["sync_reads"].clear()
                    observed["decorated"] = 0
                    for key in ("overlay_for_ms", "spread_interval_ms", "worker_waits_ms", "augmented_views"):
                        observed[key].clear()
                    assert await reads() == first
                    state = _assert_no_fresh_rebuilds(gauge, seeded)
                    _wo1_assert_augmented_workers(work)
                    assert observed["decorated"] == 0
                    paid = _assert_pointer_only_diffs(gauge)
                    augmented_ids = {id(view) for view in observed["augmented_views"]}
                    paid_augmented = {pair for pair in paid if pair[1] in augmented_ids}
                    assert len(paid_augmented) == len(augmented_ids) >= 1
                    patch = gauge.phase_counts("patch")
                    assert patch["row_iter"] == patch["map_iter"] == patch["account_copies"] == 0
                    for name, counts in seeded.items():
                        if counts.get("augmented_compositions"):
                            assert state[name]["augmented_compositions"] == counts["augmented_compositions"] == 1
                    return {"leaves": leaves, "patch": patch, "records_decorated": observed["decorated"],
                            "paid_augmented_diffs": len(paid_augmented),
                            "overlay_for_ms": observed["overlay_for_ms"],
                            "two_spreads_to_post_init_ms": observed["spread_interval_ms"],
                            "families": state}

                records.append(asyncio.run(scenario()))
        assert records[0]["patch"] == records[1]["patch"]

        # O6: the same augmented lineage after 1,000 actual live creates.
        # A small account isolates rank history from the doubling measurement;
        # the fixed corpus is unchanged, labels are never reset or capped.
        reset_carried_baseline()
        ci._ENTRIES.clear()
        store = archives.ArchiveStore(folder_provider=lambda: str(tmp_path))
        archives.set_archive_store_for_tests(store)

        async def rank_history():
            live = make_view(i2_read_verb_rows(8))
            await ci.index_facts_async(live, "archive")
            target = store.overlay_for(live).augmented_view
            await ci.index_facts_async(target, ci.TOPOLOGY)
            for index in range(1_000):
                live = make_view([*live.nodes_export["nodes"],
                                  _rec(f"rank-add-{index}", "Created", f"rank-parent-{index}")])
                await ci.index_facts_async(live, "archive")
                target = store.overlay_for(live).augmented_view
                facts = await ci.index_facts_async(target, ci.TOPOLOGY)
            bits = max(max(abs(label.numerator).bit_length(), label.denominator.bit_length())
                       for label in facts.source_ranks.values())
            assert ci._FAMILIES[ci.TOPOLOGY].counters["augmented_compositions"] == 1
            return {"augmented_carries": 1_000, "largest_source_rank_label_bits": bits,
                    "ledger": "[ap:USEC6S]/CF-207", "limits_or_resets_added": False}

        ranks = asyncio.run(rank_history())
        with capsys.disabled():
            print("I6-T6 archive phase record: " + json.dumps({"doubling": records, "rank_history": ranks}, sort_keys=True))
    finally:
        archives.set_archive_store_for_tests(None)


@pytest.mark.timing
def test_i6_t7_real_snapshot_read_write_read_witness(
    monkeypatch, isolated_registry, capsys,
):
    """Git-frozen substitution uses this same cell, including the two old halves."""
    import hashlib
    import inspect
    from pathlib import Path
    import time
    from workflowy_mcp import archive_store as archives, server

    snapshot = Path("/mnt/c/tmp/mci-087/i2/snapshot.json")
    corpus = Path("/mnt/c/tmp/mci-100/i4/corpus")
    if not snapshot.is_file() or not corpus.is_dir():
        pytest.skip("I6 read-only real snapshot/corpus evidence fixtures are not installed")
    raw = snapshot.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    assert digest == "8dc942e2e8a2f82cf130866d593b66425a66451430743109df284e3cd69150da"
    data = json.loads(raw)
    archived = "f3e0fb3b-af40-4853-9349-2a2e580d75d4"
    store = archives.ArchiveStore(folder_provider=lambda: str(corpus))
    archives.set_archive_store_for_tests(store)
    try:
        # When only the pre-I6 registry file is git-substituted, adapt its old
        # registration signature in THIS witness, not production. Ignore the
        # new lineage hint so the old live-base carry is actually measured,
        # rather than stopping at an unrelated unexpected-keyword TypeError.
        signature_adapter = "augmented" not in inspect.signature(ci.note_derived_view).parameters
        if signature_adapter:
            old_note = ci.note_derived_view

            def note(view, *, base, augmented=False):
                return old_note(view, base=base)

            monkeypatch.setattr(ci, "note_derived_view", note)

        payload = data["nodes_export"]
        before = cv.CacheView.build(nodes_export=payload, epoch_number=data["epoch_number"],
            epoch_id=data["epoch_id"], adopted_sequence=data.get("incorporated_through_seq") or 0,
            account_scope_id=data.get("account_scope_id"), ownership="transferred")
        ci.install_lineage_seed(payload, before, None)
        archives.load_archive_facts(before)
        current = [before]
        live_note = server._read_live_node_note
        _i2_read_environment(monkeypatch, Meter(), current)
        monkeypatch.setattr(server, "_read_live_node_note", live_note)
        work = _wo1_observe_family_work(monkeypatch)
        observed = _i6_observe_overlay_work(monkeypatch, store)
        changes_record = []
        diff = ci.identity_order_diff

        def observed_diff(base, target):
            result = diff(base, target)
            if ci._ENTRIES[id(target)].derived:
                changes_record.append({"base": id(base), "target": id(target), "size": len(result),
                    "adds": list(result.adds), "removes": list(result.removes),
                    "replaced": list(result.replaced), "reordered": list(result.reordered)})
            return result

        monkeypatch.setattr(ci, "identity_order_diff", observed_diff)

        async def read():
            started = time.perf_counter()
            answer = await server.anchor(verb="point.read", params={"node_handle": archived})
            return answer, (time.perf_counter() - started) * 1000

        async def scenario():
            first, first_ms = await read()
            first_overlay = observed["overlay"]
            first_augmented = first_overlay.augmented_view
            written = next(iter(before.nodes_by_id))
            current[0] = successor(before, {written: {"note": "I6 ordinary unrelated live write"}})
            work["calls"].clear()
            work["sync_reads"].clear()
            changes_record.clear()
            observed["decorated"] = 0
            for key in ("overlay_for_ms", "spread_interval_ms", "worker_waits_ms", "augmented_views"):
                observed[key].clear()
            second, elapsed_ms = await read()
            overlay = observed["overlay"]
            augmented = overlay.augmented_view
            metrics = ci.installed_facts(augmented, "sizes")[archived].metrics()
            expected = {"child_count": 10, "descendant_count": 6961,
                        "self_bytes": 66, "subtree_bytes": 119402283}
            assert metrics == expected
            assert isinstance(second, str) and "📦" in second and " ▸10 · desc:6961 · self:66B · tree:113.9MiB" in second
            calls, loop = work["calls"], work["loop_thread"]
            evidence = {"snapshot_sha256": digest, "live_nodes": len(before.nodes_by_id),
                "overlay_records": len(overlay.records), "target_metrics": metrics,
                "first_read_ms": first_ms, "second_read_ms": elapsed_ms,
                "overlay_for_ms": sum(observed["overlay_for_ms"]),
                "two_spreads_to_post_init_ms": observed["spread_interval_ms"],
                "augmented_callbacks_ms_workers": sum(call["ms"] for call in calls if call["augmented"] and call["thread"] != loop),
                "augmented_callbacks_ms_loop": sum(call["ms"] for call in calls if call["augmented"] and call["thread"] == loop),
                "residual_loop_ms": elapsed_ms - sum(observed["worker_waits_ms"]),
                "records_decorated": observed["decorated"], "change_sets": changes_record,
                "reply_bytes_equal": second.encode("utf-8") == first.encode("utf-8"),
                "reply_sha256": hashlib.sha256(second.encode("utf-8")).hexdigest(),
                "old_signature_adapter": signature_adapter,
                "beside": {"commit": "86ab19b", "overlay_for_ms": 108.51,
                    "augmented_callbacks_ms_workers": 8166.56, "augmented_callbacks_ms_loop": 0,
                    "residual_loop_ms": 214.11, "R-A1_base_ms": 410}}
            # Print BEFORE the structural assertions so each intended red
            # substitution still records the same measurement and its cause.
            with capsys.disabled():
                print("I6-T7 real-data record: " + json.dumps(evidence, sort_keys=True))
            assert evidence["reply_bytes_equal"]
            assert observed["decorated"] == 0
            assert changes_record
            for changes in changes_record:
                assert changes["base"] == id(first_augmented)
                assert changes["target"] == id(augmented)
                assert changes["size"] == 1 and changes["replaced"] == [written]
                assert not changes["adds"] and not changes["removes"] and not changes["reordered"]
            _wo1_assert_augmented_workers(work)
            assert evidence["augmented_callbacks_ms_loop"] == 0

        asyncio.run(scenario())
    finally:
        archives.set_archive_store_for_tests(None)


# --- I4 M20: first synchronous resolution after RM1-RM8, B1 recorded only ---
# Register before isolated_registry snapshots the catalog for each parameter.
from workflowy_mcp import archive_store as _i4_archive_family_registration  # noqa: F401

@pytest.mark.timing
@pytest.mark.parametrize("rm,shape", [(rm, "unrelated") for rm in range(1, 9)] + [(3, "wide-parent"), (5, "wide-parent")])
def test_i4_m20_synchronous_first_resolution_rm1_rm8(monkeypatch, isolated_registry, tmp_path, rm, shape):
    import time
    from test_archive_carried_index import ROOT as ARCHIVED_ROOT, write_archive
    from test_cache_metrics import pinned, reset_carried_facts
    from workflowy_mcp import archive_store as archives
    from workflowy_mcp.client import api_client_nexus as nexus

    write_archive(tmp_path, parent=TARGET_ROOT)
    store = archives.ArchiveStore(folder_provider=lambda: str(tmp_path))
    archives.set_archive_store_for_tests(store)
    records = []
    try:
        for leaves in (30_000, 60_000):
            reset_carried_facts()
            gauge = Meter()
            with monkeypatch.context() as mp, gauge.active(mp):
                source = account_rows(leaves)
                if shape == "unrelated":
                    # Doubled buckets belong to NO parent any ordinary RM touches.
                    for row in source:
                        if row["id"].startswith("bucket-"):
                            row["parent_id"] = "unrelated-container"
                    source.append({"id": "unrelated-container", "parent_id": "account-root", "name": "Unrelated"})
                before = make_view([*source,
                    {"id": "move-root", "parent_id": TARGET_ROOT, "name": "100-descendant move"},
                    *({"id": f"move-{i}", "parent_id": "move-root", "name": "descendant"} for i in range(100)),
                    {"id": "delete-root", "parent_id": "account-root", "name": "50-descendant delete"},
                    *({"id": f"delete-{i}", "parent_id": "delete-root", "name": "descendant"} for i in range(50))])
                store.footprint_for(before)
                touched_parent_children = {
                    uid: len(ci.index_facts(before, ci.TOPOLOGY).children_for(uid))
                    for uid in ("account-root", "bucket-0000000", TARGET_ROOT, "delete-root")}
                if rm == 1:
                    after = successor(before, {leaf_id(0): {"note": "ordinary note change 📊" * 256}})
                elif rm == 2:
                    after = successor(before, {"target-a": {"priority": 9}})
                elif rm == 3:
                    after = successor(before, {TARGET_ROOT: {"parent_id": "bucket-0000000"}})
                elif rm == 4:
                    after = make_view([*before.nodes_export["nodes"],
                        {"id": ARCHIVED_ROOT, "name": "Restored live id", "parent_id": TARGET_ROOT},
                        *({"id": f"etch-{i}", "parent_id": TARGET_ROOT, "name": "new"} for i in range(19))])
                elif rm == 5:
                    after = make_view([row for row in before.nodes_export["nodes"] if not row["id"].startswith("delete-")])
                elif rm == 6:
                    after = successor(before, {leaf_id(0): {"note": "AST_QUALNAME: mapped\nchanged"}})
                elif rm == 7:
                    # Canonical full refresh, every endpoint replaced, INV-19.
                    after = make_view([dict(row) for row in reversed(before.nodes_export["nodes"])])
                else:
                    write_archive(tmp_path, title=f"[ap:RM8] changed {leaves}", parent=TARGET_ROOT)
                    store.ensure_loaded()
                    after = before  # no live publication
                original = ci._FAMILIES["archive"].patch_facts
                carry_ms, own_counts = [], []
                def observed(*args):
                    counts_before = gauge.phase_counts("patch")
                    started = time.perf_counter()
                    answer = original(*args)
                    carry_ms.append((time.perf_counter() - started) * 1000)
                    counts_after = gauge.phase_counts("patch")
                    own_counts.append({key: counts_after[key] - counts_before[key] for key in COUNTER_KEYS})
                    return answer
                mp.setattr(ci._FAMILIES["archive"], "patch_facts", observed)
                loop_thread = threading.get_ident()
                seeded = ci.counters_snapshot()
                gauge.reset()
                async def resolve():
                    with pinned(after), gauge.phase("resolve"):
                        started = time.perf_counter()
                        result = nexus.resolve_uuid_like_node_handle(UUID_A, after.nodes_by_id)
                        return result, (time.perf_counter() - started) * 1000
                answer, elapsed_ms = asyncio.run(resolve())
                assert answer["success"] and answer["resolved_uuid"] == UUID_A
                assert gauge.patch_threads["archive"] == [loop_thread]
                state = ci.counters_snapshot()["archive"]
                patch = gauge.phase_counts("patch")
                _assert_no_fresh_rebuilds(gauge, seeded)
                assert len(_assert_pointer_only_diffs(gauge)) <= 1
                first = gauge.phase_counts("resolve")
                _assert_i2_read_phase(first)
                settled = ci.counters_snapshot()
                with pinned(after), gauge.phase("resolve-same"):
                    assert nexus.resolve_uuid_like_node_handle(UUID_A, after.nodes_by_id) == answer
                same = gauge.phase_counts("resolve-same")
                _assert_i2_read_phase(same)
                assert ci.counters_snapshot() == settled
                if shape == "unrelated":
                    assert state["fresh_builds"] == 1 and state["carries"] == 1
                    assert state["unexpected_fresh_builds"] == 0
                    assert patch["account_copies"] == 0
                    assert gauge.phase_counts("resolve")["map_iter"] == 0
                records.append({"rm": rm, "shape": shape, "leaves": leaves, "loop_thread": loop_thread,
                    "touched_parent_children_before": touched_parent_children,
                    "archive_threads": gauge.patch_threads["archive"], "all_family_patch_threads": gauge.patch_threads,
                    "patch": patch, "archive_own_patch": own_counts,
                    "first": first, "same": same,
                    "archive_carry_ms": carry_ms, "resolution_ms": elapsed_ms,
                    "all_endpoints_replaced": rm == 7, "INV19_full_refresh_exempt": rm == 7,
                    "B1_test_budget_ms": 10, "counters": state})
        print("I4-M20 synchronous RM record: " + json.dumps(records, sort_keys=True))
        if shape == "unrelated" and rm != 7:
            assert records[0]["archive_own_patch"] == records[1]["archive_own_patch"]
            assert records[0]["patch"] == records[1]["patch"]
            assert records[0]["first"] == records[1]["first"]
            assert records[0]["same"] == records[1]["same"]
    finally:
        archives.set_archive_store_for_tests(None)


# --- I4 R10: the real-copy RM3/RM5 synchronous dependency budget, no pre-await ---
@pytest.mark.timing
@pytest.mark.parametrize("rm", (3, 5))
def test_i4_m20_real_snapshot_loop_dependency_budget(monkeypatch, isolated_registry, rm):
    import hashlib
    from pathlib import Path
    import time
    from test_cache_metrics import pinned
    from workflowy_mcp import archive_store as archives
    from workflowy_mcp.client import api_client_nexus as nexus

    snapshot = Path("/mnt/c/tmp/mci-087/i2/snapshot.json")
    corpus = Path("/mnt/c/tmp/mci-100/i4/corpus")
    if not snapshot.is_file() or not corpus.is_dir():
        pytest.skip("I4 read-only real snapshot/corpus evidence fixtures are not installed")
    raw = snapshot.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == "8dc942e2e8a2f82cf130866d593b66425a66451430743109df284e3cd69150da"
    data = json.loads(raw)
    store = archives.ArchiveStore(folder_provider=lambda: str(corpus))
    archives.set_archive_store_for_tests(store)
    root = "b49affa1-3930-95e3-b2fe-ad9b881285e2"
    moving = "3c2bb6f3-1165-40a5-8c43-d43958e64235"  # frozen role: 92-node Dock
    small = "f7095a5d-5bb6-4b9a-8c85-70158b9083f5"   # frozen role: 40-node subtree
    gauge = Meter()
    try:
        with gauge.active(monkeypatch):
            before = cv.CacheView.build(nodes_export=data["nodes_export"], epoch_number=data["epoch_number"],
                epoch_id=data["epoch_id"], adopted_sequence=data.get("incorporated_through_seq") or 0,
                account_scope_id=data.get("account_scope_id"), ownership="transferred")
            store.footprint_for(before)  # the startup-warm base, before the measured write
            topology = ci.index_facts(before, ci.TOPOLOGY)
            old_parent = before.nodes_by_id[moving if rm == 3 else small].get("parent_id")
            if rm == 3:
                after = successor(before, {moving: {"parent_id": small}})
                touched = (old_parent, small)
                mutation_nodes = 1
            else:
                pending, deleted = [small], set()
                while pending:
                    uid = pending.pop()
                    if uid in deleted:
                        continue
                    deleted.add(uid)
                    pending.extend(topology.children_for(uid))
                after = make_view([row for row in before.nodes_export["nodes"] if row["id"] not in deleted],
                                  epoch=before.epoch_number + 1)
                touched = (old_parent,)
                mutation_nodes = len(deleted)
            child_counts = {str(uid): len(topology.children_for(uid)) for uid in touched}
            costs = {}
            for family in ci._FAMILIES.values():
                actual = family.patch_facts
                def observed(*args, _actual=actual, _name=family.name):
                    started = time.perf_counter()
                    answer = _actual(*args)
                    costs.setdefault(_name, []).append({"ms": (time.perf_counter() - started) * 1000,
                                                       "thread": threading.get_ident()})
                    return answer
                monkeypatch.setattr(family, "patch_facts", observed)
            loop_thread = threading.get_ident()
            seeded = ci.counters_snapshot()
            gauge.reset()
            async def resolve():
                with pinned(after), gauge.phase("resolve"):
                    started = time.perf_counter()
                    answer = nexus.resolve_uuid_like_node_handle(root, after.nodes_by_id)
                    return answer, (time.perf_counter() - started) * 1000
            answer, resolution_ms = asyncio.run(resolve())
            assert answer["success"] and answer["resolved_uuid"] == root
            _assert_no_fresh_rebuilds(gauge, seeded)
            assert len(_assert_pointer_only_diffs(gauge)) == 1
            assert costs and "archive" in costs and ci.TOPOLOGY in costs and "identity" in costs
            assert all(sample["thread"] == loop_thread for samples in costs.values() for sample in samples)
            record = {"rm": rm, "snapshot_sha256": hashlib.sha256(raw).hexdigest(),
                "live_nodes": len(before.nodes_by_id), "mutation_nodes": mutation_nodes,
                "touched_parent_children_before": child_counts, "loop_thread": loop_thread,
                "family_carries": costs, "resolution_ms": resolution_ms,
                "patch": gauge.phase_counts("patch"), "diff": gauge.phase_counts("diff"),
                "B1_test_budget_ms": 10, "archive_counters": ci.counters_snapshot()["archive"]}
            print("I4-M20 real-copy dependency record: " + json.dumps(record, sort_keys=True))
            over_budget = [(name, sample["ms"]) for name, samples in costs.items()
                           for sample in samples if sample["ms"] > 10]
            assert not over_budget, f"R10 B1 exceeded on the real copy; STOP AND ASK: {over_budget}"
    finally:
        archives.set_archive_store_for_tests(None)


# ---------------------------------------------------------------------------
# I3-T3 · the real snippet-by-name fronts on the SAME combined instrument
# ---------------------------------------------------------------------------
@pytest.mark.timing
def test_i3_t3_real_snippet_fronts_count_only_changed_extraction(monkeypatch, isolated_registry, tmp_path):
    from carried_index_harness import BATCH_SYMBOL_ID
    from workflowy_mcp.client import api_client_nexus as nexus

    records = []
    for leaves in (30_000, 60_000):
        fixture = _i2_writer_fixture(tmp_path / f"i3-{leaves}")
        reset_carried_baseline()
        gauge = Meter()
        with monkeypatch.context() as mp, gauge.active(mp):
            current = [make_view(_i2_snippet_account_rows(leaves, fixture))]
            client = _i2_read_environment(mp, gauge, current, fixture=fixture)
            expected = asyncio.run(_i2_snippet_verb_round(client))
            seeded = ci.counters_snapshot()
            extractions, extract = [], nexus._SymbolResolutionIndex._fields_for

            def counted(node):
                extractions.append(node["id"])
                return extract(node)

            mp.setattr(nexus._SymbolResolutionIndex, "_fields_for", staticmethod(counted))
            samples = []
            for step, (mutation, uid, edit, extracted) in enumerate((
                ("RM1", leaf_id(0), {"note": "unrelated"}, []),
                ("RM2", BATCH_SYMBOL_ID, {"priority": -99}, []),
                ("RM6", BATCH_SYMBOL_ID, {"note": current[0].nodes_by_id[BATCH_SYMBOL_ID]["note"] + "\nchanged mapped body"}, [BATCH_SYMBOL_ID]),
            ), 1):
                current[0] = successor(current[0], {uid: edit})
                gauge.reset()
                extractions.clear()
                with gauge.phase("first"):
                    assert asyncio.run(_i2_snippet_verb_round(client)) == expected
                assert extractions == extracted, mutation
                _assert_no_fresh_rebuilds(gauge, seeded)
                assert len(_assert_pointer_only_diffs(gauge)) == 1
                for phase in ("first", "I3:symbol-resolution"):
                    _assert_i2_read_phase(gauge.phase_counts(phase))
                patch = gauge.phase_counts("patch")
                assert patch["row_iter"] == patch["map_iter"] == patch["account_copies"] == patch["encodes"] == 0
                # I1's canonical topology owns the shared source ranks. RM2
                # legitimately re-sorts this fixture's ONE two-child bucket;
                # the symbols extraction above still does exactly no work.
                assert patch["sorts"] == (1 if mutation == "RM2" else 0)
                assert patch["sorted_ids"] == (2 if mutation == "RM2" else 0)
                state = ci.counters_snapshot()
                assert state[nexus.SYMBOLS]["fresh_builds"] == 1
                assert state[nexus.SYMBOLS]["unexpected_fresh_builds"] == 0
                assert state[nexus.SYMBOLS]["carries"] == step
                extractions.clear()
                with gauge.phase("same"):
                    assert asyncio.run(_i2_snippet_verb_round(client)) == expected
                assert extractions == [] and ci.counters_snapshot() == state
                _assert_i2_read_phase(gauge.phase_counts("same"))
                samples.append({"mutation": mutation, "phases": {
                    phase: gauge.phase_counts(phase) for phase in (
                        "first", "same", "patch", "I3:symbol-resolution", "I3:symbol-index", "I4:M20",
                    )}})

            actual = nexus._resolve_symbol_candidates_sync

            def actual_rebuild(*args, **kwargs):
                kwargs["view"] = None  # actual fresh/private whole-account kernel
                return actual(*args, **kwargs)

            mp.setattr(nexus, "_resolve_symbol_candidates_sync", actual_rebuild)
            gauge.reset()
            with gauge.phase("mutant"):
                assert asyncio.run(_i2_snippet_verb_round(client)) == expected
            with pytest.raises(AssertionError):
                _assert_i2_read_phase(gauge.phase_counts("I3:symbol-resolution"))
            assert gauge.phase_counts("I3:symbol-resolution")["row_iter"] >= leaves
            records.append({"leaves": leaves, "samples": samples})
    assert records[0]["samples"] == records[1]["samples"]
    print("I3-T3 real-snippet record: " + json.dumps(records, sort_keys=True))
