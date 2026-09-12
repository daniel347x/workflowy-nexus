"""Node-as-a-file read/search through real registry, resolver and coherence hooks.

Only transport is faked. Published views are deep-frozen by conftest; the
real runtime-directory fence stays enabled. No real vault/API is touched.
"""
from __future__ import annotations

import asyncio
import copy
import html
from unittest.mock import AsyncMock

import pytest
from coherence_harness import make_boundary_capable, s04_boundary_status
from workflowy_mcp import server
from workflowy_mcp.coherence import COHERENCE_READ_ADVISORY_LINE
from workflowy_mcp.coherence.admission import mutation_admission_class
from workflowy_mcp.coherence.errors import CacheViewError
from workflowy_mcp.coherence.operation_cache import current_operation_cache
from workflowy_mcp.mcp_api_registry import dispatch_operation, validate_params
from workflowy_mcp.models.node import WorkFlowyNode
from workflowy_mcp.note_lines import split_note_lines

ROOT = "7b97b6a9-467c-43eb-9bab-90f736cedfe6"
A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
C = "33333333-3333-4333-8333-333333333333"
OUT = "44444444-4444-4444-8444-444444444444"
NAME = "[ap:LINES01] Specification 📊 #tag"


def client_for(monkeypatch, note="one\ntwo\nthree\n", *, nodes=None, status=None):
    if nodes is None:
        nodes = [{"id": ROOT, "name": NAME, "note": "STALE CACHE", "parent_id": None}]
    client = make_boundary_capable(object.__new__(server.WorkFlowyClient), nodes=nodes, boundary_status=status)
    client.get_node = AsyncMock(return_value=WorkFlowyNode(id=ROOT, name=NAME, note=html.escape(note)))
    client.update_node = AsyncMock(side_effect=AssertionError("no writes"))
    client.create_node = AsyncMock(side_effect=AssertionError("no writes"))
    client._adopt_coherence_head = AsyncMock(wraps=client._adopt_coherence_head)
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_rate_limiter", None)
    return client


async def dispatch_async(verb, params):
    return await dispatch_operation(
        server.build_node_registry(), verb, params,
        operation_boundary=server._mcp_operation_boundary,
        mutation_admission=server._mcp_mutation_admission,
        exception_mapper=server._mcp_exception_mapper,
        result_finalizer=server._mcp_operation_result_finalizer,
    )


def dispatch(verb, params):
    return asyncio.run(dispatch_async(verb, params))


@pytest.mark.parametrize("handle", [ROOT, ROOT[:8], f"[{ROOT[:8]}]", "[ap:LINES01]"])
def test_read_live_window_and_handle_grammar(monkeypatch, handle):
    note = "\n".join(f"line {n}" for n in range(1, 105))
    client = client_for(monkeypatch, note)
    result = dispatch("read", {"node_handle": handle, "offset": 98, "limit": 3, "with_line_numbers": True})
    assert result == " 99 | line 99\n100 | line 100\n101 | line 101"
    client.get_node.assert_awaited_once_with(ROOT)
    client._adopt_coherence_head.assert_awaited_once()
    client.update_node.assert_not_awaited()
    assert current_operation_cache(required=False) is None


@pytest.mark.parametrize("note,options,expected", [
    ("a\nb\nc\n", {"limit": 2}, "a\nb"),
    ("a\nb\nc\n", {"offset": 1}, "b\nc"),
    ("a\nb", {"offset": 1, "limit": 500}, "b"),
    ("a\nb", {"offset": 50, "with_line_numbers": True}, ""),
    ("", {"limit": 1, "with_line_numbers": True}, ""),
    ("\n", {"limit": 1, "with_line_numbers": True}, "1 | "),
    ("a\r\nb\rc\n", {"limit": 10}, "a\nb\nc"),
    ("α\vβ\u2028γ\n", {"limit": 10}, "α\nβ\nγ"),
    ("\t\u00a0 &lt; 📊\n<b>literal</b>\n", {"limit": 2}, "\t\u00a0 &lt; 📊\n<b>literal</b>"),
])
def test_read_bounds_and_canonical_line_domain(monkeypatch, note, options, expected):
    client_for(monkeypatch, note)
    assert dispatch("read", {"node_handle": ROOT, **options}) == expected


