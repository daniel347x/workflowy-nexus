"""TEST ONLY: exact diagnostic bodies and real loopback HTTP policy decisions.

This extends the existing contained graph workload, not a launcher or sink.
Expected bodies come from authored inputs and exception objects, never from the
canonical readback. Only its timestamp prefix is variable. Raw byte windows and
both console primitives remain independent of the saved verifier.
"""
from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import traceback
from types import SimpleNamespace

from windows_launch_exit_fixture import write_json


PREFIX = b"U02-DIAGNOSTIC"
AUTH = "Bearer d2-native-fixture-bearer"
COUNTS = ("seen", "emitted", "debug_muted", "cut")
LOGGER_KINDS = ("event", "wrapper", "positional", "mapping", "multiline", "debug", "cut",
                "warning", "error", "semantic", "bad_format", "exception")
LIBRARY_KINDS = ("root", "uvicorn", "fastmcp", "exception", "asyncio", "retained", "last_resort", "rich", "warning")
ERROR_HOOK_KINDS = ("thread", "unraisable", "writer_emergency")
REQUIRED_ORIGINS = {
    "uvicorn.protocols.http.h11_impl": "a3154a6c2cfaaaebe19ac7aa255dfe9b6b7b490de1da95274c033aa093e8c322",
    "mcp.server.streamable_http_manager": "7820bb1566550ffe7b6955b7f5474c774aa9ddefc9fe4fdd15f352a7e8563170",
    "mcp.server.streamable_http": "7d7c146f26de348e86afee74aa74ea3f9273b1450ef91a2cedac0dfea9eb0eac",
}


def byte_facts(data):
    return {"bytes": len(data), "physical_lfs": data.count(b"\n"),
            "sha256": hashlib.sha256(data).hexdigest(), "hex": data.hex()}


def counter_delta(before, after, source, template):
    left = before["sources"].get(source, {}).get(template, {})
    right = after["sources"].get(source, {}).get(template, {})
    return {key: right.get(key, 0) - left.get(key, 0) for key in COUNTS}


def _emit_logger_case(module, label, kind, debug):
    """Execute the real module copy; independently return its authored body."""
    token = f"U02-DIAGNOSTIC-{label}-{kind}-{'debug' if debug else 'info'}"
    source, template = "fixture.diagnostics." + label, kind + (".debug" if debug else ".info")
    metadata = {"source_id": source, "template_id": template}
    logger = module._ClientLogger()
    expected, component, decision = token, "SERVER" if label == "server" else "CLIENT", "emitted"
    format_calls = None
    if kind == "event":
        expected += " 100% literal %s"
        module.log_event(expected, **metadata)
    elif kind == "wrapper":
        module._log(expected)
        source, template = __name__ + "._emit_logger_case", "unattributed"
    elif kind == "positional":
        class Once:
            calls = 0

            def __str__(self):
                self.calls += 1
                assert self.calls == 1, "the original message argument was formatted twice"
                return "雪 Ω 🗡️"

        value = Once()
        logger.info(token + " %s", value, **metadata)
        expected += " 雪 Ω 🗡️"
        format_calls = value.calls
    elif kind == "mapping":
        logger.info(token + " %(value)s", {"value": "雪 Ω"}, **metadata)
        expected += " 雪 Ω"
    elif kind == "multiline":
        logger.info(token + " first\nsecond\n", **metadata)
        expected += " first\nsecond\n"
    elif kind == "debug":
        logger.debug(token, **metadata)
        expected = "DEBUG: " + token
        decision = "emitted" if debug else "debug_muted"
    elif kind == "cut":
        logger.info(token, disposition="cut", **metadata)
        decision = "cut"
    elif kind == "warning":
        logger.warning(token, severity="INFO", disposition="cut", **metadata)
        expected = "WARNING: " + token
    elif kind == "error":
        logger.error(token, severity="INFO", disposition="debug", **metadata)
        expected = "ERROR: " + token
    elif kind == "semantic":
        logger.info(token, semantic_failure=True, disposition="cut", **metadata)
    elif kind == "bad_format":
        logger.debug(token + " %d", "not an integer", disposition="cut", **metadata)
        expected = "DEBUG: " + token + " %d [log format error: TypeError; args=('not an integer',)]"
    elif kind == "exception":
        try:
            raise RuntimeError(token + " detail with 100% literal")
        except RuntimeError as error:
            expected = "EXCEPTION: " + token + "\n" + "".join(traceback.format_exception(error)).rstrip("\n")
            logger.exception(token, disposition="cut", **metadata)
    else:
        raise AssertionError(kind)
    return {"name": label + "." + kind + (".debug" if debug else ".info"),
            "token": token, "component": component, "body": expected,
            "source": source, "template": template, "decision": decision,
            "format_calls": format_calls, "render": "managed timestamp"}


