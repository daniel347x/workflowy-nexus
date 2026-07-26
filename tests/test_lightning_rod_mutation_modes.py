"""Lightning Rod beacon mutation modes -- SPEC v5 regression locks.

Covers: the ONE mutation normalizer (§10.1), the contracts validator (§3),
the comment resolver ordered contract (§5 step 7), the tool boundary
(§4), the commit-1 interim capability guard, and the legacy orchestrator
behaviors that survive until the commit-6 rewrite.
"""

import asyncio
import os
import sys
from types import SimpleNamespace

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from workflowy_mcp import server as srv  # noqa: E402
from workflowy_mcp.lightning_rod_mutation_spec import LightningRodMutationSpec  # noqa: E402
import beacon_mutation_contract as bmc  # noqa: E402
import nexus_map_codebase as nmc  # noqa: E402

_ROOT = "11111111-1111-1111-1111-111111111111"
_FILE = "22222222-2222-2222-2222-222222222222"
_NODE = "33333333-3333-3333-3333-333333333333"
_ALIAS = "44444444-4444-4444-4444-444444444444"


def _spec_for(mode, *, operations=None, symbols=None, tags=None, comment=None, roots=None, favor="uuid"):
    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode=mode,
        symbols=symbols,
        tags=tags,
        operations=operations,
        comment=comment,
        root_uuids=(roots if roots is not None else [_ROOT]),
        root_uuid=None,
        favor=favor,
    )
    assert err is None, err
    assert spec is not None
    return spec


# ---------------------------------------------------------------------------
# §10.1 SPEC NORMALIZATION
# ---------------------------------------------------------------------------


def test_mutation_operations_primary_shape_derives_symbols_and_tags():
    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode="ensure_beacons",
        symbols=None,
        tags=None,
        operations=[
            {"symbol": "foo", "tags": ["#alpha", "beta"], "comment": "ok"},
            {"symbol": "bar", "tags": ["gamma"]},
        ],
        comment=None,
        root_uuids=["root"],
        root_uuid=None,
        favor="uuid",
    )
    assert err is None
    assert spec is not None
    assert [op.handle for op in spec.operations] == ["foo", "bar"]
    assert [list(op.tags) for op in spec.operations] == [["alpha", "beta"], ["gamma"]]
    assert spec.operations[0].comment.mode == "fill_if_empty"
    assert spec.operations[0].comment.value == "ok"
    assert spec.operations[1].comment.mode == "preserve"


def test_mutation_granular_shorthand_equivalence():
    granular, err1 = LightningRodMutationSpec.normalize_from_tool_args(
        mode="ensure_beacons",
        symbols=None,
        tags=None,
        operations=[{"symbol": "foo", "tags": ["a"], "comment": "c"}],
        comment=None,
        root_uuids=["root"],
        root_uuid=None,
        favor="uuid",
    )
    shorthand, err2 = LightningRodMutationSpec.normalize_from_tool_args(
        mode="ensure_beacons",
        symbols=["foo"],
        tags=["a"],
        operations=None,
        comment="c",
        root_uuids=["root"],
        root_uuid=None,
        favor="uuid",
    )
    assert err1 is None and err2 is None
    assert granular == shorthand


def test_mutation_operations_reject_ambiguous_mixed_shapes_and_blank_symbols():
    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode="ensure_beacons",
        symbols=["foo"],
        tags=["alpha"],
        operations=[{"symbol": "foo", "tags": ["beta"]}],
        comment=None,
        root_uuids=["root"],
        root_uuid=None,
        favor="uuid",
    )
    assert spec is None
    assert err and "do not mix" in err

    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode="ensure_beacons",
        symbols=["foo", ""],
        tags=["alpha"],
        operations=None,
        comment=None,
        root_uuids=["root"],
        root_uuid=None,
        favor="uuid",
    )
    assert spec is None
    assert err and "symbols[1]" in err


