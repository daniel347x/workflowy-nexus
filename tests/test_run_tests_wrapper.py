"""Tests for ``scripts/run_tests.py`` — receipt schema/hashing and ``--verify``.

Hermetic and fast: every test uses a throwaway temp git repo and never runs
pytest or rsync. The wrapper's own logic (tree hashing via a temporary index,
receipt signing, and the ``--verify`` guards) is exercised directly.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "run_tests.py"

_spec = importlib.util.spec_from_file_location("wnmt_run_tests_wrapper", SCRIPT)
rt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rt)

RECEIPT_FIELDS = [
    "schema",
    "commit",
    "tree_hash",
    "dirty",
    "env",
    "python",
    "platform",
    "n",
    "dist",
    "tier",
    "files",
    "command",
    "passed",
    "failed",
    "skipped",
    "errors",
    "xfailed",
    "duration_s",
    "timestamp_utc",
    "pytest_exit",
]


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True
    )


@pytest.fixture
def temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    (repo / ".gitignore").write_text(
        "ignored.txt\ntests/.last_run.json\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _green_receipt(repo: Path) -> dict:
    commit = rt.compute_commit(repo)
    tree = rt.compute_tree_hash(repo)
    return {
        "schema": rt.SCHEMA,
        "commit": commit,
        "tree_hash": tree,
        "dirty": tree != rt.head_tree_hash(repo),
        "env": "wsl-ext4",
        "python": "3.12.3",
        "platform": "Linux-test",
        "n": 8,
        "dist": "loadfile",
        "tier": "full",
        "files": [],
        "command": "python -m pytest",
        "passed": 10,
        "failed": 0,
        "skipped": 0,
        "errors": 0,
        "xfailed": 0,
        "duration_s": 1.0,
        "timestamp_utc": "2026-01-01T00:00:00+00:00",
        "pytest_exit": 0,
    }


# --- tree hashing -----------------------------------------------------------
def test_tree_hash_moves_for_untracked_not_ignored(temp_repo: Path) -> None:
    before = rt.compute_tree_hash(temp_repo)
    (temp_repo / "new_untracked.py").write_text("x = 1\n", encoding="utf-8")
    assert rt.compute_tree_hash(temp_repo) != before


def test_tree_hash_ignores_ignored_file(temp_repo: Path) -> None:
    before = rt.compute_tree_hash(temp_repo)
    (temp_repo / "ignored.txt").write_text("x\n", encoding="utf-8")
    assert rt.compute_tree_hash(temp_repo) == before


# --- receipt schema + signing ----------------------------------------------
def test_receipt_has_all_schema_fields(temp_repo: Path) -> None:
    rt.write_receipt(temp_repo, _green_receipt(temp_repo))
    loaded = rt.load_receipt(temp_repo)
    for field in RECEIPT_FIELDS:
        assert field in loaded, field
    assert loaded["schema"] == 1
    assert loaded["receipt_sha256"] == rt.receipt_digest(loaded)


def test_verify_passes_on_matching_green_receipt(temp_repo: Path) -> None:
    rt.write_receipt(temp_repo, _green_receipt(temp_repo))
    ok, reason = rt.verify(temp_repo, required_tier="full")
    assert ok, reason


# --- --verify FAIL cases ----------------------------------------------------
def test_verify_fails_without_a_receipt(temp_repo: Path) -> None:
    ok, reason = rt.verify(temp_repo, required_tier="full")
    assert not ok and "no receipt" in reason


def test_verify_fails_on_commit_mismatch(temp_repo: Path) -> None:
    receipt = _green_receipt(temp_repo)
    receipt["commit"] = "0" * 40
    rt.write_receipt(temp_repo, receipt)
    ok, reason = rt.verify(temp_repo, required_tier="full")
    assert not ok and "commit mismatch" in reason


def test_verify_fails_on_tree_mismatch(temp_repo: Path) -> None:
    rt.write_receipt(temp_repo, _green_receipt(temp_repo))
    (temp_repo / "a.txt").write_text("changed\n", encoding="utf-8")
    ok, reason = rt.verify(temp_repo, required_tier="full")
    assert not ok and "tree mismatch" in reason


def test_verify_fails_on_red_receipt(temp_repo: Path) -> None:
    receipt = _green_receipt(temp_repo)
    receipt["failed"] = 2
    receipt["pytest_exit"] = 1
    rt.write_receipt(temp_repo, receipt)
    ok, reason = rt.verify(temp_repo, required_tier="full")
    assert not ok and ("red receipt" in reason or "failed" in reason)


def test_verify_fails_when_counts_edited_without_resigning(temp_repo: Path) -> None:
    receipt = _green_receipt(temp_repo)
    receipt["failed"] = 2
    receipt["pytest_exit"] = 1
    rt.write_receipt(temp_repo, receipt)  # signed red receipt
    # Hand-edit the counts to look green, without re-signing.
    path = temp_repo / rt.RECEIPT_REL
    edited = json.loads(path.read_text(encoding="utf-8"))
    edited["failed"] = 0
    edited["pytest_exit"] = 0
    path.write_text(json.dumps(edited), encoding="utf-8")
    ok, reason = rt.verify(temp_repo, required_tier="full")
    assert not ok and "integrity" in reason


def test_verify_fails_on_wrong_tier(temp_repo: Path) -> None:
    receipt = _green_receipt(temp_repo)
    receipt["tier"] = "fast"
    rt.write_receipt(temp_repo, receipt)
    ok, reason = rt.verify(temp_repo, required_tier="full")
    assert not ok and "tier mismatch" in reason


# --- summary parsing --------------------------------------------------------
def test_parse_counts_reads_the_final_summary_line() -> None:
    output = (
        "FAILED tests/test_x.py::test_a\n"
        "1 failed, 3803 passed, 6 skipped, 2 warnings in 29.80s\n"
    )
    counts = rt.parse_counts(output)
    assert counts == {"passed": 3803, "failed": 1, "skipped": 6, "errors": 0, "xfailed": 0}


def test_parse_counts_handles_errors_and_xfail() -> None:
    output = "2 errors, 5 xfailed, 10 passed in 1.00s\n"
    counts = rt.parse_counts(output)
    assert counts["errors"] == 2
    assert counts["xfailed"] == 5
    assert counts["passed"] == 10
