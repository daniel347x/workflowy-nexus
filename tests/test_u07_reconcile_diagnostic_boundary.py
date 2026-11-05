"""Source-only U07 boundary proof: real policy/generator, no daemon or API.

Coordinates establish provenance; they never become counter IDs. Anonymous
lookalikes, changed/moved sites and ambiguous templates are retained honestly.
"""
import ast
import asyncio
import copy
import hashlib
import inspect
import json
import os
from pathlib import Path
import subprocess

import pytest

from workflowy_mcp import diagnostic_policy as policy
from workflowy_mcp.client import carto_reconcile_cpu as cpu
from workflowy_mcp.client.workflowy_move_reconcile import reconcile_tree


@pytest.fixture
def diagnostics(monkeypatch, tmp_path):
    from workflowy_mcp import config
    from workflowy_mcp.client import api_client_etch as etch, workflowy_move_reconcile as driver
    def isolated_runtime(name):
        path = tmp_path / "retired-runtime" / name
        path.mkdir(parents=True, exist_ok=True)
        return path
    # Also contains git-frozen before-proofs: even the retired global fallback
    # may write only inside this fixture, never a deployment/runtime directory.
    monkeypatch.setattr(config, "get_runtime_subdir", isolated_runtime)
    monkeypatch.setattr(etch, "get_runtime_subdir", isolated_runtime)
    monkeypatch.setattr(driver, "get_runtime_subdir", isolated_runtime)
    emitted = []
    monkeypatch.setattr(policy, "_sink", emitted.append)
    monkeypatch.setattr(policy, "_counts", {})
    monkeypatch.setattr(policy, "_debug_enabled", False)
    return emitted


def _sites(source):
    """Independent AST census of every generator log call, including nested ones."""
    tree = ast.parse(source)
    pending = [(tree, "", 0)]
    found = {}
    while pending:
        node, owner, base = pending.pop()
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = f"{owner}.{node.name}" if owner else node.name
            base = node.lineno
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "log" and owner.startswith("_reconcile_steps")):
            expression = node.args[0]
            template = ("".join(part.value if isinstance(part, ast.Constant) else "\x00"
                                for part in expression.values)
                        if isinstance(expression, ast.JoinedStr) else expression.value)
            found[owner, node.lineno - base] = template
        pending.extend((child, owner, base) for child in ast.iter_child_nodes(node))
    return found


def _registry():
    assert hasattr(cpu, "_reconcile_diagnostic_templates"), "missing exact diagnostic adapter"
    witnesses, rows = cpu._reconcile_diagnostic_templates()
    return witnesses, tuple(row for row in rows if row[1].startswith("_reconcile_steps"))


def test_registry_is_complete_current_and_source_verified():
    source = Path(cpu.__file__).read_text(encoding="utf-8")
    witnesses, rows = _registry()
    assert len(rows) == len({row[0] for row in rows}) == 106
    assert {(row[1], row[2]): row[3] for row in rows} == _sites(source)
    generator = next(node for node in ast.parse(source).body
                     if isinstance(node, ast.FunctionDef) and node.name == "_reconcile_steps")
    frozen = hashlib.sha256(ast.get_source_segment(source, generator).encode()).hexdigest()
    assert witnesses["carto_reconcile_cpu.py", "_reconcile_steps"] == frozen
    # Only explicit source-authored real diagnostics are KEEP/severity-bearing.
    assert sum(row[4] == "keep" for row in rows) == 18
    assert sum(row[5] == "WARNING" for row in rows) == 9
    assert sum(row[5] == "ERROR" for row in rows) == 6


@pytest.mark.parametrize("adversary", [
    "[WARN]", "ABORTING:", "FAILED", "WARNING: duplicate UUID",
    "\n[SUMMARY]\n   ABORTING: planned_delete_count 1 exceeds max_delete_threshold 0 and force=False.",
])
def test_every_exact_template_and_real_severity_survives_adversarial_values(diagnostics, tmp_path, adversary):
    source = Path(cpu.__file__).read_text(encoding="utf-8")
    _, rows = _registry()
    sink = cpu.CartoDiagnosticSink(debug_path=tmp_path / "source.reconcile_debug.log", trace_buffer=[])
    for template_id, owner, relative, template, disposition, severity in rows:
        message = template.replace("\x00", adversary)
        origin = (cpu.__file__, owner, relative)
        assert cpu._classify_reconcile_diagnostic(message, origin, source) == (
            "client.reconcile", template_id, disposition, severity)
        assert sink.append_batch((("log", message, "stamp"),), origin=origin) is None
    assert [(record.template_id, record.severity) for record in diagnostics] == [
        (row[0], row[5]) for row in rows if row[4] == "keep"]
    assert sink.trace_buffer == []
    assert sink.finish_trace(True) is None
    assert list(tmp_path.iterdir()) == []
    counts = policy.output_snapshot()["totals"]
    assert counts == {"seen": 106, "emitted": 18, "debug_muted": 88, "cut": 0}


