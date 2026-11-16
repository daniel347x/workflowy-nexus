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
import time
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
ASGI_KINDS = ("chained", "group", "after-start")
ASGI_ERRORS = {}
SESSION_STATE = {}
VALIDATION_STATUS = {"bad-bearer": 401, "initialize": 200, "bad-accept": 406, "bad-media": 400,
                     "bad-protocol": 400, "invalid-rpc": 400, "terminate": 200}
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


def _request(method, path, body=None, headers=None, auth=AUTH):
    """A real private Windows TCP peer, not an in-memory ASGI test client."""
    connection = http.client.HTTPConnection("127.0.0.1", int(os.environ["WORKFLOWY_MCP_HTTP_PORT"]), timeout=15)
    try:
        connection.request(method, path, body=body, headers={"Authorization": auth, **(headers or {})})
        client = list(connection.sock.getsockname())
        reply = connection.getresponse()
        incomplete = None
        try:
            data = reply.read()
        except http.client.IncompleteRead as error:
            data, incomplete = error.partial, {"type": type(error).__name__, "expected": error.expected}
        return {"status": reply.status, "headers": dict(reply.getheaders()), "body": byte_facts(data),
                "incomplete": incomplete, "client": client}
    finally:
        connection.close()


def configure(server, lane):
    """Register inert status/ASGI responses and observe the actual manager."""
    from starlette.responses import JSONResponse, Response

    @server.mcp.custom_route("/_u02_diagnostic_status/{status}", methods=["GET"])
    async def status_reply(request):
        status = int(request.path_params["status"])
        assert status in {200, 302, 404, 500}
        return JSONResponse({"fixture_status": status}, status_code=status)

    class FailingResponse(Response):
        async def __call__(self, scope, receive, send):
            kind = scope["path"].rsplit("/", 1)[1]
            assert kind in ASGI_KINDS
            if kind == "after-start":
                partial = b"U02-ASGI-PARTIAL\n"
                await send({"type": "http.response.start", "status": 200,
                            "headers": [(b"content-length", str(len(partial) + 5).encode())]})
                await send({"type": "http.response.body", "body": partial, "more_body": True})
            try:
                try:
                    raise LookupError("U02-ASGI cause " + kind + " 雪 100%")
                except LookupError as cause:
                    if kind == "group":
                        raise ExceptionGroup("U02-ASGI group", [ValueError("U02-ASGI leaf one"),
                            ExceptionGroup("nested", [TypeError("U02-ASGI leaf two")])]) from cause
                    raise RuntimeError("U02-ASGI terminal " + kind) from cause
            except Exception as error:
                ASGI_ERRORS[kind] = error
                raise

    @server.mcp.custom_route("/_u02_asgi/{kind}", methods=["GET"])
    async def failing_reply(request):
        return FailingResponse()

    @server.mcp.custom_route("/_u02_session_manager", methods=["GET"])
    async def session_manager_reply(request):
        from fastmcp.server.http import StreamableHTTPASGIApp
        for route in request.app.routes:
            app = getattr(route, "app", None)
            seen = set()
            while app is not None and id(app) not in seen:
                seen.add(id(app))
                if isinstance(app, StreamableHTTPASGIApp):
                    SESSION_STATE["manager"] = app.session_manager
                    return JSONResponse({"manager": type(app.session_manager).__qualname__})
                app = getattr(app, "app", None)
        raise AssertionError("Actual running session manager was not found")


