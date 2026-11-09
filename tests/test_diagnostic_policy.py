"""P0's real inter-unit contract, with no daemon_output or server dependency."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import inspect
import logging
from pathlib import Path
import sys
from types import SimpleNamespace
import uuid

import pytest


POLICY_PATH = Path(__file__).resolve().parents[1] / "src/workflowy_mcp/diagnostic_policy.py"


@pytest.fixture
def policy():
    # A fresh real module, not a production reset API or a second implementation.
    name = f"workflowy_mcp._policy_test_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, POLICY_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        del sys.modules[name]


@pytest.mark.parametrize("debug", [False, True])
def test_keep_debug_cut_counts_and_resolved_existing_debug_choice(policy, debug):
    emitted = []
    policy.bind_event_sink(emitted.append)
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    for disposition in ("keep", "debug", "cut", "unknown"):
        policy.record_event("x %s", source_id="source", template_id=disposition,
                            disposition=disposition, args=("value",))
    assert [record.template_id for record in emitted] == (
        ["keep", "debug", "unknown"] if debug else ["keep", "unknown"])
    snapshot = policy.output_snapshot()
    assert snapshot["debug_enabled"] is debug
    assert snapshot["totals"] == {"seen": 4, "emitted": 3 if debug else 2,
                                   "debug_muted": 0 if debug else 1, "cut": 1}
    assert all(record.message == "x value" for record in emitted)
    for row in snapshot["sources"]["source"].values():
        assert row["seen"] == row["emitted"] + row["debug_muted"] + row["cut"]
    policy._set_debug_from_log_level(10)
    assert policy.output_snapshot()["debug_enabled"] is True
    policy._set_debug_from_log_level(20)
    assert policy.output_snapshot()["debug_enabled"] is False


@pytest.mark.parametrize("disposition", ["debug", "cut"])
@pytest.mark.parametrize("kind", ["WARNING", "WARN", "ERROR", "CRITICAL", "FATAL",
                                  30, 40, "EXCEPTION", "unknown", "exception",
                                  "exc_info", "semantic_failure"])
def test_failures_and_unknown_severity_bypass_every_silent_decision(policy, disposition, kind):
    emitted = []
    policy.bind_event_sink(emitted.append)
    kwargs = {"source_id": "failure", "disposition": disposition}
    message = "real diagnostic"
    if kind == "exception":
        message = ValueError("raised diagnostic")
    elif kind == "exc_info":
        message = policy.DiagnosticMessage(message, exception=True)
    elif kind == "semantic_failure":
        message = policy.DiagnosticMessage(message, semantic_failure=True)
    else:
        kwargs["severity"] = kind
    policy.record_event(message, **kwargs)
    assert len(emitted) == 1
    assert policy.output_snapshot()["totals"] == {
        "seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}


def test_stable_ids_unattributed_snapshot_copy_and_honest_observation(policy):
    emitted = []
    policy.bind_event_sink(emitted.append)
    for value in ("uuid-a", "uuid-b", "different text and arguments"):
        policy.record_event("id=%s", source_id="client.export", template_id="cached",
                            args=(value,))
    policy.record_event("missing template", source_id="client.export")
    snapshot = policy.output_snapshot()
    assert snapshot["sources"] == {"client.export": {
        "cached": {"seen": 3, "emitted": 3, "debug_muted": 0, "cut": 0},
        "unattributed": {"seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}}}
    assert snapshot["unattributed"]["seen"] == 1
    assert snapshot["pid"] > 0 and snapshot["policy_version"] == 1
    assert snapshot["sequence"] == 4 and snapshot["sample_sequence"] == 1
    assert snapshot["sampled_at"].endswith("+00:00")
    observation = snapshot["file_observation"]
    assert observation["status"] == "unavailable"
    assert all(value is None for key, value in observation.items() if key != "status")
    snapshot["sources"]["client.export"]["cached"]["seen"] = -1
    snapshot["totals"]["seen"] = -1
    snapshot["unattributed"]["seen"] = -1
    observation["bytes"] = 0
    next_snapshot = policy.output_snapshot()
    assert next_snapshot["sources"]["client.export"]["cached"]["seen"] == 3
    assert next_snapshot["totals"]["seen"] == 4
    assert next_snapshot["unattributed"]["seen"] == 1
    assert next_snapshot["file_observation"]["bytes"] is None
    assert next_snapshot["sample_sequence"] == 2 and next_snapshot["sequence"] == 4


def test_single_sink_and_same_owner_bound_method_rebind(policy):
    class Owner:
        def __init__(self):
            self.records = []

        def submit(self, record):
            self.records.append(record)

    owner = Owner()
    policy.bind_event_sink(owner.submit)
    policy.bind_event_sink(owner.submit)
    with pytest.raises(ValueError, match="already bound"):
        policy.bind_event_sink(Owner().submit)
    policy.record_event("once", source_id="bound")
    assert len(owner.records) == 1
    with pytest.raises(TypeError, match="callable"):
        policy.bind_event_sink(None)


def test_sink_runs_outside_counter_lock_and_does_not_hide_its_errors(policy):
    def submit(record):
        assert policy.output_snapshot()["totals"]["seen"] == 1
        raise OSError("fixture sink failure")
    policy.bind_event_sink(submit)
    with pytest.raises(OSError, match="fixture sink failure"):
        policy.record_event("kept", source_id="sink")
    assert policy.output_snapshot()["totals"]["emitted"] == 1


def test_builtin_bound_sink_rebind_is_idempotent_but_other_method_is_not(policy):
    emitted = []
    policy.bind_event_sink(emitted.append)
    policy.bind_event_sink(emitted.append)
    with pytest.raises(ValueError, match="already bound"):
        policy.bind_event_sink(emitted.extend)
    policy.record_event("once", source_id="builtin.owner")
    assert [record.message for record in emitted] == ["once"]


def test_stdlib_logrecord_mapping_args_are_formatted_once(policy):
    emitted = []
    policy.bind_event_sink(emitted.append)
    record = logging.LogRecord("fixture", logging.INFO, "fixture.py", 1,
                               "name=%(name)s", ({"name": "λ"},), None)
    assert isinstance(record.args, dict), "stdlib normalizes a one-mapping tuple"
    policy.record_event(record.msg, source_id="stdlib.origin", severity=record.levelno,
                        args=record.args)
    assert [event.message for event in emitted] == ["name=λ"]
    assert policy.output_snapshot()["totals"]["seen"] == 1


@pytest.mark.parametrize("component,file_name", [
    ("CLIENT", None), ("CLIENT_DEBUG", None), ("SERVER", "server.log"),
    ("BEACON", "server.log"), ("BROKER", "broker.log")])
def test_unbound_preserves_todays_component_route_without_facade(
        policy, monkeypatch, capsys, tmp_path, component, file_name):
    protocol = SimpleNamespace(ensure_log_dir=lambda: str(tmp_path),
                               server_log_file=lambda: str(tmp_path / "server.log"),
                               broker_log_file=lambda: str(tmp_path / "broker.log"))
    monkeypatch.setitem(sys.modules, "workflowy_mcp.broker_protocol", protocol)
    policy.record_event("legacy %s", source_id="unbound", args=("diagnostic",),
                        component=component)
    stderr = capsys.readouterr().err
    assert stderr.count("legacy diagnostic") == 1
    assert ("[glimpse-broker]" if component == "BROKER" else f"🗡️ [{component}]") in stderr
    files = list(tmp_path.iterdir())
    if file_name is None:
        assert files == []
    else:
        assert [path.name for path in files] == [file_name]
        assert files[0].read_text(encoding="utf-8").count("legacy diagnostic") == 1


def test_unbound_legacy_file_opt_out_or_failure_does_not_lose_stderr(policy, monkeypatch, capsys):
    def broken():
        raise OSError("unavailable storage")
    protocol = SimpleNamespace(ensure_log_dir=broken, server_log_file=broken,
                               broker_log_file=broken)
    monkeypatch.setitem(sys.modules, "workflowy_mcp.broker_protocol", protocol)
    policy.record_event("still visible", source_id="unbound")
    assert "still visible" in capsys.readouterr().err
    protocol.ensure_log_dir = lambda: None
    policy.record_event("legacy opt-out", source_id="unbound")
    assert "legacy opt-out" in capsys.readouterr().err


def test_formats_once_literal_percent_mapping_and_multiline(policy):
    emitted = []
    policy.bind_event_sink(emitted.append)
    class Once:
        calls = 0

        def __str__(self):
            self.calls += 1
            assert self.calls == 1
            return "λ"
    value = Once()
    policy.record_event("value=%s\nsecond", source_id="format", args=(value,))
    policy.record_event("100% literal %s", source_id="format")
    policy.record_event("%(name)s", source_id="format", args=({"name": "🗡️"},))
    assert [record.message for record in emitted] == [
        "value=λ\nsecond", "100% literal %s", "🗡️"]
    assert value.calls == 1


@pytest.mark.parametrize("disposition", ["cut", "debug"])
def test_malformed_format_is_a_diagnostic_even_for_a_cut(policy, disposition):
    emitted = []
    policy.bind_event_sink(emitted.append)
    policy.record_event("bad %d", source_id="format", disposition=disposition,
                        args=("not-an-int",))
    assert len(emitted) == 1 and emitted[0].format_error
    assert "bad %d [log format error: TypeError" in emitted[0].message
    assert policy.output_snapshot()["totals"]["emitted"] == 1


@pytest.mark.parametrize("outcome", ["successful", "no_rerun", "disappeared", "unresolved",
                                    "stale", "failed", "raised", "raised_after_resolution"])
@pytest.mark.parametrize("debug", [False, True])
def test_deferral_only_confirmed_success_changes_original_warning(policy, outcome, debug):
    emitted = []
    policy.bind_event_sink(emitted.append)
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    try:
        with policy.archive_notice_scope() as scope:
            policy.defer_archive_notice("cache miss %s", source_id="client.export",
                                        template_id="archive.notice", args=("node",))
            assert emitted == []
            if outcome in {"successful", "raised_after_resolution"}:
                scope.resolve(confirmed_successful_fallback=True)
            elif outcome != "no_rerun":
                scope.resolve(confirmed_successful_fallback=False)
            if outcome.startswith("raised"):
                raise RuntimeError("rerun failed")
    except RuntimeError:
        assert outcome.startswith("raised")
    silent = outcome == "successful" and not debug
    assert len(emitted) == (0 if silent else 1)
    if emitted:
        assert emitted[0].message == "cache miss node"
        assert emitted[0].severity == ("DEBUG" if outcome == "successful" else "WARNING")
    assert policy.output_snapshot()["totals"] == {
        "seen": 1, "emitted": 0 if silent else 1,
        "debug_muted": 1 if silent else 0, "cut": 0}


def test_unscoped_notice_emits_at_once_and_other_warnings_are_never_deferred(policy):
    emitted = []
    policy.bind_event_sink(emitted.append)
    policy.defer_archive_notice("unscoped", source_id="client.export")
    assert [record.message for record in emitted] == ["unscoped"]
    with policy.archive_notice_scope() as scope:
        policy.defer_archive_notice("D1", source_id="client.export")
        policy.record_event("different warning", source_id="other", severity="WARNING")
        assert [record.message for record in emitted] == ["unscoped", "different warning"]
        scope.resolve(confirmed_successful_fallback=True)
    assert [record.message for record in emitted] == ["unscoped", "different warning"]
    assert policy.output_snapshot()["totals"]["debug_muted"] == 1


def test_concurrent_nested_and_inherited_child_scopes_do_not_cross_resolve(policy):
    emitted = []
    policy.bind_event_sink(emitted.append)

    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def successful():
            with policy.archive_notice_scope() as scope:
                policy.defer_archive_notice("success", source_id="export.success")
                entered.set()
                await release.wait()
                scope.resolve(confirmed_successful_fallback=True)

        async def failed():
            await entered.wait()
            with policy.archive_notice_scope() as scope:
                policy.defer_archive_notice("failed", source_id="export.failed")
                scope.resolve(confirmed_successful_fallback=False)
            release.set()

        await asyncio.gather(successful(), failed())
        with policy.archive_notice_scope() as outer:
            policy.defer_archive_notice("outer", source_id="nested.outer")
            with policy.archive_notice_scope():
                policy.defer_archive_notice("inner", source_id="nested.inner")
            outer.resolve(confirmed_successful_fallback=True)

            async def inherited_child():
                policy.defer_archive_notice("child", source_id="inherited.child")

            await asyncio.gather(inherited_child())
            assert emitted[-1].message == "child"  # inherited but not owned: immediate

    asyncio.run(run())
    assert [record.message for record in emitted] == ["failed", "inner", "child"]
    assert policy.output_snapshot()["totals"] == {
        "seen": 5, "emitted": 3, "debug_muted": 2, "cut": 0}
    policy.defer_archive_notice("scope reset", source_id="outside")
    assert emitted[-1].message == "scope reset"


def test_thread_safe_decisions_and_bound_record_metadata(policy):
    emitted = []
    policy.bind_event_sink(emitted.append)

    def produce(index):
        policy.record_event("item %s", source_id="thread", template_id="item",
                            args=(index,), component="CLIENT", disposition="keep")

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(produce, range(1000)))
    snapshot = policy.output_snapshot()
    assert snapshot["totals"] == {"seen": 1000, "emitted": 1000, "debug_muted": 0, "cut": 0}
    assert len(emitted) == 1000
    assert {record.sequence for record in emitted} == set(range(1, 1001))
    record = emitted[0]
    assert record.source_id == "thread" and record.template_id == "item"
    assert record.component == "CLIENT" and record.severity == "INFO"
    assert record.disposition == "keep" and not record.exception and not record.semantic_failure
    with pytest.raises(AttributeError):
        record.message = "changed"


def test_import_has_no_server_cache_facade_sink_environment_or_io_side_effect(policy, monkeypatch):
    # Load from already-read text so module execution itself cannot hide I/O.
    source = POLICY_PATH.read_text(encoding="utf-8")
    before = set(sys.modules)
    module = type(sys)("isolated_policy_import")
    monkeypatch.setitem(sys.modules, module.__name__, module)

    def forbidden(*args, **kwargs):
        raise AssertionError("import performed I/O or read configuration")

    with monkeypatch.context() as patch:
        patch.setattr("builtins.open", forbidden)
        patch.setattr("builtins.print", forbidden)
        patch.setattr("os.getenv", forbidden)
        patch.setattr("pathlib.Path.open", forbidden)
        exec(compile(source, str(POLICY_PATH), "exec"), module.__dict__)
    assert module._sink is None and module.output_snapshot()["debug_enabled"] is False
    assert not ({"workflowy_mcp.server", "workflowy_mcp.daemon_output",
                 "workflowy_mcp.cache_index", "workflowy_mcp.broker_protocol"}
                & (set(sys.modules) - before))
    signature = inspect.signature(module.record_event)
    assert list(signature.parameters) == ["message", "source_id", "template_id", "severity",
                                          "disposition", "component", "args"]
    assert signature.parameters["source_id"].kind == inspect.Parameter.KEYWORD_ONLY
