"""Lightning Rod beacon mutation modes -- SPEC v5 regression locks.

Covers: the ONE mutation normalizer (§10.1), the contracts validator (§3),
the comment resolver ordered contract (§5 step 7), the tool boundary (§4),
and the commit-6 orchestrator: preflight-all-then-JIT-commit with real temp
sources and a controlled client whose Workflowy-mutating methods RAISE
(the ZERO-Workflowy-API lock, invariant 9 / §10.6).
"""

import asyncio
import os
import sys
from types import SimpleNamespace

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from workflowy_mcp import server as srv  # noqa: E402
from workflowy_mcp.client import api_client_nexus as acn  # noqa: E402
from workflowy_mcp.lightning_rod_mutation_spec import LightningRodMutationSpec  # noqa: E402
import beacon_mutation_contract as bmc  # noqa: E402
import nexus_map_codebase as nmc  # noqa: E402

_ROOT = "11111111-1111-1111-1111-111111111111"
_FILE = "22222222-2222-2222-2222-222222222222"
_NODE = "33333333-3333-3333-3333-333333333333"
_ALIAS = "44444444-4444-4444-4444-444444444444"


def _spec_for(
    mode, *, operations=None, symbols=None, tags=None, comment=None, roots=None, favor="uuid"
):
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
    res = asyncio.run(
        srv.lightning_rod(
            mode="ensure_beacons",
            root_uuids=[_ROOT],
            operations=[{"symbol": "foo", "tags": ["a"]}],
            since="definitely-not-a-since",
        )
    )
    assert res["success"] is False
    assert "render-only" in res["error"]
    assert "since" in res["error"]


def test_boundary_mutation_rejects_render_only_args():
    res = asyncio.run(
        srv.lightning_rod(
            mode="remove_beacon_tags",
            root_uuids=[_ROOT],
            operations=[{"symbol": "foo", "tags": ["a"]}],
            sort_by="created",
        )
    )
    assert res["success"] is False
    assert "render-only" in res["error"] and "sort_by" in res["error"]


def test_boundary_mutation_rejects_push_to_modal():
    res = asyncio.run(
        srv.lightning_rod(
            mode="ensure_beacons",
            root_uuids=[_ROOT],
            operations=[{"symbol": "foo", "tags": ["a"]}],
            push_to_modal=True,
        )
    )
    assert res["success"] is False
    assert "pushed to the Markdown modal" in res["error"]


def test_boundary_render_mode_rejects_mutation_args():
    res = asyncio.run(
        srv.lightning_rod(
            mode="render_tags",
            root_uuid=_ROOT,
            tags=["a"],
            operations=[{"symbol": "foo", "tags": ["a"]}],
        )
    )
    assert res["success"] is False
    assert "only valid for the lightning_rod mutation modes" in res["error"]


def test_boundary_mutation_normalization_errors_surface():
    # root_uuid + root_uuids together -> loud mutual-exclusion error
    res = asyncio.run(
        srv.lightning_rod(
            mode="ensure_beacons",
            root_uuid=_ROOT,
            root_uuids=[_ROOT],
            operations=[{"symbol": "foo", "tags": ["a"]}],
        )
    )
    assert res["success"] is False
    assert "one or the other" in res["error"]

    # no roots at all -> loud error
    res = asyncio.run(
        srv.lightning_rod(
            mode="ensure_beacons",
            operations=[{"symbol": "foo", "tags": ["a"]}],
        )
    )
    assert res["success"] is False
    assert "root_uuids" in res["error"]


# ---------------------------------------------------------------------------
# Shared resolver core
# ---------------------------------------------------------------------------


class _FakeSymbolClient:
    async def read_uuid_from_symbol(self, file_path, symbol, symbol_kind):
        if symbol == "foo":
            return {
                "candidates": [
                    {"uuid": "child-a", "name": "Foo", "file_path": "x.py", "ast_qualname": "foo"}
                ]
            }
        if symbol == "amb":
            return {
                "candidates": [
                    {"uuid": "child-a", "name": "Foo"},
                    {"uuid": "child-b", "name": "Bar"},
                ]
            }
        return {"candidates": []}