def test_mutation_normalization_unknown_fields_empty_tags_duplicates():
    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode="ensure_beacons",
        symbols=None,
        tags=None,
        operations=[{"symbol": "foo", "tags": ["a"], "bogus": 1}],
        comment=None,
        root_uuids=["root"],
        root_uuid=None,
        favor="uuid",
    )
    assert spec is None
    assert err and "unknown field" in err

    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode="ensure_beacons",
        symbols=None,
        tags=None,
        operations=[{"symbol": "foo", "tags": []}],
        comment=None,
        root_uuids=["root"],
        root_uuid=None,
        favor="uuid",
    )
    assert spec is None
    assert err and "non-empty" in err

    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode="ensure_beacons",
        symbols=None,
        tags=None,
        operations=[{"symbol": "foo", "tags": ["a"]}, {"symbol": "foo", "tags": ["b"]}],
        comment=None,
        root_uuids=["root"],
        root_uuid=None,
        favor="uuid",
    )
    assert spec is None
    assert err and "duplicate" in err

    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode="ensure_beacons",
        symbols=["foo", "foo"],
        tags=["a"],
        operations=None,
        comment=None,
        root_uuids=["root"],
        root_uuid=None,
        favor="uuid",
    )
    assert spec is None
    assert err and "duplicate" in err


def test_mutation_normalization_roots_favor_and_comment_rules():
    # root coercion: bare string -> 1-tuple
    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode="ensure_beacons",
        symbols=["foo"],
        tags=["a"],
        operations=None,
        comment=None,
        root_uuids="root-1",
        root_uuid=None,
        favor="uuid",
    )
    assert err is None
    assert spec.root_handles == ("root-1",)

    # root_uuid alone works
    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode="ensure_beacons",
        symbols=["foo"],
        tags=["a"],
        operations=None,
        comment=None,
        root_uuids=None,
        root_uuid="root-1",
        favor="uuid",
    )
    assert err is None
    assert spec.root_handles == ("root-1",)

    # root_uuid + root_uuids together -> loud mutual-exclusion error
    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode="ensure_beacons",
        symbols=["foo"],
        tags=["a"],
        operations=None,
        comment=None,
        root_uuids=["root-1"],
        root_uuid="root-2",
        favor="uuid",
    )
    assert spec is None
    assert err and "one or the other" in err

    # no roots at all -> loud error
    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode="ensure_beacons",
        symbols=["foo"],
        tags=["a"],
        operations=None,
        comment=None,
        root_uuids=None,
        root_uuid=None,
        favor="uuid",
    )
    assert spec is None
    assert err and "root_uuids" in err

    # favor validation
    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode="ensure_beacons",
        symbols=["foo"],
        tags=["a"],
        operations=None,
        comment=None,
        root_uuids=["root"],
        root_uuid=None,
        favor="bogus",
    )
    assert spec is None
    assert err and "favor" in err

    # comment in remove mode rejected (granular and top-level)
    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode="remove_beacon_tags",
        symbols=None,
        tags=None,
        operations=[{"symbol": "foo", "tags": ["a"], "comment": "nope"}],
        comment=None,
        root_uuids=["root"],
        root_uuid=None,
        favor="uuid",
    )
    assert spec is None
    assert err and "comment" in err

    spec, err = LightningRodMutationSpec.normalize_from_tool_args(
        mode="remove_beacon_tags",
        symbols=["foo"],
        tags=["a"],
        operations=None,
        comment="nope",
        root_uuids=["root"],
        root_uuid=None,
        favor="uuid",
    )
    assert spec is None
    assert err and "comment" in err


def test_mutation_spec_to_dict_is_json_serializable():
    import json

    spec = _spec_for(
        "ensure_beacons",
        operations=[{"symbol": "foo", "tags": ["a", "b"], "comment": "c"}],
    )
    blob = spec.to_dict()
    assert blob["mode"] == "ensure_beacons"
    assert blob["root_handles"] == [_ROOT]
    assert blob["operations"][0]["tags"] == ["a", "b"]
    assert blob["operations"][0]["comment"] == {"mode": "fill_if_empty", "value": "c"}
    json.dumps(blob)  # must not raise