# @beacon[
#   id=windows-diagnostics@asgi-errors,
#   role=exercise_asgi: actual private HTTP exception and validation workload,
#   slice_labels=ra-logging,nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Exercises real uvicorn chained/group/post-response-start errors and private bearer/Accept/media/protocol validation; retains exception-object reference bodies exact responses policy deltas and both console primitives without a logging hook or handler replacement.,
# ]
async def exercise_asgi(lane):
    """Separate actual wire failures; no replay of the delivered logger matrix."""
    from workflowy_mcp import daemon_output, diagnostic_policy
    from windows_fixture_runtime import native_console_placement, native_output_inventory
    owner = daemon_output.current_output_owner()
    rows = []
    session = None
    source = "uvicorn.protocols.http.h11_impl.RequestResponseCycle.run_asgi"
    try:
        for kind in ASGI_KINDS:
            await asyncio.to_thread(owner.drain)
            before, start = diagnostic_policy.output_snapshot(), os.path.getsize(owner.path)
            response = await asyncio.to_thread(_request, "GET", "/_u02_asgi/" + kind)
            # Only this fixture's observation is bounded. No product execution,
            # drain, retry or readiness deadline is changed by this wait.
            deadline = time.monotonic() + 10
            while counter_delta(before, diagnostic_policy.output_snapshot(), source, "unattributed")["emitted"] != 1:
                assert time.monotonic() < deadline, "ASGI diagnostic was not observed"
                await asyncio.sleep(0.01)
            await asyncio.to_thread(owner.drain)
            error = ASGI_ERRORS.pop(kind)
            expected = "Exception in ASGI application\n\n" + "".join(traceback.format_exception(error)).rstrip("\n") + "\n"
            rows.append({"name": kind, "method": "GET", "path": "/_u02_asgi/" + kind,
                "response": response, "expected_status": 200 if kind == "after-start" else 500,
                "expected_body": expected, "source": source, "start": start,
                "end": os.path.getsize(owner.path), "before": before, "after": diagnostic_policy.output_snapshot(),
                "reference": "Complete final exception object and known uvicorn heading, not canonical readback"})
        initialize = {"jsonrpc": "2.0", "id": 20001, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "u02-asgi-validation", "version": "1"}}}
        common = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        cases = [("bad-bearer", "GET", {}, {"Authorization": "Bearer u02-invalid-private-token"}, 401),
                 ("initialize", "POST", initialize, common, 200)]
        validation = []
        for name, method, body, headers, status in cases:
            validation.append(await _validation_span(owner, name, method, body, headers, status))
            if name == "initialize":
                session = next(value for key, value in validation[-1]["response"]["headers"].items()
                               if key.lower() == "mcp-session-id")
        assert session
        headers = {**common, "Mcp-Session-Id": session}
        ping = {"jsonrpc": "2.0", "id": 20002, "method": "ping"}
        for name, method, body, override, status in [
            ("bad-accept", "POST", ping, {"Accept": "text/plain"}, 406),
            ("bad-media", "POST", ping, {"Content-Type": "text/plain"}, 400),
            ("bad-protocol", "POST", ping, {"Mcp-Protocol-Version": "u02-invalid-version"}, 400),
            ("invalid-rpc", "POST", {"jsonrpc": "wrong", "id": 20003, "method": "ping"}, {}, 400),
            ("terminate", "DELETE", None, {}, 200)]:
            validation.append(await _validation_span(owner, name, method, body, {**headers, **override}, status))
        evidence = {"selection": "asgi-errors", "pid": os.getpid(), "asgi_rows": rows,
            "validation_rows": validation, "final": diagnostic_policy.output_snapshot(),
            "placement": native_console_placement(), "inventory": native_output_inventory("asgi-errors"),
            "scope": "Actual private Windows TCP and unchanged ASGI handlers; not real WSL or installed-release proof"}
        write_json(lane / f"diagnostic-matrix-{os.getpid()}.json", evidence)
        return {"pid": os.getpid(), "asgi_rows": len(rows), "validation_rows": len(validation)}
    except BaseException as error:
        write_json(lane / f"diagnostic-matrix-{os.getpid()}.partial.json", {
            "selection": "asgi-errors", "pid": os.getpid(), "asgi_rows": rows,
            "failure": repr(error), "traceback": traceback.format_exc()})
        raise


async def _validation_span(owner, name, method, body, headers, expected_status, auth=AUTH):
    from workflowy_mcp.diagnostic_policy import output_snapshot
    await asyncio.to_thread(owner.drain)
    before, start = output_snapshot(), os.path.getsize(owner.path)
    response = await asyncio.to_thread(_request, method, "/mcp", None if body is None else json.dumps(body), headers, auth)
    await asyncio.to_thread(owner.drain)
    return {"name": name, "method": method, "path": "/mcp", "request_body": body,
        "request_headers": {"Authorization": auth, **headers}, "expected_status": expected_status,
        "response": response, "start": start, "end": os.path.getsize(owner.path),
        "before": before, "after": output_snapshot()}


SECOND_ISSUED_TOKEN = "Bearer d2-native-fixture-second-issued"
SECOND_ISSUED_CLIENT = "u02-second-issued-principal"


