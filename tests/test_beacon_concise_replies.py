"""Beacon verbs answer concisely by default; detail='full' still returns everything ([ap:N0YNG6]).

Sizes are the MCP content text an agent receives: indent-2 JSON, UTF-8
(byte-identical to the live 2026-10-30 replies). Each compact default is also
pinned as exactly the projection of the same call's full reply, so the flag
loses nothing.
"""
from __future__ import annotations

import asyncio
import json

import pytest

import beacon_check_fixtures as fx
from coherence_harness import make_boundary_capable
from test_beacon_batch_local_admission import _block, modes, setup_batch, srv  # noqa: F401 (fixture)
from test_beacon_check_verb import _NoNetworkClient
from test_beacon_fix_verb import _block as _fix_block, _finding as _fix_finding, _item as _fix_item, _raw, env  # noqa: F401 (fixture)
from workflowy_mcp import beacon_integrity as bi
from workflowy_mcp.beacon_batch import compact_beacon_batch_result, compact_sync_result, project_sync_result
from workflowy_mcp.beacon_fix import compact_beacon_fix_result
from workflowy_mcp.mcp_api_registry import dispatch_operation


def _size(reply) -> int:
    return len(json.dumps(reply, indent=2, ensure_ascii=False).encode("utf-8"))


def _lines(reply) -> int:
    return json.dumps(reply, indent=2, ensure_ascii=False).count("\n") + 1


def _receipt(capsys, label, compact, full):
    """One measured before/after line in the test log (full = the pre-change default)."""
    with capsys.disabled():
        print("BEACON_REPLY_SIZE " + json.dumps({
            "case": label, "compact_bytes": _size(compact), "compact_lines": _lines(compact),
            "full_bytes": _size(full), "full_lines": _lines(full)}), flush=True)


def _failure_receipt(capsys, label, reply, document):
    """Before = the same failure reply with the old attached describe document."""
    before = {**{k: v for k, v in reply.items() if k != "help"}, "operation_doc": document}
    with capsys.disabled():
        print("FAILURE_REPLY_SIZE " + json.dumps({
            "case": label, "before_bytes": _size(before), "after_bytes": _size(reply),
            "after_lines": _lines(reply)}), flush=True)


def _tags(verb, ops, **params):
    return asyncio.run(dispatch_operation(srv.build_beacon_registry(), verb, {
        "operations": ops, "root_handles": [modes._ROOT], **params}))


# ---------------------------------------------------------------------------
# tags.ensure / tags.remove
# ---------------------------------------------------------------------------


def test_fifty_row_remove_answers_in_a_few_lines_and_full_keeps_the_ledger(setup_batch, capsys):
    build, _ = setup_batch
    names = [f"fn_{i}" for i in range(50)]
    ops = [{"symbol": name, "tags": ["old"]} for name in names]
    _client, _ids, (path,) = build(names)
    compact = _tags("tags.remove", ops)
    assert compact["success"] is True and compact["changed"] is True and compact["warnings"] == []
    detail = compact["detail"]
    assert detail["summary_line"] == "50 committed · 0 noop · 0 failed"
    assert detail["summary"]["committed"] == 50 and detail["files_changed"] == [str(path)]
    assert detail["attention"] == [] and "full_detail" not in detail
    assert detail["findings_summary"].startswith("0 errors · 0 warnings · ")
    assert not {"results", "findings", "resolution_report"} & set(detail)
    assert _size(compact) < 1200, _size(compact)

    build(names)  # the same bytes again, for the full form of the same call
    full = _tags("tags.remove", ops, detail="full")
    rows = full["detail"]["results"]
    assert [row["status"] for row in rows] == ["committed"] * 50
    assert all("candidates" in row and "findings" in row for row in rows)
    assert {"resolution_report", "findings", "mode", "warnings"} <= set(full["detail"])
    assert compact_beacon_batch_result(full["detail"]) == detail
    assert _size(full) > 20 * _size(compact)
    _receipt(capsys, "tags.remove 50 rows, one file", compact, full)


