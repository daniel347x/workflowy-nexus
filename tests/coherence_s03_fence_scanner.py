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
- ``account_construction`` — iteration, sorting or copying of a whole-account
                            cache container or carried facts outside the EXACT
                            function identities in the registry's I5 allowlist.
                            Uses this visitor's cache origins and assignment
                            tracking; an extent annotation distinguishes the
                            account from one fetched record or scoped query.
                            Copying clears mutation ownership, NOT this rule:
                            the copy itself is the forbidden work (DR-2/INV-19).

Limitation (W5/O3, recorded honestly): the taint analysis is per-function —
a published alias passed as an argument into another function is NOT tracked.
For construction, the permanent carried-index source-container meter is the
complement (CF-189); neither mechanism claims interprocedural taint analysis.
"""

from __future__ import annotations

import ast
import json
from contextlib import contextmanager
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
        # I5 / CF-188: these adapters borrow the pinned map, never a private copy.
        "_anchor_cache_by_id",
        "_current_cache_by_id",
        "_resolve_generic_node_handle_with_cache",
        # I5 / CF-189(a): accessor facts are account-wide containers too. Only
        # their small queries are scoped; iterating the facts rebuilds the bug.
        "index_facts",
        "index_facts_async",
        "pinned_view",
        # The same exact-container proof, exposed as a borrowed map adapter.
        "map_for_pinned_nodes",
    }
)
VIEW_ATTRS = frozenset({"nodes_by_id", "nodes_export"})
# Copy constructors produce caller-owned containers.  SHALLOW copies
# (list/dict/set/...) own ONLY the outer container: descendant objects are
# retained by reference and remain published (mutating them is forbidden).
# DEEP copies own the whole graph (mutating anything is safe).
SHALLOW_COPY_CONSTRUCTORS = frozenset(
    {"list", "dict", "set", "frozenset", "tuple", "sorted", "copy"}
)
DEEP_COPY_CONSTRUCTORS = frozenset({"deepcopy"})
ACCOUNT_CONSUMERS = SHALLOW_COPY_CONSTRUCTORS | DEEP_COPY_CONSTRUCTORS | frozenset(
    {"sum", "any", "all", "min", "max", "update", "extend"}
)
ITERATOR_ADAPTERS = frozenset({"iter", "reversed", "enumerate", "filter", "map", "zip"})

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
    # W2c: ONE vocabulary entry granting BOTH attribute and publisher load —
    # never a silent inflation of plain ``attribute_read``'s meaning.
    "attribute_read+publisher_read": frozenset({PERM_ATTR_LOAD, PERM_PUBLISHER_LOAD}),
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


def _construction_allowlist(registry: dict) -> set[tuple[str, str]]:
    """I5's separate permission: never grants any of the six S03 permissions.

    Exact file + full dotted function only, without nested-scope inheritance or
    display-annotation stripping. Hygiene tests require live function identities
    and a contract-site reason for every entry in the ONE registry.
    """
    return {
        (entry.get("file", ""), entry.get("function", ""))
        for entry in registry.get("account_construction_allowlist", [])
    }


def _classify_spawn_call(node: ast.Call, imports: _ImportTable) -> str | None:
    """ONE shared spawn-form predicate (R4 + R3.3 single source of truth).

    Returns the spawn form label (``create_task`` / ``ensure_future`` /
    ``create_isolated_context_task``) or None.  Posture:

    - ANY attribute-call ``.<create_task|ensure_future>(...)`` is a spawn
      form, whatever the owner (``asyncio.``, ``loop.``, ``self._loop.``,
      ``tg.``, ``factory().``): H5 closure is fail-closed, and a non-asyncio
      project object with a coincidentally named method registers its
      disposition instead of bypassing the fence (R4 preferred option).
    - A bare-name call is a spawn only when import analysis binds it to
      asyncio (``from asyncio import create_task [as x]``); a project-local
      same-named helper with no asyncio binding is never misflagged.
    - ``create_isolated_context_task`` is ContextVar-safe but still
      ledgered (A4.6).
    """

    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr in SPAWN_ATTRS:
            return func.attr
        if func.attr == ISOLATED_SPAWNER:
            return ISOLATED_SPAWNER
        return None
    if isinstance(func, ast.Name):
        if func.id in imports.asyncio_spawn_names:
            return func.id
        if func.id == ISOLATED_SPAWNER:
            return ISOLATED_SPAWNER
    return None


def _identity_cleared(rel: str, fn: str, entries) -> bool:
    """THE ONE shared exact-or-genuine-nested identity-clearing rule
    (W3/W4/R2-2 — single-sourced for every registry-clearing consumer).

    Clears ONLY on an exact dotted function match or genuine nested scope
    beneath a registered function (``fn == registered`` or
    ``fn.startswith(registered + ".")``) — never by bare-final-name or
    substring borrowing (``websocket_handler_evil`` and ``class Evil: def
    websocket_handler`` are NOT the registered ``websocket_handler``).
    Entries are ``(repo_relative_file, registered_dotted_function)`` pairs.
    """

    for entry_rel, registered in entries:
        if entry_rel != rel or not registered:
            continue
        if fn == registered or fn.startswith(registered + "."):
            return True
    return False


def _spawn_site_cleared(rel: str, fn: str, spawns: set[tuple[str, str]]) -> bool:
    """ONE shared registry-clearing predicate for spawn sites — the
    exact-or-genuine-nested identity rule (W4/R2-2), single-sourced through
    ``_identity_cleared``.  Registry-side annotation stripping happens in
    ``_spawn_dispositions``."""

    return _identity_cleared(rel, fn, spawns)


def collect_spawn_sites(rel: str, text: str) -> list[tuple[int, str, str]]:
    """Enumerate every spawn-form call site in one source file as
    ``(line, enclosing_function, form)`` — the shared census used by the
    registry-completeness fence and the machine inventory (R3.3)."""

    tree = ast.parse(text, filename=rel)
    mapper = _FunctionMapper()
    mapper.visit(tree)
    imports = _collect_imports(tree)
    sites: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            form = _classify_spawn_call(node, imports)
            if form is not None:
                sites.append((node.lineno, mapper.map.get(node.lineno, "<module>"), form))
    return sites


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
        self.cache_origin_aliases: dict[str, str] = {}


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
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in CACHE_ORIGIN_CALLS:
                    table.cache_origin_aliases[alias.asname or alias.name] = alias.name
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
        construction_allow: set[tuple[str, str]],
    ) -> None:
        self.rel = rel
        self.fn_map = fn_map
        self.allow = allow
        self.dispo = dispo
        self.spawns = spawns
        self.imports = imports
        self.construction_allow = construction_allow
        self.violations: list[Violation] = []
        self.fn_stack: list[str] = []
        # Per-function taint scopes (R1 three-state model):
        # - ``alias_names``: PUBLISHED containers (view-owned — structural
        #   AND descendant mutations are forbidden);
        # - ``shallow_names``: OWNED shallow-copy outer containers whose
        #   descendants are retained published references (outer structural
        #   mutation safe; descendant mutation forbidden);
        # - ``owned_subscripts``: ``name -> {constant keys}`` overridden with
        #   owned values (the H4 ``working["nodes"] = list(...)`` shape), so
        #   deeper writes through an overridden key read as owned.
        self.alias_names: list[set[str]] = []
        self.shallow_names: list[set[str]] = []
        self.owned_subscripts: list[dict[str, set]] = []
        # Extent is an annotation on the SAME per-function cache-taint flow,
        # not a second scanner. Mutation ownership above is deliberately kept:
        # a copied outer container is owned but its account-sized construction
        # must still be reported. Shapes: account, export envelope, view,
        # snapshot, or the generic resolver's (id, pinned-map) tuple.
        self.account_shapes: list[dict[str, str]] = []
        self.identity_proofs: list[dict[str, set[str]]] = []
        self.account_dependencies: list[dict[str, set[str]]] = []
        self.private_sources: list[set[str]] = []

    # -- helpers ---------------------------------------------------------
    def _fn(self, lineno: int) -> str:
        return self.fn_map.get(lineno, "<module>")

    def _dispo_cleared(self, lineno: int) -> bool:
        """W3 (exact-identity clearing): a consumer call clears ONLY on an
        exact dotted function match or genuine nested scope beneath a
        registered function — never by bare-final-name borrowing (a
        same-named method on another class is NOT the dispositioned
        function).  Single-sourced through ``_identity_cleared`` (R2-2)."""

        return _identity_cleared(self.rel, self._fn(lineno), self.dispo)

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
        return _spawn_site_cleared(self.rel, self._fn(lineno), self.spawns)

    # -- tracking --------------------------------------------------------
    def _visit_fn(self, node: ast.AST) -> None:
        name = getattr(node, "name", "<fn>")
        self.fn_stack.append(name)
        self.alias_names.append(set())
        self.shallow_names.append(set())
        self.owned_subscripts.append({})
        self.account_shapes.append({})
        self.identity_proofs.append({})
        self.account_dependencies.append({})
        self.private_sources.append(set())
        for child in ast.iter_child_nodes(node):
            self.visit(child)
        self.owned_subscripts.pop()
        self.account_shapes.pop()
        self.identity_proofs.pop()
        self.account_dependencies.pop()
        self.private_sources.pop()
        self.shallow_names.pop()
        self.alias_names.pop()
        self.fn_stack.pop()

    visit_FunctionDef = _visit_fn
    visit_AsyncFunctionDef = _visit_fn

    def _current_aliases(self) -> set[str]:
        return self.alias_names[-1] if self.alias_names else set()

    def _current_shallow(self) -> set[str]:
        return self.shallow_names[-1] if self.shallow_names else set()

    def _current_owned_subscripts(self) -> dict[str, set]:
        return self.owned_subscripts[-1] if self.owned_subscripts else {}

    def _current_account_shapes(self) -> dict[str, str]:
        return self.account_shapes[-1] if self.account_shapes else {}

    def _cache_call_name(self, node: ast.Call) -> str:
        func = node.func
        if isinstance(func, ast.Name):
            return self.imports.cache_origin_aliases.get(func.id, func.id)
        return func.attr if isinstance(func, ast.Attribute) else ""

    def _proof_sources(self, node: ast.AST) -> set[str]:
        """Operands of the one exact-container proof, including its map adapter.

        A None result means that operand is private, not the pinned account.
        The explicit-view conditional is the landed CI-WORKER convention:
        omitted proves here; a handed None means private data. A wrong operand
        passed by another function is the meter's interprocedural witness.
        """
        if isinstance(node, ast.Name):
            return self.identity_proofs[-1].get(node.id, set()) if self.identity_proofs else set()
        if isinstance(node, ast.Call):
            name = self._cache_call_name(node)
            if name in {"pinned_view", "map_for_pinned_nodes"} and node.args:
                return {ast.dump(node.args[0], include_attributes=False)}
        if isinstance(node, ast.Attribute) and node.attr == "nodes_by_id":
            return self._proof_sources(node.value)
        if isinstance(node, ast.IfExp):
            # Only proof-derived values/None (or the handed view operand) keep
            # a proof binding; arbitrary calls never confer one.
            sources = self._proof_sources(node.body) | self._proof_sources(node.orelse)
            branches = (node.body, node.orelse)
            if sources and all(self._proof_sources(value) or isinstance(value, ast.Name)
                               or (isinstance(value, ast.Constant) and value.value is None)
                               for value in branches):
                return sources
        return set()

    def _private_branch_sources(self, test: ast.AST, *, truth: bool) -> set[str]:
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            return self._private_branch_sources(test.operand, truth=not truth)
        if isinstance(test, ast.Compare) and len(test.ops) == len(test.comparators) == 1:
            left, right = test.left, test.comparators[0]
            if isinstance(left, ast.Constant) and left.value is None:
                left, right = right, left
            if isinstance(right, ast.Constant) and right.value is None:
                op = test.ops[0]
                if (isinstance(op, ast.Is) and truth) or (isinstance(op, ast.IsNot) and not truth):
                    return self._proof_sources(left)
        return set()

    def _extent_sources(self, node: ast.AST) -> set[str]:
        """Keep a fact alias tied to the operand whose identity proved its view.

        This preserves branch correlation: a directory built in the pinned arm
        must not taint a different private directory assigned in the other arm.
        It never proves a new identity or follows a call into another function.
        """
        while isinstance(node, ast.Await):
            node = node.value
        if isinstance(node, ast.Name):
            return self.account_dependencies[-1].get(node.id, set()) if self.account_dependencies else set()
        if isinstance(node, ast.Attribute):
            return self._proof_sources(node.value) | self._extent_sources(node.value)
        if isinstance(node, ast.Call):
            name = self._cache_call_name(node)
            if name in {"index_facts", "index_facts_async"} and node.args:
                return self._proof_sources(node.args[0])
            if isinstance(node.func, ast.Attribute):
                return self._extent_sources(node.func.value)
            if name in SHALLOW_COPY_CONSTRUCTORS | DEEP_COPY_CONSTRUCTORS | ITERATOR_ADAPTERS:
                return set().union(*(self._extent_sources(arg) for arg in node.args))
        if isinstance(node, ast.IfExp):
            return self._extent_sources(node.body) | self._extent_sources(node.orelse)
        if isinstance(node, ast.BoolOp):
            return set().union(*(self._extent_sources(value) for value in node.values))
        return set()

    @contextmanager
    def _private_extent(self, sources: set[str]):
        if not self.private_sources:
            yield
            return
        previous = set(self.private_sources[-1])
        self.private_sources[-1].update(sources)
        try:
            yield
        finally:
            self.private_sources[-1] = previous

    def _account_shape(self, node: ast.AST, *, ignore_private_outer: bool = False) -> str | None:
        """Extent of the existing cache taint, before a construction consumes it.

        Known envelope extraction preserves account extent; a record lookup or
        an accessor's scoped method does not. Unknown calls/parameters retain
        the scanner's documented per-function limit. No inference from a name
        like ``nodes`` or from a function's final-name allowlist equivalence.
        """
        while isinstance(node, ast.Await):
            node = node.value
        if (not ignore_private_outer and self.private_sources and self.private_sources[-1]
                and ast.dump(node, include_attributes=False) in self.private_sources[-1]):
            return None
        if (not ignore_private_outer and self.private_sources and self.private_sources[-1]
                and self._extent_sources(node) & self.private_sources[-1]):
            return None
        if isinstance(node, ast.Name):
            return self._current_account_shapes().get(node.id)
        if isinstance(node, ast.Attribute):
            if node.attr in VIEW_ATTRS:
                return "export" if node.attr == "nodes_export" else "account"
            base = self._account_shape(node.value)
            if node.attr == "view" and base == "snapshot":
                return "view"
            return "account" if base == "account" else None
        if isinstance(node, ast.Subscript):
            if isinstance(node.slice, ast.Slice) and node.slice.lower is None and node.slice.upper is None:
                return self._account_shape(node.value)
            # A private export ENVELOPE may still borrow the pinned row list.
            # Failing pinned_view(envelope) proves only its outer identity,
            # never that envelope['nodes'] is private (CF-189 shallow-copy case).
            base = self._account_shape(node.value, ignore_private_outer=True)
            key = node.slice.value if isinstance(node.slice, ast.Constant) else None
            if base == "export" and key == "nodes":
                return "account"
            if base == "resolved_map" and key == 1:
                return "account"
            return None  # one record, cell or child bucket is not the account
        if isinstance(node, ast.BoolOp):
            return next((shape for value in node.values
                         if (shape := self._account_shape(value))), None)
        if isinstance(node, ast.IfExp):
            with self._private_extent(self._private_branch_sources(node.test, truth=True)):
                body = self._account_shape(node.body)
            with self._private_extent(self._private_branch_sources(node.test, truth=False)):
                otherwise = self._account_shape(node.orelse)
            return body or otherwise
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.BitOr)):
            return self._account_shape(node.left) or self._account_shape(node.right)
        if not isinstance(node, ast.Call):
            return None
        func = node.func
        name = self._cache_call_name(node)
        if self._is_cache_origin_expr(node):
            if name in {"export_nodes", "export_nodes_impl"}:
                # An explicitly scoped export is already answer-sized. The
                # client's method takes node_id first; export_nodes_impl takes
                # client first, then node_id. Unspecified/None is whole-vault.
                position = 1 if name == "export_nodes_impl" else 0
                scope = next((kw.value for kw in node.keywords if kw.arg == "node_id"),
                             node.args[position] if len(node.args) > position else None)
                if scope is not None and not (isinstance(scope, ast.Constant) and scope.value is None):
                    return None
                return "export"
            if name in {"current_operation_cache", "capture_operation_cache"}:
                return "snapshot"
            if name == "pinned_view":
                return "view"
            if name == "_resolve_generic_node_handle_with_cache":
                return "resolved_map"
            return "account"
        if isinstance(func, ast.Attribute):
            receiver = self._account_shape(func.value)
            if func.attr == "get" and node.args:
                key = node.args[0]
                raw_receiver = self._account_shape(func.value, ignore_private_outer=True)
                if raw_receiver == "export" and isinstance(key, ast.Constant) and key.value == "nodes":
                    return "account"
                return None
            if func.attr in {"keys", "items", "values", "__iter__"}:
                # Includes explicit base-class bypasses, e.g. dict.values(map)
                # and list.__iter__(rows), which evade Python meter overrides.
                return receiver or next((self._account_shape(arg) for arg in node.args
                                         if self._account_shape(arg)), None)
            if func.attr == "copy":
                return receiver or (self._account_shape(node.args[0]) if node.args else None)
        if name in SHALLOW_COPY_CONSTRUCTORS | DEEP_COPY_CONSTRUCTORS | ITERATOR_ADAPTERS:
            return next((shape for arg in node.args if (shape := self._account_shape(arg))), None)
        if name == "range":
            for arg in node.args:
                if (isinstance(arg, ast.Call) and self._cache_call_name(arg) == "len"
                        and arg.args and self._account_shape(arg.args[0]) == "account"):
                    return "account"
        return None

    def _track_account_assignment(self, target: ast.expr, value: ast.AST) -> None:
        shapes = self._current_account_shapes()
        if isinstance(target, ast.Name):
            shape = self._account_shape(value)
            proof = self._proof_sources(value)
            dependencies = self._extent_sources(value)
            key = ast.dump(target, include_attributes=False).replace("ctx=Store()", "ctx=Load()")
            if self.private_sources:
                self.private_sources[-1].discard(key)
            if self.identity_proofs:
                # Rebinding an operand invalidates an earlier proof of that
                # operand. A new pinned map must not borrow its old privacy.
                self.identity_proofs[-1] = {
                    name: sources for name, sources in self.identity_proofs[-1].items()
                    if key not in sources
                }
            if self.account_dependencies:
                self.account_dependencies[-1] = {
                    name: sources for name, sources in self.account_dependencies[-1].items()
                    if key not in sources
                }
                if shape is not None and dependencies:
                    self.account_dependencies[-1][target.id] = dependencies
                else:
                    self.account_dependencies[-1].pop(target.id, None)
            if shape is None:
                shapes.pop(target.id, None)
            else:
                shapes[target.id] = shape
            if self.identity_proofs:
                if proof:
                    self.identity_proofs[-1][target.id] = proof
                else:
                    self.identity_proofs[-1].pop(target.id, None)
        elif isinstance(target, (ast.Tuple, ast.List)):
            if self._account_shape(value) == "resolved_map" and len(target.elts) == 2:
                for index, elt in enumerate(target.elts):
                    if isinstance(elt, ast.Name):
                        if index == 1:
                            shapes[elt.id] = "account"
                        else:
                            shapes.pop(elt.id, None)
            elif isinstance(value, (ast.Tuple, ast.List)):
                for elt, item in zip(target.elts, value.elts):
                    self._track_account_assignment(elt, item)

    def _check_account_construction(self, expression: ast.AST, lineno: int, operation: str) -> None:
        if (self.rel, self._fn(lineno)) in self.construction_allow:
            return
        # An export envelope has a bounded handful of metadata keys; copying
        # that outer dict is NOT an account-sized copy. Its borrowed 'nodes'
        # list remains tainted and is checked wherever it is consumed.
        if self._account_shape(expression) == "account":
            self.violations.append(Violation(
                "account_construction", self.rel, lineno, self._fn(lineno),
                f"{operation} over whole-account cache-derived container (DR-2 / INV-19)",
            ))

    def visit_For(self, node: ast.For) -> None:
        self._check_account_construction(node.iter, node.lineno, "iteration")
        self.generic_visit(node)

    visit_AsyncFor = visit_For

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self.visit(node.test)
        with self._private_extent(self._private_branch_sources(node.test, truth=True)):
            self.visit(node.body)
        with self._private_extent(self._private_branch_sources(node.test, truth=False)):
            self.visit(node.orelse)

    def visit_If(self, node: ast.If) -> None:
        """Keep None-proof fallback branches private without allowlisting readers.

        Only the construction extent is branch-sensitive. The six S03 rules'
        existing ownership/permission handling is unchanged. Joining paths is
        conservative: an account value on either continuing path remains one.
        """
        if not self.account_shapes:
            self.generic_visit(node)
            return
        self.visit(node.test)
        initial = (dict(self.account_shapes[-1]), dict(self.identity_proofs[-1]),
                   dict(self.account_dependencies[-1]), set(self.private_sources[-1]))
        outcomes = []
        for truth, statements in ((True, node.body), (False, node.orelse)):
            self.account_shapes[-1] = dict(initial[0])
            self.identity_proofs[-1] = dict(initial[1])
            self.account_dependencies[-1] = dict(initial[2])
            self.private_sources[-1] = initial[3] | self._private_branch_sources(node.test, truth=truth)
            for statement in statements:
                self.visit(statement)
            if not statements or not isinstance(statements[-1], (ast.Return, ast.Raise)):
                outcomes.append((dict(self.account_shapes[-1]), dict(self.identity_proofs[-1]),
                                 dict(self.account_dependencies[-1]), set(self.private_sources[-1])))
        if not outcomes:
            outcomes = [initial]
        shapes, proofs, dependencies, private = outcomes[0]
        for other_shapes, other_proofs, other_dependencies, other_private in outcomes[1:]:
            dependencies = {
                name: (dependencies.get(name, set()) & other_dependencies.get(name, set())
                       if name in shapes and name in other_shapes else
                       dependencies.get(name, set()) | other_dependencies.get(name, set()))
                for name in shapes.keys() | other_shapes.keys()
            }
            shapes.update(other_shapes)
            proofs = {name: sources for name, sources in proofs.items()
                      if other_proofs.get(name) == sources}
            private &= other_private
        self.account_shapes[-1], self.identity_proofs[-1] = shapes, proofs
        self.account_dependencies[-1], self.private_sources[-1] = dependencies, private

    def visit_comprehension(self, node: ast.comprehension) -> None:
        self._check_account_construction(node.iter, node.iter.lineno, "comprehension")
        self.generic_visit(node)

    def visit_Starred(self, node: ast.Starred) -> None:
        if isinstance(node.ctx, ast.Load):
            self._check_account_construction(node.value, node.lineno, "starred copy/unpack")
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        for key, value in zip(node.keys, node.values):
            if key is None:
                self._check_account_construction(value, node.lineno, "mapping copy/unpack")
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if isinstance(node.slice, ast.Slice) and node.slice.lower is None and node.slice.upper is None:
            self._check_account_construction(node.value, node.lineno, "full slice copy")
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if isinstance(node.op, (ast.Add, ast.BitOr)):
            for value in (node.left, node.right):
                self._check_account_construction(value, node.lineno, "concatenation/union copy")
        self.generic_visit(node)

    def _is_cache_origin_expr(self, node: ast.AST) -> bool:
        """True for direct cache-originating calls or view-structure attribute reads."""
        # Unwrap ``await`` so awaited client export/cache calls are caught too.
        while isinstance(node, ast.Await):
            node = node.value
        if isinstance(node, ast.Call):
            name = self._cache_call_name(node)
            if name in CACHE_ORIGIN_CALLS:
                return True
            # W2b: ONLY the dynamic string-form read of the cache payload
            # itself is a cache-data origin — the timestamp attribute is a
            # scalar and the publisher attribute is permission-governed
            # (reads through a captured view are caught by VIEW_ATTRS), so
            # neither is a taint origin.
            if name == "getattr" and len(node.args) >= 2:
                second = node.args[1]
                if (
                    isinstance(second, ast.Constant)
                    and second.value == "_nodes_export_cache"
                ):
                    return True
            return False
        if isinstance(node, ast.Attribute) and node.attr in VIEW_ATTRS:
            return True
        return False

    def _copy_kind(self, node: ast.AST) -> str | None:
        """'shallow' | 'deep' for copy-constructor calls, else None."""
        while isinstance(node, ast.Await):
            node = node.value
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else (
                func.attr if isinstance(func, ast.Attribute) else ""
            )
            if name in DEEP_COPY_CONSTRUCTORS:
                return "deep"
            if name in SHALLOW_COPY_CONSTRUCTORS:
                return "shallow"
        return None

    def _taint_of_expr(self, node: ast.AST) -> str | None:
        """'tainted' (published) | 'shallow' (owned outer, published
        descendants) | None (clean) — the ASSIGNMENT-time classification.

        Taint flows through simple aliases, subscripts, ``.get(...)``
        container extraction, awaited cached exports, and
        ``nodes_export``/``nodes_by_id`` reads.  A subscript/extraction of a
        SHALLOW name is TAINTED (the retained descendant is a published
        reference).  Copy constructors reclassify: shallow copies are
        'shallow'; deep copies are clean; unknown calls break taint.
        """
        while isinstance(node, ast.Await):
            node = node.value
        if self._is_cache_origin_expr(node):
            return "tainted"
        if isinstance(node, ast.Name):
            if node.id in self._current_aliases():
                return "tainted"
            if node.id in self._current_shallow():
                return "shallow"
            return None
        if isinstance(node, ast.Subscript):
            base = self._taint_of_expr(node.value)
            # A subscript of a shallow copy yields a retained published
            # descendant — tainted, never shallow.
            return "tainted" if base in {"tainted", "shallow"} else None
        if isinstance(node, ast.Dict):
            # W1b(i): the {**x} unpacking display retains the unpacked
            # mapping's published descendants — the new outer dict is
            # OWNED-SHALLOW.  A plain display is NOT tainted merely for
            # holding cache-derived scalar elements.
            for key, value in zip(node.keys, node.values, strict=True):
                if key is None and self._taint_of_expr(value) in {"tainted", "shallow"}:
                    return "shallow"
            return None
        if isinstance(node, (ast.List, ast.Set, ast.Tuple)):
            # W1b(ii): [*x] / {*x} / (*x,) starred unpacking — the new outer
            # container is OWNED-SHALLOW; the unpacked elements stay
            # published descendants.
            for elt in node.elts:
                if isinstance(elt, ast.Starred) and self._taint_of_expr(elt.value) in {
                    "tainted",
                    "shallow",
                }:
                    return "shallow"
            return None
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "get":
                base = self._taint_of_expr(func.value)
                return "tainted" if base in {"tainted", "shallow"} else None
            copy_kind = self._copy_kind(node)
            if copy_kind is not None:
                if node.args:
                    arg_taint = self._taint_of_expr(node.args[0])
                    if arg_taint is None:
                        return None
                    return "shallow" if copy_kind == "shallow" else None
                # W1a: a zero-arg receiver method copy — X.copy() — mirrors
                # the dict(x)/list(x) rule with the RECEIVER as the copied
                # object; copy.deepcopy(x) remains the only deep form.
                if (
                    copy_kind == "shallow"
                    and isinstance(func, ast.Attribute)
                    and func.attr == "copy"
                    and not node.keywords
                ):
                    receiver_taint = self._taint_of_expr(func.value)
                    return "shallow" if receiver_taint in {"tainted", "shallow"} else None
                return None
            return None  # other calls break taint
        return None

    def _taint_state_of(self, node: ast.AST) -> str:
        """'tainted' | 'shallow' | 'clean' — the state of the OBJECT the
        expression denotes (R1 mutation-sink evaluation, recursive).

        A shallow name itself is OWNED (outer structural mutation is the
        sanctioned COW pattern); a subscript/extraction BELOW a shallow
        container is a retained published descendant ('tainted').  The
        key-override ledger records the state of an overridden key —
        ``working["nodes"] = list(view_list)`` installs an OWNED-SHALLOW
        list, so ``working["nodes"][i] = patched`` is safe while
        ``working["nodes"][i]["name"] = x`` remains forbidden.
        """
        while isinstance(node, ast.Await):
            node = node.value
        if isinstance(node, ast.Name):
            if node.id in self._current_aliases():
                return "tainted"
            if node.id in self._current_shallow():
                return "shallow"
            return "clean"
        if isinstance(node, ast.Attribute):
            if node.attr in VIEW_ATTRS:
                return "tainted"  # view-structure read: published regardless
            return "tainted" if self._taint_state_of(node.value) == "tainted" else "clean"
        if isinstance(node, ast.Subscript):
            base = node.value
            if isinstance(base, ast.Name) and isinstance(node.slice, ast.Constant):
                override = self._current_owned_subscripts().get(base.id, {}).get(
                    node.slice.value
                )
                if override is not None:
                    return override
            base_state = self._taint_state_of(base)
            # A subscript of anything published-or-shallow yields a retained
            # published descendant; a subscript of clean data is clean.
            return "tainted" if base_state in {"tainted", "shallow"} else "clean"
        return "clean"

    def _is_published_derived(self, node: ast.AST) -> bool:
        """True when the object ACTUALLY being mutated is published state."""
        return self._taint_state_of(node) == "tainted"

    def _track_alias_assignment(self, targets: list[ast.expr], value: ast.AST) -> None:
        taint = self._taint_of_expr(value)
        for target in targets:
            self._track_account_assignment(target, value)
            if isinstance(target, ast.Name):
                if taint == "tainted":
                    self._current_aliases().add(target.id)
                    self._current_shallow().discard(target.id)
                elif taint == "shallow":
                    self._current_shallow().add(target.id)
                    self._current_aliases().discard(target.id)
                else:
                    # Plain reassignment (or a deep copy) clears taint.
                    self._current_aliases().discard(target.id)
                    self._current_shallow().discard(target.id)
                # Reassignment invalidates the key-override ledger.
                self._current_owned_subscripts().pop(target.id, None)
            elif isinstance(target, ast.Subscript):
                # Key-override ledger: name["k"] = <owned value> records the
                # override WITH ITS STATE (clean | shallow); a published
                # value discards any prior override.
                if (
                    isinstance(target.value, ast.Name)
                    and isinstance(target.slice, ast.Constant)
                ):
                    ledger = self._current_owned_subscripts().setdefault(
                        target.value.id, {}
                    )
                    if taint in {None, "shallow"}:
                        ledger[target.slice.value] = (
                            "clean" if taint is None else "shallow"
                        )
                    else:
                        ledger.pop(target.slice.value, None)

    def _check_subscript_writes(self, targets: list[ast.expr], lineno: int, verb: str) -> None:
        for target in targets:
            if isinstance(target, ast.Subscript) and self._is_published_derived(
                target.value
            ):
                self.violations.append(
                    Violation("mutable_alias", self.rel, lineno, self._fn(lineno),
                              f"{verb} on published cache structure")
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
        if isinstance(node.op, (ast.Add, ast.BitOr)):
            self._check_account_construction(node.value, node.lineno, "augmented copy")
        self._check_subscript_writes([node.target], node.lineno, "augmented subscript assignment")
        # W1c: ``name += ...`` on a TAINTED bare name is an in-place
        # mutation of the published structure (__iadd__); a SHALLOW name's
        # outer container is owned and stays clean.
        if (
            isinstance(node.target, ast.Name)
            and self._taint_state_of(node.target) == "tainted"
        ):
            self.violations.append(
                Violation(
                    "mutable_alias",
                    self.rel,
                    node.lineno,
                    self._fn(node.lineno),
                    "augmented assignment mutates published cache structure",
                )
            )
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

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        name = func.id if isinstance(func, ast.Name) else (
            func.attr if isinstance(func, ast.Attribute) else ""
        )
        lineno = node.lineno

        if name in ACCOUNT_CONSUMERS:
            for arg in node.args:
                self._check_account_construction(arg, lineno, f"{name} construction")
            for kw in node.keywords:
                if kw.arg is None:
                    self._check_account_construction(kw.value, lineno, f"{name} keyword copy")
            if isinstance(func, ast.Attribute) and name == "copy":
                self._check_account_construction(func.value, lineno, "method copy")
        if isinstance(func, ast.Attribute) and name == "sort":
            self._check_account_construction(func.value, lineno, "in-place sort")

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
        # W2a: dynamic string-form attribute access — a getattr/setattr call
        # whose second argument is a constant forbidden-attribute name is
        # governed by the SAME exact-function allowlist + access_kind
        # permission rules as visit_Attribute (getattr -> the attr's load
        # permission; setattr -> its store permission; _cache_view_publisher
        # maps to publisher_load/store).
        if name in {"getattr", "setattr"} and len(node.args) >= 2:
            second = node.args[1]
            if (
                isinstance(second, ast.Constant)
                and isinstance(second.value, str)
                and second.value in FORBIDDEN_ATTRS
            ):
                dyn_attr = second.value
                dyn_ctx = ast.Load() if name == "getattr" else ast.Store()
                if not self._allow_cleared(lineno, dyn_attr, dyn_ctx):
                    self.violations.append(
                        Violation(
                            "attr_access",
                            self.rel,
                            lineno,
                            self._fn(lineno),
                            f"forbidden dynamic attribute access "
                            f"{name}(..., {dyn_attr!r}) (requires permission "
                            f"{_required_permission(dyn_attr, dyn_ctx)!r})",
                        )
                    )
        spawn_form = _classify_spawn_call(node, self.imports)
        if spawn_form is not None and not self._spawn_cleared(lineno):
            detail = (
                "unregistered create_isolated_context_task spawn"
                if spawn_form == ISOLATED_SPAWNER
                else f"unregistered task spawn {spawn_form}"
            )
            self.violations.append(
                Violation("unclassified_spawn", self.rel, lineno, self._fn(lineno), detail)
            )
        # Mutating-method call on a published structure: X.append(...) etc.
        # R1: the receiver is evaluated RECURSIVELY (a published view list,
        # a retained node dict, or a descendant of a shallow copy) — never
        # only when the receiver is a bare name.
        if isinstance(func, ast.Attribute) and func.attr in MUTATING_METHODS:
            if self._is_published_derived(func.value):
                self.violations.append(
                    Violation("mutable_alias", self.rel, lineno, self._fn(lineno),
                              f"mutating method {func.attr} on published cache structure")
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
        _construction_allowlist(registry),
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