# @beacon[
#   id=windows-diagnostics@credentials,
#   role=exercise_credentials: independently issued valid credential mismatch workload,
#   slice_labels=ra-logging,nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Issues a second genuinely valid token into the real product StaticTokenVerifier so two independently issued credentials each initialize their own session; the real manager path then refuses each on the other's session with its warning while no stored principal is injected and the verifier is restored.,
# ]
async def exercise_credentials(lane):
    """Two independently issued valid credentials; no injected stored principal."""
    from workflowy_mcp import daemon_output, diagnostic_policy
    import workflowy_mcp.server as server_module
    from windows_fixture_runtime import native_console_placement, native_output_inventory
    owner = daemon_output.current_output_owner()
    await asyncio.to_thread(_request, "GET", "/_u02_session_manager")
    manager = SESSION_STATE["manager"]
    preexisting_owners = dict(manager._session_owners)
    verifier = server_module.mcp.auth
    tokens_before = sorted(verifier.tokens)
    assert SECOND_ISSUED_TOKEN.removeprefix("Bearer ") not in verifier.tokens
    # The fixture acts as the credential issuer: the entry is verified by the
    # product's own StaticTokenVerifier, exactly like the env-issued token.
    verifier.tokens[SECOND_ISSUED_TOKEN.removeprefix("Bearer ")] = {
        "client_id": SECOND_ISSUED_CLIENT, "scopes": []}
    owner_first = AUTH
    common = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
              "Mcp-Protocol-Version": "2025-03-26"}
    initialize = {"jsonrpc": "2.0", "id": 20200, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "u02-credentials", "version": "1"}}}
    rows, injected = [], {"second_client_id": SECOND_ISSUED_CLIENT,
        "stored_principal_injection": "none; the fixture never writes _session_owners"}
    evidence = None
    try:
        rows.append(await _validation_span(owner, "initialize-first", "POST", initialize, common, 200, owner_first))
        first_session = next(value for key, value in rows[-1]["response"]["headers"].items()
                             if key.lower() == "mcp-session-id")
        rows.append(await _validation_span(owner, "initialize-second", "POST", initialize, common, 200, SECOND_ISSUED_TOKEN))
        second_session = next(value for key, value in rows[-1]["response"]["headers"].items()
                              if key.lower() == "mcp-session-id")
        assert first_session != second_session
        injected["first_session"], injected["second_session"] = first_session, second_session
        injected["product_session_client_ids"] = {
            "first": manager._session_owners[first_session]["client_id"],
            "second": manager._session_owners[second_session]["client_id"]}
        assert injected["product_session_client_ids"] == {
            "first": "workflowy-mcp-local-mesh", "second": SECOND_ISSUED_CLIENT}
        rows.append(await _validation_span(owner, "second-credential-usable", "POST",
            {"jsonrpc": "2.0", "id": 20201, "method": "ping"},
            {**common, "Mcp-Session-Id": second_session}, 200, SECOND_ISSUED_TOKEN))
        rows.append(await _validation_span(owner, "second-on-first-refused", "POST",
            {"jsonrpc": "2.0", "id": 20202, "method": "ping"},
            {**common, "Mcp-Session-Id": first_session}, 404, SECOND_ISSUED_TOKEN))
        rows.append(await _validation_span(owner, "first-on-second-refused", "POST",
            {"jsonrpc": "2.0", "id": 20203, "method": "ping"},
            {**common, "Mcp-Session-Id": second_session}, 404, owner_first))
        rows.append(await _validation_span(owner, "first-recovery", "POST",
            {"jsonrpc": "2.0", "id": 20204, "method": "ping"},
            {**common, "Mcp-Session-Id": first_session}, 200, owner_first))
        rows.append(await _validation_span(owner, "terminate-first", "DELETE", None,
            {**common, "Mcp-Session-Id": first_session}, 200, owner_first))
        injected["preexisting_owners_unchanged"] = all(
            manager._session_owners.get(key) == value for key, value in preexisting_owners.items())
        evidence = {"selection": "credentials", "pid": os.getpid(), "session_rows": rows,
            "injected": injected, "fields_restored": False,
            "verifier": {"class": type(verifier).__name__,
                "tokens_before": tokens_before,
                "second_entry_client_id": verifier.tokens.get(SECOND_ISSUED_TOKEN.removeprefix("Bearer "), {}).get("client_id"),
                "second_entry_absent_after": False},
            "final": diagnostic_policy.output_snapshot(), "placement": native_console_placement(),
            "inventory": native_output_inventory("credentials"),
            "scope": "Actual product verifier with a fixture-issued second valid credential on private Windows TCP; not an external identity provider or real WSL"}
    except BaseException as error:
        write_json(lane / f"diagnostic-matrix-{os.getpid()}.partial.json", {
            "selection": "credentials", "pid": os.getpid(), "session_rows": rows,
            "injected": injected, "failure": repr(error), "traceback": traceback.format_exc()})
        raise
    finally:
        verifier.tokens.pop(SECOND_ISSUED_TOKEN.removeprefix("Bearer "), None)
        if evidence is not None:
            evidence["fields_restored"] = sorted(verifier.tokens) == tokens_before
            evidence["verifier"]["second_entry_absent_after"] = (
                SECOND_ISSUED_TOKEN.removeprefix("Bearer ") not in verifier.tokens)
            write_json(lane / f"diagnostic-matrix-{os.getpid()}.json", evidence)
            assert evidence["fields_restored"] and evidence["verifier"]["second_entry_absent_after"]
    return {"pid": os.getpid(), "credential_rows": len(rows)}