def test_rows_that_did_not_simply_commit_get_one_line_each(setup_batch, capsys):
    build, _ = setup_batch
    names = [f"fn_{i}" for i in range(6)]
    build(names)
    ops = ([{"symbol": "fn_0", "tags": ["bad tag"]}, {"symbol": "ghost", "tags": ["new"]},
            {"symbol": "fn_2", "tags": ["old"]}, {"symbol": "fn_3", "tags": ["old"]},
            {"symbol": "fn_4", "tags": ["new"]},
            {"symbol": "fn_5", "tags": ["new"], "comment": "Requested text", "comment_mode": "fill"}])
    ack = _tags("tags.ensure", ops)
    detail = ack["detail"]
    assert ack["changed"] is True and ack["success"] is False and detail["partial_success"] is True
    lines = detail["attention"]
    assert lines[0].startswith("#0 fn_0: error · item_invalid — ")
    assert lines[1].startswith("#1 ghost: ") and "committed" not in lines[1]
    # Already-present labels are plain noops, grouped into one line.
    assert lines[-1] == "noop (already_satisfied) ×2: fn_2, fn_3"
    # The kept comment is a warning row (labels still land); its text is in the ack's warnings.
    assert any(line.startswith("#5 fn_5: committed · existing comment kept") for line in lines)
    assert ack["warnings"] and ack["warnings"][0].startswith("fn_5: ")
    assert not any(line.startswith("#4 ") for line in lines)  # a plain commit has no line
    assert len(lines) == 4 and detail["full_detail"]
    # success=false: the shared dispatcher adds one line pointing at the verb's describe
    # (test_operation_failure_docs), never the document; the whole reply stays short.
    assert ack["help"] == "beacon(verb='describe', params={'of': 'tags.ensure', 'detail': 'full'})"
    assert "operation_doc" not in ack and _size(ack) < 2600, _size(ack)
    _failure_receipt(capsys, "beacon.tags.ensure, 6 rows, partial success",
                     ack, srv.build_beacon_registry().describe_full("tags.ensure"))


def test_aborted_batch_groups_not_run_rows(setup_batch):
    build, _ = setup_batch
    names = [f"fn_{i}" for i in range(30)]
    build(names)
    ops = [{"symbol": name, "tags": ["bad tag" if i == 3 else "new"]} for i, name in enumerate(names)]
    ack = _tags("tags.ensure", ops, atomic=True)
    detail = ack["detail"]
    assert ack["changed"] is False and detail["error"].startswith("atomic=true")
    assert detail["attention"][0].startswith("#3 fn_3: error · item_invalid")
    assert detail["attention"][1].startswith("not_run_due_to_batch_preflight_failure ×29: fn_0, fn_1, fn_2, fn_4")
    assert detail["attention"][1].endswith(", +9 more") and len(detail["attention"]) == 2


# ---------------------------------------------------------------------------
# beacon.check at folder scope
# ---------------------------------------------------------------------------

ROOT = "d1000000-0000-4000-8000-000000000001"


@pytest.fixture
def check_folder(tmp_path, monkeypatch):
    """A mapped folder shaped like the live companion check: many files with only
    info findings, plus optionally two mapped files missing from disk."""

    def build(files=60, missing=0):
        repo = tmp_path / f"repo_{files}_{missing}"
        repo.mkdir()
        nodes = [{"id": ROOT, "parent_id": None, "name": "🗺️ Source Map: repo", "note": f"Root: {repo}"}]
        text = fx.PROBLEM_FIXTURES["empty_comment"][1]
        for i in range(files + missing):
            name = f"module_{i:03d}.py"
            if i < files:
                (repo / name).write_text(text, encoding="utf-8", newline="")
            nodes.append({"id": f"d2{i:06d}-0000-4000-8000-000000000000", "parent_id": ROOT,
                          "name": f"🐍 {name}", "note": f"Path: {name}"})
        client = object.__new__(_NoNetworkClient)
        make_boundary_capable(client, nodes=nodes)
        monkeypatch.setattr(srv, "get_client", lambda: client)
        monkeypatch.setattr(srv, "_rate_limiter", None)
        return repo

    return build


def _check(params):
    return asyncio.run(srv.beacon(verb="check", params=params))


def test_clean_folder_check_is_a_few_lines(check_folder, capsys):
    check_folder(files=60)
    compact = _check({"node_handle": ROOT})
    assert compact["success"] is True and compact["rows"] == []
    assert compact["summary_line"] == "60 files · 0 errors · 0 warnings · 60 info"
    assert "by_file" not in compact["counts"] and "full_detail" not in compact
    assert _size(compact) < 1000, _size(compact)
    full = _check({"node_handle": ROOT, "detail": "full"})
    assert len(full["counts"]["by_file"]) == 60 and full["target"]["header"][0] == "Root"
    assert bi.compact_beacon_check_report(full) == compact
    assert _size(full) > 5 * _size(compact)
    _receipt(capsys, "check clean folder, 60 files", compact, full)


