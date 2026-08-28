"""S03 §11 permanent bypass/alias fences (the S03-B2 gate-(c) scanner suite).

Permanent AST-style fences (the proven mutating-HTTP-fence pattern), never
one-time audit scripts.  Data source: ``tests/coherence_s03b_registry.json``
(H1 dispositions + H2 closed allowlist — ONE set in ONE place).  Scanner:
``tests/coherence_s03_fence_scanner.py``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from coherence_s03_fence_scanner import (
    REPO,
    load_registry,
    production_files,
    scan_production,
    scan_source,
)

REGISTRY = load_registry()


def _kinds(violations):
    return {v.kind for v in violations}


# ---------------------------------------------------------------------------
# Production scan: zero bypasses
# ---------------------------------------------------------------------------


def test_production_scan_has_zero_violations() -> None:
    violations = scan_production(REGISTRY)
    assert violations == [], (
        "S03 §11 fence violations in production source:\n"
        + "\n".join(
            f"  {v.kind} {v.file}:{v.line} {v.function} — {v.detail}"
            for v in violations
        )
    )


# ---------------------------------------------------------------------------
# Injected fixtures: every violation class is detected
# ---------------------------------------------------------------------------

_CLEAN_FUNCTION = """
def helper(client):
    nodes = client._get_nodes_export_cache_nodes()
    return nodes
"""


def test_injected_attr_access_detected() -> None:
    src = """
def f(self):
    return self._nodes_export_cache
"""
    violations = scan_source("src/workflowy_mcp/fake_mod.py", src, REGISTRY)
    assert "attr_access" in _kinds(violations)


def test_injected_publisher_access_detected() -> None:
    src = """
def f(self):
    return self._cache_view_publisher.capture()
"""
    violations = scan_source("src/workflowy_mcp/fake_mod.py", src, REGISTRY)
    assert "attr_access" in _kinds(violations)


def test_injected_timestamp_property_access_detected() -> None:
    src = """
def f(self):
    return self._nodes_export_cache_timestamp
"""
    violations = scan_source("src/workflowy_mcp/fake_mod.py", src, REGISTRY)
    assert "attr_access" in _kinds(violations)


def test_injected_accessor_bypass_detected() -> None:
    violations = scan_source("src/workflowy_mcp/fake_mod.py", _CLEAN_FUNCTION, REGISTRY)
    assert "accessor_bypass" in _kinds(violations)


def test_injected_loader_bypass_detected() -> None:
    src = """
from somewhere import load_nodes_by_id_from_cache

def helper(client):
    return load_nodes_by_id_from_cache(client)
"""
    violations = scan_source("src/workflowy_mcp/fake_mod.py", src, REGISTRY)
    assert "loader_bypass" in _kinds(violations)


def test_injected_loader_map_form_is_clean() -> None:
    src = """
from somewhere import load_nodes_by_id_from_cache

def helper(nodes_by_id):
    return load_nodes_by_id_from_cache(nodes_by_id)
"""
    violations = scan_source("src/workflowy_mcp/fake_mod.py", src, REGISTRY)
    assert "loader_bypass" not in _kinds(violations)


@pytest.mark.parametrize(
    "mutation",
    [
        "nodes[0] = {}",
        "nodes[0] += 1",
        "del nodes[0]",
        "nodes.append({})",
        "nodes.extend([])",
        "nodes.insert(0, {})",
        "nodes.update({})",
        "nodes.setdefault('k', {})",
        "nodes.pop()",
        "nodes.remove(0)",
        "nodes.clear()",
        "nodes.sort()",
        "nodes.reverse()",
    ],
)
def test_injected_mutable_alias_detected(mutation: str) -> None:
    src = f"""
def helper(client):
    nodes = client._get_nodes_export_cache_nodes()
    {mutation}
    return nodes
"""
    violations = scan_source("src/workflowy_mcp/fake_mod.py", src, REGISTRY)
    assert "mutable_alias" in _kinds(violations), f"undetected: {mutation}"


def test_mutation_of_copied_containers_is_clean() -> None:
    src = """
def helper(view):
    working = dict(view.nodes_export)
    working["nodes"] = []
    working["nodes"].append({})
    return working
"""
    violations = scan_source("src/workflowy_mcp/fake_mod.py", src, REGISTRY)
    assert "mutable_alias" not in _kinds(violations)


def test_injected_view_attr_alias_mutation_detected() -> None:
    src = """
def helper(snapshot):
    mapping = snapshot.nodes_by_id
    mapping["x"] = {}
    return mapping
"""
    violations = scan_source("src/workflowy_mcp/fake_mod.py", src, REGISTRY)
    assert "mutable_alias" in _kinds(violations)


def test_injected_export_alias_mutation_detected() -> None:
    src = """
async def helper(client):
    data = await client.export_nodes(use_cache=True)
    data["nodes"] = []
    return data
