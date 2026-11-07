"""Tests for the retired global log targets and the remaining explicit utility.

U07 removes every fixed daemon destination from this module: ``DAEMON_LOG_NAMES``
is empty and the client writers no longer select ``logs/reconcile_debug.log`` or
``logs/etch_debug.log`` implicitly (U02 separately retires the server import-time
caller).  Callers that explicitly pass one of those historical paths still get
the old 10 MiB/five-generation rename rotation; every other explicit path is a
plain append.  DEBUG traces use the existing diagnostic-policy switch and an
explicit source-stem path; with DEBUG off they are not written at all.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from workflowy_mcp import debug_log_rotation
from workflowy_mcp.debug_log_rotation import (
    append_debug_line,
    is_daemon_debug_log,
    reset_debug_log,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def _debug_logging():
    """Opt into the one existing DEBUG switch, restoring the real state after."""
    from workflowy_mcp import diagnostic_policy

    previous = diagnostic_policy.output_snapshot()["debug_enabled"]
    diagnostic_policy._set_debug_from_log_level("DEBUG")
    try:
        yield
    finally:
        diagnostic_policy._set_debug_from_log_level("DEBUG" if previous else "INFO")


def _daemon_dir(tmp_path: Path) -> Path:
    logs = tmp_path / "logs"
    logs.mkdir()
    return logs


# --------------------------------------------------------------------------
# which explicit paths retain compatibility rotation
# --------------------------------------------------------------------------

def test_historical_names_are_recognized_without_a_fixed_registration(tmp_path: Path) -> None:
    logs = _daemon_dir(tmp_path)
    # U07 retires the fixed daemon registration; recognition is compatibility only.
    assert debug_log_rotation.DAEMON_LOG_NAMES == frozenset()
    assert is_daemon_debug_log(logs / "reconcile_debug.log")
    assert is_daemon_debug_log(logs / "etch_debug.log")
    # Another name in the same directory is not a rotating log.
    assert not is_daemon_debug_log(logs / "nexus_debug.log")
    # A per-file sibling inside a source directory keeps its derived name.
    assert not is_daemon_debug_log(logs / "20261027-120000_file_refresh_abc.reconcile_debug.log")
    # Same name, but not the daemon-wide logs directory.
    assert not is_daemon_debug_log(tmp_path / "reconcile_debug.log")
    job_log = tmp_path / "cartographer_jobs" / "job-1" / "file_refresh" / "reconcile_debug.log"
    assert not is_daemon_debug_log(job_log)


# --------------------------------------------------------------------------
# the shared gate
# --------------------------------------------------------------------------

def test_shared_gate_keeps_five_generations_and_drops_the_oldest(tmp_path: Path) -> None:
    log = _daemon_dir(tmp_path) / "reconcile_debug.log"
    for index in range(24):
        append_debug_line(log, f"line-{index:02d}", max_bytes=24, generations=5)

    backups = sorted(p.name for p in log.parent.glob("reconcile_debug.log.*"))
    assert backups == [f"reconcile_debug.log.{n}" for n in range(1, 6)]
    assert not (log.parent / "reconcile_debug.log.6").exists()
    # The current file is the newest lines; generation 1 is the one before it.
    assert "line-23" in log.read_text(encoding="utf-8")
    assert "line-23" not in (log.parent / "reconcile_debug.log.1").read_text(encoding="utf-8")
    assert "line-00" not in (log.parent / "reconcile_debug.log.5").read_text(encoding="utf-8")


def test_newline_is_added_once(tmp_path: Path) -> None:
    log = _daemon_dir(tmp_path) / "etch_debug.log"
    append_debug_line(log, "with newline\n", max_bytes=1024, generations=5)
    append_debug_line(log, "without newline", max_bytes=1024, generations=5)
    assert log.read_text(encoding="utf-8") == "with newline\nwithout newline\n"


def test_reset_empties_current_and_keeps_generations(tmp_path: Path) -> None:
    log = _daemon_dir(tmp_path) / "reconcile_debug.log"
    for index in range(8):
        append_debug_line(log, f"line-{index}", max_bytes=8, generations=5)
    assert log.stat().st_size > 0
    assert (log.parent / "reconcile_debug.log.1").exists()

    reset_debug_log(log)

    assert log.exists()
    assert log.read_text(encoding="utf-8") == ""
    assert (log.parent / "reconcile_debug.log.1").exists()


def test_per_job_destination_never_rotates(tmp_path: Path, monkeypatch) -> None:
    log = tmp_path / "cartographer_jobs" / "job-1" / "file_refresh" / "reconcile_debug.log"
    log.parent.mkdir(parents=True)
    monkeypatch.setattr(debug_log_rotation, "ROTATION_MAX_BYTES", 16)
    for index in range(20):
        append_debug_line(log, f"job-{index}")

    assert list(log.parent.glob("reconcile_debug.log.*")) == []
    assert log.stat().st_size > 16
    assert log.read_text(encoding="utf-8").count("job-") == 20


# --------------------------------------------------------------------------
# every writer goes through the gate
# --------------------------------------------------------------------------

def test_etch_log_helper_retires_its_global_destination(tmp_path: Path, monkeypatch, capsys) -> None:
    from workflowy_mcp.client import api_client_etch

    logs = _daemon_dir(tmp_path)
    monkeypatch.setattr(api_client_etch, "get_runtime_subdir", lambda name: logs)
    monkeypatch.setattr(debug_log_rotation, "ROTATION_MAX_BYTES", 24)
    with _debug_logging():
        for index in range(16):
            api_client_etch._log_to_file_helper(f"etch-{index}", "etch")

    # U07: unknown legacy ETCH diagnostics KEEP once, never in a side file,
    # even when DEBUG detail is explicitly enabled.
    assert list(logs.iterdir()) == []
    assert capsys.readouterr().err.count("etch-") == 16


def test_file_refresh_destination_never_rotates(tmp_path: Path, monkeypatch) -> None:
    from workflowy_mcp.client import api_client_etch

    folder = tmp_path / "cartographer_file_refresh"
    folder.mkdir()
    target = folder / "20261027-120000_file_refresh_abc.reconcile_debug.log"
    json_file = folder / "20261027-120000_file_refresh_abc.json"
    json_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(debug_log_rotation, "ROTATION_MAX_BYTES", 16)
    token = api_client_etch._current_weave_context.set(str(json_file))
    try:
        # DEBUG off is the real default: no per-file trace is written at all.
        for index in range(12):
            api_client_etch._log_to_file_helper(f"file-{index}")
        assert not target.exists()
        assert not (folder / "reconcile_debug.log").exists()
        with _debug_logging():
            for index in range(12):
                api_client_etch._log_to_file_helper(f"file-{index}")
    finally:
        api_client_etch._current_weave_context.reset(token)

    assert target.exists()
    assert list(folder.glob("*.reconcile_debug.log.*")) == []
    assert not (folder / "reconcile_debug.log").exists()
    assert target.read_text(encoding="utf-8").count("file-") == 12


def test_diagnostic_sink_rotates_a_daemon_wide_path(tmp_path: Path, monkeypatch) -> None:
    from workflowy_mcp.client.carto_reconcile_cpu import CartoDiagnosticSink

    logs = _daemon_dir(tmp_path)
    log = logs / "reconcile_debug.log"
    monkeypatch.setattr(debug_log_rotation, "ROTATION_MAX_BYTES", 24)

    sink = CartoDiagnosticSink(debug_path=log)
    # DEBUG off is the real default: the sink decides but never opens a trace.
    assert sink.append_batch((("log", "evt-off", "2026-10-27 00:00:00.000"),)) is None
    assert not log.exists()
    with _debug_logging():
        for index in range(16):
            failure = sink.append_batch((("log", f"evt-{index}", "2026-10-27 00:00:00.000"),))
            assert failure is None

    assert (logs / "reconcile_debug.log.1").exists()
    assert log.read_text(encoding="utf-8").startswith("[2026-10-27 00:00:00.000] evt-")


def test_diagnostic_sink_leaves_a_job_path_alone(tmp_path: Path, monkeypatch) -> None:
    from workflowy_mcp.client.carto_reconcile_cpu import CartoDiagnosticSink

    log = tmp_path / "cartographer_jobs" / "job-1" / "file_refresh" / "reconcile_debug.log"
    log.parent.mkdir(parents=True)
    monkeypatch.setattr(debug_log_rotation, "ROTATION_MAX_BYTES", 16)

    sink = CartoDiagnosticSink(debug_path=log)
    assert sink.append_batch((("log", "evt-off", "2026-10-27 00:00:00.000"),)) is None
    assert not log.exists()
    with _debug_logging():
        for index in range(12):
            assert sink.append_batch((("log", f"evt-{index}", "2026-10-27 00:00:00.000"),)) is None

    assert list(log.parent.glob("reconcile_debug.log.*")) == []
    assert log.stat().st_size > 16


def test_reset_route_still_empties_the_current_file(tmp_path: Path) -> None:
    from workflowy_mcp.client.carto_reconcile_cpu import _reset_reconcile_debug

    log = _daemon_dir(tmp_path) / "reconcile_debug.log"
    log.write_text("stale\n", encoding="utf-8")

    # DEBUG off is the real default: the reset is a no-op, preserving evidence.
    _reset_reconcile_debug(log)
    assert log.read_text(encoding="utf-8") == "stale\n"

    with _debug_logging():
        _reset_reconcile_debug(log)

    assert log.exists()
    assert log.read_text(encoding="utf-8") == ""


def test_artifact_log_fallback_delegates_to_the_sink() -> None:
    """The per-file artifact log kind has no append of its own to bypass the gate."""
    source = (REPO_ROOT / "src" / "workflowy_mcp" / "client" / "api_client_nexus.py").read_text(
        encoding="utf-8"
    )
    start = source.index("def _write_carto_file_artifact")
    log_branch = source[start:].split('if kind == "log":', 1)[1].split('if kind == "folder-summary"', 1)[0]
    assert "CartoDiagnosticSink" in log_branch
    assert ".append_batch(" in log_branch
    assert "open(" not in log_branch


def test_writer_routes_preserve_their_original_unconditional_newline(tmp_path):
    """DEBUG gates retention, not the direct sink or helper line bytes."""
    from workflowy_mcp.client import api_client_etch as etch
    from workflowy_mcp.client.carto_reconcile_cpu import CartoDiagnosticSink
    source = tmp_path / "source.json"
    source.write_text("{}")
    target = tmp_path / "reconcile_debug.log"
    sibling = source.with_suffix(".reconcile_debug.log")
    with _debug_logging():
        assert CartoDiagnosticSink(debug_path=target).append_batch((("log", "line\n", "t"),)) is None
        assert target.read_text() == "[t] line\n\n"
        with etch.weave_log_scope(str(source)):
            etch._log_to_file_helper("again\n")
    # The explicit sink target keeps its bytes; the helper now writes its
    # source-stem sibling instead of the old shared reconcile_debug.log.
    assert target.read_text() == "[t] line\n\n"
    assert sibling.read_text().endswith("again\n\n")


def _import_time_nodes(source):
    """Inspect module-eager syntax, not deferred function bodies or a line window."""
    import ast
    pending = list(ast.parse(source).body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def test_server_import_retires_global_debug_writer_and_destination():
    """U02 keeps the canonical startup diagnostic, not a second global file owner."""
    import ast
    source = (REPO_ROOT / "src/workflowy_mcp/server.py").read_text(encoding="utf-8")
    nodes = list(_import_time_nodes(source))
    # Inspect every module-level branch, including a writer moved past line 40.
    # Explicit compatibility utilities inside functions remain outside this oracle.
    assert not [node.value for node in nodes
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
                and any(name in node.value for name in ("reconcile_debug.log", "etch_debug.log"))], \
        "retired import-time global debug destination"
    assert not [node for node in nodes if isinstance(node, ast.ImportFrom)
                and node.module and node.module.endswith("debug_log_rotation")
                and any(alias.name in {"append_debug_line", "reset_debug_log"} for alias in node.names)], \
        "retired import-time global debug writer import"
    assert not [node for node in nodes if isinstance(node, ast.Call)
                and (getattr(node.func, "id", None) or getattr(node.func, "attr", None))
                in {"append_debug_line", "reset_debug_log"}], \
        "retired import-time global debug writer call"
    expected = ast.parse(
        'print("DEBUG: Workflowy MCP Server loaded from " + __file__, file=sys.stderr)'
    ).body[0].value
    assert sum(isinstance(node, ast.Call) and ast.dump(node) == ast.dump(expected)
               for node in nodes) == 1, "canonical startup diagnostic must remain"
