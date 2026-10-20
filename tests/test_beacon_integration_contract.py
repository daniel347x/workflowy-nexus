"""U09 joined-component witnesses; NOT tests of activated protected gestures.

J replaces the ``joined`` fixture with a driver calling the real R1-R7 hooks
under the existing grant/claim, retaining these scenario assertions. Do not mock
the real hook under test then: only disk/Workflowy execution boundaries may be
doubles. ComponentJoin below is deliberately a TEST-ONLY orchestrator.
"""
from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace

import pytest

import markdown_roundtrip as mdr
import nexus_map_codebase as nmc
from beacon_source import read_source_snapshot
from workflowy_mcp import beacon_refresh_support as support, server as srv
from workflowy_mcp.mcp_api_registry import dispatch_operation
from test_beacon_structure_recovery import block, corrupt
from test_beacon_batch_local_admission import setup_batch, _run
from test_beacon_markdown_preparation import heading


def _ids(nodes):
    return {str(n["id"]) for n in nodes if n.get("id")} | set().union(
        *(_ids(n.get("children") or []) for n in nodes))


class ComponentJoin:
    """Exact call ordering and output propagation, never a production runner."""
    def __init__(self):
        self.calls, self.deleted, self.created = [], [], []
        self.existing = {}

    def _reconcile(self, path, policy):
        self.calls.append("seed/reconcile")
        assert policy["reconcile_children"] is not None
        old = {"id": "file", "children": self.existing.get(str(path), [])}
        desired = {"children": copy.deepcopy(policy["reconcile_children"] + policy["retained_sections"])}
        # Real U03 identity matcher, fake Workflowy execution boundary.
        nmc.reconcile_trees_cartographer(desired, old)
        self.deleted.extend(sorted(_ids(old["children"]) - _ids(desired["children"])))
        for i, node in enumerate(desired["children"]):
            if not node.get("id"):
                node["id"] = f"new-{i}"
                self.created.append(node["id"])
        self.existing[str(path)] = desired["children"]
        return desired

    def refresh(self, paths, *, dry=False, claim="parent", new_files=()):
        rows = []
        for path in paths:
            self.calls.append("prepare")
            prepared = support.prepare_beacon_source(path, dry_run=dry, claim_id=claim)
            self.calls.append("projection")
            policy = support.beacon_refresh_projection(prepared, existing_children=self.existing.get(str(path), []))
            row = {**prepared, "preserve_existing": policy["preserve_existing"],
                   "projection": policy, "new_file": path in new_files}
            if not policy["preserve_existing"]:
                seeded = self._reconcile(path, policy)
                # R1/R2: U03's report is read AFTER seeding too, not lost.
                row["reconcile_report"] = seeded.get("_beacon_reconcile_report", {})
                row["status"] = "refreshed" if policy["state"] == "valid" else "partial_section"
            rows.append(row)
        self.calls.append("aggregate")
        aggregate = support.aggregate_beacon_outcomes(rows)
        self.calls.append("terminal")
        return support.beacon_job_outcome(aggregate)

    def regenerate(self, path, generated, forest, *, phase8=None, fail_before_publish=False):
        self.calls.append("observe-before-phase6")
        before = read_source_snapshot(path)
        self.calls.append("prepare-generated")
        prepared = mdr.prepare_generated_markdown_beacons(generated, forest, before)
        if fail_before_publish:
            return prepared
        self.calls.append("publish-once")
        publication = mdr.publish_generated_markdown_beacons(prepared["publication_plan"])
        row = {"file": str(path), "status": "committed" if publication["success"] else "failed",
               "changed": publication["changed"], "publication": publication,
               **{k: prepared[k] for k in ("outcomes", "findings", "omissions", "relocations", "analysis_error")}}
        self.calls.append("phase8")
        self.calls.append("aggregate")
        aggregate = support.aggregate_beacon_outcomes([row])
        self.calls.append("terminal")
        return support.beacon_job_outcome(aggregate, phase8=phase8)


