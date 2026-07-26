"""SPEC v5 §6/§10.3/§10.4 -- commit-5 cross-language reconciliation locks.

* delete-on-final-label-removal for sql/shell/yaml/vue (legacy tag-vanish
  path) with @beacon-close cleanup;
* Vue EXACT parsed-id matching (the id=foo vs id=foo2 prefix-collision fix);
* py/js Case-2 anchored-block idempotency guard (update-in-place instead of
  duplicate create);
* legacy py tag-vanish close cleanup.
"""

import os
import sys

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import nexus_map_codebase as nmc  # noqa: E402


def test_sql_tag_vanish_delete_removes_close_block(tmp_path):
    p = tmp_path / "q.sql"
    p.write_text(
        "-- @beacon[\n--   id=q1,\n--   role=q,\n--   slice_labels=old,\n--   kind=span,\n-- ]\n"
        "SELECT 1;\n"
        "-- @beacon-close[\n--   id=q1,\n-- ]\n",
        encoding="utf-8",
    )
    note = "BEACON (SQL SPAN)\nid: q1\nrole: q\nslice_labels: old\nkind: span\n---\n"
    res = nmc.update_beacon_from_node_sql(str(p), "q", note)  # name with NO tags
    assert res.get("operation") == "deleted_beacon", res
    content = p.read_text(encoding="utf-8")
    assert "@beacon[" not in content
    assert "@beacon-close[" not in content  # no orphaned closer
    assert "SELECT 1;" in content


def test_shell_tag_vanish_delete(tmp_path):
    p = tmp_path / "s.sh"
    p.write_text(
        "# @beacon[\n#   id=s1,\n#   slice_labels=old,\n#   kind=span,\n# ]\necho hi\n",
        encoding="utf-8",
    )
    note = "BEACON (SH SPAN)\nid: s1\nkind: span\n---\n"
    res = nmc.update_beacon_from_node_shell(str(p), "s", note)
    assert res.get("operation") == "deleted_beacon", res
    assert "@beacon[" not in p.read_text(encoding="utf-8")


def test_yaml_tag_vanish_delete(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(
        "# @beacon[\n#   id=y1,\n#   slice_labels=old,\n#   kind=span,\n# ]\nkey: value\n",
        encoding="utf-8",
    )
    note = "BEACON (YAML SPAN)\nid: y1\nkind: span\n---\n"
    res = nmc.update_beacon_from_node_yaml(str(p), "c", note)
    assert res.get("operation") == "deleted_beacon", res
    assert "@beacon[" not in p.read_text(encoding="utf-8")


def test_py_legacy_tag_vanish_delete_removes_close_block(tmp_path):
    p = tmp_path / "m.py"
    p.write_text(
        "# @beacon[\n#   id=span-1,\n#   slice_labels=old,\n#   kind=span,\n# ]\n"
        "def foo():\n    return 1\n"
        "# @beacon-close[\n#   id=span-1,\n# ]\n",
        encoding="utf-8",
    )
    note = "BEACON (AST)\nid: span-1\nkind: span\n---\n"
    res = nmc.update_beacon_from_node_python(str(p), "foo", note)  # no tags
    assert res.get("operation") == "deleted_beacon", res
    content = p.read_text(encoding="utf-8")
    assert "@beacon[" not in content
    assert "@beacon-close[" not in content


@pytest.mark.skipif(not nmc._HAVE_TREE_SITTER, reason="tree-sitter not available")
def test_vue_tag_vanish_delete_case1(tmp_path):
    p = tmp_path / "c.vue"
    p.write_text(
        "<script>\n"
        "// @beacon[\n//   id=v1,\n//   role=foo,\n//   slice_labels=old,\n//   kind=ast,\n// ]\n"
        "function foo() { return 1; }\n"
        "</script>\n",
        encoding="utf-8",
    )
    note = "AST_QUALNAME: vue:script0:foo\n---\nBEACON (JS/TS AST)\nid: v1\nkind: ast\n---\n"
    res = nmc.update_beacon_from_node_vue(str(p), "Foo", note)  # no tags
    assert res.get("operation") == "deleted_beacon", res
    assert "@beacon[" not in p.read_text(encoding="utf-8")


@pytest.mark.skipif(not nmc._HAVE_TREE_SITTER, reason="tree-sitter not available")
def test_vue_exact_id_no_prefix_collision(tmp_path):
    p = tmp_path / "c.vue"
    p.write_text(
        "<script>\n"
        "// @beacon[\n//   id=foo2,\n//   role=two,\n//   slice_labels=two,\n//   kind=ast,\n// ]\n"
        "function two() { return 2; }\n"
        "// @beacon[\n//   id=foo,\n//   role=one,\n//   slice_labels=one,\n//   kind=ast,\n// ]\n"
        "function one() { return 1; }\n"
        "</script>\n",
        encoding="utf-8",
    )
    note = "BEACON (JS/TS AST)\nid: foo\nkind: ast\n---\n"
    res = nmc.update_beacon_from_node_vue(str(p), "One #new", note)
    assert res.get("operation") == "updated_beacon", res
    content = p.read_text(encoding="utf-8")
    # foo2's block is byte-identical (the prefix collision would have hit it).
    assert "//   id=foo2,\n//   role=two,\n//   slice_labels=two," in content
    # foo's block was the one updated.
    foo_idx = content.index("//   id=foo,")
    foo_block = content[foo_idx : foo_idx + 200]
    assert "slice_labels=new," in foo_block


def test_py_case2_idempotency_guard_updates_instead_of_duplicating(tmp_path):
    p = tmp_path / "m.py"
    p.write_text(
        "# @beacon[\n#   id=existing-1,\n#   role=foo,\n#   slice_labels=old,\n#   kind=ast,\n# ]\n"
        "def foo():\n    return 1\n",
        encoding="utf-8",
    )
    # Case 2 conditions: AST_QUALNAME + tags in the name, NO beacon id in the note.
    note = "AST_QUALNAME: foo\n---\n"
    res = nmc.update_beacon_from_node_python(str(p), "foo #new", note)
    assert res.get("operation") == "updated_beacon", res
    assert res.get("beacon_id") == "existing-1"
    content = p.read_text(encoding="utf-8")
    assert content.count("@beacon[") == 1
    assert "slice_labels=new," in content


@pytest.mark.skipif(not nmc._HAVE_TREE_SITTER, reason="tree-sitter not available")
def test_js_case2_idempotency_guard_updates_instead_of_duplicating(tmp_path):
    p = tmp_path / "m.js"
    p.write_text(
        "// @beacon[\n//   id=existing-1,\n//   role=foo,\n//   slice_labels=old,\n//   kind=ast,\n// ]\n"
        "function foo() { return 1; }\n",
        encoding="utf-8",
    )
    note = "AST_QUALNAME: foo\n---\n"
    res = nmc.update_beacon_from_node_js_ts(str(p), "foo #new", note)
    assert res.get("operation") == "updated_beacon", res
    assert res.get("beacon_id") == "existing-1"
    content = p.read_text(encoding="utf-8")
    assert content.count("@beacon[") == 1
    assert "slice_labels=new," in content
