"""The frozen state (MasterSpec [ap:NMAS6N] §4, §5.1, §5.5; §10 N1-N3).

What §10 says proves it: one test per row of §4.3 at the seam and at the
backstop, and each allowed write on a frozen page (another tag, completion,
moving a frozen root whole); a refused write leaves the page byte-equal; a
lost register re-adopts the marked roots; a hand-typed mark is adopted after
a refresh and a deleted one thawed; every verb of §4.3's table writes one
journal line, a refusal's line carries its frozen root and a move's line
both ancestries. Plus the fingerprint, §4.8, the verbs and the registry.

Everything runs on in-memory cache views and a temporary state folder: no
live API, no runtime or archive folder of the operator.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import pytest

from coherence_harness import ACCOUNT_A, make_boundary_capable

from workflowy_mcp import freeze_state as fz
from workflowy_mcp import mutation_locks as locks
from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
from workflowy_mcp.mutation_lease_governance import (
    build_region_child_set, build_region_exact_node, build_region_subtree,
)


def uid(label: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"freeze-state:{label}"))


VAULT, PROG, FROZ, INNER, NESTED, NESTED_CHILD = (uid(x) for x in ("vault", "prog", "froz", "inner", "nested", "nested_child"))
LIVE, LIVE_CHILD, PINNED, ELSEWHERE, MAPPED = (uid(x) for x in ("live", "live_child", "pinned", "elsewhere", "mapped"))


def rows() -> list[dict]:
    return [
        {"id": VAULT, "name": "Vault", "note": "", "parent_id": None, "priority": 0},
        {"id": PROG, "name": "Program root #prog-root", "note": "program note", "parent_id": VAULT, "priority": 0},
        {"id": FROZ, "name": "[ap:FRZ1] Result page #frozen", "note": "the result", "parent_id": PROG, "priority": 0},
        {"id": INNER, "name": "inner node", "note": "inner note", "parent_id": FROZ, "priority": 0},
        {"id": NESTED, "name": "[ap:NST1] nested root #frozen", "note": "", "parent_id": FROZ, "priority": 1},
        {"id": NESTED_CHILD, "name": "nested child", "note": "x", "parent_id": NESTED, "priority": 0},
        {"id": LIVE, "name": "Live page", "note": "live", "parent_id": PROG, "priority": 1},
        {"id": LIVE_CHILD, "name": "live child", "note": "", "parent_id": LIVE, "priority": 0},
        {"id": PINNED, "name": "Speed line #pinned", "note": "", "parent_id": LIVE, "priority": 1},
        {"id": ELSEWHERE, "name": "Elsewhere", "note": "", "parent_id": VAULT, "priority": 1},
        {"id": MAPPED, "name": "module.py", "note": "Path: src/module.py", "parent_id": ELSEWHERE, "priority": 0},
    ]


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    fz.set_state_dir_for_tests(tmp_path / "state")
    fz.set_freeze_settings_for_tests(fz.FreezeSettings())
    monkeypatch.setattr(locks, "_governor_interval_seconds", lambda: 1.0)
    yield tmp_path / "state"
    fz.set_state_dir_for_tests()
    fz.set_freeze_settings_for_tests(None)
    assert not locks._LOCKS.holders and not locks._LOCKS.waiters


def _client(tmp_path, nodes=None):
    client = SimpleNamespace(
        api_key="freeze-fake-key-never-connect",
        _write_governor=SimpleNamespace(paths=SimpleNamespace(jobs_root=tmp_path / "jobs", account_scope_id=ACCOUNT_A)),
    )
    return make_boundary_capable(client, nodes=nodes if nodes is not None else rows())


def _nodes(client):
    return client._cache_view_publisher.capture().nodes_by_id


def _journal(state_dir: Path) -> list[dict]:
    lines = []
    for path in sorted(state_dir.glob("activity-*.jsonl")):
        lines.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    return lines


def _register(state_dir: Path) -> list[dict]:
    path = state_dir / fz.REGISTER_FILENAME
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


BUILD = {"exact": build_region_exact_node, "child": build_region_child_set, "subtree": build_region_subtree}


def _regions(nodes, *requests):
    return [BUILD[kind](key, cache_by_id=nodes) for kind, key in requests]


def _admit(nodes, label, *requests, outermost=False):
    snapshot = SimpleNamespace(nodes_by_id=nodes, view=None)
    return fz.seam_admit(label=label, verb=label, regions=_regions(nodes, *requests), snapshot=snapshot, outermost=outermost)


# ---------------------------------------------------------------------------
# §4.3 at the seam: one test per row
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("label", sorted(fz.EDIT_LABELS))
def test_seam_row1_edit_refused_when_target_frozen(tmp_path, label):
    """Row 1: edit/append/prepend note, rename, emoji, AP-ID assign/remove (and touch)."""
    nodes = _nodes(_client(tmp_path))
    with pytest.raises(fz.FrozenTargetError) as caught:
        _admit(nodes, label, ("exact", INNER))
    assert caught.value.extra["frozen_root"] == FROZ
    assert caught.value.extra["rule"] == fz.RULE_TARGET
    _admit(nodes, label, ("exact", LIVE))  # an unfrozen target passes


@pytest.mark.parametrize("label", sorted(fz.CREATE_LABELS))
def test_seam_row2_create_refused_beneath_frozen_parent(tmp_path, label):
    nodes = _nodes(_client(tmp_path))
    for parent in (FROZ, INNER):
        with pytest.raises(fz.FrozenTargetError) as caught:
            _admit(nodes, label, ("child", parent))
        assert caught.value.extra["rule"] == fz.RULE_PARENT
        assert caught.value.extra["parent"] == parent
    _admit(nodes, label, ("child", LIVE))


def test_seam_row2_extract_refuses_frozen_source_or_parent(tmp_path):
    nodes = _nodes(_client(tmp_path))
    with pytest.raises(fz.FrozenTargetError) as caught:
        _admit(nodes, "anchor.point.extract", ("exact", LIVE), ("child", FROZ))
    assert caught.value.extra["rule"] == fz.RULE_PARENT
    with pytest.raises(fz.FrozenTargetError) as caught:
        _admit(nodes, "anchor.point.extract", ("exact", INNER), ("child", LIVE))
    assert caught.value.extra["rule"] == fz.RULE_TARGET
    _admit(nodes, "anchor.point.extract", ("exact", LIVE), ("child", ELSEWHERE))


def test_seam_row3_move_into_frozen_parent_refused(tmp_path):
    nodes = _nodes(_client(tmp_path))
    with pytest.raises(fz.FrozenTargetError) as caught:
        _admit(nodes, "node.move", ("exact", LIVE_CHILD), ("child", LIVE), ("child", FROZ))
    assert caught.value.extra["rule"] == fz.RULE_PARENT


def test_seam_row3_move_out_of_frozen_subtree_refused_unless_a_frozen_root(tmp_path):
    nodes = _nodes(_client(tmp_path))
    with pytest.raises(fz.FrozenTargetError) as caught:
        _admit(nodes, "node.move", ("exact", INNER), ("child", FROZ), ("child", ELSEWHERE))
    assert caught.value.extra["rule"] == fz.RULE_MOVE_INSIDE
    # Allowed: a frozen root moved whole, also one nested in a frozen subtree.
    _admit(nodes, "node.move", ("exact", FROZ), ("child", PROG), ("child", ELSEWHERE))
    _admit(nodes, "node.move", ("exact", NESTED), ("child", FROZ), ("child", ELSEWHERE))


def test_seam_promote_move_refuses_a_frozen_node_it_would_annotate(tmp_path):
    nodes = _nodes(_client(tmp_path))
    with pytest.raises(fz.FrozenTargetError):
        _admit(nodes, "anchor.point.promote:item", ("exact", FROZ), ("child", PROG), ("child", ELSEWHERE))
    with pytest.raises(fz.FrozenTargetError):  # derivative: creates beneath the destination
        _admit(nodes, "anchor.point.promote:item", ("child", FROZ))
    _admit(nodes, "anchor.point.promote:item", ("exact", LIVE_CHILD), ("child", LIVE), ("child", ELSEWHERE))


def test_seam_row4_delete_refused_for_frozen_or_holding_frozen(tmp_path):
    nodes = _nodes(_client(tmp_path))
    for target, parent in ((INNER, FROZ), (FROZ, PROG), (PROG, VAULT)):
        with pytest.raises(fz.FrozenTargetError) as caught:
            _admit(nodes, "node.delete", ("subtree", target), ("child", parent))
        assert caught.value.extra["rule"] == fz.RULE_DELETE
        assert FROZ in caught.value.extra["frozen_roots"]
    _admit(nodes, "node.delete", ("subtree", LIVE_CHILD), ("child", LIVE))


@pytest.mark.parametrize("label", sorted(fz.TAG_LABELS | fz.COMPLETE_LABELS))
def test_seam_tags_and_completion_pass_on_frozen_pages(tmp_path, label):
    """Allowed on frozen pages: other tags (the backstop rules on marks) and completion."""
    nodes = _nodes(_client(tmp_path))
    region = ("subtree", INNER) if label.endswith(":recomplete") else ("exact", INNER)
    _admit(nodes, label, region)


# ---------------------------------------------------------------------------
# §4.3 at the backstop (the sole mutating HTTP send)
# ---------------------------------------------------------------------------


def _send(client, method, url, payload=None, **kw):
    async def run():
        async with cache_operation_boundary(client, "test"):
            return fz.backstop_before_send(client, method, url, payload, operation="test", **kw)
    return asyncio.run(run())


def test_backstop_row1_rename_and_note_refused_other_tags_pass(tmp_path):
    client = _client(tmp_path)
    with pytest.raises(fz.FrozenTargetError):
        _send(client, "POST", f"/nodes/{INNER}", {"name": "renamed node", "note": "inner note"})
    with pytest.raises(fz.FrozenTargetError):
        _send(client, "POST", f"/nodes/{INNER}", {"name": "inner node", "note": "edited"})
    # Another trailing tag, same base and note: allowed on a frozen page.
    facts = _send(client, "POST", f"/nodes/{INNER}", {"name": "inner node #reviewed", "note": "inner note"})
    assert facts["kind"] == "update"
    _send(client, "POST", f"/nodes/{LIVE}", {"name": "Live page renamed", "note": "changed"})


def test_backstop_row5_marks_change_only_through_the_freeze_verbs(tmp_path):
    client = _client(tmp_path)
    with pytest.raises(fz.FrozenTargetError) as caught:
        _send(client, "POST", f"/nodes/{LIVE}", {"name": "Live page #frozen"})
    assert caught.value.extra["rule"] == fz.RULE_MARK and caught.value.extra["frozen_root"] is None
    with pytest.raises(fz.FrozenTargetError):
        _send(client, "POST", f"/nodes/{FROZ}", {"name": "[ap:FRZ1] Result page"})
    with pytest.raises(fz.FrozenTargetError):
        _send(client, "POST", f"/nodes/{PINNED}", {"name": "Speed line"})
    with fz.authorized_mark_change(LIVE, "frozen"):
        _send(client, "POST", f"/nodes/{LIVE}", {"name": "Live page #frozen"})
    with fz.authorized_mark_change(FROZ, "frozen"):
        _send(client, "POST", f"/nodes/{FROZ}", {"name": "[ap:FRZ1] Result page"})


def test_backstop_rows_2_3_4_and_completion(tmp_path):
    client = _client(tmp_path)
    with pytest.raises(fz.FrozenTargetError):
        _send(client, "POST", "/nodes/", {"parent_id": INNER, "name": "new"})
    with pytest.raises(fz.FrozenTargetError):  # the LLM insert names its parent explicitly
        _send(client, "POST", "https://workflowy.com/api/llm/doc/edit", {"root": "x"}, write_parent=FROZ)
    _send(client, "POST", "/nodes/", {"parent_id": LIVE, "name": "new"})
    with pytest.raises(fz.FrozenTargetError):
        _send(client, "POST", f"/nodes/{LIVE}/move", {"parent_id": FROZ, "position": "top"})
    with pytest.raises(fz.FrozenTargetError):
        _send(client, "POST", f"/nodes/{INNER}/move", {"parent_id": ELSEWHERE, "position": "top"})
    _send(client, "POST", f"/nodes/{FROZ}/move", {"parent_id": ELSEWHERE, "position": "top"})
    for target in (INNER, PROG):
        with pytest.raises(fz.FrozenTargetError):
            _send(client, "DELETE", f"/nodes/{target}")
    _send(client, "DELETE", f"/nodes/{LIVE_CHILD}")
    for action in ("complete", "uncomplete"):
        assert _send(client, "POST", f"/nodes/{INNER}/{action}")["kind"] == "complete"


# ---------------------------------------------------------------------------
# The refusal: nothing written, byte-equal, journaled, contested, explained
# ---------------------------------------------------------------------------


def test_refused_write_leaves_the_page_byte_equal_and_journals_the_frozen_root(tmp_path, _state):
    client = _client(tmp_path)
    fz.append_register_events([{"event": "freeze", "at": "2026-11-24T10:00:00.000Z", "root": FROZ,
                                "by": "conductor", "basis": "accepted_final", "basis_ref": "[ap:Q2VZRW]",
                                "program_root": PROG, "node_count": 4, "fingerprint": "f"}])
    before = json.dumps(dict(_nodes(client)), sort_keys=True)
    ran = []

    async def scenario():
        async with cache_operation_boundary(client, "node.edit"):
            async with locks.mutation_region_locks(
                client=client, operation_label="node.edit",
                region_factory=lambda s: (build_region_exact_node(INNER, cache_by_id=s.nodes_by_id),),
            ):
                ran.append("body")

    with pytest.raises(fz.FrozenTargetError) as caught:
        asyncio.run(scenario())
    assert ran == []
    assert json.dumps(dict(_nodes(client)), sort_keys=True) == before
    extra = caught.value.extra
    assert (extra["frozen_root"], extra["frozen_at"], extra["basis"], extra["by"], extra["program_root"]) == (
        FROZ, "2026-11-24T10:00:00.000Z", "accepted_final", "conductor", PROG)
    message = str(caught.value)
    for needle in ("is inside the frozen page [ap:FRZ1]", "Nothing was written", "unfreeze it with a reason",
                   "continue in a new page that cites it", "accepted_final"):
        assert needle in message
    [line] = _journal(_state)
    assert (line["outcome"], line["verb"], line["target"], line["frozen_root"]) == ("refused", "node.edit", INNER, FROZ)
    state = fz.read_register()
    assert state.entry(FROZ)["contested"] is True


def test_every_table_verb_writes_one_journal_line(tmp_path, _state):
    client = _client(tmp_path)
    cases = [
        ("node.edit", lambda s: (build_region_exact_node(LIVE, cache_by_id=s.nodes_by_id),), LIVE, None),
        ("tag.add", lambda s: (build_region_exact_node(INNER, cache_by_id=s.nodes_by_id),), INNER, None),
        ("workflowy_complete_node", lambda s: (build_region_exact_node(INNER, cache_by_id=s.nodes_by_id),), INNER, None),
        ("node.etch", lambda s: (build_region_child_set(LIVE, cache_by_id=s.nodes_by_id),), None, LIVE),
        ("node.move", lambda s: (build_region_exact_node(FROZ, cache_by_id=s.nodes_by_id),
                                 build_region_child_set(PROG, cache_by_id=s.nodes_by_id),
                                 build_region_child_set(ELSEWHERE, cache_by_id=s.nodes_by_id)), FROZ, ELSEWHERE),
        ("node.delete", lambda s: (build_region_subtree(LIVE_CHILD, cache_by_id=s.nodes_by_id),
                                   build_region_child_set(LIVE, cache_by_id=s.nodes_by_id)), LIVE_CHILD, None),
    ]

    async def scenario(label, factory):
        async with cache_operation_boundary(client, label):
            async with locks.mutation_region_locks(client=client, operation_label=label, region_factory=factory):
                fz.backstop_after_send({"kind": "update"}, ok=True)

    for index, (label, factory, target, parent) in enumerate(cases, start=1):
        asyncio.run(scenario(label, factory))
        lines = _journal(_state)
        assert len(lines) == index, label
        line = lines[-1]
        assert (line["verb"], line["outcome"], line["target"], line["parent"]) == (label, "accepted", target, parent)
        assert line["ancestors"][0] == VAULT
    move_line = [line for line in _journal(_state) if line["verb"] == "node.move"][0]
    assert move_line["ancestors"] == [VAULT, PROG, FROZ]
    assert move_line["parent_ancestors"] == [VAULT, ELSEWHERE]
    tag_line = [line for line in _journal(_state) if line["verb"] == "tag.add"][0]
    assert tag_line["tags"] == []


def test_backstop_outside_a_seam_journals_each_write(tmp_path, _state):
    client = _client(tmp_path)
    facts = _send(client, "POST", f"/nodes/{LIVE}", {"name": "Live page #seen"})
    fz.backstop_after_send(facts, ok=True)
    with pytest.raises(fz.FrozenTargetError):
        _send(client, "POST", f"/nodes/{INNER}", {"note": "edited"})
    accepted, refused = _journal(_state)
    assert (accepted["outcome"], accepted["target"], accepted["tags"]) == ("accepted", LIVE, ["seen"])
    assert (refused["outcome"], refused["frozen_root"]) == ("refused", FROZ)


def test_no_archive_folder_still_enforces_marks_and_writes_no_files(tmp_path):
    fz.set_state_dir_for_tests(None)
    client = _client(tmp_path)
    with pytest.raises(fz.FrozenTargetError) as caught:
        _send(client, "POST", f"/nodes/{INNER}", {"note": "edited"})
    assert "not yet in the register" in str(caught.value) or "cannot be read" in str(caught.value)
    assert fz.register_path() is None and fz.journal_path(fz.utc_now()) is None
    with pytest.raises(fz.RegisterUnavailable):
        fz.append_register_events([{"event": "thaw", "at": "t", "root": FROZ}])


# ---------------------------------------------------------------------------
# §4.7 fingerprint and §4.8 delete
# ---------------------------------------------------------------------------


def test_fingerprint_ignores_tags_completion_and_timestamps_but_not_content_or_order(tmp_path):
    base = {row["id"]: row for row in rows()}
    reference = fz.subtree_fingerprint(FROZ, base)
    assert reference is not None and reference[1] == 4

    def variant(node, **changes):
        copy = {k: dict(v) for k, v in base.items()}
        copy[node].update(changes)
        return fz.subtree_fingerprint(FROZ, copy)[0]

    assert variant(FROZ, name="[ap:FRZ1] Result page") == reference[0]  # the mark itself
    assert variant(INNER, name="inner node #done #x") == reference[0]
    assert variant(INNER, completed=True, completedAt=5, modifiedAt=9) == reference[0]
    assert variant(INNER, name="inner node edited") != reference[0]
    assert variant(INNER, note="changed") != reference[0]
    assert variant(INNER, priority=5) != reference[0]  # child order


def _export_file(tmp_path, nodes, root: str) -> Path:
    """Write the archive node.export would write for ``root``'s cached subtree."""

    from workflowy_mcp.client.api_client_etch import WorkFlowyClientEtch
    from workflowy_mcp.node_archive import build_archive_document, serialize_archive

    keep, frontier = [root], [root]
    while frontier:
        parent = frontier.pop()
        children = [key for key, row in nodes.items() if row.get("parent_id") == parent]
        keep.extend(children)
        frontier.extend(children)
    document = build_archive_document(
        [dict(nodes[key]) for key in keep],
        nest=WorkFlowyClientEtch.__new__(WorkFlowyClientEtch)._build_hierarchy, node_id=root,
        name="r", description=None, exported_at="2026-11-25T12:00:00Z",
        source_cache={"epoch_number": 1, "epoch_id": "e1", "adopted_sequence": 1},
    )
    export = tmp_path / f"export-{root[:8]}.json"
    export.write_text(serialize_archive(document), encoding="utf-8")
    return export