def test_read_numbering_only_and_ordinary_byte_parity(monkeypatch):
    note = "a\r\nb\n"
    client_for(monkeypatch, note)
    assert dispatch("read", {"node_handle": ROOT}) == f"[name: not editable] {NAME}\n\n{note}"
    assert dispatch("read", {"node_handle": ROOT, "offset": 0}) == f"[name: not editable] {NAME}\n\n{note}"
    assert dispatch("read", {"node_handle": ROOT, "with_line_numbers": True}) == f"[name: not editable] {NAME}\n\n1 | a\n2 | b"


@pytest.mark.parametrize("options,code", [
    ({"offset": -1}, "invalid_parameter_value"),
    ({"limit": 0}, "invalid_parameter_value"),
    ({"offset": True}, "invalid_parameter_type"),
    ({"limit": 1.5}, "invalid_parameter_type"),
    ({"with_line_numbers": "true"}, "invalid_parameter_type"),
    ({"as_raw_node": False, "offset": 0}, "invalid_parameter_combination"),
    ({"as_raw_node": False, "limit": 1}, "invalid_parameter_combination"),
    ({"as_raw_node": False, "with_line_numbers": True}, "invalid_parameter_combination"),
    ({"output_file": "not-written.md", "offset": 0}, "invalid_parameter_combination"),
    ({"output_file": "not-written.md", "limit": 1}, "invalid_parameter_combination"),
    ({"output_file": "not-written.md", "with_line_numbers": True}, "invalid_parameter_combination"),
    ({"line_numbers": True}, "forbidden_parameter"),
])
def test_read_validation_before_get(monkeypatch, options, code):
    client = client_for(monkeypatch)
    result = dispatch("read", {"node_handle": ROOT, **options})
    assert result["error"]["code"] == code
    client.get_node.assert_not_awaited()


def test_python_delegate_uses_same_line_helper(monkeypatch):
    client = client_for(monkeypatch)
    async def run():
        async with server._mcp_operation_boundary("node.read"):
            return await server.read_node(ROOT, offset=1, limit=1, with_line_numbers=True)
    assert asyncio.run(run()) == "2 | two"
    client.get_node.assert_awaited_once()


@pytest.mark.parametrize("handle", [ROOT, ROOT[:8], f"[{ROOT[:8]}]", "[ap:LINES01]"])
def test_search_single_live_decoding_and_merged_context(monkeypatch, handle):
    client = client_for(monkeypatch, "start\nHIT &lt;\nhit hit\n\t\u00a0end 📊\n")
    result = dispatch("search", {"node_handle": handle, "query": "hit", "context_lines": 1})
    assert result == (
        f'Source: live node note.\n\nMatched 2 lines in {ROOT} "{NAME}":\n\n'
        "Lines 2, 3:\n  1 | start\n> 2 | HIT &lt;\n> 3 | hit hit\n  4 | \t\u00a0end 📊"
    )
    client.get_node.assert_awaited_once_with(ROOT)
    client._adopt_coherence_head.assert_awaited_once()


@pytest.mark.parametrize("query,extra,expected_lines", [
    ("a.b", {}, [1]),
    ("a.b", {"is_regex": True}, [1, 2]),
    ("^HIT$", {"is_regex": True}, [3, 4]),
    ("HIT", {"case_sensitive": True}, [3]),
    ("a.b\naXb", {}, []),
    ("^$", {"is_regex": True}, [5]),
    (" ", {}, [6]),
])
def test_search_line_local_literal_regex_case_and_empty_lines(monkeypatch, query, extra, expected_lines):
    client_for(monkeypatch, "a.b\naXb\nHIT\nhit\n\n \n")
    result = dispatch("search", {"node_handle": ROOT, "query": query, "context_lines": 0, **extra})
    actual = [int(row.split("|")[0][2:]) for row in result.splitlines() if row.startswith("> ")]
    assert actual == expected_lines
    assert ("No matching note lines." in result) is (not expected_lines)