# ---------------------------------------------------------------------------
# §3 COMMENT VALIDATION (the ONE validator)
# ---------------------------------------------------------------------------


def test_validate_beacon_comment_text_accepts_safe_and_delimiter_chars():
    assert bmc.validate_beacon_comment_text("safe one-liner") == "safe one-liner"
    assert bmc.validate_beacon_comment_text(None) is None
    assert bmc.validate_beacon_comment_text("   ") is None
    # commas / '=' / ']' are SAFE and never rejected (Dan's ruling, §3) --
    # internal AND trailing.
    assert bmc.validate_beacon_comment_text("a, b = c ]") == "a, b = c ]"
    assert bmc.validate_beacon_comment_text("trailing,") == "trailing,"
    assert bmc.validate_beacon_comment_text("trailing],") == "trailing],"


def test_validate_beacon_comment_text_rejects_delimiters_and_controls():
    for bad in [
        "line\nbreak",
        "carriage\rreturn",
        "nul\x00char",
        "close */",
        "open /*",
        "close -->",
        "open <!--",
        "x @beacon[ y",
        "BEACON (AST)",
        "bell\x07",
        "c1\x85control",
        "del\x7f",
        "line\u2028sep",
        "para\u2029sep",
    ]:
        try:
            bmc.validate_beacon_comment_text(bad)
        except ValueError:
            pass
        else:  # pragma: no cover
            raise AssertionError(f"unsafe comment accepted: {bad!r}")


def test_validate_beacon_comment_text_rejects_transport_entities_fixpoint_b():
    for bad in ["&lt;", "&gt;", "&amp;", "&quot;", "&#34;", "&#x22;", "&#X22;", "&#65;", "&#x41;"]:
        try:
            bmc.validate_beacon_comment_text(f"a {bad} b")
        except ValueError:
            pass
        else:  # pragma: no cover
            raise AssertionError(f"transport entity accepted: {bad!r}")


def test_validate_beacon_comment_text_strips_leading_decoration_fixpoint_a():
    assert bmc.validate_beacon_comment_text("🔱 🔱 my comment") == "my comment"
    assert bmc.validate_beacon_comment_text("⚡ noted") == "noted"
    assert bmc.validate_beacon_comment_text("🔱") is None


# ---------------------------------------------------------------------------
# §5 step 7 COMMENT RESOLUTION (the ONE resolver)
# ---------------------------------------------------------------------------


def _resolve(mode, value, note, disk, exists=True):
    intent = (
        bmc.BeaconCommentIntent.preserve()
        if mode == "preserve"
        else bmc.BeaconCommentIntent.fill_if_empty(value)
    )
    return bmc.resolve_beacon_comment(
        intent=intent,
        note_comment=note,
        disk_comment=disk,
        beacon_exists_on_disk=exists,
    )


def test_resolve_preserve_keeps_disk_then_note_and_never_conflicts():
    r = _resolve("preserve", None, note="n", disk="d")
    assert r.outcome == "preserve" and r.resolved == "d"
    r = _resolve("preserve", None, note="n", disk="")
    assert r.outcome == "preserve" and r.resolved == "n"
    r = _resolve("preserve", None, note="", disk="")
    assert r.outcome == "preserve" and r.resolved is None
    # divergent note/disk preserved WITHOUT error, disk value wins
    r = _resolve("preserve", None, note="n1", disk="d1")
    assert r.outcome == "preserve" and r.resolved == "d1"