def _rows_with(**changes: dict) -> list[dict]:
    """rows() with per-node field changes, keyed by the node's module constant name."""

    by_name = {name: globals()[name] for name in changes}
    out = [dict(row) for row in rows()]
    for row in out:
        for name, fields in changes.items():
            if row["id"] == by_name[name]:
                row.update(fields)
    return out


def test_delete_of_frozen_material_needs_a_matching_verified_export(tmp_path, _state):
    client = _client(tmp_path)
    nodes = _nodes(client)
    export = _export_file(tmp_path, nodes, FROZ)
    authorization = fz.export_fingerprint(str(export), FROZ)
    with fz.authorized_delete(authorization):
        frame = _admit(nodes, "node.delete", ("subtree", FROZ), ("child", PROG), outermost=True)
    assert frame.delete_authorized and {item["root"] for item in frame.archived} == {FROZ, NESTED}
    fz.seam_exit(frame, None)
    # A changed live page no longer matches its export.
    changed = [dict(row) for row in rows()]
    for row in changed:
        if row["id"] == INNER:
            row["note"] = "edited by hand"
    nodes2 = _nodes(_client(tmp_path, changed))
    with fz.authorized_delete(authorization), pytest.raises(fz.FrozenTargetError) as caught:
        _admit(nodes2, "node.delete", ("subtree", FROZ), ("child", PROG))
    assert caught.value.extra["rule"] == fz.RULE_EXPORT
    # Frozen material keeps the §4.4 doctrine's code; the rule says why.
    assert caught.value.code == fz.FROZEN_TARGET_CODE


