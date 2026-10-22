"""CUT-2B physical subtraction and independent preservation witnesses.

Pins are measured from 7afe1f4, never regenerated from the implementation.
Source-copy mutants are inspected, not imported or executed.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "src/workflowy_mcp/"
ALIASES = {
    "srv": PACKAGE + "server.py",
    "acn": PACKAGE + "client/api_client_nexus.py",
    "mgp": PACKAGE + "markdown_generate_pipeline.py",
    "cjg": PACKAGE + "carto_job_governance.py",
    "ww": PACKAGE + "weave_worker.py",
}
J_PINS = {
    "srv._handle_refresh_file_node": "8aaecc2e62c629a4d417c965b1731e48d0c977aff533bd418c4109bc913e8a58",
    "srv._start_carto_refresh_job": "6163cc48f12e314a4994f19dfa21dc3aba25ee7cf3fe924507520e505776f308",
    "srv._start_carto_bulk_visible_apply_job": "4b637d0799b5383fe21b3d9960720c7ef92a6d2dc86745371bad510f9bf81013",
    "srv._run_carto_bulk_visible_apply_job": "f98fd065744c7f380bb69a3f3298af5bbe0dde644e09e5def107c434af4ce877",
    "srv._carto_task_terminal_payload": "0afb389a1f6cde5fb7f10e09861c4d8c4e98cf3c5e2f929b57615f38c667a13b",
    "acn.WorkFlowyClientNexus.refresh_file_node_beacons": "003e3ee66aeeb2b7b1b16d3cc43062885ba54a2485d0c5f8c2c9d86c8197069c",
    "acn.WorkFlowyClientNexus.update_beacon_from_node": "07d9566c296a3e096804606db2b6c1033ecd7e91cf8ad304211d236599128814",
    "acn._apply_beacon_from_node_data": "ac81d4fe9e69efefc01fd8879f3bad63c3cd680eced8426914621553884c9f0b",
    "acn._prepare_carto_source_file": "7d23d7851d7624e676542a89e43102f45ca584291c44efc25718d466dd9a7158",
    "acn._plan_carto_file_refresh": "c1345de645adf3733e4a097942a038ce3321492f6764f1a198f9849228d7803e",
    "acn.WorkFlowyClientNexus.refresh_folder_cartographer_sync": "51ccfcd7864a73305ae8ca6f7637369230e767b40329c3a4c27c1cfff17e869b",
    "mgp._write_generated_markdown": "b3db34e382cd683ac29a2fc85597fca39ff6228c26da21e4aac8054824fe81e7",
    "mgp._run_phase8_refresh_inline": "a3bd6e0f45b42b59a5edad6bfb3529a10233f697407ea958dba0f9f7ed4db945",
    "cjg.launch_carto_refresh_job": "782e1ba0832e4417d872e35458fb6b7efe3912e30f5c7595ab1f34a42817db98",
    "srv._bulk_apply_per_file_inner_loop": "ea059d4ad7cafc37aca60001613491d29d2a1efe3e87bf1dc7c1f5ba100ee212",
    "srv.update_beacon_from_node": "0b71c7249607e6157009524f23467b8da47e0bb8873c1254904d347dacc6136f",
    "acn._detect_duplicate_source_beacon_ids": "494b3e18bb8c28c75553b5c233ba81d97a72eb0830f8f0d4aa65b7e65bedb833",
}
J_DELETED = {"ww.main", "mgp._launch_phase8_refresh_via_authority"}
J_CHANGED = "mgp.run_markdown_generate_pipeline"
J_LAUNCHER_FULL = "e1eae5325392596d22991c9fd088365ee07e4ace5b27d7cb888f40551cb083f3"

# Measured by git-show 7afe1f4 + exactly the six §6.2.1 wrapper dispositions.
# Never generated from the implementing tree. Retirement pins its unchanged
# exact-path/below-floor deletion tail; its new nonwaiting prefix is runtime tested.
COHERENCE_BASE_PINS = {
    "coherence/schema.py::initialize_manifest_if_absent": "47d84130ef531c941068b3f11a914bfe9276f904e10090b4156607e8df1b396b",
    "coherence/barrier.py::raise_global_dirty_barrier": "0b14e20d1f83944c7711d9e6197898c4f0533eae64343724921ae019118821cc",
    "coherence/barrier.py::_seal_recovery_or_barrier": "3c69408234f37b97e348517a6bfa08e03176461407a65f346cc7fbc233468961",
    "coherence/journal_store.py::append_journal_transaction": "226355742bac619e887641859af8bf1af767dc3fc53115d9c248a19356d457d0",
    "coherence/journal_store.py::retire_incorporated_journal_records": "c1402773b76820c25daed6998b8981056748cb37f6fa79fc6c0fdad15dfe73b7",
    "coherence/checkpoint.py::request_checkpoint_if_due": "1683d679d838e4947bf097c422f539709b4515111d0f525698dfdf81283637e2",
}


def _coherence_base_fingerprint(source, name):
    node = copy.deepcopy(qualified_definitions(source)[name])
    if name == "retire_incorporated_journal_records":
        index = next(i for i, stmt in enumerate(node.body) if isinstance(stmt, ast.Assign)
                     and any(isinstance(t, ast.Name) and t.id == "retired" for t in stmt.targets))
        node.body = node.body[index:]
    for part in ast.walk(node):
        if isinstance(part, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and part.body:
            first = part.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                part.body.pop(0)
    return hashlib.sha256(ast.dump(node, include_attributes=False).encode()).hexdigest()


@pytest.mark.parametrize("key", COHERENCE_BASE_PINS)
def test_cut2b_coherence_transactions_preserve_base(key):
    path, name = key.split("::")
    source = (ROOT / PACKAGE / path).read_text(encoding="utf-8")
    assert _coherence_base_fingerprint(source, name) == COHERENCE_BASE_PINS[key], key


@pytest.mark.parametrize("key", COHERENCE_BASE_PINS)
def test_cut2b_coherence_base_pins_reject_mutants(key):
    path, name = key.split("::")
    source = (ROOT / PACKAGE / path).read_text(encoding="utf-8")
    tree = ast.parse(source)
    target = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    target.body.append(ast.parse("_unregistered_computation()", mode="exec").body[0])
    fingerprint = _coherence_base_fingerprint(ast.unparse(tree), name)
    if os.environ.get("CUT2B_NEUTRALIZE_COHERENCE_PINS"):
        fingerprint = COHERENCE_BASE_PINS[key]
    assert fingerprint != COHERENCE_BASE_PINS[key], f"coherence BASE pin missed {key}"


def _coherence_plane_offenders(sources):
    offenders = []
    for path, source in sources.items():
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in {"coherence_lock", "_ensure_mutex_seed"}:
                offenders.append(f"retired coherence definition {path}:{node.name}")
            if isinstance(node, (ast.Name, ast.Attribute)) and (getattr(node, "id", None) or getattr(node, "attr", None)) == "coherence_mutex":
                offenders.append(f"retired coherence path {path}")
            if isinstance(node, ast.Constant) and node.value == "coherence.mutex":
                offenders.append(f"retired coherence path {path}")
            if isinstance(node, (ast.ImportFrom, ast.Import)) and any(a.name == "coherence_lock" for a in node.names):
                offenders.append(f"retired coherence import {path}")
    return offenders


def test_cut2b_coherence_plane_is_physically_absent():
    sources = {str(p.relative_to(ROOT)): p.read_text(encoding="utf-8")
               for p in (ROOT / PACKAGE / "coherence").glob("*.py")}
    assert _coherence_plane_offenders(sources) == []


@pytest.mark.parametrize("injection,offender", [
    ("def coherence_lock(paths):\n    pass\n", "retired coherence definition"),
    ("def _ensure_mutex_seed(paths):\n    pass\n", "retired coherence definition"),
    ("_path = 'coherence.mutex'\n", "retired coherence path"),
    ("_path = paths.coherence_mutex\n", "retired coherence path"),
    ("from .paths import coherence_lock\n", "retired coherence import"),
])
def test_cut2b_coherence_absence_tripwire_rejects_reintroduction(injection, offender):
    found = _coherence_plane_offenders({"source-copy.py": injection})
    if os.environ.get("CUT2B_NEUTRALIZE_COHERENCE_ABSENCE"):
        found = []
    assert any(offender in row for row in found), (offender, found)


def _coherence_scope_offenders(sources, *, inventory=True):
    offenders, sites = [], {}
    forbidden = {"_send_workflowy_write", "run_carto_cpu", "to_thread", "run_in_executor", "sleep", "send", "send_json"}
    for path, source in sources.items():
        tree = ast.parse(source)
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncWith) or not any(
                isinstance(item.context_expr, ast.Call) and isinstance(item.context_expr.func, ast.Name)
                and item.context_expr.func.id == "coherence_lock_async" for item in node.items
            ):
                continue
            cursor, owner = node, "<module>"
            while cursor in parents:
                cursor = parents[cursor]
                if isinstance(cursor, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    owner = cursor.name
                    break
            key = path + "::" + owner
            sites[key] = sites.get(key, 0) + 1
            for statement in node.body:
                for child in ast.walk(statement):
                    if isinstance(child, (ast.Await, ast.AsyncFor, ast.AsyncWith)):
                        offenders.append(f"await in coherence span {key}")
                    if isinstance(child, ast.Call):
                        leaf = getattr(child.func, "id", None) or getattr(child.func, "attr", None)
                        if leaf in forbidden:
                            offenders.append(f"forbidden work in coherence span {key}:{leaf}")
            cursor = node
            while cursor in parents:
                cursor = parents[cursor]
                if isinstance(cursor, (ast.With, ast.AsyncWith)) and any(
                    "publisher" in ast.unparse(item.context_expr) or "_mutex" in ast.unparse(item.context_expr)
                    for item in cursor.items
                ):
                    offenders.append(f"reverse coherence/publisher order {key}")
    expected = {
        "barrier.py::hard_stop_state": 1, "barrier.py::raise_global_dirty_barrier_async": 1,
        "checkpoint.py::_acquire_checkpoint_claim": 1, "checkpoint.py::run_checkpoint_rotation": 3,
        "refresh_authority.py::_write_claim_status": 1, "refresh_authority.py::_acquire_or_join": 1,
        "refresh_authority.py::_own_full_refresh": 1, "refresh_authority.py::run_compat_patch": 1,
        "epoch_publisher.py::publish_epoch": 1,
    }
    if inventory and sites != expected and not os.environ.get("CUT2B_NEUTRALIZE_LOCK_INVENTORY"):
        offenders.append(f"coherence site inventory: {sites}")
    return offenders


def test_cut2b_short_lock_order_and_scope():
    """Coherence subpiece; admission closure joins with this gate (§9.9.3)."""
    sources = {p.name: p.read_text(encoding="utf-8") for p in (ROOT / PACKAGE / "coherence").glob("*.py")}
    assert _coherence_scope_offenders(sources) == []
    assert _admission_scope_offenders(_production_sources()) == []
    await_copy = {
        "src/workflowy_mcp/injected.py":
            "async def admit_carto_job(paths):\n"
            "    async with admission_lock(paths):\n"
            "        await io()\n"
    }
    assert any(
        "await in admission span" in row
        for row in _admission_scope_offenders(await_copy, inventory=False)
    ), "admission await probe missed"
    io_copy = {
        "src/workflowy_mcp/injected.py":
            "async def admit_carto_job(paths):\n"
            "    async with admission_lock(paths):\n"
            "        run_carto_cpu('work', callback)\n"
    }
    assert any(
        "forbidden work in admission span" in row
        for row in _admission_scope_offenders(io_copy, inventory=False)
    ), "admission IO probe missed"


def test_cut2b_admission_lock_site_inventory_rejects_drift():
    """The three async admission fronts are a closed, exact lock-site inventory."""
    source = "async def injected(paths):\n    async with admission_lock(paths):\n        pass\n"
    found = _admission_scope_offenders({"src/workflowy_mcp/injected.py": source})
    assert any("admission lock site inventory" in row for row in found), found


@pytest.mark.parametrize("body,offender", [
    ("async with coherence_lock_async(paths):\n        await io()", "await in coherence span"),
    ("async with coherence_lock_async(paths):\n        run_carto_cpu('work', callback)", "forbidden work in coherence span"),
    ("with publisher._mutex:\n        async with coherence_lock_async(paths):\n            pass", "reverse coherence/publisher order"),
])
def test_cut2b_coherence_scope_rejects_await_io_and_reverse_order(body, offender):
    source = "async def injected(paths, publisher):\n    " + body + "\n"
    found = _coherence_scope_offenders({"source-copy.py": source}, inventory=False)
    if os.environ.get("CUT2B_NEUTRALIZE_LOCK_SCOPE"):
        found = []
    assert any(offender in row for row in found), (offender, found)


def test_cut2b_coherence_scope_inventory_rejects_site_drift():
    """Every admitted coherence span is in the closed inventory, none invented."""
    source = "async def injected(paths):\n    async with coherence_lock_async(paths):\n        pass\n"
    found = _coherence_scope_offenders({"source-copy.py": source})
    assert any("coherence site inventory" in row for row in found), found


# ---------------------------------------------------------------------------
# 2B-2 executable negatives: the one memory ownership authority, its exact
# file-only entries, and the retired persisted-file plane (§9.9.3).
# These are staged for the 2B-2 subset: the whole-unit negative postconditions
# (governor, owner family, snapshot proof, harness) stay open until 2B-3/2B-5.
# ---------------------------------------------------------------------------
PRODUCTION_ROOT = ROOT / "src"
CORPORA = ("tests/beacon_robustness_corpus", "tests/beacon_seams_corpus")

# File-qualified retired identities, each at its former file (§9.9.3). A
# definition, import, attribute or executable reference is a violation.
CUT2B_RETIRED_2B2 = {
    "src/workflowy_mcp/carto_job_governance.py": frozenset({
        "CleanupAttemptResult", "_PostClaimAdmissionFailure", "SweepResult",
        "validate_claim", "validate_cancellation_sentinel", "validate_q3_lease",
        "_artifact_key_for_record", "build_claim", "claim_path_for", "write_claim", "read_claim",
        "tombstone_path_for", "write_tombstone_max_merge", "read_tombstone",
        "cancellation_sentinel_path", "create_cancellation_sentinel",
        "read_cancellation_sentinel", "delete_cancellation_sentinel",
        "build_q3_lease", "q3_lease_path_for", "write_q3_lease", "read_q3_lease",
        "_InteractiveClaimSnapshot", "_interactive_claim_paths", "_claim_directory_stamp",
        "_project_interactive_claim", "_warn_interactive_claim_problems",
        "read_interactive_carto_claims", "invalidate_interactive_carto_claims",
        "publish_interactive_carto_claims",
        "_find_claim_files", "_find_lease_files", "_find_tombstone_files", "_read_carto_jobs",
        "_job_by_id", "_finalize_claim_locked_outcome", "finalize_claim_locked",
        "finalize_claim", "_claim_spawn_grace_active", "_persist_reaped_status",
        "_legacy_job_age", "sweep_region_governance_locked", "sweep_region_governance",
        "_claim_candidates_for_job", "inspect_carto_job_liveness", "carto_cancel_requested",
        "finalize_cancelled_job_claim", "_exact_job_file_in_cmdline",
        "cleanup_carto_auxiliary_artifacts_locked", "cleanup_carto_auxiliary_artifacts",
        "acquire_q3_leases", "acquire_q3_leases_locked", "_release_q3_leases_locked_outcomes",
        "_release_q3_leases_impl", "release_q3_leases", "release_q3_leases_locked",
        "pending_cleanup_obligations", "_clear_cleanup_obligation",
        "_cleanup_obligation_supervisor", "_cleanup_supervisor_done",
        "_schedule_cleanup_obligation", "_queue_q3_release_obligations",
        "_queue_claim_finalize_obligation", "_safe_claim_id", "retry_cleanup_obligations_async",
        "_find_job_file_by_id", "_raise_for_sweep_blockers", "_validated_continuation_parent",
        "_merge_job_identity", "_persist_governance_cleanup_failure",
        "os_lock", "async_os_lock",
    }),
    "src/workflowy_mcp/server.py": frozenset({
        "_read_carto_heartbeat_diagnostic", "_sweep_carto_governance",
        "_carto_account_scope_and_env",
    }),
    "src/workflowy_mcp/config.py": frozenset({"_carto_cancel_sentinel_exists"}),
    "src/workflowy_mcp/coherence/paths.py": frozenset({
        "coherence_lock", "_ensure_mutex_seed", "coherence_mutex",
    }),
    "src/workflowy_mcp/client/api_client_core.py": frozenset({"_adopt_coherence_head"}),
    "src/workflowy_mcp/coherence/operation_cache.py": frozenset({
        "pin_worker_operation_cache", "_adopt_phase8",
    }),
    "src/workflowy_mcp/markdown_generate_pipeline.py": frozenset({
        "_launch_phase8_refresh_via_authority",
    }),
}
DELETED_MODULE_FILES = (
    "src/workflowy_mcp/weave_worker.py",
    "src/workflowy_mcp/coherence/adoption.py",
)
SNAPSHOT_RETIRED = {
    "src/workflowy_mcp/carto_job_governance.py": frozenset({"load_usable_nodes_export_snapshot"}),
    "src/workflowy_mcp/server.py": frozenset({"_select_manifest_linked_snapshot"}),
    "src/workflowy_mcp/coherence/snapshot_store.py": frozenset({
        "CandidateSnapshotProof", "_stat_identity", "read_candidate_snapshot_proof",
        "verify_candidate_snapshot_identity", "_is_terminal_job_status",
    }),
}
for _snapshot_file, _snapshot_names in SNAPSHOT_RETIRED.items():
    CUT2B_RETIRED_2B2[_snapshot_file] = CUT2B_RETIRED_2B2.get(_snapshot_file, frozenset()) | _snapshot_names
# §6.6/§9.9.3 literal census. write_slot.mutex stays until the 2B-3 scheduler.
RETIRED_ARTIFACT_LITERALS = (
    "coherence.mutex", "admission.mutex", ".refresh_locks", ".q3_leases",
    ".refresh_tombstones", ".cancel_requests", ".heartbeats", ".refresh_claims",
    "refresh_publication", ".mutation_leases",
)
RETAINED_DURABLE_WRITERS = {
    "src/workflowy_mcp/carto_job_governance.py": {"atomic_write_text", "atomic_write_json"},
    "src/workflowy_mcp/config.py": {"merge_write_carto_job_status"},
}
RETAINED_ARTIFACT_NAMES = {
    "src/workflowy_mcp/carto_write_governor.py": {"write_breaker.json", "write_governor.json"},
}
# The one registry's containers may be written only by these private helpers.
REGISTRY_AUTHORITY_NAMES = frozenset({
    "_LOCKS", "_governance_holds", "_reserve_carto_hold", "_acquire_q3_holds",
    "_release_q3_holds", "_finalize_carto_hold", "_carto_hold_protection",
    "_require_carto_hold", "_reset_carto_region_binding", "_governance_cooldowns",
    "registry_held_regions", "registry_held_keys",
})
OFFLOAD_HEADS = frozenset({"to_thread", "run_in_executor", "submit", "Thread", "run_carto_cpu"})
REGION_BINDING_ALLOWED = frozenset({
    ("workflowy_mcp.mutation_locks", "_RegionHold"),
    ("workflowy_mcp.mutation_locks", "_acquire_region_set"),
    ("workflowy_mcp.mutation_locks", "mutation_region_locks"),
    ("workflowy_mcp.mutation_locks", "_reset_carto_region_binding"),
})
HOLD_APPEND_ALLOWED = frozenset({
    ("workflowy_mcp.mutation_locks", "_acquire_region_set"),
    ("workflowy_mcp.mutation_locks", "mutation_region_locks"),
})


def _production_sources():
    return {
        path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted((PRODUCTION_ROOT / "workflowy_mcp").rglob("*.py"))
    }


def _retired_identity_offenders(sources):
    offenders = []
    for relative in DELETED_MODULE_FILES:
        if relative in sources or (ROOT / relative).exists():
            offenders.append((relative, "retired module"))
    for relative, names in CUT2B_RETIRED_2B2.items():
        source = sources.get(relative)
        if source is None:
            continue
        tree = ast.parse(source, filename=relative)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name in names:
                    offenders.append((relative, node.name, "retired definition"))
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                if any((alias.asname or alias.name.rsplit(".", 1)[-1]) in names for alias in node.names):
                    offenders.append((relative, "retired import"))
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in names:
                offenders.append((relative, node.id, "retired reference"))
            elif isinstance(node, ast.Attribute) and node.attr in names:
                offenders.append((relative, node.attr, "retired reference"))
    return offenders


def _retired_actor_offenders(test_sources=None):
    """Executable `-c` payloads in tests may not name a retired identity."""
    from test_mutation_leases_s05_fences import _actor_sources

    if os.environ.get("CUT2B_NEUTRALIZE_RETIRED_ACTORS"):
        return []  # Test-only fence sensitivity.

    names = set().union(*CUT2B_RETIRED_2B2.values())
    offenders = []
    if test_sources is None:
        test_sources = {
            path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
            for path in sorted((ROOT / "tests").rglob("*.py"))
            if not any(
                path.relative_to(ROOT).as_posix().startswith(corpus) for corpus in CORPORA
            )
        }
    for relative, text in sorted(test_sources.items()):
        try:
            tree = ast.parse(text)
        except SyntaxError:  # pragma: no cover - an unparseable test is not an actor
            continue
        exempt = _cf16_witness_lines(tree)
        for line, payload in _actor_sources(tree, with_origins=True):
            if line in exempt:
                continue
            for name in names:
                if re.search(rf"\b{re.escape(name)}\b", payload):
                    offenders.append((relative, name))
    return offenders


def _cf16_witness_lines(tree):
    """The CF-16 witness's own retired-name payload is named test data."""
    lines = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "test_static_actor_sink_scans_replace_assembled_payloads"
        ):
            for call in ast.walk(node):
                if not isinstance(call, ast.Call):
                    continue
                name = call.func.id if isinstance(call.func, ast.Name) else getattr(call.func, "attr", "")
                if name in {"launch_actor", "run_actor", "launch_subprocess", "Popen", "run",
                            "check_call", "check_output"}:
                    lines.add(call.lineno)
    return lines