def _emit_library_case(kind, retained):
    """Exercise existing logging/error routes without replacing their hooks."""
    token = "U02-DIAGNOSTIC-library-" + kind
    source, template = "fixture.diagnostics.library", kind
    extra = {"source_id": source, "template_id": template}
    component, expected, render = "root", token, "managed timestamp"
    if kind == "root":
        logging.getLogger().warning(token, extra=extra)
    elif kind == "uvicorn":
        component = "uvicorn.error"
        logging.getLogger(component).error(token, extra=extra)
    elif kind == "fastmcp":
        component = "fastmcp"
        logging.getLogger(component).warning(token, extra=extra)
    elif kind == "exception":
        component = "fixture.library"
        try:
            raise ValueError(token + " complete exception")
        except ValueError as error:
            expected += "\n" + "".join(traceback.format_exception(error)).rstrip("\n")
            logging.getLogger(component).exception(token, extra=extra)
    elif kind == "asyncio":
        component, source, template = "asyncio", "asyncio.base_events.BaseEventLoop.default_exception_handler", "unattributed"
        try:
            raise LookupError(token + " complete exception")
        except LookupError as error:
            expected += "\n" + "".join(traceback.format_exception(error)).rstrip("\n")
            asyncio.get_running_loop().call_exception_handler({"message": token, "exception": error})
    elif kind == "retained":
        retained.handle(logging.LogRecord("fixture.retained", logging.WARNING, __file__, 1, token, (), None))
        # This is the original pre-adoption TextIOWrapper, with its unchanged
        # Windows newline translation and recorded initial codec.
        render = "retained initial stream"
        expected = (token + os.linesep).encode(retained.stream.encoding, retained.stream.errors).hex()
        source = template = None
    elif kind == "last_resort":
        logging.lastResort.handle(logging.LogRecord("fixture.lastResort", logging.WARNING, __file__, 1, token, (), None))
        render, expected, source, template = "raw exact", (token + "\n").encode().hex(), None, None
    elif kind == "rich":
        from rich.console import Console
        Console(file=sys.stderr, force_terminal=False, color_system=None, width=200).print(token, markup=False, highlight=False)
        render, expected, source, template = "raw exact", (token + "\n").encode().hex(), None, None
    elif kind == "warning":
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            warnings.warn_explicit(token, UserWarning, "u02-diagnostic-warning.py", 1)
        render, expected, source, template = "raw exact", ("u02-diagnostic-warning.py:1: UserWarning: " + token + "\n").encode().hex(), None, None
    else:
        raise AssertionError(kind)
    return {"name": "library." + kind, "token": token, "component": component, "body": expected,
            "source": source, "template": template, "decision": "emitted", "render": render}


