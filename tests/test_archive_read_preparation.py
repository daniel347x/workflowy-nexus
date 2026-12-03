"""Archive reads reuse slim lineage and restore only Scry's selected records."""
from __future__ import annotations

import asyncio
import os

import pytest

from workflowy_mcp import archive_store, cache_index as ci, server
from workflowy_mcp.client.api_client_etch import EXPORT_TOPOLOGY
from workflowy_mcp.coherence.operation_cache import (
    cache_operation_boundary,
    current_operation_cache,
)
from workflowy_mcp.node_archive import (
    build_archive_document, nodes_sha256, parse_archive, serialize_archive,
)

from test_archive_elision_reads import (
    ARCH_BIG, ARCH_CHILD, BIG_NOTE, CHILD_NOTE, LIVE_DOCK, SOURCE_CACHE,
    _nest, _ok, _rec, _replace_original_note, _run, elision_env,
)
from test_carried_index import isolated_registry


def test_hydrated_demands_prepare_their_slim_augmented_family(
    elision_env, isolated_registry, monkeypatch,
):
    """Every demanded family carries from the slim base, including late demand."""
    store = elision_env["store"]
    spec = server.build_node_registry().resolve("search")
    patches = []
    families = ("identity", ci.TOPOLOGY, archive_store.ARCHIVE_TOPOLOGY,
                "archive", EXPORT_TOPOLOGY)
    for name in families:
        family = ci._FAMILIES[name]
        original = family.patch_facts

        def observed(facts, changes, deps, view, base, *, name=name, original=original):
            entry = ci._entry(view)
            if entry.derived and not entry.augmented:
                patches.append((name, base, changes.adds, changes.removes))
            return original(facts, changes, deps, view, base)

        monkeypatch.setattr(family, "patch_facts", observed)

    async def scenario():
        async with cache_operation_boundary(elision_env["client"], "archive lineage"):
            outer = current_operation_cache().view
            for _ in range(2):
                async def invoke():
                    view = current_operation_cache().view
                    assert view.nodes_by_id[ARCH_BIG]["note"] == BIG_NOTE
                    # This family is first demanded by the content handler,
                    # not by the invoker's archive preparation.
                    await ci.index_facts_async(view, EXPORT_TOPOLOGY)
                    return {"success": True}

                result = await server._mcp_archive_operation_invoker(
                    spec, {"include_archives": True}, invoke,
                )
                assert result["success"]
                assert current_operation_cache().view is outer

    asyncio.run(scenario())
    assert {name for name, *_ in patches} == set(families)
    for name, base, adds, removes in patches:
        assert ci._entry(base).augmented, name
        assert not adds and not removes, (name, adds, removes)
    for name in families:
        family = ci._FAMILIES[name]
        assert family.augmented_base is not None, name
        slim = family.augmented_base[0]
        assert "Archive note body elided" in slim.nodes_by_id[ARCH_BIG]["note"]
        assert family.counters["augmented_compositions"] == 1, name
    assert "Archive note body elided" in store._overlay_slot[2].by_id[ARCH_BIG]["note"]


def test_small_archived_scry_does_not_load_an_unrelated_elided_note(
    elision_env, isolated_registry, monkeypatch,
):
    def forbidden(*args):
        raise AssertionError("Scry must not load an unrelated original note")

    monkeypatch.setattr(elision_env["store"], "_read_original_document", forbidden)
    result = _ok(_run(elision_env, "node.scry", {
        "root_handle": ARCH_CHILD, "depth": 0, "size_limit": 1,
        "allow_anchor_dock": True,
    }))
    assert result["root"]["id"] == ARCH_CHILD
    assert result["root"]["note"] == CHILD_NOTE
    assert result["children"] == []
    assert result["archive_elision"]["temporarily_loaded_notes"] == 0