"""
    violations = scan_source("src/workflowy_mcp/fake_mod.py", src, REGISTRY)
    assert "mutable_alias" in _kinds(violations)


def test_injected_timestamp_selector_detected() -> None:
    src = """
def f():
    return _find_latest_nodes_export_snapshot_path("/tmp")
"""
    violations = scan_source("src/workflowy_mcp/fake_mod.py", src, REGISTRY)
    assert "timestamp_selector" in _kinds(violations)


def test_injected_direct_snapshot_writer_detected() -> None:
    src = """
def f(payload):
    return _save_nodes_export_cache_to_disk(payload)
"""
    violations = scan_source("src/workflowy_mcp/fake_mod.py", src, REGISTRY)
    assert "timestamp_selector" in _kinds(violations)


def test_injected_unclassified_spawn_detected() -> None:
    src = """
import asyncio

def f(coro):
    return asyncio.create_task(coro())
"""
    violations = scan_source("src/workflowy_mcp/fake_mod.py", src, REGISTRY)
    assert "unclassified_spawn" in _kinds(violations)


def test_isolated_context_spawn_is_clean() -> None:
    src = """
def f(coro):
    return create_isolated_context_task(coro())
"""
    violations = scan_source("src/workflowy_mcp/fake_mod.py", src, REGISTRY)
    assert "unclassified_spawn" not in _kinds(violations)


# ---------------------------------------------------------------------------
# Registry hygiene: H2 closed function-scoped allowlist
# ---------------------------------------------------------------------------

_S06_DELETED = {
    "_collect_notes_salvage_context_for_file",
    "_restore_notes_for_file",
    "_stash_notes_node",
    "_is_notes_name",
    "NotesSalvageContext",
    "nexus_weave_enchanted",
    "bulk_import_from_file",
    "update_jewel_with_uuid",
    "_is_salvageable_notes_delete_guard",
}


def test_allowlist_is_function_scoped_and_closed() -> None:
    entries = REGISTRY.get("allowlist", [])
    assert entries, "the H2 allowlist must exist and be explicit"
    required = {"file", "function", "access_kind", "reason", "retirement_session"}
    for entry in entries:
        assert required.issubset(set(entry)), f"allowlist entry missing keys: {entry}"
        fname = str(entry["function"]).strip()
        # Function-scoped: a bare filename or a bare dotted module (no symbol)
        # is a broad-file bypass (S06 carry-forward item 2).
        assert not fname.endswith(".py"), f"broad file-level exemption: {entry}"
        assert ":" not in str(entry["file"]), "allowlist file must be a plain path"
        assert all(
            deleted not in fname and deleted not in str(entry.get("reason", ""))
            for deleted in _S06_DELETED
        ), f"allowlist references an S06-deleted symbol: {entry}"
        assert str(entry["reason"]).strip(), f"allowlist entry needs a reason: {entry}"
        assert str(entry["retirement_session"]).strip(), (
            f"allowlist entry needs a retirement session: {entry}"
        )


def test_allowlist_entries_reference_real_files_and_functions() -> None:
    import ast as _ast

    for entry in REGISTRY["allowlist"]:
        path = REPO / entry["file"]
        assert path.is_file(), f"allowlist file missing: {entry}"
        base = str(entry["function"]).split("(")[0].strip().split(".")[-1]
        tree = _ast.parse(path.read_text(encoding="utf-8"))
        names = {
            getattr(node, "name", None)
            for node in _ast.walk(tree)
            if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef))
        }
        assert base in names, f"allowlist function not found: {entry}"


# ---------------------------------------------------------------------------
# Registry completeness: every production consumer site is registered
# ---------------------------------------------------------------------------


def _enclosing_map(path: Path) -> dict[int, str]:
    import ast as _ast

    tree = _ast.parse(path.read_text(encoding="utf-8"))
    mapper: dict[int, str] = {}

    class V(_ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list[str] = []

        def _fn(self, node):
            self.stack.append(getattr(node, "name", "<fn>"))
            for child in _ast.iter_child_nodes(node):
                self.visit(child)
            self.stack.pop()

        visit_FunctionDef = _fn
        visit_AsyncFunctionDef = _fn
        visit_ClassDef = _fn

        def generic_visit(self, node):
            lineno = getattr(node, "lineno", None)
            if lineno is not None and self.stack:
                mapper[lineno] = ".".join(self.stack)
            super().generic_visit(node)

    V().visit(tree)
    return mapper


def test_every_accessor_callsite_is_registered() -> None:
    """A NEW direct accessor consumer without a registry disposition fails CI."""

    import ast as _ast

    from coherence_s03_fence_scanner import (
        _allowlist_functions,
        _disposition_functions,
    )

    allow = _allowlist_functions(REGISTRY)
    dispo = _disposition_functions(REGISTRY)
    unregistered: list[str] = []
    for path in production_files():
        rel = str(path.relative_to(REPO)).replace("\\", "/")
        tree = _ast.parse(path.read_text(encoding="utf-8"))
        fn_map = _enclosing_map(path)
        for node in _ast.walk(tree):
            if not isinstance(node, _ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, _ast.Name) else (
                func.attr if isinstance(func, _ast.Attribute) else ""
            )
            if name != "_get_nodes_export_cache_nodes":
                continue
            fn = fn_map.get(node.lineno, "<module>")
            if (rel, fn) in allow or (rel, fn) in dispo or (rel, fn.split(".")[-1]) in allow or (
                rel, fn.split(".")[-1]
            ) in dispo:
                continue
            unregistered.append(f"{rel}:{node.lineno} in {fn}")
    assert unregistered == [], (
        "accessor call sites without a registry disposition:\n" + "\n".join(unregistered)
    )


def test_every_production_task_spawn_is_registered() -> None:
    import ast as _ast

    from coherence_s03_fence_scanner import _spawn_dispositions

    spawns = _spawn_dispositions(REGISTRY)
    unregistered: list[str] = []
    for path in production_files():
        rel = str(path.relative_to(REPO)).replace("\\", "/")
        tree = _ast.parse(path.read_text(encoding="utf-8"))
        fn_map = _enclosing_map(path)
        for node in _ast.walk(tree):
            if not isinstance(node, _ast.Call):
                continue
            func = node.func
            if not (
                isinstance(func, _ast.Attribute)
                and func.attr in {"create_task", "ensure_future"}
                and isinstance(func.value, _ast.Name)
                and (func.attr == "ensure_future" or func.value.id in {"asyncio", "loop"})
            ):
                continue
            fn = fn_map.get(node.lineno, "<module>")
            cleared = (rel, fn) in spawns or (rel, fn.split(".")[-1]) in spawns
            if not cleared:
                for file_part, fn_part in spawns:
                    if file_part == rel and fn_part and fn_part.split("(")[0] in fn:
                        cleared = True
                        break
            if not cleared:
                unregistered.append(f"{rel}:{node.lineno} in {fn}")
    assert unregistered == [], (
        "task-spawn sites without a registry disposition (H5):\n" + "\n".join(unregistered)
    )


# ---------------------------------------------------------------------------
# Machine inventory artifact (regenerated and currency-locked)
# ---------------------------------------------------------------------------


def test_machine_inventory_artifact_is_current() -> None:
    """The machine-readable inventory exists and matches a fresh rebuild."""

    artifact = REPO / "tests" / "coherence_s03b_machine_inventory.json"
    assert artifact.is_file(), (
        "machine inventory missing — regenerate tests/coherence_s03b_machine_inventory.json"
    )
    checked_in = json.loads(artifact.read_text(encoding="utf-8"))
    assert checked_in == _build_machine_inventory(), (
        "machine inventory is stale — regenerate tests/coherence_s03b_machine_inventory.json"
    )


def _build_machine_inventory() -> dict:
    """The §11 machine inventory: allowlist + dispositions + scan summary."""

    import ast as _ast

    from coherence_s03_fence_scanner import (
        _allowlist_functions,
    )

    registry = REGISTRY
    accessor_sites: list[str] = []
    spawn_sites: list[str] = []
    for path in production_files():
        rel = str(path.relative_to(REPO)).replace("\\", "/")
        tree = _ast.parse(path.read_text(encoding="utf-8"))
        fn_map = _enclosing_map(path)
        for node in _ast.walk(tree):
            if not isinstance(node, _ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, _ast.Name) else (
                func.attr if isinstance(func, _ast.Attribute) else ""
            )
            if name == "_get_nodes_export_cache_nodes":
                accessor_sites.append(f"{rel}:{node.lineno}::{fn_map.get(node.lineno, '<module>')}")
            if (
                isinstance(func, _ast.Attribute)
                and func.attr in {"create_task", "ensure_future"}
                and isinstance(func.value, _ast.Name)
                and (func.attr == "ensure_future" or func.value.id in {"asyncio", "loop"})
            ):
                spawn_sites.append(f"{rel}:{node.lineno}::{fn_map.get(node.lineno, '<module>')}")
    return {
        "manifest": "S03-B machine inventory (§11) — boundary owners, H2 allowlist, consumer dispositions, accessor/spawn sites",
        "baseline_commit": "06cd024",
        "registry_file": "tests/coherence_s03b_registry.json",
        "allowlist_size": len(registry["allowlist"]),
        "allowlist": sorted(f"{f}::{fn}" for f, fn in _allowlist_functions(registry)),
        "consumer_dispositions": registry["consumer_dispositions"],
        "task_spawns": registry["task_spawns"],
        "ws_actions": registry["ws_actions"],
        "cache_free_operations": registry["mcp_dispatch"]["cache_free_operations"],
        "accessor_callsites": sorted(accessor_sites),
        "task_spawn_sites": sorted(spawn_sites),
    }