def _snapshot_offenders(sources):
    """§6.4: physical proof/selector absence, one parse, no job GC edge."""
    if os.environ.get("CUT2B_NEUTRALIZE_SNAPSHOT_FENCE"):
        return []
    retired = set().union(*SNAPSHOT_RETIRED.values())
    offenders = []
    for relative, source in sources.items():
        tree = ast.parse(source)
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in retired:
                offenders.append(f"retired snapshot identity {relative}:{node.name}")
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if alias.name.rsplit('.', 1)[-1] in retired:
                        offenders.append(f"retired snapshot identity {relative}:{alias.name}")
            if isinstance(node, (ast.Name, ast.Attribute)):
                name = getattr(node, "id", None) or getattr(node, "attr", None)
                if name in retired:
                    offenders.append(f"retired snapshot identity {relative}:{name}")
            if isinstance(node, ast.Call) and any(
                kw.arg == "publication_kind" and isinstance(kw.value, ast.Constant) and kw.value.value == "job_basis"
                for kw in node.keywords
            ):
                offenders.append(f"job-basis producer {relative}:{node.lineno}")
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if relative.endswith("coherence/epoch_publisher.py") and function.name == "publish_epoch":
                reads = []
                for node in ast.walk(function):
                    if not isinstance(node, ast.Call):
                        continue
                    name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                    if name not in {"read_snapshot_envelope", "open", "stat", "read_bytes", "read_text"}:
                        continue
                    reads.append(node)
                    cursor = node
                    while cursor in parents:
                        cursor = parents[cursor]
                        if isinstance(cursor, ast.AsyncWith):
                            offenders.append(f"in-lock candidate read/stat {relative}:{node.lineno}")
                            break
                if len(reads) != 1 or (getattr(reads[0].func, "id", None) != "read_snapshot_envelope"):
                    offenders.append(f"single candidate parse {relative}: {len(reads)}")
            if relative.endswith("coherence/snapshot_store.py") and function.name == "collect_protected_snapshot_paths":
                for node in ast.walk(function):
                    if isinstance(node, ast.Call):
                        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                        if name in {"glob", "rglob", "_read_job_payload", "_is_terminal_job_status"}:
                            offenders.append(f"job scan {relative}:{node.lineno}")
                    if isinstance(node, ast.Constant) and node.value in {"snapshot_path", "status"}:
                        offenders.append(f"job scan {relative}:{node.lineno}")
    return offenders