def test_scry_restores_its_selected_root_without_other_archive_files(
    elision_env, isolated_registry, monkeypatch,
):
    unrelated = "99999999-0000-0000-0000-000000000009"
    document = build_archive_document(
        [_rec(unrelated, name="[ap:OTHERBIG] Other archived root",
              parent_id=LIVE_DOCK, note=BIG_NOTE + "\nUnrelated content")],
        nest=_nest, node_id=unrelated, name="unrelated archive",
        description=None, exported_at="2026-10-02T12:00:00Z",
        source_cache=dict(SOURCE_CACHE),
    )
    (elision_env["tmp_path"] / "unrelated.json").write_text(
        serialize_archive(document), encoding="utf-8",
    )
    store = elision_env["store"]
    original = store._read_original_document
    reads = []

    def observed(path, expected_sha256):
        reads.append(path)
        assert path == str(elision_env["archive_path"])
        return original(path, expected_sha256)

    monkeypatch.setattr(store, "_read_original_document", observed)
    result = _ok(_run(elision_env, "node.scry", {
        "root_handle": ARCH_BIG, "depth": 0, "size_limit": 1,
        "allow_anchor_dock": True,
    }))
    assert result["root"]["id"] == ARCH_BIG
    assert result["root"]["note"] == BIG_NOTE
    assert result["children"] == []
    assert reads == [str(elision_env["archive_path"])]
    assert result["archive_elision"]["resident_elided_notes"] == 2
    assert result["archive_elision"]["temporarily_loaded_notes"] == 1


@pytest.mark.parametrize("root,depth,size", [
    (ARCH_BIG, 0, 1), (ARCH_BIG, 1, 100),
    (ARCH_CHILD, 0, 1), (ARCH_BIG, None, 100),
])
def test_scry_matches_the_complete_hydration_oracle(
    elision_env, isolated_registry, monkeypatch, root, depth, size,
):
    params = {"root_handle": root, "depth": depth, "size_limit": size,
              "allow_anchor_dock": True}
    actual = _ok(_run(elision_env, "node.scry", params))
    # The former preparation path supplies complete notes before invoking the
    # same Scry handler. Only the truthful temporary-loading count may differ.
    with monkeypatch.context() as mp:
        mp.setattr(server, "_ARCHIVE_SLIM_READ_VERBS",
                   server._ARCHIVE_SLIM_READ_VERBS - {"node.scry"})
        oracle = _ok(_run(elision_env, "node.scry", params))
    actual_loading = actual.pop("archive_elision")
    oracle_loading = oracle.pop("archive_elision")
    assert actual_loading["temporarily_loaded_notes"] <= oracle_loading["temporarily_loaded_notes"]
    assert actual == oracle


def test_scry_batches_selected_originals_from_one_file(
    elision_env, isolated_registry, monkeypatch,
):
    path = elision_env["archive_path"]
    document = parse_archive(path.read_bytes(), nest=_nest)
    child_note = BIG_NOTE + "\nThe selected child is also large."
    next(row for row in document["nodes"] if row["id"] == ARCH_CHILD)["note"] = child_note
    document["archive"]["nodes_sha256"] = nodes_sha256(document["nodes"])
    path.write_text(serialize_archive(document), encoding="utf-8")
    store = elision_env["store"]
    original = store._read_original_document
    reads = []

    def observed(*args):
        reads.append(args[0])
        return original(*args)

    monkeypatch.setattr(store, "_read_original_document", observed)
    result = _ok(_run(elision_env, "node.scry", {
        "root_handle": ARCH_BIG, "size_limit": 100, "allow_anchor_dock": True,
    }))
    assert result["root"]["note"] == BIG_NOTE
    assert result["children"][0]["note"] == child_note
    assert reads == [str(path)]
    assert result["archive_elision"]["temporarily_loaded_notes"] == 2


def test_scry_reports_a_changed_selected_original(
    elision_env, isolated_registry,
):
    store, path = elision_env["store"], elision_env["archive_path"]
    live = elision_env["client"]._cache_view_publisher.capture()
    store.overlay_for(live)
    stat = path.stat()
    _replace_original_note(elision_env, BIG_NOTE.replace("a" * 120, "z" * 120))
    assert path.stat().st_size == stat.st_size
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    result = _run(elision_env, "node.scry", {
        "root_handle": ARCH_BIG, "depth": 0, "size_limit": 1,
        "allow_anchor_dock": True,
    })
    assert result["success"] is False
    assert "source file changed" in result["error"]["message"]