@pytest.mark.parametrize("damage", ["change", "move", "new", "bad_source", "wrong_site", "anonymous"])
def test_changed_moved_new_unknown_and_anonymous_lookalikes_keep(diagnostics, tmp_path, damage):
    source = Path(cpu.__file__).read_text(encoding="utf-8")
    _, rows = _registry()
    row = next(row for row in rows if row[0] == "source.bare")
    origin = (cpu.__file__, row[1], row[2])
    if damage == "change":
        source = source.replace('log("Detected bare source node list (no document metadata)")',
                                'log("new literal")')
    elif damage == "move":
        source = source.replace('    # Normalize input:', '\n    # Normalize input:')
    elif damage == "new":
        source = source.replace('    # Normalize input:', '    yield from log("new site")\n    # Normalize input:')
    elif damage == "bad_source":
        source = "not python ("
    elif damage == "wrong_site":
        origin = (cpu.__file__, row[1], row[2] + 1)
    else:
        origin = None
    assert cpu._classify_reconcile_diagnostic(row[3], origin, source)[1:] == (None, "keep", "INFO")
    # An anonymous exact success lookalike is never assigned a success ID.
    assert cpu.CartoDiagnosticSink().append_batch((("log", row[3], "t"),)) is None
    assert len(diagnostics) == 1 and diagnostics[0].template_id == "unattributed"


def test_ambiguous_exact_template_keeps(monkeypatch, diagnostics, tmp_path):
    witnesses, rows = _registry()
    row = rows[3]
    monkeypatch.setattr(cpu, "_reconcile_diagnostic_templates", lambda: (witnesses, rows + (row,)))
    source = Path(cpu.__file__).read_text(encoding="utf-8")
    assert cpu._classify_reconcile_diagnostic(row[3], (cpu.__file__, row[1], row[2]), source)[1] is None
    sink = cpu.CartoDiagnosticSink(debug_path=tmp_path / "source.reconcile_debug.log")
    assert sink.append_batch((("log", row[3], "t"),), origin=(cpu.__file__, row[1], row[2])) is None
    assert len(diagnostics) == 1 and diagnostics[0].template_id == "unattributed"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("buffered", [False, True])
def test_sink_gate_and_retention_preserve_debug_bytes_and_journal(diagnostics, tmp_path, debug, buffered):
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    log = tmp_path / "source.reconcile_debug.log"
    journal = tmp_path / "weave.json"
    journal.write_text('{"entries": [], "semantic": "kept"}')
    buffer = [] if buffered else None
    sink = cpu.CartoDiagnosticSink(debug_path=log, journal_path=journal, trace_buffer=buffer)
    assert sink.append_batch((("log", "unknown detail\n", "stamp"), ("journal", {"op": "create"}, None))) is None
    assert json.loads(journal.read_text()) == {"entries": [{"op": "create"}], "semantic": "kept"}
    if buffered:
        assert not log.exists()
        assert buffer == (["[stamp] unknown detail\n\n"] if debug else [])
    assert sink.finish_trace(True) is None
    assert log.exists() is debug
    if debug:
        assert log.read_bytes() == b"[stamp] unknown detail\n\n"
    assert len(diagnostics) == 1  # honest unknown KEEP at both levels