def verify_credentials(evidence, data):
    """Each refusal must come from the real owner check with real session IDs."""
    from windows_launch_graph_fixture import no_console_oracle
    no_console_oracle(evidence["placement"])
    assert evidence["verifier"]["class"] == "StaticTokenVerifier"
    assert evidence["verifier"]["second_entry_client_id"] == SECOND_ISSUED_CLIENT
    assert evidence["verifier"]["second_entry_absent_after"] and evidence["fields_restored"]
    assert evidence["injected"]["stored_principal_injection"] == "none; the fixture never writes _session_owners"
    assert evidence["injected"]["preexisting_owners_unchanged"]
    assert evidence["injected"]["product_session_client_ids"] == {
        "first": "workflowy-mcp-local-mesh", "second": SECOND_ISSUED_CLIENT}
    statuses = {"initialize-first": 200, "initialize-second": 200, "second-credential-usable": 200,
                "second-on-first-refused": 404, "first-on-second-refused": 404,
                "first-recovery": 200, "terminate-first": 200}
    assert {row["name"] for row in evidence["session_rows"]} == set(statuses)
    assert len(evidence["session_rows"]) == len(statuses)
    first = evidence["injected"]["first_session"]
    second = evidence["injected"]["second_session"]
    assert first != second
    source = "mcp.server.streamable_http_manager.StreamableHTTPSessionManager._handle_stateful_request"
    notices = {"second-on-first-refused": ("Rejecting request for session " + first +
                ": credential does not match the one that created the session\n").encode(),
               "first-on-second-refused": ("Rejecting request for session " + second +
                ": credential does not match the one that created the session\n").encode()}
    rows = []
    for row in evidence["session_rows"]:
        raw, decision, access = _verify_access(row, data, statuses[row["name"]])
        notice = b""
        if row["name"] in notices:
            notice = notices[row["name"]]
            body = bytes.fromhex(row["response"]["body"]["hex"])
            assert b"Session not found" in body, row["name"]
            line = next(line for line in raw.splitlines(keepends=True)
                        if b"[mcp.server.streamable_http_manager]" in line)
            assert _managed_body(line, "mcp.server.streamable_http_manager") == notice, row["name"]
            assert data.count(notice) == 1, row["name"]
            assert counter_delta(row["before"], row["after"], source, "unattributed") == {
                "seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}, row["name"]
        if row["name"].startswith("initialize"):
            assert counter_delta(row["before"], row["after"], "mcp.session", "mcp.session.created") == {
                "seen": 1, "emitted": 0, "debug_muted": 1, "cut": 0}, row["name"]
        if row["name"] == "terminate-first":
            assert counter_delta(row["before"], row["after"], "mcp.session", "mcp.session.terminated") == {
                "seen": 1, "emitted": 0, "debug_muted": 1, "cut": 0}, row["name"]
        if row["name"] in {"second-credential-usable", "first-recovery"}:
            body = bytes.fromhex(row["response"]["body"]["hex"])
            messages = [json.loads(line[5:]) for line in body.splitlines() if line.startswith(b"data:")]
            expected_id = 20201 if row["name"] == "second-credential-usable" else 20204
            assert any(message.get("id") == expected_id and message.get("result") == {}
                       for message in messages), row["name"]
        rows.append({"name": row["name"], "decision": decision, "canonical_window": byte_facts(raw),
            "expected_notice": byte_facts(notice), "expected_access": byte_facts(access),
            "expected_notice_occurrences": int(bool(notice)),
            "actual_notice_occurrences": data.count(notice) if notice else 0,
            "response": row.get("response")})
    return {"pid": evidence["pid"], "credential_rows": rows, "injected": evidence["injected"],
            "cached_prefix": evidence["final"]["file_observation"], "scope": evidence["scope"]}


# @beacon[
#   id=windows-diagnostics@session-edges,
#   role=exercise_session_edges: actual manager warnings and idle-lifecycle workload,
#   slice_labels=ra-logging,nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Uses the actual running private session manager for max-session and injected principal-mismatch refusals plus its real configured idle timer; restores fixture-only fields and checks recovery without copying manager logic changing product policy or replaying ASGI errors.,
# ]
async def exercise_session_edges(lane):
    """Inert actual-manager execution; injected fixture state is explicit evidence."""
    from workflowy_mcp import daemon_output, diagnostic_policy
    from windows_fixture_runtime import native_console_placement, native_output_inventory
    owner = daemon_output.current_output_owner()
    rows = []
    await asyncio.to_thread(_request, "GET", "/_u02_session_manager")
    manager = SESSION_STATE["manager"]
    original_max, original_idle = manager.max_sessions, manager.session_idle_timeout
    original_owners = dict(manager._session_owners)
    injected = {"original_max_sessions": original_max, "original_idle_timeout": original_idle,
                "credential_scope": "Injected stored principal mismatch, not two independently issued valid tokens"}
    common = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
              "Mcp-Protocol-Version": "2025-03-26"}
    initialize = {"jsonrpc": "2.0", "id": 20100, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "u02-session-edges", "version": "1"}}}
    try:
        rows.append(await _validation_span(owner, "initialize", "POST", initialize, common, 200))
        session = next(value for key, value in rows[-1]["response"]["headers"].items() if key.lower() == "mcp-session-id")
        headers = {**common, "Mcp-Session-Id": session}
        rows.append(await _validation_span(owner, "initialized", "POST", {
            "jsonrpc": "2.0", "method": "notifications/initialized"}, headers, 202))
        principal = manager._session_owners[session]
        assert isinstance(principal, dict)
        injected["stored_principal"] = principal
        manager._session_owners[session] = {**principal, "client_id": "u02-other-private-principal"}
        try:
            rows.append(await _validation_span(owner, "credential-mismatch", "GET", None, headers, 404))
        finally:
            manager._session_owners[session] = principal
        manager.max_sessions = len(manager._server_instances)
        injected["fixture_max_sessions"] = manager.max_sessions
        try:
            rows.append(await _validation_span(owner, "session-limit", "POST", initialize, common, 503))
        finally:
            manager.max_sessions = original_max
        rows.append(await _validation_span(owner, "recovery-ping", "POST", {
            "jsonrpc": "2.0", "id": 20101, "method": "ping"}, headers, 200))
        manager.session_idle_timeout = 1.0
        try:
            rows.append(await _validation_span(owner, "idle-initialize", "POST", initialize, common, 200))
        finally:
            manager.session_idle_timeout = original_idle
        idle_session = next(value for key, value in rows[-1]["response"]["headers"].items() if key.lower() == "mcp-session-id")
        injected["fixture_idle_seconds"] = 1.0
        injected["idle_session"] = idle_session
        await asyncio.to_thread(owner.drain)
        before, start = diagnostic_policy.output_snapshot(), os.path.getsize(owner.path)
        deadline = time.monotonic() + 10
        while idle_session in manager._server_instances:
            assert time.monotonic() < deadline, "Fixture idle expiry was not observed"
            await asyncio.sleep(0.01)
        await asyncio.to_thread(owner.drain)
        rows.append({"name": "idle-expiry", "start": start, "end": os.path.getsize(owner.path),
            "before": before, "after": diagnostic_policy.output_snapshot(),
            "expected_notice": "Session " + idle_session + " idle timeout\n"})
        rows.append(await _validation_span(owner, "expired-after-idle", "GET", None,
            {**headers, "Mcp-Session-Id": idle_session}, 404))
        rows.append(await _validation_span(owner, "terminate", "DELETE", None, headers, 200))
        injected["original_owners_retained"] = all(manager._session_owners.get(key) == value for key, value in original_owners.items())
        assert injected["original_owners_retained"]
        evidence = {"selection": "session-edges", "pid": os.getpid(), "session_rows": rows,
            "injected": injected, "fields_restored": manager.max_sessions == original_max and manager.session_idle_timeout == original_idle,
            "final": diagnostic_policy.output_snapshot(), "placement": native_console_placement(),
            "inventory": native_output_inventory("session-edges"),
            "scope": "Actual Windows TCP manager with explicit fixture state, not real WSL or independent credential issuance"}
        write_json(lane / f"diagnostic-matrix-{os.getpid()}.json", evidence)
        return {"pid": os.getpid(), "session_rows": len(rows)}
    except BaseException as error:
        write_json(lane / f"diagnostic-matrix-{os.getpid()}.partial.json", {
            "selection": "session-edges", "pid": os.getpid(), "session_rows": rows,
            "injected": injected, "failure": repr(error), "traceback": traceback.format_exc()})
        raise
    finally:
        manager.max_sessions, manager.session_idle_timeout = original_max, original_idle
        for key, value in original_owners.items():
            if key in manager._session_owners:
                manager._session_owners[key] = value


