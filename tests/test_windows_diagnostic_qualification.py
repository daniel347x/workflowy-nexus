"""Portable oracle controls and one explicitly selected contained native matrix."""
import copy
import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from windows_diagnostic_qualification import (COUNTS, LIBRARY_KINDS, LOGGER_KINDS,
    ASGI_KINDS, ERROR_HOOK_KINDS, REQUIRED_ORIGINS, _emit_logger_case, _managed_body, byte_facts, verify)


def synthetic_matrix(root):
    """Independent model data: never native execution or source-policy acceptance."""
    raw = bytearray()
    rows = []
    names = [(label + "." + kind + "." + mode, kind, mode)
             for mode in ("info", "debug") for label in ("server", "client") for kind in LOGGER_KINDS]
    names += [("library." + kind, kind, "info") for kind in LIBRARY_KINDS]
    for name, kind, mode in names:
        decision = "cut" if kind == "cut" else "debug_muted" if kind == "debug" and mode == "info" else "emitted"
        body = name + ("\nTraceback (most recent call last):\n  frame\nRuntimeError: complete tail" if kind == "exception" else " body\nsecond line")
        data = ("[2026-11-07 00:00:00] 🗡️ [MODEL] " + body + "\n").encode() if decision == "emitted" else b""
        before = {"sources": {}}
        after = {"sources": {"model.source": {name: {key: int(key in {"seen", decision}) for key in COUNTS}}}}
        rows.append({"name": name, "token": name, "component": "MODEL", "body": body,
            "source": "model.source", "template": name, "decision": decision, "render": "managed timestamp",
            "format_calls": 1 if kind == "positional" else None,
            "start": len(raw), "end": len(raw) + len(data), "before": before, "after": after})
        raw.extend(data)
    http_rows = []
    cases = [("status-200", "GET", 200), ("status-302", "GET", 302), ("status-404", "GET", 404),
        ("status-500", "GET", 500), ("unknown-session", "GET", 404), ("initialize", "POST", 200),
        ("initialized", "POST", 202), ("semantic-error-200", "POST", 200), ("unknown-tool-200", "POST", 200),
        ("malformed-json", "POST", 400), ("unsupported-method", "PUT", 405), ("terminate", "DELETE", 200),
        ("expired-session", "GET", 404)]
    for name, method, status in cases:
        before = {"sources": {}, "http_traffic": {}}
        decision = "debug_muted" if status < 400 else "emitted"
        after = {"sources": {"http.access": {"http.access.success" if status < 400 else "http.access.failure":
            {key: int(key in {"seen", decision}) for key in COUNTS}}}, "http_traffic": {method: {str(status): 1}}}
        data = b"" if status < 400 else f'[uvicorn.access] peer - "{method} /mcp HTTP/1.1" {status}\n'.encode()
        if name in {"unknown-session", "expired-session"}:
            data += b"Rejected request with unknown or expired session ID: model-session\n"
        if name in {"initialize", "terminate"}:
            template = "mcp.session.created" if name == "initialize" else "mcp.session.terminated"
            after["sources"]["mcp.session"] = {template: {"seen": 1, "emitted": 0, "debug_muted": 1, "cut": 0}}
        response = b"data: " + json.dumps({"id": 19002, "result": {"isError": True,
            "structuredContent": {"success": False, "error": {"code": "unknown_operation"}}}}).encode() + b"\r\n\r\n"
        http_rows.append({"name": name, "method": method, "path": "/mcp", "request_headers": {"Mcp-Session-Id": "model-session"},
            "expected_status": status, "response": {"status": status, "body": byte_facts(response)},
            "start": len(raw), "end": len(raw) + len(data), "before": before, "after": after})
        raw.extend(data)
    no_console = {"get_console_process_list_count": 0, "get_console_process_list_error": 6,
                  "fresh_conout_opened": False, "fresh_conout_error": 6, "no_console": True}
    evidence = {"pid": 19, "rows": rows, "http_rows": http_rows, "placement": {"console_oracles": no_console},
        "libraries": {name: {"path": "C:\\model\\" + name, "sha256": digest} for name, digest in REQUIRED_ORIGINS.items()},
        "library_origins": {name: "C:\\model\\" + name for name in REQUIRED_ORIGINS},
        "final": {"file_observation": {"status": "unavailable"}}, "scope": "portable model, not native evidence"}
    (root / "diagnostic-matrix-19.json").write_text(json.dumps(evidence))
    return evidence, bytes(raw)


def test_diagnostic_matrix_oracle_accepts_only_its_declared_model(tmp_path):
    _, data = synthetic_matrix(tmp_path)
    result = verify(tmp_path, {"pid": 19}, data)
    assert len(result["logger_rows"]) == 57 and len(result["http_rows"]) == 13
    assert sum(not row["actual_whole"]["bytes"] for row in result["logger_rows"]) == 6


