"""U06 source decisions consume the real P0, never the unconditional client debug.

The source register checks every individual diagnostic operand; real disk,
planner, composer and snippet calls below prove the reachable normal/fault paths.
No HTTP daemon, Workflowy account or refresh is involved.
"""
import ast
import asyncio
import importlib.util
from pathlib import Path
import sys
import uuid

import pytest

from workflowy_mcp.client import api_client_nexus as acn


DEBUG_IDS = {
    "client.carto.plan.directory_skipped", "client.carto.plan.missing_file_queued",
    "client.carto.plan.file_present", "client.carto.ignore.loaded",
    "client.carto.ignore.pattern_detail", "client.carto.ignore.probes",
    "client.carto.ignore.file_read", "client.carto.ignore.reloaded",
    "client.carto.scan.walk_probe", "client.carto.scan.ignored_file",
    "client.render.compose.performance", "client.snippet.uuid.snapshot_loaded",
    "client.snippet.uuid.prefix_lookup", "client.snippet.uuid.prefix_matched",
    "client.snippet.ancestor.start", "client.snippet.ancestor.visit",
    "client.snippet.symbol.resolved",
    # DF-19 ([ap:LIJ1K6]): refresh_file_node_beacons normal-success narration.
    # C11.2 retires `client.carto.file_refresh.header_update`: the pre-reconcile
    # header write it narrated no longer exists — the count and the successful-map
    # receipt now publish in ONE post-reconcile governed update, and reuse skips
    # the whole body. No warning was dropped with it (the surviving failure sites
    # below are unchanged), and the census still proves every remaining site is
    # authored exactly once.
    "client.carto.file_refresh.start", "client.carto.file_refresh.descendant_resolved",
    "client.carto.file_refresh.directory_routed",
    "client.carto.file_refresh.complete",
    # DF-19: refresh_folder_cartographer_sync normal-success narration.
    "client.carto.folder_refresh.start", "client.carto.folder_refresh.existing_ignored",
    "client.carto.folder_refresh.file_start", "client.carto.folder_refresh.file_success",
    "client.carto.folder_refresh.deletion_pass_start", "client.carto.folder_refresh.file_deleted",
    "client.carto.folder_refresh.complete",
}
KEEP_IDS = {
    "client.carto.plan.poison_repair": "INFO",
    "client.carto.plan.poison_unrepaired": "WARNING",
    "client.carto.plan.basename_refusal": "WARNING",
    "client.carto.plan.segment_rewrite": "INFO",
    "client.carto.plan.migration_failed": "WARNING",
    "client.carto.plan.path_resolution_failed": "WARNING",
    "client.carto.plan.unsafe_missing_skipped": "WARNING",
    "client.carto.ignore.pattern_detail_failed": "WARNING",
    "client.carto.ignore.discovery_failed": "WARNING",
    "client.carto.ignore.probes_failed": "WARNING",
    "client.carto.ignore.decode_failed": "WARNING",
    "client.carto.ignore.read_failed": "WARNING",
    "client.carto.ignore.reload_failed": "WARNING",
    "client.carto.ignore.pattern_miss": "WARNING",
    "client.carto.ignore.pattern_miss_failed": "WARNING",
    "client.carto.scan.import_failed": "WARNING",
    "client.carto.scan.whitelist_failed": "WARNING",
    "client.snippet.uuid.cache_unavailable": "WARNING",
    "client.snippet.ancestor.node_missing": "WARNING",
    "client.snippet.ancestor.file_missing": "ERROR",
    # DF-19 ([ap:LIJ1K6]): refresh_file_node_beacons failures/cancellations.
    # C11.2 retires `client.carto.file_refresh.header_update_cancelled`: that
    # warning guarded the removed pre-reconcile header write, and the one
    # surviving post-reconcile update is already gated on the same cancellation
    # check before it is even attempted, so it can never be skipped-and-silent.
    # Every real failure/cancellation site below is unchanged.
    "client.carto.file_refresh.diagnostic_write_failed": "WARNING",
    "client.carto.file_refresh.stopped_no_fallback": "WARNING",
    "client.carto.file_refresh.failed": "ERROR",
    # DF-19: refresh_folder_cartographer_sync warnings.
    "client.carto.folder_refresh.progress_init_raised": "WARNING",
    "client.carto.folder_refresh.cancel_before_file": "WARNING",
    "client.carto.folder_refresh.cancel_raised_before_file": "WARNING",
    "client.carto.folder_refresh.progress_raised_after_ignore": "WARNING",
    "client.carto.folder_refresh.progress_raised_at_start": "WARNING",
    "client.carto.folder_refresh.progress_raised_after_file": "WARNING",
    "client.carto.folder_refresh.cancel_during_walk": "WARNING",
    "client.carto.folder_refresh.cancel_raised_during_walk": "WARNING",
    "client.carto.folder_refresh.walk_failed": "WARNING",
    "client.carto.folder_refresh.cancel_during_create_subtree": "WARNING",
    "client.carto.folder_refresh.cancel_raised_during_create_subtree": "WARNING",
    "client.carto.folder_refresh.cancel_during_disk_create": "WARNING",
    "client.carto.folder_refresh.cancel_raised_during_disk_create": "WARNING",
    "client.carto.folder_refresh.cancel_during_folder_create": "WARNING",
    "client.carto.folder_refresh.cancel_raised_during_folder_create": "WARNING",
    "client.carto.folder_refresh.cancel_before_subtree_create": "WARNING",
    "client.carto.folder_refresh.cancel_raised_before_subtree_create": "WARNING",
    "client.carto.folder_refresh.cancel_before_map_codebase": "WARNING",
    "client.carto.folder_refresh.cancel_raised_before_map_codebase": "WARNING",
    # DF-19: refresh_folder_cartographer_sync errors.
    "client.carto.folder_refresh.file_error": "ERROR",
    "client.carto.folder_refresh.file_exception": "ERROR",
    "client.carto.folder_refresh.delete_returned_false": "ERROR",
    "client.carto.folder_refresh.delete_failed": "ERROR",
    "client.carto.folder_refresh.new_file_prepare_failed": "ERROR",
}
FILE_ID = "11111111-1111-1111-1111-111111111111"
NODE_ID = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def policy(monkeypatch):
    # Fresh real P0 state, with no new production reset or parallel policy.
    name = "workflowy_mcp._u06_policy_" + uuid.uuid4().hex
    path = Path(acn.__file__).parents[1] / "diagnostic_policy.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(acn, "record_event", module.record_event, raising=False)
    monkeypatch.setattr(acn, "DiagnosticMessage", module.DiagnosticMessage, raising=False)
    return module