def _emit_error_hook(kind):
    """Run the actual hooks/worker and derive full bodies from exception objects."""
    from workflowy_mcp.daemon_output import current_output_owner
    owner = current_output_owner()
    token = "U02-DIAGNOSTIC-hook-" + kind
    errors = []
    worker_ident = owner.file_thread.ident
    assert threading.excepthook is threading.__excepthook__
    assert sys.unraisablehook is sys.__unraisablehook__
    if kind == "thread":
        class FailingThread(threading.Thread):
            def run(self):
                try:
                    raise RuntimeError(token)
                except RuntimeError as error:
                    errors.append(error)
                    raise

        thread = FailingThread(name="u02-complete-thread-traceback")
        thread.start()
        thread.join()
        heading = "Exception in thread " + thread.name + ":\n"
    elif kind == "unraisable":
        class Unraisable:
            def __del__(self):
                try:
                    raise RuntimeError(token)
                except RuntimeError as error:
                    errors.append(error)
                    raise

        heading = "Exception ignored in: " + repr(Unraisable.__del__) + "\n"
        value = Unraisable()
        del value
    elif kind == "writer_emergency":
        class BrokenItem:
            def __iter__(self):
                try:
                    raise RuntimeError(token)
                except RuntimeError as error:
                    errors.append(error)
                    raise

        owner.ingress.put_nowait(BrokenItem())
        # The real worker catches the malformed item, appends its emergency
        # traceback directly to its existing fd, then services this FIFO fence.
        # This fixture wait is not a new product timeout or retry mechanism.
        owner.drain()
        heading = "daemon output file worker failure:\n"
    else:
        raise AssertionError(kind)
    assert len(errors) == 1
    expected = (heading + "".join(traceback.format_exception(errors[0]))).encode("utf-8", "backslashreplace")
    return {"name": "hooks." + kind, "token": token, "component": None, "body": expected.hex(),
            "source": None, "template": None, "decision": "emitted", "render": "raw exact",
            "default_hooks_unchanged": True, "worker_ident_before": worker_ident,
            "worker_ident_after": owner.file_thread.ident, "worker_alive": owner.file_thread.is_alive(),
            "reference": "Complete exception traceback and known hook heading, not canonical readback"}


async def _span(owner, emit):
    """Record offsets and independent expectations, never intercept a write."""
    from workflowy_mcp.diagnostic_policy import output_snapshot
    await asyncio.to_thread(owner.drain)
    before = output_snapshot()
    start = os.path.getsize(owner.path)
    expected = emit()
    await asyncio.to_thread(owner.drain)
    end = os.path.getsize(owner.path)
    return {**expected, "start": start, "end": end, "before": before, "after": output_snapshot()}


def _request(method, path, body=None, headers=None):
    """A real private Windows TCP peer, not an in-memory ASGI test client."""
    connection = http.client.HTTPConnection("127.0.0.1", int(os.environ["WORKFLOWY_MCP_HTTP_PORT"]), timeout=15)
    try:
        connection.request(method, path, body=body, headers={"Authorization": AUTH, **(headers or {})})
        reply = connection.getresponse()
        data = reply.read()
        return {"status": reply.status, "headers": dict(reply.getheaders()), "body": byte_facts(data)}
    finally:
        connection.close()


def configure(server, lane):
    """Register inert status/error fixtures on the existing FastMCP instance."""
    from starlette.responses import JSONResponse

    @server.mcp.custom_route("/_u02_diagnostic_status/{status}", methods=["GET"])
    async def status_reply(request):
        status = int(request.path_params["status"])
        assert status in {200, 302, 404, 500}
        return JSONResponse({"fixture_status": status}, status_code=status)