def test_folder_check_with_findings_lists_one_line_per_row(check_folder, capsys):
    repo = check_folder(files=60, missing=2)
    compact = _check({"node_handle": ROOT})
    assert compact["counts"]["by_severity"] == {"error": 0, "warning": 2, "info": 60}
    assert compact["eligible_total"] == 2 and compact["has_more"] is False
    assert [row.split(": ")[0:2] for row in compact["rows"]] == [
        ["module_060.py:0", "warning file_missing"], ["module_061.py:0", "warning file_missing"]]
    assert all(" · bf1:" in row and str(repo) in row for row in compact["rows"])
    assert compact["full_detail"] == bi.BEACON_DETAIL_FULL_HINT
    assert _size(compact) < 2000, _size(compact)

    full = _check({"node_handle": ROOT, "detail": "full"})
    assert [row["code"] for row in full["rows"]] == ["file_missing", "file_missing"]
    assert all({"observed", "members", "fix", "view", "authority"} <= set(row) for row in full["rows"])
    assert bi.compact_beacon_check_report(full) == compact
    _receipt(capsys, "check folder, 60 files + 2 missing", compact, full)
    # One row's whole evidence, as beacon.fix needs it.
    one = _check({"node_handle": ROOT, "detail": "full", "finding_ids": [full["rows"][1]["finding_id"]]})
    assert one["rows"] == [full["rows"][1]]


def test_mistyped_check_handle_fails_in_a_few_lines(check_folder, capsys):
    check_folder(files=1)
    bad = _check({"node_handle": "deadbeef"})
    assert bad["success"] is False and bad["error"]["code"] == "node_handle_unresolved"
    assert bad["help"] == "beacon(verb='describe', params={'of': 'check', 'detail': 'full'})"
    assert "operation_doc" not in bad and _size(bad) < 800, _size(bad)
    _failure_receipt(capsys, "beacon.check, mistyped node_handle", bad,
                     srv.build_beacon_registry().describe_full("check"))


def test_check_detail_is_validated_like_any_enum(check_folder):
    check_folder(files=1)
    bad = _check({"node_handle": ROOT, "detail": "verbose"})
    assert bad["success"] is False and bad["error"]["code"] == "invalid_enum_value"


# ---------------------------------------------------------------------------
# fix and sync_node projections, and the declared parameter on every verb
# ---------------------------------------------------------------------------


def _finding(severity, code="duplicate_id", line=3):
    return {"file": "a.py", "line": line, "code": code, "severity": severity, "message": "Two  blocks\nshare id x.",
            "finding_id": f"bf1:{code}{line}", "observed": {"canonical_file": "a.py"}, "fix": {"class": "choice"}}


def test_fix_compact_keeps_previews_and_failures_only():
    full = {"rows": [
        {"index": 0, "finding_id": "bf1:a", "resolution": "normalize", "status": "committed", "success": True,
         "changed": True, "findings": [_finding("error")], "unified_diff": "--- a\n+++ b\n"},
        {"index": 1, "finding_id": "bf1:b", "resolution": "rename_id", "status": "stale", "success": False,
         "error_kind": "stale", "error": "finding not present in the current file", "evidence": {"x": 1}},
        {"index": 2, "finding_id": "bf1:c", "resolution": "add_close", "file": "a.py", "status": "preview",
         "success": True, "would_change": True, "affected_ids": ["x"], "unified_diff": "@@ -1 +1 @@\n",
         "before_sha256": "0" * 64, "findings": [_finding("info", "empty_comment")]},
    ], "files_changed": ["a.py"], "success": False, "changed": True, "partial_success": True,
        "summary": {"committed": 1, "stale": 1, "preview": 1}, "summary_line": "3 items · 1 committed · 1 previews · 1 failed",
        "findings": [_finding("error"), _finding("info", "empty_comment", 9)], "dry_run": False, "atomic": False,
        "batch_aborted": False}
    compact = compact_beacon_fix_result(full)
    assert compact["attention"] == ["#1 rename_id bf1:b: stale · stale — finding not present in the current file"]
    assert compact["previews"] == [{"index": 2, "finding_id": "bf1:c", "resolution": "add_close", "file": "a.py",
                                    "would_change": True, "affected_ids": ["x"], "unified_diff": "@@ -1 +1 @@\n"}]
    assert compact["findings_summary"] == "1 error · 0 warnings · 1 info"
    assert compact["finding_lines"] == ["a.py:3: error duplicate_id: Two blocks share id x. · bf1:duplicate_id3"]
    assert "rows" not in compact and "findings" not in compact and compact["summary_line"] == full["summary_line"]


