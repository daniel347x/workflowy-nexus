"""U03 physical attachment witnesses; selection/intent cases extend this file.

Fixtures are quoted physical rows. No source is evaluated and no live service
is contacted. Mapper and compatibility writer view must describe one target.
"""
from __future__ import annotations

import copy
import re

import pytest

import nexus_map_codebase as nmc
from beacon_mutation_contract import BeaconCommentIntent
from workflowy_mcp.client import api_client_nexus as acn
from workflowy_mcp.lightning_rod_mutation_spec import BeaconMutationOperation


def block(prefix="#", bid="b@target", kind="ast"):
    rows = [f"{prefix} @beacon[", f"{prefix}   id={bid},", f"{prefix}   slice_labels=old,"]
    if kind is not None:
        rows.append(f"{prefix}   kind={kind},")
    return rows + [f"{prefix} ]"]


PY = block()
JS = block("//")
MD = ["<!--", "@beacon[", "  id=b@target,", "  slice_labels=old,", "  kind=ast,", "]", "-->"]
CASES = [
    ("py-direct", "python", PY + ["def target():", "    pass"], {1: "target"}),
    ("py-comment", "python", PY + ["# ordinary comment", "def target():", "    pass"], {1: "target"}),
    ("py-decorator-comment", "python", PY + ["@deco", "# ordinary", "def target():", "    pass"], {1: "target"}),
    ("py-comment-triple-string", "python", PY + ['# """ not a string', "def target():", "    pass"], {1: "target"}),
    ("py-code-marker", "python", PY + ['print("@beacon")', "def target():", "    pass"], {}),
    ("py-constant-marker", "python", PY + ['MARK = "@beacon"', "def target():", "    pass"], {1: "MARK"}),
    ("py-bare-string", "python", PY + ['"""Not a comment."""', "def target():", "    pass"], {}),
    ("py-embedded-decorator", "python", ["@deco("] + PY + ["    value=True,", ")", "def target():", "    pass"], {}),
    ("py-explicit-span", "python", block(kind="span") + ["def target():", "    pass"], {}),
    ("py-implicit", "python", block(kind=None) + ["# ordinary", "def target():", "    pass"], {1: "target"}),
    ("py-stack", "python", PY + block(bid="b@second") + ["def target():", "    pass"], {1: "target", 6: "target"}),
    ("py-close-gap", "python", PY + ["# @beacon-close[", "# id=other,", "# ]", "def target():", "    pass"], {1: "target"}),
    ("js-comment", "js_ts", JS + ["// ordinary", "function target() {}"], {1: "target"}),
    ("js-real-block-state", "js_ts", JS + ["/*", "not star-prefixed comment text", "*/", "function target() {}"], {1: "target"}),
    ("js-jsdoc", "js_ts", JS + ["/**", " * comment", " */", "function target() {}"], {1: "target"}),
    ("js-block-wrapper", "js_ts", ["/* @beacon[", " id=b@target,", " slice_labels=old,", " kind=ast,", "] */", "function target() {}"], {1: "target"}),
    ("js-code-after-comment", "js_ts", JS + ["/* comment */ const other = 1;", "function target() {}"], {1: "other"}),
    ("js-generator", "js_ts", ["class C {"] + JS + ["*target() {}", "}"], {2: "C.target"}),
    ("ts-owned-decorator", "js_ts", JS + ["@Component()", "export class Target {}"], {1: "Target"}),
    ("ts-owned-multiline", "js_ts", JS + ["@Component({", "  value: true", "})", "// ordinary", "export class Target {}"], {1: "Target"}),
    ("ts-class-includes-decorator", "js_ts", JS + ["@Component()", "class Target {}"], {1: "Target"}),
    ("ts-between-decorators", "js_ts", ["@one"] + JS + ["@two", "export class Target {}"], {2: "Target"}),
    ("ts-method-decorator", "js_ts", ["class C {"] + JS + ["@dec", "target() {}", "}"], {2: "C.target"}),
    ("ts-embedded-decorator", "js_ts", ["@Component({"] + JS + ["  value: true", "})", "export class Target {}"], {}),
    ("js-explicit-span", "js_ts", block("//", kind="span") + ["function target() {}"], {}),
    ("js-implicit", "js_ts", block("//", kind=None) + ["function target() {}"], {1: "target"}),
    ("md-prose-explicit", "markdown", MD + ["", "ordinary prose", "", "# Target"], {2: "# Target"}),
    ("md-adjacent-implicit", "markdown", [r for r in MD if "kind=" not in r] + ["", "<!-- ordinary -->", "", "# Target"], {2: "# Target"}),
    ("md-prose-implicit", "markdown", [r for r in MD if "kind=" not in r] + ["", "ordinary prose", "", "# Target"], {}),
    ("md-explicit-span", "markdown", [r.replace("kind=ast", "kind=span") for r in MD] + ["", "# Target"], {}),
    ("md-strictly-forward", "markdown", ["# Earlier", ""] + MD + ["", "prose", "", "# Target"], {4: "# Target"}),
    ("md-stack", "markdown", MD + [r.replace("b@target", "b@second") for r in MD] + ["", "# Target"], {2: "# Target", 9: "# Target"}),
]


