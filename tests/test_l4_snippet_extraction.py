"""End-to-end lock for the Layer-4 snippet EXTRACTION method.

``WorkFlowyClientNexus.get_code_snippet_for_resolved_node`` is the back half
split out of ``beacon_get_code_snippet`` in Commit 2: given an ALREADY-RESOLVED
node (+ the nodes_by_id map used to resolve it), it walks ancestors to the
enclosing FILE node, resolves the on-disk path, and delegates to
``beacon_obtain_code_snippet`` for language-specific extraction. It performs NO
handle resolution.

``beacon_get_code_snippet`` was never characterized before this commit (no test
constructed a client + cache + mapped file), so the resolution-layer test suite
proves the split didn't disturb RESOLUTION but not EXTRACTION. This test closes
that gap with a REAL mapped file: this very repo module. It builds a faithful
minimal cache map -- a FILE node (note = ``Path: <abs>``) + an AST node (note =
``AST_QUALNAME: <fn>``, parent = the FILE node) -- and asserts L4 extracts the
target function's real source lines. That exercises the whole L4 path: ancestor
walk -> FILE Path: resolve -> the ``.py`` AST_QUALNAME branch -> the
beacon_obtain_code_snippet helper -> the returned snippet dict.

Run with plain asyncio.run (no pytest-asyncio dependency).
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))  # repo root for beacon_obtain_code_snippet

from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus  # noqa: E402


# A real, stable, module-level function in a mapped repo file we can target by
# AST_QUALNAME. (It is the Layer-1 primitive added earlier this session.)
TARGET_FN = "resolve_uuid_like_node_handle"
MAPPED_FILE = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..",
                 "src", "workflowy_mcp", "client", "api_client_nexus.py")
)

FILE_UUID = "11111111-1111-1111-1111-111111111111"
AST_UUID = "22222222-2222-2222-2222-222222222222"


class _L4Client:
    """Minimal client exposing only what L4 touches: the bound L4 method.

    L4 walks nodes_by_id by parent_id and reads notes; it does not call the
    cache accessor or the API, so no other machinery is needed.
    """

    resolve_uuid_like_node_handle = None  # unused here
    get_code_snippet_for_resolved_node = WorkFlowyClientNexus.get_code_snippet_for_resolved_node


def _cache_map():
    file_node = {"id": FILE_UUID, "name": "api_client_nexus.py",
                 "note": f"Path: {MAPPED_FILE}"}
    ast_node = {"id": AST_UUID, "name": TARGET_FN,
                "note": f"AST_QUALNAME: {TARGET_FN}", "parent_id": FILE_UUID}
    return {FILE_UUID: file_node, AST_UUID: ast_node}


def test_l4_extracts_python_ast_qualname_snippet():
    client = _L4Client()
    nodes = _cache_map()
    ast_node = nodes[AST_UUID]
    result = asyncio.run(
        client.get_code_snippet_for_resolved_node(AST_UUID, ast_node, nodes, 3)
    )
    assert isinstance(result, dict)
    assert result["success"] is True
    assert result["file_path"] == MAPPED_FILE
    # the resolved snippet must actually contain the target function's def line
    assert f"def {TARGET_FN}(" in result["snippet"]
    # provenance: the original handle is echoed back
    assert result["beacon_node_id"] == AST_UUID
    assert result["start_line"] >= 1 and result["end_line"] >= result["start_line"]


def test_l4_missing_file_ancestor_raises():
    # An AST node with NO enclosing FILE (Path:) ancestor must raise, exactly as
    # the pre-split code did (L4 owns the ancestor-walk failure).
    from workflowy_mcp.models.errors import NetworkError
    orphan = {"id": AST_UUID, "name": TARGET_FN,
              "note": f"AST_QUALNAME: {TARGET_FN}"}  # no parent_id / no FILE node
    client = _L4Client()
    nodes = {AST_UUID: orphan}
    raised = False
    try:
        asyncio.run(client.get_code_snippet_for_resolved_node(AST_UUID, orphan, nodes, 3))
    except NetworkError:
        raised = True
    assert raised, "expected NetworkError when no FILE ancestor is present"