def subtree():
    # Intentionally shuffled cache order: traversal must follow priority.
    return [
        {"id": ROOT, "name": NAME, "note": "hit ROOT &lt;", "parent_id": None},
        {"id": B, "name": "Spec B #wfy-suppress", "note": "hit B", "parent_id": ROOT, "priority": 20, "completed": True},
        {"id": A, "name": "other parent", "note": "hit A", "parent_id": ROOT, "priority": 10},
        {"id": C, "name": "[ap:CHILD01] Spec C #wfy-ns", "note": "hit C", "parent_id": A},
        {"id": OUT, "name": "Spec OUT", "note": "hit OUT", "parent_id": None},
    ]


def test_search_subtree_pinned_read_only_includes_root_and_hidden_nodes(monkeypatch):
    client = client_for(monkeypatch, nodes=subtree())
    view = client._cache_view_publisher.capture()
    before = copy.deepcopy(view.nodes_export)
    result = dispatch("search", {"root_handle": "[ap:LINES01]", "query": "hit", "context_lines": 0})
    assert result.index("hit ROOT &lt;") < result.index("hit A") < result.index("hit C") < result.index("hit B")
    assert "hit OUT" not in result
    assert client._cache_view_publisher.capture() is view
    assert view.nodes_export == before
    client.get_node.assert_not_awaited()
    client.update_node.assert_not_awaited()
    client.create_node.assert_not_awaited()
    client._adopt_coherence_head.assert_awaited_once()


@pytest.mark.parametrize("pattern,ids", [("*Spec*", [ROOT, C, B]), ("spec", [ROOT, C, B]), ("[ap:*", [ROOT, C]), ("*Spec ?*", [C, B]), ("absent", [])])
def test_name_filter_never_prunes_nonmatching_ancestors(monkeypatch, pattern, ids):
    client_for(monkeypatch, nodes=subtree())
    result = dispatch("search", {"root_handle": ROOT, "name_filter": pattern, "query": "hit", "context_lines": 0})
    for node_id in [ROOT, A, B, C, OUT]:
        assert (f"lines in {node_id}" in result) is (node_id in ids)


@pytest.mark.parametrize("cap,truncated,count", [(1, True, 1), (3, True, 3), (4, False, 4), (200, False, 4)])
def test_global_matched_line_cap_and_truthful_truncation(monkeypatch, cap, truncated, count):
    client_for(monkeypatch, nodes=subtree())
    result = dispatch("search", {"root_handle": ROOT, "query": "hit", "max_matches": cap, "context_lines": 0})
    assert sum(row.startswith("> ") for row in result.splitlines()) == count
    assert ("Truncated at" in result) is truncated


@pytest.mark.parametrize("changes,code", [
    ({"node_handle": None}, "invalid_parameter_type"),
    ({"root_handle": ROOT}, "invalid_parameter_combination"),
    ({"node_handle": ""}, "invalid_parameter_type"),
    ({"name_filter": "*Spec*"}, "invalid_parameter_combination"),
    ({"query": ""}, "invalid_query"),
    ({"query": "[", "is_regex": True}, "invalid_query"),
    ({"context_lines": -1}, "invalid_parameter_value"),
    ({"context_lines": 11}, "invalid_parameter_value"),
    ({"max_matches": 0}, "invalid_parameter_value"),
    ({"max_matches": 201}, "invalid_parameter_value"),
    ({"max_matches": True}, "invalid_parameter_type"),
    ({"is_regex": "yes"}, "invalid_parameter_type"),
    ({"case_sensitive": None}, "invalid_parameter_type"),
])
def test_search_validation_before_get(monkeypatch, changes, code):
    client = client_for(monkeypatch)
    result = dispatch("search", {"node_handle": ROOT, "query": "x", **changes})
    assert result["error"]["code"] == code
    client.get_node.assert_not_awaited()


def test_missing_scope_and_query_are_loud(monkeypatch):
    client_for(monkeypatch)
    assert dispatch("search", {"query": "x"})["error"]["code"] == "invalid_parameter_combination"
    assert dispatch("search", {"node_handle": ROOT})["error"]["code"] == "missing_parameter"


