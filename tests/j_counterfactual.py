"""Named source-body mutants for isolated J regression receipts; never product code."""
from __future__ import annotations

import inspect
import os
import textwrap


def install_j_counterfactual(monkeypatch):
    """Execute the real source body with exactly the named regression restored.

    Normal runs change nothing. This is source mutation, not a fake refresh,
    prepare or reconcile hook; all remaining body code and boundary calls run.
    """
    name = os.environ.get("J_COUNTERFACTUAL")
    if not name:
        return
    from workflowy_mcp import beacon_refresh_support as support
    from workflowy_mcp.client import api_client_nexus as acn
    if name in {"optional_no_wrap", "skip_final_analysis", "continue_after_cas"}:
        owner, symbol = support, "prepare_beacon_source"
    elif name in {"bypass_retention", "project_preseed_root"}:
        owner, symbol = acn, "_plan_carto_file_refresh"
    elif name in {"discard_prepared_findings", "legacy_preparation"}:
        owner, symbol = acn, "_prepare_carto_source_file"
    elif name == "drop_physical_duplicates":
        owner, symbol = acn, "_detect_duplicate_source_beacon_ids"
    elif name == "drop_new_failure_row":
        owner, symbol = acn.WorkFlowyClientNexus, "refresh_folder_cartographer_sync"
    else:
        raise AssertionError(f"unknown J counterfactual: {name}")
    original = getattr(owner, symbol)
    source = textwrap.dedent(inspect.getsource(original))
    if name == "legacy_preparation":
        source = _LEGACY_PREPARATION
    elif name == "optional_no_wrap":
        start = source.index('            if name in {"aliases", "groups"}:')
        end = source.index('            result["repair_outcomes"].append', start)
        source = source[:start] + "            outcome = run()\n" + source[end:]
    elif name == "skip_final_analysis":
        old = '            result["findings"] = analyze_beacon_snapshot(snapshot, **inputs, producer="beacon.refresh")'
        assert source.count(old) == 1
        source = source.replace(old, '            result["findings"] = []', 1)
    elif name == "continue_after_cas":
        old = '            if outcome.get("error_kind") == "source_changed_since_plan":'
        assert source.count(old) == 1
        source = source.replace(old, '            if False:  # test-only pre-join CAS regression', 1)
    else:
        old, new = {
            "bypass_retention": (
                '    policy = beacon_refresh_projection(prepared, existing_children=ether_root.get("children") or [])',
                '    policy = beacon_refresh_projection(prepared, existing_children=ether_root.get("children") or [])\n'
                '    policy["reconcile_children"] = parsed["new_children"]'),
            "discard_prepared_findings": (
                '    return {**prepared, "prepared": prepared,',
                '    prepared["findings"] = []\n    return {**prepared, "prepared": prepared,'),
            "drop_physical_duplicates": (
                '    return prepared.get("duplicate_source_beacon_ids") or {}', '    return {}'),
            "project_preseed_root": (
                'beacon_refresh_projection({**prepared, "map": source_root},',
                'beacon_refresh_projection(prepared,'),
            "drop_new_failure_row": (
                '                    new_file_outcomes.append(row)',
                '                    if policy["reconcile_children"] is not None:\n                        new_file_outcomes.append(row)'),
        }[name]
        assert source.count(old) == 1, (name, "mutation seam changed")
        source = source.replace(old, new, 1)
    namespace = dict(original.__globals__)
    exec(compile(source, original.__code__.co_filename, "exec"), namespace)
    monkeypatch.setattr(owner, symbol, namespace[symbol])


# Exact def..end from 481c27e, body SHA256 7d23d785...9a7158. A test-only
# historical source mutant, not another production preparation implementation.
_LEGACY_PREPARATION = r'''def _prepare_carto_source_file(path, repo_root, *, dry_run, claimed):
    """Prepare owned parse data; the task observes cancellation around the join.

    ``claimed`` is the existing opaque claim ID, not a new admission proof.
    The caller must hold the job's complete grant before this disk phase.
    No thread reads or stops the owning task: a user request is observed only
    after the exact data future finishes, as required by N07's CPU contract.
    """
    import copy
    try:
        cartographer = _import_cartographer_module()
    except Exception as e:  # noqa: BLE001
        raise NetworkError(f"Failed to import nexus_map_codebase in incremental scaffold: {e}") from e

    messages = []
    if (not dry_run and claimed and str(path).lower().endswith((".md", ".markdown"))
            and hasattr(cartographer, "repair_markdown_c0_controls_on_disk")):
        # This callback appends to this worker's owned data list, never to a
        # live task/client. Cancellation cannot interrupt an in-flight disk phase.
        cartographer.repair_markdown_c0_controls_on_disk(
            path, claim_id=str(claimed), log_callback=messages.append,
        )
    try:
        if not dry_run and claimed and hasattr(cartographer, "normalize_beacon_comment_field_aliases_in_file"):
            result = cartographer.normalize_beacon_comment_field_aliases_in_file(path)
            if isinstance(result, dict) and result.get("changed"):
                messages.append("refresh_file_node_beacons: normalized beacon key alias "
                                f"comments= -> comment= in {path}")
    except Exception as e:  # noqa: BLE001
        messages.append("refresh_file_node_beacons: comment-field alias normalization failed "
                        f"for {path}: {e}")
    try:
        if not dry_run and claimed and hasattr(cartographer, "normalize_duplicate_ast_beacons_in_file"):
            result = cartographer.normalize_duplicate_ast_beacons_in_file(path)
            if isinstance(result, dict) and result.get("changed"):
                messages.append("refresh_file_node_beacons: normalized duplicate AST beacons "
                                f"in {path}: {result}")
    except Exception as e:  # noqa: BLE001
        messages.append("refresh_file_node_beacons: duplicate AST beacon normalization failed "
                        f"for {path}: {e}")
    try:
        file_map = cartographer.map_codebase(path, repo_root=repo_root)
    except Exception as e:  # noqa: BLE001
        raise NetworkError(f"Cartographer map_codebase failed for {path} (incremental scaffold): {e}") from e
    return {"file_map": file_map, "new_children": copy.deepcopy(file_map.get("children") or []),
            "messages": messages}
'''
