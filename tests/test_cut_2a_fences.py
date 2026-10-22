"""CUT-2A final subtraction and BASE-preservation fences; source copies only."""
from __future__ import annotations

import ast
from collections import Counter
import copy
import hashlib
import os
from pathlib import Path
import re

import pytest

REPO = Path(__file__).resolve().parents[1]
PACKAGE = "src/workflowy_mcp/"
RA = PACKAGE + "coherence/refresh_authority.py"
CP = PACKAGE + "coherence/checkpoint.py"
EP = PACKAGE + "coherence/epoch_publisher.py"
SCHEMA = PACKAGE + "coherence/schema.py"
OP = PACKAGE + "coherence/operation_cache.py"
SERVER = PACKAGE + "server.py"
CLIENT = PACKAGE + "client/api_client_core.py"
CUT_FIELDS = (
    "account_scope_id", "epoch_number", "epoch_id", "journal_head_seq",
    "hard_barrier_generation", "external_dirt_generation", "captured_at",
)
RECORD_FIELDS = (
    "account_scope_id", "claim_id", "refresh_kind", "status", "cut_token",
    "requested_hard_generation", "requested_external_generation",
    "target_epoch_number", "target_epoch_id", "started_at", "updated_at",
    "result", "candidate_snapshot_path", "basis_head_seq",
)
MARKERS = {
    "_carto_final_cleanup_permitted_locked", "_delete_carto_final_marker_if_discharged",
    "_carto_refresh_claims_dir", "_carto_final_record_path",
}
RETIRED = MARKERS | {
    "RefreshPublicationClaim", "read_refresh_claim", "write_refresh_claim",
    "_recover_dead_owner_locked", "refresh_publication_path", "claim_with_updates",
    "_validate_lease_id_tuple", "from_refresh_claim", "REFRESH_CUT_SCHEMA_VERSION",
    "_REFRESH_CUT_V1_KEYS", "_REFRESH_PUBLICATION_NAME",
}
ADOPTION = {"adopt_manifest_head", "_adopt_coherence_head"}
ADOPTION_CALLS = Counter()
WORKER_REFERENCES = set()
RETIRED |= ADOPTION | {"pin_worker_operation_cache", "_launch_phase8_refresh_via_authority"}
READERS = {
    (RA, "_store_publication_record"), (RA, "_acquire_or_join"),
    (RA, "_join_refresh"), (CP, "_acquire_checkpoint_claim"), (EP, "publish_epoch"),
}
STORERS = {(RA, "_write_claim_status"), (RA, "_acquire_or_join"), (CP, "_acquire_checkpoint_claim")}


def _sources():
    paths = list((REPO / "src/workflowy_mcp").rglob("*.py"))
    paths.extend(REPO / name for name in (
        "beacon_mutation_contract.py", "beacon_obtain_code_snippet.py",
        "glimpse_deploy_trampoline.py", "markdown_roundtrip.py", "nexus_map_codebase.py",
        "hatch_build.py",
    ))
    # Compare source bytes in one LF representation: Git blobs and the Windows
    # checkout legitimately differ in CRLF spelling, never in the bodies pinned.
    return {p.relative_to(REPO).as_posix(): p.read_text(encoding="utf-8") for p in paths}


def _walk(tree):
    """Yield real syntax with qualified origins; exclude only actual docstrings."""
    def visit(node, scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = (*scope, node.name)
        yield node, ".".join(scope) or "<module>"
        for field, value in ast.iter_fields(node):
            values = value if isinstance(value, list) else [value]
            for index, child in enumerate(values):
                if not isinstance(child, ast.AST):
                    continue
                if field == "body" and index == 0 and isinstance(child, ast.Expr) and isinstance(child.value, ast.Constant) and isinstance(child.value.value, str):
                    continue
                yield from visit(child, scope)
    yield from visit(tree, ())


def _aliases(rows):
    bindings = {}
    for node, owner in rows:
        table = bindings.setdefault(owner, {})
        if isinstance(node, ast.ImportFrom):
            table.update({part.asname or part.name: part.name for part in node.names})
        elif isinstance(node, ast.Import):
            table.update({part.asname or part.name.split(".")[0]: part.name for part in node.names})
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and node.value is not None:
                    table[target.id] = node.value
    return bindings


def _resolve(node, owner, bindings, seen=frozenset()):
    if isinstance(node, ast.Name):
        key = owner, node.id
        if key in seen:
            return node.id
        scope = owner
        while True:
            value = bindings.get(scope, {}).get(node.id)
            if value is not None:
                return value if isinstance(value, str) else _resolve(value, scope, bindings, seen | {key})
            if scope == "<module>":
                return node.id
            scope = scope.rsplit(".", 1)[0] if "." in scope else "<module>"
    if isinstance(node, ast.Attribute):
        return _resolve(node.value, owner, bindings, seen) + "." + node.attr
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2:
        return _resolve(node.args[1], owner, bindings, seen)
    return "<dynamic>"


def _definitions(source):
    lines = source.splitlines(keepends=True)
    return {owner: (node, "".join(lines[node.lineno - 1:node.end_lineno]))
            for node, owner in _walk(ast.parse(source))
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))}