def test_verified_export_is_checked_with_no_frozen_material(tmp_path, _state):
    """§4.8 unconditional (the declared capability): an unfrozen subtree, and one whose
    last frozen root was unfrozen after the export, are checked exactly the same way."""

    nodes = _nodes(_client(tmp_path))
    authorization = fz.export_fingerprint(str(_export_file(tmp_path, nodes, LIVE_CHILD)), LIVE_CHILD)
    with fz.authorized_delete(authorization):
        frame = _admit(nodes, "node.delete", ("subtree", LIVE_CHILD), ("child", LIVE), outermost=True)
    assert frame.delete_authorized and frame.archived == []
    fz.seam_exit(frame, None)

    edited = _nodes(_client(tmp_path, _rows_with(LIVE_CHILD={"name": "live child, edited"})))
    with fz.authorized_delete(authorization), pytest.raises(fz.FrozenTargetError) as caught:
        _admit(edited, "node.delete", ("subtree", LIVE_CHILD), ("child", LIVE), outermost=True)
    assert caught.value.code == fz.EXPORT_MISMATCH_CODE
    assert caught.value.extra["rule"] == fz.RULE_EXPORT and caught.value.extra["frozen_roots"] == []
    assert caught.value.extra["nothing_written"] is True
    assert "does not match the live page" in str(caught.value)
    assert [line["rule"] for line in _journal(_state) if line["outcome"] == "refused"] == [fz.RULE_EXPORT]
    assert not [event for event in _register(_state) if event["event"] == "refused"]

    # Exported while frozen, then the last frozen roots were unfrozen and a node edited.
    frozen_export = fz.export_fingerprint(str(_export_file(tmp_path, nodes, FROZ)), FROZ)
    thawed = {"FROZ": {"name": "[ap:FRZ1] Result page"}, "NESTED": {"name": "[ap:NST1] nested root"}}
    unchanged = _nodes(_client(tmp_path, _rows_with(**thawed)))
    with fz.authorized_delete(frozen_export):
        assert _admit(unchanged, "node.delete", ("subtree", FROZ), ("child", PROG)) is None
    changed = _nodes(_client(tmp_path, _rows_with(**thawed, INNER={"note": "written after the unfreeze"})))
    with fz.authorized_delete(frozen_export), pytest.raises(fz.FrozenTargetError) as caught:
        _admit(changed, "node.delete", ("subtree", FROZ), ("child", PROG))
    assert caught.value.code == fz.EXPORT_MISMATCH_CODE and caught.value.extra["rule"] == fz.RULE_EXPORT

    # The backstop (a delete sent with no seam frame) applies the same check.
    client = _client(tmp_path, _rows_with(LIVE_CHILD={"note": "edited"}))
    with fz.authorized_delete(authorization), pytest.raises(fz.FrozenTargetError) as caught:
        _send(client, "DELETE", f"/nodes/{LIVE_CHILD}")
    assert caught.value.code == fz.EXPORT_MISMATCH_CODE


