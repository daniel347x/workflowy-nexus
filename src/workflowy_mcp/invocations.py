"""Logical-call receipts, separate from upstream write intent or replay.

Lookup is outside lifecycle admission. Only the admitted inner body publishes
an answer, and it joins the durable write before releasing its work token.
Running ownership is process-local; disk contains terminal receipts only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import UUID

from fastmcp.exceptions import DisabledError, FastMCPError, NotFoundError
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import ToolResult
from mcp_types import CallToolResult, TextContent

from .coherence.durable_io import atomic_write_json_durable
from .daemon_lifecycle import DaemonCallError, active_lifecycle, merge_result_metadata
from .mcp_api_registry import _READ_SAFE_EFFECTS

INVOCATION_META_KEY = "workflowy-nexus/invocation"
_ID_RE = re.compile(r"nxi1-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")
_logger = logging.getLogger(__name__)
_receipt_context: ContextVar[_Invocation | None] = ContextVar("nexus_receipt", default=None)
_executing_id: ContextVar[str | None] = ContextVar("nexus_invocation_id", default=None)


def current_invocation_id() -> str | None:
    """Origin of a generic-job submission, not an inherited dispatch key."""
    return _executing_id.get()


def storage_identity() -> tuple[Path, str, str]:
    """Use the writer guard's jobs root/account and the daemon incarnation."""
    from .carto_job_governance import derive_account_scope_id, get_jobs_root
    from .config import get_server_config
    from .daemon_identity import installed_identity

    api = get_server_config().get_api_config()
    scope = derive_account_scope_id(api.base_url, api.api_key.get_secret_value())
    controller = active_lifecycle()
    identity = controller.identity if controller is not None else installed_identity()
    return get_jobs_root(), scope, identity.instance_id


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def joined_durable_write(path: Path, record: dict[str, Any]) -> None:
    """Cancellation waits for its own disk write, never a detached late replace."""
    writer = asyncio.create_task(asyncio.to_thread(atomic_write_json_durable, path, record))
    cancelled = False
    while not writer.done():
        try:
            await asyncio.shield(writer)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    try:
        writer.result()
    finally:
        if cancelled:
            raise asyncio.CancelledError


def _wire(result: ToolResult) -> CallToolResult:
    converted = result.to_mcp_result()
    if isinstance(converted, CallToolResult):
        return converted
    return CallToolResult(content=result.content, structured_content=result.structured_content,
                          is_error=result.is_error, _meta=result.meta)


def _completed(result: ToolResult, invocation_id: str, *, replayed: bool, retained: bool) -> ToolResult:
    wire = merge_result_metadata(_wire(result), INVOCATION_META_KEY, {
        "protocol": 1, "invocation_id": invocation_id, "state": "completed",
        "replayed": replayed, "retained": retained,
    })
    return ToolResult.from_mcp_result(wire)


def _unknown(invocation_id: str, reason: str | None = None) -> ToolResult:
    error = {
        "code": "upstream_outcome_unknown",
        "message": "No conclusive receipt is available for this invocation. Read back the affected state before deciding whether to issue a new call.",
        "retryable": False, "outcome": "unknown", "invocation_id": invocation_id,
        "recovery": "read_back_before_retry",
    }
    if reason is not None:
        error["reason"] = reason
    return DaemonCallError(error).tool_result()


def _conflict(invocation_id: str) -> ToolResult:
    return DaemonCallError({
        "code": "invocation_key_conflict",
        "message": "This invocation key already names a different call. The conflicting request was not dispatched.",
        "retryable": False, "outcome": "not_sent", "invocation_id": invocation_id,
    }).tool_result()


def _keyed_refusal(result: ToolResult, invocation_id: str) -> ToolResult | None:
    error = (result.structured_content or {}).get("error")
    if not isinstance(error, dict) or error.get("code") != "restarting":
        return None
    payload = {**result.structured_content, "error": {**error, "invocation_id": invocation_id}}
    return ToolResult(is_error=True, structured_content=payload,
                      content=[TextContent(type="text", text=json.dumps(payload))], meta=result.meta)


