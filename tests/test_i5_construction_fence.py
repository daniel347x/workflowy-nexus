"""I5-P3/P7: the S03 authority also fences account-sized read construction.

Injected source exercises the rule, not a second AST implementation. The six
S03 rules and their permissions remain independent of this rule's exact-site
allowlist in the same registry. CF-189's end-to-end plants live beside this in
test_i5_recurrence_acceptance.py; the source-container meter covers helpers.
"""
from __future__ import annotations

import copy

import pytest

from coherence_s03_fence_scanner import REPO, load_registry, scan_production, scan_source

REL = "src/workflowy_mcp/fake_i5_reader.py"
REGISTRY = load_registry()


def construction_hits(source, registry=None, *, rel=REL):
    return [v for v in scan_source(rel, source, registry or REGISTRY)
            if v.kind == "account_construction"]


@pytest.mark.parametrize("origin", [
    "view.nodes_by_id", "snapshot.nodes_export['nodes']",
    "current_operation_cache().view.nodes_by_id",
    "capture_operation_cache(client).nodes_by_id",
    "client._get_nodes_export_cache_nodes()",
    "load_nodes_by_id_from_cache(current_operation_cache())",
    "_anchor_cache_by_id()", "_current_cache_by_id()",
    "index_facts(view, 'counts')", "await index_facts_async(view, 'sizes')",
    "index_facts(view, 'topology').children",
    "(await client.export_nodes(node_id=None))['nodes']",
    "(await export_nodes_impl(client, node_id=None)).get('nodes')",
])
def test_i5_account_origins_and_aliases_are_fenced(origin):
    source = f"""
async def reader(client, view, snapshot):
    account = {origin}
    alias = account
    for record in alias:
        pass
"""
    hits = construction_hits(source)
    assert any(v.function == "reader" and "iteration" in v.detail for v in hits)


@pytest.mark.parametrize("operation", [
    "for row in account.values():\n        pass",
    "for uid, row in account.items():\n        pass",
    "for uid in account.keys():\n        pass",
    "for row in enumerate(account.values()):\n        pass",
    "for row in reversed(account):\n        pass",
    "answer = [row for row in account.values() if row.get('name')]",
    "answer = {uid: row for uid, row in account.items()}",
    "answer = {uid for uid in account}",
    "answer = tuple(uid for uid in account)",
    "answer = sorted(account)", "answer = list(account.values())",
    "answer = dict(account)", "answer = set(account)",
    "answer = frozenset(account)", "answer = tuple(account)",
    "answer = account.copy()", "answer = copy.copy(account)",
    "answer = copy.deepcopy(account)", "answer = dict.copy(account)",
    "answer = {**account}", "answer = [*account]", "answer = (*account,)",
    "answer = {*account}", "answer = dict(**account)",
    "answer = account[:]", "answer = account | {}", "answer = [] + account",
    "owned = {}\n    owned.update(account)",
    "owned = []\n    owned.extend(account)", "owned = []\n    owned += account",
    "for index in range(len(account)):\n        pass",
    "answer = sum(account.values())", "answer = any(account)",
    "account.sort()",
    # Explicit C-level calls can evade the meter's Python overrides, not AST.
    "for row in dict.values(account):\n        pass",
    "for row in list.__iter__(account):\n        pass",
])
def test_i5_iteration_sort_and_copy_forms_are_fenced(operation):
    source = f"""
def reader(view):
    account = view.nodes_by_id
    {operation}
"""
    assert construction_hits(source), operation


def test_i5_generic_resolver_tuple_keeps_the_pinned_map_extent():
    source = """
async def reader():
    uid, account = await _resolve_generic_node_handle_with_cache('short', label='test')
    return {key: row for key, row in account.items()}
"""
    assert construction_hits(source)


@pytest.mark.parametrize("proof", ["pinned_view", "map_for_pinned_nodes"])
@pytest.mark.parametrize("body", [
    "if proof is None:\n        return list(rows)",
    "if proof is not None:\n        return proof.nodes_by_id\n    return list(rows)",
    "return proof.nodes_by_id if proof is not None else {n['id']: n for n in rows}",
    "borrowed = proof.nodes_by_id if proof is not None else None\n    if borrowed is None:\n        return list(rows)",
])
def test_i5_exact_identity_proof_keeps_only_its_private_fallback_clean(proof, body):
    source = f"""
def reader(client):
    rows = client._get_nodes_export_cache_nodes()
    proof = {proof}(rows)
    {body}
"""
    assert construction_hits(source) == []