def _sites():
    tree = ast.parse(Path(acn.__file__).read_text(encoding="utf-8"))
    owners = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))
              and n.name in {"_plan_carto_folder_groups", "_CartoFolderDiskState", "_scan_carto_folder_disk"}]
    client = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "WorkFlowyClientNexus")
    owners += [n for n in client.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and n.name in {"_build_markdown_preview_from_tree", "beacon_get_code_snippet",
                               "get_code_snippet_for_resolved_node", "_extract_code_snippet_for_resolved_node",
                               "read_text_snippet_by_symbol",
                              # DF-19 ([ap:LIJ1K6]): the two protected refresh bodies.
                              "refresh_file_node_beacons", "refresh_folder_cartographer_sync"}]
    result = {}
    for owner in owners:
        for call in ast.walk(owner):
            if not isinstance(call, ast.Call):
                continue
            assert not (isinstance(call.func, ast.Name) and call.func.id == "log_event")
            assert not (isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name)
                        and call.func.value.id == "logger"), "no unconditional adapter left in U06 owners"
            if isinstance(call.func, ast.Name) and call.func.id == "record_event":
                keywords = {kw.arg: kw.value for kw in call.keywords}
                key = ast.literal_eval(keywords["source_id"])
                assert key not in result, "one authored ID per source site"
                result[key] = call, keywords
    return result


