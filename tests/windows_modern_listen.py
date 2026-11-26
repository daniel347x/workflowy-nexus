"""Test-only protocol replay of the Claude Code 2026-07-28 listen cohort.

This module is a replay client, not an actual Claude model session: it starts
no model turn, calls no tool and performs no Claude Code authentication. It
speaks the modern MCP wire a Claude Code 2.1.330 build uses against the daemon:
one ``server/discover`` POST, then one ``subscriptions/listen`` POST per stream,
whose SSE response is the notification stream. A planned restart can then be
judged on how the daemon ends those retained streams, not on any legacy GET.

The retained cohort is the whole load; nothing here polls, retries or sends a
DELETE. Modern requests carry no legacy session id.
"""
from __future__ import annotations

import asyncio
import codecs
import json
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from mcp.shared.subscriptions import SUBSCRIPTION_ID_META_KEY
from mcp_types import (
    CLIENT_CAPABILITIES_META_KEY,
    CLIENT_INFO_META_KEY,
    PROTOCOL_VERSION_META_KEY,
    SubscriptionsAcknowledgedNotification,
    SubscriptionsListenResult,
)
from pydantic import ValidationError


PROTOCOL_VERSION = "2026-07-28"
ACCEPT = "application/json, text/event-stream"
CLIENT_INFO = {"name": "claude-code protocol replay", "version": "2.1.330"}

CONNECT_BUDGET_SECONDS = 5.0
WRITE_BUDGET_SECONDS = 5.0
POOL_BUDGET_SECONDS = 10.0
DISCOVER_READ_BUDGET_SECONDS = 10.0
SETUP_BUDGET_SECONDS = 10.0
# Finite test-only setup guards. A retained listen itself has no read timeout.


def _request_meta() -> dict[str, Any]:
    """The per-request 2026-07-28 envelope every replayed request carries."""
    return {
        PROTOCOL_VERSION_META_KEY: PROTOCOL_VERSION,
        CLIENT_CAPABILITIES_META_KEY: {},
        CLIENT_INFO_META_KEY: dict(CLIENT_INFO),
    }


def _private_cohort_url(url: str) -> str:
    """Refuse the live daemon's ports: a cohort this size belongs on a private peer."""
    parsed = urlsplit(url)
    if parsed.scheme != "http" or not parsed.hostname or parsed.port is None or parsed.port in (8765, 8766):
        raise ValueError("ModernListenCohort requires an explicit private http port, never live 8765 or 8766")
    return url


def _result_meta(result: Any) -> dict[str, Any]:
    """A result's ``_meta`` mapping, or an empty mapping for a malformed one."""
    meta = result.get("_meta") if isinstance(result, dict) else None
    return meta if isinstance(meta, dict) else {}


class _SseParser:
    """Incremental SSE parser: comments, fields and multi-line data for one response.

    Splits on CRLF, LF or CR even when a chunk boundary falls inside the
    terminator, and joins the ``data:`` lines of one event with newlines. A
    comment line never becomes a frame, so keepalive pings cannot be mistaken
    for a JSON-RPC message.
    """

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._buffer = ""
        self._data: list[str] = []
        self._event: str | None = None
        self.comment_lines = 0
        self.last_comment: str | None = None
        self.data_frames = 0

    def feed(self, chunk: bytes) -> list[dict[str, Any]]:
        """Consume one received chunk and return the complete data frames."""
        self._buffer += self._decoder.decode(chunk)
        frames: list[dict[str, Any]] = []
        while (line := self._take_line(final=False)) is not None:
            frame = self._consume(line)
            if frame is not None:
                frames.append(frame)
        return frames

    def finish(self) -> list[dict[str, Any]]:
        """Flush the decoder and any unterminated final frame at EOF."""
        self._buffer += self._decoder.decode(b"", final=True)
        if self._buffer:
            self._buffer += "\n"
        frames: list[dict[str, Any]] = []
        while (line := self._take_line(final=True)) is not None:
            frame = self._consume(line)
            if frame is not None:
                frames.append(frame)
        frame = self._consume("")
        if frame is not None:
            frames.append(frame)
        return frames

    def _take_line(self, final: bool) -> str | None:
        for index, char in enumerate(self._buffer):
            if char == "\n":
                line, self._buffer = self._buffer[:index], self._buffer[index + 1:]
                return line
            if char != "\r":
                continue
            if index + 1 == len(self._buffer) and not final:
                return None
            skip = 2 if self._buffer[index + 1:index + 2] == "\n" else 1
            line, self._buffer = self._buffer[:index], self._buffer[index + skip:]
            return line
        if final and self._buffer:
            line, self._buffer = self._buffer, ""
            return line
        return None

    def _consume(self, line: str) -> dict[str, Any] | None:
        if not line:
            if not self._data:
                self._event = None
                return None
            payload = "\n".join(self._data)
            event, self._event, self._data = self._event, None, []
            self.data_frames += 1
            return {"event": event, "data": payload}
        if line.startswith(":"):
            self.comment_lines += 1
            self.last_comment = line[1:].strip()
            return None
        field, separator, value = line.partition(":")
        if separator and value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data.append(value)
        elif field == "event":
            self._event = value
        return None


