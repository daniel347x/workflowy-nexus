"""S04 permanent AST fences (§6.2/H3 + H1(a)).

- **Raw-appender fence:** production calls to ``append_journal_transaction``
  are permitted ONLY from the S04 sealing authority (one journal-sealing
  door, H3).  Any residual direct production caller is migrated, never
  allowlisted; future sessions call the sealer.
- **Dirty-state fence (H1(a)):** direct reads of ``manifest.dirty_status``
  are permitted only in the exact function-scoped state-management entries
  (schema validation/serialization, S02 clearing/cut computation, S04
  barrier publication and the boundary-status authority).  Every boundary
  hard-stop DECISION goes through ``hard_stop_state()``.
"""

from __future__ import annotations

import ast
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

# H3: the ONLY permitted production call sites of append_journal_transaction.
# (The definition site itself is excluded structurally.)
RAW_APPENDER_ALLOWLIST = {
    ("src/workflowy_mcp/coherence/barrier.py", "seal_verified_journal_transaction"),
}

# H1(a): exact function-scoped state-management entries permitted to read
# ``.dirty_status`` directly, with the reason each is sanctioned.
DIRTY_STATUS_READ_ALLOWLIST = {
    ("src/workflowy_mcp/coherence/schema.py", "CoherenceManifest.__post_init__"): "schema validation",
    ("src/workflowy_mcp/coherence/schema.py", "CoherenceManifest.to_dict"): "serialization",
    ("src/workflowy_mcp/coherence/barrier.py", "_compose_boundary_status"): "the boundary-status authority",
    ("src/workflowy_mcp/coherence/barrier.py", "raise_global_dirty_barrier"): "barrier publication",
    ("src/workflowy_mcp/coherence/epoch_publisher.py", "publish_epoch"): "S02 clearing + A3 publication-time carry-forward",
    ("src/workflowy_mcp/coherence/refresh_authority.py", "_required_generations"): "S02 cut computation",
    ("src/workflowy_mcp/coherence/refresh_authority.py", "_acquire_or_join"): "S02 cut minting",
}


def _production_files() -> list[Path]:
    files = [p for p in SRC.rglob("*.py") if p.is_file()]
    files.extend(p for p in ROOT_MODULES if p.is_file())
    return files


class _FunctionMapper(ast.NodeVisitor):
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


def _scan_raw_appender(rel: str, text: str) -> list[str]:
    tree = ast.parse(text, filename=rel)
    mapper = _FunctionMapper()
    mapper.visit(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else (
            func.attr if isinstance(func, ast.Attribute) else ""
        )
        if name != "append_journal_transaction":
            continue
        fn = mapper.map.get(node.lineno, "<module>")
        if (rel, fn) in RAW_APPENDER_ALLOWLIST:
            continue
        violations.append(f"{rel}:{node.lineno} in {fn}")
    return violations


def _scan_dirty_status(rel: str, text: str) -> list[str]:
    tree = ast.parse(text, filename=rel)
    mapper = _FunctionMapper()
    mapper.visit(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or node.attr != "dirty_status":
            continue
        fn = mapper.map.get(node.lineno, "<module>")
        if (rel, fn) in DIRTY_STATUS_READ_ALLOWLIST:
            continue
        violations.append(f"{rel}:{node.lineno} in {fn}")
    return violations


def _violations(scanner) -> list[str]:
    out: list[str] = []
    for path in _production_files():
        rel = str(path.relative_to(REPO)).replace("\\", "/")
        out.extend(scanner(rel, path.read_text(encoding="utf-8")))
    return out


def test_no_production_raw_appender_bypass():
    """H3: the sealer is the ONLY production journal-publication door."""

    assert _violations(_scan_raw_appender) == []


def test_raw_appender_fence_catches_injected_bypass(tmp_path):
    fixture = tmp_path / "rogue.py"
    fixture.write_text(
        "def rogue(paths, **kwargs):\n"
        "    return append_journal_transaction(paths, **kwargs)\n",
        encoding="utf-8",
    )
    violations = _scan_raw_appender("src/workflowy_mcp/rogue.py", fixture.read_text(encoding="utf-8"))
    assert violations, "raw-appender fence missed an injected bypass"


def test_no_unregistered_dirty_status_direct_reads():
    """H1(a): every hard-stop decision goes through the ONE predicate."""

    assert _violations(_scan_dirty_status) == []


def test_dirty_status_fence_catches_injected_direct_read(tmp_path):
    fixture = tmp_path / "rogue.py"
    fixture.write_text(
        "def rogue(manifest):\n"
        "    return manifest.dirty_status.active\n",
        encoding="utf-8",
    )
    violations = _scan_dirty_status("src/workflowy_mcp/rogue.py", fixture.read_text(encoding="utf-8"))
    assert violations, "dirty-status fence missed an injected direct read"