@pytest.mark.parametrize("debug", [False, True])
def test_every_source_site_has_a_counted_gate_and_preserves_its_stderr_route(policy, capsys, debug):
    sites = _sites()
    assert set(sites) == DEBUG_IDS | KEEP_IDS.keys()
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    for key, (call, kw) in sorted(sites.items()):
        disposition = ast.literal_eval(kw["disposition"]) if "disposition" in kw else "keep"
        severity = ast.literal_eval(kw["severity"]) if "severity" in kw else "INFO"
        assert (disposition, severity) == (("debug", "INFO") if key in DEBUG_IDS else ("keep", KEEP_IDS[key]))
        assert ast.literal_eval(kw["component"]) == "CLIENT"
        # Execute each actual site's constant decision operands through real P0.
        # Message interpolation is covered by reachable fixtures below, not this census.
        policy.record_event(key, source_id=key, disposition=disposition, severity=severity,
                            component=ast.literal_eval(kw["component"]))
        text = capsys.readouterr().err
        assert (key in text) is (debug or key in KEEP_IDS)
    snapshot = policy.output_snapshot()
    assert set(snapshot["sources"]) == DEBUG_IDS | KEEP_IDS.keys()
    for key, templates in snapshot["sources"].items():
        assert templates == {"unattributed": {"seen": 1, "emitted": int(debug or key in KEEP_IDS),
                                              "debug_muted": int(not debug and key in DEBUG_IDS), "cut": 0}}


def _finish_plan(plan):
    while True:
        try:
            next(plan)
        except StopIteration as done:
            return done.value


def _disk_fixture(tmp_path):
    (tmp_path / ".nexusignore").write_text(".venv\nnode_modules\n*.skip\n", encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "hidden.py").write_text("hidden = True\n", encoding="utf-8")
    (tmp_path / "kept.py").write_text("def known():\n    return 'λ'\n", encoding="utf-8")
    (tmp_path / "ignored.skip").write_text("ignored\n", encoding="utf-8")
    nodes = [
        {"id": "root", "name": "📂 repo", "note": f"Root: {tmp_path}"},
        {"id": "directory", "name": "legacy directory", "note": "Path: .venv", "parent_id": "root"},
        {"id": "present", "name": "kept.py", "note": "Path: kept.py", "parent_id": "root"},
        {"id": "missing", "name": "missing.py", "note": "Path: missing.py", "parent_id": "root"},
    ]
    return nodes


@pytest.mark.parametrize("debug", [False, True])
def test_real_scan_plan_reload_and_render_are_silent_or_debug_counted(policy, capsys, tmp_path, debug):
    nodes = _disk_fixture(tmp_path)
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    state = acn._scan_carto_folder_disk("initialize", root_path=str(tmp_path), repo_root_abs=str(tmp_path))
    # Force the existing source-rediscovery branch, without sleeping or changing its algorithm.
    state.ignore_sources = []
    state.maybe_reload_nexusignore(force=True)
    acn._scan_carto_folder_disk("start", state)
    while acn._scan_carto_folder_disk("next", state):
        acn._scan_carto_folder_disk("row", state)
    acn._scan_carto_folder_disk("close", state)
    summary = acn._scan_carto_folder_disk("summary", state)
    assert summary["ignored_disk_files"] == 1
    assert {Path(p).name for p in summary["disk_files"]} == {"kept.py"}
    plan = _finish_plan(acn._plan_carto_folder_groups(nodes, {n["id"]: n for n in nodes}, "root", True))
    assert plan["missing_count"] == plan["total_existing_files"] == 1
    assert plan["total_file_nodes"] == 2
    text = acn.WorkFlowyClientNexus._build_markdown_preview_from_tree(
        [{"id": "heading", "name": "A heading", "note": "body λ", "children": []}])
    assert "body λ" in text
    output = capsys.readouterr().err
    assert bool(output) is debug
    snapshot = policy.output_snapshot()
    required = {"client.carto.ignore.file_read", "client.carto.ignore.loaded",
                "client.carto.ignore.pattern_detail", "client.carto.ignore.probes",
                "client.carto.ignore.reloaded", "client.carto.scan.walk_probe",
                "client.carto.scan.ignored_file", "client.carto.plan.directory_skipped",
                "client.carto.plan.missing_file_queued", "client.carto.plan.file_present",
                "client.render.compose.performance"}
    assert required <= snapshot["sources"].keys()
    for key in required:
        row = snapshot["sources"][key]["unattributed"]
        assert row["seen"] > 0
        assert row["emitted" if debug else "debug_muted"] == row["seen"]


class _SnippetClient:
    beacon_get_code_snippet = acn.WorkFlowyClientNexus.beacon_get_code_snippet
    get_code_snippet_for_resolved_node = acn.WorkFlowyClientNexus.get_code_snippet_for_resolved_node
    read_text_snippet_by_symbol = acn.WorkFlowyClientNexus.read_text_snippet_by_symbol