def test_cut2b_snapshot_negative_postconditions():
    assert _snapshot_offenders(_production_sources()) == []


@pytest.mark.parametrize("relative,name", [(path, name) for path, names in SNAPSHOT_RETIRED.items() for name in sorted(names)])
def test_cut2b_snapshot_deleted_identity_tripwire(relative, name):
    found = _snapshot_offenders({relative: f"def {name}():\n    pass\n"})
    assert any("retired snapshot identity" in row and name in row for row in found), (name, found)


@pytest.mark.parametrize("relative,source,offender", [
    ("src/workflowy_mcp/coherence/epoch_publisher.py", "async def publish_epoch(paths):\n    envelope = read_snapshot_envelope(candidate)\n    async with coherence_lock_async(paths):\n        again = read_snapshot_envelope(candidate)\n", "in-lock candidate read/stat"),
    ("src/workflowy_mcp/coherence/epoch_publisher.py", "async def publish_epoch(paths):\n    pass\n", "single candidate parse"),
    ("src/workflowy_mcp/coherence/epoch_publisher.py", "from .snapshot_store import read_candidate_snapshot_proof as parse\n", "retired snapshot identity"),
    ("src/workflowy_mcp/server.py", "write_snapshot_candidate(path, payload, publication_kind='job_basis')\n", "job-basis producer"),
    ("src/workflowy_mcp/coherence/snapshot_store.py", "def collect_protected_snapshot_paths(root):\n    return root.glob('*.json')\n", "job scan"),
])
def test_cut2b_snapshot_reintroduction_mutations_are_rejected(relative, source, offender):
    found = _snapshot_offenders({relative: source})
    assert any(offender in row for row in found), (offender, found)