def _strip(arguments: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Strip only the carrier; do not normalize a tool's semantic values."""
    params = arguments.get("params")
    is_string = isinstance(params, str)
    if is_string:
        try:
            params = json.loads(params)
        except (ValueError, TypeError):
            return arguments, None
    if not isinstance(params, dict) or "_nexus" not in params:
        return arguments, None
    carrier = params["_nexus"]
    if (not isinstance(carrier, dict) or type(carrier.get("protocol")) is not int
            or carrier["protocol"] != 1 or carrier.get("intent") not in ("invoke", "recover")
            or not isinstance(carrier.get("invocation_id"), str)
            or not _ID_RE.fullmatch(carrier["invocation_id"])):
        raise ValueError("params._nexus requires protocol:1, a canonical nxi1-UUIDv4 invocation_id, and intent:invoke|recover")
    # The regex enforces lexical canonicality; UUID checks its version too.
    if UUID(carrier["invocation_id"][5:]).version != 4:
        raise ValueError("params._nexus.invocation_id must be a UUIDv4")
    stripped = {**arguments}
    remaining = {key: value for key, value in params.items() if key != "_nexus"}
    if remaining:
        stripped["params"] = json.dumps(remaining, ensure_ascii=False) if is_string else remaining
    else:
        stripped.pop("params", None)
    return stripped, carrier


def invocation_fingerprint(family: str, arguments: dict[str, Any]) -> str:
    """Sorted semantic JSON; string/object params compare as the same values."""
    semantic = {key: value for key, value in arguments.items() if key != "verb"}
    if isinstance(semantic.get("params"), str):
        try:
            semantic["params"] = json.loads(semantic["params"])
        except ValueError:
            pass
    return json.dumps({"family": family, "verb": arguments.get("verb"), "arguments": semantic},
                      sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def is_read_safe(family: str, arguments: dict[str, Any]) -> bool:
    """Classify the resolved verb by the registry, never by a family whitelist."""
    from . import server

    registry = getattr(server, family.upper() + "_REGISTRY", None)
    if registry is None:
        return False
    verb = arguments.get("verb")
    if family == "glimpse" and (verb is None or isinstance(verb, str) and not verb.strip()):
        verb = "run"
    if isinstance(verb, str) and verb.strip() in ("describe", f"{family}.describe"):
        return True
    spec = registry.resolve(verb)
    return spec is not None and set(spec.side_effects) <= _READ_SAFE_EFFECTS


# @beacon[
#   id=invocations@InvocationAdvertisementMiddleware,
#   slice_labels=nexus--mcp-api,nexus-loading-flow,
#   kind=ast,
#   comment=Initialize alone advertises invocation protocol 1; the public role installs this metadata-only base with no reservations store or receipt writes. Modern discover retains its inherited pass-through.,
# ]
class InvocationAdvertisementMiddleware(Middleware):
    async def on_initialize(self, context, call_next):
        return merge_result_metadata(await call_next(context), INVOCATION_META_KEY, {"protocol": 1})


# @beacon[
#   id=invocations@store,
#   role=InvocationStore: exact-path terminal receipt storage,
#   slice_labels=nexus--mcp-api,
#   kind=ast,
#   comment=Reads one keyed receipt on demand and durably publishes its complete wire answer off-loop; no preload scan expiry or upstream intent record.,
# ]
class InvocationStore:
    def __init__(self, jobs_root: Path, account_scope: str, instance_id: str):
        self.directory = Path(jobs_root) / ".invocations" / account_scope
        self.instance_id = instance_id

    def path(self, invocation_id: str) -> Path:
        return self.directory / f"{invocation_id}.json"

    # @beacon[
    #   id=invocations@InvocationStore.lookup,
    #   role=InvocationStore.lookup: one terminal receipt read,
    #   slice_labels=nexus--mcp-api,
    #   kind=ast,
    #   comment=Reads and validates only the requested receipt off-loop; absence is distinct from corruption and no index directory scan or input-file read is used.,
    # ]
    async def lookup(self, invocation_id: str) -> dict[str, Any] | None:
        def read():
            try:
                record = json.loads(self.path(invocation_id).read_text(encoding="utf-8"))
            except FileNotFoundError:
                return None
            if (record.get("protocol") != 1 or record.get("invocation_id") != invocation_id
                    or not isinstance(record.get("fingerprint"), str)):
                raise ValueError("invalid invocation receipt")
            if record.get("classification") != "receipt_expired":
                CallToolResult.model_validate(record["result"])
            return record
        return await asyncio.to_thread(read)

    # @beacon[
    #   id=invocations@InvocationStore.retain,
    #   role=InvocationStore.retain: durable full-answer publication,
    #   slice_labels=nexus--mcp-api,
    #   kind=ast,
    #   comment=Writes the full terminal CallToolResult with identity fingerprint and timestamps through the joined durable writer before admitted work releases; no running or SENT record is created.,
    # ]
    async def retain(self, invocation: _Invocation, result: ToolResult) -> None:
        record = {
            "protocol": 1, "invocation_id": invocation.invocation_id,
            "fingerprint": invocation.fingerprint, "family": invocation.family, "verb": invocation.verb,
            "instance_id": self.instance_id, "started_at": invocation.started_at, "finished_at": _now(),
            "classification": "error" if result.is_error else "completed",
            "result": _wire(result).model_dump(mode="json", by_alias=True, exclude_none=True),
        }
        await joined_durable_write(self.path(invocation.invocation_id), record)


@dataclass
class _Invocation:
    invocation_id: str
    fingerprint: str
    family: str
    verb: Any
    started_at: str
    future: asyncio.Future
    store: InvocationStore
    retained: bool = False
    entered: bool = False


# @beacon[
#   id=invocations@lookup,
#   role=InvocationLookupMiddleware: strip keys and single-flight before admission,
#   slice_labels=nexus--mcp-api,nexus-loading-flow,
#   kind=ast,
#   comment=Inherits initialize-only invocation advertisement and keeps execution-only receipt authority. Tool calls strip the key carrier before validation; exact-path receipts joins conflicts and recover misses bypass admission while refused reservations remain reusable.,
# ]
class InvocationLookupMiddleware(InvocationAdvertisementMiddleware):
    def __init__(self, store: InvocationStore | None = None, *, read_safe: Callable = is_read_safe):
        self._store = store
        self._read_safe = read_safe
        self._invocations: dict[str, _Invocation] = {}

    @property
    def store(self) -> InvocationStore:
        if self._store is None:
            self._store = InvocationStore(*storage_identity())
        return self._store

    async def _existing(self, invocation: _Invocation, fingerprint: str) -> ToolResult:
        if invocation.fingerprint != fingerprint:
            return _conflict(invocation.invocation_id)
        if invocation.future.done() and not invocation.retained:
            return _unknown(invocation.invocation_id)
        result = await asyncio.shield(invocation.future)
        # Admission refusals are not completed invocations.
        error = (result.structured_content or {}).get("error")
        if isinstance(error, dict) and error.get("code") in ("restarting", "upstream_outcome_unknown"):
            return result
        return _completed(result, invocation.invocation_id, replayed=True, retained=invocation.retained)

    async def on_call_tool(self, context, call_next):
        arguments, carrier = _strip(context.message.arguments or {})
        if carrier is None:
            # A nested internal dispatch must not use an enclosing receipt.
            token = _receipt_context.set(None)
            origin = _executing_id.set(None)
            try:
                return await call_next(context)
            finally:
                _executing_id.reset(origin)
                _receipt_context.reset(token)
        context = context.copy(message=context.message.model_copy(update={"arguments": arguments}))
        if self._read_safe(context.message.name, arguments):
            token = _receipt_context.set(None)
            origin = _executing_id.set(None)
            try:
                result = await call_next(context)
                return _keyed_refusal(result, carrier["invocation_id"]) or result
            finally:
                _executing_id.reset(origin)
                _receipt_context.reset(token)

        key = carrier["invocation_id"]
        fingerprint = invocation_fingerprint(context.message.name, arguments)
        existing = self._invocations.get(key)
        if existing is not None:
            return await self._existing(existing, fingerprint)
        try:
            record = await self.store.lookup(key)
        except Exception:
            existing = self._invocations.get(key)
            if existing is not None:
                return await self._existing(existing, fingerprint)
            _logger.exception("Cannot read invocation receipt %s", key)
            return _unknown(key)
        # Another request can reserve while the exact-path disk read yields.
        existing = self._invocations.get(key)
        if existing is not None:
            return await self._existing(existing, fingerprint)
        if record is not None:
            if record["fingerprint"] != fingerprint:
                return _conflict(key)
            if record.get("classification") == "receipt_expired":
                return _unknown(key, "receipt_expired")
            result = ToolResult.from_mcp_result(CallToolResult.model_validate(record["result"]))
            return _completed(result, key, replayed=True, retained=True)
        if carrier["intent"] == "recover":
            return _unknown(key, "not_found")
        # Final check and reservation are synchronous on the owning loop.
        invocation = _Invocation(key, fingerprint, context.message.name, arguments.get("verb"),
                                 _now(), asyncio.get_running_loop().create_future(), self.store)
        self._invocations[key] = invocation
        token = _receipt_context.set(invocation)
        try:
            result = await call_next(context)
            refusal = _keyed_refusal(result, key) if not invocation.entered else None
            if refusal is not None:
                result = refusal
                del self._invocations[key]
                invocation.future.set_result(result)
            return result
        except asyncio.CancelledError:
            # N06's admitted task, including retention, still owns the future.
            raise
        except Exception:
            if not invocation.future.done():
                invocation.future.set_result(_unknown(key))
            raise
        finally:
            _receipt_context.reset(token)


def _exception_result(exc: Exception, family: str) -> ToolResult:
    """Match FastMCP's wire handler after its core has masked tool errors."""
    if isinstance(exc, DaemonCallError):
        return exc.tool_result()
    if isinstance(exc, (DisabledError, NotFoundError)):
        text = f"Unknown tool: {family!r}"
    elif isinstance(exc, FastMCPError):
        text = str(exc)
    else:
        raise exc
    return ToolResult(content=[TextContent(type="text", text=text)], is_error=True)


# @beacon[
#   id=invocations@retention,
#   role=InvocationRetentionMiddleware: terminal publication inside admitted work,
#   slice_labels=nexus--mcp-api,nexus-loading-flow,
#   kind=ast,
#   comment=Retains the full final wire answer including FastMCP errors before the admitted body returns; a failed durable write preserves the first reply but subsequent lookups are unknown and never re-execute.,
# ]
class InvocationRetentionMiddleware(Middleware):
    async def on_call_tool(self, context, call_next):
        invocation = _receipt_context.get()
        if invocation is None:
            return await call_next(context)
        invocation.entered = True
        token = _receipt_context.set(None)
        origin = _executing_id.set(invocation.invocation_id)
        try:
            try:
                result = await call_next(context)
            except Exception as exc:
                result = _exception_result(exc, invocation.family)
            result = _completed(result, invocation.invocation_id, replayed=False, retained=True)
            try:
                await invocation.store.retain(invocation, result)
                invocation.retained = True
            except Exception:
                _logger.exception("Cannot retain invocation receipt %s", invocation.invocation_id)
                result = _completed(result, invocation.invocation_id, replayed=False, retained=False)
            invocation.future.set_result(result)
            return result
        finally:
            if not invocation.future.done():
                invocation.future.set_result(_unknown(invocation.invocation_id))
            _executing_id.reset(origin)
            _receipt_context.reset(token)