@pytest.fixture
def joined():
    """Retarget ONLY this driver at J; current pass means component readiness."""
    return ComponentJoin()


def _write(path, rows):
    path.write_bytes(("\n".join(rows) + "\n").encode())


def _state(path):
    return path.read_bytes(), path.stat().st_mtime_ns


def test_r1_r2_retention_before_seed_and_uuid_recovery(joined, tmp_path):
    path = tmp_path / "retain.py"
    rows = block("python", "keep") + ["def keep():", "    return 1"]
    _write(path, rows)
    original = support.prepare_beacon_source(path)["map"]["children"]
    original[0]["id"] = "existing-uuid"
    joined.existing[str(path)] = original
    _write(path, rows + ["def broken(:"])
    before = _state(path)
    bad = joined.refresh([path])
    assert joined.calls == ["prepare", "projection", "aggregate", "terminal"]
    assert joined.created == joined.deleted == []
    assert _ids(joined.existing[str(path)]) == {"existing-uuid"}
    assert bad["files"][0]["preserve_existing"] and bad["status"] == "failed"
    assert bad["findings_by_code"]["mapper_parse_error"] == 1 and _state(path) == before
    _write(path, rows)
    joined.calls.clear()
    good = joined.refresh([path])
    assert joined.calls == ["prepare", "projection", "seed/reconcile", "aggregate", "terminal"]
    assert joined.created == joined.deleted == []
    assert _ids(joined.existing[str(path)]) == {"existing-uuid"}
    assert good["status"] == "completed"


def test_r2_r3_folder_clean_corrupt_unreadable_and_new_files(joined, tmp_path):
    clean, corrupt_file, unreadable, new = [tmp_path / n for n in ("clean.py", "corrupt.py", "unreadable.md", "new.py")]
    _write(clean, block("python", "clean") + ["def clean():", "    return 1"])
    _write(corrupt_file, corrupt("python", 1) + ["def bad():", "    return 1"] + block("python", "good") + ["def good():", "    return 2"])
    unreadable.write_bytes(b"\xffnot utf8\n")
    _write(new, block("python", "new") + ["def fresh():", "    return 3"])
    before = [_state(p) for p in (clean, corrupt_file, unreadable, new)]
    result = joined.refresh([clean, corrupt_file, unreadable, new], new_files=[unreadable, new])
    assert result["status"] == "completed_with_warnings" and result["partial_success"]
    assert (result["successful"], result["failed"], result["skipped"]) == (3, 1, 0)
    assert result["files"][2]["new_file"] and result["files"][2]["error_kind"] == "not_utf8"
    assert result["files"][3]["new_file"] and result["files"][3]["status"] == "refreshed"
    assert result["findings_by_code"]["unterminated_block"] == 1
    assert result["findings_by_code"]["file_unreadable"] == 1
    assert [_state(p) for p in (clean, corrupt_file, unreadable, new)] == before


def test_r2_duplicate_evidence_includes_unmapped_physical_copy(tmp_path):
    path = tmp_path / "duplicate.py"
    _write(path, block("python", "twice") + ["def first():", "    return 1", ""] +
           block("python", "twice") + ["value = 2"])
    result = support.prepare_beacon_source(path)
    occurrences = result["duplicate_source_beacon_ids"]["twice"]
    assert len(occurrences) == 2 and occurrences[0]["line"] < occurrences[1]["line"]
    assert all(row["path"].startswith(str(path) + ":") for row in occurrences)
    assert any(f["code"] == "block_not_mapped" for f in result["findings"])


@pytest.mark.parametrize("reason,satisfied", [("already_satisfied", True), ("already_absent", True),
    ("beacon_id_not_found_on_disk", False), ("note_beacon_id_missing_on_disk", False), (None, False)])