def test_cut2b_2b2_negative_postconditions():
    """Staged 2B-2 subset of §6.6's negatives (whole-unit final stays open)."""
    sources = _production_sources()
    assert _retired_identity_offenders(sources) == []
    assert _retired_actor_offenders() == []
    for relative in DELETED_MODULE_FILES:
        assert not (ROOT / relative).exists(), f"retired module is present: {relative}"


@pytest.mark.parametrize(
    "relative,name",
    [
        (relative, name)
        for relative, names in sorted(CUT2B_RETIRED_2B2.items())
        for name in sorted(names)
    ],
)
def test_cut2b_reintroduction_mutations_are_rejected(relative, name):
    if name in {"coherence_mutex"}:
        injection = "\n\ndef injected(paths):\n    return paths.coherence_mutex\n"
    else:
        injection = f"\n\ndef {name}():\n    pass\n"
    found = _retired_identity_offenders({relative: injection})
    if os.environ.get("CUT2B_NEUTRALIZE_RETIRED_IDENTITIES"):
        found = []  # Test-only fence sensitivity.
    assert any(name in str(row) for row in found), (relative, name, found)


def test_cut2b_retired_actor_sink_rejects_source_copy():
    """An executable -c payload naming a retired identity is a real reintroduction."""
    source = (
        'PAYLOAD = "from workflowy_mcp.carto_job_governance import build_claim\\n"\n'
        'subprocess.Popen([sys.executable, "-c", PAYLOAD])\n'
    )
    found = _retired_actor_offenders({"tests/injected_actor_test.py": source})
    assert any("build_claim" in str(row) for row in found), found