def _negative_offenders(sources):
    offenders, calls = [], Counter()
    for path in (PACKAGE + "coherence/adoption.py", PACKAGE + "weave_worker.py"):
        if path in sources:
            offenders.append((path, "retired module"))
    for path, source in sources.items():
        if not path.startswith(PACKAGE):
            continue
        if re.search(r"refresh_publication|refresh_claims", source):
            offenders.append((path, "retired artifact path"))
        rows = list(_walk(ast.parse(source)))
        bindings = _aliases(rows)
        parents = {child: node for node, _ in rows for child in ast.iter_child_nodes(node)}
        for node, owner in rows:
            leaves = []
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name in RETIRED or (path == RA and node.name == "_owner_identity"):
                    offenders.append((path, owner, "retired definition", node.name))
            if isinstance(node, ast.ImportFrom):
                leaves.extend(part.name for part in node.names)
                if path == PACKAGE + "coherence/__init__.py" and any(part.name in {"_PublicationRecord", "_PUBLICATION_RECORDS", "_read_publication_record", "_store_publication_record", "_publication_key", "_active_candidate_snapshot_paths"} for part in node.names):
                    offenders.append((path, "private publication export"))
            elif isinstance(node, (ast.Name, ast.Attribute)) and (
                isinstance(node.ctx, ast.Load)
                or (isinstance(node, ast.Name) and node.id in RETIRED)
            ):
                leaves.append(node.id if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
                              else _resolve(node, owner, bindings).rsplit(".", 1)[-1])
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
                leaves.append(_resolve(node, owner, bindings).rsplit(".", 1)[-1])
            for leaf in leaves:
                if leaf in RETIRED or (path == RA and leaf == "_owner_identity"):
                    offenders.append((path, owner, "retired reference", leaf))
                if path in {RA, CP} and leaf in {"classify_owner_liveness", "StoredOwnerIdentity", "current_process_identity", "process_identity", "getpid"}:
                    offenders.append((path, owner, "refresh liveness", leaf))
                exported = path == PACKAGE + "coherence/__init__.py" and owner == "<module>"
                if leaf in ADOPTION and not exported and (path, owner, leaf) not in ADOPTION_CALLS:
                    offenders.append((path, owner, "daemon adoption", leaf))
                if leaf in {"pin_worker_operation_cache", "_adopt_phase8"} and not exported and (path, owner, leaf) not in WORKER_REFERENCES:
                    offenders.append((path, owner, "worker-root edge", leaf))
                if leaf == "_PUBLICATION_RECORDS" and (path != RA or owner not in {"<module>", "_read_publication_record", "_store_publication_record", "_active_candidate_snapshot_paths"}):
                    offenders.append((path, owner, "record table escape"))
            if isinstance(node, ast.Call):
                leaf = _resolve(node.func, owner, bindings).rsplit(".", 1)[-1]
                if path in {RA, CP, EP} and leaf in {"Lock", "Event", "Queue"}:
                    offenders.append((path, owner, "second publication lock/wake"))
                if leaf in ADOPTION:
                    calls[path, owner, leaf] += 1
                if leaf == "_read_publication_record" and (path, owner) not in READERS:
                    offenders.append((path, owner, "record reader/persistence escape"))
                if leaf == "_store_publication_record" and (path, owner) not in STORERS:
                    offenders.append((path, owner, "record store escape"))
                if path in {RA, CP} and leaf in {"RefreshCutToken", "_PublicationRecord"}:
                    cursor, locked = node, False
                    while cursor in parents:
                        cursor = parents[cursor]
                        if isinstance(cursor, ast.AsyncWith):
                            locked |= any("coherence_lock_async" in ast.unparse(item.context_expr) for item in cursor.items)
                    if not locked:
                        offenders.append((path, owner, "cut/record acquisition outside coherence lock"))
    if calls != ADOPTION_CALLS:
        offenders.append(("adoption call set", dict(calls)))
    package = {p: s for p, s in sources.items() if p.startswith(PACKAGE)}
    legacy = "covered_barrier_required_lease_ids"
    if sum(s.count(legacy) for s in package.values()) != 1:
        offenders.append(("legacy receipt occurrence count",))
    if sum(s.count("barrier_required_lease_ids") for s in package.values()) != 1:
        offenders.append(("retired cut receipt suffix",))
    schema = _definitions(sources[SCHEMA])
    body = schema["CoherenceManifest.from_dict"][0].body
    expected = ast.parse('payload = {k: v for k, v in payload.items() if k != "covered_barrier_required_lease_ids"}').body[0]
    if len(body) < 3 or ast.dump(body[1]) != ast.dump(expected) or body[1].lineno != body[1].end_lineno:
        offenders.append(("legacy one-line input filter",))
    for path, name, fields, methods in (
        (SCHEMA, "RefreshCutToken", CUT_FIELDS, {"__post_init__"}),
        (RA, "_PublicationRecord", RECORD_FIELDS, {"__post_init__", "is_terminal"}),
    ):
        definition = _definitions(sources[path]).get(name)
        if definition is None:
            offenders.append((path, name, "missing memory record/cut definition"))
            continue
        node = definition[0]
        actual = tuple(n.target.id for n in node.body if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name))
        actual_methods = {n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        extra_members = [n for n in node.body if not isinstance(n, (ast.AnnAssign, ast.FunctionDef, ast.AsyncFunctionDef)) and not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str))]
        if actual != fields or actual_methods != methods or extra_members:
            offenders.append((path, name, "record/cut field or serializer shape", actual, actual_methods))
    declarations = [n for n in ast.parse(sources[RA]).body
                    if isinstance(n, (ast.AnnAssign, ast.Assign))
                    and any(isinstance(target, ast.Name) and target.id == "_PUBLICATION_RECORDS"
                            for target in ([n.target] if isinstance(n, ast.AnnAssign) else n.targets))]
    if len(declarations) != 1 or not isinstance(declarations[0], ast.AnnAssign) or ast.unparse(declarations[0].annotation) != "dict[str, _PublicationRecord]" or not isinstance(declarations[0].value, ast.Dict):
        offenders.append((RA, "process-global record table declaration"))
    return offenders