def test_r7_only_explicit_satisfied_noops_allow_followup_refresh(reason, satisfied):
    raw = {"success": False, "operation": "noop", "noop_reason": reason, "findings": [{"code": "duplicate_id"}]}
    result = support.beacon_legacy_outcome(raw)
    assert result["success"] is result["satisfied"] is satisfied
    assert result["writer_success"] is False and result["findings"] == raw["findings"]
    rejected = support.beacon_legacy_outcome({**raw, "noop_reason": "already_satisfied", "error": "rejected edit"})
    assert rejected["success"] is rejected["satisfied"] is False
    assert raw["success"] is False  # data projection never rewrites its input


def test_r7_interrupted_delete_rerun_is_satisfied_but_unknown_labels_are_not(tmp_path):
    path = tmp_path / "rerun.py"
    _write(path, block("python", "good") + ["def good():", "    return 1"])
    note = "AST_QUALNAME: good\nBEACON (AST)\nid: good\n"
    first = nmc.update_beacon_from_node_python(str(path), "good", note)
    assert first["operation"] == "deleted_beacon"
    after = _state(path)
    rerun = nmc.update_beacon_from_node_python(str(path), "good", note)
    assert rerun["operation"] == "noop" and rerun["noop_reason"] == "no_beacon_at_target"
    projected = support.beacon_legacy_outcome({**rerun, "success": False})
    assert projected["success"] is True and projected["noop_reason"] == "already_absent"
    assert _state(path) == after
    unknown = nmc.update_beacon_from_node_python(str(path), "missing #intended", "AST_QUALNAME: missing\nBEACON (AST)\nid: missing\n")
    assert support.beacon_legacy_outcome({**unknown, "success": False})["satisfied"] is False
    assert _state(path) == after
    safe = nmc.update_beacon_from_node_python(str(path), "good #new", "AST_QUALNAME: good\n")
    assert safe["operation"] == "created_beacon" and b"slice_labels=new," in path.read_bytes()


def test_r4_allowed_bulk_projection_keeps_failclosed_trigger_and_all_node_data(monkeypatch):
    results = [
        {"success": True, "operation": "updated_beacon", "findings": [{"code": "duplicate_id"}]},
        {"success": False, "operation": "noop", "noop_reason": "already_absent", "findings": [{"code": "orphan_close"}]},
        {"success": False, "operation": "noop", "noop_reason": "beacon_id_not_found_on_disk"},
    ]
    class Client:
        async def update_cached_node_name(self, **kwargs):
            pass
        async def update_beacon_from_node(self, **kwargs):
            return copy.deepcopy(results[int(kwargs["node_id"])])
    monkeypatch.setattr(srv, "_node_name_tags_match_beacon_block_in_note", lambda node: False)
    summary = {"node_updates": 0, "nodes_skipped": 0, "nodes_skipped_in_sync": 0, "errors": []}
    count, cancelled = asyncio.run(srv._bulk_apply_per_file_inner_loop(
        Client(), [{"id": str(i), "name": "node"} for i in range(3)], "one.py", summary,
        lambda: False, lambda msg: None, lambda: None))
    assert count == summary["node_updates"] == 1 and cancelled is False
    assert summary["nodes_skipped"] == 2 and len(summary["errors"]) == 2
    assert summary["nodes_satisfied"] == 1 and len(summary["node_outcomes"]) == 3
    assert summary["node_outcomes"][1]["success"] is False
    assert summary["node_outcomes"][1]["noop_reason"] == "already_absent"
    assert [r["findings"] for r in summary["node_outcomes"]] == [r.get("findings", []) for r in results]