def _offload_registry_offenders(sources):
    """§14 D: no registry authority or writable registry inside a data worker."""
    if os.environ.get("CUT2B_NEUTRALIZE_REGISTRY_OFFLOAD"):
        return []  # Test-only fence sensitivity.
    offenders = []
    for relative, source in sorted(sources.items()):
        if not relative.startswith("src/"):
            continue
        tree = ast.parse(source, filename=relative)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            leaf = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            if leaf not in OFFLOAD_HEADS:
                continue
            argument_names = {
                child.id for argument in [*node.args, *(keyword.value for keyword in node.keywords)]
                for child in ast.walk(argument) if isinstance(child, ast.Name)
            } | {
                child.attr for argument in [*node.args, *(keyword.value for keyword in node.keywords)]
                for child in ast.walk(argument) if isinstance(child, ast.Attribute)
            }
            hit = argument_names & REGISTRY_AUTHORITY_NAMES
            if hit:
                offenders.append((relative, node.lineno, sorted(hit)))
    return offenders


def _hold_constructor_offenders(sources):
    """§6.2.2: reservation/Q3 holds are created with an empty graph."""
    if os.environ.get("CUT2B_NEUTRALIZE_FILE_ONLY_GRAPH"):
        return []  # Test-only fence sensitivity.
    source = sources.get("src/workflowy_mcp/mutation_locks.py")
    if source is None:
        return []
    offenders = []

    def visit(node, scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = (*scope, node.name)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_RegionHold"
        ):
            regions = node.args[2] if len(node.args) > 2 else next(
                (keyword.value for keyword in node.keywords if keyword.arg == "regions"), None
            )
            empty = isinstance(regions, (ast.Tuple, ast.List)) and not regions.elts
            file_only = ".".join(scope) in {"_reserve_carto_hold", "_acquire_q3_holds"}
            if file_only and not empty:
                offenders.append(("file-only hold with graph regions", ".".join(scope)))
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(ast.parse(source), ())
    return offenders


def _region_binding_offenders(sources):
    """§6.2.2/§14 C: one entry is rebound only by the existing door."""
    if os.environ.get("CUT2B_NEUTRALIZE_GRAPH_BINDING"):
        return []  # Test-only fence sensitivity.
    offenders = []
    for relative, source in sorted(sources.items()):
        if not relative.startswith("src/"):
            continue
        tree = ast.parse(source, filename=relative)
        module = relative[len("src/"):-3].replace("/", ".")

        def visit(node, scope):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                scope = (*scope, node.name)
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, ast.AnnAssign):
                targets = [node.target]
            else:
                targets = []
            for target in targets:
                if isinstance(target, ast.Attribute) and target.attr == "regions":
                    if (module, ".".join(scope)) not in REGION_BINDING_ALLOWED:
                        offenders.append((relative, ".".join(scope), "graph binding outside the door"))
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "append"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "holds"
                and (module, ".".join(scope)) not in HOLD_APPEND_ALLOWED
            ):
                offenders.append((relative, ".".join(scope), "hold append outside acquisition"))
            for child in ast.iter_child_nodes(node):
                visit(child, scope)

        visit(tree, ())
    return offenders


REGISTRY_TYPE_NAMES = frozenset({
    "_RegionHold", "_GovernanceHold", "_RegionRegistry", "_TaskLockState",
    "_RegionWaiter", "_LOCKS",
})


def _foreign_registry_type_offenders(sources):
    """§6.2.2: the registry entry/table types never escape mutation_locks."""
    if os.environ.get("CUT2B_NEUTRALIZE_REGISTRY_TYPES"):
        return []  # Test-only fence sensitivity.
    offenders = []
    for relative, source in sorted(sources.items()):
        if not relative.startswith("src/") or relative.endswith("mutation_locks.py"):
            continue
        for node in ast.walk(ast.parse(source, filename=relative)):
            if isinstance(node, ast.Name) and node.id in REGISTRY_TYPE_NAMES:
                offenders.append((relative, node.lineno, node.id))
            elif isinstance(node, ast.Attribute) and node.attr in REGISTRY_TYPE_NAMES:
                offenders.append((relative, node.lineno, node.attr))
            elif isinstance(node, (ast.Import, ast.ImportFrom)) and any(
                (alias.asname or alias.name.rsplit(".", 1)[-1]) in REGISTRY_TYPE_NAMES
                for alias in node.names
            ):
                offenders.append((relative, "retired import"))
    return offenders