def test_shared_symbol_resolver_preserves_per_input_records(monkeypatch):
    monkeypatch.setattr(srv, "get_client", lambda: _FakeSymbolClient())
    cache = {
        "root": {"id": "root", "name": "Root", "note": "", "parent_id": None},
        "child-a": {"id": "child-a", "name": "Foo", "note": "", "parent_id": "root"},
        "child-b": {"id": "child-b", "name": "Bar", "note": "", "parent_id": "root"},
    }
    res = asyncio.run(
        srv._resolve_lightning_rod_symbol_items_from_cache(
            cache_by_id=cache,
            symbols=["foo", "amb", "missing"],
            resolved_roots=["root"],
            suppress_tags=[],
            favor="symbol",
        )
    )
    assert res["ok"] is True
    records = res["records"]
    assert [r["item"] for r in records] == ["foo", "amb", "missing"]
    assert records[0]["status"] == "resolved"
    assert records[0]["uuid"] == "child-a"
    assert records[1]["status"] == "ambiguous"
    assert records[2]["status"] == "unresolved"


# ---------------------------------------------------------------------------
# §10.6 ORCHESTRATOR INTEGRATION (real temp source + controlled client)
# ---------------------------------------------------------------------------


class _PipelineClient:
    """Controlled client for the commit-6 pipeline.

    Delegates preflight/plan to the REAL ``_compute_beacon_write_plan`` and
    commit to the REAL language helpers (so the same-file CAS behavior is
    genuinely exercised). Every Workflowy-mutating method RAISES -- the
    mutation path must perform ZERO Workflowy API calls (invariant 9).
    """

    def __init__(
        self, *, nodes, candidates, jit_fail=(), commit_fail=(), force_preflight_actionable=False
    ):
        self.nodes = list(nodes)
        self.cache_by_id = {str(n["id"]): n for n in self.nodes}
        self.candidates = dict(candidates)
        self.jit_fail = set(jit_fail)
        self.commit_fail = set(commit_fail)
        self.force_preflight_actionable = force_preflight_actionable
        self.preflight_calls = []
        self.plan_calls = []
        self.commit_calls = []

    def _get_nodes_export_cache_nodes(self):
        return list(self.nodes)

    async def read_uuid_from_symbol(self, file_path, symbol, symbol_kind):
        uid = self.candidates.get(symbol)
        return {"candidates": ([{"uuid": uid, "name": symbol}] if uid else [])}

    # -- ZERO-Workflowy-API lock (invariant 9) --
    async def workflowy_add_tag(self, *a, **k):
        raise AssertionError("mutation path called workflowy_add_tag")

    async def workflowy_remove_tag(self, *a, **k):
        raise AssertionError("mutation path called workflowy_remove_tag")

    async def update_beacon_from_node(self, *a, **k):
        raise AssertionError("mutation path called update_beacon_from_node")

    async def refresh_file_node_beacons(self, *a, **k):
        raise AssertionError("mutation path called refresh_file_node_beacons")

    async def get_node(self, *a, **k):
        raise AssertionError("mutation path called get_node")

    async def preflight_beacon_write_from_node(self, node_id, operation, mode):
        self.preflight_calls.append(node_id)
        if self.force_preflight_actionable:
            return {"outcome": "actionable", "target_key": None}
        plan = acn._compute_beacon_write_plan(
            self.cache_by_id, node_id, operation, mode, include_fingerprint=False
        )
        if not plan.success:
            return {
                "outcome": "failure",
                "error": plan.error,
                "error_kind": plan.error_kind,
                "target_key": plan.target_key,
            }
        if plan.planned_operation == "noop":
            return {"outcome": "noop", "target_key": plan.target_key}
        return {
            "outcome": "actionable",
            "planned_operation": plan.planned_operation,
            "target_key": plan.target_key,
        }

    async def plan_beacon_write_from_node(self, node_id, operation, mode):
        self.plan_calls.append(node_id)
        if node_id in self.jit_fail:
            return acn.BeaconWritePlan(
                success=False,
                planned_operation=None,
                node_id=node_id,
                target_key=None,
                cached_name="",
                intended_name="",
                write_intent=None,
                occurrence=None,
                file_node_id=None,
                source_path=None,
                language=None,
                beacon_id=None,
                note_comment=None,
                disk_comment=None,
                comment_outcome=None,
                resolved_comment=None,
                intended_slice_labels=(),
                source_sha256=None,
                error="injected JIT failure",
                error_kind="beacon_identity_conflict",
            )
        return acn._compute_beacon_write_plan(
            self.cache_by_id, node_id, operation, mode, include_fingerprint=True
        )

    async def commit_beacon_write_plan(self, *, plan, note):
        self.commit_calls.append(plan.node_id)
        if plan.node_id in self.commit_fail:
            return {
                "success": False,
                "error": "injected commit failure",
                "error_kind": "failed_to_write_file",
                "disk_changed": False,
            }
        ext = os.path.splitext(str(plan.source_path))[1].lower()
        lang = acn._BEACON_LANGUAGE_BY_EXT.get(ext)
        carto = acn._import_cartographer_module()
        helper = getattr(carto, acn._BEACON_LANGUAGE_HELPER_NAME[lang])
        if lang == "markdown":
            res = helper(
                str(plan.source_path),
                plan.intended_name,
                note,
                occurrence=plan.occurrence,
                write_intent=plan.write_intent,
                write_plan=plan,
            )
        else:
            res = helper(
                str(plan.source_path),
                plan.intended_name,
                note,
                write_intent=plan.write_intent,
                write_plan=plan,
            )
        res.setdefault("source_path", str(plan.source_path))
        res.setdefault("file_node_id", plan.file_node_id)
        res.setdefault("language", lang)
        res.setdefault(
            "disk_changed",
            bool(
                res.get("success")
                and res.get("operation") in {"created_beacon", "updated_beacon", "deleted_beacon"}
            ),
        )
        return res