def _drive(source, sink, *, fault=None, export=True, target=None, parent="root", **options):
    """Execute the real frozen generator protocol with inert deterministic I/O."""
    steps = cpu._reconcile_steps(copy.deepcopy(source), parent, export_nodes=export,
                                 log_weave_entry=sink.journal_path is not None,
                                 skip_delete_bulk_export_wait=True, **options)
    response = error = None
    seen = {}
    observations = []
    while True:
        try:
            request = steps.throw(error) if error is not None else steps.send(response)
        except StopIteration as done:
            return done.value, observations
        response = error = None
        if request.kind == "diagnostic":
            observations.append(request.args)
            origin = cpu._reconcile_log_origin(steps) if hasattr(cpu, "_reconcile_log_origin") else None
            kwargs = {"origin": origin} if "origin" in inspect.signature(sink.append_batch).parameters else {}
            if "seen" in inspect.signature(sink.append_batch).parameters:
                kwargs["seen"] = seen
            failure = sink.append_batch((request.args,), **kwargs)
            if failure is not None and request.args[0] != "log":
                error = failure
        elif fault is not None and request.kind == fault:
            error = RuntimeError("fixture [WARN] ABORTING: FAILED WARNING: duplicate UUID")
        elif request.kind == "export":
            response = {"nodes": target if target is not None else [
                {"id": "root", "name": "root", "children_status": "complete"},
                {"id": "old", "parent_id": "root", "name": "old"}]}
        elif request.kind == "list":
            response = [{"id": "old", "parent_id": "root", "name": "old"}] if request.args[0] == "root" else []
        elif request.kind == "create":
            response = cpu.ReconcileCreateResult(tuple(f"new-{i}" for i in range(len(request.args[0].items))),
                                                tuple("bottom" for _ in request.args[0].items))
        elif request.kind in {"move", "update", "delete", "create_parent_done", "sleep"}:
            response = None
        elif request.kind == "cancel_check":
            response = False
        else:
            raise AssertionError(request)


def test_applied_delete_threshold_is_canonical_once_without_trace(diagnostics, tmp_path):
    result, observed = _drive({"nodes": [], "original_ids_seen": ["old"]},
                              cpu.CartoDiagnosticSink(debug_path=tmp_path / "source.reconcile_debug.log"),
                              max_delete_threshold=0)
    assert result is None  # existing applied API shape, not a new failure/refusal
    assert any("ABORTING:" in event[1] for event in observed if event[0] == "log")
    aborts = [record for record in diagnostics if "ABORTING:" in record.message]
    assert len(aborts) == 1
    assert (aborts[0].template_id, aborts[0].severity) == ("delete.threshold_abort", "WARNING")
    assert not list(tmp_path.iterdir())


def test_journal_and_cancel_probe_failures_reenter_generator_and_keep(diagnostics, tmp_path):
    sink = cpu.CartoDiagnosticSink(debug_path=tmp_path / "source.reconcile_debug.log",
                                   journal_path=tmp_path / "missing.json")
    _drive([], sink, fault="cancel_check", cancel_callback=True, max_delete_threshold=0)
    assert any(record.template_id == "cancel_probe_failed" for record in diagnostics)
    assert all(record.severity == "WARNING" for record in diagnostics if record.template_id == "cancel_probe_failed")
    # Force an actual journal write, whose returned failure is thrown into H.
    diagnostics.clear()
    _drive({"nodes": [], "original_ids_seen": ["old"]}, sink, max_delete_threshold=10)
    assert any(record.template_id == "journal_append_failed" for record in diagnostics)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("policy_name,expected", [("strict", "import.parent_mismatch"),
                                                  ("unknown", "import.unknown_policy")])
def test_applied_import_abort_keeps_reason_once(diagnostics, policy_name, expected):
    result, _ = _drive({"export_root_id": "other", "nodes": []}, cpu.CartoDiagnosticSink(),
                        import_policy=policy_name)
    assert result is None
    records = [record for record in diagnostics if record.template_id == expected]
    assert len(records) == 1 and records[0].severity == "WARNING"
    if policy_name == "strict":
        aborts = [record for record in diagnostics if record.template_id == "import.strict_abort"]
        assert len(aborts) == 1 and aborts[0].severity == "WARNING"


@pytest.mark.parametrize("debug", [False, True])
def test_reset_never_creates_or_truncates_with_debug_off(diagnostics, tmp_path, debug):
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    path = tmp_path / "source.reconcile_debug.log"
    cpu._reset_reconcile_debug(path)
    assert path.exists() is debug
    path.write_text("old evidence")
    cpu._reset_reconcile_debug(path)
    assert path.read_text() == ("" if debug else "old evidence")