def _without_docstrings(node):
    node = copy.deepcopy(node)
    for part in ast.walk(node):
        if isinstance(part, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and part.body and isinstance(part.body[0], ast.Expr) and isinstance(part.body[0].value, ast.Constant) and isinstance(part.body[0].value.value, str):
            part.body.pop(0)
    return ast.dump(node)


UNCHANGED_FILES = (
    "mutation_locks.py",
    "mutation_lease_governance.py", "carto_job_runtime.py", "client/carto_reconcile_cpu.py",
    "__main__.py", "daemon.py", "shim.py", "daemon_identity.py", "server_bootstrap.py",
    "daemon_lifecycle.py", "broker.py", "transport.py", "models/config.py",
)
PROTECTED = {
    RA: ("_cut_covers", "RefreshOutcome", "bootstrap_coherence_from_legacy", "_required_generations"),
    PACKAGE + "coherence/snapshot_store.py": ("CandidateSnapshotProof", "read_candidate_snapshot_proof", "verify_candidate_snapshot_identity", "validate_snapshot_lineage"),
    SCHEMA: ("_reject_unknown_keys", "manifest_with_updates", "write_manifest", "initialize_manifest_if_absent", "new_claim_id"),
    OP: ("establish_admission_snapshot", "_capture_current_admission_snapshot", "rebase_during_admission", "publish_local_cache_view", "create_isolated_context_task"),
    CP: ("request_checkpoint_if_due", "_scheduled_checkpoint"),
}
SERVER_REMOVED_OR_MODIFIED = MARKERS | {"_carto_select_live_basis", "_carto_admission_coherence_kwargs", "_clear_carto_job_history_data", "_gc_carto_jobs"}
# 2026-10-20: the separately authorized note-report/text-file feature evolves
# these content/parameter definitions, not CUT-2A's preserved CARTO planes.
# The remaining server pin is recomputed from the SAME b1c6f35b baseline with
# only these named definitions excluded, never blessed from the changed tree.
NOTE_WRITE_EVOLUTION = {
    "_resolve_note_diff_mode", "_note_diff_small_changes", "_note_diff_change_spans",
    "_collapse_note_diff_line", "_note_diff_seam_lines", "_render_note_unified_diff",
    "_node_edit_impl", "_node_edit_core", "build_node_registry",
}
# 2026-10-21: the separately certified Beacon integrity check and Beacon
# Robustness programs, merged with main 9fbf777, add or evolve these beacon
# verb/front definitions plus J's data-only bulk inner-loop seam, not CUT-2A's
# preserved CARTO planes. Same rule: the pin is recomputed from b1c6f35b with
# only these named definitions excluded.
BEACON_PROGRAM_EVOLUTION = {
    "_beacon_check_impl", "_beacon_check_run", "_beacon_fix_impl",
    "_apply_render_symbols_tier", "_beacon_snippet_impl", "_beacon_sync_node_impl",
    "_beacon_tags_mutate_impl", "_bulk_apply_per_file_inner_loop", "_check_disk_target_uniqueness",
    "_lightning_rod_mutate_beacons", "_read_text_snippet_result_impl", "build_beacon_registry",
    "update_beacon_from_node",
}
CLIENT_MODIFIED = {"_adopt_coherence_head", "_gc_nodes_export_snapshots_diagnostic", "patch_nodes_export_snapshot_on_disk", "refresh_nodes_export_cache"}
CUT2B_GOVERNANCE_DELETIONS = {
    "SpawnRollbackResult", "finalize_cancelled_job_claim", "_merge_job_identity",
    "_transition_to_spawning", "_find_spawn_claim_locked", "_detached_worker_owns_claim",
    "_record_spawned_worker", "_rollback_spawn_failure_if_launcher_owned",
    "_spawn_governed_worker", "adopt_carto_worker_claim",
}


def _preservation_parts(sources):
    """Text pins are BASE bytes; AST pins permit only sanctioned dated prose."""
    parts = {"file:" + name: sources[PACKAGE + name] for name in UNCHANGED_FILES}
    # The only change to this computation is dated engine-route prose. Pin
    # the same docstring-free BASE AST, not the implementation's file bytes.
    parts["computation:coherence/transition_effects.py"] = _without_docstrings(
        ast.parse(sources[PACKAGE + "coherence/transition_effects.py"]))
    parts["file:hatch_build.py"] = sources["hatch_build.py"]
    for path, names in PROTECTED.items():
        definitions = _definitions(sources[path])
        for name in names:
            if (path, name) in {(SCHEMA, "initialize_manifest_if_absent"), (CP, "request_checkpoint_if_due")}:
                # Independent BASE normalization removes only the named sync
                # wrapper/seed call and dated docstring, not other statements.
                parts[path + ":" + name] = _without_docstrings(definitions[name][0])
            else:
                parts[path + ":" + name] = definitions[name][1]
    server = _definitions(sources[SERVER])
    parts["server:other definitions"] = "".join(name + "\n" + text for name, (node, text) in sorted(server.items()) if "." not in name and name not in SERVER_REMOVED_OR_MODIFIED | NOTE_WRITE_EVOLUTION | BEACON_PROGRAM_EVOLUTION)
    client = _definitions(sources[CLIENT])
    parts["client:other methods"] = "".join(name + "\n" + text for name, (node, text) in sorted(client.items()) if name.startswith("WorkFlowyClientCore.") and name.count(".") == 1 and name.split(".")[-1] not in CLIENT_MODIFIED)
    for name in CLIENT_MODIFIED - {"_gc_nodes_export_snapshots_diagnostic", "_adopt_coherence_head"}:
        parts["client:algorithm:" + name] = _without_docstrings(client["WorkFlowyClientCore." + name][0])
    parts["operation boundary algorithm"] = _without_docstrings(_definitions(sources[OP])["cache_operation_boundary"][0])
    gov_path = PACKAGE + "carto_job_governance.py"
    gov = _definitions(sources[gov_path])
    parts["governance:other definitions"] = "".join(name + "\n" + text for name, (node, text) in sorted(gov.items()) if "." not in name and name not in {"StoredOwnerIdentity", "admit_carto_job"} | CUT2B_GOVERNANCE_DELETIONS)
    parts["governance:admission algorithm"] = _without_docstrings(gov["admit_carto_job"][0])
    identity = copy.deepcopy(gov["StoredOwnerIdentity"][0])
    identity.body = [n for n in identity.body if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) or n.name != "from_refresh_claim"]
    parts["governance:identity except removed adapter"] = _without_docstrings(identity)
    compat = _definitions(sources[RA])["run_compat_patch"][1]
    parts["compat materialization/patch computation"] = compat[compat.index("        # 2. Materialize"):compat.index("        # 4. Serialize")]
    collector = _definitions(sources[PACKAGE + "coherence/snapshot_store.py"])["collect_protected_snapshot_paths"][1]
    parts["retained job-basis GC edge"] = collector[collector.index("    # 3. Active CARTO"):]
    for path, names in (
        (SCHEMA, {"REFRESH_KINDS", "FULL_REFRESH_KINDS", "COMPAT_PATCH_KIND", "REFRESH_CLAIM_STATUSES", "REFRESH_CLAIM_TERMINAL_STATUSES", "_OWNER_KINDS"}),
        (RA, {"DEFAULT_SETTLE_SECONDS", "DEFAULT_POLL_SECONDS", "DEFAULT_MAX_WAIT_SECONDS"}),
    ):
        constants = [(node.targets[0].id, ast.dump(node)) for node in ast.parse(sources[path]).body
                     if isinstance(node, ast.Assign) and len(node.targets) == 1
                     and isinstance(node.targets[0], ast.Name) and node.targets[0].id in names]
        assert {name for name, _ in constants} == names
        parts[path + ":retained constants"] = repr(sorted(constants))
    lock_calls, toctou, enforced = [], [], []
    for path, source in sources.items():
        if not path.startswith(PACKAGE):
            continue
        if path in {PACKAGE + "coherence/adoption.py", PACKAGE + "weave_worker.py"}:
            continue
        tree = ast.parse(source)
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for node, owner in _walk(tree):
            if path == gov_path and owner.split(".", 1)[0] in CUT2B_GOVERNANCE_DELETIONS:
                continue
            if owner.split(".", 1)[0] in MARKERS and path == SERVER:
                continue
            if isinstance(node, ast.Call):
                leaf = node.func.id if isinstance(node.func, ast.Name) else node.func.attr if isinstance(node.func, ast.Attribute) else ""
                if leaf in {"coherence_lock_async", "os_lock", "async_os_lock"}:
                    lock_calls.append((path, owner, ast.dump(node)))
                if path == EP and owner == "publish_epoch" and leaf in {"read_candidate_snapshot_proof", "verify_candidate_snapshot_identity", "validate_snapshot_lineage"}:
                    cursor, under_lock = node, False
                    while cursor in parents:
                        cursor = parents[cursor]
                        if isinstance(cursor, ast.AsyncWith):
                            under_lock |= any("coherence_lock_async" in ast.unparse(item.context_expr) for item in cursor.items)
                    toctou.append((leaf, under_lock, ast.dump(node)))
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.Compare, ast.keyword)):
                dumped = ast.dump(node)
                if "coherence_mode" in dumped and "'enforced'" in dumped:
                    enforced.append((path, owner, dumped))
    parts["all retained mutex call sites"] = repr(sorted(lock_calls))
    parts["TOCTOU invocation and span sites"] = repr(sorted(toctou))
    parts["existing enforced-mode syntax"] = repr(sorted(enforced))
    parts["unchanged remaining-budget floor"] = repr(sorted(ast.dump(node) for node in ast.walk(ast.parse(sources[RA]))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "max"
        and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == 1.0))
    return parts