def _single_registry_offenders(sources):
    """§6.2.2/§14 C: exactly one in-process registry, with graph-only projection."""
    if os.environ.get("CUT2B_NEUTRALIZE_SINGLE_REGISTRY"):
        return []  # Test-only fence sensitivity.

    source = sources.get("src/workflowy_mcp/mutation_locks.py")
    if source is None:
        return [("mutation_locks.py", "missing registry module")]
    tree = ast.parse(source)
    offenders = []
    registry_instances = [node for node in ast.walk(tree)
                          if isinstance(node, ast.Call)
                          and isinstance(node.func, ast.Name)
                          and node.func.id == "_RegionRegistry"]
    if len(registry_instances) != 1:
        offenders.append(("mutation_locks.py", "registry instance count", len(registry_instances)))
    declarations = [
        node for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_LOCKS" for target in node.targets)
    ]
    if len(declarations) != 1:
        offenders.append(("mutation_locks.py", "registry declaration count", len(declarations)))
    elif not (
        isinstance(declarations[0].value, ast.Call)
        and getattr(declarations[0].value.func, "id", None) == "_RegionRegistry"
    ):
        offenders.append(("mutation_locks.py", "registry type"))
    projection = next(
        (
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "registry_held_regions"
        ),
        None,
    )
    text = ast.unparse(projection) if projection is not None else ""
    for required in (
        "_LOCKS.holders.values()",
        "_real_graph_region",
        "for hold in _LOCKS.holders.values() for r in hold.regions",
    ):
        if required not in text:
            offenders.append(("registry_held_regions", required))
    return offenders


@pytest.mark.parametrize("mutation", ["extra-table", "fabricated-regions"])
def test_cut2b_single_registry_declaration_rejects_extra_table_and_fabricated_regions(mutation):
    path = "src/workflowy_mcp/mutation_locks.py"
    source = _production_sources()[path]
    if mutation == "extra-table":
        # Keep the actual graph projection intact: it must be the second table
        # alone, not an unrelated broken projection, that rejects this mutant.
        source += "\n_SECOND = _RegionRegistry()\n"
        diagnostic = "registry instance count"
    else:
        node = qualified_definitions(source)["registry_held_regions"]
        lines = source.splitlines(keepends=True)
        source = "".join(lines[:node.lineno - 1]) + "def registry_held_regions():\n    return []\n" + "".join(lines[node.end_lineno:])
        diagnostic = "_LOCKS.holders.values()"
    found = _single_registry_offenders({path: source})
    assert any(item[1] == diagnostic for item in found), ("single-registry declaration probe missed", mutation, found)


def test_cut2b_one_memory_ownership_authority_and_loop_callers():
    from test_carto_finalization_caller_closure import (
        REGISTRY_WRITE_CLOSURE, _registry_writes,
    )

    sources = _production_sources()
    locks = sources["src/workflowy_mcp/mutation_locks.py"]
    assert set(_registry_writes(sources)) == set(REGISTRY_WRITE_CLOSURE), (
        "registry write closure drifted", sorted(set(_registry_writes(sources)) ^ set(REGISTRY_WRITE_CLOSURE))
    )
    assert all(module == "workflowy_mcp.mutation_locks" for module, _name in _registry_writes(sources))
    assert _offload_registry_offenders(sources) == []
    assert _foreign_registry_type_offenders(sources) == []
    assert _hold_constructor_offenders(sources) == []
    assert _region_binding_offenders(sources) == []
    assert _single_registry_offenders(sources) == []
    # Independent source-copy sensitivity for each closed registry rule.
    assert _offload_registry_offenders({
        "src/workflowy_mcp/injected.py":
            "async def leaked():\n"
            "    await asyncio.to_thread(run_carto_cpu, _reserve_carto_hold)\n"
    }), "registry offload probe missed"
    assert _foreign_registry_type_offenders({
        "src/workflowy_mcp/injected.py": "def leaked():\n    return _RegionHold\n"
    }), "foreign registry type probe missed"
    assert _hold_constructor_offenders({
        "src/workflowy_mcp/mutation_locks.py":
            "def _reserve_carto_hold(token):\n"
            "    return _RegionHold(token, None, [region])\n"
    }), "file-only hold probe missed"
    assert _region_binding_offenders({
        "src/workflowy_mcp/injected.py":
            "def leaked(hold, regions):\n    hold.regions = regions\n"
    }), "graph binding probe missed"