@pytest.mark.parametrize("phase,source,target,fault,options", [
    ("create", [{"name": "[WARN] ABORTING: FAILED WARNING: duplicate UUID"}], None, "create", {}),
    ("move", [{"id": "old", "name": "old"}],
     [{"id": "old", "parent_id": "elsewhere", "name": "old"}], "move", {}),
    ("update", [{"id": "old", "name": "[WARN] ABORTING: FAILED WARNING: duplicate UUID"}], None, "update", {}),
    ("reorder", [{"id": "b", "name": "b"}, {"id": "a", "name": "a"}],
     [{"id": "a", "name": "a", "parent_id": "root", "priority": 0},
      {"id": "b", "name": "b", "parent_id": "root", "priority": 1}],
     "move", {"allow_pure_reorder": True}),
    ("delete", {"nodes": [], "original_ids_seen": ["old"]}, None, "delete", {}),
])
def test_real_phase_failures_keep_once_and_propagate(diagnostics, tmp_path, phase, source, target, fault, options):
    with pytest.raises(RuntimeError, match="fixture"):
        _drive(source, cpu.CartoDiagnosticSink(debug_path=tmp_path / "source.reconcile_debug.log"),
               target=target, fault=fault, **options)
    failures = [record for record in diagnostics if record.template_id == f"{phase}.failed"]
    assert len(failures) == 1 and failures[0].severity == "ERROR"
    assert not list(tmp_path.iterdir())


def test_real_missing_create_parent_is_an_error_not_payload_chatter(diagnostics):
    with pytest.raises(ValueError, match="desired_parent is None"):
        _drive([{"name": "[WARN] ABORTING: FAILED"}], cpu.CartoDiagnosticSink(), parent=None)
    records = [record for record in diagnostics if record.template_id == "create.parent_missing"]
    assert len(records) == 1 and records[0].severity == "ERROR"


def test_update_diff_render_failure_is_a_warning_even_with_a_debug_prefix(diagnostics):
    class ReprFails(str):
        def __repr__(self):
            raise ValueError("fixture repr failure [WARN] ABORTING: FAILED")
    _drive([{"id": "old", "name": ReprFails("new"), "note": "kept"}], cpu.CartoDiagnosticSink())
    records = [record for record in diagnostics if record.template_id == "update.diff_failed"]
    assert len(records) == 1 and records[0].severity == "WARNING"


def test_actual_duplicate_uuid_and_export_fallback_are_not_chatter(diagnostics):
    # Rebase returns the plan without DELETE and triggers the real source map.
    _drive([{"id": "old", "name": "x"}, {"id": "old", "name": "y"}],
           cpu.CartoDiagnosticSink(), dry_run=True, export=False)
    duplicate = [record for record in diagnostics if record.template_id == "source.duplicate_uuid"]
    fallback = [record for record in diagnostics if record.template_id == "snapshot.fallback"]
    assert len(duplicate) == 1 and duplicate[0].severity == "WARNING"
    # Snapshot and DELETE re-snapshot are two real fallback uses, not two copies.
    assert fallback and all(record.severity == "WARNING" for record in fallback)
    counts = policy.output_snapshot()["sources"]["client.reconcile"]["source.duplicate_uuid"]
    assert counts == {"seen": 2, "emitted": 1, "debug_muted": 0, "cut": 1}


@pytest.mark.parametrize("helper_route", [False, True])
def test_duplicate_collision_copy_ledger_is_per_run_and_not_a_uuid_or_error_cap(diagnostics, tmp_path, helper_route):
    from workflowy_mcp.client import api_client_etch as etch
    async def listing(parent):
        return []
    async def export(parent):
        return {"nodes": [{"id": "old", "parent_id": "root", "name": "old"}]}
    async def forbidden(*args, **kwargs):
        raise AssertionError("dry run must not mutate")
    async def run():
        async def one():
            # Three distinct source objects collide on one UUID. Both actual
            # collisions remain; only their second map-pass copies are cut.
            source = [{"id": "old", "name": str(i)} for i in range(3)]
            return await reconcile_tree(source, "root", listing, forbidden, forbidden, forbidden, forbidden,
                                        export_nodes=export, dry_run=True, skip_delete_bulk_export_wait=True,
                                        log_to_file_msg=etch._log_to_file_helper if helper_route else None)
        return await asyncio.gather(one(), one())
    results = asyncio.run(run())
    assert results[0] == results[1]
    records = [record for record in diagnostics if record.template_id == "source.duplicate_uuid"]
    assert len(records) == 4 and all(record.severity == "WARNING" for record in records)
    counts = policy.output_snapshot()["sources"]["client.reconcile"]["source.duplicate_uuid"]
    assert counts == {"seen": 8, "emitted": 4, "debug_muted": 0, "cut": 4}
    assert not list(tmp_path.iterdir())