@pytest.mark.parametrize("debug", [False, True])
def test_real_uuid_prefix_symbol_and_ancestor_narration(policy, monkeypatch, capsys, tmp_path, debug):
    path = tmp_path / "known.py"
    path.write_text("def known():\n    return 'λ'\n", encoding="utf-8")
    nodes = [{"id": FILE_ID, "name": "known.py", "note": f"Path: {path}"},
             {"id": NODE_ID, "name": "known", "note": "AST_QUALNAME: known", "parent_id": FILE_ID}]
    async def live(_client):
        return nodes, None  # Private fixture exporter; production resolution/extraction remain real.
    monkeypatch.setattr(acn, "_live_nodes_for_symbol_legs", live)
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    client = _SnippetClient()
    exact = asyncio.run(client.beacon_get_code_snippet(NODE_ID, 0))
    prefix = asyncio.run(client.beacon_get_code_snippet(NODE_ID[:8], 0))
    symbol = asyncio.run(client.read_text_snippet_by_symbol(str(path), "known", "ast", 0))
    assert exact["snippet"] == prefix["snippet"] == symbol["snippet"]
    assert "return 'λ'" in exact["snippet"]
    output = capsys.readouterr().err
    assert bool(output) is debug
    if debug:
        assert "resolved symbol 'known' (kind='ast') to node " + NODE_ID in output
        assert "%r" not in output and "%s" not in output
    snapshot = policy.output_snapshot()
    required = {key for key in DEBUG_IDS if key.startswith("client.snippet.")}
    assert required <= snapshot["sources"].keys()
    assert snapshot["sources"]["client.snippet.ancestor.visit"]["unattributed"]["seen"] == 6
    assert snapshot["sources"]["client.snippet.uuid.snapshot_loaded"]["unattributed"]["seen"] == 2
    assert snapshot["sources"]["client.snippet.uuid.prefix_matched"]["unattributed"]["seen"] == 1


def test_real_warnings_errors_and_embedded_probe_exceptions_bypass_debug(policy, monkeypatch, capsys, tmp_path):
    nodes = _disk_fixture(tmp_path)
    policy._set_debug_from_log_level("INFO")
    # A suspicious ignore miss remains visible, even though its old text says debug.
    state = acn._CartoFolderDiskState(str(tmp_path), str(tmp_path))
    assert state.is_ignored_path(str(tmp_path.parent / ".venv")) == (False, "")
    assert state._read_ignore_lines_best_effort(str(tmp_path / "absent.ignore")) == ([], None)
    nodes.append({"id": "unsafe", "name": "unrelated", "note": "Path: absent.py", "parent_id": "root"})
    _finish_plan(acn._plan_carto_folder_groups(nodes, {n["id"]: n for n in nodes}, "root", True))
    with pytest.raises(acn.NetworkError, match="Could not find ancestor FILE"):
        asyncio.run(_SnippetClient().get_code_snippet_for_resolved_node(NODE_ID, {"id": NODE_ID}, {}, 0))
    def failed_probe(self, path):
        raise OSError("probe injection")
    monkeypatch.setattr(acn._CartoFolderDiskState, "is_ignored_path", failed_probe)
    broken = acn._CartoFolderDiskState(str(tmp_path), str(tmp_path))
    broken.walk_row = str(tmp_path), [".venv"], []
    acn._scan_carto_folder_disk("row", broken)
    output = capsys.readouterr().err
    for text in ("(MISS)", "failed to decode", "skipping missing/non-file", "missing from nodes_by_id",
                 "no ancestor FILE", "probe injection"):
        assert text in output
    snapshot = policy.output_snapshot()
    for key in ("client.carto.ignore.pattern_miss", "client.carto.ignore.decode_failed",
                "client.carto.plan.unsafe_missing_skipped", "client.snippet.ancestor.node_missing",
                "client.snippet.ancestor.file_missing", "client.carto.ignore.probes", "client.carto.scan.walk_probe"):
        row = snapshot["sources"][key]["unattributed"]
        assert row["emitted"] >= 1


