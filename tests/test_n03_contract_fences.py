"""N03 exact production-touch fences; U5ZNEH's narrow G3 census extension."""
import ast
import os
from pathlib import Path

import pytest
import test_cut_2b_fences as cut2b

ROOT = Path(__file__).resolve().parents[1]
OLD_LOCK_SITES = {
    "barrier.py::hard_stop_state": 1, "barrier.py::raise_global_dirty_barrier_async": 1,
    "checkpoint.py::_acquire_checkpoint_claim": 1, "checkpoint.py::run_checkpoint_rotation": 3,
    "refresh_authority.py::_write_claim_status": 1, "refresh_authority.py::_acquire_or_join": 1,
    "refresh_authority.py::_own_full_refresh": 1, "refresh_authority.py::run_compat_patch": 1,
    "epoch_publisher.py::publish_epoch": 1,
}
NEW_LOCK_SITE = {"transition_create.py::record_external_additions": 1}


def _check_expected(source):
    fn = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "_coherence_scope_offenders")
    value = next(n.value for n in fn.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "expected" for t in n.targets))
    assert ast.literal_eval(value) == OLD_LOCK_SITES | NEW_LOCK_SITE


def test_exact_historical_plus_one_lock_site_and_short_scope(monkeypatch):
    """An extra/missing row and an await in the new span each fail independently."""
    if os.getenv("N03_G3_MUTANT") == "fence":
        monkeypatch.setitem(globals(), "_check_expected", lambda source: None)
    source = (ROOT / "tests/test_cut_2b_fences.py").read_text()
    _check_expected(source)
    row = '"transition_create.py::record_external_additions": 1,'
    for damaged in (source.replace(row, "", 1), source.replace(row, row + '\n        "rogue.py::writer": 1,', 1)):
        with pytest.raises(AssertionError):
            _check_expected(damaged)
    module = (ROOT / "src/workflowy_mcp/coherence/transition_create.py").read_text()
    assert cut2b._coherence_scope_offenders({"transition_create.py": module}, inventory=False) == []
    damaged = module.replace("async with coherence_lock_async(paths):", "async with coherence_lock_async(paths):\n        await forbidden_network_work()", 1)
    assert any("await in coherence span" in item for item in cut2b._coherence_scope_offenders({"transition_create.py": damaged}, inventory=False))
