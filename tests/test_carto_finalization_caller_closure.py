import ast
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ROOT_RUNTIME_MODULES = (
    "beacon_mutation_contract.py",
    "beacon_obtain_code_snippet.py",
    "glimpse_deploy_trampoline.py",
    "markdown_roundtrip.py",
    "nexus_map_codebase.py",
)
TARGETS = {
    "_finalize_claim_locked_outcome",
    "finalize_claim_locked",
    "finalize_claim",
    "finalize_claim_async",
}

# Closed caller registry from Ruling 167. Values are lifecycle category and
# exact call-site count. A runtime call edge cannot enter unnoticed.
FINALIZATION_CALLER_REGISTRY = {
    (
        "_finalize_claim_locked_outcome",
        "src/workflowy_mcp/carto_job_governance.py",
        "finalize_claim_locked",
    ): (4, 1),
    (
        "_finalize_claim_locked_outcome",
        "src/workflowy_mcp/carto_job_governance.py",
        "finalize_claim_async",
    ): (1, 1),
    (
        "_finalize_claim_locked_outcome",
        "src/workflowy_mcp/carto_job_governance.py",
        "admit_carto_job_locked",
    ): (1, 1),
    (
        "_finalize_claim_locked_outcome",
        "src/workflowy_mcp/carto_job_governance.py",
        "_rollback_spawn_failure_if_launcher_owned",
    ): (1, 1),
    (
        "finalize_claim_locked",
        "src/workflowy_mcp/carto_job_governance.py",
        "finalize_claim",
    ): (4, 1),
    (
        "finalize_claim_locked",
        "src/workflowy_mcp/carto_job_governance.py",
        "sweep_region_governance_locked",
    ): (2, 1),
    (
        "finalize_claim",
        "src/workflowy_mcp/carto_job_governance.py",
        "finalize_cancelled_job_claim",
    ): (4, 1),
    ("finalize_claim", "src/workflowy_mcp/weave_worker.py", "main"): (3, 3),
    (
        "finalize_claim_async",
        "src/workflowy_mcp/carto_job_governance.py",
        "finalize_cancelled_job_claim_async",
    ): (4, 1),
    (
        "finalize_claim_async",
        "src/workflowy_mcp/carto_job_governance.py",
        "retry_cleanup_obligations_async",
    ): (1, 1),
    (
        "finalize_claim_async",
        "src/workflowy_mcp/carto_job_governance.py",
        "launch_carto_refresh_job.prepared_runner",
    ): (1, 2),
    (
        "finalize_claim_async",
        "src/workflowy_mcp/carto_job_governance.py",
        "launch_carto_refresh_job",
    ): (1, 1),
    (
        "finalize_claim_async",
        "src/workflowy_mcp/server.py",
        "_start_carto_bulk_visible_apply_job.runner",
    ): (1, 1),
    (
        "finalize_claim_async",
        "src/workflowy_mcp/server.py",
        "_start_carto_bulk_visible_apply_job",
    ): (1, 1),
}


def _runtime_files() -> list[Path]:
    files = [path for path in (REPO / "src").rglob("*.py") if path.is_file()]
    files.extend(REPO / name for name in ROOT_RUNTIME_MODULES)
    return files


class _RuntimeCallVisitor(ast.NodeVisitor):
    def __init__(self, path: Path):
        self.path = path
        self.stack: list[str] = []
        self.calls: list[tuple[str, str, str]] = []
        self.functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.stack.append(node.name)
        self.functions[".".join(self.stack)] = node
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name):
            name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            name = node.func.attr
        else:
            name = None
        if name in TARGETS and self.stack and self.stack[-1] != name:
            self.calls.append((name, self.path.relative_to(REPO).as_posix(), ".".join(self.stack)))
        self.generic_visit(node)


def _runtime_inventory():
    counts: Counter[tuple[str, str, str]] = Counter()
    visitors: dict[str, _RuntimeCallVisitor] = {}
    for path in _runtime_files():
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        visitor = _RuntimeCallVisitor(path)
        visitor.visit(tree)
        counts.update(visitor.calls)
        visitors[path.relative_to(REPO).as_posix()] = visitor
    return counts, visitors


def _called_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    names = []
    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            names.append(node.func.id)
        elif isinstance(node.func, ast.Attribute):
            names.append(node.func.attr)
    return names


def test_finalization_runtime_caller_registry_is_closed_and_classified():
    counts, _visitors = _runtime_inventory()
    expected_counts = Counter(
        {edge: call_count for edge, (_category, call_count) in FINALIZATION_CALLER_REGISTRY.items()}
    )
    assert counts == expected_counts
    assert {category for category, _count in FINALIZATION_CALLER_REGISTRY.values()} == {
        1,  # live MCP owner: persistent exact obligation after blocked cleanup
        2,  # verified dead-owner sweep: recurring sweeps are recovery authority
        3,  # detached worker synchronous exit: owner death enables sweep
        4,  # idempotent/compatibility wrapper
    }


def test_only_structured_authority_performs_token_verified_locked_claim_deletion():
    deletion_authorities = set()
    for path in _runtime_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        relative = path.relative_to(REPO).as_posix()
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            called = _called_names(function)
            if "build_tombstone_from_claim" in called and "remover" in called:
                deletion_authorities.add((relative, function.name))
    assert deletion_authorities == {
        ("src/workflowy_mcp/carto_job_governance.py", "_finalize_claim_locked_outcome")
    }


def test_live_launcher_locked_outcomes_are_bound_and_queued_only_after_lock_scope():
    _counts, visitors = _runtime_inventory()
    visitor = visitors["src/workflowy_mcp/carto_job_governance.py"]

    for seam in ("admit_carto_job_locked", "_rollback_spawn_failure_if_launcher_owned"):
        function = visitor.functions[seam]
        structured_calls = [
            node
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_finalize_claim_locked_outcome"
        ]
        assert len(structured_calls) == 1
        assert not any(
            isinstance(node, ast.Expr) and node.value is structured_calls[0]
            for node in ast.walk(function)
        )
        assert "_queue_claim_finalize_obligation" not in _called_names(function)
        assert "_schedule_cleanup_obligation" not in _called_names(function)

    admission_wrapper = visitor.functions["admit_carto_job"]
    spawn_wrapper = visitor.functions["_spawn_governed_worker"]
    assert "_queue_claim_finalize_obligation" in _called_names(admission_wrapper)
    assert "_queue_claim_finalize_obligation" in _called_names(spawn_wrapper)
    assert "_finalize_claim_locked_outcome" not in _called_names(admission_wrapper)
    assert "_finalize_claim_locked_outcome" not in _called_names(spawn_wrapper)