def test_cache_unavailable_keeps_warning_and_original_failure(policy, monkeypatch, capsys):
    async def unavailable(_client):
        raise acn.NetworkError("cache not initialized")
    monkeypatch.setattr(acn, "_live_nodes_for_symbol_legs", unavailable)
    with pytest.raises(acn.NetworkError, match="cache is not initialized"):
        asyncio.run(_SnippetClient().beacon_get_code_snippet(NODE_ID, 0))
    assert "cache not initialized; will attempt force_refresh" in capsys.readouterr().err
    assert policy.output_snapshot()["sources"]["client.snippet.uuid.cache_unavailable"]["unattributed"] == {
        "seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}


def test_descriptive_volume_thousands_of_files_and_hundreds_of_reads(policy, monkeypatch, capsys, tmp_path):
    """A workload description, never a product quota, sampler or rate limit."""
    (tmp_path / ".nexusignore").write_text("*.skip\n", encoding="utf-8")
    mapped = [{"id": "root", "name": "📂 source", "note": f"Root: {tmp_path}"}]
    for index in range(1000):
        name = f"file_{index}.py"
        (tmp_path / name).write_text("def known():\n    return 'λ'\n", encoding="utf-8")
        (tmp_path / f"ignored_{index}.skip").write_text("ignored\n", encoding="utf-8")
        mapped.append({"id": str(index), "name": name, "note": f"Path: {name}", "parent_id": "root"})
    state = acn._scan_carto_folder_disk("initialize", root_path=str(tmp_path), repo_root_abs=str(tmp_path))
    acn._scan_carto_folder_disk("start", state)
    while acn._scan_carto_folder_disk("next", state):
        acn._scan_carto_folder_disk("row", state)
    acn._scan_carto_folder_disk("close", state)
    assert len(acn._scan_carto_folder_disk("summary", state)["disk_files"]) == 1000
    plan = _finish_plan(acn._plan_carto_folder_groups(mapped, {n["id"]: n for n in mapped}, "root", True))
    assert plan["total_existing_files"] == 1000
    file = tmp_path / "file_0.py"
    nodes = [{"id": FILE_ID, "name": file.name, "note": f"Path: {file}"},
             {"id": NODE_ID, "name": "known", "note": "AST_QUALNAME: known", "parent_id": FILE_ID}]
    async def live(_client):
        return nodes, None
    monkeypatch.setattr(acn, "_live_nodes_for_symbol_legs", live)
    async def reads():
        client = _SnippetClient()
        for _ in range(100):
            result = await client.beacon_get_code_snippet(NODE_ID, 0)
            assert "return 'λ'" in result["snippet"]
            assert "body" in acn.WorkFlowyClientNexus._build_markdown_preview_from_tree(
                [{"id": "render", "name": "heading", "note": "body", "children": []}])
    asyncio.run(reads())
    output = capsys.readouterr().err
    assert output == "", f"descriptive workload emitted {len(output.splitlines())} stderr lines"
    snapshot = policy.output_snapshot()
    expected = {"client.carto.scan.ignored_file": 1000, "client.carto.plan.file_present": 1000,
                "client.snippet.uuid.snapshot_loaded": 100, "client.snippet.ancestor.start": 100,
                "client.snippet.ancestor.visit": 200, "client.render.compose.performance": 100}
    for key, seen in expected.items():
        assert snapshot["sources"][key]["unattributed"] == {
            "seen": seen, "emitted": 0, "debug_muted": seen, "cut": 0}
    assert snapshot["totals"]["emitted"] == 0
    assert snapshot["totals"]["seen"] == snapshot["totals"]["debug_muted"]
    assert snapshot["totals"]["seen"] == 2504
    assert len(snapshot["sources"]) == len(expected) + 4  # ignore read/load/pattern/probes, not file names


# ---------------------------------------------------------------------------
# DF-19 ([ap:LIJ1K6]): the two J-pinned refresh bodies, logging-only diet.
# ---------------------------------------------------------------------------

# sha256(ast.dump(..., include_attributes=False)) of each body at its anchor
# commit, after removing the logging calls this grant owns: log_event(...)
# statements, record_event(...) statements and the genuinely unused
# `logger = _ClientLogger()` constructions. The two anchors are the last commits
# that changed each body for a non-logging reason:
#   * refresh_file_node_beacons — C11.2 successful-map reuse (769756e: the
#     receipt reuse block, the post-reconcile receipt/header write and the
#     skipped_unchanged/source_files_hashed result keys);
#   * refresh_folder_cartographer_sync — C11.2 folder counters (769756e: the
#     skipped-unchanged/source-hashed counters and their summary keys).
# The cell keeps its historical meaning: any further statement, result,
# exception, ordering or mutation change beyond the logging calls fails it.
DF19_BASE = "0555df67eb156e9a4651f0e8c7b8eb5518fa8a8d"
DF19_C11_2_ANCHOR = "769756ec73106ea22b04b2344e2114e4ea468409"
DF19_LOGGING_STRIPPED_AST_SHA256 = {
    "refresh_file_node_beacons":
        "1d49855184bac1118faccec91094f6a22d7a70af5e9b8dab26f6e8fbcc0ab034",
    "refresh_folder_cartographer_sync":
        "72fdbf1ff28c36474c5013ed88fdf7cf0f60493bbd6a2726a6fea2c95a28e6c9",
}


class _Df19LoggingCallsRemoved(ast.NodeTransformer):
    """Drop exactly the logging statements the DF-19 grant may change."""

    def visit_Expr(self, node):
        value = node.value
        if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                and value.func.id in {"log_event", "record_event"}):
            return None
        return self.generic_visit(node)

    def visit_Assign(self, node):
        if (isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name)
                and node.value.func.id == "_ClientLogger"):
            return None
        return self.generic_visit(node)