def test_r4_r7_joined_bulk_keeps_refresh_warning_and_partial_success():
    """J retargets at the protected job; this exercises supplied adapters only."""
    raw = [{"success": True, "operation": "updated_beacon"},
           {"success": False, "operation": "noop", "noop_reason": "already_absent"},
           {"success": False, "operation": "noop", "noop_reason": "beacon_id_not_found_on_disk"}]
    nodes = [support.beacon_legacy_outcome(r) for r in raw]
    assert [n["success"] for n in nodes] == [True, True, False]
    result = support.beacon_job_outcome(support.aggregate_beacon_outcomes([
        {"file": "good.py", "status": "refreshed", "changed": True, "node_outcomes": nodes[:2],
         "warnings": [{"type": "duplicate_source_beacon_id"}]},
        {"file": "unresolved.py", "status": "failed", "node_outcomes": nodes[2:], "error": "unknown identity"}]))
    assert result["status"] == "completed_with_warnings" and result["partial_success"]
    assert result["warnings_by_type"] == {"duplicate_source_beacon_id": 1}
    assert (result["successful"], result["failed"]) == (1, 1)


def test_r5_r6_one_publication_and_phase8_failure_do_not_erase_disk(joined, tmp_path, monkeypatch):
    path = tmp_path / "generated.md"
    path.write_bytes(b"old disk\r\n")
    before = _state(path)
    generated = b"# Good\n\nGenerated body.\n"
    forest = {"children": [heading("Good #good", "good", node_id="good-uuid")]}
    joined.regenerate(path, generated, forest, fail_before_publish=True)
    assert _state(path) == before and joined.calls == ["observe-before-phase6", "prepare-generated"]
    joined.calls.clear()
    commits = []
    original = mdr.publish_generated_markdown_beacons
    def publish(plan):
        commits.append(plan)
        return original(plan)
    monkeypatch.setattr(mdr, "publish_generated_markdown_beacons", publish)
    result = joined.regenerate(path, generated, forest, phase8={"success": False, "error": "refresh unavailable"})
    assert joined.calls == ["observe-before-phase6", "prepare-generated", "publish-once", "phase8", "aggregate", "terminal"]
    assert len(commits) == 1 and path.read_bytes() != before[0]
    assert b"id=good," in path.read_bytes() and b"Generated body." in path.read_bytes()
    assert result["files_changed"] == [str(path)] and result["files"][0]["publication"]["success"]
    assert result["status"] == "completed_with_warnings" and result["phase8"]["success"] is False


@pytest.mark.parametrize("shape,number", [("opening", 14), ("closing", 7), ("unterminated", 1), ("stray_bracket", 4)])
@pytest.mark.parametrize("operation", ["tags.ensure", "claimed_preparation", "legacy_update", "folder_check"])
def test_never_brittle_four_shapes_four_operations(setup_batch, shape, number, operation):
    """Good block's exact bytes survive or change only by the requested field."""
    build, _state_unused = setup_batch
    client, ids, (path,) = build(names=("good",))
    bad = corrupt("python", number)
    rows = bad + ["def bad():", "    return 0", ""] + block("python", "good") + ["def good():", "    return 1"]
    _write(path, rows)
    before = _state(path)
    if operation == "tags.ensure":
        result = _run([{"symbol": "good", "tags": ["new"]}])
        assert result["summary"]["committed"] == 1
        expected = before[0].replace(b"id=good,\n# slice_labels=one,two,", b"id=good,\n# slice_labels=one,two,new,")
        assert expected != before[0] and path.read_bytes() == expected
    elif operation == "legacy_update":
        result = nmc.update_beacon_from_node_python(str(path), "good #new", "AST_QUALNAME: good\nBEACON (AST)\nid: good\n")
        assert result["operation"] == "updated_beacon"
        assert path.read_bytes() == before[0].replace(b"id=good,\n# slice_labels=one,two,", b"id=good,\n# slice_labels=new,")
    else:
        if operation == "claimed_preparation":
            result = support.prepare_beacon_source(path, claim_id="owned")
            findings = result["findings"]
            assert result["status"] == "prepared"
            assert any(n.get("ast_name") == "good" for n in result["map"]["children"])
        else:
            from workflowy_mcp.beacon_integrity import run_beacon_check
            result = run_beacon_check([{"abs_path": str(path), "display_path": path.name, "node_id": ids["good"]}], min_severity="info")
            findings = result["rows"]
            assert result["counts"]["files_checked"] == 1
        # A stray bracket is tolerated non-record text, not a new check code.
        if shape != "stray_bracket":
            assert any(f["beacon_id"] != "good" for f in findings)
        assert not any(f["beacon_id"] == "good" for f in findings)
        assert _state(path) == before
    assert path.read_bytes().startswith(("\n".join(bad) + "\n").encode())
    # New U09 all-operation answer contract. The inherited U01/U06 local-write
    # assertions above are controls already green at the U09 base, not new fixes.
    final = support.prepare_beacon_source(path)
    answer = support.beacon_job_outcome(support.aggregate_beacon_outcomes([final]))
    assert answer["files"][0]["findings"] == final["findings"]
    assert answer["findings_total"] == len(final["findings"]) and answer["status"] != "failed"