def test_verified_export_refuses_a_pinned_node_at_or_below_the_target(tmp_path, _state):
    nodes = _nodes(_client(tmp_path))
    for target, parent in ((LIVE, PROG), (PINNED, LIVE)):
        authorization = fz.export_fingerprint(str(_export_file(tmp_path, nodes, target)), target)
        with fz.authorized_delete(authorization), pytest.raises(fz.FrozenTargetError) as caught:
            _admit(nodes, "node.delete", ("subtree", target), ("child", parent))
        assert caught.value.code == fz.PINNED_TARGET_CODE
        assert caught.value.extra["rule"] == fz.RULE_PINNED and caught.value.extra["pins"] == [PINNED]
        assert "pinned page" in str(caught.value)
    # A pin beside the target is not below it: the delete is admitted.
    authorization = fz.export_fingerprint(str(_export_file(tmp_path, nodes, LIVE_CHILD)), LIVE_CHILD)
    with fz.authorized_delete(authorization):
        _admit(nodes, "node.delete", ("subtree", LIVE_CHILD), ("child", LIVE))
    # A pin inside frozen material: refused under the frozen doctrine's code, the rule says why.
    pinned_inside = _nodes(_client(tmp_path, _rows_with(INNER={"name": "inner node #pinned"})))
    authorization = fz.export_fingerprint(str(_export_file(tmp_path, pinned_inside, FROZ)), FROZ)
    with fz.authorized_delete(authorization), pytest.raises(fz.FrozenTargetError) as caught:
        _admit(pinned_inside, "node.delete", ("subtree", FROZ), ("child", PROG))
    assert caught.value.code == fz.FROZEN_TARGET_CODE and caught.value.extra["rule"] == fz.RULE_PINNED
    assert caught.value.extra["pins"] == [INNER]