def _natural_end(listen: dict[str, Any]) -> bool:
    """The one accepted end: ack, SDK listen result for this id, matching meta, clean EOF."""
    ack = listen["acknowledgment"]
    final = listen["final_result"]
    return bool(
        listen["eof"]
        and not listen["reader_error"]
        and not listen["cancelled_by_cleanup"]
        and ack is not None
        and ack["sdk_notification_valid"]
        and ack["matches_request_id"]
        and ack["first_frame"]
        and final is not None
        and not final["is_error"]
        and final["id"] == listen["id"]
        and final["sdk_result_valid"]
        and final["result_type"] == "complete"
        and final["after_acknowledgment"]
        and final["matches_acknowledgment"]
    )


def _complete_reply(response: httpx.Response) -> dict[str, Any] | None:
    """Decode one complete discover reply, JSON or SSE, into its JSON-RPC message."""
    content_type = response.headers.get("content-type") or ""
    if content_type.startswith("text/event-stream"):
        parser = _SseParser()
        frames = parser.feed(response.content) + parser.finish()
        for frame in frames:
            try:
                message = json.loads(frame["data"])
            except ValueError:
                continue
            if isinstance(message, dict) and "id" in message and ("result" in message or "error" in message):
                return message
        return None
    try:
        message = response.json()
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