def _pipeline_nodes(source_path, entries):
    """Build a synthetic cache: ROOT -> FILE(source_path) -> child nodes."""
    nodes = [
        {"id": _ROOT, "name": "Root", "note": "", "parent_id": None, "priority": 0},
        {
            "id": _FILE,
            "name": os.path.basename(str(source_path)),
            "note": f"Path: {source_path}",
            "parent_id": _ROOT,
            "priority": 0,
        },
    ]
    for nid, name, note in entries:
        nodes.append({"id": nid, "name": name, "note": note, "parent_id": _FILE, "priority": 100})
    return nodes


def _run(client, spec):
    return asyncio.run(srv._lightning_rod_mutate_beacons(spec=spec))


def test_pipeline_ensure_create_commits_real_disk_write(tmp_path, monkeypatch):
    p = tmp_path / "m.py"
    p.write_text("def foo():\n    return 1\n", encoding="utf-8")
    nodes = _pipeline_nodes(p, [(_NODE, "ƒ foo", "AST_QUALNAME: foo\n---\n")])
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(client, _spec_for("ensure_beacons", operations=[{"symbol": "foo", "tags": ["new"]}]))
    assert res["success"] is True
    assert res["partial_success"] is False
    row = res["results"][0]
    assert row["status"] == "committed"
    assert row["operation"] == "created_beacon"
    assert row["disk_changed"] is True
    assert res["files_changed"] == [str(p)]
    assert "@beacon[" in p.read_text(encoding="utf-8")
    assert res["summary"]["committed"] == 1


def test_pipeline_same_file_multi_item_both_commit_no_false_cas(tmp_path, monkeypatch):
    p = tmp_path / "m.py"
    p.write_text("def foo():\n    return 1\n\n\ndef bar():\n    return 2\n", encoding="utf-8")
    nodes = _pipeline_nodes(
        p,
        [
            (_NODE, "ƒ foo", "AST_QUALNAME: foo\n---\n"),
            (_ALIAS, "ƒ bar", "AST_QUALNAME: bar\n---\n"),
        ],
    )
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE, "bar": _ALIAS})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client,
        _spec_for(
            "ensure_beacons",
            operations=[
                {"symbol": "foo", "tags": ["a"]},
                {"symbol": "bar", "tags": ["b"]},
            ],
        ),
    )
    assert res["success"] is True, res
    assert [r["status"] for r in res["results"]] == ["committed", "committed"]
    content = p.read_text(encoding="utf-8")
    assert "slice_labels=a," in content
    assert "slice_labels=b," in content
    assert res["files_changed"] == [str(p)]  # listed ONCE