def test_the_daemon_declares_the_unconditional_verified_export_capability(monkeypatch):
    from workflowy_mcp import server

    declared = {"node.delete.verified_export": {
        "version": 1, "unconditional": True, "rules": ["pinned_target", "export_mismatch"],
    }}
    assert fz.declared_capabilities() == declared
    ping = asyncio.run(server._system_ping_impl())
    assert ping["capabilities"] == declared
    described = server.build_node_registry().describe_full("delete")
    assert "EVERY delete that names it" in described["summary"]
    assert "capabilities['node.delete.verified_export']" in described["summary"]
    assert {"export_mismatch", "pinned_target", "frozen_target"} <= set(described["error_codes"])
    assert "capabilities" in server.build_system_registry().describe_full("ping")["summary"]


def test_exception_mapper_carries_the_verified_export_refusal_codes(tmp_path):
    from workflowy_mcp import server

    spec = server.build_node_registry().resolve("delete")
    nodes = _nodes(_client(tmp_path))
    for rule, pins in ((fz.RULE_EXPORT, ()), (fz.RULE_PINNED, (PINNED,))):
        refusal = fz.refuse(verb="node.delete", rule=rule, target=LIVE, roots=[], nodes_by_id=nodes,
                            settings=fz.FreezeSettings(), export="x.json", pins=pins)
        envelope = server._mcp_exception_mapper(spec, refusal)
        assert envelope["error"]["code"] == rule and envelope["error"]["extra"]["rule"] == rule


# ---------------------------------------------------------------------------
# §4.2 register, §4.6 reconciliation
# ---------------------------------------------------------------------------


