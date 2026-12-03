"""Qualified node parcels restore their content and metadata ancestors only."""
from __future__ import annotations

import os

import pytest

from workflowy_mcp import cache_index as ci, server
from workflowy_mcp.archive_texts import archive_elision_notice
from workflowy_mcp.coherence.operation_cache import current_operation_cache
from workflowy_mcp.node_archive import build_archive_document, serialize_archive

from test_archive_elision_reads import (
    AP_BIG, ARCH_BIG, ARCH_CHILD, BIG_NOTE, CHILD_NOTE, LIVE_CHILD, LIVE_DOCK, SOURCE_CACHE,
    _nest, _ok, _prefix, _rec, _replace_original_note, _run, elision_env,
)
from test_carried_index import isolated_registry

SMALL_ROOT = "88888888-0000-0000-0000-000000000008"
OTHER_ROOT = "99999999-0000-0000-0000-000000000009"
SMALL_NOTE = "The selected small root has a complete body."


def add_archive(env, uid, name, note):
    document = build_archive_document(
        [_rec(uid, name=name, parent_id=LIVE_DOCK, note=note)],
        nest=_nest, node_id=uid, name=name, description=None,
        exported_at="2026-10-02T12:00:00Z", source_cache=dict(SOURCE_CACHE),
    )
    (env["tmp_path"] / (uid + ".json")).write_text(
        serialize_archive(document), encoding="utf-8",
    )


def run_node(env, handle):
    return _ok(_run(env, "glimpse.run", {"render_spec": {"node": handle}}))


def test_small_qualified_node_never_loads_an_unrelated_original(
    elision_env, isolated_registry, monkeypatch,
):
    add_archive(elision_env, SMALL_ROOT, "[ap:SMALLROOT] Small root", SMALL_NOTE)

    def forbidden(*args):
        raise AssertionError("A qualified small node must not load unrelated bodies")

    monkeypatch.setattr(elision_env["store"], "_read_original_document", forbidden)
    result = run_node(elision_env, SMALL_ROOT)
    _banner, notice, body = _prefix(result)
    assert notice == archive_elision_notice(1, 0)
    assert SMALL_NOTE in body
    assert "Archive note body elided" not in body


def test_qualified_node_loads_only_its_pinned_original_file(
    elision_env, isolated_registry, monkeypatch,
):
    add_archive(elision_env, OTHER_ROOT, "[ap:OTHERBIG] Other root", BIG_NOTE)
    store = elision_env["store"]
    original = store._read_original_document
    reads = []

    def observed(path, sha256):
        reads.append(path)
        assert path == str(elision_env["archive_path"])
        return original(path, sha256)

    monkeypatch.setattr(store, "_read_original_document", observed)
    result = run_node(elision_env, ARCH_BIG)
    _banner, notice, body = _prefix(result)
    assert notice == archive_elision_notice(2, 1)
    assert BIG_NOTE in body
    assert reads == [str(elision_env["archive_path"])]


def test_qualified_node_restores_ancestor_notes_before_render_metadata(
    elision_env, isolated_registry, monkeypatch,
):
    add_archive(elision_env, OTHER_ROOT, "[ap:OTHERBIG] Other root", BIG_NOTE)
    dispatch = server._glimpse_dispatch_spec
    observed = []

    async def checked(*args, **kwargs):
        view = current_operation_cache().view
        assert view.nodes_by_id[ARCH_BIG]["note"] == BIG_NOTE
        assert "Archive note body elided" in view.nodes_by_id[OTHER_ROOT]["note"]
        observed.append(True)
        return await dispatch(*args, **kwargs)

    monkeypatch.setattr(server, "_glimpse_dispatch_spec", checked)
    result = run_node(elision_env, ARCH_CHILD)
    assert observed
    _banner, notice, body = _prefix(result)
    assert notice == archive_elision_notice(2, 1)
    assert CHILD_NOTE in body
    assert BIG_NOTE not in body


@pytest.mark.parametrize("verb,key,parcel", [
    ("glimpse.run", "render_spec", {"node": ARCH_BIG}),
    ("glimpse.run", "render_spec", {"ref": ARCH_BIG, "kind": "node"}),
    ("glimpse.estate", "handle", {"node": ARCH_BIG}),
])
def test_qualified_node_matches_the_complete_hydration_oracle(
    elision_env, isolated_registry, monkeypatch, verb, key, parcel,
):
    add_archive(elision_env, OTHER_ROOT, "[ap:OTHERBIG] Other root", BIG_NOTE)
    params = {key: parcel}
    actual = _ok(_run(elision_env, verb, params))
    invoke = server._invoke_archive_overlay

    async def full_view(context, spec, handler, *unused_params):
        return await invoke(context, spec, handler)

    with monkeypatch.context() as mp:
        mp.setattr(server, "_invoke_archive_overlay", full_view)
        oracle = _ok(_run(elision_env, verb, params))
    actual_banner, actual_notice, actual_body = _prefix(actual)
    oracle_banner, oracle_notice, oracle_body = _prefix(oracle)
    assert actual_banner == oracle_banner
    assert actual_notice == archive_elision_notice(2, 1)
    assert oracle_notice == archive_elision_notice(2, 2)
    assert actual_body == oracle_body


