"""Small, ephemeral refresh observations, never cache or work authority.

The daemon publishes on its own loop. The separate broker can read an accepted
sample while that loop is blocked, but cannot invent an observation before it
was sent. Original UTC and local monotonic anchors are never renewed by a read.
"""
from __future__ import annotations

import asyncio
import json
import math
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from .broker_protocol import (
    REFRESH_ACTIVITY_ACTION, REFRESH_ACTIVITY_FRESH_FOR_MS, REFRESH_ACTIVITY_SCHEMA,
)


def _utc(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _timestamp(value: Any) -> float:
    if not isinstance(value, str):
        raise ValueError("Expected a UTC observation clock")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
        raise ValueError("Expected a UTC observation clock")
    return parsed.timestamp()


def _facts(value: Any) -> dict[str, Any]:
    if (not isinstance(value, dict) or set(value) != {"mapJobs", "cache", "finalCachePending"}
            or type(value["mapJobs"]) is not int or value["mapJobs"] < 0
            or value["cache"] not in ("idle", "queued", "running")
            or type(value["finalCachePending"]) is not bool):
        raise ValueError("Invalid refresh facts")
    return dict(value)


def _elapsed(wall_start: float, mono_start: float, wall: float, mono: float) -> float:
    intervals = (wall - wall_start, mono - mono_start)
    if not all(math.isfinite(v) and v >= 0 for v in (*intervals, wall_start, mono_start, wall, mono)):
        raise ValueError("Unknown clock interval")
    return max(intervals) * 1000


# @beacon[
#   id=refresh-activity@publisher,
#   role=RefreshActivityPublisher,
#   slice_labels=nexus--broker,ra-carto-jobs,ra-workflowy-cache,
#   kind=ast,
#   comment=One connection-owned latest-value sender seeds a full sample and coalesces non-awaiting marks; sequence survives reconnects and publication failure never joins work admission final responsibility or drain.,
# ]
class RefreshActivityPublisher:
    """Publish current facts when scheduled, not an event backlog or heartbeat file."""

    def __init__(self, producer_instance: str, snapshot: Callable[[], dict[str, Any]],
                 *, wall: Callable[[], float] = time.time) -> None:
        self.producer_instance = producer_instance
        self.snapshot = snapshot
        self.wall = wall
        self.sequence = 0
        self._dirty = asyncio.Event()

    def mark_changed(self) -> None:
        """Constant-time, loop-local indication; nobody waits for publication."""
        self._dirty.set()

    async def serve(self, connection: Any) -> None:
        """Seed each accepted capable connection; stop quietly on send failure.

        The connection owner alone cancels this maintenance task on teardown.
        A failure leaves the normal reader and refresh work entirely alone.
        """
        self.mark_changed()
        try:
            while True:
                await self._dirty.wait()
                self._dirty.clear()
                facts = _facts(self.snapshot())
                self.sequence += 1
                sample = {
                    "schemaVersion": REFRESH_ACTIVITY_SCHEMA,
                    "producerInstance": self.producer_instance,
                    "sequence": self.sequence,
                    "observedAt": _utc(self.wall()),
                    "facts": facts,
                }
                await connection.send(json.dumps({"action": REFRESH_ACTIVITY_ACTION, "sample": sample}))
        except asyncio.CancelledError:
            raise
        except Exception:
            # Telemetry is optional maintenance, never a reason to close a
            # healthy socket, fail a refresh, or prevent its owner from draining.
            return


# @beacon[
#   id=refresh-activity@observation,
#   role=RefreshActivityObservation,
#   slice_labels=nexus--broker,
#   kind=ast,
#   comment=Holds only the v1 projection bound to the actual primary registration and producer instance; exact-owner retirement and increasing sequences preserve original clocks while pure reads project recent old or unavailable evidence without transport extensions daemon callbacks or election.,
# ]
class RefreshActivityObservation:
    """Broker-local observation; no registry, task, node-cache or history authority."""

    def __init__(self, *, broker_instance: str | None = None,
                 wall: Callable[[], float] = time.time,
                 mono: Callable[[], float] = time.monotonic) -> None:
        self.broker_instance = broker_instance or uuid.uuid4().hex
        self.wall, self.mono = wall, mono
        self._owner: Any = None
        self._sample: dict[str, Any] | None = None
        self._received_wall = self._received_mono = self._delivery_ms = 0.0
        self._invalid_reason: str | None = None

    def accept(self, current_owner: Any, bound_instance: str | None,
               sample: Any) -> bool:
        """Bind the current primary witness and retain only the known v1 fields."""
        if current_owner is None or not bound_instance:
            return False
        try:
            if (not isinstance(sample, dict)
                    or type(sample.get("schemaVersion")) is not int
                    or sample["schemaVersion"] != REFRESH_ACTIVITY_SCHEMA
                    or sample.get("producerInstance") != bound_instance
                    or type(sample.get("sequence")) is not int
                    or not 0 < sample["sequence"] <= 2**53 - 1):
                return False
            if self._owner is not current_owner:
                self._sample = None
            if (self._owner is current_owner and self._sample is not None
                    and sample["sequence"] <= self._sample["sequence"]):
                return False
            facts = _facts(sample.get("facts"))
            observed = _timestamp(sample.get("observedAt"))
        except (ValueError, TypeError, OverflowError):
            self._owner, self._invalid_reason = current_owner, "bad_payload"
            return False
        wall, mono = self.wall(), self.mono()
        delivery = wall - observed
        if not all(math.isfinite(v) and v >= 0 for v in (wall, mono, observed, delivery)):
            self._owner, self._invalid_reason = current_owner, "clock_unknown"
            return False
        self._owner = current_owner
        # Hold only the v1 projection, not arbitrary transport extensions.
        self._sample = {key: sample[key] for key in (
            "schemaVersion", "producerInstance", "sequence", "observedAt")}
        self._sample["facts"] = facts
        self._received_wall, self._received_mono = wall, mono
        self._delivery_ms = delivery * 1000
        self._invalid_reason = None
        return True

    def retire_if_owner(self, owner: Any) -> None:
        """A late former teardown cannot retire a replacement's observation."""
        if owner is not None and self._owner is owner:
            self._owner, self._sample, self._invalid_reason = None, None, None

    def read(self, current_owner: Any, socket_live: bool,
             *, supported: bool = True) -> dict[str, Any]:
        """Pure constant-size read, including delivery age and both local elapsed clocks."""
        out = {
            "schemaVersion": REFRESH_ACTIVITY_SCHEMA,
            "brokerInstance": self.broker_instance,
            "availability": "unavailable",
            "source": None, "receivedAt": None, "ageMsUpperBound": None,
            "freshForMs": REFRESH_ACTIVITY_FRESH_FOR_MS, "facts": None,
        }
        reason = ("no_producer" if current_owner is None else "disconnected" if not socket_live
                  else "unsupported" if not supported else self._invalid_reason
                  if self._owner is current_owner else None)
        if reason:
            return {**out, "reason": reason}
        if self._owner is not current_owner or self._sample is None:
            return {**out, "reason": "no_producer"}
        try:
            age = self._delivery_ms + _elapsed(
                self._received_wall, self._received_mono, self.wall(), self.mono())
        except (ValueError, OverflowError):
            return {**out, "reason": "clock_unknown"}
        return {
            **out, "availability": "recent" if age <= REFRESH_ACTIVITY_FRESH_FOR_MS else "old",
            "source": {key: self._sample[key] for key in ("producerInstance", "sequence", "observedAt")},
            "receivedAt": _utc(self._received_wall), "ageMsUpperBound": age,
            "facts": dict(self._sample["facts"]),
        }
