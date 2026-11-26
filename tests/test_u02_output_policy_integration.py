"""Actual logger/policy owners; Linux fixtures are not native qualification."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from workflowy_mcp import daemon_output as output, diagnostic_policy as policy, server
from workflowy_mcp.client import api_client_core as core


@pytest.fixture
def events(monkeypatch):
    records = []
    for name, value in (("_sink", records.append), ("_counts", {}),
                        ("_debug_enabled", False), ("_sequence", 0),
                        ("_output_state", None), ("_http_traffic", {}), ("_tool_traffic", {})):
        monkeypatch.setattr(policy, name, value)
    return records


@pytest.mark.parametrize("module", [server, core])
@pytest.mark.parametrize("debug", [False, True])
def test_both_actual_loggers_wrappers_one_format_failure_metadata_and_real_debug(module, debug, events):
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    logger = module._ClientLogger()
    class Once:
        calls = 0
        def __str__(self):
            self.calls += 1
            assert self.calls == 1
            return "雪"
    once = Once()

    def authored():
        logger.info("value=%s", once, source_id="authored", template_id="once")
        logger.info("%(key)s", {"key": "mapped"})
        logger.debug("genuine-debug")
        logger.debug("broken=%d", "wrong")
        logger.info("semantic-failure", disposition="cut", semantic_failure=True)
        logger.info("exception-info", disposition="debug", exc_info=True)
        logger.warning("warning-kept", disposition="cut")
        logger.exception("exception-kept", disposition="cut")
        module.log_event("literal=100%")
        module._log("wrapper-source")

    authored()
    assert once.calls == 1
    assert len(events) == (10 if debug else 9)
    assert events[0].source_id == "authored" and events[0].template_id == "once"
    assert events[0].message == "value=雪"
    assert events[1].message == "mapped"
    assert sum("genuine-debug" in event.message for event in events) == int(debug)
    bad = next(event for event in events if "broken=%d" in event.message)
    assert bad.format_error and "log format error" in bad.message
    assert next(event for event in events if event.message == "semantic-failure").semantic_failure
    assert next(event for event in events if event.message == "exception-info").exception
    assert next(event for event in events if "EXCEPTION:" in event.message).exception
    assert events[-2].message == "literal=100%" and events[-1].message == "wrapper-source"
    assert all(event.source_id.endswith(".authored") for event in events[1:])
    assert all(event.template_id == "unattributed" for event in events[1:])
    snapshot = policy.output_snapshot()
    assert snapshot["totals"] == {"seen": 10, "emitted": 10 if debug else 9,
                                  "cut": 0, "debug_muted": 0 if debug else 1}


def test_unknown_components_and_shared_emit_keep_without_a_component_blacklist(events):
    output.emit_event("unknown routine-looking CLIENT_DEBUG", "CLIENT_DEBUG")
    output.emit_event("[CLIENT] [ap:ABCD] 200 OK", "SERVER")
    assert len(events) == 2
    assert all(event.disposition == "keep" for event in events)
    assert all(event.source_id.endswith("test_unknown_components_and_shared_emit_keep_without_a_component_blacklist")
               for event in events)


@pytest.mark.parametrize("method", ["warning", "error", "exception"])
@pytest.mark.parametrize("module", [server, core])
def test_typed_failure_methods_cannot_be_cut_by_forwarded_info_severity(module, method, events):
    getattr(module._ClientLogger(), method)("typed diagnostic", severity="INFO", disposition="cut", exc_info=False)
    assert len(events) == 1
    assert events[0].severity == "INFO" and events[0].semantic_failure
    assert "typed diagnostic" in events[0].message
    assert policy.output_snapshot()["totals"] == {"seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}


@pytest.mark.parametrize("severity", ["debug", 10])
def test_shared_emit_normalizes_debug_severity_without_a_new_level_knob(severity, events):
    output.emit_event("genuine debug", severity=severity)
    assert events == []
    assert policy.output_snapshot()["totals"] == {"seen": 1, "emitted": 0, "debug_muted": 1, "cut": 0}


def test_shared_emit_unknown_unhashable_severity_keeps_a_diagnostic(events):
    output.emit_event("unknown severity", severity={"future": "level"})
    assert len(events) == 1 and events[0].message == "unknown severity"


def test_actual_protected_refresh_complete_counter_bypasses_unchanged_debug_wrapper(monkeypatch, events):
    from workflowy_mcp.coherence import refresh_authority
    from workflowy_mcp import cache_index

    client = object.__new__(core.WorkFlowyClientCore)
    client._coherence_paths = lambda: object()
    client._refresh_settle_seconds = lambda value: value
    client._get_nodes_export_snapshot_dir = lambda: "inert-snapshot-dir"
    client._safe_account_scope_id = lambda: "inert-account"
    client._gc_nodes_export_snapshots = lambda: None
    client._publish_lineage_view = lambda *a, **kw: SimpleNamespace(epoch_id="e2", epoch_number=2, adopted_sequence=7)
    outcome = SimpleNamespace(nodes_export=object(), epoch_id="e2", epoch_number=2,
        adopted_sequence=7, snapshot_timestamp="2026-11-05", status="published", deduplicated=False,
        to_result_dict=lambda: {"node_count": 54657, "base_snapshot_path": "saved-base.json", "deduplicated": False})
    async def fetch(**kwargs):
        return outcome
    monkeypatch.setattr(refresh_authority, "run_full_refresh", fetch)
    monkeypatch.setattr(cache_index, "drop_lineage_seed", lambda value: None)
    monkeypatch.setattr(cache_index, "counters_suffix", lambda: " | complete-counter=123")
    result = asyncio.run(client.refresh_nodes_export_cache())
    # Same no-touch method and complete f-string run; no network/real refresh.
    assert result == outcome.to_result_dict()
    assert len(events) == 1
    assert events[0].source_id == "workflowy_mcp.client.api_client_core.WorkFlowyClientCore.refresh_nodes_export_cache"
    assert events[0].disposition == "keep" and events[0].template_id == "unattributed"
    assert events[0].message.startswith("Refreshed /nodes-export cache (system): adopted epoch 2 (adopted seq 7), 54657 nodes, base saved-base.json")
    assert events[0].message.endswith(" | complete-counter=123")
    core._ClientLogger().debug("separate-genuine-debug")
    assert len(events) == 1
    assert policy.output_snapshot()["totals"]["debug_muted"] == 1


@pytest.mark.parametrize("failed", [False, True])
def test_actual_protected_initialization_warm_start_and_failure_keep(monkeypatch, events, failed):
    from workflowy_mcp.models import APIConfiguration
    monkeypatch.setattr(core, "CartoWriteGovernor", lambda **kw: SimpleNamespace(paths=SimpleNamespace(account_scope_id="a" * 32)))
    def load(client):
        if failed:
            raise OSError("fixture warm-start failure")
        return True
    monkeypatch.setattr(core.WorkFlowyClientCore, "_load_nodes_export_cache_from_disk", load)
    client = core.WorkFlowyClientCore(APIConfiguration(api_key="fixture-only"))
    assert client is not None and len(events) == 1
    assert events[0].source_id == "workflowy_mcp.client.api_client_core.WorkFlowyClientCore.__init__"
    assert events[0].disposition == "keep"
    assert ("fixture warm-start failure" if failed else "Warm-started /nodes-export cache") in events[0].message


@pytest.mark.parametrize("cache_failure", [False, True])
def test_actual_create_cache_acknowledgement_cut_but_maintenance_failure_keep(monkeypatch, events, cache_failure):
    from test_ledger_four_fixes import _client, _json, _Governor
    from workflowy_mcp.models import NodeCreateRequest
    monkeypatch.setattr(core, "CartoWriteGovernor", lambda **kw: _Governor())
    monkeypatch.setattr(core.WorkFlowyClientCore, "_load_nodes_export_cache_from_disk", lambda self: False)
    posts, effects = [], []
    async def handler(request):
        posts.append((request.method, request.url.path))
        return _json(request, 200, {"item_id": "fixture-new"})
    client = _client(handler)
    client._cache_populated = lambda: True
    def insert(node, **kwargs):
        effects.append((node.id, kwargs["parent_id"]))
        if cache_failure:
            raise OSError("fixture maintenance failure")
    client._apply_create_to_nodes_export_cache = insert
    client._mark_nodes_export_dirty = lambda ids: effects.append(("dirty", ids))
    async def run():
        try:
            return await client.create_node(NodeCreateRequest(name="fixture", parent_id="parent"),
                                            _internal_call=True, fetch_created_node=False)
        finally:
            await client.close()
    node = asyncio.run(run())
    assert node.id == "fixture-new" and posts == [("POST", "/api/v1/nodes/")]
    assert effects[0] == ("fixture-new", "parent")
    if cache_failure:
        assert effects[1] == ("dirty", ["fixture-new"])
        assert sum("fixture maintenance failure" in event.message for event in events) == 1
    else:
        assert events == []
        assert policy.output_snapshot()["sources"]["client.create_node"]["create_node.cache_inserted"] == {
            "seen": 1, "emitted": 0, "debug_muted": 0, "cut": 1}


def test_unbound_legacy_specialized_client_and_standard_p0_routes_unchanged(monkeypatch, events, tmp_path, capsys):
    monkeypatch.setattr(policy, "_sink", None)
    monkeypatch.setitem(sys.modules, "workflowy_mcp.broker_protocol", SimpleNamespace(
        ensure_log_dir=lambda: str(tmp_path), server_log_file=lambda: str(tmp_path / "server.log"),
        broker_log_file=lambda: str(tmp_path / "broker.log")))
    core._ClientLogger("SPECIAL").info("client-stderr-only")
    core.log_event("client-direct-stderr-only", "SPECIAL")
    server._ClientLogger().info("server-legacy")
    assert "client-stderr-only" in capsys.readouterr().err
    assert (tmp_path / "server.log").read_text().count("server-legacy") == 1
    assert "client-stderr-only" not in (tmp_path / "server.log").read_text()


def _record(name, path, line, function, message, args=(), level=logging.INFO, **extra):
    record = logging.LogRecord(name, level, path, line, message, args, None, function)
    record.__dict__.update(extra)
    return record


@pytest.mark.parametrize("debug", [False, True])
def test_verified_http_status_and_mcp_sites_not_text_filters(debug, events):
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    handler = output.PolicyLogHandler()
    handler.origins = {"uvicorn.protocols.http.h11_impl": "/verified/h11.py",
                       "mcp.server.streamable_http_manager": "/verified/manager.py",
                       "mcp.server.streamable_http": "/verified/transport.py"}
    template = '%s - "%s %s HTTP/%s" %d'
    for status in (200, 302, 404, 500):
        handler.emit(_record("uvicorn.access", "/verified/h11.py", 477, "send", template,
                             ("peer", "POST", "/mcp", "1.1", status)))
    handler.emit(_record("uvicorn.access", "/verified/h11.py", 478, "send", template,
                         ("peer", "GET", "/moved", "1.1", 200)))
    handler.emit(_record("uvicorn.access", "/verified/h11.py", 477, "send", template, ("broken",)))
    for function, path, line, message in (
        ("_admit_session", "/verified/manager.py", 325, "Created new transport with session ID: arbitrary-id"),
        ("terminate", "/verified/transport.py", 855, "Terminating session: arbitrary-id"),
        ("_handle_stateful_request", "/verified/manager.py", 305, "Rejected request with unknown or expired session ID: arbitrary-id"),
        ("run_server", "/verified/manager.py", 366, "Session arbitrary-id idle timeout"),
        ("_admit_session", "/verified/manager.py", 326, "Created new transport with session ID: moved-site"),
    ):
        module = "mcp.server.streamable_http" if function == "terminate" else "mcp.server.streamable_http_manager"
        handler.emit(_record(module, path, line, function, message))
    handler.emit(_record("mcp.server.streamable_http_manager", "/verified/manager.py", 325,
                         "_admit_session", "semantic tool failure HTTP200", semantic_failure=True))
    assert len(events) == (12 if debug else 8)
    assert sum(event.template_id == "http.access.success" for event in events) == (2 if debug else 0)
    assert sum(event.template_id == "http.access.failure" for event in events) == 2
    assert any(event.format_error for event in events)
    assert all(any(text in event.message for event in events)
               for text in ("Rejected", "idle timeout", "moved-site", "semantic tool failure"))
    assert policy.output_snapshot()["http_traffic"] == {"POST": {"200": 1, "302": 1, "404": 1, "500": 1}, "unknown": {"unknown": 2}}
    assert policy.output_snapshot()["totals"]["debug_muted"] == (0 if debug else 4)


@pytest.mark.parametrize("debug", [False, True])
def test_actual_mcp_http_status_enums_keep_method_status_and_failure_decisions(debug, events):
    from http import HTTPStatus
    policy._set_debug_from_log_level("DEBUG" if debug else "INFO")
    handler = output.PolicyLogHandler()
    handler.origins = {"uvicorn.protocols.http.h11_impl": "/verified/h11.py"}
    template = '%s - "%s %s HTTP/%s" %d'
    for method, status in (("POST", HTTPStatus.ACCEPTED), ("POST", HTTPStatus.BAD_REQUEST), ("DELETE", HTTPStatus.OK)):
        handler.emit(_record("uvicorn.access", "/verified/h11.py", 477, "send", template,
                             ("peer", method, "/mcp", "1.1", status)))
    snapshot = policy.output_snapshot()
    assert snapshot["http_traffic"] == {"POST": {"202": 1, "400": 1}, "DELETE": {"200": 1}}
    assert snapshot["sources"]["http.access"]["http.access.success"] == {
        "seen": 2, "emitted": 2 if debug else 0, "debug_muted": 0 if debug else 2, "cut": 0}
    assert snapshot["sources"]["http.access"]["http.access.failure"] == {
        "seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}
    assert len(events) == (3 if debug else 1)
    assert sum('"POST /mcp HTTP/1.1" 400' in event.message for event in events) == 1


@pytest.mark.parametrize("status", [True, False, "202", 202.0, None])
def test_noninteger_or_boolean_http_status_stays_unknown_and_kept(status, events):
    handler = output.PolicyLogHandler()
    handler.origins = {"uvicorn.protocols.http.h11_impl": "/verified/h11.py"}
    handler.emit(_record("uvicorn.access", "/verified/h11.py", 477, "send", '%s - "%s %s HTTP/%s" %d',
                         ("peer", "POST", "/mcp", "1.1", status)))
    assert len(events) == 1
    snapshot = policy.output_snapshot()
    assert snapshot["http_traffic"] == {"unknown": {"unknown": 1}}
    assert snapshot["sources"]["http.access"]["http.access.unknown"] == {
        "seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}


def test_origin_verification_is_exact_bytes_unknown_keeps_and_traceback_formats_once(tmp_path, monkeypatch, events):
    path = tmp_path / "source.py"
    path.write_bytes(b"verified emitter source\n")
    monkeypatch.setitem(sys.modules, "fixture.emitter", SimpleNamespace(__file__=str(path)))
    monkeypatch.setattr(output, "_LIBRARY_ORIGINS", {"fixture.emitter": hashlib.sha256(path.read_bytes()).hexdigest()})
    assert output._verified_library_origins() == {"fixture.emitter": str(path)}
    path.write_bytes(b"moved/changed emitter\n")
    assert output._verified_library_origins() == {}
    handler = output.PolicyLogHandler()
    try:
        raise RuntimeError("trace with 100% literal")
    except RuntimeError:
        record = _record("unknown.library", "/unknown.py", 1, "caller", "original=%s", ("value",))
        record.exc_info = sys.exc_info()
        handler.emit(record)
    assert len(events) == 1 and events[0].exception and not events[0].format_error
    assert events[0].message.startswith("original=value\nTraceback")
    assert events[0].message.count("RuntimeError: trace with 100% literal") == 1


def test_uvicorn_keeps_both_routes_and_resolved_setup_drives_all_debug(tmp_path, monkeypatch, events):
    import httpx
    from workflowy_mcp.config import setup_logging
    fd = os.open(tmp_path / "canonical", os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    owner = output.OutputOwner(fd, path=str(tmp_path / "canonical"))
    monkeypatch.setattr(output, "_owner", owner)
    root = logging.getLogger()
    old_handlers, old_level = root.handlers[:], root.level
    try:
        setup_logging(SimpleNamespace(log_level="INFO"))
        logging.getLogger("fixture.library").debug("stdlib-muted")
        logging.getLogger("fixture.library").info("unknown third-party INFO kept")
        assert not any("stdlib-muted" in event.message for event in events)
        assert sum("unknown third-party INFO kept" in event.message for event in events) == 1
        transport = httpx.MockTransport(lambda request: httpx.Response(200))
        with httpx.Client(transport=transport) as client:
            assert client.get("https://workflowy.com/api/v1/nodes/").status_code == 200
        assert not any(event.component == "httpx" for event in events)
        setup_logging(SimpleNamespace(log_level="DEBUG"))
        logging.getLogger("fixture.library").debug("stdlib-visible")
        assert sum("stdlib-visible" in event.message for event in events) == 1
        with httpx.Client(transport=transport) as client:
            assert client.get("https://workflowy.com/api/v1/nodes/").status_code == 200
        assert sum(event.component == "httpx" for event in events) == 1
        config = output.uvicorn_log_config()
        assert config["disable_existing_loggers"] is False
        assert config["loggers"]["uvicorn.access"]["handlers"] == ["policy"]
        assert config["loggers"]["uvicorn"]["handlers"] == ["policy"]
        assert config["handlers"]["policy"]["()"] is output.PolicyLogHandler
    finally:
        root.handlers[:], root.level = old_handlers, old_level
        owner.finalize()
        os.close(fd)


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_httpx_success_policy_reaches_canonical_log_and_keeps_other_records(
        asynchronous, tmp_path, monkeypatch, events):
    import httpx

    path = tmp_path / "canonical"
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    owner = output.OutputOwner(fd, path=str(path))
    monkeypatch.setattr(output, "_owner", owner)
    monkeypatch.setattr(policy, "_sink", output._submit_policy_record)
    handler = output.PolicyLogHandler()
    logger = logging.getLogger("httpx")
    monkeypatch.setattr(logger, "handlers", [handler])
    monkeypatch.setattr(logger, "level", logging.DEBUG)
    monkeypatch.setattr(logger, "propagate", False)
    monkeypatch.setattr(logger, "disabled", False)

    def respond(request):
        status = request.url.path.rsplit("/", 1)[-1]
        if status == "transport-error":
            raise httpx.ConnectError("fixture transport failure", request=request)
        return httpx.Response(int(status))

    transport = httpx.MockTransport(respond)
    def requests(statuses):
        if asynchronous:
            async def run():
                async with httpx.AsyncClient(transport=transport) as client:
                    return [(await client.get(f"https://workflowy.com/api/v1/nodes/{status}")).status_code
                            for status in statuses]
            return asyncio.run(run())
        with httpx.Client(transport=transport) as client:
            return [client.get(f"https://workflowy.com/api/v1/nodes/{status}").status_code
                    for status in statuses]

    try:
        assert requests([200, 204, 299]) == [200, 204, 299]
        owner.drain()
        assert path.read_bytes() == b"", "httpx success reached the default daemon log"
        assert policy.output_snapshot()["sources"]["httpx.request"]["httpx.request.success"] == {
            "seen": 3, "emitted": 0, "debug_muted": 3, "cut": 0}

        statuses = [100, 199, 300, 302, 400, 404, 429, 500, 599]
        assert requests(statuses) == statuses
        try:
            requests(["transport-error"])
        except httpx.ConnectError:
            logger.exception("fixture transport diagnostic")
        else:
            pytest.fail("the transport error did not propagate")
        logger.info("fixture retry diagnostic")
        logger.warning("fixture warning diagnostic")
        handler.emit(_record("httpcore.connection", "/unknown/core.py", 1,
                             "connect", "fixture httpcore INFO diagnostic"))

        origin = handler.origins["httpx._client"]
        template = 'HTTP Request: %s %s "%s %d %s"'
        args = ("GET", httpx.URL("https://workflowy.com/api/v1/nodes/200"),
                "HTTP/1.1", 200, "OK")
        # Same text cannot classify an unknown, changed or moved emitter.
        unknown_records = [
            _record("httpx", "/unknown/client.py", 1025, "_send_single_request", template, args),
            _record("httpx2", origin, 1025, "_send_single_request", template, args),
            _record("httpx", origin, 1026, "_send_single_request", template, args),
            _record("httpx", origin, 1025, "unknown_emitter", template, args),
            _record("httpx", origin, 1025, "_send_single_request", "unknown " + template, args),
            _record("httpx", origin, 1025, "_send_single_request", template, args, semantic_failure=True),
            _record("httpx", origin, 1025, "_send_single_request", template, ("broken",)),
        ]
        for status in (True, False, "200", 200.0, None):
            unknown_records.append(_record("httpx", origin, 1025, "_send_single_request",
                                           template, (*args[:3], status, args[4])))
        for record in unknown_records:
            handler.emit(record)
        owner.drain()
        text = path.read_text()
        for status in statuses:
            assert text.count(f'HTTP Request: GET https://workflowy.com/api/v1/nodes/{status} '
                              f'"HTTP/1.1 {status} ') == 1
        assert text.count("fixture transport diagnostic") == 1
        assert text.count("ConnectError: fixture transport failure") == 1
        assert text.count("fixture retry diagnostic") == 1
        assert text.count("fixture warning diagnostic") == 1
        assert text.count("fixture httpcore INFO diagnostic") == 1
        assert len(text.splitlines()) >= len(statuses) + len(unknown_records) + 5
        assert policy.output_snapshot()["totals"]["emitted"] == len(statuses) + len(unknown_records) + 4
        assert "log format error" in text

        before = path.read_bytes()
        # Changed library bytes fail verification and keep even the old shape.
        handler.origins = {}
        handler.emit(_record("httpx", origin, 1025, "_send_single_request", template, args))
        owner.drain()
        assert path.read_bytes().startswith(before)
        assert path.read_bytes()[len(before):].count(b"HTTP Request:") == 1

        policy._set_debug_from_log_level("DEBUG")
        handler.origins = output._verified_library_origins()
        before = path.read_bytes()
        assert requests([200]) == [200]
        owner.drain()
        assert path.read_bytes()[len(before):].count(b"HTTP Request:") == 1
        counts = policy.output_snapshot()["sources"]["httpx.request"]["httpx.request.success"]
        assert counts == {"seen": 5, "emitted": 2, "debug_muted": 3, "cut": 0}
    finally:
        owner.finalize()
        os.close(fd)


def test_cartographer_path_normalization_is_quiet_until_debug_and_keeps_failures(
        tmp_path, monkeypatch, events):
    from workflowy_mcp.client import api_client_nexus as nexus

    original = f' "{tmp_path}" '
    assert nexus.normalize_cartographer_path(original) == str(tmp_path)
    assert events == [], "successful path normalization reached the default daemon log"
    source = "workflowy_mcp.client.api_client_nexus.normalize_cartographer_path"
    assert policy.output_snapshot()["sources"][source]["cartographer.path.normalized"] == {
        "seen": 1, "emitted": 0, "debug_muted": 1, "cut": 0}
    assert nexus.normalize_cartographer_path(None) is None
    absent = str(tmp_path / "absent")
    assert nexus.normalize_cartographer_path(absent) == absent
    assert events == []

    policy._set_debug_from_log_level("DEBUG")
    assert nexus.normalize_cartographer_path(original) == str(tmp_path)
    assert len(events) == 1
    assert events[0].message == f"Cartographer path normalized: {original} → {tmp_path}"
    assert events[0].severity == "DEBUG"
    assert policy.output_snapshot()["sources"][source]["cartographer.path.normalized"] == {
        "seen": 2, "emitted": 1, "debug_muted": 1, "cut": 0}

    policy._set_debug_from_log_level("INFO")
    events.clear()
    def fail(value):
        raise OSError("fixture normalization failure")
    monkeypatch.setattr(nexus, "_cleanse_cartographer_path_value", fail)
    assert nexus.normalize_cartographer_path(original) == original
    assert len(events) == 1
    assert events[0].message == (
        f"normalize_cartographer_path failed for {original}: fixture normalization failure")
    assert events[0].disposition == "keep"