@pytest.mark.parametrize("fault", ["traceback-tail", "physical-lf", "duplicate-body", "silent-leak", "counter",
    "formatted-twice", "wrong-component", "missing-row", "duplicate-row", "wrong-library", "unverified-origin",
    "http-status", "http-counter", "http-decision", "missing-failure-access", "lost-rejection",
    "semantic-success-envelope", "lost-session-decision", "console-list", "fresh-console", "late-duplicate", "late-silent-leak"])
def test_diagnostic_matrix_oracle_rejects_independent_corruptions(tmp_path, fault):
    evidence, data = synthetic_matrix(tmp_path)
    row = next(row for row in evidence["rows"] if row["name"] == "server.exception.info")
    if fault in {"late-duplicate", "late-silent-leak"}:
        selected = row if fault == "late-duplicate" else next(row for row in evidence["rows"] if row["decision"] == "cut")
        data += (selected["body"] + "\n").encode() if fault == "late-duplicate" else selected["token"].encode()
    elif fault in {"traceback-tail", "physical-lf", "duplicate-body", "silent-leak", "wrong-component"}:
        if fault == "silent-leak":
            row = next(row for row in evidence["rows"] if row["decision"] == "cut")
            evidence["rows"][evidence["rows"].index(row)] = {**row, "start": 0, "end": 1}
        else:
            old = data[row["start"]:row["end"]]
            changed = old.replace(b"complete tail", b"truncated xxx") if fault == "traceback-tail" else old.replace(b"\n", b"\r") if fault == "physical-lf" else old + old if fault == "duplicate-body" else old.replace(b"[MODEL]", b"[OTHER]")
            # No offset reconstruction hides the corruption. The selected
            # window still belongs to the original emitted record.
            data = data[:row["start"]] + changed + data[row["end"]:]
    elif fault == "counter":
        row["after"]["sources"][row["source"]][row["template"]]["emitted"] = 0
    elif fault == "formatted-twice":
        next(row for row in evidence["rows"] if row.get("format_calls") is not None)["format_calls"] = 2
    elif fault == "missing-row":
        evidence["rows"].pop()
    elif fault == "duplicate-row":
        evidence["rows"][-1] = copy.deepcopy(evidence["rows"][0])
    elif fault == "wrong-library":
        next(iter(evidence["libraries"].values()))["sha256"] = "0" * 64
    elif fault == "unverified-origin":
        evidence["library_origins"].pop(next(iter(REQUIRED_ORIGINS)))
    elif fault in {"console-list", "fresh-console"}:
        evidence["placement"]["console_oracles"]["get_console_process_list_count" if fault == "console-list" else "fresh_conout_opened"] = 1
    else:
        row = next(row for row in evidence["http_rows"] if row["name"] == {
            "http-status": "status-500", "http-counter": "status-500", "http-decision": "status-200",
            "missing-failure-access": "status-500", "lost-rejection": "unknown-session",
            "semantic-success-envelope": "semantic-error-200", "lost-session-decision": "terminate"}[fault])
        if fault == "http-status": row["response"]["status"] = 200
        elif fault == "http-counter": row["after"]["http_traffic"][row["method"]][str(row["expected_status"])] = 0
        elif fault == "http-decision": row["after"]["sources"]["http.access"]["http.access.success"]["debug_muted"] = 0
        elif fault == "lost-session-decision": row["after"]["sources"]["mcp.session"]["mcp.session.terminated"]["seen"] = 0
        elif fault == "semantic-success-envelope": row["response"]["body"]["hex"] = bytes.fromhex(row["response"]["body"]["hex"]).replace(b'"success": false', b'"success": true').hex()
        else:
            old = data[row["start"]:row["end"]]
            changed = old.replace(b"uvicorn.access", b"missing.access") if fault == "missing-failure-access" else old.replace(b"Rejected", b"Xxxxxxxx")
            data = data[:row["start"]] + changed + data[row["end"]:]
    (tmp_path / "diagnostic-matrix-19.json").write_text(json.dumps(evidence))
    with pytest.raises(AssertionError):
        verify(tmp_path, {"pid": 19}, data)


def test_diagnostic_body_parser_keeps_exact_multiline_and_component():
    prefix = "[2026-11-07 12:34:56] 🗡️ [uvicorn.error] ".encode()
    assert _managed_body(prefix + b"first\nsecond\n", "uvicorn.error") == b"first\nsecond\n"
    with pytest.raises(AssertionError):
        _managed_body(prefix + b"first\n", "uvicorn.access")