def test_pipeline_preflight_failure_aborts_batch_zero_writes(tmp_path, monkeypatch):
    p = tmp_path / "m.py"
    p.write_text("def foo():\n    return 1\n", encoding="utf-8")
    before = p.read_bytes()
    nodes = _pipeline_nodes(
        p,
        [
            (_NODE, "ƒ foo", "AST_QUALNAME: foo\n---\n"),
            (_ALIAS, "ƒ ghost", "AST_QUALNAME: missing_fn\n---\n"),
        ],
    )
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE, "ghost": _ALIAS})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client,
        _spec_for(
            "ensure_beacons",
            operations=[
                {"symbol": "foo", "tags": ["a"]},
                {"symbol": "ghost", "tags": ["b"]},
            ],
        ),
    )
    assert res["success"] is False
    assert res["partial_success"] is False
    assert [r["status"] for r in res["results"]] == [
        "not_run_due_to_batch_preflight_failure",
        "error",
    ]
    assert res["results"][1]["error_kind"] == "no_beacon_anchor_for_node"
    assert p.read_bytes() == before  # ZERO mutations
    assert res["files_changed"] == []
    assert res["summary"]["preflight_failures"] == 1


def test_pipeline_resolution_failure_aborts_with_complete_ledger(tmp_path, monkeypatch):
    p = tmp_path / "m.py"
    p.write_text("def foo():\n    return 1\n", encoding="utf-8")
    before = p.read_bytes()
    nodes = _pipeline_nodes(p, [(_NODE, "ƒ foo", "AST_QUALNAME: foo\n---\n")])
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE})  # "missing" resolves nowhere
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client,
        _spec_for(
            "ensure_beacons",
            operations=[
                {"symbol": "foo", "tags": ["a"]},
                {"symbol": "missing", "tags": ["b"]},
            ],
        ),
    )
    assert res["success"] is False
    assert res["partial_success"] is False
    assert [r["status"] for r in res["results"]] == [
        "not_run_due_to_batch_preflight_failure",
        "unresolved",
    ]
    assert p.read_bytes() == before


def test_pipeline_preflight_noop_never_aborts(tmp_path, monkeypatch):
    p = tmp_path / "m.py"
    p.write_text(
        "# @beacon[\n#   id=b1,\n#   role=foo,\n#   slice_labels=a,\n#   kind=ast,\n# ]\n"
        "def foo():\n    return 1\n\n\ndef bar():\n    return 2\n",
        encoding="utf-8",
    )
    nodes = _pipeline_nodes(
        p,
        [
            (_NODE, "ƒ foo", "AST_QUALNAME: foo\n---\nBEACON (AST)\nid: b1\nkind: ast\n---\n"),
            (_ALIAS, "ƒ bar", "AST_QUALNAME: bar\n---\n"),
        ],
    )
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE, "bar": _ALIAS})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client,
        _spec_for(
            "ensure_beacons",
            operations=[
                {"symbol": "foo", "tags": ["a"]},  # already present -> preflight noop
                {"symbol": "bar", "tags": ["b"]},  # create -> committed
            ],
        ),
    )
    assert res["success"] is True
    assert [r["status"] for r in res["results"]] == ["noop", "committed"]
    assert "slice_labels=b," in p.read_text(encoding="utf-8")


def test_pipeline_jit_failure_marks_row_batch_continues(tmp_path, monkeypatch):
    p = tmp_path / "m.py"
    p.write_text("def foo():\n    return 1\n\n\ndef bar():\n    return 2\n", encoding="utf-8")
    nodes = _pipeline_nodes(
        p,
        [
            (_NODE, "ƒ foo", "AST_QUALNAME: foo\n---\n"),
            (_ALIAS, "ƒ bar", "AST_QUALNAME: bar\n---\n"),
        ],
    )
    client = _PipelineClient(
        nodes=nodes, candidates={"foo": _NODE, "bar": _ALIAS}, jit_fail={_ALIAS}
    )
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client,
        _spec_for(
            "ensure_beacons",
            operations=[
                {"symbol": "foo", "tags": ["a"]},
                {"symbol": "bar", "tags": ["b"]},
            ],
        ),
    )
    assert res["success"] is False
    assert res["partial_success"] is True  # 1 committed + 1 failed, NOT aborted
    assert [r["status"] for r in res["results"]] == ["committed", "error"]
    assert res["results"][1]["disk_changed"] is False
    assert res["results"][1]["error_kind"] == "beacon_identity_conflict"
    content = p.read_text(encoding="utf-8")
    assert "slice_labels=a," in content
    assert "slice_labels=b," not in content
    assert res["summary"]["commit_failures"] == 1