def test_failed_canonical_submission_does_not_mark_a_collision_copy_delivered(diagnostics, monkeypatch):
    calls = []
    def submit(record):
        if record.template_id == "source.duplicate_uuid":
            calls.append(record)
            if len(calls) == 1:
                raise OSError("fixture canonical submission failure")
            diagnostics.append(record)
    monkeypatch.setattr(policy, "_sink", submit)
    _drive([{"id": "old", "name": "x"}, {"id": "old", "name": "y"}],
           cpu.CartoDiagnosticSink(), dry_run=True)
    assert len(calls) == 2
    assert len(diagnostics) == 1 and diagnostics[0].severity == "WARNING"


def test_aliased_source_occurrences_are_not_collapsed_within_a_map_pass(diagnostics, tmp_path):
    node = {"id": "old", "name": "same source object at three positions"}
    baseline = _baseline_source("carto_reconcile_cpu.py", "da667a61dbcb8f6a5ab3d5bb1886c1abde1a50a7383de9f8f5f7039e81c7b6b2")
    old_sink = _frozen_definition(baseline, "CartoDiagnosticSink", cpu.__dict__, cpu.__file__)
    before = tmp_path / "before.reconcile_debug.log"
    _drive([node, node, node], old_sink(debug_path=before), dry_run=True)
    assert diagnostics == []
    assert before.read_text().count("WARNING: duplicate UUID") == 4
    after = tmp_path / "after.reconcile_debug.log"
    _drive([node, node, node], cpu.CartoDiagnosticSink(debug_path=after), dry_run=True)
    records = [record for record in diagnostics if record.template_id == "source.duplicate_uuid"]
    assert len(records) == 2 and all(record.severity == "WARNING" for record in records)
    counts = policy.output_snapshot()["sources"]["client.reconcile"]["source.duplicate_uuid"]
    assert counts == {"seen": 4, "emitted": 2, "debug_muted": 0, "cut": 2}
    assert not after.exists()


def test_registry_legacy_producers_have_exact_frozen_source_witnesses():
    witnesses, rows = cpu._reconcile_diagnostic_templates()
    folder = Path(cpu.__file__).parent
    for (file, owner), expected in witnesses.items():
        source = (folder / file).read_text(encoding="utf-8")
        candidates = [ast.parse(source)]
        for part in owner.split("."):
            candidates = [node for parent in candidates for node in getattr(parent, "body", ())
                          if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                          and node.name == part]
        assert len(candidates) == 1
        assert hashlib.sha256(ast.get_source_segment(source, candidates[0]).encode()).hexdigest() == expected
        owned = [row for row in rows if row[1] == owner or row[1].startswith(owner + ".")]
        assert owned
        for template_id, producer, offset, template, disposition, severity in owned:
            if owner == "_reconcile_steps":
                continue  # exhaustive independent log census is above
            if offset is not None:
                line = candidates[0].lineno + offset
                assert any(isinstance(node, ast.Call) and node.lineno == line
                           and getattr(node.func, "id", None) == "_log_to_file_helper"
                           for node in ast.walk(candidates[0]))
            else:
                assert producer == owner + ".file_log"
            message = template.replace("\x00", "[WARN] ABORTING: FAILED WARNING: duplicate UUID\nF12 CREATE: x")
            origin = (str(folder / file), producer, offset)
            assert cpu._classify_reconcile_diagnostic(message, origin, source) == (
                "client.reconcile", template_id, disposition, severity)
            # A new/moved/changed producer never inherits a trusted identity.
            lines = source.splitlines(keepends=True)
            lines.insert(candidates[0].body[-1].lineno - 1,
                         " " * (candidates[0].col_offset + 4) + "pass\n")
            changed = "".join(lines)
            assert cpu._classify_reconcile_diagnostic(message, origin, changed)[1] is None


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("route", ["helper", "helper_unscoped", "helper_driver", "driver", "artifact", "no_path"])
def test_every_nonjob_route_uses_only_explicit_source_stems(diagnostics, tmp_path, debug, route):
    from workflowy_mcp.client import api_client_etch as etch, api_client_nexus as nexus
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    source = tmp_path / "custom-folder-with-no-magic-substring" / "source.json"
    source.parent.mkdir()
    source.write_text("{}")
    log = source.with_suffix(".reconcile_debug.log")
    if route in {"helper", "helper_unscoped"}:
        with etch.weave_log_scope(str(source) if route == "helper" else None):
            etch._log_to_file_helper("unknown diagnostic\n")
    elif route == "artifact":
        nexus._write_carto_file_artifact("log", {"path": str(log), "message": "F12 UPDATE: node"})
    else:
        async def listing(parent):
            return []
        async def mutation(*args, **kwargs):
            raise AssertionError("dry run must not mutate")
        with etch.weave_log_scope(str(source)):
            asyncio.run(reconcile_tree([], "root", listing, mutation, mutation, mutation, mutation,
                                       dry_run=True, skip_delete_bulk_export_wait=True,
                                       log_to_file_msg=etch._log_to_file_helper if route == "helper_driver" else None,
                                       debug_log_path=str(log) if route == "driver" else None))
    assert log.exists() is (debug and route not in {"no_path", "helper_unscoped"})
    assert not list(tmp_path.rglob("reconcile_debug.log"))
    assert not list(tmp_path.rglob("etch_debug.log"))
    if route in {"no_path", "helper_unscoped"}:
        assert not list(tmp_path.rglob("*.log"))