@pytest.mark.parametrize("label", ["server", "client"])
@pytest.mark.parametrize("debug", [False, True])
def test_diagnostic_authored_bodies_match_both_real_logger_copies(monkeypatch, label, debug):
    from workflowy_mcp import diagnostic_policy as policy, server
    from workflowy_mcp.client import api_client_core
    records = []
    for name, value in (("_sink", records.append), ("_counts", {}), ("_sequence", 0), ("_debug_enabled", debug)):
        monkeypatch.setattr(policy, name, value)
    module = server if label == "server" else api_client_core
    for kind in LOGGER_KINDS:
        before = len(records)
        expected = _emit_logger_case(module, label, kind, debug)
        assert len(records) - before == int(expected["decision"] == "emitted")
        if expected["decision"] == "emitted":
            assert records[-1].message == expected["body"]
            assert records[-1].source_id == expected["source"] and records[-1].template_id == expected["template"]
        if expected["format_calls"] is not None:
            assert expected["format_calls"] == 1


def synthetic_hooks(root):
    rows, raw = [], bytearray()
    for kind in ERROR_HOOK_KINDS:
        token = "U02-MODEL-HOOK-" + kind
        body = ("Complete hook heading\nTraceback (most recent call last):\n  actual frame\nRuntimeError: " + token + "\n").encode()
        rows.append({"name": "hooks." + kind, "token": token, "body": body.hex(),
            "render": "raw exact", "source": None, "template": None, "decision": "emitted",
            "start": len(raw), "end": len(raw) + len(body), "default_hooks_unchanged": True,
            "worker_alive": True, "worker_ident_before": 19, "worker_ident_after": 19})
        raw.extend(body)
    oracle = {"get_console_process_list_count": 0, "get_console_process_list_error": 6,
              "fresh_conout_opened": False, "fresh_conout_error": 6, "no_console": True}
    evidence = {"selection": "error-hooks", "pid": 19, "rows": rows, "http_rows": [],
        "libraries": {}, "library_origins": {}, "placement": {"console_oracles": oracle},
        "final": {"file_observation": {"status": "unavailable"}}, "scope": "portable model only"}
    (root / "diagnostic-matrix-19.json").write_text(json.dumps(evidence))
    return evidence, bytes(raw)


@pytest.mark.parametrize("fault", [None, "traceback-tail", "physical-lf", "duplicate-hook", "changed-hook", "new-worker", "dead-worker"])
def test_error_hook_oracle_requires_complete_raw_tracebacks_and_same_worker(tmp_path, fault):
    evidence, raw = synthetic_hooks(tmp_path)
    if fault:
        row = evidence["rows"][0]
        if fault == "traceback-tail": raw = raw.replace(b"RuntimeError:", b"MissingError:", 1)
        elif fault == "physical-lf": raw = raw.replace(b"\n", b"\r", 1)
        elif fault == "duplicate-hook": raw += bytes.fromhex(row["body"])
        elif fault == "changed-hook": row["default_hooks_unchanged"] = False
        elif fault == "new-worker": row["worker_ident_after"] += 1
        else: row["worker_alive"] = False
        (tmp_path / "diagnostic-matrix-19.json").write_text(json.dumps(evidence))
        with pytest.raises(AssertionError):
            verify(tmp_path, {"pid": 19}, raw)
    else:
        assert len(verify(tmp_path, {"pid": 19}, raw)["logger_rows"]) == 3


@pytest.mark.skipif(os.name == "nt", reason="Native child execution belongs only to the contained shared rig")
def test_error_hook_reference_bodies_match_real_linux_hooks_without_replacing_them(tmp_path):
    from test_daemon_output_capture import run_child
    code = f'''
import asyncio,json,sys
from pathlib import Path
sys.path.insert(0,{str(Path(__file__).parent)!r})
from workflowy_mcp.daemon_output import install_daemon_output
from windows_diagnostic_qualification import ERROR_HOOK_KINDS,_emit_error_hook,_span
owner=install_daemon_output()
async def run():
    rows=[]
    for kind in ERROR_HOOK_KINDS:
        rows.append(await _span(owner,lambda:_emit_error_hook(kind)))
    Path({str(tmp_path / 'linux-hooks.json')!r}).write_text(json.dumps(rows))
asyncio.run(run())
owner.finalize()
'''
    result = run_child(tmp_path, code)
    assert result.returncode == 0, result.stderr
    data = result.log_path.read_bytes()
    rows = json.loads((tmp_path / "linux-hooks.json").read_text())
    assert len(rows) == 3
    for row in rows:
        expected = bytes.fromhex(row["body"])
        assert data[row["start"]:row["end"]] == expected, row["name"]
        assert data.count(expected) == 1
        assert row["default_hooks_unchanged"] and row["worker_alive"]


