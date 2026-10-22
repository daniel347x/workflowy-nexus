"""U01 — clock-independent owner identity: the regression locks.

Every governed artifact stamps its owner as ``(pid, create_time)``; on Linux
that epoch derive from ``/proc/stat btime``, which STEPS on this WSL2 VM
(~1 s every ~30 s), and the retired 1 ms epoch-epsilon comparison classified
LIVE owners dead (their protection reaped, stale-basis admissions admitted).
These locks pin the repair: exact integer start-ticks / boot-id comparison,
no epsilon, genuine death and PID reuse still detected, legacy artifacts
fail closed, identity failure refuses rather than fabricates.

L1 — the ONE classifier's truth table (probe doubles, no OS dependency).
L2 — clock-step scenario locks x4, parametrized step in {-1 s, 0, +1 s}
     (Linux-only; modelled on C:\\temp\\astra_mci_clock_audit.py: hold
     ``psutil._pslinux.boot_time`` fixed, stamp the live holder, inject the
     step; each lock FIRST asserts the injection is live, so a post-fix pass
     is causal and on pre-fix code the same injection fails the scenario).
L3 — retired with the deleted sweep at CUT-2B 2B-2; the classifier itself
     (L1) and L5 stay until 2B-5.
L4 — retired at CUT-2B 2B-2 with the deleted argv verifier and claim
     builders (``build_claim``/``write_claim``).
L5 — platform probe (runs on Linux and Windows).
L6 — identity unreadable at STAMP time: refusal before persist, never
     fabrication.
L7 — the launcher->worker handoff window: after the post-Popen child record
     and BEFORE adoption, the claim classifies alive and its four owner
     fields describe the child.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

from workflowy_mcp import carto_job_governance as gov

if sys.platform.startswith("linux"):
    import psutil._pslinux as psutil_linux
else:  # the btime injection exists only on Linux
    psutil_linux = None

from mutation_lease_harness import ACCOUNT_A

LINUX_ONLY = pytest.mark.skipif(psutil_linux is None, reason="btime injection is Linux-specific")

_STEP_IDS = ["-1s", "control-0", "+1s"]
_STEPS = [-1.0, 0.0, 1.0]


# ---------------------------------------------------------------------------
# L1 — classifier truth table (probe doubles)
# ---------------------------------------------------------------------------


def _probe(value):
    """An identity_reader double returning one ProcessIdentity or raising one exception."""

    if isinstance(value, BaseException):
        def _raise(_pid):
            raise value

        return _raise
    return lambda _pid: value


def _identity(pid=123, ticks=100, boot="boot-a", created=10.0):
    return gov.ProcessIdentity(pid=pid, start_ticks=ticks, boot_id=boot, create_time=created)


def _stored(pid=123, created=10.0, ticks=100, boot="boot-a"):
    return gov.StoredOwnerIdentity(
        pid=pid, pid_create_time=created, start_ticks=ticks, boot_id=boot
    )


def _l1_rows():
    """The truth-table rows, built LAZILY inside the test so this module also
    COLLECTS on the pre-fix checkout (where the new names do not exist)."""

    return [
        # (case id, probe result, stored fields, expected verdict)
        ("absent-pid-dead", psutil.NoSuchProcess(123), _stored(), "dead"),
        ("absent-pid-legacy-dead", psutil.NoSuchProcess(123), _stored(ticks=None, boot=None), "dead"),
        ("unreadable-unknown", gov.ProcessIdentityError("procfs race"), _stored(), "unknown"),
        ("other-error-unknown", RuntimeError("unexpected"), _stored(), "unknown"),
        ("current-ticks-none-unknown", _identity(ticks=None, boot=None), _stored(), "unknown"),
        ("legacy-live-unknown", _identity(), _stored(ticks=None, boot=None), "unknown"),
        ("pid-reuse-dead", _identity(ticks=101), _stored(ticks=100), "dead"),
        ("boot-mismatch-dead", _identity(boot="boot-b"), _stored(boot="boot-a"), "dead"),
        ("match-alive", _identity(), _stored(), "alive"),
        ("windows-shape-alive", _identity(boot=None), _stored(boot=None), "alive"),
        ("stored-bootless-alive", _identity(boot="boot-a"), _stored(boot=None), "alive"),
        # THE regression lock: the stored epoch diverged by whole seconds with the
        # incarnation unchanged — the retired epsilon comparison said DEAD here.
        ("epoch-diverged-alive", _identity(created=99.0), _stored(created=1.0), "alive"),
        ("malformed-stored-ticks-unknown", _identity(), _stored(ticks="junk"), "unknown"),
        ("malformed-pid-unknown", _identity(), _stored(pid="junk"), "unknown"),
        ("nonpositive-pid-unknown", _identity(), _stored(pid=0), "unknown"),
    ]


_L1_IDS = [
    "absent-pid-dead",
    "absent-pid-legacy-dead",
    "unreadable-unknown",
    "other-error-unknown",
    "current-ticks-none-unknown",
    "legacy-live-unknown",
    "pid-reuse-dead",
    "boot-mismatch-dead",
    "match-alive",
    "windows-shape-alive",
    "stored-bootless-alive",
    "epoch-diverged-alive",
    "malformed-stored-ticks-unknown",
    "malformed-pid-unknown",
    "nonpositive-pid-unknown",
]


@pytest.mark.parametrize("row_index", range(len(_L1_IDS)), ids=_L1_IDS)
def test_l1_classifier_truth_table(row_index):
    _id, probe, stored, expected = _l1_rows()[row_index]
    assert gov.classify_owner_liveness(stored, identity_reader=_probe(probe)) == expected


# ---------------------------------------------------------------------------
# L2 — clock-step scenario locks (Astra's injection model)
# ---------------------------------------------------------------------------


class _ClockStep:
    """Hold ``psutil._pslinux.boot_time`` at one fixed value, then inject the step."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, step: float) -> None:
        self._step = step
        self._injected = False
        base = psutil_linux.boot_time()
        self._offset = {"value": 0.0}
        monkeypatch.setattr(psutil_linux, "boot_time", lambda: base + self._offset["value"])

    def inject(self) -> None:
        if self._injected:
            return
        self._injected = True
        before = psutil.Process(os.getpid()).create_time()
        self._offset["value"] = self._step
        after = psutil.Process(os.getpid()).create_time()
        # Anti-test-theater probe: the injection is LIVE — the epoch moved by
        # the injected step (±0.5 s tolerance for natural drift between the
        # base capture and the patch).  A post-fix pass is causal, never
        # vacuous: on pre-fix code this moved epoch is consulted and the
        # scenario fails; post-fix it is never consulted.
        assert abs((after - before) - self._step) <= 0.5, (
            f"injection inert: epoch moved {after - before:+.3f}s, expected {self._step:+.1f}s"
        )

    def assert_used(self) -> None:
        assert self._injected, "the scenario never stamped its live holder"


# ---------------------------------------------------------------------------
# L3 — death, reuse and boot mismatch still classify dead end-to-end
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# L4 — retired at CUT-2B 2B-2 with its argv verifier and claim builders
# (``build_claim``/``write_claim``); no legacy claim kill path remains.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# L5 — platform probe
# ---------------------------------------------------------------------------


def test_l5_platform_identity_probe_stable_and_shaped():
    first = gov.current_process_identity()
    second = gov.current_process_identity()
    assert first.pid == os.getpid()
    assert first.start_ticks == second.start_ticks
    assert first.boot_id == second.boot_id
    assert isinstance(first.start_ticks, int) and first.start_ticks > 0
    if sys.platform.startswith("linux"):
        assert isinstance(first.boot_id, str) and len(first.boot_id) == 36
    elif sys.platform == "win32":
        assert first.boot_id is None
    probed = gov.read_process_identity(os.getpid())
    assert probed.start_ticks == first.start_ticks
    assert probed.boot_id == first.boot_id


# ---------------------------------------------------------------------------
# L6 — refusal, never fabrication
# ---------------------------------------------------------------------------