def test_scoped_hydration_keeps_unselected_notes_slim_and_the_base_unmodified(
    elision_env, isolated_registry,
):
    add_archive(elision_env, OTHER_ROOT, "[ap:OTHERBIG] Other root", BIG_NOTE)
    store = elision_env["store"]
    live = elision_env["client"]._cache_view_publisher.capture()
    overlay = store.overlay_for(live)
    slim = overlay.augmented_view
    view = store.hydrated_view(overlay, (ARCH_BIG,))
    assert view.nodes_by_id[ARCH_BIG]["note"] == BIG_NOTE
    assert "Archive note body elided" in view.nodes_by_id[OTHER_ROOT]["note"]
    assert "Archive note body elided" in slim.nodes_by_id[ARCH_BIG]["note"]
    assert ci._entry(view).derived and not ci._entry(view).augmented
    assert ci._entry(view).base() is slim
    assert store.hydrated_view(overlay, ()) is slim


def test_unrelated_changed_original_does_not_refuse_a_valid_qualified_node(
    elision_env, isolated_registry,
):
    add_archive(elision_env, SMALL_ROOT, "[ap:SMALLROOT] Small root", SMALL_NOTE)
    store, path = elision_env["store"], elision_env["archive_path"]
    live = elision_env["client"]._cache_view_publisher.capture()
    store.overlay_for(live)
    stat = path.stat()
    _replace_original_note(elision_env, BIG_NOTE.replace("a" * 120, "z" * 120))
    assert path.stat().st_size == stat.st_size
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert SMALL_NOTE in run_node(elision_env, SMALL_ROOT)


def test_changed_selected_original_is_still_an_explicit_error(
    elision_env, isolated_registry,
):
    store, path = elision_env["store"], elision_env["archive_path"]
    live = elision_env["client"]._cache_view_publisher.capture()
    store.overlay_for(live)
    stat = path.stat()
    _replace_original_note(elision_env, BIG_NOTE.replace("a" * 120, "z" * 120))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    result = _run(elision_env, "glimpse.run", {"render_spec": {"node": ARCH_BIG}})
    assert result["success"] is False
    assert "source file changed" in result["error"]["message"]


@pytest.mark.parametrize("verb,key,parcel", [
    ("glimpse.run", "render_spec", {"node": ARCH_BIG}),
    ("glimpse.run", "render_spec", {"node": f"[ap:{AP_BIG}]"}),
    ("glimpse.run", "render_spec", {"ref": ARCH_BIG, "kind": "node"}),
    ("glimpse.estate", "handle", {"node": ARCH_BIG}),
])
def test_qualified_archived_identity_cannot_be_shadowed_by_a_live_code_symbol(
    elision_env, isolated_registry, monkeypatch, verb, key, parcel,
):
    calls = []

    async def live_symbol(*, file_path, symbol, symbol_kind, view=None):
        calls.append(symbol)
        return {"candidates": [{"uuid": LIVE_CHILD, "name": ARCH_BIG}]}

    monkeypatch.setattr(elision_env["client"], "read_uuid_from_symbol", live_symbol)
    qualified = _ok(_run(elision_env, verb, {key: parcel}))
    assert BIG_NOTE in qualified
    assert calls == []

    # The identical UUID string is still a genuinely mixed input here.
    # Its live symbol leg precedes the archived UUID, exactly as before.
    mixed = _ok(_run(elision_env, "lightning_rod.render_symbols", {
        "symbols": [ARCH_BIG], "root_handles": [LIVE_DOCK],
    }))
    assert calls == [ARCH_BIG]
    assert "a live note" in mixed
    assert BIG_NOTE not in mixed


def test_qualified_node_type_and_scoped_content_survive_saved_spec_reprojection(
    elision_env, isolated_registry, monkeypatch,
):
    add_archive(elision_env, OTHER_ROOT, "[ap:OTHERBIG] Other root", BIG_NOTE)

    async def forbidden_symbol(**kwargs):
        raise AssertionError("A saved qualified node must retain its node type")

    monkeypatch.setattr(elision_env["client"], "read_uuid_from_symbol", forbidden_symbol)
    first = _ok(_run(elision_env, "glimpse.run", {
        "render_spec": {"node": ARCH_BIG}, "include_rows": True,
    }))
    assert first["render_spec"]["lightning"]["node_only"] is True
    second = _ok(_run(elision_env, "glimpse.run", {
        "render_spec": first["render_spec"], "include_rows": True,
    }))
    assert first["markdown"] == second["markdown"]
    assert first["rows"] == second["rows"]
    assert second["render_spec"]["lightning"]["node_only"] is True
    assert second["archive_elision"]["temporarily_loaded_notes"] == 1