def test_previous_front_acknowledgements_retain_findings(monkeypatch, tmp_path):
    """Actual handler/ack projections, with engines isolated, not gesture mocks."""
    from workflowy_mcp import beacon_fix, beacon_integrity
    finding = {"code": "duplicate_id", "finding_id": "bf1:fixture", "members": [{"line": 1}]}
    result = {"success": True, "changed": True, "summary": {"committed": 1}, "findings": [finding]}
    async def tags(*a, **kw):
        return copy.deepcopy(result)
    monkeypatch.setattr(srv, "_beacon_tags_mutate_impl", tags)
    registry = srv.build_beacon_registry()
    for verb in ("tags.ensure", "tags.remove"):
        ack = asyncio.run(dispatch_operation(registry, verb, {"symbols": ["x"], "tags": ["y"], "root_handles": ["root"]}))
        assert ack["detail"]["findings"] == [finding]
    async def check(*a, **kw):
        return {"success": True, "rows": [finding]}
    monkeypatch.setattr(srv, "_beacon_check_impl", check)
    assert asyncio.run(dispatch_operation(registry, "check", {"file_path": str(tmp_path / "check.py")}))["rows"] == [finding]
    async def snippet(*a, **kw):
        return {"text": "useful", "findings": [finding], "observed": {"file_sha256": "version"}}
    monkeypatch.setattr(srv, "_beacon_snippet_impl", snippet)
    assert asyncio.run(dispatch_operation(registry, "snippet", {"source_handle": "x", "format": "json"}))["findings"] == [finding]
    monkeypatch.setattr(srv, "_current_cache_by_id", lambda: {})
    async def fix(*a, **kw):
        return copy.deepcopy(result)
    monkeypatch.setattr(beacon_fix, "run_beacon_fix", fix)
    assert asyncio.run(dispatch_operation(registry, "fix", {"items": []}))["detail"]["findings"] == [finding]
    class Client:
        async def update_beacon_from_node(self, **kw):
            return {"success": False, "operation": "noop", "noop_reason": "already_satisfied", "source_path": "x.py"}
    async def read(*a, **kw):
        return SimpleNamespace(name="x", note="")
    async def acquire(*a, **kw):
        return []
    monkeypatch.setattr(srv, "get_client", lambda: Client())
    monkeypatch.setattr(srv, "_rate_limiter", None)
    monkeypatch.setattr(srv, "_resolve_beacon_graph_handle", lambda handle: (handle, {}))
    monkeypatch.setattr(srv, "_node_read_impl", read)
    monkeypatch.setattr(srv, "_acquire_single_beacon_q3_lease", acquire)
    monkeypatch.setattr(beacon_integrity, "_observe_beacon_file", lambda p: {"rows": [finding], "file_sha256": "current"})
    ack = asyncio.run(dispatch_operation(registry, "sync_node", {"node_handle": "x"}))
    assert ack["detail"]["findings"] == [finding] and ack["success"] is False
    direct = asyncio.run(srv.update_beacon_from_node("x", "x", ""))
    assert direct["findings"] == [finding] and direct["success"] is False
    assert direct["findings_basis"] == "current_disk_after_legacy_writer"