def test_authored_source_and_retention_failures_are_canonical_best_effort(diagnostics, tmp_path, monkeypatch):
    from workflowy_mcp.client import api_client_nexus as nexus
    folder = tmp_path / "custom"
    monkeypatch.setattr(nexus, "get_cartographer_file_refresh_dir", lambda: folder)
    result = nexus._write_carto_file_artifact("source", {
        "job_dir": None, "file_node_id": "12345678", "source_path": "a.py", "source_json": {"nodes": []},
        "trace_buffer": [],
    })
    assert Path(result["source_json_path"]).read_bytes() == b'{\n  "nodes": []\n}'
    assert Path(result["debug_path"]) == Path(result["source_json_path"]).with_suffix(".reconcile_debug.log")
    assert not Path(result["debug_path"]).exists()
    # JSON serialization failure is still reported once without inventing a path.
    failed = nexus._write_carto_file_artifact("source", {
        "job_dir": None, "file_node_id": "12345678", "source_path": "b.py", "source_json": {"bad": {1}},
    })
    assert failed == {"source_json_path": None, "debug_path": ""}
    assert len([record for record in diagnostics if record.template_id == "source_write_failed"]) == 1
    assert next(record for record in diagnostics if record.template_id == "source_write_failed").severity == "ERROR"
    # The path-typed sentinel survives the unedited J construction at DEBUG too.
    policy._set_debug_from_log_level("DEBUG")
    assert cpu.CartoDiagnosticSink(debug_path=Path(failed["debug_path"])).append_batch((("log", "kept", "t"),)) is None
    def denied(*args, **kwargs):
        raise PermissionError("fixture retention denial")
    monkeypatch.setattr(Path, "unlink", denied)
    nexus._write_carto_file_artifact("retention", {
        "debug_path": result["debug_path"], "trace_buffer": [], "keep": False,
        "source_json_path": result["source_json_path"], "journal_path": str(folder / "journal.json"),
    })
    for template in ("source_unlink_failed", "journal_unlink_failed"):
        assert len([record for record in diagnostics if record.template_id == template]) == 1
    assert not list(folder.glob("*.log"))


def test_fixed_daemon_rotation_registration_is_empty_but_explicit_utility_compatible(tmp_path):
    from workflowy_mcp import debug_log_rotation as rotation
    assert rotation.DAEMON_LOG_NAMES == frozenset()
    path = tmp_path / "logs" / "reconcile_debug.log"
    path.parent.mkdir()
    rotation.append_debug_line(path, "old", max_bytes=4)
    rotation.append_debug_line(path, "new", max_bytes=4)
    assert path.read_text() == "new\n"
    assert path.with_name(path.name + ".1").read_text() == "old\n"


