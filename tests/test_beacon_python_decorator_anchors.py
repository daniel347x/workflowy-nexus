"""Decorator-aware Python beacon reconciliation, using real temporary source.

No Workflowy calls: exercise the shared preflight/JIT planner and disk writer.
Both agent-authored beacons above decorators and older writer placement below
(or between) decorators must resolve to the same AST identity without relaxing
wrong-target, duplicate-ID, or parse-failure refusals.
"""

import ast
import hashlib
import textwrap

import pytest

import nexus_map_codebase as nmc
from beacon_mutation_contract import BeaconCommentIntent
from workflowy_mcp.client import api_client_nexus as acn
from workflowy_mcp.lightning_rod_mutation_spec import BeaconMutationOperation


BEACON_ID = "coherence@cache-view"
BLOCK = (
    "# @beacon[\n"
    f"#   id={BEACON_ID},\n"
    "#   role=keep-role,\n"
    "#   slice_labels=old,keep,\n"
    "#   kind=ast,\n"
    "#   comment=Keep this documentation.,\n"
    "# ]\n"
)

# Undefined decorator names are intentional: fixtures are parsed, NEVER run.
SOURCES = [
    pytest.param(BLOCK + "@dataclass(frozen=True)\nclass CacheView:\n    pass\n", "CacheView", id="dataclass"),
    pytest.param(BLOCK + "@wrapper\ndef wrapped():\n    return 1\n", "wrapped", id="function"),
    pytest.param(BLOCK + "@asynccontextmanager\nasync def boundary():\n    yield\n", "boundary", id="async-contextmanager"),
    pytest.param(BLOCK + "@outer\n@inner\ndef wrapped():\n    return 1\n", "wrapped", id="stacked"),
    pytest.param(BLOCK + "@dataclass(\n    frozen=True,\n    # A comment inside the decorator expression.\n    slots=True,\n)\nclass CacheView:\n    pass\n", "CacheView", id="multiline-call"),
    pytest.param(BLOCK + "@(\n    wrapper\n)\ndef wrapped():\n    return 1\n", "wrapped", id="parenthesized-expression"),
    pytest.param("@dataclass(frozen=True)\n" + BLOCK + "class CacheView:\n    pass\n", "CacheView", id="beacon-after-decorator"),
    pytest.param("@outer\n" + BLOCK + "@inner(\n    value=True,\n)\ndef wrapped():\n    return 1\n", "wrapped", id="beacon-between-decorators"),
    pytest.param("class Container:\n" + textwrap.indent(BLOCK + "@property\ndef value(self):\n    return 1\n", "    "), "Container.value", id="nested-property"),
    pytest.param(BLOCK + "\n\nclass CacheView:\n    pass\n", "CacheView", id="undecorated-control"),
]


def _cache(path, qualname, *, cached_id=BEACON_ID):
    note = f"AST_QUALNAME: {qualname}\n"
    if cached_id:
        note += f"BEACON (AST)\nid: {cached_id}\nkind: ast\n"
    return {
        "root": {"id": "root", "name": "Root", "note": "", "parent_id": None},
        "file": {"id": "file", "name": path.name, "note": f"Path: {path}", "parent_id": "root"},
        "node": {"id": "node", "name": qualname, "note": note, "parent_id": "file"},
    }


def _plan(cache, *, tags=("new",), mode="ensure_beacons", fingerprint=True):
    op = BeaconMutationOperation(
        input_index=0,
        handle="node",
        tags=tags,
        comment=BeaconCommentIntent.preserve(),
    )
    return acn._compute_beacon_write_plan(
        cache, "node", op, mode, include_fingerprint=fingerprint
    )


