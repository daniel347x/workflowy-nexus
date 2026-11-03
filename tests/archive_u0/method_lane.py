"""Explicit method freeze, selected BEFORE the measurement lane."""

from archive_u0.fixtures import fixture_root, file_sha256
from archive_u0.rt0 import freeze_method


def test_freeze_rt0_method_before_measurement():
    root = fixture_root()
    assert not (root / "baseline/rt0-receipt.json").exists(), "B0 already measured; do not refreeze"
    method = freeze_method(root)
    assert method["samples_per_group"] == 3 and method["observation_bound_s"] == 300
    assert len(file_sha256(root / "baseline/rt0-method.json")) == 64