def test_real_unbound_client_route_has_one_abort_line_and_no_file(diagnostics, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(policy, "_sink", None)
    _drive({"nodes": [], "original_ids_seen": ["old"]},
           cpu.CartoDiagnosticSink(debug_path=tmp_path / "source.reconcile_debug.log"), max_delete_threshold=0)
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.count("ABORTING:") == 1
    assert len(output.err.splitlines()) == 1
    assert "[CLIENT]" in output.err
    assert not list(tmp_path.iterdir())


def test_descriptive_volume_with_real_duplicate_warning_is_not_a_quota(diagnostics, tmp_path):
    target = [{"id": f"node-{i}", "parent_id": "root", "priority": i,
               "name": f"node {i}", "note": "old"} for i in range(100)]
    source = [{"id": f"node-{i}", "name": f"node {i}", "note": "new [WARN] ABORTING: FAILED"}
              for i in range(100)]
    source.append(copy.deepcopy(source[0]))
    sink = cpu.CartoDiagnosticSink(debug_path=tmp_path / "source.reconcile_debug.log", trace_buffer=[])
    result, observed = _drive(source, sink, target=target)
    assert result is None
    assert sink.finish_trace(True) is None
    assert [record.template_id for record in diagnostics] == ["source.duplicate_uuid"]
    snapshot = policy.output_snapshot()
    assert snapshot["unattributed"]["seen"] == 0
    assert snapshot["totals"]["debug_muted"] > 0
    assert not list(tmp_path.iterdir())
    evidence = {"fixture": "100 updates and one duplicate UUID", "native": False,
                "logical_counts": snapshot["totals"], "unattributed": snapshot["unattributed"],
                "canonical_records": len(diagnostics), "trace_files": 0,
                "raw_log_events": sum(event[0] == "log" for event in observed)}
    if os.environ.get("U07_EVIDENCE_DIR"):
        destination = Path(os.environ["U07_EVIDENCE_DIR"])
        destination.mkdir(parents=True, exist_ok=True)
        sha = hashlib.sha256(Path(cpu.__file__).read_bytes()).hexdigest()
        (destination / f"volume-{sha[:12]}.json").write_text(json.dumps(evidence, indent=2)+"\n")


def _baseline_source(name, expected):
    root = os.environ.get("U07_FROZEN_SOURCE_ROOT")
    if root:
        content = (Path(root) / name).read_bytes()
    else:
        try:
            content = subprocess.check_output(
                ["git", "show", f"1d69831a:src/workflowy_mcp/client/{name}"],
                cwd=Path(__file__).resolve().parents[1], stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.CalledProcessError):
            if os.environ.get("U07_REQUIRE_BASELINE") == "1":
                pytest.fail("required frozen U07 baseline unavailable")
            pytest.skip("frozen U07 baseline needs git or U07_FROZEN_SOURCE_ROOT")
    assert hashlib.sha256(content).hexdigest() == expected
    return content.decode("utf-8")


def _frozen_definition(source, name, namespace, filename):
    node = next(node for node in ast.parse(source).body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name)
    copied = dict(namespace)
    exec(compile(ast.Module(body=[node], type_ignores=[]), filename, "exec"), copied)
    return copied[name]


def test_semantic_journals_results_source_json_and_untouched_artifact_arms_equal_baseline(diagnostics, tmp_path, monkeypatch):
    """Preservation control, deliberately green before; never a silence detector."""
    import datetime
    from workflowy_mcp.client import api_client_nexus as nexus
    baseline_cpu = _baseline_source("carto_reconcile_cpu.py", "da667a61dbcb8f6a5ab3d5bb1886c1abde1a50a7383de9f8f5f7039e81c7b6b2")
    baseline_nexus = _baseline_source("api_client_nexus.py", "e65f3fb79cad2ddec9b438333e5df3f6d17369b37c022902d11c45ae02645919")
    current_cpu = Path(cpu.__file__).read_text(encoding="utf-8")
    old_generator = next(node for node in ast.parse(baseline_cpu).body
                         if isinstance(node, ast.FunctionDef) and node.name == "_reconcile_steps")
    new_generator = next(node for node in ast.parse(current_cpu).body
                         if isinstance(node, ast.FunctionDef) and node.name == "_reconcile_steps")
    assert ast.get_source_segment(baseline_cpu, old_generator) == ast.get_source_segment(current_cpu, new_generator)
    # The journal arm (including serialization order/indentation) is exact AST.
    def journal_arm(source):
        return next(node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.If)
                    and ast.unparse(node.test) == "kind == 'journal' and self.journal_path is not None")
    assert ast.dump(journal_arm(baseline_cpu)) == ast.dump(journal_arm(current_cpu))
    old_artifact = next(node for node in ast.parse(baseline_nexus).body
                        if isinstance(node, ast.FunctionDef) and node.name == "_write_carto_file_artifact")
    current_nexus = Path(nexus.__file__).read_text(encoding="utf-8")
    new_artifact = next(node for node in ast.parse(current_nexus).body
                        if isinstance(node, ast.FunctionDef) and node.name == "_write_carto_file_artifact")
    def semantic_arms(node):
        return [ast.dump(statement) for statement in node.body if isinstance(statement, ast.If)
                and isinstance(statement.test, ast.Compare)
                and isinstance(statement.test.left, ast.Name) and statement.test.left.id == "kind"
                and not (isinstance(statement.test.comparators[0], ast.Constant)
                         and statement.test.comparators[0].value in {"source", "log", "retention"})]
    assert semantic_arms(old_artifact) == semantic_arms(new_artifact)
    assert [ast.unparse(node) for node in ast.walk(old_artifact) if isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "unlink"] == [
                ast.unparse(node) for node in ast.walk(new_artifact) if isinstance(node, ast.Call)
                and getattr(node.func, "attr", None) == "unlink"]
    class Clock(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 5, 0, 0, 0, tzinfo=tz)
    monkeypatch.setattr(datetime, "datetime", Clock)
    monkeypatch.setattr(cpu, "datetime", Clock)
    frozen_steps = _frozen_definition(baseline_cpu, "_reconcile_steps", cpu.__dict__, cpu.__file__)
    current_steps = cpu._reconcile_steps
    journal = tmp_path / "weave.json"
    for source, options in [([], {"dry_run": True}),
                            ({"nodes": [], "original_ids_seen": ["old"]}, {}),
                            ([{"name": "new", "note": "unchanged note"}], {"dry_run": True})]:
        results = []
        for steps in (frozen_steps, current_steps):
            monkeypatch.setattr(cpu, "_reconcile_steps", steps)
            journal.write_text('{"entries": [], "semantic": "kept"}')
            result, observed = _drive(source, cpu.CartoDiagnosticSink(journal_path=journal), **options)
            results.append((json.dumps(result, ensure_ascii=False), journal.read_bytes(), observed))
        assert results[0] == results[1]
    monkeypatch.setattr(cpu, "_reconcile_steps", current_steps)
    folder = tmp_path / "source-artifacts"
    monkeypatch.setattr(nexus, "get_cartographer_file_refresh_dir", lambda: folder)
    old = _frozen_definition(baseline_nexus, "_write_carto_file_artifact", nexus.__dict__, nexus.__file__)
    for payload in ({"nodes": []}, {"nodes": [{"name": "Unicode ⚓", "note": "line1\nline2"}]},
                    {"metadata": {"ordered": [3, 1, 2]}, "nodes": []}):
        values = {"job_dir": None, "file_node_id": "abc12345", "source_path": "source.py",
                  "source_json": payload, "trace_buffer": []}
        before = old("source", values)
        expected = Path(before["source_json_path"]).read_bytes()
        holder = {}
        after = nexus._write_carto_file_artifact("source", {**values, "trace_buffer": [], "result_holder": holder})
        assert after["source_json_path"] == before["source_json_path"]
        assert holder == after
        assert Path(after["source_json_path"]).read_bytes() == expected
    assert not list(tmp_path.rglob("*.log"))