@pytest.mark.parametrize("source,qualname", SOURCES)
@pytest.mark.parametrize("fingerprint", [False, True], ids=["preflight", "jit"])
@pytest.mark.parametrize("cached_id", [BEACON_ID, None, "stale-missing-id"], ids=["known-id", "ast-only", "stale-id"])
def test_existing_decorated_beacon_updates_or_adopts_without_writing(tmp_path, source, qualname, fingerprint, cached_id):
    path = tmp_path / "sample.py"
    path.write_text(source, encoding="utf-8")
    before = path.read_bytes()
    plan = _plan(_cache(path, qualname, cached_id=cached_id), fingerprint=fingerprint)
    assert plan.success, (plan.error_kind, plan.error)
    assert plan.planned_operation == "update"  # NEVER a duplicate create
    assert plan.beacon_id == BEACON_ID
    assert plan.intended_slice_labels == ("old", "keep", "new")
    assert plan.source_sha256 == (hashlib.sha256(before).hexdigest() if fingerprint else None)
    assert path.read_bytes() == before


@pytest.mark.parametrize("source,qualname", SOURCES)
@pytest.mark.parametrize(
    "mode,tags,expected,labels",
    [
        ("ensure_beacons", ("old",), "noop", ("old", "keep")),
        ("remove_beacon_tags", ("old",), "update", ("keep",)),
        ("remove_beacon_tags", ("old", "keep"), "delete", ()),
    ],
)
def test_decorated_existing_beacon_noop_and_remove(tmp_path, source, qualname, mode, tags, expected, labels):
    path = tmp_path / "sample.py"
    path.write_text(source, encoding="utf-8")
    before = path.read_bytes()
    plan = _plan(_cache(path, qualname), tags=tags, mode=mode)
    assert plan.success, plan.error
    assert plan.planned_operation == expected
    assert plan.beacon_id == BEACON_ID
    assert plan.intended_slice_labels == labels
    assert path.read_bytes() == before


@pytest.mark.parametrize("source,qualname", SOURCES)
def test_decorated_plan_then_commit_preserves_id_metadata_and_code(tmp_path, source, qualname):
    path = tmp_path / "sample.py"
    path.write_text(source, encoding="utf-8")
    cache = _cache(path, qualname)
    plan = _plan(cache)
    assert plan.success, plan.error
    result = nmc.update_beacon_from_node_python(
        str(path), plan.intended_name, cache["node"]["note"],
        write_intent=plan.write_intent, write_plan=plan,
    )
    assert result.get("operation") == "updated_beacon", result
    assert result.get("beacon_id") == BEACON_ID
    updated = path.read_text(encoding="utf-8")
    assert updated.count("# @beacon[") == 1
    assert "role=keep-role," in updated
    assert "comment=Keep this documentation.," in updated
    assert "slice_labels=old,keep,new," in updated
    assert ast.dump(ast.parse(updated)) == ast.dump(ast.parse(source))
    assert updated.replace("slice_labels=old,keep,new,", "slice_labels=old,keep,") == source
    again = _plan(cache)
    assert again.success, again.error
    assert again.planned_operation == "noop"


@pytest.mark.parametrize("source,qualname", SOURCES)
def test_legacy_ast_only_writer_also_reuses_decorated_beacon(tmp_path, source, qualname):
    path = tmp_path / "sample.py"
    path.write_text(source, encoding="utf-8")
    result = nmc.update_beacon_from_node_python(
        str(path), f"{qualname} #new", f"AST_QUALNAME: {qualname}\n"
    )
    assert result.get("operation") == "updated_beacon", result
    assert result.get("beacon_id") == BEACON_ID
    updated = path.read_text(encoding="utf-8")
    assert updated.count("# @beacon[") == 1
    assert ast.dump(ast.parse(updated)) == ast.dump(ast.parse(source))