def _retired_literal_offenders(sources):
    if os.environ.get("CUT2B_NEUTRALIZE_RETIRED_LITERALS"):
        return []  # Test-only fence sensitivity.
    offenders = []
    for relative, source in sorted(sources.items()):
        if not relative.startswith("src/"):
            continue
        for node in ast.walk(ast.parse(source, filename=relative)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for literal in RETIRED_ARTIFACT_LITERALS:
                    if literal in node.value:
                        offenders.append((relative, node.lineno, literal))
    return offenders


def _os_lock_caller_offenders(sources):
    if os.environ.get("CUT2B_NEUTRALIZE_OS_CALLERS"):
        return []  # Test-only fence sensitivity.
    allowed = {
        ("workflowy_mcp.server_bootstrap", "acquire_single_writer_guard"),
        ("workflowy_mcp.carto_write_governor", "CartoWriteGovernor._write_slot_lock"),
    }
    offenders = []
    for relative, source in sorted(sources.items()):
        if not relative.startswith("src/"):
            continue
        module = relative[len("src/"):-3].replace("/", ".")
        tree = ast.parse(source, filename=relative)

        def visit(node, scope):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                scope = (*scope, node.name)
            if isinstance(node, ast.Call):
                leaf = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
                if leaf in {"acquire_os_lock", "acquire_os_lock_async"} and (
                    module, ".".join(scope)
                ) not in allowed:
                    offenders.append((relative, node.lineno, leaf))
            for child in ast.iter_child_nodes(node):
                visit(child, scope)

        visit(tree, ())
    return offenders


def test_cut2b_persisted_file_writers_are_closed():
    sources = _production_sources()
    assert _retired_literal_offenders(sources) == []
    assert _os_lock_caller_offenders(sources) == []
    # Independent source-copy sensitivity for the two positive tripwires.
    assert _retired_literal_offenders(
        {"src/workflowy_mcp/injected.py": "PATH = '.q3_leases/held.json'\n"}
    ), "retired-artifact literal probe missed"
    assert _os_lock_caller_offenders(
        {"src/workflowy_mcp/injected.py": "def own(path):\n    acquire_os_lock(path, timeout_seconds=0)\n"}
    ), "foreign OS-lock acquisition probe missed"
    for relative, names in RETAINED_DURABLE_WRITERS.items():
        defined = {
            node.name for node in ast.walk(ast.parse(sources[relative]))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert names <= defined, (relative, sorted(names - defined))
    for relative, literals in RETAINED_ARTIFACT_NAMES.items():
        text = sources[relative]
        for literal in literals:
            assert literal in text, (relative, literal)
    from test_cut_2a_fences import _definitions

    governance_paths = _definitions(sources["src/workflowy_mcp/carto_job_governance.py"])["GovernancePaths"][0]
    fields = {
        member.target.id for member in governance_paths.body
        if isinstance(member, ast.AnnAssign) and isinstance(member.target, ast.Name)
    }
    assert fields == {"jobs_root"}, sorted(fields)


def _admission_scope_offenders(sources, *, inventory=True):
    """§6.2.1: an admission span is synchronous loop work, never IO or a wait."""
    if os.environ.get("CUT2B_NEUTRALIZE_ADMISSION_SCOPE"):
        return []  # Test-only fence sensitivity.
    offenders, sites = [], {}
    forbidden = {"_send_workflowy_write", "run_carto_cpu", "to_thread", "run_in_executor",
                 "sleep", "send", "send_json", "coherence_lock_async", "admission_lock"}
    for relative, source in sorted(sources.items()):
        tree = ast.parse(source, filename=relative)
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncWith) or not any(
                isinstance(item.context_expr, ast.Call)
                and ((isinstance(item.context_expr.func, ast.Name) and item.context_expr.func.id == "admission_lock")
                     or (isinstance(item.context_expr.func, ast.Attribute) and item.context_expr.func.attr == "admission_lock"))
                for item in node.items
            ):
                continue
            owner, cursor = "<module>", node
            while cursor in parents:
                cursor = parents[cursor]
                if isinstance(cursor, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    owner = cursor.name
                    break
            key = relative + "::" + owner
            sites[key] = sites.get(key, 0) + 1
            for statement in node.body:
                for child in ast.walk(statement):
                    if isinstance(child, (ast.Await, ast.AsyncFor, ast.AsyncWith)):
                        offenders.append(f"await in admission span {key}")
                    if isinstance(child, ast.Call):
                        leaf = getattr(child.func, "id", None) or getattr(child.func, "attr", None)
                        if leaf in forbidden:
                            offenders.append(f"forbidden work in admission span {key}:{leaf}")
    if inventory:
        # §6.2.1/§14.2: exactly the three async fronts take the short admission
        # lock; no other function may join it, and none may be missed.
        expected = {
            "src/workflowy_mcp/carto_job_governance.py::acquire_q3_leases_async": 1,
            "src/workflowy_mcp/carto_job_governance.py::negative_exact_intent_gate": 1,
            "src/workflowy_mcp/carto_job_governance.py::admit_carto_job": 1,
        }
        if sites != expected and not os.environ.get("CUT2B_NEUTRALIZE_ADMISSION_INVENTORY"):
            offenders.append(f"admission lock site inventory: {sites}")
    return offenders


def assert_worker_absent(path):
    """Shared exact absence tripwire for the normalized S06/N06/force inventories."""
    assert not path.exists(), f"retired worker file is present: {path}"


def test_cut2b_worker_absence_tripwire_rejects_source_copy(tmp_path):
    import inspect
    path = tmp_path / "weave_worker.py"
    path.write_text("async def main():\n    pass\n", encoding="utf-8")
    source = inspect.getsource(assert_worker_absent)
    if os.environ.get("CUT2B_NEUTRALIZE_WORKER_TRIPWIRE"):
        source = source.replace("assert not path.exists()", "assert True")
    namespace = {}
    exec(source, namespace)
    with pytest.raises(AssertionError, match="retired worker file"):
        namespace["assert_worker_absent"](path)


def qualified_definitions(source):
    """Resolve definitions with enclosing class/function identity, not bare names."""
    result = {}

    def visit(node, scope=""):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{scope}.{child.name}" if scope else child.name
                result[name] = child
                visit(child, name)
            else:
                visit(child, scope)

    visit(ast.parse(source))
    return result


def definition_record(source, qualname):
    """Use the existing J UTF-8 normalized-line hash convention."""
    node = qualified_definitions(source)[qualname]
    lines = source.splitlines(keepends=True)
    digest = lambda value: hashlib.sha256(value.encode("utf-8")).hexdigest()
    return {
        "present": True, "qualname": qualname, "range": [node.lineno, node.end_lineno],
        "body_sha256": digest("".join(lines[node.body[0].lineno - 1:node.end_lineno])),
        "sha256": digest("".join(lines[node.lineno - 1:node.end_lineno])),
        "ast_sha256": digest(ast.dump(node, include_attributes=False)),
    }


def j_sources():
    return {path: (ROOT / path).read_text(encoding="utf-8")
            for path in ALIASES.values() if (ROOT / path).exists()}


def verify_j_pins(sources):
    """These independent BASE pins cannot be weakened by editing the manifest."""
    if os.environ.get("CUT2B_NEUTRALIZE_J_PINS"):
        return  # Test-only fence sensitivity; never product source execution.
    assert len(J_PINS) == 14 + 3
    for key, expected in J_PINS.items():
        alias, qualname = key.split(".", 1)
        actual = definition_record(sources[ALIASES[alias]], qualname)
        assert actual["body_sha256"] == expected, f"J independent body pin: {key}"
        if key == "cjg.launch_carto_refresh_job":
            assert actual["sha256"] == J_LAUNCHER_FULL, f"J launcher full-definition pin: {key}"


def verify_j_register(sources, manifest):
    """Exactly two absences and CF-44, without a fourth protected exception."""
    if os.environ.get("CUT2B_NEUTRALIZE_J_REGISTER"):
        return  # Test-only fence sensitivity; never a production exception policy.
    assert len(manifest["protected"]) == 17
    assert ALIASES["ww"] not in sources, "retired worker file is present"
    pipeline = qualified_definitions(sources[ALIASES["mgp"]])
    assert "_launch_phase8_refresh_via_authority" not in pipeline, "retired phase8 launcher is present"
    for row in manifest["protected"]:
        key, current = row["key"], row["versions"]["merged"]
        if key in J_DELETED:
            assert current == {"present": False}, key
            continue
        assert current["present"], key
        actual = definition_record(sources[row["file"]], current["qualname"])
        for field in ("qualname", "range", "body_sha256", "sha256", "ast_sha256"):
            assert current[field] == actual[field], (key, field)
        if key == J_CHANGED:
            assert current["body_sha256"] != row["versions"]["main"]["body_sha256"], key
        else:
            assert current["body_sha256"] == row["versions"]["main"]["body_sha256"], f"fourth J exception: {key}"
    assert {key for key in manifest["named_dispositions"] if key.startswith("cut2b:")} == {
        "cut2b:" + key for key in J_DELETED | {J_CHANGED}
    }, "fourth J disposition"


@pytest.mark.asyncio
async def test_unpopulated_sentinel_moves_without_adoption_import(tmp_path, monkeypatch):
    """The real fresh client refuses capture until local publication; imports stay cache-only."""
    from pydantic import SecretStr
    from workflowy_mcp import carto_job_governance as governance
    from workflowy_mcp.client import api_client_core as core
    from workflowy_mcp.coherence import cache_view
    from workflowy_mcp.coherence.errors import CoherenceStateMissingError
    from workflowy_mcp.coherence.operation_cache import capture_operation_cache
    from workflowy_mcp.models import APIConfiguration

    monkeypatch.setattr(governance, "get_cartographer_jobs_dir", lambda: tmp_path / "jobs")
    monkeypatch.setattr(core, "get_runtime_subdir", lambda *parts: tmp_path.joinpath(*parts))
    if os.environ.get("CUT2B_NEUTRALIZE_SENTINEL_MOVE"):
        monkeypatch.setattr(cache_view, "UNPOPULATED_EPOCH_ID", "f" * 32)
    client = core.WorkFlowyClientCore(APIConfiguration(
        api_key=SecretStr("cut2b-isolated-fixture"), base_url="https://cut2b.invalid/api/v1"))
    view = client._cache_view_publisher.capture()
    assert (view.epoch_number, view.epoch_id, view.adopted_sequence) == (0, "0" * 32, 0)
    assert view.nodes_export == {"nodes": []} and view.account_scope_id == client._safe_account_scope_id()
    assert cache_view.is_unpopulated_view(view)
    with pytest.raises(CoherenceStateMissingError, match="cache refresh"):
        await capture_operation_cache(client, "cut2b-empty")
    published = client._publish_lineage_view(
        {"nodes": [{"id": "cut2b", "name": "populated"}]}, epoch_number=1,
        epoch_id="e" * 32, adopted_sequence=0, snapshot_timestamp=None)
    assert (await capture_operation_cache(client, "cut2b-populated")).view is published
    assert not (ROOT / PACKAGE / "coherence/adoption.py").exists()
    tree = ast.parse((ROOT / PACKAGE / "coherence/cache_view.py").read_text())
    for name in ("unpopulated_cache_view", "is_unpopulated_view"):
        assert len([node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name]) == 1
    assert len([node for node in ast.walk(tree) if isinstance(node, ast.Name) and
                isinstance(node.ctx, ast.Store) and node.id == "UNPOPULATED_EPOCH_ID"]) == 1
    environment = os.environ.copy()
    for key in ("WORKFLOWY_API_KEY", "WORKFLOWY_NEXUS_CONFIG", "WORKFLOWY_BROKER_TOKEN_FILE",
                "WORKFLOWY_MCP_BEARER", "WORKFLOWY_MCP_HTTP_DIAL_HOST"):
        environment.pop(key, None)
    environment["PYTHONPATH"] = str(ROOT / "src")
    script = "import sys; import workflowy_mcp.coherence; assert 'workflowy_mcp.server' not in sys.modules; assert 'workflowy_mcp.coherence.adoption' not in sys.modules"
    child = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=environment,
                           capture_output=True, text=True, timeout=30)
    assert child.returncode == 0, child.stderr


def test_cut2b_j_unchanged_bodies_and_seams():
    verify_j_pins(j_sources())


@pytest.mark.parametrize("key", tuple(J_PINS))
def test_cut2b_j_fence_rejects_untouched_body_and_seam_mutations(key):
    sources = j_sources()
    manifest = json.loads((ROOT / "tests/beacon_robustness_u09_manifest.json").read_text())
    alias, qualname = key.split(".", 1)
    path = ALIASES[alias]
    source = sources[path]
    node = qualified_definitions(source)[qualname]
    lines = source.splitlines(keepends=True)
    indent = " " * node.body[0].col_offset
    lines.insert(node.body[0].lineno - 1, indent + "pass  # cut2b body mutant\n")
    sources[path] = "".join(lines)
    for row in manifest["protected"]:
        if row["file"] == path and row["versions"]["merged"].get("qualname") == qualname:
            row["versions"]["merged"].update(definition_record(sources[path], qualname))
    with pytest.raises(AssertionError, match=key.replace(".", r"\.")):
        verify_j_pins(sources)


@pytest.mark.parametrize("mutant", ["fourth_exception", "fourth_body", "worker", "phase8"])
def test_cut2b_j_register_rejects_extra_exception_and_retired_definition(mutant):
    sources = j_sources()
    manifest = copy.deepcopy(json.loads((ROOT / "tests/beacon_robustness_u09_manifest.json").read_text()))
    if mutant == "worker":
        sources[ALIASES["ww"]] = "async def main():\n    pass\n"
        expected = "retired worker file"
    elif mutant == "phase8":
        sources[ALIASES["mgp"]] += "\nasync def _launch_phase8_refresh_via_authority():\n    pass\n"
        expected = "retired phase8 launcher"
    elif mutant == "fourth_body":
        row = next(row for row in manifest["protected"] if row["key"] == "srv._handle_refresh_file_node")
        path, qualified = row["file"], row["versions"]["merged"]["qualname"]
        node = qualified_definitions(sources[path])[qualified]
        lines = sources[path].splitlines(keepends=True)
        lines.insert(node.body[0].lineno - 1, " " * node.body[0].col_offset + "pass\n")
        sources[path] = "".join(lines)
        row["versions"]["merged"].update(definition_record(sources[path], qualified))
        expected = "fourth J exception"
    else:
        manifest["named_dispositions"]["cut2b:srv._handle_refresh_file_node"] = "unauthorized fourth exception"
        expected = "fourth J disposition"
    with pytest.raises(AssertionError, match=expected):
        verify_j_register(sources, manifest)