def test_resolve_fill_idempotent_and_conflicts():
    # fill on missing/empty disk
    r = _resolve("fill", "req", note="", disk="")
    assert r.outcome == "fill" and r.resolved == "req"
    # note == requested + disk EMPTY -> FILL (materialize to disk; rerun noops)
    r = _resolve("fill", "req", note="req", disk="")
    assert r.outcome == "fill" and r.resolved == "req"
    # idempotent on equal (disk == requested, note either state)
    r = _resolve("fill", "req", note="", disk="req")
    assert r.outcome == "idempotent" and r.resolved == "req"
    r = _resolve("fill", "req", note="req", disk="req")
    assert r.outcome == "idempotent"
    # conflict_existing: disk differs (never overwritten)
    r = _resolve("fill", "req", note="", disk="other")
    assert r.outcome == "conflict_existing" and r.existing_comment == "other"
    # conflict_existing: both sources agree on a DIFFERENT comment
    r = _resolve("fill", "req", note="other", disk="other")
    assert r.outcome == "conflict_existing" and r.existing_comment == "other"
    # conflict_existing: disk empty but the note disagrees
    r = _resolve("fill", "req", note="other", disk="")
    assert r.outcome == "conflict_existing" and r.existing_comment == "other"
    # conflict_divergent: note and disk disagree with each other
    r = _resolve("fill", "req", note="n1", disk="d1")
    assert r.outcome == "conflict_divergent"


def test_resolve_compares_in_parser_normalized_form():
    # NORMALIZATION LOCK (Finding A): a trailing-comma request vs a stripped
    # disk parse converges (idempotent), never a false conflict.
    r = _resolve("fill", "req,", note="", disk="req")
    assert r.outcome == "idempotent"
    # a comma-carrying cached note vs a stripped disk parse does NOT produce
    # conflict_divergent.
    r = _resolve("fill", "req", note="req,", disk="req")
    assert r.outcome == "idempotent"
    r = _resolve("fill", "req", note="req]", disk="req")
    assert r.outcome == "idempotent"


# ---------------------------------------------------------------------------
# §4 TOOL BOUNDARY
# ---------------------------------------------------------------------------


def test_boundary_mutation_never_parses_since_codec():
    # An invalid `since` string would fail the render codec; the mutation
    # boundary must reject it as a render-only ARG instead (codec never runs).
    res = asyncio.run(srv.lightning_rod(
        mode="ensure_beacons",
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["a"]}],
        since="definitely-not-a-since",
    ))
    assert res["success"] is False
    assert "render-only" in res["error"]
    assert "since" in res["error"]


def test_boundary_mutation_rejects_render_only_args():
    res = asyncio.run(srv.lightning_rod(
        mode="remove_beacon_tags",
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["a"]}],
        sort_by="created",
    ))
    assert res["success"] is False
    assert "render-only" in res["error"] and "sort_by" in res["error"]


def test_boundary_mutation_rejects_push_to_modal():
    res = asyncio.run(srv.lightning_rod(
        mode="ensure_beacons",
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["a"]}],
        push_to_modal=True,
    ))
    assert res["success"] is False
    assert "pushed to the Markdown modal" in res["error"]


def test_boundary_render_mode_rejects_mutation_args():
    res = asyncio.run(srv.lightning_rod(
        mode="render_tags",
        root_uuid=_ROOT,
        tags=["a"],
        operations=[{"symbol": "foo", "tags": ["a"]}],
    ))
    assert res["success"] is False
    assert "only valid for lightning_rod modes" in res["error"]


def test_boundary_mutation_normalization_errors_surface():
    # root_uuid + root_uuids together -> loud mutual-exclusion error
    res = asyncio.run(srv.lightning_rod(
        mode="ensure_beacons",
        root_uuid=_ROOT,
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["a"]}],
    ))
    assert res["success"] is False
    assert "one or the other" in res["error"]

    # no roots at all -> loud error
    res = asyncio.run(srv.lightning_rod(
        mode="ensure_beacons",
        operations=[{"symbol": "foo", "tags": ["a"]}],
    ))
    assert res["success"] is False
    assert "root_uuids" in res["error"]


# ---------------------------------------------------------------------------
# Shared resolver core + legacy orchestrator (pre-commit-6 architecture)
# ---------------------------------------------------------------------------