@pytest.mark.parametrize("mode", ["ensure_beacons", "remove_beacon_tags"])
@pytest.mark.parametrize(
    "source,qualname,error_kind",
    [
        pytest.param(BLOCK + "@decorator\ndef other():\n    pass\n\n@decorator\ndef target():\n    pass\n", "target", "beacon_identity_conflict", id="wrong-symbol"),
        pytest.param(BLOCK + "SENTINEL = 1\n@decorator\ndef target():\n    pass\n", "target", "beacon_identity_conflict", id="intervening-code"),
        pytest.param(BLOCK + "def outer():\n    @decorator\n    def target():\n        pass\n", "outer.target", "beacon_identity_conflict", id="different-scope"),
        pytest.param(BLOCK + "@decorator\ndef target():\n    pass\n" + BLOCK + "@decorator\ndef other():\n    pass\n", "target", "ambiguous_beacon_id", id="duplicate-id"),
        pytest.param(BLOCK + "@decorator(\ndef target():\n    pass\n", "target", "no_beacon_anchor_for_node", id="invalid-python"),
        pytest.param(BLOCK + "@decorator\ndef renamed():\n    pass\n", "missing", "no_beacon_anchor_for_node", id="missing-symbol"),
    ],
)
def test_decorator_support_preserves_identity_safety(tmp_path, source, qualname, error_kind, mode):
    path = tmp_path / "sample.py"
    path.write_text(source, encoding="utf-8")
    before = path.read_bytes()
    plan = _plan(_cache(path, qualname), mode=mode)
    assert not plan.success
    assert plan.error_kind == error_kind
    assert path.read_bytes() == before


def test_decorator_gap_does_not_accept_beacon_inside_expression(tmp_path):
    source = "@decorator(\n" + BLOCK + "    value=True,\n)\ndef target():\n    pass\n"
    path = tmp_path / "sample.py"
    path.write_text(source, encoding="utf-8")
    before = path.read_bytes()
    plan = _plan(_cache(path, "target"))
    assert not plan.success
    assert plan.error_kind == "beacon_identity_conflict"
    assert path.read_bytes() == before


def test_anchor_matcher_keeps_cardinality_and_language_boundaries():
    source = BLOCK + "@decorator(\n    value=True,\n)\ndef target():\n    pass\n"
    lines = source.splitlines()
    target_idx0 = next(i for i, line in enumerate(lines) if line.startswith("def target"))
    beacons = nmc.parse_python_beacon_blocks(lines)
    assert len(beacons) == 1
    # The matcher must not silently pick the first of multiple candidates.
    assert len(nmc._find_anchor_matched_beacons("python", lines, beacons * 2, target_idx0)) == 2
    # '#' is also the shell grammar, but Python syntax permissions MUST NOT
    # bleed into that language. Its original strict gap rule remains intact.
    assert nmc._find_anchor_matched_beacons("shell", lines, beacons, target_idx0) == []


def test_decorator_range_failure_grants_no_gap_permission():
    lines = (BLOCK + "@decorator(\ndef target():\n    pass\n").splitlines()
    target_idx0 = next(i for i, line in enumerate(lines) if line.startswith("def target"))
    assert nmc._python_decorator_line_ranges(lines, target_idx0) == []
    beacons = nmc.parse_python_beacon_blocks(lines)
    assert nmc._find_anchor_matched_beacons("python", lines, beacons, target_idx0) == []


def test_decorated_create_then_update_remains_supported(tmp_path):
    source = "@dataclass(\n    frozen=True,\n)\nclass CacheView:\n    pass\n"
    path = tmp_path / "sample.py"
    path.write_text(source, encoding="utf-8")
    cache = _cache(path, "CacheView", cached_id=None)
    plan = _plan(cache)
    assert plan.success, plan.error
    assert plan.planned_operation == "create"
    result = nmc.update_beacon_from_node_python(
        str(path), plan.intended_name, cache["node"]["note"],
        write_intent=plan.write_intent, write_plan=plan,
    )
    assert result.get("operation") == "created_beacon", result
    followup = _plan(cache, tags=("another",))
    assert followup.success, followup.error
    assert followup.planned_operation == "update"
    assert followup.beacon_id == result["beacon_id"]
    assert path.read_text(encoding="utf-8").count("# @beacon[") == 1
