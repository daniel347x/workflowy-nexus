import asyncio
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from workflowy_mcp import server as srv  # noqa: E402
import nexus_map_codebase as nmc  # noqa: E402


_ROOT = "11111111-1111-1111-1111-111111111111"
_FILE = "22222222-2222-2222-2222-222222222222"
_NODE = "33333333-3333-3333-3333-333333333333"
_ALIAS = "44444444-4444-4444-4444-444444444444"


def test_mutation_operations_primary_shape_derives_symbols_and_tags():
    ops, err = srv._normalize_lightning_rod_mutation_operations(
        mode="ensure_beacons",
        symbols=None,
        tags=None,
        operations=[
            {"symbol": "foo", "tags": ["#alpha", "beta"], "comment": "ok"},
            {"symbol": "bar", "tags": ["gamma"]},
        ],
        comment=None,
    )
    assert err is None
    assert ops == [
        {"symbol": "foo", "tags": ["alpha", "beta"], "comment": "ok"},
        {"symbol": "bar", "tags": ["gamma"], "comment": None},
    ]


def test_mutation_operations_reject_ambiguous_mixed_shapes_and_blank_symbols():
    ops, err = srv._normalize_lightning_rod_mutation_operations(
        mode="ensure_beacons",
        symbols=["foo"],
        tags=["alpha"],
        operations=[{"symbol": "foo", "tags": ["beta"]}],
        comment=None,
    )
    assert ops is None
    assert err and "do not mix" in err

    ops, err = srv._normalize_lightning_rod_mutation_operations(
        mode="ensure_beacons",
        symbols=["foo", ""],
        tags=["alpha"],
        operations=None,
        comment=None,
    )
    assert ops is None
    assert err and "symbols[1]" in err


def test_remove_mode_rejects_comment_and_comment_delimiters_rejected():
    ops, err = srv._normalize_lightning_rod_mutation_operations(
        mode="remove_beacon_tags",
        symbols=None,
        tags=None,
        operations=[{"symbol": "foo", "tags": ["alpha"], "comment": "nope"}],
        comment=None,
    )
    assert ops is None
    assert err and "comment" in err

    assert srv._validate_lightning_rod_beacon_comment("safe one-liner") == "safe one-liner"
    for bad in [
        "line\nbreak", "close */", "open /*", "close -->", "open <!--",
        "x @beacon[ y", "BEACON (AST)",
    ]:
        try:
            srv._validate_lightning_rod_beacon_comment(bad)
        except ValueError:
            pass
        else:  # pragma: no cover
            raise AssertionError(f"unsafe comment accepted: {bad!r}")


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

    async def refresh_file_node_beacons(self, file_node_id):
        self.refresh_calls.append(file_node_id)
        return self.refresh_result


_NO_BEACON_NOTE = "AST_QUALNAME: foo\n---\nbody"
_BEACON_NOTE = "AST_QUALNAME: foo\n---\nBEACON (AST)\nid: bid\nrole: Foo\nslice_labels: old\nkind: ast\n---\nbody"


def test_remove_no_beacon_is_true_noop_before_workflowy_mutation(monkeypatch):
    fake = _FakeMutationClient(node_note=_NO_BEACON_NOTE)
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        mode="remove_beacon_tags",
        symbols=None,
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["old"]}],
        tags=None,
        comment=None,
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
        mode="remove_beacon_tags",
        symbols=None,
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["missing"]}],
        tags=None,
        comment=None,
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
        mode="ensure_beacons",
        symbols=None,
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["a"]}, {"symbol": "alias", "tags": ["b"]}],
        tags=None,
        comment=None,
    ))
    assert res["success"] is False
    assert res["partial_success"] is False
    assert res["duplicate_targets"] == [{"uuid": _NODE, "symbols": ["foo", "alias"]}]
    assert fake.add_calls == []
    assert fake.remove_calls == []
    assert fake.update_calls == []


def test_ensure_comment_uses_private_marker_and_refresh_structured_failure_fails_overall(monkeypatch):
    fake = _FakeMutationClient(node_note=_NO_BEACON_NOTE, refresh_result={"success": False, "error": "refresh failed"})
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        mode="ensure_beacons",
        symbols=None,
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["new"], "comment": "safe comment"}],
        tags=None,
        comment=None,
    ))
    assert res["success"] is False
    assert res["partial_success"] is True
    assert isinstance(res["partial_success"], bool)
    assert fake.update_calls
    assert "LIGHTNING_ROD_BEACON_COMMENT: safe comment" in fake.update_calls[0][2]
    assert "\ncomment: safe comment" not in fake.update_calls[0][2]
    assert res["refresh_results"][0]["success"] is False


def test_case2_comment_marker_does_not_scavenge_ordinary_note_comment_lines():
    assert nmc._extract_lightning_rod_beacon_comment_marker("body\ncomment: ordinary prose") is None
    assert nmc._extract_lightning_rod_beacon_comment_marker("body\nLIGHTNING_ROD_BEACON_COMMENT: explicit") == "explicit"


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
        mode="ensure_beacons",
        symbols=None,
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["new"]}],
        tags=None,
        comment=None,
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
        mode="ensure_beacons",
        symbols=None,
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["new"]}],
        tags=None,
        comment=None,
    ))
    assert res["success"] is True
    assert fake.add_calls
    assert fake.update_calls


def test_interim_guard_remove_final_label_sql_rejected_before_mutation(monkeypatch):
    fake = _FakeMutationClient(node_note=_BEACON_NOTE, file_path="q.sql")
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        mode="remove_beacon_tags",
        symbols=None,
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["old"]}],
        tags=None,
        comment=None,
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
        mode="remove_beacon_tags",
        symbols=None,
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["old"]}],
        tags=None,
        comment=None,
    ))
    assert res["success"] is True
    assert fake.remove_calls
    assert fake.update_calls


def test_interim_guard_remove_final_label_vue_rejected_before_mutation(monkeypatch):
    fake = _FakeMutationClient(node_note=_BEACON_NOTE, file_path="x.vue")
    monkeypatch.setattr(srv, "get_client", lambda: fake)
    res = asyncio.run(srv._lightning_rod_mutate_beacons(
        mode="remove_beacon_tags",
        symbols=None,
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["old"]}],
        tags=None,
        comment=None,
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
        mode="ensure_beacons",
        symbols=None,
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["new"]}],
        tags=None,
        comment=None,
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
        mode="ensure_beacons",
        symbols=None,
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["new"]}],
        tags=None,
        comment=None,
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
        mode="remove_beacon_tags",
        symbols=None,
        root_uuids=[_ROOT],
        operations=[{"symbol": "foo", "tags": ["old"]}],
        tags=None,
        comment=None,
    ))
    assert res["success"] is True
    assert fake.remove_calls
    assert fake.update_calls
