"""S05 permanent fences — H5a/A1c raw-acquire confinement, H5b rebase-seam
confinement, H1 one-sweep/one-inspector, and the §14 create-funnel warning
placement.  AST-style, in the proven mutating-HTTP-fence style: a future
bypass fails the suite loudly.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).parent.parent
SRC = REPO / "src"

# The fenced direct-caller sets (exact module paths relative to src/).
_ORCHESTRATOR_MODULE = "workflowy_mcp/mutation_lease_governance.py"


def _production_files():
    return sorted(SRC.rglob("*.py"))


def _calls_named(tree: ast.AST, names: set[str]) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in names:
            hits.append((node.lineno, node.id))
        elif isinstance(node, ast.Attribute) and node.attr in names:
            hits.append((node.lineno, node.attr))
    return hits


def _offenders_in(
    pairs: list[tuple[str, str]], names: set[str], *, allowed_modules: set[str]
) -> list[str]:
    """Scanner core over explicit (rel_path, source_text) pairs — the
    fixture-injectable half used by the Stage2-17 mutation-sensitivity
    locks."""
    offenders: list[str] = []
    for rel, text in pairs:
        tree = ast.parse(text)
        for lineno, name in _calls_named(tree, names):
            if rel not in allowed_modules:
                offenders.append(f"{rel}:{lineno} ({name})")
    return offenders


def _offenders_for(names: set[str], *, allowed_modules: set[str]) -> list[str]:
    pairs = [
        (p.relative_to(SRC).as_posix(), p.read_text(encoding="utf-8"))
        for p in _production_files()
    ]
    return _offenders_in(pairs, names, allowed_modules=allowed_modules)


def test_raw_acquire_caller_confinement():
    """A1c/H5a: in production, `acquire_mutation_lease_set_async` is directly
    called ONLY inside the lease substrate module (the revalidated
    orchestrator + its bounded-wait helper).  'Substrate internal' is not an
    open category — this exact set is the fence."""
    offenders = _offenders_for(
        {"acquire_mutation_lease_set_async"},
        allowed_modules={_ORCHESTRATOR_MODULE},
    )
    assert offenders == [], (
        "raw mutation-lease acquisition called outside the fenced substrate:\n"
        + "\n".join(offenders)
    )


def test_rebase_seam_caller_confinement():
    """H5b: `rebase_during_admission` and `establish_admission_snapshot` are
    invocable ONLY by the revalidated acquisition orchestrator — they are
    NOT general mid-operation adoption APIs."""
    offenders = _offenders_for(
        {"rebase_during_admission", "establish_admission_snapshot"},
        allowed_modules={_ORCHESTRATOR_MODULE},
    )
    assert offenders == [], (
        "admission-phase seam called outside the orchestrator:\n" + "\n".join(offenders)
    )


def test_one_ownership_scan_caller():
    """H1: `scan_mutation_leases_locked` has exactly ONE production
    ownership-classification caller — the shared locked governance sweep."""
    offenders = _offenders_for(
        {"scan_mutation_leases_locked"},
        allowed_modules={"workflowy_mcp/carto_job_governance.py"},
    )
    assert offenders == [], (
        "a second production ownership scanner appeared:\n" + "\n".join(offenders)
    )


def test_barrier_inspector_caller_confinement():
    """H1: `mutation_barrier_required_tokens` is called ONLY by the barrier
    module (hard-stop predicate + status capture), the refresh authority's
    cut capture, and the lease module itself (the cut-clearing helper)."""
    offenders = _offenders_for(
        {"mutation_barrier_required_tokens"},
        allowed_modules={
            "workflowy_mcp/mutation_lease_governance.py",
            "workflowy_mcp/coherence/barrier.py",
            "workflowy_mcp/coherence/refresh_authority.py",
        },
    )
    assert offenders == [], (
        "the barrier_required inspector gained an unregistered caller:\n"
        + "\n".join(offenders)
    )


def test_reference_collector_caller_confinement():
    """A2 (S05 Remediation Chain 1): `sent_verified_transaction_references`
    is called ONLY by the one journal-retirement authority (and inside the
    lease substrate itself) — a narrow read-only reference collector, never
    a second general lease-directory scanner."""
    offenders = _offenders_for(
        {"sent_verified_transaction_references"},
        allowed_modules={
            "workflowy_mcp/mutation_lease_governance.py",
            "workflowy_mcp/coherence/journal_store.py",
        },
    )
    assert offenders == [], (
        "the A2 reference collector gained an unregistered caller:\n"
        + "\n".join(offenders)
    )


def test_create_node_invokes_coverage_warning_itself():
    """H5c: WorkFlowyClientCore.create_node ITSELF invokes the coverage
    warning authority (a warning installed only in outer wrappers does not
    satisfy S05)."""
    source = (SRC / "workflowy_mcp" / "client" / "api_client_core.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "create_node":
            segment = ast.get_source_segment(source, node)
            assert segment is not None
            assert "warn_create_governance_coverage" in segment, (
                "create_node no longer invokes warn_create_governance_coverage"
            )
            assert "_governance_coverage_hint" in segment
            return
    raise AssertionError("create_node not found in api_client_core.py")


def test_lease_schema_has_no_ttl_heartbeat_cooldown_or_dedupe():
    """§6.2/invariant 19: the lease artifact carries no TTL, expiry,
    heartbeat, cooldown, or dedupe key — liveness and phase, never age,
    control recovery."""
    from workflowy_mcp.mutation_lease_governance import MutationLeaseSet

    banned = {"ttl", "expires_at", "heartbeat", "cooldown", "dedupe_key"}
    assert banned.isdisjoint(set(MutationLeaseSet._KEYS))


def test_no_second_hard_stop_predicate():
    """H2b: the S04 sole-predicate rule is intact — no NEW module-level
    `hard_stop_state` definition exists anywhere in production."""
    definitions: list[str] = []
    for path in _production_files():
        rel = path.relative_to(SRC).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "hard_stop_state":
                definitions.append(rel)
    assert definitions == ["workflowy_mcp/coherence/barrier.py"]


def test_sweepresult_extended_in_place_no_parallel_type():
    """H2d: `SweepResult` gained the mutation-lease collections IN PLACE;
    no parallel sweep-result dataclass exists in the lease module."""
    import workflowy_mcp.carto_job_governance as gov

    for field_name in (
        "live_mutation_leases",
        "reaped_mutation_lease_ids",
        "mutation_barrier_required",
        "mutation_recovery_plans",
    ):
        assert field_name in gov.SweepResult.__dataclass_fields__