# @beacon[
#   id=windows-diagnostics@exercise,
#   role=exercise: actual logger bodies and loopback HTTP diagnostic qualification,
#   slice_labels=ra-logging,nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Runs both real logger copies and existing library hooks under resolved INFO and DEBUG then real private HTTP status/session/error traffic; persists authored expectations complete traceback bodies offsets policy deltas native provenance and both console primitives without intercepting output or altering product handlers.,
# ]
async def exercise(server, lane, retained):
    from workflowy_mcp import daemon_output, diagnostic_policy
    from workflowy_mcp.client import api_client_core
    from workflowy_mcp.config import setup_logging
    from windows_fixture_runtime import native_console_placement, native_output_inventory
    owner = daemon_output.current_output_owner()
    rows = []
    http_rows = []
    initial = diagnostic_policy.output_snapshot()
    try:
        for debug in (False, True):
            setup_logging(SimpleNamespace(log_level="DEBUG" if debug else "INFO"))
            for label, module in (("server", server), ("client", api_client_core)):
                for kind in LOGGER_KINDS:
                    rows.append(await _span(owner, lambda: _emit_logger_case(module, label, kind, debug)))
        setup_logging(SimpleNamespace(log_level="INFO"))
        for kind in LIBRARY_KINDS:
            rows.append(await _span(owner, lambda: _emit_library_case(kind, retained)))
        session = None
        cases = [("status-" + str(status), "GET", "/_u02_diagnostic_status/" + str(status), None, {}, status)
                 for status in (200, 302, 404, 500)]
        cases += [("unknown-session", "GET", "/mcp", None,
                   {"Accept": "text/event-stream", "Mcp-Session-Id": "u02-diagnostic-unknown-session"}, 404)]
        initialize = {"jsonrpc": "2.0", "id": 19001, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "u02-native-diagnostics", "version": "1"}}}
        cases.append(("initialize", "POST", "/mcp", json.dumps(initialize),
                      {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}, 200))
        # This is wire/session replay on Windows loopback. It is deliberately
        # separate from the unchanged real WSL adapters and keyed-job proof.
        for name, method, path, body, headers, expected_status in cases:
            await asyncio.to_thread(owner.drain)
            before, start = diagnostic_policy.output_snapshot(), os.path.getsize(owner.path)
            response = await asyncio.to_thread(_request, method, path, body, headers)
            await asyncio.to_thread(owner.drain)
            row = {"name": name, "method": method, "path": path, "request_body": body,
                   "request_headers": {"Authorization": AUTH, **headers}, "expected_status": expected_status,
                   "response": response, "start": start, "end": os.path.getsize(owner.path),
                   "before": before, "after": diagnostic_policy.output_snapshot()}
            http_rows.append(row)
            if name == "initialize":
                session = next(value for key, value in response["headers"].items() if key.lower() == "mcp-session-id")
        assert session
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", "Mcp-Session-Id": session}
        rpc_cases = [("initialized", {"jsonrpc": "2.0", "method": "notifications/initialized"}, 202),
                     ("semantic-error-200", {"jsonrpc": "2.0", "id": 19002, "method": "tools/call",
                        "params": {"name": "system", "arguments": {"verb": "u02_invalid_operation", "params": {}}}}, 200),
                     ("unknown-tool-200", {"jsonrpc": "2.0", "id": 19003, "method": "tools/call",
                        "params": {"name": "u02_missing_tool", "arguments": {}}}, 200)]
        tail = [(name, "POST", "/mcp", json.dumps(body), headers, status) for name, body, status in rpc_cases]
        tail += [("malformed-json", "POST", "/mcp", "{", headers, 400),
                 ("unsupported-method", "PUT", "/mcp", None, headers, 405),
                 ("terminate", "DELETE", "/mcp", None, headers, 200),
                 ("expired-session", "GET", "/mcp", None, headers, 404)]
        for name, method, path, body, request_headers, expected_status in tail:
            await asyncio.to_thread(owner.drain)
            before, start = diagnostic_policy.output_snapshot(), os.path.getsize(owner.path)
            response = await asyncio.to_thread(_request, method, path, body, request_headers)
            await asyncio.to_thread(owner.drain)
            http_rows.append({"name": name, "method": method, "path": path, "request_body": body,
                "request_headers": {"Authorization": AUTH, **request_headers}, "expected_status": expected_status,
                "response": response, "start": start, "end": os.path.getsize(owner.path),
                "before": before, "after": diagnostic_policy.output_snapshot()})
        await asyncio.to_thread(owner.drain)
        handlers = [handler for handler in logging.getLogger().handlers if isinstance(handler, daemon_output.PolicyLogHandler)]
        assert len(handlers) == 1
        result = {"schema": 1, "pid": os.getpid(), "rows": rows, "http_rows": http_rows,
                  "initial": initial, "final": diagnostic_policy.output_snapshot(),
                  "library_origins": handlers[0].origins,
                  "libraries": {name: {"path": sys.modules[name].__file__,
                      "sha256": hashlib.sha256(Path(sys.modules[name].__file__).read_bytes()).hexdigest()}
                      for name in daemon_output._LIBRARY_ORIGINS},
                  "retained_stream": {"encoding": retained.stream.encoding, "errors": retained.stream.errors},
                  "inventory": native_output_inventory("diagnostic-matrix"),
                  "placement": native_console_placement(),
                  "scope": "Actual Windows loopback; source overlay; not real WSL, installed release or full keyed semantic jobs"}
        write_json(lane / f"diagnostic-matrix-{os.getpid()}.json", result)
        return {"pid": os.getpid(), "logger_rows": len(rows), "http_rows": len(http_rows)}
    except BaseException as error:
        write_json(lane / f"diagnostic-matrix-{os.getpid()}.partial.json", {
            "pid": os.getpid(), "rows": rows, "http_rows": http_rows,
            "initial": initial, "current": diagnostic_policy.output_snapshot(),
            "failure": repr(error), "traceback": traceback.format_exc(),
            "scope": "Failed fixture progress, never native qualification"})
        raise
    finally:
        setup_logging(SimpleNamespace(log_level="INFO"))