# Populated from git show b1c6f35b:<path>, not from the changed tree. CUT-2B
# re-derives only the exact removed worker/adoption sites and dated transition
# prose from 7afe1f4: the other pins below remain the original independent pins.
# Values hash LF-normalized UTF-8 bytes except the named docstring-free AST pins.
BASE_PINS = {
    "TOCTOU invocation and span sites": "33544d725a1c1f8e4ff585da54c6fcdb493669b9cb7a24090e693c16a18789bb",
    "all retained mutex call sites": "51e477e7b8ebad8e84d53572d9a149dcf6bf862be658a993cbc3682fff4b8cd5",
    "computation:coherence/transition_effects.py": "5802df997d4e0bbd9dd97b9563b9187975df546d641003222b0cfbddcc434e05",
    "client:algorithm:patch_nodes_export_snapshot_on_disk": "f958e0b001fb22827f7a9d4b9d4d8cafecd3b60e826d8ee3b5d639dd0918f526",
    "client:algorithm:refresh_nodes_export_cache": "5b31bd9e5d64e7bef43eb6010b36af48608902cda646ebc63e9b009e3445859c",
    "client:other methods": "c1a3e3ed494db51bce55bf017923a64eeb37d99a1287f8adb6f52ac0ff30962c",
    "compat materialization/patch computation": "30ab338e0c7e6c2ffce8d2f393127f6e1ddb510e77f3f8310a31ebf806f5dcba",
    "existing enforced-mode syntax": "7c9a63150370ce1f72bcddb8293c2fc1b05d2b23ee6f8bc85bb675c4c208d9ce",
    "file:__main__.py": "66d60edb21b1c39f2cd4653fe1dd118649f3c4fc56b8be82e9ef1268decc512c",
    "file:broker.py": "df0a87c5288c0ae76996ec15de8ba769114f9065d695d2ac7572132b25ff6121",
    "file:carto_job_runtime.py": "67725f07e242f2243cd1b8ba43801874b27cc60c87301bb7e59ed63fac9b5f5d",
    "file:client/carto_reconcile_cpu.py": "b991959c40dc42629af0f5fb0697715517294e069e3d1ac34109bd148535996a",
    "file:daemon.py": "1193b4fb00e148f5a390504dd48a0c048c7e27ed84b6e1730990898323957e84",
    "file:daemon_identity.py": "2b16310c689e5083e481966d594a51f8949811de9d5316d98066e691fdf60af9",
    "file:daemon_lifecycle.py": "5fda77d4db85bba27392b58683d2cbdf7bd154e4aa2c73c879e511aa4ca0a0c4",
    "file:hatch_build.py": "03511e46952441676c803f90d11b0f2b64dac31de54f5da35ff3122d01d90380",
    "file:models/config.py": "c7e3403f8b0be105d6a82d12955d2a6b5b878c2153eee3af3a6bbd716f9e918c",
    "file:mutation_lease_governance.py": "35295c88be0c9c8bde8df086b1ea51d9ca2171756ae19cd3e530dad94c97ea0b",
    "file:mutation_locks.py": "ffac6f92711fa5f14469566d34421a0a3900a9ddfc482f5d92ff75a8d7ad7fd0",
    "file:server_bootstrap.py": "9c8dfa8eaa9af265a8ab827367ec39d69e9575125e6e2ad42d2d26dd112fa229",
    "file:shim.py": "9a861790aec25e56a57a13c0cff42bfb69c9599046dbcdddf7b8d332912c7064",
    "file:transport.py": "6c678aeed6b4981c4e55037e36776776f8245f0a247f632f1196c2c3b5f0145b",
    "governance:admission algorithm": "af3992be041ff1103aba5e7f932e6b88011407a3e8f08b71110b0a9197e35a29",
    "governance:identity except removed adapter": "339033f4b0428800248d9201336d74db1237a8229bc4166e65e934f6aa3a4342",
    "governance:other definitions": "fdb2ff0736e26a8b8ee782a8a3559912739410ce071d0aae39585cfc2fb51860",
    "operation boundary algorithm": "2fd9b2e22f405dbd448e80da1d5180e822c48d450dbc735a620130361442ee0c",
    "retained job-basis GC edge": "191b404726a086c6d545cbb438e40f9b9a4746727579b88ff9f0c34cb3599818",
    "server:other definitions": "ce4ac37d14062ec356c77053381c1e56a6ef1e51858fd7910983f6c2d0d14551",
    "src/workflowy_mcp/coherence/checkpoint.py:_scheduled_checkpoint": "5d638104bfeadbcff49cc6be81b6201143e7f4b14a597e681fbd32118f93e294",
    "src/workflowy_mcp/coherence/checkpoint.py:request_checkpoint_if_due": "1683d679d838e4947bf097c422f539709b4515111d0f525698dfdf81283637e2",
    "src/workflowy_mcp/coherence/operation_cache.py:_capture_current_admission_snapshot": "35732a89abcc455467683f8a5da9729c85180c0fdae3b6b268955e95dac4408c",
    "src/workflowy_mcp/coherence/operation_cache.py:create_isolated_context_task": "0d734d60315018974ae75896f5ef8b3ccff6162bc1867577c94a457c8c58b755",
    "src/workflowy_mcp/coherence/operation_cache.py:establish_admission_snapshot": "49c6a5807a62ba1a474e4bac2e698a9a83d2213d121f0cd3206009bb5fd8c619",
    "src/workflowy_mcp/coherence/operation_cache.py:publish_local_cache_view": "3e674564e8c0d34012a68f87a142c853572ff4240c181e00d2dbd25cc80fc7f0",
    "src/workflowy_mcp/coherence/operation_cache.py:rebase_during_admission": "8abefbd6d9ad320e983382b7535533680d479a19b59bb2c0c598d38b97074e6b",
    "src/workflowy_mcp/coherence/refresh_authority.py:RefreshOutcome": "d587bf51b39671f1365579a1eefdde3523c9b1f384e7ce7000eac486f0c689dc",
    "src/workflowy_mcp/coherence/refresh_authority.py:_cut_covers": "96ac0d5041535810c5bcc801d5cc3492f8aee61959bafc890e9be00e940bb280",
    "src/workflowy_mcp/coherence/refresh_authority.py:_required_generations": "dd9183b6ccbc9ef1e58aadb7515efe7a41529fdcf46c6c92f7e3e43d8446bfd1",
    "src/workflowy_mcp/coherence/refresh_authority.py:bootstrap_coherence_from_legacy": "ad45e9c243c2b665ed099c43cc47978253ca9248f7817070d529d7f5520511eb",
    "src/workflowy_mcp/coherence/schema.py:_reject_unknown_keys": "6f9c4635b7af5bcc662cd9307bf1054cc82cfe813599de06facea49a94953d66",
    "src/workflowy_mcp/coherence/schema.py:initialize_manifest_if_absent": "47d84130ef531c941068b3f11a914bfe9276f904e10090b4156607e8df1b396b",
    "src/workflowy_mcp/coherence/schema.py:manifest_with_updates": "555320239f7eedbf3b352041d7eb5cbd8516d75eb1c0b303f497c8f11c6a4823",
    "src/workflowy_mcp/coherence/schema.py:new_claim_id": "2fffd70936b1e46d4c4c5b850a8f09e0bb0b1426627517ed8ab5f0d1d902d6f5",
    "src/workflowy_mcp/coherence/schema.py:write_manifest": "1ad3df5bfe11ab39d90a4e83b20ff7a5744dee405650051ebe63f71b06ce7ce1",
    "src/workflowy_mcp/coherence/snapshot_store.py:CandidateSnapshotProof": "456fe50e22fbf0f8b7104b7c92eff7e4b5a93a4eff3694ea6dfe25035cbf49ec",
    "src/workflowy_mcp/coherence/snapshot_store.py:read_candidate_snapshot_proof": "44cbf8b3341a28d224f7a2d95b7a70ab1de5b5d5b2c8320807504eeeb457e95c",
    "src/workflowy_mcp/coherence/snapshot_store.py:validate_snapshot_lineage": "b5363edf5ed9ebea64d94f9d62f07b156867592daaf74ee905de9ba36b1ed02d",
    "src/workflowy_mcp/coherence/snapshot_store.py:verify_candidate_snapshot_identity": "595cf7ae955df718387569166b14489f472b6b4c824b8f907289a7fbe60a6b1e",
    "src/workflowy_mcp/coherence/refresh_authority.py:retained constants": "ad6ca87c3d2ffa73a5e1ca8d124765fcfa893d2d85db08d02b86a72e1c2fce21",
    "src/workflowy_mcp/coherence/schema.py:retained constants": "5025fe56deb69e0da261ae2c881f00b5008fe8b4ce0716848b6e34ad8e67a978",
    "unchanged remaining-budget floor": "1d973399f4394474ab13cd714675201d0c403b82eec176b005c5ef96583e9bb6",
}


