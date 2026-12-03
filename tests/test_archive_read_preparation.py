"""Archive reads reuse slim lineage and restore only Scry's selected records."""
from __future__ import annotations

import asyncio

from workflowy_mcp import archive_store, cache_index as ci, server
from workflowy_mcp.client.api_client_etch import EXPORT_TOPOLOGY
from workflowy_mcp.coherence.operation_cache import (
    cache_operation_boundary,
    current_operation_cache,
)
from workflowy_mcp.node_archive import build_archive_document, serialize_archive

from test_archive_elision_reads import (
    ARCH_BIG, ARCH_CHILD, BIG_NOTE, CHILD_NOTE, LIVE_DOCK, SOURCE_CACHE,
    _nest, _ok, _rec, _run, elision_env,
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