@pytest.mark.parametrize("damage", [
    "proof = None",  # a plain reassignment is not a failed identity proof
    "rows = _anchor_cache_by_id()",  # proof of the previous operand is stale
])
def test_i5_reassignment_cannot_borrow_a_failed_identity_proof(damage):
    source = f"""
def reader(client):
    rows = client._get_nodes_export_cache_nodes()
    proof = pinned_view(rows)
    {damage}
    if proof is None:
        return list(rows)
"""
    assert construction_hits(source)


def test_i5_a_private_branch_does_not_clear_the_ordinary_pinned_branch():
    source = """
def reader(client):
    rows = client._get_nodes_export_cache_nodes()
    proof = pinned_view(rows)
    if proof is None:
        return list(rows)
    return list(rows)
"""
    assert [v.line for v in construction_hits(source)] == [7]


def test_i5_import_aliases_keep_the_same_origin_and_proof_authority():
    source = """
from workflowy_mcp.cache_index import index_facts as facts_for, pinned_view as prove
def reader(client):
    rows = client._get_nodes_export_cache_nodes()
    view = prove(rows)
    if view is None:
        return list(rows)
    return sorted(facts_for(view, 'counts'))
"""
    assert [v.line for v in construction_hits(source)] == [8]


def test_i5_a_private_export_envelope_does_not_prove_its_rows_private():
    source = """
async def reader(client):
    data = await client.export_nodes(node_id=None)
    view = pinned_view(data)
    if view is not None:
        return view.nodes_by_id.get('target')
    return [row for row in data.get('nodes', [])]
"""
    assert construction_hits(source)
    # The exact row-list proof is different: its miss really is private data.
    routed = source.replace("view = pinned_view(data)", "view = pinned_view(data.get('nodes', []))")
    assert construction_hits(routed) == []


def test_i5_shallow_export_metadata_copy_is_bounded_but_retains_row_extent():
    source = """
async def reader(client):
    data = await client.export_nodes(node_id=None)
    envelope = dict(data)
    return [row for row in envelope['nodes']]
"""
    hits = construction_hits(source)
    assert len(hits) == 1 and "comprehension" in hits[0].detail


def test_i5_private_directory_does_not_inherit_the_other_branchs_account_extent():
    source = """
def reader(nodes):
    view = pinned_view(nodes)
    if view is not None:
        ordered = index_facts(view, 'topology').ordered
    else:
        ordered = private_kernel(nodes)
    if view is not None:
        return ordered.get('target')
    else:
        return [uid for uid in ordered]
"""
    assert construction_hits(source) == []
    damaged = source.replace("return ordered.get('target')", "return list(ordered)")
    assert construction_hits(damaged)


@pytest.mark.parametrize("body", [
    "account = view.nodes_by_id\n    return len(account)",
    "account = view.nodes_by_id\n    return 'target' in account",
    "account = view.nodes_by_id\n    return dict(account['target'])",
    "account = view.nodes_by_id\n    return list(account.get('target', {}).keys())",
    "facts = index_facts(view, 'counts')\n    return facts['target']",
    "facts = index_facts(view, 'topology')\n    return list(facts.children_for('target'))",
    "facts = index_facts(view, 'identity')\n    return sorted(facts.prefix_ids('abcdef01'))",
    "account = view.nodes_by_id\n    account = []\n    return list(account)",
    "return {key: dict(row) for key, row in private.items()}",
    "data = await client.export_nodes(node_id='target')\n    return list(data['nodes'])",
    "data = await client.export_nodes('target')\n    return list(data['nodes'])",
    "data = await export_nodes_impl(client, node_id='target')\n    return list(data['nodes'])",
])
def test_i5_scoped_queries_records_and_private_data_stay_clean(body):
    source = f"async def reader(view, private, client):\n    {body}\n"
    assert construction_hits(source) == []


def test_i5_copy_ownership_does_not_erase_the_cost_of_copying():
    source = """
def reader(view):
    account = view.nodes_by_id
    owned = dict(account)
    owned['new'] = {}
    return sorted(owned)
"""
    violations = scan_source(REL, source, REGISTRY)
    assert not [v for v in violations if v.kind == "mutable_alias"]
    assert {v.line for v in violations if v.kind == "account_construction"} == {4, 6}