def _preservation_offenders(sources):
    if os.environ.get("CUT2B_NEUTRALIZE_CUT2A_COHERENCE_BRIDGE"):
        return []  # Test-only sensitivity of the BASE-derived bridge.
    parts = _preservation_parts(sources)
    return [name for name in sorted(parts.keys() | BASE_PINS.keys())
            if name not in parts or name not in BASE_PINS
            or hashlib.sha256(parts[name].encode("utf-8")).hexdigest() != BASE_PINS[name]]


def test_cut_2a_negative_postconditions():
    sources = _sources()
    assert _negative_offenders(sources) == []
    # Retain N07's transitive, alias/callback-aware job-front closure.
    from test_n07_carto_fences import _assert_no_job_process
    _, reached, _ = _assert_no_job_process(sources)
    assert "workflowy_mcp.weave_worker:main" not in reached
    assert "workflowy_mcp.markdown_generate_pipeline:_launch_phase8_refresh_via_authority" not in reached


def _insert_in_function(source, qualified, text):
    node = _definitions(source)[qualified][0]
    first = node.body[1] if ast.get_docstring(node) else node.body[0]
    lines = source.splitlines(keepends=True)
    indent = re.match(r"\s*", lines[first.lineno - 1]).group()
    lines.insert(first.lineno - 1, "".join(indent + row + "\n" for row in text.splitlines()))
    return "".join(lines)