def test_pipeline_jit_noop_row_batch_continues(tmp_path, monkeypatch):
    # preflight forced actionable, but the JIT plan discovers the end-state
    # is already satisfied -> a runtime noop row, and the batch CONTINUES.
    p = tmp_path / "m.py"
    p.write_text(
        "# @beacon[\n#   id=b1,\n#   role=foo,\n#   slice_labels=a,\n#   kind=ast,\n# ]\n"
        "def foo():\n    return 1\n\n\ndef bar():\n    return 2\n",
        encoding="utf-8",
    )
    nodes = _pipeline_nodes(
        p,
        [
            (_NODE, "ƒ foo", "AST_QUALNAME: foo\n---\nBEACON (AST)\nid: b1\nkind: ast\n---\n"),
            (_ALIAS, "ƒ bar", "AST_QUALNAME: bar\n---\n"),
        ],
    )
    client = _PipelineClient(
        nodes=nodes,
        candidates={"foo": _NODE, "bar": _ALIAS},
        force_preflight_actionable=True,
    )
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client,
        _spec_for(
            "ensure_beacons",
            operations=[
                {"symbol": "foo", "tags": ["a"]},
                {"symbol": "bar", "tags": ["b"]},
            ],
        ),
    )
    assert res["success"] is True, res
    assert [r["status"] for r in res["results"]] == ["noop", "committed"]


def test_pipeline_disk_target_collision_aborts_complete_ledger(tmp_path, monkeypatch):
    # Two DISTINCT Workflowy nodes claiming the SAME disk beacon (one
    # actionable, one noop) -> batch preflight failure, complete ledger.
    p = tmp_path / "q.sql"
    p.write_text(
        "-- @beacon[\n--   id=q1,\n--   role=q,\n--   slice_labels=a,\n--   kind=span,\n-- ]\nSELECT 1;\n",
        encoding="utf-8",
    )
    note = "BEACON (SQL SPAN)\nid: q1\nkind: span\n---\n"
    nodes = _pipeline_nodes(
        p,
        [
            (_NODE, "q A", note),
            (_ALIAS, "q B", note),
        ],
    )
    client = _PipelineClient(nodes=nodes, candidates={"qa": _NODE, "qb": _ALIAS})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    before = p.read_bytes()
    res = _run(
        client,
        _spec_for(
            "ensure_beacons",
            operations=[
                {"symbol": "qa", "tags": ["a"]},  # noop (label a already on disk)
                {"symbol": "qb", "tags": ["b"]},  # actionable (would add b)
            ],
        ),
    )
    assert res["success"] is False
    assert res["partial_success"] is False
    assert [r["status"] for r in res["results"]] == ["error", "error"]
    assert all(r["error_kind"] == "disk_target_collision" for r in res["results"])
    assert p.read_bytes() == before  # zero mutations


def test_pipeline_commit_failure_row_reports_disk_unchanged(tmp_path, monkeypatch):
    p = tmp_path / "m.py"
    p.write_text("def foo():\n    return 1\n", encoding="utf-8")
    before = p.read_bytes()
    nodes = _pipeline_nodes(p, [(_NODE, "ƒ foo", "AST_QUALNAME: foo\n---\n")])
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE}, commit_fail={_NODE})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(client, _spec_for("ensure_beacons", operations=[{"symbol": "foo", "tags": ["a"]}]))
    assert res["success"] is False
    assert res["partial_success"] is False
    row = res["results"][0]
    assert row["status"] == "error"
    assert row["disk_changed"] is False
    assert p.read_bytes() == before  # invariant 9: a failed write mutates NOTHING
    assert res["files_changed"] == []
    assert res["summary"]["commit_failures"] == 1


def test_pipeline_root_resolution_failure_complete_ledger(monkeypatch):
    nodes = _pipeline_nodes("x.py", [(_NODE, "ƒ foo", "AST_QUALNAME: foo\n---\n")])
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client,
        _spec_for(
            "ensure_beacons",
            operations=[{"symbol": "foo", "tags": ["a"]}, {"symbol": "bar", "tags": ["b"]}],
            roots=["no-such-root-handle"],
        ),
    )
    assert res["success"] is False
    assert [r["status"] for r in res["results"]] == ["not_run_due_to_batch_preflight_failure"] * 2
    assert res["partial_success"] is False


