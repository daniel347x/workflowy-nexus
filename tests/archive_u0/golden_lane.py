"""Explicit RT-1 freeze/check lane; absent from ordinary discovery."""

import os

from archive_u0.fixtures import fixture_root
from archive_u0.goldens import run_goldens


def test_real_rt1_goldens(tmp_path, monkeypatch):
    result = run_goldens(fixture_root(), tmp_path, monkeypatch,
                         freeze=os.environ.get("NEXUS_ARCHIVE_GOLDEN_MODE") == "freeze")
    assert len(result["cases"]) == 61