def test_sync_compact_keeps_the_outcome_and_briefs_the_findings():
    full = {"success": True, "operation": "updated_beacon", "source_path": "a.py", "beacon_id": "x",
            "candidates": [{"line": 1}] * 40, "diagnostics": ["d"], "field_errors": [],
            "findings": [_finding("info", "empty_comment")] * 30 + [_finding("warning", "no_slice_labels")],
            "findings_observation": {"file_sha256": "0" * 64}, "findings_basis": "current_disk_after_legacy_writer"}
    compact = compact_sync_result(full)
    assert compact == {"success": True, "operation": "updated_beacon", "source_path": "a.py", "beacon_id": "x",
                       "findings_basis": "current_disk_after_legacy_writer",
                       "findings_summary": "0 errors · 1 warning · 30 info",
                       "finding_lines": ["a.py:3: warning no_slice_labels: Two blocks share id x. · bf1:no_slice_labels3"],
                       "full_detail": compact["full_detail"]}


def test_every_growing_verb_declares_one_detail_flag():
    registry = srv.build_beacon_registry()
    for verb in ("check", "fix", "tags.ensure", "tags.remove", "sync_node"):
        prop = registry.describe_full(verb)["params_schema"]["properties"]["detail"]
        assert prop["enum"] == ["compact", "full"] and prop["default"] == "compact"
        assert "can be very large" in prop["description"]
        assert "DEFAULT (detail='compact')" in registry.describe_full(verb)["returns"]["description"]
    for verb in ("snippet", "resolve", "map.refresh"):
        assert "detail" not in registry.describe_full(verb)["params_schema"]["properties"]


def test_fix_and_sync_on_a_file_with_many_findings_stay_brief(env, capsys):
    """The full fix/sync replies carry the whole file's findings (on the real server.py:
    6.48 MB and 6.44 MB); the defaults count them."""
    source = _raw(*[_fix_block(f"fn_{i}") for i in range(300)])  # 300 empty comments
    env.a.write_bytes(source)  # mapped as pkg/a.py
    item = _fix_item(env.a, _fix_finding(env.a, code="empty_comment"))
    preview = asyncio.run(srv.beacon(verb="fix", params={"items": [item], "dry_run": True}))
    assert preview["detail"]["previews"][0]["unified_diff"].startswith("--- ")
    assert preview["detail"]["attention"] == [] and "rows" not in preview["detail"]

    compact = asyncio.run(srv.beacon(verb="fix", params={"items": [item]}))
    env.a.write_bytes(source)  # the same bytes again, for the full form of the same call
    full = asyncio.run(srv.beacon(verb="fix", params={"items": [item], "detail": "full"}))
    assert full["detail"]["rows"][0]["status"] == "committed" and len(full["detail"]["findings"]) > 50
    assert compact["detail"] == compact_beacon_fix_result(full["detail"])
    assert compact["detail"]["summary_line"] == "1 items · 1 committed · 0 previews · 0 failed"
    assert compact["detail"]["attention"] == [] and "rows" not in compact["detail"]
    assert _size(compact) < 1500, _size(compact)
    _receipt(capsys, "fix apply, one item, 300-block file", compact, full)

    writer = {"success": True, "operation": "updated_beacon", "source_path": str(env.a), "candidates": []}
    sync_full = {"success": True, "operation": "beacon.sync_node", "changed": True, "warnings": [],
                 "detail": project_sync_result(writer, client=None, node_id="x")}
    sync_compact = {**sync_full, "detail": compact_sync_result(sync_full["detail"])}
    assert len(sync_full["detail"]["findings"]) > 50 and "findings" not in sync_compact["detail"]
    assert _size(sync_compact) < 1500, _size(sync_compact)
    _receipt(capsys, "sync_node findings, 300-block file", sync_compact, sync_full)