@pytest.mark.parametrize("verb,params", [
    ("read", {"node_handle": ROOT, "limit": 2, "with_line_numbers": True}),
    ("search", {"node_handle": ROOT, "query": "two"}),
    ("search", {"root_handle": ROOT, "query": "STALE"}),
])
def test_existing_coherence_advisory_is_preserved_once(monkeypatch, verb, params):
    client_for(monkeypatch, status=s04_boundary_status(hard_dirty=True, hard_generation=7))
    result = dispatch(verb, params)
    assert result.startswith(COHERENCE_READ_ADVISORY_LINE)
    assert result.count(COHERENCE_READ_ADVISORY_LINE) == 1
    if verb == "read":
        assert result.endswith("1 | one\n2 | two")


def test_search_without_boundary_fails_closed(monkeypatch):
    client_for(monkeypatch)
    with pytest.raises(CacheViewError):
        asyncio.run(server._node_search_impl("x", root_handle=ROOT))


def test_cache_publication_during_resolution_cannot_change_search_generation(monkeypatch):
    from workflowy_mcp.coherence.cache_view import CacheView
    client = client_for(monkeypatch, nodes=subtree())
    original = client._cache_view_publisher.capture()
    next_view = CacheView.build(
        epoch_number=original.epoch_number, epoch_id=original.epoch_id,
        adopted_sequence=1, nodes_export={"nodes": [{"id": ROOT, "name": NAME, "note": "NEW GENERATION", "parent_id": None}]},
    )
    resolver = server._resolve_generic_node_handle
    async def resolving(handle, **kwargs):
        resolved = await resolver(handle, **kwargs)
        # Simulate a publisher advancing elsewhere, not a write by the search.
        monkeypatch.setattr(client._cache_view_publisher, "capture", lambda: next_view)
        return resolved
    monkeypatch.setattr(server, "_resolve_generic_node_handle", resolving)
    result = dispatch("search", {"root_handle": ROOT, "query": "hit", "context_lines": 0})
    assert "hit ROOT" in result and "hit C" in result
    assert "NEW GENERATION" not in result
    client._adopt_coherence_head.assert_awaited_once()


def test_search_registry_contract_and_exact_unpack(monkeypatch):
    impl = AsyncMock(return_value="grep report")
    monkeypatch.setattr(server, "_node_search_impl", impl)
    params = {"root_handle": ROOT, "name_filter": "*Spec*", "query": "^test", "is_regex": True, "case_sensitive": True, "context_lines": 10, "max_matches": 200}
    assert asyncio.run(dispatch_operation(server.build_node_registry(), "search", params)) == "grep report"
    impl.assert_awaited_once_with("^test", node_handle=None, root_handle=ROOT, name_filter="*Spec*", is_regex=True, case_sensitive=True, context_lines=10, max_matches=200)
    spec = server.build_node_registry().resolve("search")
    assert spec.cache_backed and spec.side_effects == ("pure_read",) and spec.async_mode == "never"
    assert mutation_admission_class(spec.canonical_name, spec.side_effects, spec.cache_backed) == "proceed"
    for example in spec.examples:
        validate_params(spec, dict(example["call"]["params"]))


def test_top_level_tools_and_describe_disclose_node_as_file_without_extra_call():
    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    for family in ("node", "anchor"):
        text = tools[family].description
        assert "Anchor Point" in text
        assert "offset" in text and "limit" in text and "with_line_numbers" in text
        assert "grep" in text and "node.edit" in text
    assert "search —" in tools["node"].description
    registry = server.build_node_registry()
    read = registry.describe_full("read")
    search = registry.describe_full("search")
    assert {"offset", "limit", "with_line_numbers"} <= read["params_schema"]["properties"].keys()
    assert {"query", "is_regex", "case_sensitive", "context_lines", "max_matches"} <= search["params_schema"]["properties"].keys()
    assert "line windows" in registry.describe_index()["summary"]


def test_empty_and_trailing_terminator_line_authority():
    assert split_note_lines("") == []
    assert split_note_lines("a\n") == ["a"]
    assert split_note_lines("a\n\n") == ["a", ""]