class _FakeSymbolClient:
    async def read_uuid_from_symbol(self, file_path, symbol, symbol_kind):
        if symbol == "foo":
            return {"candidates": [{"uuid": "child-a", "name": "Foo", "file_path": "x.py", "ast_qualname": "foo"}]}
        if symbol == "amb":
            return {"candidates": [{"uuid": "child-a", "name": "Foo"}, {"uuid": "child-b", "name": "Bar"}]}
        return {"candidates": []}


def test_shared_symbol_resolver_preserves_per_input_records(monkeypatch):
    monkeypatch.setattr(srv, "get_client", lambda: _FakeSymbolClient())
    cache = {
        "root": {"id": "root", "name": "Root", "note": "", "parent_id": None},
        "child-a": {"id": "child-a", "name": "Foo", "note": "", "parent_id": "root"},
        "child-b": {"id": "child-b", "name": "Bar", "note": "", "parent_id": "root"},
    }
    res = asyncio.run(srv._resolve_lightning_rod_symbol_items_from_cache(
        cache_by_id=cache,
        symbols=["foo", "amb", "missing"],
        resolved_roots=["root"],
        suppress_tags=[],
        favor="symbol",
    ))
    assert res["ok"] is True
    records = res["records"]
    assert [r["item"] for r in records] == ["foo", "amb", "missing"]
    assert records[0]["status"] == "resolved"
    assert records[0]["uuid"] == "child-a"
    assert records[1]["status"] == "ambiguous"
    assert records[2]["status"] == "unresolved"


class _FakeMutationClient:
    def __init__(self, *, node_note, remove_no_op=False, refresh_result=None, candidates=None, file_path="x.py"):
        self.nodes = [
            {"id": _ROOT, "name": "Root", "note": "", "parent_id": None},
            {"id": _FILE, "name": file_path, "note": f"Path: {file_path}", "parent_id": _ROOT},
            {"id": _NODE, "name": "Foo #old", "note": node_note, "parent_id": _FILE},
        ]
        self.remove_no_op = remove_no_op
        self.refresh_result = refresh_result if refresh_result is not None else {"success": True}
        self.candidates = candidates or {"foo": _NODE}
        self.add_calls = []
        self.remove_calls = []
        self.update_calls = []
        self.plan_calls = []
        self.commit_calls = []
        self.refresh_calls = []

    def _get_nodes_export_cache_nodes(self):
        return list(self.nodes)

    async def read_uuid_from_symbol(self, file_path, symbol, symbol_kind):
        uid = self.candidates.get(symbol)
        return {"candidates": ([{"uuid": uid, "name": symbol}] if uid else [])}

    async def workflowy_add_tag(self, node_id, tag):
        self.add_calls.append((node_id, tag))
        return {"success": True, "node_id": node_id, "old_name": "Foo #old", "new_name": "Foo #old #new", "no_op": False}

    async def workflowy_remove_tag(self, node_id, tag):
        self.remove_calls.append((node_id, tag))
        return {
            "success": True,
            "node_id": node_id,
            "old_name": "Foo #old",
            "new_name": ("Foo #old" if self.remove_no_op else "Foo"),
            "no_op": self.remove_no_op,
        }

    async def update_beacon_from_node(self, node_id, name, note, skip_auto_refresh=False):
        self.update_calls.append((node_id, name, note, skip_auto_refresh))
        return {"success": True, "operation": "updated_beacon", "beacon_id": "bid", "source_path": "x.py"}

    async def plan_beacon_write_from_node(self, node_id, operation, mode):
        self.plan_calls.append((node_id, mode))
        return SimpleNamespace(
            success=True,
            planned_operation="create",
            error=None,
            error_kind=None,
        )

    async def commit_beacon_write_plan(self, *, plan, note, skip_auto_refresh):
        self.commit_calls.append((plan, skip_auto_refresh))
        return {
            "success": True,
            "operation": "created_beacon",
            "beacon_id": "auto-beacon@foo-ab12",
            "source_path": "x.py",
            "file_node_id": _FILE,
            "language": "python",
            "disk_changed": True,
        }

    async def refresh_file_node_beacons(self, file_node_id):
        self.refresh_calls.append(file_node_id)
        return self.refresh_result