# @beacon[
#   id=windows-diagnostics@error-hooks,
#   role=exercise_error_hooks: actual default exception and worker-emergency entry,
#   slice_labels=ra-logging,nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Runs only true unhandled thread/destructor errors and the existing writer emergency path with unchanged default hooks; independent complete exception-object expectations and same-worker continuation precede ordinary fixture drain without replaying the logger/HTTP matrix.,
# ]
async def exercise_error_hooks(lane):
    """Separately selected native exception workload, no logger/HTTP replay."""
    from workflowy_mcp import daemon_output, diagnostic_policy
    from windows_fixture_runtime import native_console_placement, native_output_inventory
    owner = daemon_output.current_output_owner()
    rows = []
    try:
        for kind in ERROR_HOOK_KINDS:
            rows.append(await _span(owner, lambda: _emit_error_hook(kind)))
        evidence = {"selection": "error-hooks", "pid": os.getpid(), "rows": rows, "http_rows": [],
            "libraries": {}, "library_origins": {}, "final": diagnostic_policy.output_snapshot(),
            "placement": native_console_placement(), "inventory": native_output_inventory("error-hooks"),
            "scope": "Actual native default hooks and existing worker emergency fd; not all exception shapes or real WSL"}
        write_json(lane / f"diagnostic-matrix-{os.getpid()}.json", evidence)
        return {"pid": os.getpid(), "error_hook_rows": len(rows)}
    except BaseException as error:
        write_json(lane / f"diagnostic-matrix-{os.getpid()}.partial.json", {
            "selection": "error-hooks", "pid": os.getpid(), "rows": rows,
            "failure": repr(error), "traceback": traceback.format_exc()})
        raise


def _managed_body(data, component):
    prefix = rb"\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] " + "🗡️".encode() + rb" \[" + re.escape(component.encode()) + rb"\] "
    match = re.match(prefix, data)
    assert match, (component, data)
    return data[match.end():]