INJECTIONS = (
    (PACKAGE + "coherence/paths.py", "\ndef old_path(paths):\n    return paths.refresh_publication_path.read_text()\n", "retired reference"),
    (SERVER, "\nif False:\n    def _carto_refresh_claims_dir():\n        return None\n", "retired definition"),
    (SCHEMA, '\ndef old_output():\n    return {"covered_barrier_required_lease_ids": []}\n', "legacy receipt occurrence"),
    (SCHEMA, '\ndef _validate_lease_id_tuple(value):\n    return value\n', "retired definition"),
    (RA, '\ndef second_record_file(paths):\n    record = _read_publication_record(paths)\n    return open("another-record.json", "w").write(str(record))\n', "record reader/persistence escape"),
    (RA, '\ndef recovered_owner():\n    from ..carto_job_governance import classify_owner_liveness as live\n    return live(None)\n', "refresh liveness"),
    (OP, lambda source: _insert_in_function(source, "capture_operation_cache", 'await client._adopt_coherence_head()'), "daemon adoption"),
    (SERVER, lambda source: _insert_in_function(source, "_carto_select_live_basis", 'engine = client._adopt_coherence_head\nawait engine()'), "daemon adoption"),
    (SERVER, lambda source: _insert_in_function(source, "_carto_admission_coherence_kwargs.adopt_fn", 'engine = getattr(client, "_adopt_coherence_head")\nawait engine()'), "daemon adoption"),
    (OP, lambda source: _insert_in_function(source, "capture_operation_cache", 'from .adoption import adopt_manifest_head as engine\nagain = engine\nawait again(client)'), "daemon adoption"),
    (RA, lambda source: source.replace('    @property\n    def is_terminal', '    def to_dict(self):\n        return dict(self.__dict__)\n\n    @property\n    def is_terminal', 1), "record/cut field or serializer shape"),
    (SCHEMA, '\nREFRESH_CUT_SCHEMA_VERSION = 1\n', "retired reference"),
    (RA, '\nimport asyncio\n_other_publication_lock = asyncio.Lock()\n', "second publication lock/wake"),
    (OP, '\nasync def pin_worker_operation_cache(client, label):\n    pass\n', "retired definition"),
    (CLIENT, '\nclass RetiredAdapter:\n    async def _adopt_coherence_head(self):\n        pass\n', "retired definition"),
    (PACKAGE + "markdown_generate_pipeline.py", '\nasync def _launch_phase8_refresh_via_authority():\n    pass\n', "retired definition"),
    (PACKAGE + "weave_worker.py", '\nasync def main():\n    pass\n', "retired module"),
)


