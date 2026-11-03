"""Explicit in-process B0/candidate lane, never default suite discovery."""

import os
from pathlib import Path

from archive_u0.fixtures import fixture_root
from archive_u0.rt0 import run_campaign


def test_rt0_frozen_real_campaign():
    root = fixture_root()
    directory = Path(os.environ.get("NEXUS_ARCHIVE_CUT_SOURCE", str(root / "baseline/companion-b6a33fb/scripts")))
    receipt = run_campaign(root, cut_directory=directory, label=os.environ.get("NEXUS_ARCHIVE_RT0_LABEL", "B0"))
    assert receipt["valid_observation_run"], receipt["samples"][-1]