# @beacon[
#   id=windows-modern-listen@modern-listen-cohort,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Replays an acknowledgment-gated Claude Code shaped 2026-07-28 discover plus listen cohort on one owned client; a protocol replay only, never a model turn. Each stream retains its exact SDK final result and matching subscription id before clean EOF; caller cleanup never supplies a successful graceful end.,
# ]
class ModernListenCohort:
    """A fixed-size retained ``subscriptions/listen`` cohort for a planned restart.

    Protocol replay only: request shapes follow Claude Code 2.1.330's modern
    wire, but no Claude model session, model turn or tool call exists. Each
    replay sends ``server/discover`` and then ``subscriptions/listen``, keeps
    the listen response open and consumes its SSE frames on one owned reader
    task. The HTTP client is never closed during product shutdown; only
    caller-directed ``close()`` performs client cleanup; server closure ends
    responses naturally. Nothing here sends a legacy DELETE.
    """

    def __init__(self, url: str, token: str, *, size: int = 32,
                 label: str = "Claude Code 2.1.330 protocol replay") -> None:
        if size < 1:
            raise ValueError("ModernListenCohort needs at least one retained stream")
        if not token:
            raise ValueError("ModernListenCohort needs the caller's bearer token")
        self.url = _private_cohort_url(url)
        self._token = token
        self.size = int(size)
        self.label = label
        self._client: httpx.AsyncClient | None = None
        self._closed = False
        self._started: float | None = None
        self._ack_events = [asyncio.Event() for _ in range(self.size)]
        self._tasks: list[asyncio.Task | None] = [None] * self.size
        self.record: dict[str, Any] = {
            "label": label,
            "kind": "protocol replay of the Claude Code 2026-07-28 subscriptions/listen cohort",
            "actual_claude_session": False,
            "model_turn": False,
            "protocol_version": PROTOCOL_VERSION,
            "url": self.url,
            "size": self.size,
            "request_meta": _request_meta(),
            "request_headers": [
                "Authorization: Bearer <token not recorded>",
                "Accept: " + ACCEPT,
                "MCP-Protocol-Version: " + PROTOCOL_VERSION,
                "Mcp-Method: <server/discover, then subscriptions/listen>",
            ],
            "streams": [
                {
                    "index": index,
                    "discover": {
                        "sent": False,
                        "id": 2 * index + 1,
                        "status": None,
                        "content_type": None,
                        "reply_id": None,
                        "result_type": None,
                        "supported_versions": None,
                        "server": None,
                    },
                    "listen": {
                        "index": index,
                        "id": 2 * index + 2,
                        "status": None,
                        "content_type": None,
                        "acknowledgment": None,
                        "final_result": None,
                        "data_frames": 0,
                        "comment_lines": 0,
                        "other_frames": [],
                        "unparsed_frames": 0,
                        "eof": False,
                        "eof_after_final": False,
                        "natural_end": False,
                        "reader_error": None,
                        "cancelled_by_cleanup": False,
                    },
                }
                for index in range(self.size)
            ],
            "counts": {},
            "opened": False,
            "open_seconds": None,
            "finished": False,
            "observation_seconds": None,
            "pending_streams": [],
            "cleanup_preceded_graceful_end": None,
            "cleanup_open_streams": [],
            "closed": False,
            "close_seconds": None,
        }
        self._counts()

    async def open(self) -> "ModernListenCohort":
        """Open every replay and return only once every listen was acknowledged."""
        if self._closed:
            raise RuntimeError("ModernListenCohort is closed; build a new cohort")
        if self._client is not None:
            raise RuntimeError("ModernListenCohort.open() is one-shot; build a new cohort")
        self._started = time.monotonic()
        self.record["started_at"] = time.time()
        self._client = httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(
                connect=CONNECT_BUDGET_SECONDS,
                read=None,
                write=WRITE_BUDGET_SECONDS,
                pool=POOL_BUDGET_SECONDS,
            ),
            limits=httpx.Limits(
                max_connections=2 * self.size + 8,
                max_keepalive_connections=self.size,
            ),
        )
        try:
            outcomes = await asyncio.gather(
                *(self._replay(stream) for stream in self.record["streams"]),
                return_exceptions=True,
            )
            failures = [
                {"index": stream["index"], "error": f"{type(outcome).__name__}: {outcome}"}
                for stream, outcome in zip(self.record["streams"], outcomes)
                if isinstance(outcome, BaseException)
            ]
            if failures:
                self.record["open_failures"] = failures
                raise AssertionError(
                    f"{len(failures)} of {self.size} modern replays failed before a retained listen:"
                    f" {failures[0]['error']}"
                )
            await self._await_acknowledgments()
        except Exception as error:
            self.record["open_error"] = f"{type(error).__name__}: {error}"
            try:
                await self.close()
            except Exception as close_error:
                self.record["open_cleanup_error"] = f"{type(close_error).__name__}: {close_error}"
            raise
        self.record["opened"] = True
        self.record["open_seconds"] = self._elapsed()
        self._counts()
        return self

    async def wait_finished(self, budget: float = 5) -> dict[str, Any]:
        """Observe every retained stream to its natural end within a test budget.

        A failed assertion never cancels an unfinished reader: the pending
        streams stay live in ``.record`` so a sensitivity arm can witness them
        before its own ordinary cleanup calls ``close()``.
        """
        if not self.record["opened"] or len([task for task in self._tasks if task is not None]) != self.size:
            raise RuntimeError("ModernListenCohort.wait_finished() requires a completed open()")
        started = time.monotonic()
        tasks = [task for task in self._tasks if task is not None]
        _, pending = await asyncio.wait(tasks, timeout=budget)
        index_by_task = {
            task: stream["index"]
            for stream, task in zip(self.record["streams"], self._tasks) if task is not None
        }
        self.record["observation_seconds"] = round(time.monotonic() - started, 6)
        self.record["pending_streams"] = sorted(index_by_task[task] for task in pending)
        self._retrieve_task_errors()
        self._counts()
        if pending:
            self.record["finished"] = False
            raise AssertionError(
                f"{len(pending)} of {self.size} retained listens were still open after {budget}s;"
                " their readers keep running for the sensitivity arm to inspect"
            )
        failures = [row["index"] for row in self.record["streams"] if not row["listen"]["natural_end"]]
        if failures:
            self.record["finished"] = False
            raise AssertionError(
                f"{len(failures)} of {self.size} retained listens ended without the graceful final result"
                f" and EOF: {failures[:8]}"
            )
        self.record["finished"] = True
        self.record["finish_seconds"] = self._elapsed()
        return self.record

    async def close(self) -> dict[str, Any]:
        """Caller-directed cleanup; safe twice and never sends a legacy DELETE.

        Cancels any unfinished reader, awaits it and closes the owned HTTP
        client. Records whether any stream's graceful end had not completed
        when this cleanup began.
        """
        if self._closed:
            return self.record
        self._closed = True
        started = time.monotonic()
        listens = [row["listen"] for row in self.record["streams"]]
        self.record["cleanup_preceded_graceful_end"] = any(not row["natural_end"] for row in listens)
        self.record["cleanup_open_streams"] = [
            row["index"] for row in listens
            if not row["eof"] and not row["reader_error"] and not row["cancelled_by_cleanup"]
        ]
        for task in self._tasks:
            if task is not None and not task.done():
                task.cancel()
        if any(task is not None for task in self._tasks):
            await asyncio.gather(*(task for task in self._tasks if task is not None), return_exceptions=True)
        self._retrieve_task_errors()
        if self._client is not None:
            client, self._client = self._client, None
            try:
                await client.aclose()
            except Exception as error:
                self.record["close_error"] = f"{type(error).__name__}: {error}"
        self.record["closed"] = True
        self.record["closed_at"] = time.time()
        self.record["close_seconds"] = round(time.monotonic() - started, 6)
        self._counts()
        return self.record

    def _headers(self, method: str) -> dict[str, str]:
        """One modern request's headers: bearer, both accepts, version and method routing."""
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": ACCEPT,
            "Content-Type": "application/json",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
            "Mcp-Method": method,
        }

    def _timeout(self, read: float | None) -> httpx.Timeout:
        return httpx.Timeout(
            connect=CONNECT_BUDGET_SECONDS,
            read=read,
            write=WRITE_BUDGET_SECONDS,
            pool=POOL_BUDGET_SECONDS,
        )

    async def _replay(self, stream: dict[str, Any]) -> None:
        """One replay: discover first, then a retained listen response and its reader."""
        assert self._client is not None
        discover, listen = stream["discover"], stream["listen"]
        discover["sent"] = True
        request = self._client.build_request(
            "POST", self.url,
            json={
                "jsonrpc": "2.0",
                "id": discover["id"],
                "method": "server/discover",
                "params": {"_meta": _request_meta()},
            },
            headers=self._headers("server/discover"),
            timeout=self._timeout(DISCOVER_READ_BUDGET_SECONDS),
        )
        response = await self._client.send(request)
        try:
            discover["status"] = response.status_code
            discover["content_type"] = response.headers.get("content-type")
            reply = _complete_reply(response)
        finally:
            await response.aclose()
        if reply is not None:
            discover["reply_id"] = reply.get("id")
            result = reply.get("result")
            if isinstance(result, dict):
                discover["result_type"] = result.get("resultType")
                discover["supported_versions"] = result.get("supportedVersions")
                server = _result_meta(result).get("io.modelcontextprotocol/serverInfo")
                discover["server"] = server if isinstance(server, dict) else None
            elif "error" in reply:
                discover["error"] = reply.get("error")
        if response.status_code != 200 or not isinstance(reply, dict) or not isinstance(reply.get("result"), dict):
            raise AssertionError(
                f"replay {stream['index']}: server/discover did not return a result ({response.status_code})"
            )

        request = self._client.build_request(
            "POST", self.url,
            json={
                "jsonrpc": "2.0",
                "id": listen["id"],
                "method": "subscriptions/listen",
                "params": {"_meta": _request_meta(), "notifications": {"toolsListChanged": True}},
            },
            headers=self._headers("subscriptions/listen"),
            timeout=self._timeout(None),
        )
        response = await self._client.send(request, stream=True)
        listen["status"] = response.status_code
        listen["content_type"] = response.headers.get("content-type")
        if response.status_code != 200 or not (listen["content_type"] or "").startswith("text/event-stream"):
            body = (await response.aread()).decode("utf-8", "replace")
            await response.aclose()
            listen["rejected_body"] = body[:500]
            raise AssertionError(
                f"replay {stream['index']}: subscriptions/listen was not retained as SSE"
                f" ({response.status_code})"
            )
        self._tasks[stream["index"]] = asyncio.create_task(
            self._read(stream, response), name=f"modern-listen-reader-{stream['index']}"
        )

    async def _await_acknowledgments(self) -> None:
        """Wait for every acknowledgment under a finite guard, then require each one."""
        expired = False
        try:
            await asyncio.wait_for(
                asyncio.gather(*(event.wait() for event in self._ack_events)),
                timeout=SETUP_BUDGET_SECONDS,
            )
        except asyncio.TimeoutError:
            expired = True
        missing = [row["index"] for row in self.record["streams"] if row["listen"]["acknowledgment"] is None]
        if missing:
            self.record["ack_wait_expired"] = expired
            self.record["missing_acknowledgments"] = missing
            raise AssertionError(
                f"{len(missing)} of {self.size} retained listens produced no"
                " notifications/subscriptions/acknowledged"
            )

    async def _read(self, stream: dict[str, Any], response: httpx.Response) -> None:
        """Consume one retained SSE response until EOF or error; never close it early."""
        listen = stream["listen"]
        parser = _SseParser()
        frame_number = 0
        try:
            async for chunk in response.aiter_bytes():
                for frame in parser.feed(chunk):
                    frame_number += 1
                    self._frame(listen, frame, frame_number)
        except asyncio.CancelledError:
            listen["cancelled_by_cleanup"] = True
            raise
        except BaseException as error:
            listen["reader_error"] = f"{type(error).__name__}: {error}"
            raise
        else:
            for frame in parser.finish():
                frame_number += 1
                self._frame(listen, frame, frame_number)
            listen["eof"] = True
            listen["eof_at_seconds"] = self._elapsed()
            listen["eof_after_final"] = listen["final_result"] is not None
            listen["natural_end"] = _natural_end(listen)
        finally:
            listen["data_frames"] = parser.data_frames
            listen["comment_lines"] = parser.comment_lines
            if parser.last_comment is not None:
                listen["last_comment"] = parser.last_comment
            self._ack_events[stream["index"]].set()
            try:
                await response.aclose()
            except BaseException as error:
                listen["response_close_error"] = f"{type(error).__name__}: {error}"

    def _frame(self, listen: dict[str, Any], frame: dict[str, Any], frame_number: int) -> None:
        """Classify one complete SSE data frame of a listen stream."""
        try:
            message = json.loads(frame["data"])
        except ValueError as error:
            listen["unparsed_frames"] += 1
            listen.setdefault("unparsed_errors", []).append(f"{type(error).__name__}: {error}")
            return
        if not isinstance(message, dict):
            listen["unparsed_frames"] += 1
            return
        if message.get("method") == "notifications/subscriptions/acknowledged":
            self._acknowledge(listen, message, frame_number)
            return
        if "id" in message and ("result" in message or "error" in message):
            self._final_result(listen, message, frame_number)
            return
        listen["other_frames"].append({"method": message.get("method"), "id": message.get("id")})

    def _acknowledge(self, listen: dict[str, Any], message: dict[str, Any], frame_number: int) -> None:
        """Record the acknowledgment and the subscription id it stamps."""
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        notifications = params.get("notifications")
        valid, validation = False, None
        try:
            notification = SubscriptionsAcknowledgedNotification.model_validate(
                {"method": message["method"], "params": params}
            )
            notifications = notification.params.notifications.model_dump(
                by_alias=True, mode="json", exclude_none=True
            )
            valid = True
        except ValidationError as error:
            validation = str(error)[:500]
        subscription_id = meta.get(SUBSCRIPTION_ID_META_KEY)
        listen["acknowledgment"] = {
            "wire": message,
            "subscription_id": subscription_id,
            "matches_request_id": subscription_id == listen["id"],
            "notifications": notifications,
            "sdk_notification_valid": valid,
            "validation_error": validation,
            "frame": frame_number,
            "first_frame": frame_number == 1,
        }
        self._ack_events[listen["index"]].set()

    def _final_result(self, listen: dict[str, Any], message: dict[str, Any], frame_number: int) -> None:
        """Record the graceful final result and validate it with the SDK model."""
        result = message.get("result") if isinstance(message.get("result"), dict) else None
        row = {
            "wire": message,
            "id": message.get("id"),
            "is_error": "error" in message,
            "error": message.get("error"),
            "result_type": result.get("resultType") if result is not None else None,
            "subscription_id": _result_meta(result).get(SUBSCRIPTION_ID_META_KEY),
            "sdk_result_valid": False,
            "validation_error": None,
            "after_acknowledgment": listen["acknowledgment"] is not None,
            "matches_acknowledgment": False,
            "frame": frame_number,
        }
        if result is not None and not row["is_error"]:
            try:
                SubscriptionsListenResult.model_validate(result)
            except ValidationError as error:
                row["validation_error"] = str(error)[:500]
            else:
                row["sdk_result_valid"] = True
        acknowledgment = listen["acknowledgment"]
        row["matches_acknowledgment"] = (
            acknowledgment is not None and row["subscription_id"] == acknowledgment["subscription_id"]
        )
        if listen["final_result"] is not None:
            listen["duplicate_final"] = True
        listen["final_result"] = row

    def _retrieve_task_errors(self) -> None:
        """Consume task outcomes; a reader failure is already on its stream row."""
        for stream, task in zip(self.record["streams"], self._tasks):
            if task is None or not task.done() or task.cancelled():
                continue
            error = task.exception()
            if error is not None:
                listen = stream["listen"]
                listen["reader_error"] = listen["reader_error"] or f"{type(error).__name__}: {error}"

    def _counts(self) -> dict[str, Any]:
        """Refresh the whole-cohort counts embedded in the record."""
        streams = self.record["streams"]
        listens = [row["listen"] for row in streams]
        counts = {
            "replays": len(listens),
            "discover_requests": sum(1 for row in streams if row["discover"]["sent"]),
            "discover_results": sum(1 for row in streams if row["discover"]["result_type"]),
            "listen_posts": sum(1 for row in listens if row["status"] is not None),
            "acknowledgments": sum(1 for row in listens if row["acknowledgment"] is not None),
            "acknowledged_subscriptions": sum(
                1 for row in listens if row["acknowledgment"] and row["acknowledgment"]["matches_request_id"]
            ),
            "graceful_results": sum(
                1 for row in listens if row["final_result"] and not row["final_result"]["is_error"]
            ),
            "valid_sdk_results": sum(
                1 for row in listens if row["final_result"] and row["final_result"]["sdk_result_valid"]
            ),
            "eofs": sum(1 for row in listens if row["eof"]),
            "natural_ends": sum(1 for row in listens if row["natural_end"]),
            "reader_errors": sum(1 for row in listens if row["reader_error"]),
            "cancelled_by_cleanup": sum(1 for row in listens if row["cancelled_by_cleanup"]),
            "open_streams": sum(
                1 for row in listens
                if not row["eof"] and not row["reader_error"] and not row["cancelled_by_cleanup"]
            ),
            "data_frames": sum(row["data_frames"] for row in listens),
            "comment_lines": sum(row["comment_lines"] for row in listens),
            "other_frames": sum(len(row["other_frames"]) for row in listens),
            "unparsed_frames": sum(row["unparsed_frames"] for row in listens),
        }
        self.record["counts"] = counts
        return counts

    def _elapsed(self) -> float:
        return round(time.monotonic() - self._started, 6) if self._started is not None else 0.0


__all__ = ["ModernListenCohort"]