def test_explicit_driver_fallback_failure_propagation_matches_frozen_driver(diagnostics, tmp_path, monkeypatch):
    """Preserve the older explicit fallback's exception edge, not a new cap/gate."""
    from workflowy_mcp.client import workflowy_move_reconcile as driver
    source = _baseline_source("workflowy_move_reconcile.py", "c1a64795baaa0824eace460a8ee236bb716e7b07084a99fe845cf377149af66b")
    policy._set_debug_from_log_level("DEBUG")
    monkeypatch.setattr(driver, "_reset_reconcile_debug", lambda path: None)
    monkeypatch.setattr(cpu.CartoDiagnosticSink, "append_batch",
                        lambda self, events, **kwargs: OSError("fixture explicit fallback failure"))
    frozen = _frozen_definition(source, "reconcile_tree", driver.__dict__, driver.__file__)
    async def unused(*args, **kwargs):
        raise AssertionError("failure precedes data work")
    for function in (frozen, driver.reconcile_tree):
        with pytest.raises(OSError, match="fixture explicit fallback failure"):
            asyncio.run(function([], "root", unused, unused, unused, unused, unused,
                                 dry_run=True, skip_delete_bulk_export_wait=True,
                                 debug_log_path=str(tmp_path / "source.reconcile_debug.log")))