def _verify_access(row, data, status):
    raw, method = data[row["start"]:row["end"]], row["method"]
    assert row["response"]["status"] == status, row["name"]
    success = 200 <= status < 400
    decision = "debug_muted" if success else "emitted"
    template = "http.access.success" if success else "http.access.failure"
    assert counter_delta(row["before"], row["after"], "http.access", template) == {
        key: int(key in {"seen", decision}) for key in COUNTS}, row["name"]
    before = row["before"].get("http_traffic", {}).get(method, {}).get(str(status), 0)
    after = row["after"].get("http_traffic", {}).get(method, {}).get(str(status), 0)
    assert after - before == 1, row["name"]
    access = re.findall(rb"\[uvicorn\.access\]", raw)
    assert len(access) == int(not success), row["name"]
    expected_access = b""
    if not success:
        host, port = row["response"]["client"]
        expected_access = f'{host}:{port} - "{method} {row["path"]} HTTP/1.1" {status}\n'.encode()
        access_line = next(line for line in raw.splitlines(keepends=True) if b"[uvicorn.access]" in line)
        assert _managed_body(access_line, "uvicorn.access") == expected_access, row["name"]
        assert data.count(expected_access) == 1, row["name"]
    return raw, decision, expected_access


def verify_session_edges(evidence, data):
    from windows_launch_graph_fixture import no_console_oracle
    no_console_oracle(evidence["placement"])
    assert evidence["fields_restored"] and evidence["injected"]["original_owners_retained"]
    statuses = {"initialize": 200, "initialized": 202, "credential-mismatch": 404, "session-limit": 503,
                "recovery-ping": 200, "idle-initialize": 200, "expired-after-idle": 404, "terminate": 200}
    assert {row["name"] for row in evidence["session_rows"]} == set(statuses) | {"idle-expiry"}
    assert len(evidence["session_rows"]) == 9
    rows = []
    for row in evidence["session_rows"]:
        notice, source = b"", None
        if row["name"] == "idle-expiry":
            raw, decision, access = data[row["start"]:row["end"]], "emitted", b""
            notice = row["expected_notice"].encode()
            source = "mcp.server.streamable_http_manager.StreamableHTTPSessionManager._serve_opening_request.<locals>.run_server"
        else:
            raw, decision, access = _verify_access(row, data, statuses[row["name"]])
            body = bytes.fromhex(row["response"]["body"]["hex"])
            if row["name"] == "credential-mismatch":
                session = row["request_headers"]["Mcp-Session-Id"]
                notice = ("Rejecting request for session " + session + ": credential does not match the one that created the session\n").encode()
                source = "mcp.server.streamable_http_manager.StreamableHTTPSessionManager._handle_stateful_request"
                assert b"Session not found" in body
            elif row["name"] == "session-limit":
                notice = f'Refusing to open a new session: {evidence["injected"]["fixture_max_sessions"]} sessions are already open\n'.encode()
                source = "mcp.server.streamable_http_manager.StreamableHTTPSessionManager._handle_stateful_request"
                assert b"Too many open sessions" in body
            elif row["name"] == "expired-after-idle":
                notice = ("Rejected request with unknown or expired session ID: " + evidence["injected"]["idle_session"] + "\n").encode()
                source = "mcp.server.streamable_http_manager.StreamableHTTPSessionManager._handle_stateful_request"
                assert b"Session not found" in body
            elif row["name"] == "recovery-ping":
                messages = [json.loads(line[5:]) for line in body.splitlines() if line.startswith(b"data:")]
                assert any(message.get("id") == 20101 and message.get("result") == {} for message in messages)
        if notice:
            line = next(line for line in raw.splitlines(keepends=True) if b"[mcp.server.streamable_http_manager]" in line)
            assert _managed_body(line, "mcp.server.streamable_http_manager") == notice, row["name"]
            assert data.count(notice) == 1
            assert counter_delta(row["before"], row["after"], source, "unattributed") == {
                "seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}, row["name"]
        rows.append({"name": row["name"], "decision": decision, "canonical_window": byte_facts(raw),
            "expected_notice": byte_facts(notice), "expected_access": byte_facts(access),
            "expected_notice_occurrences": int(bool(notice)), "actual_notice_occurrences": data.count(notice) if notice else 0,
            "response": row.get("response")})
    return {"pid": evidence["pid"], "session_rows": rows, "injected": evidence["injected"],
            "cached_prefix": evidence["final"]["file_observation"], "scope": evidence["scope"]}


def verify_asgi(evidence, data):
    """Full exception-object reference bodies and exact retained rejection replies."""
    from windows_launch_graph_fixture import no_console_oracle
    no_console_oracle(evidence["placement"])
    assert {row["name"] for row in evidence["asgi_rows"]} == set(ASGI_KINDS)
    assert len(evidence["asgi_rows"]) == 3
    rows = []
    for row in evidence["asgi_rows"] + evidence["validation_rows"]:
        raw = data[row["start"]:row["end"]]
        status = (200 if row["name"] == "after-start" else 500) if row["name"] in ASGI_KINDS else VALIDATION_STATUS[row["name"]]
        raw, decision, expected_access = _verify_access(row, data, status)
        expected = row.get("expected_body", "").encode("utf-8", "backslashreplace")
        if row["name"] in ASGI_KINDS:
            # There is exactly one whole error body, independent of access order.
            marker = "🗡️ [uvicorn.error] ".encode()
            assert raw.count(marker) == 1
            actual = raw.split(marker, 1)[1]
            # Access may follow the exception on middleware-free implementations.
            following = re.search(rb"\n\[\d{4}-\d\d-\d\d ", actual)
            if following:
                actual = actual[:following.start() + 1]
            assert actual == expected, row["name"]
            assert data.count(expected) == 1, row["name"]
            assert counter_delta(row["before"], row["after"], row["source"], "unattributed") == {
                "seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}
            response = bytes.fromhex(row["response"]["body"]["hex"])
            assert response == (b"U02-ASGI-PARTIAL\n" if row["name"] == "after-start" else b"Internal Server Error")
            assert bool(row["response"].get("incomplete")) == (row["name"] == "after-start")
        else:
            body = bytes.fromhex(row["response"]["body"]["hex"])
            phrases = {"bad-bearer": b"invalid_token", "bad-accept": b"Not Acceptable",
                "bad-media": b"Invalid Content-Type header", "bad-protocol": b"params._meta must be an object",
                "invalid-rpc": b"Validation error"}
            if row["name"] in phrases:
                assert phrases[row["name"]] in body, row["name"]
            if row["name"] == "bad-bearer":
                notice = b"Auth error returned: invalid_token (status=401)\n"
                line = next(line for line in raw.splitlines(keepends=True) if b"[fastmcp.server.auth.middleware]" in line)
                assert _managed_body(line, "fastmcp.server.auth.middleware") == notice
                assert data.count(notice) == 1
                assert counter_delta(row["before"], row["after"],
                    "fastmcp.server.auth.middleware.RequireAuthMiddleware._send_auth_error", "unattributed") == {
                    "seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}
            if row["name"] in {"initialize", "terminate"}:
                key = "mcp.session.created" if row["name"] == "initialize" else "mcp.session.terminated"
                assert counter_delta(row["before"], row["after"], "mcp.session", key) == {
                    "seen": 1, "emitted": 0, "debug_muted": 1, "cut": 0}
        rows.append({"name": row["name"], "status": status, "decision": decision,
            "recorded_fixture_expected_status": row["expected_status"],
            "canonical_window": byte_facts(raw), "expected_exception": byte_facts(expected),
            "expected_access": byte_facts(expected_access),
            "expected_occurrences": int(bool(expected)), "actual_occurrences": data.count(expected) if expected else 0,
            "response": row["response"]})
    assert len(evidence["validation_rows"]) == 7
    assert {row["name"] for row in evidence["validation_rows"]} == {
        "bad-bearer", "initialize", "bad-accept", "bad-media", "bad-protocol", "invalid-rpc", "terminate"}
    return {"pid": evidence["pid"], "asgi_validation_rows": rows,
            "cached_prefix": evidence["final"]["file_observation"], "scope": evidence["scope"]}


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


async def _asyncio_error_rows(owner):
    """Actual callback and unobserved Task errors; never call the hook directly."""
    from asyncio import format_helpers
    import inspect
    from workflowy_mcp.diagnostic_policy import output_snapshot
    loop = asyncio.get_running_loop()
    assert loop.get_exception_handler() is None
    errors, rows = {}, []
    source = "asyncio.base_events.BaseEventLoop.default_exception_handler"
    for kind in ("callback", "task"):
        await asyncio.to_thread(owner.drain)
        before, start = output_snapshot(), os.path.getsize(owner.path)
        if kind == "callback":
            def fail_callback():
                try:
                    raise RuntimeError("U02-ASYNCIO callback 雪 100%")
                except RuntimeError as error:
                    errors[kind] = error
                    raise
            handle = loop.call_soon(fail_callback)
            await asyncio.sleep(0)
            options = {"debug": loop.get_debug()} if "debug" in inspect.signature(format_helpers._format_callback_source).parameters else {}
            message = "Exception in callback " + format_helpers._format_callback_source(
                fail_callback, (), **options) + "\nhandle: " + repr(handle)
            if handle._source_traceback:
                # Fixture defaults are non-debug; preserve an honest explicit
                # scope rather than silently changing the loop's debug setting.
                raise AssertionError("Debug creation traces need their own reference shape")
        else:
            async def fail_task():
                try:
                    raise RuntimeError("U02-ASYNCIO task 雪 100%")
                except RuntimeError as error:
                    errors[kind] = error
                    raise
            task = asyncio.create_task(fail_task(), name="u02-unretrieved-task")
            while not task.done():
                await asyncio.sleep(0)
            assert task._log_traceback
            message = "Task exception was never retrieved\nfuture: " + repr(task)
            del task  # The actual Task destructor invokes the unchanged hook.
        await asyncio.to_thread(owner.drain)
        expected = message + "\n" + "".join(traceback.format_exception(errors.pop(kind))).rstrip("\n")
        rows.append({"name": "asyncio." + kind, "token": "U02-ASYNCIO " + kind,
            "body": expected, "render": "managed timestamp", "component": "asyncio",
            "source": source, "template": "unattributed", "decision": "emitted",
            "default_handler_unchanged": loop.get_exception_handler() is None,
            "start": start, "end": os.path.getsize(owner.path), "before": before, "after": output_snapshot()})
    return rows


# @beacon[
#   id=windows-diagnostics@asyncio-errors,
#   role=exercise_asyncio: actual callback and unobserved Task exception entry,
#   slice_labels=ra-logging,nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Runs an actually failing scheduled callback and unobserved Task through the unchanged default asyncio handler; derives complete reference bodies from the actual handle/task and exception objects with no direct hook invocation or logging interception.,
# ]
async def exercise_asyncio(lane):
    from workflowy_mcp import daemon_output, diagnostic_policy
    from windows_fixture_runtime import native_console_placement, native_output_inventory
    rows = await _asyncio_error_rows(daemon_output.current_output_owner())
    evidence = {"selection": "asyncio-errors", "pid": os.getpid(), "rows": rows, "http_rows": [],
        "libraries": {}, "library_origins": {}, "placement": native_console_placement(),
        "inventory": native_output_inventory("asyncio-errors"), "final": diagnostic_policy.output_snapshot(),
        "scope": "Actual Windows callback/Task errors on the ordinary non-debug loop; not every asyncio or WSL route"}
    write_json(lane / f"diagnostic-matrix-{os.getpid()}.json", evidence)
    return {"pid": os.getpid(), "asyncio_error_rows": len(rows)}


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
#   comment=Checks whole authored logger default-hook/emergency callback/Task ASGI/validation manager session-edge or independently issued credential bodies raw LFs silent decisions restoration and HTTP provenance without turning selected native fixtures into real WSL installed or exhaustive producer proof.,
# ]
def verify(root, target, data):
    from windows_launch_graph_fixture import no_console_oracle
    evidence = json.loads((root / f"diagnostic-matrix-{target['pid']}.json").read_text())
    assert evidence["pid"] == target["pid"]
    if evidence.get("selection") == "asgi-errors":
        return verify_asgi(evidence, data)
    if evidence.get("selection") == "session-edges":
        return verify_session_edges(evidence, data)
    if evidence.get("selection") == "credentials":
        return verify_credentials(evidence, data)
    no_console_oracle(evidence["placement"])
    hooks = evidence.get("selection") == "error-hooks"
    asynchronous = evidence.get("selection") == "asyncio-errors"
    names = ({"asyncio.callback", "asyncio.task"} if asynchronous else {"hooks." + kind for kind in ERROR_HOOK_KINDS} if hooks else
        {label + "." + kind + "." + mode for label in ("server", "client")
         for kind in LOGGER_KINDS for mode in ("info", "debug")} |
        {"library." + kind for kind in LIBRARY_KINDS})
    assert len(evidence["rows"]) == len(names) and {row["name"] for row in evidence["rows"]} == names
    required_origins = {} if hooks or asynchronous else REQUIRED_ORIGINS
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
        if asynchronous:
            assert row["default_handler_unchanged"]
        rows.append({"name": row["name"], "decision": row["decision"], "source": row["source"],
                     "template": row["template"], "expected_body": byte_facts(expected), "actual_whole": byte_facts(raw),
                     "expected_occurrences": int(bool(expected)), "actual_occurrences": occurrences})
    assert len(rows) == (2 if asynchronous else 3 if hooks else 57)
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
    assert len(http_rows) == (0 if hooks or asynchronous else 13)
    return {"pid": target["pid"], "logger_rows": rows, "http_rows": http_rows,
            "libraries": evidence["libraries"], "library_origins": evidence["library_origins"],
            "cached_prefix": evidence["final"]["file_observation"], "scope": evidence["scope"]}
