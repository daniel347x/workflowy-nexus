import asyncio
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from workflowy_mcp import server as srv  # noqa: E402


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


def test_mutation_operations_reject_ambiguous_mixed_shapes():
    ops, err = srv._normalize_lightning_rod_mutation_operations(
        mode="ensure_beacons",
        symbols=["foo"],
        tags=["alpha"],
        operations=[{"symbol": "foo", "tags": ["beta"]}],
        comment=None,
    )
    assert ops is None
    assert err and "do not mix" in err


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
    for bad in ["line\nbreak", "close */", "close -->", "x @beacon[ y", "BEACON (AST)"]:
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