def test_register_fold_contest_reaffirm_thaw_and_release():
    fz.append_register_events([
        {"event": "freeze", "at": "t1", "root": FROZ, "basis": "accepted", "fingerprint": "a"},
        {"event": "refused", "at": "t2", "root": FROZ, "verb": "node.edit", "target": INNER},
    ])
    assert fz.read_register().entry(FROZ)["contested"] is True
    fz.append_register_events([{"event": "reaffirm", "at": "t3", "root": FROZ, "fingerprint": "b"}])
    entry = fz.read_register().entry(FROZ)
    assert (entry["contested"], entry["frozen_at"], entry["fingerprint"]) == (False, "t3", "b")
    fz.append_register_events([{"event": "thaw", "at": "t4", "root": FROZ, "reason": "continues"}])
    assert fz.read_register().entry(FROZ)["status"] == "thawed"
    fz.append_register_events([{"event": "release", "at": "t5", "program": PROG, "by": "Dan", "reason": "parked"}])
    assert fz.read_register().programs[PROG]["released"] is True
    fz.append_register_events([{"event": "release_revoked", "at": "t6", "program": PROG, "by": "Dan", "reason": "back"}])
    assert fz.read_register().programs[PROG]["released"] is False


def test_lost_register_re_adopts_every_marked_root(tmp_path, _state):
    client = _client(tmp_path)
    fz.append_register_events([{"event": "freeze", "at": "t1", "root": FROZ, "basis": "accepted"}])
    (_state / fz.REGISTER_FILENAME).unlink()
    result = asyncio.run(fz.reconcile_after_refresh(client._cache_view_publisher.capture()))
    assert sorted(result["adopted"]) == sorted([FROZ, NESTED])
    state = fz.read_register()
    for root in (FROZ, NESTED):
        entry = state.entry(root)
        assert entry["status"] == "frozen" and entry["basis"] == "hand_mark" and entry["fingerprint"]
    assert state.entry(FROZ)["program_root"] == PROG


def test_hand_typed_mark_adopted_and_deleted_mark_thawed_after_refresh(tmp_path):
    fz.append_register_events([
        {"event": "freeze", "at": "t1", "root": FROZ, "basis": "accepted"},
        {"event": "freeze", "at": "t1", "root": NESTED, "basis": "accepted"},
    ])
    changed = [dict(row) for row in rows()]
    for row in changed:
        if row["id"] == FROZ:
            row["name"] = "[ap:FRZ1] Result page"          # Dan deleted the mark
        if row["id"] == LIVE_CHILD:
            row["name"] = "live child #frozen"             # Dan typed one
    client = _client(tmp_path, changed)
    result = asyncio.run(fz.reconcile_after_refresh(client._cache_view_publisher.capture()))
    assert result == {"adopted": [LIVE_CHILD], "thawed": [FROZ]}
    state = fz.read_register()
    assert state.entry(LIVE_CHILD)["status"] == "frozen" and state.entry(LIVE_CHILD)["adopted"] is True
    assert state.entry(FROZ)["status"] == "thawed" and state.entry(NESTED)["status"] == "frozen"
    assert asyncio.run(fz.reconcile_after_refresh(client._cache_view_publisher.capture())) == {"adopted": [], "thawed": []}


# ---------------------------------------------------------------------------
# The verbs
# ---------------------------------------------------------------------------


class _TagClient(SimpleNamespace):
    """Records tag writes and the mark authorization they ran under."""

    async def workflowy_add_tag(self, node_id, tag):
        self.calls.append(("add", node_id, tag, (node_id, tag) in fz._MARK_AUTH.get()))
        return {"success": True}

    async def workflowy_remove_tag(self, node_id, tag):
        self.calls.append(("remove", node_id, tag, (node_id, tag) in fz._MARK_AUTH.get()))
        return {"success": True}


def _verb_client(tmp_path):
    client = _TagClient(calls=[])
    return make_boundary_capable(client, nodes=rows())


def _in_boundary(client, coroutine_factory):
    async def run():
        async with cache_operation_boundary(client, "node.freeze"):
            return await coroutine_factory()
    return asyncio.run(run())


def test_freeze_verb_refuses_prog_root_mapped_pinned_and_freezes_the_rest(tmp_path, _state):
    client = _verb_client(tmp_path)
    items = [(h, h, None) for h in (PROG, MAPPED, LIVE, LIVE_CHILD, FROZ)] + [("bad", None, "unresolved")]
    fz.append_register_events([{"event": "freeze", "at": "t0", "root": FROZ, "basis": "accepted"}])
    result = _in_boundary(client, lambda: fz.freeze_nodes(client, items, basis="accepted_final", basis_ref="[ap:Q2VZRW]", by="conductor"))
    reasons = {row["handle"]: row["reason"] for row in result["refused"]}
    assert reasons == {PROG: "refused_tag", MAPPED: "mapped", LIVE: "pinned", "bad": "not_found"}
    assert client.calls == [("add", LIVE_CHILD, "frozen", True)]
    frozen = {row["handle"]: row for row in result["frozen"]}
    assert frozen[FROZ]["already"] is True
    entry = fz.read_register().entry(LIVE_CHILD)
    assert (entry["basis"], entry["by"], entry["basis_ref"], entry["program_root"]) == ("accepted_final", "conductor", "[ap:Q2VZRW]", PROG)
    assert entry["fingerprint"] == fz.subtree_fingerprint(LIVE_CHILD, _nodes(client))[0]


