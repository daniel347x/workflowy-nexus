"""Method/statistics/isolation cells; no real performance observations here."""

import asyncio
import json
from pathlib import Path
import types

import pytest

from archive_u0 import rt0
from archive_u0.rt0_child import Recorder, InProcessWorkflowy, warm_client, wire_server
from archive_u0.fixtures import digest, load_pinned


def test_summary_keeps_censors_separate_from_finite_samples():
    method = {"envelope": {"range_fraction": 0.10, "absolute_floor_s": 0.005}}
    samples = [{"phases": {"peek": {"status": "complete", "elapsed_s": 2.0}}},
               {"phases": {"peek": {"status": "raised", "elapsed_s": 4.0}}},
               {"phases": {"peek": {"status": "started"}}}, {"phases": {}}]
    summary = rt0.phase_summary(samples, "peek", method)
    assert summary == {"n": 2, "raised": 1, "did_not_finish": 1, "not_reached": 1, "median_s": 3.0,
                       "range_s": [2.0, 4.0], "upper_envelope_s": 6.0}
    assert rt0.phase_summary(samples[2:], "peek", method)["median_s"] is None


def test_comparison_does_not_count_censors_or_changed_outcomes_as_green():
    finite = {"n": 3, "raised": 0, "did_not_finish": 0, "median_s": 1, "upper_envelope_s": 2}
    censored = {"n": 0, "raised": 0, "did_not_finish": 3, "median_s": None, "upper_envelope_s": None}
    def run(row):
        return {"summary": {"MCI": {"peek_handler": row}}}
    result = rt0.compare_runs(run(censored), run(censored))["MCI"]["peek_handler"]
    assert result["status"] == "inconclusive_censored"
    assert rt0.compare_runs(run(censored), run(finite))["MCI"]["peek_handler"]["status"] == "completed_against_censored_B0"
    assert rt0.compare_runs(run(finite), run({**finite, "median_s": 3}))["MCI"]["peek_handler"]["status"] == "outside_frozen_envelope"
    assert rt0.compare_runs(run(finite), run({**finite, "raised": 3}))["MCI"]["peek_handler"]["status"] == "outcome_changed_requires_disposition"


def test_recorder_never_reports_started_phase_as_complete(tmp_path):
    recorder = Recorder(tmp_path)
    recorder.start("read_program_total")
    recorder.start("peek_handler")
    data = json.loads((tmp_path / "progress.json").read_text())
    assert data["phases"]["peek_handler"] == {"status": "started"}
    assert "elapsed_s" not in data["phases"]["read_program_total"]


def test_timed_loader_preserves_existing_verification(tmp_path):
    raw = b'{"nodes":[{"id":"one","note":"frozen"}]}'
    (tmp_path / "one.json").write_bytes(raw)
    timings = {}
    pin = {"path": "one.json", "bytes": len(raw), "sha256": digest(raw), "nodes": 1}
    loaded = load_pinned(tmp_path, pin, timings=timings)
    assert loaded.records[0]["note"] == "frozen"
    assert set(timings["one.json"]) == {"read_hash_s", "json_parse_s", "record_validation_s"}
    assert all(value >= 0 for value in timings["one.json"].values())
    with pytest.raises(AssertionError, match="sha256 mismatch"):
        load_pinned(tmp_path, {**pin, "sha256": "0" * 64}, timings={})


def test_observer_censors_and_joins_only_its_owned_child(tmp_path, monkeypatch):
    import psutil
    child = types.SimpleNamespace(pid=12345, returncode=None)
    child.poll = lambda: child.returncode
    def kill():
        child.returncode = -9
    child.kill = kill
    child.wait = lambda timeout: child.returncode
    monkeypatch.setattr(rt0.subprocess, "Popen", lambda *args, **kwargs: child)
    monkeypatch.setattr(psutil, "Process", lambda pid: types.SimpleNamespace(create_time=lambda: 123.0))
    original = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda path, *a, **kw: "0 0 0 1/1 1" if str(path) == "/proc/loadavg" else original(path, *a, **kw))
    rt0.write_json(tmp_path / "progress.json", {"phases": {"peek_handler": {"status": "started"}}, "status": "started"})
    result = rt0.observe_child(["inert-unit-cell"], tmp_path, bound=0, poll=0.01, cleanup_join=1)
    assert child.returncode == -9 and result["pid"] == 12345
    assert result["status"] == "observation_bound" and result["censored"] is True
    assert result["phases"]["peek_handler"] == {"status": "started"}
    assert result["owned_runtime_removed"] is True


def test_method_is_frozen_not_overwritten(tmp_path, monkeypatch):
    (tmp_path / "baseline").mkdir()
    monkeypatch.setattr(rt0, "frozen_method", lambda root: {"n": 3})
    assert rt0.freeze_method(tmp_path) == {"n": 3}
    before = (tmp_path / "baseline/rt0-method.json").read_bytes()
    monkeypatch.setattr(rt0, "frozen_method", lambda root: {"n": 2})
    with pytest.raises(rt0.FixtureError, match="already frozen"):
        rt0.freeze_method(tmp_path)
    assert (tmp_path / "baseline/rt0-method.json").read_bytes() == before


def test_inprocess_registered_local_dock_and_exact_note(tmp_path, monkeypatch):
    records = [{"id": "11111111-0000-0000-0000-000000000001", "name": "root #wfy-ns--local", "note": "a &amp; <literal> 🌱", "priority": 0},
               {"id": "22222222-0000-0000-0000-000000000002", "parent_id": "11111111-0000-0000-0000-000000000001", "name": "child", "note": "n", "priority": 1}]
    client = warm_client(tmp_path, monkeypatch, records)
    vocabulary = {"note_session_tags": ["wfy-ns", "mealplan-docks"], "note_session_local_postfixes": ["local"],
                  "note_session_favorite_postfixes": ["fav"], "note_session_deprecated_postfixes": ["deprecated"]}
    server = wire_server(monkeypatch, client, records, vocabulary)
    recorder = Recorder(tmp_path)
    wf = InProcessWorkflowy(server, recorder, records)

    async def body():
        _, note = await wf.read_note(records[0]["id"])
        assert note == "\n" + records[0]["note"]
        data = json.loads(await wf.call("anchor", "dock.peek", {"dock_handle": records[0]["id"], "detail": "full", "recursive": True,
                                                                  "descend_policy": "all", "include_completed": True}))
        assert data["success"] is True and [row["uuid"] for row in data["rows"]] == [records[1]["id"]]
    asyncio.run(body())