# @beacon[
#   id=windows-diagnostics@verify,
#   role=verify: independent exact diagnostic window and decision oracle,
#   slice_labels=ra-logging,nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Checks whole authored logger or separately selected default-hook/emergency tracebacks raw LFs silent decisions and actual HTTP/session provenance against canonical bytes; publishes complete matched hashes without turning named native fixtures into real WSL installed or exhaustive producer proof.,
# ]
def verify(root, target, data):
    from windows_launch_graph_fixture import no_console_oracle
    evidence = json.loads((root / f"diagnostic-matrix-{target['pid']}.json").read_text())
    assert evidence["pid"] == target["pid"]
    no_console_oracle(evidence["placement"])
    hooks = evidence.get("selection") == "error-hooks"
    names = ({"hooks." + kind for kind in ERROR_HOOK_KINDS} if hooks else
        {label + "." + kind + "." + mode for label in ("server", "client")
         for kind in LOGGER_KINDS for mode in ("info", "debug")} |
        {"library." + kind for kind in LIBRARY_KINDS})
    assert len(evidence["rows"]) == len(names) and {row["name"] for row in evidence["rows"]} == names
    required_origins = {} if hooks else REQUIRED_ORIGINS
    assert set(evidence["libraries"]) == set(evidence["library_origins"]) == set(required_origins)
    for name, digest in required_origins.items():
        assert evidence["libraries"][name]["sha256"] == digest
        assert evidence["library_origins"][name].casefold() == evidence["libraries"][name]["path"].casefold()
    rows = []
    for row in evidence["rows"]:
        raw = data[row["start"]:row["end"]]
        if row["decision"] in {"cut", "debug_muted"}:
            expected = b""
        elif row["render"] == "managed timestamp":
            expected = (row["body"] + "\n").encode("utf-8", "backslashreplace")
            assert _managed_body(raw, row["component"]) == expected, row["name"]
        else:
            expected = bytes.fromhex(row["body"])
            assert raw == expected, row["name"]
        if not expected:
            assert raw == b"", row["name"]
            occurrences = data.count(row["token"].encode())
            assert occurrences == 0, row["name"]
        else:
            occurrences = data.count(expected)
            assert occurrences == 1, (row["name"], occurrences)
        if row["source"]:
            delta = counter_delta(row["before"], row["after"], row["source"], row["template"])
            assert delta == {key: int(key in {"seen", row["decision"]}) for key in COUNTS}, (row["name"], delta)
        if row.get("format_calls") is not None:
            assert row["format_calls"] == 1
        if hooks:
            assert row["default_hooks_unchanged"] and row["worker_alive"]
            assert row["worker_ident_before"] == row["worker_ident_after"]
        rows.append({"name": row["name"], "decision": row["decision"], "source": row["source"],
                     "template": row["template"], "expected_body": byte_facts(expected), "actual_whole": byte_facts(raw),
                     "expected_occurrences": int(bool(expected)), "actual_occurrences": occurrences})
    assert len(rows) == (3 if hooks else 57)
    http_rows = []
    for row in evidence["http_rows"]:
        status = row["expected_status"]
        assert row["response"]["status"] == status, row["name"]
        before = row["before"].get("http_traffic", {}).get(row["method"], {}).get(str(status), 0)
        after = row["after"].get("http_traffic", {}).get(row["method"], {}).get(str(status), 0)
        assert after - before == 1, (row["name"], before, after)
        success = 200 <= status < 400
        delta = counter_delta(row["before"], row["after"], "http.access", "http.access.success" if success else "http.access.failure")
        decision = "debug_muted" if success else "emitted"
        assert delta == {key: int(key in {"seen", decision}) for key in COUNTS}, (row["name"], delta)
        raw = data[row["start"]:row["end"]]
        access = re.findall(rb'\[http\.access\]|\[uvicorn\.access\]', raw)
        assert len(access) == int(not success), (row["name"], raw)
        if not success:
            suffix = f' - "{row["method"]} {row["path"]} HTTP/1.1" {status}\n'.encode()
            assert raw.count(suffix) == 1, row["name"]
        if row["name"] in {"unknown-session", "expired-session"}:
            session = row["request_headers"]["Mcp-Session-Id"]
            assert raw.count(("Rejected request with unknown or expired session ID: " + session).encode()) == 1
        if row["name"] in {"initialize", "terminate"}:
            template = "mcp.session.created" if row["name"] == "initialize" else "mcp.session.terminated"
            assert counter_delta(row["before"], row["after"], "mcp.session", template) == {
                "seen": 1, "emitted": 0, "debug_muted": 1, "cut": 0}
        if row["name"] in {"semantic-error-200", "unknown-tool-200"}:
            body = bytes.fromhex(row["response"]["body"]["hex"])
            messages = ([json.loads(body)] if body.lstrip().startswith(b"{") else
                        [json.loads(line[5:].strip()) for line in body.splitlines() if line.startswith(b"data:")])
            reply = next(value for value in messages if value.get("id") in {19002, 19003})
            if row["name"] == "unknown-tool-200":
                assert reply["result"]["isError"] is True, row["name"]
            else:
                # The existing family envelope is a semantic failure carried
                # inside a successful MCP/HTTP response, not a ToolError flag.
                payload = reply["result"].get("structuredContent")
                if payload is None:
                    payload = json.loads(reply["result"]["content"][0]["text"])
                assert payload["success"] is False and payload["error"]["code"] == "unknown_operation"
        http_rows.append({"name": row["name"], "status": status, "method": row["method"],
                          "decision": decision, "access_occurrences": len(access),
                          "canonical_window": byte_facts(raw), "response": row["response"]["body"]})
    assert len(http_rows) == (0 if hooks else 13)
    return {"pid": target["pid"], "logger_rows": rows, "http_rows": http_rows,
            "libraries": evidence["libraries"], "library_origins": evidence["library_origins"],
            "cached_prefix": evidence["final"]["file_observation"], "scope": evidence["scope"]}