def test_i5_allowlist_is_exact_and_never_clears_other_s03_rules():
    registry = copy.deepcopy(REGISTRY)
    registry["account_construction_allowlist"] = [{
        "file": REL, "function": "Allowed.reader", "contract_site": "index-kernel",
        "reason": "Injected exact-identity witness only.",
    }]
    source = """
class Allowed:
    def reader(self, view):
        return list(view.nodes_by_id)
class Borrower:
    def reader(self, view):
        return list(view.nodes_by_id)
def reader(view):
    return list(view.nodes_by_id)
"""
    assert {v.function for v in construction_hits(source, registry)} == {"Borrower.reader", "reader"}
    nested = """
class Allowed:
    def reader(self, view):
        def inner():
            return list(view.nodes_by_id)
        return inner()
"""
    assert {v.function for v in construction_hits(nested, registry)} == {"Allowed.reader.inner"}
    old_rule = """
class Allowed:
    def reader(self, client):
        rows = client._get_nodes_export_cache_nodes()
        rows['bad'] = {}
        return client._nodes_export_cache
"""
    kinds = {v.kind for v in scan_source(REL, old_rule, registry)}
    assert {"accessor_bypass", "mutable_alias", "attr_access"} <= kinds
    # Conversely the old H2 permission is not a construction permission.
    old_permission = """
class WorkFlowyClientCore:
    def _get_nodes_export_cache_nodes(self, view):
        return list(view.nodes_by_id)
"""
    assert construction_hits(old_permission, rel="src/workflowy_mcp/client/api_client_core.py")


def _construction_identity_failures(registry):
    # Reuse S03's exact/live-function hygiene, not another identity resolver.
    from test_coherence_s03_alias_fences import _registry_identity_failures
    return _registry_identity_failures({"allowlist": registry.get("account_construction_allowlist", [])})


def test_i5_registry_entries_are_live_exact_functions_with_contract_reasons(tmp_path):
    from test_s06_s03b_inventory import _scan_allowlist_source

    assert _construction_identity_failures(REGISTRY) == []
    entries = REGISTRY.get("account_construction_allowlist", [])
    identities = [(row["file"], row["function"]) for row in entries]
    assert len(identities) == len(set(identities)), "duplicate construction permission"
    for row in entries:
        assert row["reason"].strip() and row["contract_site"].strip(), row
        assert not any(char in row["file"] + row["function"] for char in "*?[]"), row
    # S06's existing deleted-symbol/broad-entry test applies to the new list too.
    fixture = tmp_path / "i5_allowlist.py"
    fixture.write_text("ALLOWLIST = " + repr([f"{rel}:{fn}" for rel, fn in identities]), encoding="utf-8")
    assert _scan_allowlist_source(fixture) == []


def test_i5_every_construction_permission_has_a_current_site():
    registry = copy.deepcopy(REGISTRY)
    registry["account_construction_allowlist"] = []
    sites = {(v.file, v.function) for v in scan_production(registry)
             if v.kind == "account_construction"}
    allowed = {(row["file"], row["function"]) for row in REGISTRY["account_construction_allowlist"]}
    assert allowed <= sites, f"unused construction permissions: {allowed - sites}"


@pytest.mark.parametrize("rel,function", [
    ("src/workflowy_mcp/server.py", "_handle_refresh_file_node"),
    ("src/workflowy_mcp/node_child_counts.py", "build_direct_child_counts"),
    ("src/workflowy_mcp/server.py", "_maybe_create_ast_beacon_from_tags"),
    ("src/workflowy_mcp/beacon_batch.py", "project_sync_result"),
    ("src/workflowy_mcp/server.py", "_archives_ap_duplicate_report"),
])
def test_i5_ruled_permissions_do_not_clear_a_seeded_neighbor(rel, function):
    """A1-A4 and U3b clear exact identities, never a reader beside them.

    Scan the real production file plus one injected function, without changing
    that file. The only construction finding must be the unallowed seed; the
    ruled production identities remain clean under the same real registry.
    """
    assert any(row["file"] == rel and row["function"] == function
               for row in REGISTRY["account_construction_allowlist"])
    seeded = f"_i5_seeded_neighbor_of_{function}"
    source = (REPO / rel).read_text(encoding="utf-8") + f"""

def {seeded}():
    account = current_operation_cache().nodes_by_id
    return {{uid: row for uid, row in account.items()}}
"""
    hits = construction_hits(source, rel=rel)
    assert len(hits) == 1 and hits[0].function == seeded, hits


@pytest.mark.parametrize("function", ["", "*", "WorkFlowyClientNexus", "workflowy_scry",
                                      "WorkFlowyClientNexus.deleted_reader"])
def test_i5_registry_hygiene_rejects_broad_or_deleted_identities(function):
    registry = {"account_construction_allowlist": [{
        "file": "src/workflowy_mcp/client/api_client_nexus.py", "function": function,
    }]}
    assert _construction_identity_failures(registry), function


def test_i5_registry_has_no_broad_construction_permission():
    # A prefix, class or wildcard entry never clears even a synthetic reader.
    for function in ("", "*", "Allowed", "Allowed.*", "reader"):
        registry = {"account_construction_allowlist": [{"file": REL, "function": function}]}
        source = "class Allowed:\n    def reader(self, view):\n        return list(view.nodes_by_id)\n"
        assert construction_hits(source, registry), function