def outline(snapshot, language):
    fn = {"python": nmc.parse_file_outline, "js_ts": nmc.parse_js_ts_outline,
          "markdown": nmc.parse_markdown_structure, "vue": nmc.parse_vue_outline}[language]
    return fn(snapshot.canonical_path, snapshot=snapshot)


def identity(anchor):
    return anchor["ast_qualname"] or anchor["header"]


@pytest.mark.parametrize("case,language,rows,expected", CASES, ids=[c[0] for c in CASES])
def test_attachment_index_and_mapper_writer_agree(tmp_path, case, language, rows, expected):
    suffix = {"python": ".py", "js_ts": ".ts", "markdown": ".md"}[language]
    path = tmp_path / (case + suffix)
    before = ("\r\n".join(rows) + "\r\n").encode("utf-8")
    path.write_bytes(before)
    mtime = path.stat().st_mtime_ns
    snapshot = nmc.read_source_snapshot(path)
    tree = outline(snapshot, language)
    frozen = copy.deepcopy(tree)
    records = nmc._beacon_edit_records(snapshot, language)
    inputs = {"language": language, "records": records}
    index = nmc.beacon_attachment_index(snapshot, tree, inputs)
    actual = {b["record"]["line"]: identity(b["anchor"]) for b in index["blocks"] if b["anchor"]}
    assert actual == expected
    assert tree == frozen  # The index does not decorate or mutate its inputs.
    assert inputs == {"language": language, "records": records}
    lines, beacons = nmc._parse_snapshot_beacons_for_language(snapshot, language)
    for anchor in index["anchors"]:
        matches = nmc._find_anchor_matched_beacons(language, lines, beacons, anchor["outline_line"] - 1)
        expected_lines = {line for line, target in expected.items() if target == identity(anchor)}
        assert {b["comment_line"] for b, _a, _b in matches} == expected_lines
        note_ids = set(re.findall(r"^id: (.+)$", anchor["node"].get("note", ""), re.M))
        assert note_ids == {b["id"] for b, _a, _b in matches}
    assert path.read_bytes() == before and path.stat().st_mtime_ns == mtime


@pytest.mark.parametrize("language,prefix,header", [("python", "#", ["def target():", "    pass"]),
                                                   ("js_ts", "//", ["function target() {}"] )])
def test_paired_implicit_span_never_promotes(language, prefix, header):
    rows = block(prefix, kind=None) + header + [f"{prefix} @beacon-close[", f"{prefix} id=b@target,", f"{prefix} ]"]
    path = "source.py" if language == "python" else "source.ts"
    snapshot = nmc.source_snapshot_from_bytes(("\n".join(rows) + "\n").encode(), path)
    tree = outline(snapshot, language)
    index = nmc.beacon_attachment_index(snapshot, tree, {"language": language, "records": nmc._beacon_edit_records(snapshot, language)})
    assert index["blocks"][0]["anchor"] is None
    assert index["blocks"][0]["effective_kind"] == "span"


def test_gap_evidence_keeps_prose_and_decorator_ownership():
    source = nmc.source_snapshot_from_bytes(("\n".join(MD + ["", "prose", "", "# Target"]) + "\n").encode(), "source.md")
    index = nmc.beacon_attachment_index(source, outline(source, "markdown"), {
        "language": "markdown", "records": nmc._beacon_edit_records(source, "markdown")})
    assert index["blocks"][0]["gap"]["prose_lines"] == [9]
    source = nmc.source_snapshot_from_bytes(("\n".join(PY + ["@deco(", "    value=True", ")", "def target():", "    pass"]) + "\n").encode(), "source.py")
    index = nmc.beacon_attachment_index(source, outline(source, "python"), {
        "language": "python", "records": nmc._beacon_edit_records(source, "python")})
    assert index["blocks"][0]["gap"]["decorator_lines"] == [6, 7, 8]


def test_mapper_and_writer_production_comment_gap_witness(tmp_path):
    """Fails at 004d1ba's competing writer rule, not just a missing new API."""
    path = tmp_path / "source.py"
    path.write_bytes(("\n".join(PY + ["# ordinary", "def target():", "    pass"]) + "\n").encode())
    before = path.read_bytes()
    node = next(n for n in nmc.parse_file_outline(str(path)) if n.get("ast_qualname") == "target")
    cache = {"file": {"id": "file", "name": path.name, "note": f"Path: {path}"},
             "target": {"id": "target", "name": node["name"], "note": node["note"], "parent_id": "file"}}
    op = BeaconMutationOperation(input_index=0, handle="target", tags=("new",), comment=BeaconCommentIntent.preserve())
    plan = acn._compute_beacon_write_plan(cache, "target", op, "ensure_beacons", include_fingerprint=True)
    assert plan.success and plan.planned_operation == "update", (plan.error_kind, plan.error)
    result = nmc.update_beacon_from_node_python(str(path), plan.intended_name, node["note"],
                                               write_intent=plan.write_intent, write_plan=plan)
    assert result.get("success"), result
    assert path.read_bytes() == before.replace(b"slice_labels=old,", b"slice_labels=old,new,")


