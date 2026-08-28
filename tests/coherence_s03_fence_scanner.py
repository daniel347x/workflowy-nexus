"""S03 §11 permanent bypass/alias fence scanner (AST, production source).

Scans production Python source for cache-coherence bypasses and mutable-alias
violations.  The allowlist and boundary/consumer dispositions come from ONE
data source — ``tests/coherence_s03b_registry.json`` (H1/H2): the §6.4
loud-failure exception set and the §11 allowlist are one set in one place.

Rules enforced (each maps to a named violation class):

- ``attr_access``        — ``._nodes_export_cache`` / ``._nodes_export_cache_timestamp``
                           / ``._cache_view_publisher`` attribute access outside the
                           function-scoped H2 allowlist.
- ``accessor_bypass``    — ``_get_nodes_export_cache_nodes(...)`` called outside the
                           allowlist in a function with no registry boundary
                           disposition.
- ``loader_bypass``      — ``load_nodes_by_id_from_cache(client-ish)`` old
                           self-loading form outside registry-dispositioned functions.
- ``mutable_alias``      — subscript assignment/deletion or mutating-method calls on a
                           name directly bound from a cache view / snapshot /
                           accessor / export map.
- ``timestamp_selector`` — newest-timestamp snapshot selection
                           (``_find_latest_nodes_export_snapshot_path``) or direct
                           snapshot writes (``_save_nodes_export_cache_to_disk`` /
                           ``save_nodes_export_cache``) outside the S02 authority.
- ``unclassified_spawn`` — ``asyncio.create_task`` / ``loop.create_task`` /
                           ``asyncio.ensure_future`` in production scope not
                           registered in the registry's task-spawn dispositions.
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "workflowy_mcp"
ROOT_MODULES = [
    REPO / "nexus_map_codebase.py",
    REPO / "beacon_obtain_code_snippet.py",
    REPO / "markdown_roundtrip.py",
    REPO / "glimpse_deploy_trampoline.py",
    REPO / "beacon_mutation_contract.py",
]
REGISTRY_PATH = REPO / "tests" / "coherence_s03b_registry.json"

FORBIDDEN_ATTRS = frozenset(
    {"_nodes_export_cache", "_nodes_export_cache_timestamp", "_cache_view_publisher"}
)
ACCESSOR = "_get_nodes_export_cache_nodes"
LOADER = "load_nodes_by_id_from_cache"
TIMESTAMP_SELECTORS = frozenset({"_find_latest_nodes_export_snapshot_path"})
DIRECT_SNAPSHOT_WRITERS = frozenset({"_save_nodes_export_cache_to_disk"})
SPAWN_ATTRS = frozenset({"create_task", "ensure_future"})
MUTATING_METHODS = frozenset(
    {"append", "extend", "insert", "update", "setdefault", "pop", "remove", "clear", "sort", "reverse"}
)
CACHE_ORIGIN_CALLS = frozenset(
    {
        "_get_nodes_export_cache_nodes",
        "load_nodes_by_id_from_cache",
        "export_nodes",
        "export_nodes_impl",
        "current_operation_cache",
        "capture_operation_cache",
        "pin_worker_operation_cache",
    }
)
VIEW_ATTRS = frozenset({"nodes_by_id", "nodes_export"})


@dataclass(frozen=True)
class Violation:
    kind: str
    file: str
    line: int
    function: str
    detail: str


def load_registry(path: Path | None = None) -> dict:
    return json.loads((path or REGISTRY_PATH).read_text(encoding="utf-8"))


def _allowlist_functions(registry: dict) -> set[tuple[str, str]]:
    """The H2 allowlist as (repo-relative file, function-name) pairs."""

    out: set[tuple[str, str]] = set()
    for entry in registry.get("allowlist", []):
        fname = str(entry.get("function") or "")
        # Function names may be dotted ("WorkFlowyClientCore._x (property)");
        # the enclosing-function match uses the final attribute name.
        base = fname.split("(")[0].strip().split(".")[-1]
        out.add((str(entry.get("file") or ""), base))
    return out


def _resolve_registry_file(parts: list[str]) -> tuple[str, str]:
    """Resolve a dotted registry key to (repo-relative file, dotted function).

    Keys mix path segments and class names (e.g.
    ``client.api_client_nexus.WorkFlowyClientNexus.resolve_node_handle``):
    the longest prefix that names a REAL file under ``src/workflowy_mcp``
    wins; the remainder is the function path.
    """

    for i in range(len(parts) - 1, 0, -1):
        candidate = "src/workflowy_mcp/" + "/".join(parts[:i]) + ".py"
        if (REPO / candidate).is_file():
            return candidate, ".".join(parts[i:])
    return "src/workflowy_mcp/" + "/".join(parts[:-1]) + ".py", parts[-1]


def _disposition_functions(registry: dict) -> set[tuple[str, str]]:
    """H1 consumer dispositions as (repo-relative file, function) pairs."""

    out: set[tuple[str, str]] = set()
    for key in registry.get("consumer_dispositions", {}):
        if "." not in key:
            continue
        parts = key.split(".")
        rel, fn = _resolve_registry_file(parts)
        out.add((rel, fn))
    return out


def _spawn_dispositions(registry: dict) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for key in registry.get("task_spawns", {}):
        file_part, _, fn_part = key.partition("::")
        fn = fn_part.split("(")[0].strip() if fn_part else ""
        out.add((file_part, fn))
    return out


class _FunctionMapper(ast.NodeVisitor):
    """Map every line to its enclosing function (innermost)."""

    def __init__(self) -> None:
        self.stack: list[str] = []
        self.map: dict[int, str] = {}

    def _visit_fn(self, node: ast.AST) -> None:
        name = getattr(node, "name", "<fn>")
        self.stack.append(name)
        for child in ast.iter_child_nodes(node):
            self.visit(child)
        self.stack.pop()

    visit_FunctionDef = _visit_fn
    visit_AsyncFunctionDef = _visit_fn
    visit_ClassDef = _visit_fn

    def generic_visit(self, node: ast.AST) -> None:
        lineno = getattr(node, "lineno", None)
        if lineno is not None and self.stack:
            self.map[lineno] = ".".join(self.stack)
        super().generic_visit(node)


class _FenceVisitor(ast.NodeVisitor):
    def __init__(self, rel: str, fn_map: dict[int, str], allow: set[tuple[str, str]], dispo: set[tuple[str, str]], spawns: set[tuple[str, str]]) -> None:
        self.rel = rel
        self.fn_map = fn_map
        self.allow = allow
        self.dispo = dispo
        self.spawns = spawns
        self.violations: list[Violation] = []
        self.fn_stack: list[str] = []
        # name -> True for direct cache-origin aliases in the current function
        self.alias_names: list[set[str]] = []

    # -- helpers ---------------------------------------------------------
    def _fn(self, lineno: int) -> str:
        return self.fn_map.get(lineno, "<module>")

    def _cleared(self, lineno: int, bucket: set[tuple[str, str]]) -> bool:
        fn = self._fn(lineno)
        if (self.rel, fn) in bucket:
            return True
        # Method entries: allow match on the bare final name too (the
        # registry stores the full dotted path).
        short = fn.split(".")[-1]
        return (self.rel, short) in bucket

    def _spawn_cleared(self, lineno: int) -> bool:
        fn = self._fn(lineno)
        if (self.rel, fn) in self.spawns:
            return True
        short = fn.split(".")[-1]
        if (self.rel, short) in self.spawns:
            return True
        # Spawn dispositions also carry helper annotations like
        # "lifespan(connect_to_broker spawn)" — match on the prefix fn.
        for file_part, fn_part in self.spawns:
            if file_part == self.rel and fn_part and fn_part.split("(")[0] in fn:
                return True
        return False

    # -- tracking --------------------------------------------------------
    def _visit_fn(self, node: ast.AST) -> None:
        name = getattr(node, "name", "<fn>")
        self.fn_stack.append(name)
        self.alias_names.append(set())
        for child in ast.iter_child_nodes(node):
            self.visit(child)
        self.alias_names.pop()
        self.fn_stack.pop()

    visit_FunctionDef = _visit_fn
    visit_AsyncFunctionDef = _visit_fn

    def _current_aliases(self) -> set[str]:
        return self.alias_names[-1] if self.alias_names else set()

    def _is_cache_origin_expr(self, node: ast.AST) -> bool:
        """True for direct cache-originating calls or view-structure attribute reads."""
        # Unwrap ``await`` so awaited client export/cache calls are caught too.
        while isinstance(node, ast.Await):
            node = node.value
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else (
                func.attr if isinstance(func, ast.Attribute) else ""
            )
            return name in CACHE_ORIGIN_CALLS
        if isinstance(node, ast.Attribute) and node.attr in VIEW_ATTRS:
            return True
        return False

    def visit_Assign(self, node: ast.Assign) -> None:
        # Track direct aliases: X = <cache-origin expr>
        if self._is_cache_origin_expr(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self._current_aliases().add(target.id)
        # Flag subscript writes on aliases: X[...] = ...
        for target in node.targets:
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id in self._current_aliases()
            ):
                self.violations.append(
                    Violation("mutable_alias", self.rel, node.lineno, self._fn(node.lineno),
                              f"subscript assignment on cache alias {target.value.id!r}")
                )
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None and self._is_cache_origin_expr(node.value):
            if isinstance(node.target, ast.Name):
                self._current_aliases().add(node.target.id)
        if (
            isinstance(node.target, ast.Subscript)
            and isinstance(node.target.value, ast.Name)
            and node.target.value.id in self._current_aliases()
        ):
            self.violations.append(
                Violation("mutable_alias", self.rel, node.lineno, self._fn(node.lineno),
                          f"subscript assignment on cache alias {node.target.value.id!r}")
            )
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if (
            isinstance(node.target, ast.Subscript)
            and isinstance(node.target.value, ast.Name)
            and node.target.value.id in self._current_aliases()
        ):
            self.violations.append(
                Violation("mutable_alias", self.rel, node.lineno, self._fn(node.lineno),
                          f"augmented subscript assignment on cache alias {node.target.value.id!r}")
            )
        self.generic_visit(node)

    def visit_Delete(self, node: ast.Delete) -> None:
        for target in node.targets:
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id in self._current_aliases()
            ):
                self.violations.append(
                    Violation("mutable_alias", self.rel, node.lineno, self._fn(node.lineno),
                              f"del on cache alias {target.value.id!r}")
                )
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in FORBIDDEN_ATTRS and not self._cleared(node.lineno, self.allow):
            self.violations.append(
                Violation("attr_access", self.rel, node.lineno, self._fn(node.lineno),
                          f"forbidden attribute access .{node.attr}")
            )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        name = func.id if isinstance(func, ast.Name) else (
            func.attr if isinstance(func, ast.Attribute) else ""
        )
        lineno = node.lineno

        if name == ACCESSOR and not self._cleared(lineno, self.allow) and not self._cleared(lineno, self.dispo):
            self.violations.append(
                Violation("accessor_bypass", self.rel, lineno, self._fn(lineno),
                          "accessor call outside allowlist with no boundary disposition")
            )
        if name == LOADER and not self._cleared(lineno, self.allow) and not self._cleared(lineno, self.dispo):
            arg_form = ""
            if node.args:
                first = node.args[0]
                if isinstance(first, ast.Name):
                    arg_form = first.id
                elif isinstance(first, ast.Call) and isinstance(first.func, ast.Name):
                    arg_form = f"{first.func.id}()"
                elif isinstance(first, ast.Attribute):
                    arg_form = f"self.{first.attr}" if isinstance(first.value, ast.Name) else "attr"
            if arg_form in {"client", "self", "get_client()", "_client"}:
                self.violations.append(
                    Violation("loader_bypass", self.rel, lineno, self._fn(lineno),
                              f"old self-loading loader form load_nodes_by_id_from_cache({arg_form})")
                )
        if name in TIMESTAMP_SELECTORS:
            self.violations.append(
                Violation("timestamp_selector", self.rel, lineno, self._fn(lineno),
                          f"newest-timestamp snapshot selector {name}")
            )
        if name in DIRECT_SNAPSHOT_WRITERS and not self._cleared(lineno, self.allow):
            self.violations.append(
                Violation("timestamp_selector", self.rel, lineno, self._fn(lineno),
                          f"direct snapshot writer {name} outside the S02 authority")
            )
        if name in SPAWN_ATTRS:
            # The isolated-context helper itself and same-operation subtask
            # forms are classified in the registry; everything else fails.
            owner = ""
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                owner = func.value.id
            if name == "ensure_future" or owner in {"asyncio", "loop"}:
                if not self._spawn_cleared(lineno):
                    self.violations.append(
                        Violation("unclassified_spawn", self.rel, lineno, self._fn(lineno),
                                  f"unregistered task spawn {owner}.{name}")
                    )
        # Mutating-method call on an alias: X.append(...) etc.
        if (
            isinstance(func, ast.Attribute)
            and func.attr in MUTATING_METHODS
            and isinstance(func.value, ast.Name)
            and func.value.id in self._current_aliases()
        ):
            self.violations.append(
                Violation("mutable_alias", self.rel, lineno, self._fn(lineno),
                          f"mutating method {func.attr} on cache alias {func.value.id!r}")
            )
        self.generic_visit(node)


def production_files() -> list[Path]:
    files = [p for p in SRC.rglob("*.py") if p.is_file()]
    files.extend(p for p in ROOT_MODULES if p.is_file())
    return files


def scan_source(rel: str, text: str, registry: dict) -> list[Violation]:
    tree = ast.parse(text, filename=rel)
    mapper = _FunctionMapper()
    mapper.visit(tree)
    visitor = _FenceVisitor(
        rel,
        mapper.map,
        _allowlist_functions(registry),
        _disposition_functions(registry),
        _spawn_dispositions(registry),
    )
    visitor.visit(tree)
    return visitor.violations


def scan_production(registry: dict | None = None) -> list[Violation]:
    registry = registry or load_registry()
    violations: list[Violation] = []
    for path in production_files():
        rel = str(path.relative_to(REPO)).replace("\\", "/")
        violations.extend(scan_source(rel, path.read_text(encoding="utf-8"), registry))
    return violations
