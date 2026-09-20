"""S05 §18.8/§14 — transition-mode CREATE coverage warning: emitted without
a hint, suppressed only by a passed covering hint, bounded per callsite,
NEVER authorization by governance-directory scan, and create_node itself
invokes the helper on every production entry before the send path (H5c).
"""

from __future__ import annotations

import pytest
from mutation_lease_harness import (
    ACCOUNT_A,
    ACCOUNT_B,
    async_test,
    build_region_child_set,
    cache_of,
    make_lease_env,
)

from workflowy_mcp import mutation_lease_governance as mlg
from workflowy_mcp.mutation_lease_governance import (
    MutationLeaseHandle,
    warn_create_governance_coverage,
)


@pytest.fixture(autouse=True)
def _reset_warned_keys():
    mlg._COVERAGE_WARNED_KEYS.clear()
    yield
    mlg._COVERAGE_WARNED_KEYS.clear()


class _RecordingLogger:
    def __init__(self):
        self.warnings: list[str] = []

    def warning(self, message, *args):
        self.warnings.append(message % args if args else message)


_CACHE = cache_of(("vault", None), ("repo", "vault"), ("file", "repo"))


def _hint_for_parent(env, parent: str, account: str | None = None) -> MutationLeaseHandle:
    return MutationLeaseHandle(
        lease_id="1" * 32,
        transaction_id="2" * 32,
        account_scope_id=account or env.account,
        regions=(build_region_child_set(parent, cache_by_id=_CACHE),),
        hold_mode="short",
        artifact_path="unused",
    )


def test_warning_emitted_without_hint():
    logger = _RecordingLogger()
    emitted = warn_create_governance_coverage(
        operation_label="create_node",
        caller_summary="test.py:1 (caller)",
        account_scope_id=ACCOUNT_A,
        parent_uuid="file",
        logger=logger,
    )
    assert emitted is True
    assert len(logger.warnings) == 1
    assert "TRANSITION COVERAGE WARNING" in logger.warnings[0]
    assert "create_node" in logger.warnings[0]


def test_warning_bounded_once_per_callsite():
    logger = _RecordingLogger()
    first = warn_create_governance_coverage(
        operation_label="create_node", caller_summary="test.py:2 (caller)", logger=logger
    )
    second = warn_create_governance_coverage(
        operation_label="create_node", caller_summary="test.py:2 (caller)", logger=logger
    )
    third = warn_create_governance_coverage(
        operation_label="create_node", caller_summary="test.py:3 (caller)", logger=logger
    )
    assert (first, second, third) == (True, False, True)
    assert len(logger.warnings) == 2


