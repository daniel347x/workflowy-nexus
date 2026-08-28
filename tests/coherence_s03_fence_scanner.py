"""S03 §11 permanent bypass/alias fence scanner (AST, production source).

Scans production Python source for cache-coherence bypasses and mutable-alias
violations.  The allowlist and boundary/consumer dispositions come from ONE
data source — ``tests/coherence_s03b_registry.json`` (H1/H2): the §6.4
loud-failure exception set and the §11 allowlist are one set in one place.

Rules enforced (each maps to a named violation class):

- ``attr_access``        — ``._nodes_export_cache`` / ``._nodes_export_cache_timestamp``
                           / ``._cache_view_publisher`` attribute access not covered by
                           the EXACT enclosing function's allowlist entry AND its
                           declared ``access_kind`` permission (S03-B audit A4.4/A4.5:
                           exact full dotted function identity, never final-name
                           equivalence; access_kind is enforced, never discarded).
- ``accessor_bypass``    — ``_get_nodes_export_cache_nodes(...)`` called outside the
                           allowlist in a function with no registry boundary
                           disposition.
- ``loader_bypass``      — ``load_nodes_by_id_from_cache(client-ish)`` old
                           self-loading form outside registry-dispositioned functions.
- ``mutable_alias``      — subscript assignment/deletion or mutating-method calls on a
                           name TAINTED from a cache view / snapshot / accessor /
                           export map — with taint propagated through simple name
                           aliases, subscripts, ``.get(...)`` container extraction,
                           awaited cached exports, and ``nodes_export``/``nodes_by_id``
                           attribute reads (A4.1).  Copy constructors
                           (``list()``/``dict()``/``copy()``/...) and plain
                           reassignment clear taint, so sanctioned private-copy
                           mutations stay clean.
- ``timestamp_selector`` — newest-timestamp snapshot selection
                           (``_find_latest_nodes_export_snapshot_path``) or direct
                           snapshot writes (``_save_nodes_export_cache_to_disk`` /
                           ``save_nodes_export_cache``) outside the S02 authority.
- ``unclassified_spawn`` — task-spawn forms in production scope not registered in
                           the registry's task-spawn dispositions: ``asyncio.create_task``
                           / ``loop.create_task`` / ``asyncio.ensure_future`` (A4.2:
                           including IMPORTED/ALIASED forms — ``from asyncio import
                           create_task``, ``import asyncio as aio``), loop-producing
                           expression spawns such as
                           ``asyncio.get_running_loop().create_task(...)`` (A4.3),
                           and project-level ``create_isolated_context_task(...)``
                           calls (A4.6: safe with respect to ContextVar isolation,
                           but still ledgered — a new site needs its H1 disposition).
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
ISOLATED_SPAWNER = "create_isolated_context_task"
LOOP_PRODUCERS = frozenset({"get_running_loop", "get_event_loop", "new_event_loop"})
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
# Copy constructors produce caller-owned containers: mutating the RESULT is
# the sanctioned COW/private-copy pattern, never a view mutation.
COPY_CONSTRUCTORS = frozenset(
    {"list", "dict", "set", "frozenset", "tuple", "sorted", "copy", "deepcopy"}
)

# A4.4 — machine-checkable permission atoms derived from the registry's
# ``access_kind`` vocabulary.  An allowlist entry clears ONLY the forbidden-
# attribute accesses its access_kind permits, at its EXACT function scope.
PERM_PUBLISHER_LOAD = "publisher_load"
PERM_PUBLISHER_STORE = "publisher_store"
PERM_ATTR_LOAD = "attribute_load"
PERM_ATTR_STORE = "attribute_store"
ACCESS_KIND_PERMISSIONS: dict[str, frozenset] = {
    "publisher_write": frozenset({PERM_PUBLISHER_LOAD, PERM_PUBLISHER_STORE}),
    "publisher_read": frozenset({PERM_PUBLISHER_LOAD}),
    "attribute_read": frozenset({PERM_ATTR_LOAD}),
    "attribute_write": frozenset({PERM_ATTR_LOAD, PERM_ATTR_STORE}),
    "cow_transform": frozenset({PERM_PUBLISHER_LOAD}),
    "accessor+snapshot_read": frozenset({PERM_PUBLISHER_LOAD, PERM_ATTR_LOAD}),
    "adoption_adapter": frozenset({PERM_PUBLISHER_LOAD}),
    "bootstrap_warmstart": frozenset({PERM_PUBLISHER_LOAD}),
    "epoch_publication": frozenset({PERM_PUBLISHER_LOAD}),
    "manifest_read": frozenset({PERM_PUBLISHER_LOAD}),
    "snapshot_capture": frozenset({PERM_PUBLISHER_LOAD}),
}


def _required_permission(attr: str, ctx: ast.expr_context) -> str:
    """The permission atom one forbidden-attribute access requires."""

    if attr == "_cache_view_publisher":
        return PERM_PUBLISHER_LOAD if isinstance(ctx, ast.Load) else PERM_PUBLISHER_STORE
    return PERM_ATTR_LOAD if isinstance(ctx, ast.Load) else PERM_ATTR_STORE


@dataclass(frozen=True)
class Violation:
    kind: str
    file: str
    line: int
    function: str
    detail: str


def load_registry(path: Path | None = None) -> dict:
    return json.loads((path or REGISTRY_PATH).read_text(encoding="utf-8"))


def _allowlist_entries(registry: dict) -> dict[tuple[str, str], frozenset]:
    """The H2 allowlist as ``{(repo-relative file, EXACT dotted function): permissions}``.

    A4.4/A4.5: entries are keyed by the EXACT full dotted function identity
    (class-nested, ``"WorkFlowyClientCore._cache_populated"``) — never by
    final-name equivalence — and carry the machine-checkable permission set
    derived from the registry's ``access_kind``.  An unknown ``access_kind``
    yields an EMPTY permission set (fail-closed: every forbidden access in
    that function then violates; the registry hygiene fence separately
    requires all kinds to belong to the known vocabulary).
    """

    out: dict[tuple[str, str], frozenset] = {}
    for entry in registry.get("allowlist", []):
        fname = str(entry.get("function") or "")
        # Strip display annotations like " (property)".
        exact = fname.split("(")[0].strip()
        permissions = ACCESS_KIND_PERMISSIONS.get(
            str(entry.get("access_kind") or ""), frozenset()
        )
        out[(str(entry.get("file") or ""), exact)] = permissions
    return out


def _allowlist_functions(registry: dict) -> set[tuple[str, str]]:
    """Back-compat view of the H2 allowlist as exact (file, function) keys."""

    return set(_allowlist_entries(registry))


class _ImportTable:
    """Per-file asyncio import analysis (A4.2).

    Tracks local names bound to the ``asyncio`` module, to its spawn
    functions, and to its loop producers — including aliased and
    from-imported forms (``import asyncio as aio``, ``from asyncio import
    create_task as ct``).  File-scoped by design: a fence that flags an
    unknown spawn form is fail-closed, and local shadowing of these exact
    names is vanishingly unlikely in production.
    """

    def __init__(self) -> None:
        self.asyncio_module_names: set[str] = {"asyncio"}
        self.asyncio_spawn_names: set[str] = set()
        self.asyncio_loop_producer_names: set[str] = set()


def _collect_imports(tree: ast.AST) -> _ImportTable:
    table = _ImportTable()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "asyncio":
                    table.asyncio_module_names.add(alias.asname or "asyncio")
        elif isinstance(node, ast.ImportFrom) and node.module == "asyncio":
            for alias in node.names:
                local = alias.asname or alias.name
                if alias.name in SPAWN_ATTRS:
                    table.asyncio_spawn_names.add(local)
                elif alias.name in LOOP_PRODUCERS:
                    table.asyncio_loop_producer_names.add(local)
                elif alias.name == "*":
                    # Star-import: conservatively treat canonical spawn/loop
                    # names as potentially asyncio-bound (fail-closed).
                    table.asyncio_spawn_names.update(SPAWN_ATTRS)
                    table.asyncio_loop_producer_names.update(LOOP_PRODUCERS)
    return table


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
    def __init__(
        self,
        rel: str,
        fn_map: dict[int, str],
        allow: dict[tuple[str, str], frozenset],
        dispo: set[tuple[str, str]],
        spawns: set[tuple[str, str]],
        imports: _ImportTable,
    ) -> None:
        self.rel = rel
        self.fn_map = fn_map
        self.allow = allow
        self.dispo = dispo
        self.spawns = spawns
        self.imports = imports
        self.violations: list[Violation] = []
        self.fn_stack: list[str] = []
        # name -> True for cache-tainted aliases in the current function
        self.alias_names: list[set[str]] = []

    # -- helpers ---------------------------------------------------------
    def _fn(self, lineno: int) -> str:
        return self.fn_map.get(lineno, "<module>")

    def _dispo_cleared(self, lineno: int) -> bool:
        fn = self._fn(lineno)
        if (self.rel, fn) in self.dispo:
            return True
        # Method entries: disposition match on the bare final name too (the
        # registry stores the full dotted path).
        short = fn.split(".")[-1]
        return (self.rel, short) in self.dispo

    def _allow_cleared(self, lineno: int, attr: str, ctx: ast.expr_context) -> bool:
        """A4.4/A4.5: exact dotted function match + access_kind permission.

        The allowlist NEVER matches by final-name equivalence: an entry for
        ``ClassA.method`` clears neither ``ClassB.method`` nor a nested
        closure ``other.method``, and an entry's permission set (derived
        from its declared ``access_kind``) must cover this access.
        """

        fn = self._fn(lineno)
        permissions = self.allow.get((self.rel, fn))
        if permissions is None:
            return False
        return _required_permission(attr, ctx) in permissions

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

    def _is_copy_expr(self, node: ast.AST) -> bool:
        """True for copy-constructor calls (``list(x)``/``dict(x)``/``copy(x)``…)."""
        while isinstance(node, ast.Await):
            node = node.value
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else (
                func.attr if isinstance(func, ast.Attribute) else ""
            )
            return name in COPY_CONSTRUCTORS
        return False

    def _is_tainted_expr(self, node: ast.AST) -> bool:
        """A4.1: cache-origin taint through aliases, subscripts, .get(), awaits."""
        while isinstance(node, ast.Await):
            node = node.value
        if self._is_cache_origin_expr(node):
            return True
        if isinstance(node, ast.Name):
            return node.id in self._current_aliases()
        if isinstance(node, ast.Subscript):
            # data["nodes"] where data is tainted -> the extracted container
            # is the view's own structure.
            return self._is_tainted_expr(node.value)
        if isinstance(node, ast.Call):
            func = node.func
            # Simple container extraction: tainted.get(...)
            if isinstance(func, ast.Attribute) and func.attr == "get":
                return self._is_tainted_expr(func.value)
            return False  # other calls (incl. copy constructors) break taint
        return False

    def _track_alias_assignment(self, targets: list[ast.expr], value: ast.AST) -> None:
        tainted = self._is_tainted_expr(value)
        for target in targets:
            if isinstance(target, ast.Name):
                if tainted:
                    self._current_aliases().add(target.id)
                else:
                    # Plain reassignment (or a copy constructor) clears taint.
                    self._current_aliases().discard(target.id)

    def _check_subscript_writes(self, targets: list[ast.expr], lineno: int, verb: str) -> None:
        for target in targets:
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id in self._current_aliases()
            ):
                self.violations.append(
                    Violation("mutable_alias", self.rel, lineno, self._fn(lineno),
                              f"{verb} on cache alias {target.value.id!r}")
                )

    def visit_Assign(self, node: ast.Assign) -> None:
        self._track_alias_assignment(node.targets, node.value)
        self._check_subscript_writes(node.targets, node.lineno, "subscript assignment")
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self._track_alias_assignment([node.target], node.value)
        self._check_subscript_writes([node.target], node.lineno, "subscript assignment")
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._check_subscript_writes([node.target], node.lineno, "augmented subscript assignment")
        self.generic_visit(node)

    def visit_Delete(self, node: ast.Delete) -> None:
        self._check_subscript_writes(node.targets, node.lineno, "del")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in FORBIDDEN_ATTRS and not self._allow_cleared(
            node.lineno, node.attr, node.ctx
        ):
            self.violations.append(
                Violation("attr_access", self.rel, node.lineno, self._fn(node.lineno),
                          f"forbidden attribute access .{node.attr} "
                          f"({type(node.ctx).__name__}; requires permission "
                          f"{_required_permission(node.attr, node.ctx)!r})")
            )
        self.generic_visit(node)

    def _is_spawn_form(self, func: ast.expr, name: str) -> bool:
        """A4.2/A4.3: is this create_task/ensure_future call an asyncio spawn?"""
        if isinstance(func, ast.Name):
            # from asyncio import create_task [as x]
            return name in self.imports.asyncio_spawn_names
        if not isinstance(func, ast.Attribute):
            return False
        owner = func.value
        if isinstance(owner, ast.Name):
            return (
                owner.id in self.imports.asyncio_module_names
                or owner.id == "loop"
            )
        if isinstance(owner, ast.Call):
            # Loop-producing expression: <loop-call>.create_task(...) (A4.3).
            inner = owner.func
            if isinstance(inner, ast.Attribute) and inner.attr in LOOP_PRODUCERS:
                base = inner.value
                if isinstance(base, ast.Name) and (
                    base.id in self.imports.asyncio_module_names
                    or base.id in self.imports.asyncio_loop_producer_names
                ):
                    return True
            elif isinstance(inner, ast.Name) and (
                inner.id in self.imports.asyncio_loop_producer_names
            ):
                return True
            # Conservative: ANY <call>.create_task() is an unknown spawn form
            # (fail-closed: it needs a registry disposition, never a free pass).
            return True
        return False

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        name = func.id if isinstance(func, ast.Name) else (
            func.attr if isinstance(func, ast.Attribute) else ""
        )
        lineno = node.lineno

        if name == ACCESSOR and (self.rel, self._fn(lineno)) not in self.allow and not self._dispo_cleared(lineno):
            self.violations.append(
                Violation("accessor_bypass", self.rel, lineno, self._fn(lineno),
                          "accessor call outside allowlist with no boundary disposition")
            )
        if name == LOADER and (
            self.rel, self._fn(lineno)
        ) not in self.allow and not self._dispo_cleared(lineno):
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
        if name in DIRECT_SNAPSHOT_WRITERS and (
            self.rel, self._fn(lineno)
        ) not in self.allow:
            self.violations.append(
                Violation("timestamp_selector", self.rel, lineno, self._fn(lineno),
                          f"direct snapshot writer {name} outside the S02 authority")
            )
        spawn_form = False
        if name in SPAWN_ATTRS:
            spawn_form = self._is_spawn_form(func, name)
        elif isinstance(func, ast.Name):
            # from asyncio import create_task [as x] — the call name is the
            # local ALIAS, never the canonical attr.
            spawn_form = name in self.imports.asyncio_spawn_names
        if spawn_form and not self._spawn_cleared(lineno):
            self.violations.append(
                Violation("unclassified_spawn", self.rel, lineno, self._fn(lineno),
                          f"unregistered task spawn {name}")
            )
        # A4.6: the isolated-context helper is ContextVar-safe, but every
        # site still needs its H1 disposition in the registry.
        if name == ISOLATED_SPAWNER and not self._spawn_cleared(lineno):
            self.violations.append(
                Violation("unclassified_spawn", self.rel, lineno, self._fn(lineno),
                          "unregistered create_isolated_context_task spawn")
            )
        # Mutating-method call on a tainted alias: X.append(...) etc.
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
        _allowlist_entries(registry),
        _disposition_functions(registry),
        _spawn_dispositions(registry),
        _collect_imports(tree),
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