def test_blocked_gap_does_not_hide_safe_neighbour(tmp_path):
    rows = PY + ['MARK = "@beacon"', "def target():", "    pass", ""] + block(bid="b@safe") + ["# ordinary", "def safe():", "    pass"]
    path = tmp_path / "source.py"
    path.write_bytes(("\n".join(rows) + "\n").encode())
    before, mtime = path.read_bytes(), path.stat().st_mtime_ns
    tree = nmc.parse_file_outline(str(path))
    target = next(n for n in tree if n.get("ast_qualname") == "target")
    assert not nmc._extract_beacon_id_from_note(target["note"])
    lines, beacons = nmc._parse_snapshot_beacons_for_language(nmc.read_source_snapshot(path), "python")
    assert nmc._find_anchor_matched_beacons("python", lines, beacons, target["orig_lineno_start_unused"] - 1) == []
    assert path.read_bytes() == before and path.stat().st_mtime_ns == mtime
    safe = next(n for n in tree if n.get("ast_qualname") == "safe")
    cache = {"file": {"id": "file", "note": f"Path: {path}"},
             "safe": {"id": "safe", "name": safe["name"], "note": safe["note"], "parent_id": "file"}}
    op = BeaconMutationOperation(input_index=0, handle="safe", tags=("new",), comment=BeaconCommentIntent.preserve())
    plan = acn._compute_beacon_write_plan(cache, "safe", op, "ensure_beacons", include_fingerprint=True)
    assert plan.success, plan.error
    result = nmc.update_beacon_from_node_python(str(path), plan.intended_name, safe["note"],
                                               write_intent=plan.write_intent, write_plan=plan)
    assert result.get("success"), result
    start = before.index(b"# @beacon[", len(b"# @beacon["))
    assert path.read_bytes() == before[:start] + before[start:].replace(b"slice_labels=old,", b"slice_labels=old,new,")


def test_js_generator_and_exported_decorator_production_mapper_witness():
    for rows, qualname in [(["class C {"] + JS + ["*target() {}", "}"], "C.target"),
                           (JS + ["@Component()", "export class Target {}"], "Target")]:
        snapshot = nmc.source_snapshot_from_bytes(("\n".join(rows) + "\n").encode(), "source.ts")
        node = next(n for n in nmc._iter_ast_outline_nodes(nmc.parse_js_ts_outline("source.ts", snapshot=snapshot))
                    if n["ast_qualname"] == qualname)
        assert nmc._extract_beacon_id_from_note(node["note"]) == "b@target"


def test_missing_wrapper_lexical_tail_cannot_cross_code_to_safe_neighbour(tmp_path):
    rows = ["/* @beacon[", " * id=bad,", " * slice_labels=bad,", " * kind=ast,", " * ]",
            "const UNRELATED = 1;", "/* @beacon[", " * id=good,", " * slice_labels=old,",
            " * kind=ast,", " * ] */", "function safe() {}"]
    path = tmp_path / "source.ts"
    path.write_bytes(("\n".join(rows) + "\n").encode())
    before = path.read_bytes()
    snapshot = nmc.read_source_snapshot(path)
    tree = nmc.parse_js_ts_outline(str(path), snapshot=snapshot)
    records = nmc._beacon_edit_records(snapshot, "js_ts")
    index = nmc.beacon_attachment_index(snapshot, tree, {"language": "js_ts", "records": records})
    bad, good = index["blocks"]
    assert not bad["record"]["complete"]
    assert bad["anchor"] is None and bad["next_code_line"] == 6
    assert good["anchor"]["ast_qualname"] == "safe"
    node = good["anchor"]["node"]
    assert re.findall(r"^id: (.+)$", node["note"], re.M) == ["good"]
    cache = {"file": {"id": "file", "note": f"Path: {path}"},
             "safe": {"id": "safe", "name": node["name"], "note": node["note"], "parent_id": "file"}}
    operation = BeaconMutationOperation(input_index=0, handle="safe", tags=("new",), comment=BeaconCommentIntent.preserve())
    plan = acn._compute_beacon_write_plan(cache, "safe", operation, "ensure_beacons", include_fingerprint=True)
    assert plan.success, plan.error
    result = nmc.update_beacon_from_node_js_ts(str(path), plan.intended_name, node["note"],
                                              write_intent=plan.write_intent, write_plan=plan)
    assert result.get("success"), result
    split = before.index(b"/* @beacon[", 1)
    assert path.read_bytes()[:split] == before[:split]
    assert b"slice_labels=old,new," in path.read_bytes()[split:]