@pytest.mark.parametrize("later_change", ["name", "note", "child_order"])
def test_immediate_rename_then_freeze_registers_intended_content(tmp_path, monkeypatch, _state, later_change):
    """An omitted rename observation must not become the freeze's title basis."""
    import httpx

    from test_coherence_s03_closure_repairs import _make_client, _populate
    from test_concurrent_edit_detected import PassGovernor
    from workflowy_mcp.client.api_client_core import WorkFlowyClientCore
    from workflowy_mcp.models import NodeUpdateRequest

    first, second, grandchild = (uid(label) for label in ("first", "second", "grandchild"))
    old_title, old_note = "[ap:LIV1] Result draft", "Before acceptance."
    final_title, final_note = "[ap:LIV1] Result accepted & ready", "# Result\nAccepted without delay."
    initial = [
        {"id": PROG, "name": "Program #prog-root", "note": "", "parent_id": None, "priority": 0},
        {"id": LIVE, "name": old_title, "note": old_note, "parent_id": PROG, "priority": 0},
        # Storage order deliberately differs from document order.
        {"id": second, "name": "Second child", "note": "Second note", "parent_id": LIVE, "priority": 7.25},
        {"id": first, "name": "First child", "note": "First note", "parent_id": LIVE, "priority": -2.5},
        {"id": grandchild, "name": "Grandchild", "note": "Nested note", "parent_id": first, "priority": 0},
    ]
    wire = dict(initial[1])
    posts, gets = [], []
    omitted = False

    async def handler(request):
        nonlocal omitted
        assert request.url.path == f"/api/v1/nodes/{LIVE}"
        if request.method == "POST":
            payload = json.loads(request.content)
            posts.append(payload)
            wire.update(payload)
            return httpx.Response(200, json={"status": "ok"})
        assert request.method == "GET"
        observed = dict(wire)
        # The rename and note both landed, but its successful read-back omits
        # name. The tag primitive's subsequent live reads observe the full node.
        if len(posts) == 1 and not omitted:
            observed.pop("name")
            omitted = True
        gets.append(observed)
        return httpx.Response(200, json={"node": observed})

    client, _, _ = _make_client(tmp_path, monkeypatch)
    _populate(client, nodes=initial)
    client._write_governor = PassGovernor(client._write_governor, [])
    client._client = httpx.AsyncClient(
        base_url="https://workflowy.com/api/v1", transport=httpx.MockTransport(handler),
    )

    async def no_sleep(_seconds, _operation):
        return None

    monkeypatch.setattr(client, "_sleep_with_operation_cancel", no_sleep)
    items = [(LIVE, LIVE, None)]
    # Independent §4.7 projection: never derive the expected bytes or order
    # from the cache that the tag write happens to leave behind.
    intended = [
        {"id": LIVE, "name": final_title, "note": final_note, "children": [first, second]},
        {"id": first, "name": "First child", "note": "First note", "children": [grandchild]},
        {"id": grandchild, "name": "Grandchild", "note": "Nested note", "children": []},
        {"id": second, "name": "Second child", "note": "Second note", "children": []},
    ]
    expected = hashlib.sha256(json.dumps(
        intended, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")).hexdigest()

    async def verify():
        async with cache_operation_boundary(client, "node.freeze.verify"):
            return (await fz.verify_nodes(items))["results"][0]

    async def scenario():
        try:
            async with cache_operation_boundary(client, "node.edit"):
                updated = await client.update_node(
                    LIVE, NodeUpdateRequest(name=final_title, note=final_note),
                    basis={"name": old_title, "note": old_note},
                )
                assert "name" not in updated.model_fields_set
                assert updated.note == final_note
            stale = client._cache_view_publisher.capture()
            assert stale.nodes_by_id[LIVE]["name"] == old_title
            assert stale.nodes_by_id[LIVE]["note"] == final_note

            async with cache_operation_boundary(client, "node.freeze"):
                result = await fz.freeze_nodes(client, items, basis="accepted", basis_ref=None, by="test")
            assert result["success"] and result["frozen"][0]["registered"]
            # A tag write that restored the old cached title is not success.
            assert wire["name"] == WorkFlowyClientCore.encode_for_workflowy_api(
                final_title + " #frozen", "name", operation="update",
            )
            assert wire["note"] == final_note
            assert len(posts) == 2 and omitted and "name" not in gets[1]
            entry = fz.read_register().entry(LIVE)
            assert (entry["fingerprint"], entry["node_count"]) == (expected, 4)
            assert result["frozen"][0]["fingerprint"] == expected
            assert (await verify())["answer"] == "equal"

            def exempt_changes(working):
                # The COW bridge supplies private outer containers, not mutable
                # published records. Model GUI changes on detached copies.
                working["nodes"] = [dict(row) for row in working["nodes"]]
                for row in working["nodes"]:
                    if row["id"] == LIVE:
                        row.update(name=final_title + " #frozen #reviewed", completed=True,
                                   completedAt=99, modifiedAt=100, createdAt=1)
                    elif row["id"] == first:
                        row.update(name="First child #done", completed=True, modifiedAt=101)

            client.publish_local_cache_view(exempt_changes, reason="test external exempt changes")
            assert (await verify())["answer"] == "equal"
            assert not fz.read_register().entry(LIVE)["contested"]

            def genuine_change(working):
                working["nodes"] = [dict(row) for row in working["nodes"]]
                for row in working["nodes"]:
                    if later_change == "child_order" and row["id"] == second:
                        row["priority"] = -3
                    elif later_change != "child_order" and row["id"] == LIVE:
                        row[later_change] = (
                            "[ap:LIV1] A genuinely different title #frozen"
                            if later_change == "name" else "A genuinely different note."
                        )

            client.publish_local_cache_view(genuine_change, reason="test external content change")
            changed = await verify()
            assert changed["answer"] == "changed" and changed["registered_fingerprint"] == expected
            assert changed["fingerprint"] != expected
            assert fz.read_register().entry(LIVE)["contested"]
            assert _register(_state)[-1]["event"] == "changed_outside"
            # The immutable view carrying the incomplete observation stays intact.
            assert stale.nodes_by_id[LIVE]["name"] == old_title
        finally:
            await client.close()

    asyncio.run(scenario())


def test_freeze_without_an_archive_folder_is_refused_but_unfreeze_still_works(tmp_path):
    fz.set_state_dir_for_tests(None)
    client = _verb_client(tmp_path)
    result = _in_boundary(client, lambda: fz.freeze_nodes(client, [(LIVE_CHILD, LIVE_CHILD, None)], basis="b", basis_ref=None, by=None))
    assert result["refused"][0]["reason"] == "no_archive_folder" and client.calls == []
    result = _in_boundary(client, lambda: fz.unfreeze_nodes(client, [(FROZ, FROZ, None)], reason="continues", by="w"))
    assert client.calls == [("remove", FROZ, "frozen", True)]
    assert result["thawed"][0]["registered"] is False


def test_unfreeze_names_the_root_for_a_node_only_inside_a_frozen_page(tmp_path):
    client = _verb_client(tmp_path)
    result = _in_boundary(client, lambda: fz.unfreeze_nodes(client, [(INNER, INNER, None)], reason="r", by=None))
    assert result["refused"][0]["reason"] == "not_frozen_root"
    assert result["refused"][0]["frozen_roots"] == [FROZ]
    assert client.calls == []


def test_pin_verify_status_activity_release(tmp_path, _state):
    client = _verb_client(tmp_path)
    _in_boundary(client, lambda: fz.pin_nodes(client, [(LIVE_CHILD, LIVE_CHILD, None)], pin=True, reason="r", by=None))
    assert client.calls == [("add", LIVE_CHILD, "pinned", True)]
    fingerprint = fz.subtree_fingerprint(FROZ, _nodes(client))[0]
    fz.append_register_events([
        {"event": "freeze", "at": "t0", "root": FROZ, "basis": "accepted", "fingerprint": fingerprint},
        {"event": "freeze", "at": "t0", "root": NESTED, "basis": "accepted", "fingerprint": "stale"},
    ])
    result = _in_boundary(client, lambda: fz.verify_nodes([(FROZ, FROZ, None), (NESTED, NESTED, None), (LIVE, LIVE, None)]))
    assert [row["answer"] for row in result["results"]] == ["equal", "changed", "unknown"]
    assert fz.read_register().entry(NESTED)["contested"] is True
    status = _in_boundary(client, lambda: asyncio.sleep(0, fz.freeze_status(PROG)))
    assert {row["root"] for row in status["frozen_roots"]} == {FROZ, NESTED}
    assert [pin["node"] for pin in status["pins"]] == [PINNED]
    health = _in_boundary(client, lambda: asyncio.sleep(0, fz.freeze_status(None)))
    assert health["cache"] == {"frozen_roots": 2, "pinned": 1}
    fz.journal_append({"verb": "node.edit", "outcome": "accepted", "target": LIVE, "ancestors": [VAULT, PROG, LIVE]})
    fz.journal_append({"verb": "node.edit", "outcome": "accepted", "target": ELSEWHERE, "ancestors": [VAULT, ELSEWHERE]})
    activity = fz.read_activity(PROG, since=None, limit=10)
    assert activity["count"] == 1 and activity["lines"][0]["target"] == LIVE
    released = _in_boundary(client, lambda: asyncio.sleep(0, fz.release_program(PROG, revoke=False, by="Dan", reason="parked")))
    assert released["release"]["released"] is True
    with pytest.raises(ValueError):
        _in_boundary(client, lambda: asyncio.sleep(0, fz.release_program(LIVE, revoke=False, by="Dan", reason="x")))


# ---------------------------------------------------------------------------
# Registry, envelope, settings (N3)
# ---------------------------------------------------------------------------


FREEZE_VERBS = ("freeze", "unfreeze", "pin", "unpin", "freeze.reaffirm", "freeze.verify",
                "freeze.status", "activity", "freeze.release", "freeze.release_revoked")


def test_every_mutating_verb_declares_frozen_target_and_states_the_doctrine():
    from workflowy_mcp import server

    builders = [getattr(server, name) for name in dir(server) if name.startswith("build_") and name.endswith("_registry")]
    mutating = 0
    for build in builders:
        registry = build()
        for spec in registry.operations():
            if "workflowy_mutation" not in spec.side_effects:
                continue
            mutating += 1
            assert fz.FROZEN_TARGET_CODE in spec.domain_error_codes, spec.canonical_name
            described = registry.describe_full(spec.verb)
            assert "frozen_target" in described["error_codes"]
            assert "unfreeze it with a reason" in described["summary"], spec.canonical_name
    assert mutating >= 25


def test_node_family_carries_the_freeze_verbs_and_delete_names_its_export():
    from workflowy_mcp import server

    registry = server.build_node_registry()
    for verb in FREEZE_VERBS:
        spec = registry.resolve(verb)
        assert spec is not None, verb
        assert "unfreeze it with a reason" in registry.describe_full(verb)["summary"]
    assert registry.resolve("freeze.status").side_effects == ("pure_read",)
    assert "verified_export" in registry.resolve("delete").params_schema["properties"]


def test_exception_mapper_returns_the_frozen_target_envelope():
    from workflowy_mcp import server

    spec = server.build_node_registry().resolve("edit")
    refusal = fz.FrozenTargetError("node.edit: x is inside the frozen page y.", {
        "frozen_root": FROZ, "frozen_at": "t", "basis": "b", "by": "c", "program_root": PROG})
    wrapped = RuntimeError("wrapper")
    wrapped.__cause__ = refusal
    envelope = server._mcp_exception_mapper(spec, wrapped)
    assert envelope["success"] is False and envelope["error"]["code"] == "frozen_target"
    assert envelope["error"]["extra"]["frozen_root"] == FROZ


def test_freeze_settings_are_daemon_config_with_defaults():
    from workflowy_mcp.models.config import FreezeConfiguration

    configuration = FreezeConfiguration.model_validate({"freezeTag": "#Done", "freezeRefuseTags": ["#prog-root", "x"]})
    assert configuration.freeze_tag == "#Done" and configuration.pin_tag == "pinned"
    fz.set_freeze_settings_for_tests(None)
    assert fz.freeze_settings().freeze_tag  # loads config or defaults, never empty
