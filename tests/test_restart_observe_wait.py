"""Offline regression for the two pre-drain observations, never a live restart."""
from pathlib import Path
import re

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "Restart-WorkflowyNexusDaemon.ps1"
CONTROL_CALL = re.compile(
    r"^\s*\$(?P<result>\w+)\s*=\s*Invoke-NexusControlRequest"
    r"\s+-Method\s+(?P<method>GET|POST)"
    r"\s+-Url\s+(?P<url>\$\w+(?:\.\w+)?)"
    r"\s+-Token\s+\$\w+(?:\s+-Body\s+\$\w+)?"
    r"\s+-TimeoutSec\s+(?P<seconds>\d+)\s*$",
    re.MULTILINE,
)


@pytest.mark.parametrize("result", ["snapshot", "next"])
def test_pre_drain_observation_wait_is_sixty_seconds(result):
    source = SCRIPT.read_text(encoding="utf-8-sig")
    restart = source.split("function Invoke-NexusRestart {", 1)[1]
    observations = restart.split("    if ($snapshot.Error) {", 1)[0]
    calls = [match.groupdict() for match in CONTROL_CALL.finditer(observations)]
    assert [(call["result"], call["method"], call["url"]) for call in calls] == [
        ("snapshot", "GET", "$endpoint.DrainUrl"),
        ("next", "GET", "$endpoint.DrainUrl"),
    ]
    call = next(call for call in calls if call["result"] == result)
    assert int(call["seconds"]) == 60, f"The pre-drain ${result} observation must wait 60 seconds."


def test_other_control_timeouts_keep_their_existing_values():
    calls = [match.groupdict() for match in CONTROL_CALL.finditer(SCRIPT.read_text(encoding="utf-8-sig"))]
    assert len(calls) == 6
    other_calls = [
        (call["result"], call["method"], call["url"], int(call["seconds"]))
        for call in calls
        if not (call["result"] in {"snapshot", "next"} and call["url"] == "$endpoint.DrainUrl")
    ]
    assert other_calls == [
        ("snapshot", "GET", "$DrainUrl", 5),  # Progress while waiting on the exact process handle.
        ("post", "POST", "$endpoint.DrainUrl", 30),
        ("answer", "GET", "$endpoint.DrainUrl", 5),  # Successor observation retries already exist.
        ("answer", "GET", "$legacyUrl", 5),
    ]