def test_passed_covering_hint_suppresses(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    logger = _RecordingLogger()
    emitted = warn_create_governance_coverage(
        operation_label="create_node",
        caller_summary="test.py:4 (caller)",
        account_scope_id=env.account,
        parent_uuid="file",
        coverage_hint=_hint_for_parent(env, "file"),
        logger=logger,
    )
    assert emitted is False
    assert logger.warnings == []


def test_mismatched_hint_does_not_suppress(tmp_path):
    env = make_lease_env(tmp_path, ACCOUNT_A)
    logger = _RecordingLogger()
    # Wrong parent.
    emitted_a = warn_create_governance_coverage(
        operation_label="create_node",
        caller_summary="test.py:5 (caller)",
        account_scope_id=env.account,
        parent_uuid="file",
        coverage_hint=_hint_for_parent(env, "repo"),
        logger=logger,
    )
    # Wrong account.
    emitted_b = warn_create_governance_coverage(
        operation_label="create_node",
        caller_summary="test.py:6 (caller)",
        account_scope_id=env.account,
        parent_uuid="file",
        coverage_hint=_hint_for_parent(env, "file", account=ACCOUNT_B),
        logger=logger,
    )
    assert (emitted_a, emitted_b) == (True, True)
    assert len(logger.warnings) == 2


def test_no_governance_directory_scan(tmp_path):
    """PERMANENT FUNCTIONAL LOCK: plant a lease artifact that WOULD cover the
    parent if a directory scan existed; with NO passed hint the warning must
    STILL fire — the helper never borrows coverage from the directory."""
    env = make_lease_env(tmp_path, ACCOUNT_A)
    from mutation_lease_harness import make_lease

    make_lease(env, regions=[build_region_child_set("file", cache_by_id=_CACHE)])
    logger = _RecordingLogger()
    emitted = warn_create_governance_coverage(
        operation_label="create_node",
        caller_summary="test.py:7 (caller)",
        account_scope_id=env.account,
        parent_uuid="file",
        logger=logger,
    )
    assert emitted is True  # the planted artifact confers NOTHING


def test_ast_no_directory_scan_in_warning_helper():
    """PERMANENT AST LOCK: the warning helper's own module section references
    no governance-directory scanning primitives."""
    import ast
    from pathlib import Path

    source = (Path(__file__).parent.parent / "src" / "workflowy_mcp" / "mutation_lease_governance.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    banned = {"governance_paths", "scan_mutation_leases_locked", "mutation_barrier_required_tokens", "glob"}
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in {
            "warn_create_governance_coverage",
            "_hint_covers_parent",
        }:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name) and sub.id in banned:
                    offenders.append(f"{node.name}:{sub.id}@{sub.lineno}")
                if isinstance(sub, ast.Attribute) and sub.attr in banned:
                    offenders.append(f"{node.name}:.{sub.attr}@{sub.lineno}")
    assert offenders == []


@async_test
async def test_create_node_invokes_warning_before_send(tmp_path, monkeypatch):
    """H5c: create_node ITSELF invokes the coverage-warning authority on
    every production entry BEFORE the send path — proven by the hook firing
    before the (stubbed, exploding) transport runs."""
    from pydantic import SecretStr

    from workflowy_mcp.client.api_client_core import WorkFlowyClientCore
    from workflowy_mcp.models import APIConfiguration, NodeCreateRequest

    calls: list[dict] = []

    def recording_warning(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(
        mlg, "warn_create_governance_coverage", recording_warning
    )
    client = WorkFlowyClientCore(
        APIConfiguration(
            api_key=SecretStr("test-key-1234"), base_url="https://workflowy.com/api/v1"
        )
    )

    async def exploding_send(*args, **kwargs):
        raise RuntimeError("transport must not run before the hook assertion")

    monkeypatch.setattr(client, "_send_workflowy_write", exploding_send)
    request = NodeCreateRequest(name="hello", parent_id="parent-1")
    with pytest.raises(RuntimeError, match="transport must not run"):
        await client.create_node(request, _internal_call=True)
    assert len(calls) == 1
    assert calls[0]["operation_label"] == "create_node"
    assert calls[0]["parent_uuid"] == "parent-1"


@async_test
async def test_create_node_hint_kwarg_flows_through(tmp_path, monkeypatch):
    """The internal hint accepted only from trusted internal callers flows
    into the helper verbatim."""
    from pydantic import SecretStr

    from workflowy_mcp.client.api_client_core import WorkFlowyClientCore
    from workflowy_mcp.models import APIConfiguration, NodeCreateRequest

    calls: list[dict] = []
    monkeypatch.setattr(
        mlg,
        "warn_create_governance_coverage",
        lambda **kwargs: calls.append(kwargs) or False,
    )
    client = WorkFlowyClientCore(
        APIConfiguration(
            api_key=SecretStr("test-key-1234"), base_url="https://workflowy.com/api/v1"
        )
    )

    async def exploding_send(*args, **kwargs):
        raise RuntimeError("stop after hook")

    monkeypatch.setattr(client, "_send_workflowy_write", exploding_send)
    hint = {"account_scope_id": ACCOUNT_A, "root_uuid": "parent-1", "ancestor_chain": ["parent-1"]}
    with pytest.raises(RuntimeError, match="stop after hook"):
        await client.create_node(
            NodeCreateRequest(name="hello", parent_id="parent-1"),
            _internal_call=True,
            _governance_coverage_hint=hint,
        )
    assert calls[0]["coverage_hint"] is hint


def test_create_caller_inventory_attached():
    """The current create_node caller inventory (for the S05 result record):
    enumerated here so the record and the inventory can never drift apart.

    Derived from the working tree rather than ``git grep`` so the inventory is
    identical whether or not the tree sits inside a git checkout (the fast
    ext4 test clone ships without ``.git``).
    """
    import pathlib

    repo = pathlib.Path(__file__).resolve().parent.parent
    paths = [repo / "src"]
    paths.extend(sorted(repo.glob("*.py")))
    callers: list[str] = []
    for path in paths:
        files = [path] if path.is_file() else sorted(path.rglob("*.py"))
        for py in files:
            for lineno, line in enumerate(
                py.read_text(encoding="utf-8", errors="replace").splitlines(), 1
            ):
                if "create_node(" in line:
                    callers.append(f"{py.relative_to(repo)}:{lineno}:{line}")
    assert callers, "create_node caller inventory must be non-empty"