def test_pipeline_duplicate_resolved_uuid_complete_ledger(monkeypatch):
    nodes = _pipeline_nodes("x.py", [(_NODE, "ƒ foo", "AST_QUALNAME: foo\n---\n")])
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE, "alias": _NODE})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client,
        _spec_for(
            "ensure_beacons",
            operations=[
                {"symbol": "foo", "tags": ["a"]},
                {"symbol": "alias", "tags": ["b"]},
            ],
        ),
    )
    assert res["success"] is False
    assert res["partial_success"] is False
    assert [r["status"] for r in res["results"]] == [
        "duplicate_resolved_uuid",
        "duplicate_resolved_uuid",
    ]
    assert res["summary"]["preflight_failures"] == 2


def test_pipeline_ensure_with_comment_fills_on_create(tmp_path, monkeypatch):
    p = tmp_path / "m.py"
    p.write_text("def foo():\n    return 1\n", encoding="utf-8")
    nodes = _pipeline_nodes(p, [(_NODE, "ƒ foo", "AST_QUALNAME: foo\n---\n")])
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client,
        _spec_for(
            "ensure_beacons",
            operations=[{"symbol": "foo", "tags": ["new"], "comment": "safe comment"}],
        ),
    )
    assert res["success"] is True
    row = res["results"][0]
    assert row["status"] == "committed"
    assert row["comment_outcome"] == "fill"
    content = p.read_text(encoding="utf-8")
    assert "comment=safe comment," in content
    assert client.preflight_calls and client.plan_calls and client.commit_calls


# --- capability matrix (honest, disk-parse driven) ---------------------------


def test_pipeline_ensure_create_sql_unsupported(tmp_path, monkeypatch):
    p = tmp_path / "q.sql"
    p.write_text("SELECT 1;\n", encoding="utf-8")
    nodes = _pipeline_nodes(p, [(_NODE, "q", "plain span note, no beacon")])
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(client, _spec_for("ensure_beacons", operations=[{"symbol": "foo", "tags": ["new"]}]))
    assert res["success"] is False
    row = res["results"][0]
    assert row["status"] == "error"
    assert row["error_kind"] == "operation_not_supported_for_target"


def test_pipeline_ensure_vue_without_ast_anchor_unsupported(tmp_path, monkeypatch):
    p = tmp_path / "c.vue"
    p.write_text("<template><div /></template>\n", encoding="utf-8")
    nodes = _pipeline_nodes(p, [(_NODE, "div", "plain note, no beacon no AST")])
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(client, _spec_for("ensure_beacons", operations=[{"symbol": "foo", "tags": ["new"]}]))
    assert res["success"] is False
    row = res["results"][0]
    assert row["status"] == "error"
    assert row["error_kind"] == "operation_not_supported_for_target"


def test_pipeline_remove_final_label_sql_commits_real_delete(tmp_path, monkeypatch):
    p = tmp_path / "q.sql"
    p.write_text(
        "-- @beacon[\n--   id=q1,\n--   role=q,\n--   slice_labels=old,\n--   kind=span,\n-- ]\n"
        "SELECT 1;\n"
        "-- @beacon-close[\n--   id=q1,\n-- ]\n",
        encoding="utf-8",
    )
    nodes = _pipeline_nodes(p, [(_NODE, "q #old", "BEACON (SQL SPAN)\nid: q1\nkind: span\n---\n")])
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client, _spec_for("remove_beacon_tags", operations=[{"symbol": "foo", "tags": ["old"]}])
    )
    assert res["success"] is True
    row = res["results"][0]
    assert row["status"] == "committed"
    assert row["operation"] == "deleted_beacon"
    content = p.read_text(encoding="utf-8")
    assert "@beacon[" not in content
    assert "@beacon-close[" not in content


def test_pipeline_remove_partial_label_sql_updates(tmp_path, monkeypatch):
    p = tmp_path / "q.sql"
    p.write_text(
        "-- @beacon[\n--   id=q1,\n--   role=q,\n--   slice_labels=old,other,\n--   kind=span,\n-- ]\nSELECT 1;\n",
        encoding="utf-8",
    )
    nodes = _pipeline_nodes(p, [(_NODE, "q #old", "BEACON (SQL SPAN)\nid: q1\nkind: span\n---\n")])
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client, _spec_for("remove_beacon_tags", operations=[{"symbol": "foo", "tags": ["old"]}])
    )
    assert res["success"] is True
    assert res["results"][0]["operation"] == "updated_beacon"
    content = p.read_text(encoding="utf-8")
    assert "slice_labels=other," in content
    assert "slice_labels=old" not in content