_NO_BEACON_NOTE = "AST_QUALNAME: foo\n---\nbody"
_BEACON_NOTE = "AST_QUALNAME: foo\n---\nBEACON (AST)\nid: bid\nrole: Foo\nslice_labels: old\nkind: ast\n---\nbody"


def test_remove_no_beacon_is_true_noop_before_workflowy_mutation(monkeypatch):
    fake = _FakeMutationClient(node_note=_NO_BEACON_NOTE)
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        spec=_spec_for("remove_beacon_tags", operations=[{"symbol": "foo", "tags": ["old"]}]),
    ))
    assert res["success"] is True
    assert res["results"][0]["status"] == "noop"
    assert res["results"][0]["reason"] == "no_beacon_metadata_in_note"
    assert fake.remove_calls == []
    assert fake.update_calls == []
    assert fake.refresh_calls == []


def test_remove_absent_tag_is_true_noop_after_tag_noop(monkeypatch):
    fake = _FakeMutationClient(node_note=_BEACON_NOTE, remove_no_op=True)
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        spec=_spec_for("remove_beacon_tags", operations=[{"symbol": "foo", "tags": ["missing"]}]),
    ))
    assert res["success"] is True
    assert res["results"][0]["status"] == "noop"
    assert res["results"][0]["reason"] == "requested_tags_absent"
    assert fake.remove_calls
    assert fake.update_calls == []
    assert fake.refresh_calls == []


def test_duplicate_resolved_uuid_rejected_before_any_mutation(monkeypatch):
    fake = _FakeMutationClient(node_note=_BEACON_NOTE, candidates={"foo": _NODE, "alias": _NODE})
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        spec=_spec_for(
            "ensure_beacons",
            operations=[{"symbol": "foo", "tags": ["a"]}, {"symbol": "alias", "tags": ["b"]}],
        ),
    ))
    assert res["success"] is False
    assert res["partial_success"] is False
    assert res["duplicate_targets"] == [{"uuid": _NODE, "symbols": ["foo", "alias"]}]
    assert fake.add_calls == []
    assert fake.remove_calls == []
    assert fake.update_calls == []


def test_ensure_with_comment_routes_through_plan_commit_seam(monkeypatch):
    fake = _FakeMutationClient(node_note=_NO_BEACON_NOTE)
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        spec=_spec_for(
            "ensure_beacons",
            operations=[{"symbol": "foo", "tags": ["new"], "comment": "safe comment"}],
        ),
    ))
    assert res["success"] is True
    row = res["results"][0]
    assert row["operation"] == "created_beacon"
    assert row["comment"] == "safe comment"
    assert fake.plan_calls
    assert fake.commit_calls
    # the seam path never mutates Workflowy and never uses the legacy disk path
    assert fake.add_calls == []
    assert fake.update_calls == []


def test_refresh_structured_failure_fails_overall(monkeypatch):
    fake = _FakeMutationClient(node_note=_NO_BEACON_NOTE, refresh_result={"success": False, "error": "refresh failed"})
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        spec=_spec_for("ensure_beacons", operations=[{"symbol": "foo", "tags": ["new"]}]),
    ))
    assert res["success"] is False
    assert res["partial_success"] is True
    assert isinstance(res["partial_success"], bool)
    assert fake.update_calls
    assert res["refresh_results"][0]["success"] is False


# ---------------------------------------------------------------------------
# SPEC v5 §11 commit 1 -- INTERIM capability guard regression locks
# ---------------------------------------------------------------------------

_BEACON_NOTE_TWO_LABELS = (
    "AST_QUALNAME: foo\n---\nBEACON (AST)\nid: bid\nrole: Foo\n"
    "slice_labels: old,other\nkind: ast\n---\nbody"
)
_NO_IDENTIFIER_NOTE = "just a body; no AST_QUALNAME, no BEACON block"