def synthetic_asgi(root):
    """Independent authored model, not actual ASGI execution or native proof."""
    data = bytearray()
    rows, validation = [], []
    cases = [(name, 200 if name == "after-start" else 500) for name in ASGI_KINDS]
    cases += [("bad-bearer", 401), ("initialize", 200), ("bad-accept", 406), ("bad-media", 400),
              ("bad-protocol", 400), ("invalid-rpc", 400), ("terminate", 200)]
    for name, status in cases:
        method = "GET" if name in ASGI_KINDS or name == "bad-bearer" else "DELETE" if name == "terminate" else "POST"
        decision, template = ("debug_muted", "http.access.success") if status < 400 else ("emitted", "http.access.failure")
        source = "uvicorn.protocols.http.h11_impl.RequestResponseCycle.run_asgi"
        after = {"http_traffic": {method: {str(status): 1}}, "sources": {"http.access": {template: {
            key: int(key in {"seen", decision}) for key in COUNTS}}}}
        path = "/_u02_asgi/" + name if name in ASGI_KINDS else "/mcp"
        port = 20000 + len(rows) + len(validation)
        raw = b"" if status < 400 else f'[2026-11-07 00:00:00] 🗡️ [uvicorn.access] 127.0.0.1:{port} - "{method} {path} HTTP/1.1" {status}\n'.encode()
        row = {"name": name, "method": method, "path": path, "expected_status": status,
               "before": {"sources": {}, "http_traffic": {}}, "after": after, "start": len(data)}
        if name in ASGI_KINDS:
            expected = "Exception in ASGI application\n\nTraceback (most recent call last):\n  model frame\nRuntimeError: complete " + name + "\n"
            raw += "[2026-11-07 00:00:00] 🗡️ [uvicorn.error] ".encode() + expected.encode()
            after["sources"][source] = {"unattributed": {"seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}}
            body = b"U02-ASGI-PARTIAL\n" if name == "after-start" else b"Internal Server Error"
            row.update(expected_body=expected, source=source)
        else:
            body = {"bad-bearer": b"invalid_token", "bad-accept": b"Not Acceptable",
                    "bad-media": b"Invalid Content-Type header", "bad-protocol": b"params._meta must be an object",
                    "invalid-rpc": b"Validation error", "initialize": b"initialize", "terminate": b""}[name]
            if name == "bad-bearer":
                raw += "[2026-11-07 00:00:00] 🗡️ [fastmcp.server.auth.middleware] Auth error returned: invalid_token (status=401)\n".encode()
                after["sources"]["fastmcp.server.auth.middleware.RequireAuthMiddleware._send_auth_error"] = {
                    "unattributed": {"seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}}
            if name in {"initialize", "terminate"}:
                key = "mcp.session.created" if name == "initialize" else "mcp.session.terminated"
                after["sources"]["mcp.session"] = {key: {"seen": 1, "emitted": 0, "debug_muted": 1, "cut": 0}}
        row["response"] = {"status": status, "body": byte_facts(body), "client": ["127.0.0.1", port], "incomplete":
            {"type": "IncompleteRead", "expected": 5} if name == "after-start" else None}
        data.extend(raw)
        row["end"] = len(data)
        (rows if name in ASGI_KINDS else validation).append(row)
    oracle = {"get_console_process_list_count": 0, "get_console_process_list_error": 6,
              "fresh_conout_opened": False, "fresh_conout_error": 6, "no_console": True}
    evidence = {"selection": "asgi-errors", "pid": 19, "asgi_rows": rows, "validation_rows": validation,
        "placement": {"console_oracles": oracle}, "final": {"file_observation": {"status": "unavailable"}},
        "scope": "Portable model only, not native proof"}
    (root / "diagnostic-matrix-19.json").write_text(json.dumps(evidence))
    return evidence, bytes(data)


@pytest.mark.parametrize("fault", [None, "tail", "lf", "duplicate", "missing-error", "source-counter",
    "success-cut", "lost-access", "wrong-status", "wrong-reply", "missing-row", "duplicate-row",
    "completed-partial", "console-list", "fresh-console"])
def test_asgi_oracle_checks_complete_exceptions_rejections_and_independent_console(tmp_path, fault):
    evidence, data = synthetic_asgi(tmp_path)
    if not fault:
        assert len(verify(tmp_path, {"pid": 19}, data)["asgi_validation_rows"]) == 10
        return
    row = evidence["asgi_rows"][0]
    if fault == "tail": data = data.replace(b"RuntimeError:", b"MissingError:", 1)
    elif fault == "lf": data = data.replace(b"model frame\n", b"model frame\r", 1)
    elif fault == "duplicate": data += row["expected_body"].encode()
    elif fault == "missing-error": data = data.replace(b"[uvicorn.error]", b"[missing.error]", 1)
    elif fault == "source-counter": row["after"]["sources"][row["source"]]["unattributed"]["emitted"] = 0
    elif fault == "success-cut": evidence["asgi_rows"][2]["after"]["sources"]["http.access"]["http.access.success"]["debug_muted"] = 0
    elif fault == "lost-access": data = data.replace(b"[uvicorn.access]", b"[missing.access]", 1)
    elif fault == "wrong-status": row["response"]["status"] = 200
    elif fault == "wrong-reply": evidence["validation_rows"][0]["response"]["body"] = byte_facts(b"success")
    elif fault == "missing-row": evidence["validation_rows"].pop()
    elif fault == "duplicate-row": evidence["asgi_rows"][-1] = copy.deepcopy(row)
    elif fault == "completed-partial": evidence["asgi_rows"][2]["response"]["incomplete"] = None
    else:
        evidence["placement"]["console_oracles"]["get_console_process_list_count" if fault == "console-list" else "fresh_conout_opened"] = 1
    (tmp_path / "diagnostic-matrix-19.json").write_text(json.dumps(evidence))
    with pytest.raises(AssertionError):
        verify(tmp_path, {"pid": 19}, data)


@pytest.mark.parametrize("case", ASGI_KINDS)
def test_asgi_fixture_raises_real_exception_objects_and_only_started_partial_bytes(case):
    """Portable response construction; not a uvicorn/socket execution claim."""
    import asyncio
    from types import SimpleNamespace
    from windows_diagnostic_qualification import ASGI_ERRORS, configure
    routes = {}

    def custom_route(path, methods):
        def register(function):
            routes[path] = function
            return function
        return register

    configure(SimpleNamespace(mcp=SimpleNamespace(custom_route=custom_route)), None)
    sent = []

    async def run():
        async def send(message):
            sent.append(message)
        response = await routes["/_u02_asgi/{kind}"](None)
        with pytest.raises(Exception) as caught:
            await response({"path": "/_u02_asgi/" + case}, None, send)
        assert ASGI_ERRORS.pop(case) is caught.value
        assert isinstance(caught.value.__cause__, LookupError)
        assert isinstance(caught.value, ExceptionGroup) == (case == "group")
    asyncio.run(run())
    assert len(sent) == (2 if case == "after-start" else 0)
    if sent:
        assert sent[0]["status"] == 200 and sent[1]["body"] == b"U02-ASGI-PARTIAL\n"
        assert sent[1]["more_body"] is True


def synthetic_session_edges(root):
    """Independent expected manager notices and wire replies, not real timers."""
    from windows_diagnostic_qualification import verify_session_edges
    data, rows = bytearray(), []
    status_rows = [("initialize", 200), ("initialized", 202), ("credential-mismatch", 404),
        ("session-limit", 503), ("recovery-ping", 200), ("idle-initialize", 200),
        ("idle-expiry", None), ("expired-after-idle", 404), ("terminate", 200)]
    source = "mcp.server.streamable_http_manager.StreamableHTTPSessionManager._handle_stateful_request"
    notices = {"credential-mismatch": "Rejecting request for session model-session: credential does not match the one that created the session\n",
        "session-limit": "Refusing to open a new session: 2 sessions are already open\n",
        "idle-expiry": "Session model-idle idle timeout\n",
        "expired-after-idle": "Rejected request with unknown or expired session ID: model-idle\n"}
    for name, status in status_rows:
        method = "DELETE" if name == "terminate" else "GET" if name in {"credential-mismatch", "expired-after-idle"} else "POST"
        row = {"name": name, "start": len(data), "before": {"sources": {}, "http_traffic": {}},
               "after": {"sources": {}, "http_traffic": {}}, "method": method, "path": "/mcp"}
        raw = b""
        if status is not None:
            port = 21000 + len(rows)
            decision, template = ("debug_muted", "http.access.success") if status < 400 else ("emitted", "http.access.failure")
            row["after"]["sources"]["http.access"] = {template: {key: int(key in {"seen", decision}) for key in COUNTS}}
            row["after"]["http_traffic"] = {method: {str(status): 1}}
            row["request_headers"] = {"Mcp-Session-Id": "model-session"}
            body = b"Session not found" if status == 404 else b"Too many open sessions" if status == 503 else b"data: {\"id\":20101,\"result\":{}}\n"
            row["response"] = {"status": status, "client": ["127.0.0.1", port], "body": byte_facts(body)}
            if status >= 400:
                raw = f'[2026-11-07 00:00:00] 🗡️ [uvicorn.access] 127.0.0.1:{port} - "{method} /mcp HTTP/1.1" {status}\n'.encode()
        if name in notices:
            row["expected_notice"] = notices[name]
            raw += ("[2026-11-07 00:00:00] 🗡️ [mcp.server.streamable_http_manager] " + notices[name]).encode()
            selected = source if name != "idle-expiry" else "mcp.server.streamable_http_manager.StreamableHTTPSessionManager._serve_opening_request.<locals>.run_server"
            row["after"]["sources"][selected] = {"unattributed": {"seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}}
        data.extend(raw)
        row["end"] = len(data)
        rows.append(row)
    evidence = {"selection": "session-edges", "pid": 19, "session_rows": rows, "fields_restored": True,
        "injected": {"original_owners_retained": True, "fixture_max_sessions": 2, "idle_session": "model-idle"},
        "placement": {"console_oracles": {"get_console_process_list_count": 0, "get_console_process_list_error": 6,
            "fresh_conout_opened": False, "fresh_conout_error": 6, "no_console": True}},
        "final": {"file_observation": {"status": "unavailable"}}, "scope": "Portable model only"}
    (root / "diagnostic-matrix-19.json").write_text(json.dumps(evidence))
    return evidence, bytes(data)


@pytest.mark.parametrize("fault", [None, "notice", "duplicate-notice", "notice-counter", "limit-status",
    "fields-not-restored", "owners-lost", "ping-failed", "missing-idle", "duplicate-row", "console-list", "fresh-console"])
def test_session_edge_oracle_keeps_warnings_idle_recovery_and_restoration(tmp_path, fault):
    evidence, data = synthetic_session_edges(tmp_path)
    if not fault:
        assert len(verify(tmp_path, {"pid": 19}, data)["session_rows"]) == 9
        return
    row = evidence["session_rows"][2]
    if fault == "notice": data = data.replace(b"credential does not match", b"credential now all valid!")
    elif fault == "duplicate-notice": data += row["expected_notice"].encode()
    elif fault == "notice-counter":
        values = next(value for key, value in row["after"]["sources"].items() if key != "http.access")
        values["unattributed"]["emitted"] = 0
    elif fault == "limit-status": evidence["session_rows"][3]["response"]["status"] = 200
    elif fault == "fields-not-restored": evidence["fields_restored"] = False
    elif fault == "owners-lost": evidence["injected"]["original_owners_retained"] = False
    elif fault == "ping-failed": evidence["session_rows"][4]["response"]["body"] = byte_facts(b"data: {\"id\":20101,\"result\":{\"error\":true}}\n")
    elif fault == "missing-idle": evidence["session_rows"].pop(6)
    elif fault == "duplicate-row": evidence["session_rows"][-1] = copy.deepcopy(row)
    else: evidence["placement"]["console_oracles"]["get_console_process_list_count" if fault == "console-list" else "fresh_conout_opened"] = 1
    (tmp_path / "diagnostic-matrix-19.json").write_text(json.dumps(evidence))
    with pytest.raises(AssertionError):
        verify(tmp_path, {"pid": 19}, data)


@pytest.mark.parametrize("fault", [None, "body", "duplicate", "changed-handler", "counter"])
def test_asyncio_error_oracle_requires_whole_bodies_and_unchanged_default_handler(tmp_path, fault):
    evidence, unused = synthetic_hooks(tmp_path)
    data = bytearray()
    evidence["selection"] = "asyncio-errors"
    evidence["rows"] = evidence["rows"][:2]
    source = "asyncio.base_events.BaseEventLoop.default_exception_handler"
    for row, name in zip(evidence["rows"], ("asyncio.callback", "asyncio.task"), strict=True):
        body = row["body"]
        row.update(name=name, start=len(data), end=len(data) + len(bytes.fromhex(body)),
                   default_handler_unchanged=True, source=source, template="unattributed",
                   before={"sources": {}}, after={"sources": {source: {"unattributed": {
                       "seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}}}})
        data.extend(bytes.fromhex(body))
    if fault == "body": data[0] ^= 1
    elif fault == "duplicate": data.extend(bytes.fromhex(evidence["rows"][0]["body"]))
    elif fault == "changed-handler": evidence["rows"][0]["default_handler_unchanged"] = False
    elif fault == "counter": evidence["rows"][0]["after"]["sources"][source]["unattributed"]["emitted"] = 0
    (tmp_path / "diagnostic-matrix-19.json").write_text(json.dumps(evidence))
    if fault:
        with pytest.raises(AssertionError):
            verify(tmp_path, {"pid": 19}, bytes(data))
    else:
        assert len(verify(tmp_path, {"pid": 19}, bytes(data))["logger_rows"]) == 2


@pytest.mark.skipif(os.name == "nt", reason="Actual Windows subprocesses belong only to the contained rig")
def test_actual_asyncio_callback_and_unretrieved_task_references_on_linux(tmp_path):
    from test_daemon_output_capture import run_child
    code = f'''
import asyncio,json,sys
from pathlib import Path
sys.path.insert(0,{str(Path(__file__).parent)!r})
from workflowy_mcp.daemon_output import install_daemon_output
from windows_diagnostic_qualification import _asyncio_error_rows
from workflowy_mcp.config import setup_logging
from types import SimpleNamespace
owner=install_daemon_output()
setup_logging(SimpleNamespace(log_level="INFO"))
rows=asyncio.run(_asyncio_error_rows(owner))
Path({str(tmp_path / 'asyncio-rows.json')!r}).write_text(json.dumps(rows))
owner.finalize()
'''
    result = run_child(tmp_path, code)
    assert result.returncode == 0, result.stderr
    data = result.log_path.read_bytes()
    rows = json.loads((tmp_path / "asyncio-rows.json").read_text())
    assert len(rows) == 2
    for row in rows:
        expected = (row["body"] + "\n").encode()
        assert _managed_body(data[row["start"]:row["end"]], "asyncio") == expected
        assert data.count(expected) == 1 and row["default_handler_unchanged"]


def synthetic_credentials(root):
    """Independent model: two issued credentials, real owner refusals, no injection."""
    from windows_diagnostic_qualification import SECOND_ISSUED_CLIENT
    data, rows = bytearray(), []
    statuses = {"initialize-first": 200, "initialize-second": 200, "second-credential-usable": 200,
        "second-on-first-refused": 404, "first-on-second-refused": 404,
        "first-recovery": 200, "terminate-first": 200}
    first, second = "model-first-session", "model-second-session"
    sessions = {"initialize-first": first, "initialize-second": second}
    for index, (name, status) in enumerate(statuses.items()):
        method = "DELETE" if name == "terminate-first" else "POST"
        port = 22000 + index
        decision, template = ("debug_muted", "http.access.success") if status < 400 else ("emitted", "http.access.failure")
        after = {"sources": {"http.access": {template: {key: int(key in {"seen", decision}) for key in COUNTS}}},
                 "http_traffic": {method: {str(status): 1}}}
        body = b"Session not found" if status == 404 else (
            b'data: {"id": %d, "result": {}}\n' % (20201 if name == "second-credential-usable" else 20204)
            if name in {"second-credential-usable", "first-recovery"} else b"")
        raw = b""
        if status >= 400:
            raw += f'[2026-11-07 00:00:00] 🗡️ [uvicorn.access] 127.0.0.1:{port} - "{method} /mcp HTTP/1.1" {status}\n'.encode()
            session = first if name == "second-on-first-refused" else second
            notice = "Rejecting request for session " + session + ": credential does not match the one that created the session\n"
            raw += ("[2026-11-07 00:00:00] 🗡️ [mcp.server.streamable_http_manager] " + notice).encode()
            source = "mcp.server.streamable_http_manager.StreamableHTTPSessionManager._handle_stateful_request"
            after["sources"][source] = {"unattributed": {"seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}}
        if name.startswith("initialize"):
            after["sources"]["mcp.session"] = {"mcp.session.created": {"seen": 1, "emitted": 0, "debug_muted": 1, "cut": 0}}
        if name == "terminate-first":
            after["sources"]["mcp.session"] = {"mcp.session.terminated": {"seen": 1, "emitted": 0, "debug_muted": 1, "cut": 0}}
        row = {"name": name, "method": method, "path": "/mcp", "start": len(data),
               "before": {"sources": {}, "http_traffic": {}}, "after": after,
               "request_headers": {"Authorization": "Bearer model"},
               "response": {"status": status, "client": ["127.0.0.1", port], "body": byte_facts(body)}}
        if name in sessions:
            row["response"]["headers"] = {"Mcp-Session-Id": sessions[name]}
        data.extend(raw)
        row["end"] = len(data)
        rows.append(row)
    oracle = {"get_console_process_list_count": 0, "get_console_process_list_error": 6,
              "fresh_conout_opened": False, "fresh_conout_error": 6, "no_console": True}
    evidence = {"selection": "credentials", "pid": 19, "session_rows": rows,
        "injected": {"second_client_id": SECOND_ISSUED_CLIENT,
            "stored_principal_injection": "none; the fixture never writes _session_owners",
            "preexisting_owners_unchanged": True,
            "product_session_client_ids": {"first": "workflowy-mcp-local-mesh", "second": SECOND_ISSUED_CLIENT},
            "first_session": first, "second_session": second},
        "fields_restored": True,
        "verifier": {"class": "StaticTokenVerifier", "tokens_before": ["d2-native-fixture-bearer"],
            "second_entry_client_id": SECOND_ISSUED_CLIENT, "second_entry_absent_after": True},
        "placement": {"console_oracles": oracle}, "final": {"file_observation": {"status": "unavailable"}},
        "scope": "Portable model only"}
    (root / "diagnostic-matrix-19.json").write_text(json.dumps(evidence))
    return evidence, bytes(data)


@pytest.mark.parametrize("fault", [None, "notice", "duplicate-notice", "wrong-status", "counter",
    "lost-access", "verifier-class", "injection-claim", "product-principal", "not-restored",
    "duplicate-row", "console-list", "wrong-body"])
def test_credential_oracle_keeps_real_owner_refusals_without_injection(tmp_path, fault):
    from windows_diagnostic_qualification import verify_credentials
    evidence, data = synthetic_credentials(tmp_path)
    if not fault:
        assert len(verify_credentials(evidence, data)["credential_rows"]) == 7
        return
    row = evidence["session_rows"][3]
    if fault == "notice":
        data = data.replace(b"credential does not match", b"credentials now all valid!")
    elif fault == "duplicate-notice":
        data += ("Rejecting request for session " + evidence["injected"]["first_session"] +
                 ": credential does not match the one that created the session\n").encode()
    elif fault == "wrong-status":
        row["response"]["status"] = row["after"]["http_traffic"]["POST"].pop("404") and 404
        row["response"]["status"] = 200
    elif fault == "counter":
        row["after"]["sources"]["mcp.server.streamable_http_manager.StreamableHTTPSessionManager._handle_stateful_request"]["unattributed"]["emitted"] = 0
    elif fault == "lost-access":
        data = data.replace(b"[uvicorn.access]", b"[missing.access]", 1)
    elif fault == "verifier-class":
        evidence["verifier"]["class"] = "InjectedVerifier"
    elif fault == "injection-claim":
        evidence["injected"]["stored_principal_injection"] = "injected principal"
    elif fault == "product-principal":
        evidence["injected"]["product_session_client_ids"]["second"] = "fixture-injected-principal"
    elif fault == "not-restored":
        evidence["verifier"]["second_entry_absent_after"] = False
    elif fault == "duplicate-row":
        evidence["session_rows"][-1] = copy.deepcopy(row)
    elif fault == "console-list":
        evidence["placement"]["console_oracles"]["get_console_process_list_count"] = 1
    else:
        row["response"]["body"] = byte_facts(b"completely different refusal")
    (tmp_path / "diagnostic-matrix-19.json").write_text(json.dumps(evidence))
    with pytest.raises(AssertionError):
        verify_credentials(evidence, data)


@pytest.mark.parametrize("case", ["diagnostics", "error-hooks", "asgi-errors", "session-edges", "asyncio-errors", "credentials"])
def test_saved_native_diagnostic_evidence(case):
    from windows_launch_graph_fixture import verify_graph
    prefix = {"diagnostics": "NEXUS_DIAGNOSTIC", "error-hooks": "NEXUS_ERROR_HOOKS", "asgi-errors": "NEXUS_ASGI",
        "session-edges": "NEXUS_SESSION", "asyncio-errors": "NEXUS_ASYNCIO", "credentials": "NEXUS_CREDENTIALS"}[case]
    saved = os.environ.get(prefix + "_SAVED_RECORD")
    if not saved:
        pytest.skip("exact saved native diagnostic binding not selected")
    root = Path(saved)
    source = json.loads((root / "source-manifest.json").read_text())
    assert source["commit"] == os.environ[prefix + "_SAVED_COMMIT"]
    assert source["tree_hash"] == os.environ[prefix + "_SAVED_TREE"]
    result = verify_graph(root)["diagnostic_matrix"]
    if case == "asgi-errors":
        assert len(result["asgi_validation_rows"]) == 10
    elif case == "session-edges":
        assert len(result["session_rows"]) == 9
    elif case == "asyncio-errors":
        assert len(result["logger_rows"]) == 2
    elif case == "credentials":
        assert len(result["credential_rows"]) == 7
    else:
        assert len(result["http_rows"]) == (13 if case == "diagnostics" else 0)


# @beacon[
#   id=windows-diagnostics@native-test,
#   role=test_windows_native_diagnostic_matrix: contained real diagnostics and HTTP statuses,
#   slice_labels=ra-logging,nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Separately selects logger/HTTP default-hook/emergency actual callback/Task ASGI/validation manager session-edge or independently issued credential workloads through the existing native shim rig; checks complete bodies decisions file bytes and independent console facts through accepted fixture drain and natural interpreter exit without replaying another matrix.,
# ]
@pytest.mark.parametrize("case", ["diagnostics", "error-hooks", "asgi-errors", "session-edges", "asyncio-errors", "credentials"])
def test_windows_native_diagnostic_matrix(case):
    from windows_fixture import run_controller, scratch_root, windows_path
    from windows_launch_graph_fixture import verify_graph
    native, source = os.environ.get("NEXUS_RESTART_NATIVE_PYTHON"), os.environ.get("NEXUS_RESTART_SOURCE_ROOT")
    if not (native and source and shutil.which("pwsh.exe")):
        pytest.skip("explicit native Windows dependency/source inputs unavailable")
    scratch = scratch_root("NEXUS_RESTART_TEST_SCRATCH") / ("diagnostics-" + uuid4().hex)
    run_controller(Path(__file__).with_name("windows_launch_exit_contract.ps1"), scratch,
        ["-SourceRoot", source, "-NativePython", native, "-Scratch", windows_path(scratch),
         "-Mode", "graph", "-GraphCase", case], budget=360)
    out = (scratch / "controller.stdout.log").read_text(encoding="utf-8-sig", errors="replace")
    err = (scratch / "controller.stderr.log").read_text(encoding="utf-8-sig", errors="replace")
    assert (scratch / "exit-code.txt").read_text().strip() == "0", out + err + str(scratch)
    oracle = verify_graph(scratch)
    (scratch / "independent-diagnostic-oracle.json").write_text(json.dumps(oracle, indent=2))
    print(f"Actual native diagnostic evidence: {scratch}")