def _df19_logging_stripped_ast_sha256(node):
    import copy
    import hashlib
    stripped = _Df19LoggingCallsRemoved().visit(copy.deepcopy(node))
    return hashlib.sha256(ast.dump(stripped, include_attributes=False).encode("utf-8")).hexdigest()


def test_df19_refresh_bodies_unchanged_once_logging_calls_are_removed():
    """Preservation cell: both bodies equal their last non-logging anchor modulo logging."""
    tree = ast.parse(Path(acn.__file__).read_text(encoding="utf-8"))
    client = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "WorkFlowyClientNexus")
    for name, expected in DF19_LOGGING_STRIPPED_AST_SHA256.items():
        node = next(n for n in client.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
        assert _df19_logging_stripped_ast_sha256(node) == expected, name


def _install_df19_file_fakes(monkeypatch, tmp_path, *, reconcile_tree):
    from workflowy_mcp.client import workflowy_move_reconcile
    source_path = tmp_path / "fixture_df19.py"
    source_path.write_bytes(b"def known():\n    return 1\n\n\ndef other():\n    return 2\n")
    nodes = [{"id": FILE_ID, "name": "fixture_df19.py",
              "note": f"Path: {source_path}\nLINE COUNT: 1\n\nsuffix stays\n"}]
    observed = {"updates": [], "reconciles": []}

    async def fake_export_nodes_impl(_client, node_id=None, **_kwargs):
        return {"nodes": [dict(n) for n in nodes]}

    async def fake_update_node(_self, node_id, req):
        observed["updates"].append(str(node_id))
        observed["note"] = req.note
        nodes[0]["note"] = req.note

    async def fail_create(_self, req, _internal_call=False, **_kw):  # pragma: no cover
        raise AssertionError("unexpected create_node in DF-19 file cell")

    async def fail_delete(_self, node_id):  # pragma: no cover
        raise AssertionError("unexpected delete_node in DF-19 file cell")

    async def fail_move(_self, node_id, parent, position="top"):  # pragma: no cover
        raise AssertionError("unexpected move_node in DF-19 file cell")

    async def fake_reconcile_tree(**kwargs):
        observed["reconciles"].append(kwargs["dry_run"])
        result = reconcile_tree(**kwargs)
        # C11.2: a successful reconcile is the engine's own completion witness —
        # it fills the returned UUIDs into the desired tree and marks the source
        # complete. A fake that keeps status right must do the same, so the one
        # post-reconcile receipt/header update has something true to publish.
        if isinstance(result, dict) and result.get("success") and not kwargs["dry_run"]:
            _acknowledge_completed_mapping(kwargs["source_json"])
        return result

    async def fake_list_nodes(_self, request):
        return [], None

    monkeypatch.setattr(acn, "export_nodes_impl", fake_export_nodes_impl)
    monkeypatch.setattr(acn.WorkFlowyClientNexus, "update_node", fake_update_node)
    monkeypatch.setattr(acn.WorkFlowyClientNexus, "create_node", fail_create)
    monkeypatch.setattr(acn.WorkFlowyClientNexus, "delete_node", fail_delete)
    monkeypatch.setattr(acn.WorkFlowyClientNexus, "move_node", fail_move)
    monkeypatch.setattr(acn.WorkFlowyClientNexus, "list_nodes", fake_list_nodes)
    monkeypatch.setattr(workflowy_move_reconcile, "reconcile_tree", fake_reconcile_tree)
    monkeypatch.setattr(acn.WorkFlowyClientNexus, "_mark_nodes_export_dirty", lambda _self, _ids: None)
    monkeypatch.setenv("CARTO_JOB_DIR", str(tmp_path))
    monkeypatch.delenv("CARTO_JOB_FILE", raising=False)
    return source_path, observed


def _acknowledge_completed_mapping(source):
    """Give every created node its returned UUID and mark the map complete."""
    counter = iter(range(1, 10000))

    def visit(rows):
        for row in rows:
            if not row.get("id"):
                row["id"] = f"df19-created-{next(counter)}"
            visit(row.get("children") or [])

    visit(source["nodes"])
    source["_carto_refresh_complete"] = True


@pytest.mark.parametrize("debug", [False, True])
def test_df19_file_refresh_real_success_is_silent_or_debug_counted(
        policy, monkeypatch, capsys, tmp_path, debug):
    source_path, observed = _install_df19_file_fakes(
        monkeypatch, tmp_path,
        reconcile_tree=lambda **kwargs: {"success": True, "planned": True, "dry_run": kwargs["dry_run"]})
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    client = object.__new__(acn.WorkFlowyClientNexus)
    result = asyncio.run(client.refresh_file_node_beacons(FILE_ID, dry_run=False))
    assert result["success"] is True
    assert observed["reconciles"] == [False]
    # C11.2: the count and the successful-map receipt publish in ONE
    # post-reconcile governed note update (the pre-reconcile header write is
    # gone), so the successful path still makes exactly one FILE note write.
    assert observed["updates"] == [FILE_ID], observed["updates"]
    assert acn._file_note_header(observed["note"])["receipt"]["schema"] == 1
    output = capsys.readouterr().err
    assert ("(incremental scaffold) start" in output) is debug
    assert ("incremental scaffold complete" in output) is debug
    snapshot = policy.output_snapshot()
    for key in ("client.carto.file_refresh.start", "client.carto.file_refresh.complete"):
        row = snapshot["sources"][key]["unattributed"]
        assert row["seen"] == 1, key
        assert row["emitted" if debug else "debug_muted"] == 1, key
        assert row["cut"] == 0, key
    # The retired pre-reconcile narration ID is gone for good, not merely muted.
    assert "client.carto.file_refresh.header_update" not in snapshot["sources"]


def test_df19_file_refresh_real_failure_emits_error_and_raises(
        policy, monkeypatch, capsys, tmp_path):
    def boom(**_kwargs):
        raise RuntimeError("reconcile boom")
    _install_df19_file_fakes(monkeypatch, tmp_path, reconcile_tree=boom)
    policy._set_debug_from_log_level("INFO")
    client = object.__new__(acn.WorkFlowyClientNexus)
    with pytest.raises(acn.NetworkError, match="no legacy fallback exists"):
        asyncio.run(client.refresh_file_node_beacons(FILE_ID, dry_run=False))
    output = capsys.readouterr().err
    assert "incremental scaffold failed; raising job failure" in output
    assert "reconcile boom" in output
    row = policy.output_snapshot()["sources"]["client.carto.file_refresh.failed"]["unattributed"]
    assert row == {"seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}


def _run_df19_folder_sync(monkeypatch, tmp_path, *, inner_result, cancel_callback=None):
    (tmp_path / "present.py").write_bytes(b"def present():\n    return 1\n")
    folder = {"id": "FOLDER", "name": "📂 folder", "note": f"Path: {tmp_path}"}
    f_present = {"id": "F1", "name": "🐍 present.py",
                 "note": f"Path: {tmp_path / 'present.py'}", "parent_id": "FOLDER"}
    f_missing = {"id": "F2", "name": "🐍 missing.py",
                 "note": f"Path: {tmp_path / 'missing.py'}", "parent_id": "FOLDER"}
    nodes = [folder, f_present, f_missing]
    observed = {"refreshed": [], "deletes": []}

    async def fake_export_nodes_impl(_client, node_id=None, **_kwargs):
        return {"nodes": [dict(n) for n in nodes]}

    def fake_resolve(*, node_id, nodes_by_id):
        table = {"FOLDER": str(tmp_path), "F1": str(tmp_path / "present.py"),
                 "F2": str(tmp_path / "missing.py")}
        return {"abs_path": table.get(str(node_id), ""), "root_abs": None}

    async def fake_refresh_file(_self, file_node_id, **_kwargs):
        observed["refreshed"].append(str(file_node_id))
        return dict(inner_result)

    async def fake_delete(_self, node_id):
        observed["deletes"].append(str(node_id))
        return True

    async def fake_update(_self, node_id, req):
        pass

    async def fake_create(_self, req, _internal_call=False, **_kw):  # pragma: no cover
        raise AssertionError("unexpected create_node in DF-19 folder cell")

    async def fake_move(_self, node_id, parent, position="top"):  # pragma: no cover
        raise AssertionError("unexpected move_node in DF-19 folder cell")

    monkeypatch.setattr(acn, "export_nodes_impl", fake_export_nodes_impl)
    monkeypatch.setattr(acn, "resolve_cartographer_path_from_node", fake_resolve)
    monkeypatch.setattr(acn.WorkFlowyClientNexus, "refresh_file_node_beacons", fake_refresh_file)
    monkeypatch.setattr(acn.WorkFlowyClientNexus, "delete_node", fake_delete)
    monkeypatch.setattr(acn.WorkFlowyClientNexus, "update_node", fake_update)
    monkeypatch.setattr(acn.WorkFlowyClientNexus, "create_node", fake_create)
    monkeypatch.setattr(acn.WorkFlowyClientNexus, "move_node", fake_move)
    monkeypatch.delenv("CARTO_JOB_FILE", raising=False)

    client = object.__new__(acn.WorkFlowyClientNexus)
    return asyncio.run(client.refresh_folder_cartographer_sync(
        "FOLDER", dry_run=False, cancel_callback=cancel_callback)), observed


@pytest.mark.parametrize("debug", [False, True])
def test_df19_folder_refresh_real_success_is_silent_or_debug_counted(
        policy, monkeypatch, capsys, tmp_path, debug):
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    result, observed = _run_df19_folder_sync(
        monkeypatch, tmp_path, inner_result={"success": True, "refreshed_file_nodes": 1})
    output = capsys.readouterr().err
    assert result["success"] is True
    assert observed["refreshed"] == ["F1"] and observed["deletes"] == ["F2"]
    assert ("refresh_folder_cartographer_sync start" in output) is debug
    assert ("refresh_folder_cartographer_sync complete" in output) is debug
    snapshot = policy.output_snapshot()
    for key in ("client.carto.folder_refresh.start", "client.carto.folder_refresh.file_start",
                "client.carto.folder_refresh.file_success", "client.carto.folder_refresh.deletion_pass_start",
                "client.carto.folder_refresh.file_deleted", "client.carto.folder_refresh.complete"):
        row = snapshot["sources"][key]["unattributed"]
        assert row["seen"] == 1, key
        assert row["emitted" if debug else "debug_muted"] == 1, key
        assert row["cut"] == 0, key


def test_df19_folder_refresh_real_failure_and_cancellation_stay_visible(
        policy, monkeypatch, capsys, tmp_path):
    policy._set_debug_from_log_level("INFO")
    result, _observed = _run_df19_folder_sync(
        monkeypatch, tmp_path, inner_result={"success": False, "error": "boom from fake"})
    assert any("boom from fake" in str(error) for error in result["refresh_errors"])
    first = capsys.readouterr().err
    assert "per-file refresh error" in first
    assert "boom from fake" in first
    assert policy.output_snapshot()["sources"]["client.carto.folder_refresh.file_error"]["unattributed"] == {
        "seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}
    cancelled, cancelled_observed = _run_df19_folder_sync(
        monkeypatch, tmp_path, inner_result={"success": True, "refreshed_file_nodes": 1},
        cancel_callback=lambda: True)
    assert cancelled_observed["refreshed"] == []  # cancellation observed before the first FILE
    second = capsys.readouterr().err
    assert "cancellation requested; stopping before FILE node_id=F1" in second
    assert policy.output_snapshot()["sources"]["client.carto.folder_refresh.cancel_before_file"]["unattributed"] == {
        "seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}