def test_pipeline_remove_final_label_python_commits_delete(tmp_path, monkeypatch):
    p = tmp_path / "m.py"
    p.write_text(
        "# @beacon[\n#   id=b1,\n#   role=foo,\n#   slice_labels=old,\n#   kind=ast,\n# ]\ndef foo():\n    return 1\n",
        encoding="utf-8",
    )
    nodes = _pipeline_nodes(
        p, [(_NODE, "ƒ foo #old", "AST_QUALNAME: foo\n---\nBEACON (AST)\nid: b1\nkind: ast\n---\n")]
    )
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client, _spec_for("remove_beacon_tags", operations=[{"symbol": "foo", "tags": ["old"]}])
    )
    assert res["success"] is True
    assert res["results"][0]["operation"] == "deleted_beacon"
    assert "@beacon[" not in p.read_text(encoding="utf-8")


def test_pipeline_remove_no_beacon_is_noop(tmp_path, monkeypatch):
    p = tmp_path / "m.py"
    p.write_text("def foo():\n    return 1\n", encoding="utf-8")
    before = p.read_bytes()
    nodes = _pipeline_nodes(p, [(_NODE, "ƒ foo", "AST_QUALNAME: foo\n---\n")])
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client, _spec_for("remove_beacon_tags", operations=[{"symbol": "foo", "tags": ["old"]}])
    )
    assert res["success"] is True
    assert res["results"][0]["status"] == "noop"
    assert p.read_bytes() == before


def test_pipeline_remove_absent_label_on_existing_beacon_is_noop(tmp_path, monkeypatch):
    p = tmp_path / "m.py"
    p.write_text(
        "# @beacon[\n#   id=b1,\n#   role=foo,\n#   slice_labels=old,\n#   kind=ast,\n# ]\ndef foo():\n    return 1\n",
        encoding="utf-8",
    )
    before = p.read_bytes()
    nodes = _pipeline_nodes(
        p, [(_NODE, "ƒ foo #old", "AST_QUALNAME: foo\n---\nBEACON (AST)\nid: b1\nkind: ast\n---\n")]
    )
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client, _spec_for("remove_beacon_tags", operations=[{"symbol": "foo", "tags": ["missing"]}])
    )
    assert res["success"] is True
    assert res["results"][0]["status"] == "noop"
    assert p.read_bytes() == before


@pytest.mark.skipif(not nmc._HAVE_TREE_SITTER, reason="tree-sitter not available")
def test_pipeline_ensure_vue_script_ast_commits_create(tmp_path, monkeypatch):
    p = tmp_path / "c.vue"
    p.write_text(
        "<script>\nfunction foo() { return 1; }\n</script>\n",
        encoding="utf-8",
    )
    nodes = _pipeline_nodes(p, [(_NODE, "ƒ foo", "AST_QUALNAME: vue:script0:foo\n---\n")])
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(client, _spec_for("ensure_beacons", operations=[{"symbol": "foo", "tags": ["new"]}]))
    assert res["success"] is True
    assert res["results"][0]["operation"] == "created_beacon"
    content = p.read_text(encoding="utf-8")
    assert "// @beacon[" in content
    assert "slice_labels=new," in content


@pytest.mark.skipif(not nmc._HAVE_TREE_SITTER, reason="tree-sitter not available")
def test_pipeline_remove_final_label_vue_commits_delete(tmp_path, monkeypatch):
    p = tmp_path / "c.vue"
    p.write_text(
        "<script>\n"
        "// @beacon[\n//   id=v1,\n//   role=foo,\n//   slice_labels=old,\n//   kind=ast,\n// ]\n"
        "function foo() { return 1; }\n"
        "</script>\n",
        encoding="utf-8",
    )
    nodes = _pipeline_nodes(
        p,
        [
            (
                _NODE,
                "ƒ foo #old",
                "AST_QUALNAME: vue:script0:foo\n---\nBEACON (JS/TS AST)\nid: v1\nkind: ast\n---\n",
            )
        ],
    )
    client = _PipelineClient(nodes=nodes, candidates={"foo": _NODE})
    monkeypatch.setattr(srv, "get_client", lambda: client)
    res = _run(
        client, _spec_for("remove_beacon_tags", operations=[{"symbol": "foo", "tags": ["old"]}])
    )
    assert res["success"] is True
    assert res["results"][0]["operation"] == "deleted_beacon"
    assert "@beacon[" not in p.read_text(encoding="utf-8")