def test_interim_guard_ensure_create_unsupported_sql_rejected_before_mutation(monkeypatch):
    fake = _FakeMutationClient(node_note=_NO_BEACON_NOTE, file_path="q.sql")
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        spec=_spec_for("ensure_beacons", operations=[{"symbol": "foo", "tags": ["new"]}]),
    ))
    assert res["success"] is False
    row = res["results"][0]
    assert row["status"] == "error"
    assert row["error_kind"] == "operation_not_supported_for_target"
    assert row["mutated"] is False
    assert fake.add_calls == []
    assert fake.update_calls == []
    assert fake.refresh_calls == []


def test_interim_guard_ensure_update_sql_with_beacon_allowed(monkeypatch):
    fake = _FakeMutationClient(node_note=_BEACON_NOTE, file_path="q.sql")
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        spec=_spec_for("ensure_beacons", operations=[{"symbol": "foo", "tags": ["new"]}]),
    ))
    assert res["success"] is True
    assert fake.add_calls
    assert fake.update_calls


def test_interim_guard_remove_final_label_sql_rejected_before_mutation(monkeypatch):
    fake = _FakeMutationClient(node_note=_BEACON_NOTE, file_path="q.sql")
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        spec=_spec_for("remove_beacon_tags", operations=[{"symbol": "foo", "tags": ["old"]}]),
    ))
    assert res["success"] is False
    row = res["results"][0]
    assert row["status"] == "error"
    assert row["error_kind"] == "operation_not_supported_for_target"
    assert fake.remove_calls == []
    assert fake.update_calls == []
    assert fake.refresh_calls == []


def test_interim_guard_remove_partial_label_sql_allowed(monkeypatch):
    fake = _FakeMutationClient(node_note=_BEACON_NOTE_TWO_LABELS, file_path="q.sql")
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        spec=_spec_for("remove_beacon_tags", operations=[{"symbol": "foo", "tags": ["old"]}]),
    ))
    assert res["success"] is True
    assert fake.remove_calls
    assert fake.update_calls


def test_interim_guard_remove_final_label_vue_rejected_before_mutation(monkeypatch):
    fake = _FakeMutationClient(node_note=_BEACON_NOTE, file_path="x.vue")
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        spec=_spec_for("remove_beacon_tags", operations=[{"symbol": "foo", "tags": ["old"]}]),
    ))
    assert res["success"] is False
    row = res["results"][0]
    assert row["status"] == "error"
    assert row["error_kind"] == "operation_not_supported_for_target"
    assert fake.remove_calls == []
    assert fake.update_calls == []


def test_interim_guard_ensure_vue_without_ast_anchor_rejected(monkeypatch):
    fake = _FakeMutationClient(node_note=_NO_IDENTIFIER_NOTE, file_path="x.vue")
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        spec=_spec_for("ensure_beacons", operations=[{"symbol": "foo", "tags": ["new"]}]),
    ))
    assert res["success"] is False
    row = res["results"][0]
    assert row["status"] == "error"
    assert row["error_kind"] == "operation_not_supported_for_target"
    assert fake.add_calls == []
    assert fake.update_calls == []


def test_interim_guard_ensure_vue_script_ast_allowed(monkeypatch):
    fake = _FakeMutationClient(
        node_note="AST_QUALNAME: vue:script0:foo\n---\nbody",
        file_path="x.vue",
    )
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        spec=_spec_for("ensure_beacons", operations=[{"symbol": "foo", "tags": ["new"]}]),
    ))
    assert res["success"] is True
    assert fake.add_calls
    assert fake.update_calls


def test_interim_guard_remove_final_label_python_allowed(monkeypatch):
    # py/js/md writers already support tag-vanish delete, so a final-label
    # removal must NOT be rejected by the interim guard.
    fake = _FakeMutationClient(node_note=_BEACON_NOTE, file_path="x.py")
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        spec=_spec_for("remove_beacon_tags", operations=[{"symbol": "foo", "tags": ["old"]}]),
    ))
    assert res["success"] is True
    assert fake.remove_calls
    assert fake.update_calls