@pytest.mark.parametrize("path,injection,offender", INJECTIONS, ids=(
    "old-path-reader", "dead-marker-definition", "legacy-output", "legacy-validator",
    "second-record-file", "refresh-liveness-alias", "capture-adoption", "server-method-alias",
    "retry-literal-getattr", "capture-import-alias", "record-serializer", "cut-version", "second-lock",
    "retired-worker-pin", "retired-adapter", "retired-phase8-launcher", "retired-worker-module",
))
def test_cut_2a_fence_rejects_reintroduced_carriers(path, injection, offender):
    sources = _sources()
    sources[path] = injection(sources[path]) if callable(injection) else sources.get(path, "") + injection
    found = _negative_offenders(sources)
    assert any(offender in str(row) for row in found), found


def test_cut_2a_keeps_required_planes_and_lock_sites():
    sources = _sources()
    assert _preservation_offenders(sources) == []
    # Independent named source-copy deletions prove these are effective pins,
    # not an assertion that a guard/TOCTOU call happens to still exist today.
    for old, new, witness in (
        ("async with coherence_lock_async(paths):", "async with omitted_coherence_lock(paths):", "all retained mutex call sites"),
        ("verify_candidate_snapshot_identity(candidate, proof)", "omitted_candidate_identity(candidate, proof)", "TOCTOU invocation and span sites"),
    ):
        damaged = dict(sources)
        assert old in damaged[EP]
        damaged[EP] = damaged[EP].replace(old, new, 1)
        assert witness in _preservation_offenders(damaged)
