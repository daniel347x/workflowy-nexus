"""Tests for ``scripts/run_tests.py`` — receipt schema/hashing and ``--verify``.

Hermetic and fast: every test uses a throwaway temp git repo and never runs
pytest or rsync. The wrapper's own logic (tree hashing via a temporary index,
receipt signing, and the ``--verify`` guards) is exercised directly.
"""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import shutil
import subprocess
import threading
import time
import types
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
    "failed_tests",
    "duration_parallel_s",
    "duration_tail_s",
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
        "ignored.txt\ntests/.last_run.json\ntests/.runs/\ntests/.last_run.log\n",
        encoding="utf-8",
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
        "failed_tests": [],
        "duration_parallel_s": 1.0,
        "duration_tail_s": 0.0,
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


@pytest.fixture
def executable_repo(temp_repo: Path) -> Path:
    """A committed executable bit even on hosts without POSIX chmod support."""
    (temp_repo / "tracked-script.py").write_text("#!/usr/bin/env python3\nprint('fixture')\n", encoding="utf-8")
    _git(temp_repo, "add", "tracked-script.py")
    _git(temp_repo, "update-index", "--chmod=+x", "tracked-script.py")
    _git(temp_repo, "commit", "-q", "-m", "Track an executable fixture")
    return temp_repo


def test_tree_hash_preserves_head_executable_modes_when_filemode_is_disabled(
    executable_repo: Path, monkeypatch,
) -> None:
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.filemode")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    index = executable_repo / ".git" / "index"
    original_index = index.read_bytes()
    assert rt.compute_tree_hash(executable_repo) == rt.head_tree_hash(executable_repo)
    assert index.read_bytes() == original_index


@pytest.mark.parametrize("change, changes_tree", [
    ("content edit", True),
    ("tracked deletion", True),
    ("untracked file", True),
    ("ignored file", False),
])
def test_tree_hash_keeps_change_detection_with_filemode_disabled(
    executable_repo: Path, monkeypatch, change: str, changes_tree: bool,
) -> None:
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.filemode")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    before = rt.compute_tree_hash(executable_repo)
    if change == "content edit":
        (executable_repo / "a.txt").write_text("changed content\n", encoding="utf-8")
    elif change == "tracked deletion":
        (executable_repo / "a.txt").unlink()
    elif change == "untracked file":
        (executable_repo / "new.py").write_text("value = 1\n", encoding="utf-8")
    else:
        (executable_repo / "ignored.txt").write_text("ignored content\n", encoding="utf-8")
    assert (rt.compute_tree_hash(executable_repo) != before) is changes_tree


@pytest.mark.skipif(os.name == "nt", reason="Real POSIX executable mode changes require a POSIX filesystem")
def test_tree_hash_detects_real_executable_mode_changes_when_enabled(
    temp_repo: Path, monkeypatch,
) -> None:
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.filemode")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    script = temp_repo / "tracked-script.py"
    script.write_text("#!/usr/bin/env python3\nprint('fixture')\n", encoding="utf-8")
    script.chmod(0o755)
    _git(temp_repo, "add", "tracked-script.py")
    _git(temp_repo, "commit", "-q", "-m", "Track a POSIX executable fixture")
    before = rt.compute_tree_hash(temp_repo)
    assert before == rt.head_tree_hash(temp_repo)
    script.chmod(0o644)
    assert rt.compute_tree_hash(temp_repo) != before


def test_tree_hash_read_tree_failure_is_loud_without_add_fallback(
    temp_repo: Path, monkeypatch,
) -> None:
    original_run = rt.subprocess.run
    commands, temporary_indexes = [], []

    def fail_read_tree(command, **kwargs):
        commands.append(command)
        temporary_indexes.append(Path(kwargs["env"]["GIT_INDEX_FILE"]))
        if command == ["git", "read-tree", "HEAD"]:
            return subprocess.CompletedProcess(command, 128, stdout="", stderr="fixture read-tree failure")
        return original_run(command, **kwargs)

    monkeypatch.setattr(rt.subprocess, "run", fail_read_tree)
    with pytest.raises(RuntimeError, match="git read-tree HEAD failed: fixture read-tree failure"):
        rt.compute_tree_hash(temp_repo)
    assert commands == [["git", "read-tree", "HEAD"]]
    assert temporary_indexes and all(not path.exists() for path in temporary_indexes)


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


# --- dirty-tree receipts: refused by default, admitted only on request -------
def _dirty_green_receipt(repo: Path) -> dict:
    """A green receipt written from an UNCOMMITTED tree (a.txt edited in place)."""
    (repo / "a.txt").write_text("edited but not committed\n", encoding="utf-8")
    receipt = _green_receipt(repo)  # recomputes commit + tree_hash + dirty
    assert receipt["dirty"] is True
    return receipt


def test_verify_refuses_dirty_receipt_by_default(temp_repo: Path) -> None:
    rt.write_receipt(temp_repo, _dirty_green_receipt(temp_repo))
    ok, reason = rt.verify(temp_repo, required_tier="full")
    assert not ok and "dirty receipt" in reason and "UNCOMMITTED" in reason


def test_verify_admits_dirty_receipt_only_with_allow_dirty(temp_repo: Path) -> None:
    rt.write_receipt(temp_repo, _dirty_green_receipt(temp_repo))
    ok, reason = rt.verify(temp_repo, required_tier="full", allow_dirty=True)
    assert ok, reason
    assert "DIRTY tree" in reason  # the PASS line says which claim it is making


def test_verify_pass_line_names_tree_and_clean_state(temp_repo: Path) -> None:
    rt.write_receipt(temp_repo, _green_receipt(temp_repo))
    ok, reason = rt.verify(temp_repo, required_tier="full")
    assert ok, reason
    assert "clean tree" in reason
    assert rt.compute_tree_hash(temp_repo)[:8] in reason


def test_tree_hash_is_a_git_tree_object_and_survives_commit(temp_repo: Path) -> None:
    """The bridge the doctrine relies on: committing the same bytes leaves
    `tree_hash` unchanged and equal to `git rev-parse HEAD^{tree}`."""
    (temp_repo / "a.txt").write_text("edited\n", encoding="utf-8")
    dirty_tree = rt.compute_tree_hash(temp_repo)
    assert dirty_tree != rt.head_tree_hash(temp_repo)
    _git(temp_repo, "add", "-A")
    _git(temp_repo, "commit", "-q", "-m", "edit")
    assert rt.compute_tree_hash(temp_repo) == dirty_tree
    assert rt.head_tree_hash(temp_repo) == dirty_tree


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


# --- rolling window + newest-qualifying verify ------------------------------
def test_parse_failed_tests_returns_node_ids_in_order() -> None:
    output = (
        "FAILED tests/test_a.py::test_one - AssertionError: nope\n"
        "ERROR tests/test_b.py::test_two - RuntimeError: boom\n"
        "FAILED tests/test_a.py::test_one - AssertionError: nope\n"
        "1 failed, 1 error, 5 passed in 2.00s\n"
    )
    assert rt.parse_failed_tests(output) == [
        "tests/test_a.py::test_one",
        "tests/test_b.py::test_two",
    ]


def test_parse_failed_tests_is_empty_on_a_green_run() -> None:
    assert rt.parse_failed_tests("3835 passed, 4 skipped in 40.00s\n") == []


def test_duration_tables_sum_all_phases_and_preserve_parameter_ids() -> None:
    output = (
        "================ slowest durations ================\n"
        "3.25s call     tests/test_a.py::test_one[value with spaces]\n"
        "0.12s setup    tests/test_a.py::test_one[value with spaces]\n"
        "0.03s teardown tests/test_a.py::test_one[value with spaces]\n"
        "0.00s call     tests/test_a.py::test_two\n"
        "1.50s call     tests/test_b.py::TestB::test_three\n"
        "3 passed in 4.00s\n"
    )
    tests, files = rt.parse_durations(output)
    assert tests == {
        "tests/test_a.py::test_one[value with spaces]": 3.4,
        "tests/test_a.py::test_two": 0.0,
        "tests/test_b.py::TestB::test_three": 1.5,
    }
    assert files == {"tests/test_a.py": 3.4, "tests/test_b.py": 1.5}


def test_duration_parser_ignores_captured_output_and_uses_last_terminal_table() -> None:
    output = (
        "999.00s call tests/test_invented.py::not_a_duration\n"
        "================ slowest 1 durations ================\n"
        "100.00s call tests/test_nested_run.py::not_this_pass\n"
        "captured output ends here\n"
        "================ slowest durations ================\n"
        "0.01s call tests/test_real.py::test_result\n"
        "================ short test summary info ================\n"
        "FAILED tests/test_real.py::test_result - AssertionError\n"
    )
    assert rt.parse_durations(output) == (
        {"tests/test_real.py::test_result": 0.01}, {"tests/test_real.py": 0.01},
    )
    assert rt.parse_durations("1 passed in 0.01s\n") == ({}, {})
    assert rt.parse_durations("no tests ran in 0.01s\n") == ({}, {})


@pytest.mark.parametrize("arguments, markers", [
    ([], ["not timing", "timing"]),
    (["--tier", "fast"], ["not timing"]),
    (["--files", "tests/test_new.py"], [None]),
    (["--serial"], [None]),
])
def test_new_timing_tests_keep_the_existing_pass_and_seed_policy(
    temp_repo, monkeypatch, arguments, markers,
):
    (temp_repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\nmarkers = ["timing: serial performance witnesses"]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(rt, "repo_root", lambda: temp_repo)
    calls = []

    def fake_run_pytest(py, args, cwd, extra_env=None):
        calls.append((args, extra_env))
        return 0, (
            "================ slowest durations ================\n"
            "0.25s call tests/test_new.py::test_new\n"
            "1 passed in 0.25s\n"
        ), 0.25

    monkeypatch.setattr(rt, "run_pytest", fake_run_pytest)
    assert rt.main(["--in-place", *arguments]) == 0
    assert [args[args.index("-m") + 1] if "-m" in args else None for args, _ in calls] == markers
    for (args, env), marker in zip(calls, markers):
        assert "--durations=0" in args and "--durations-min=0" in args
        if marker == "timing":
            assert "-n" not in args and "--dist" not in args
            assert env == {"PYTHONHASHSEED": "0"}
        else:
            assert env is None
    receipt = rt.load_receipt(temp_repo)
    assert receipt["test_durations_s"]["parallel"] == {"tests/test_new.py::test_new": 0.25}
    assert receipt["test_durations_s"]["timing"] == (
        {"tests/test_new.py::test_new": 0.25} if "timing" in markers else {}
    )


def test_window_keeps_the_newest_n_and_mirrors_the_newest(temp_repo: Path) -> None:
    for i in range(12):
        receipt = _green_receipt(temp_repo)
        receipt["timestamp_utc"] = f"2026-01-01T00:00:{i:02d}+00:00"
        rt.archive_run(temp_repo, receipt, f"log {i}\n", keep=10)
    window = rt.runs_dir(temp_repo)
    names = sorted(p.name for p in window.glob("*.json"))
    assert len(names) == 10, names
    assert names[0].startswith("20260101T000002"), names[0]  # oldest two pruned
    assert len(sorted(window.glob("*.log"))) == 10  # logs pruned with them
    mirror = rt.load_receipt(temp_repo)
    assert mirror is not None and mirror["timestamp_utc"].endswith("00:11+00:00")


def test_verify_finds_newest_qualifying_not_merely_the_last(temp_repo: Path) -> None:
    """A later --files run must not destroy the citable full-tier receipt."""
    full = _green_receipt(temp_repo)
    full["timestamp_utc"] = "2026-01-01T00:00:01+00:00"
    rt.archive_run(temp_repo, full)
    later = _green_receipt(temp_repo)
    later["tier"] = "files"
    later["timestamp_utc"] = "2026-01-01T00:00:02+00:00"
    rt.archive_run(temp_repo, later)
    assert rt.load_receipt(temp_repo)["tier"] == "files"  # mirror is the newest
    ok, reason = rt.verify(temp_repo, required_tier="full")
    assert ok, reason
    assert "tier full" in reason
    assert "20260101T000001" in reason  # the full-tier window entry, not the newest


def test_verify_reports_the_newest_failure_when_nothing_qualifies(
    temp_repo: Path,
) -> None:
    stale = _green_receipt(temp_repo)
    stale["tier"] = "files"
    stale["timestamp_utc"] = "2026-01-01T00:00:01+00:00"
    rt.archive_run(temp_repo, stale)
    red = _green_receipt(temp_repo)
    red["failed"] = 3
    red["pytest_exit"] = 1
    red["failed_tests"] = ["tests/test_c.py::test_three"]
    red["timestamp_utc"] = "2026-01-01T00:00:02+00:00"
    rt.archive_run(temp_repo, red)
    ok, reason = rt.verify(temp_repo, required_tier="full")
    assert not ok
    assert reason.startswith("red receipt — failed=3")
    assert "tests/test_c.py::test_three" in reason  # a red receipt names its own failures
    assert "checked" in reason


# --- Windows -> WSL routing: the composed command must carry every arg -----
def test_compose_wsl_command_carries_every_passthrough_arg() -> None:
    """Regression guard for the class of bug that lost every flag once: the
    command is built from a list, and each passthrough token must survive."""
    argv = ["--files", "tests\\test_a.py", "tests/test_b.py", "-n", "4", "--keep", "3"]
    cmd = rt.compose_wsl_command("/mnt/e/repo", argv)
    assert cmd.startswith("cd /mnt/e/repo && python3 scripts/run_tests.py ")
    for token in ["--files", "tests/test_a.py", "tests/test_b.py", "-n", "4", "--keep", "3"]:
        assert token in cmd.split(), (token, cmd)
    assert "\\" not in cmd  # Windows path separators normalised for bash


def test_compose_wsl_command_with_no_args_is_the_bare_full_run() -> None:
    assert rt.compose_wsl_command("/mnt/e/repo", []) == (
        "cd /mnt/e/repo && python3 scripts/run_tests.py"
    )


def test_wsl_repo_path_maps_drive_letters() -> None:
    assert rt.wsl_repo_path(Path(r"E:\a\b c\repo")) == "/mnt/e/a/b c/repo"
    assert rt.wsl_repo_path(Path("/home/x/repo")) is None


# --- clone file list: clone == hashed tree by construction ------------------
@pytest.mark.skipif(
    shutil.which("rsync") is None,
    reason="rsync not on PATH — the ext4 clone path is WSL-only and never runs here",
)
def test_sync_prunes_stale_and_seeds_lockfile(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    (repo / ".gitignore").write_text("uv.lock\n", encoding="utf-8")
    (repo / "uv.lock").write_text("LOCK\n", encoding="utf-8")
    (repo / "sub").mkdir()
    (repo / "sub" / "b.py").write_text("b = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")

    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / ".venv").mkdir()  # clone-local infra, must survive
    (clone / ".venv" / "python").write_text("py", encoding="utf-8")
    (clone / "stale.txt").write_text("stale", encoding="utf-8")
    (clone / "sub").mkdir()
    (clone / "sub" / "stale.py").write_text("stale", encoding="utf-8")

    rt.sync_to_clone(repo, clone)
    assert (clone / "a.txt").is_file()
    assert (clone / "sub" / "b.py").is_file()
    assert (clone / "uv.lock").read_text(encoding="utf-8") == "LOCK\n"  # seeded
    assert (clone / ".venv" / "python").is_file()  # infra preserved
    assert not (clone / "stale.txt").exists()  # extraneous pruned
    assert not (clone / "sub" / "stale.py").exists()

    # A file removed in the repo disappears from the clone on the next sync.
    (repo / "a.txt").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "rm")
    rt.sync_to_clone(repo, clone)
    assert not (clone / "a.txt").exists()
    assert (clone / ".venv" / "python").is_file()


# --- A3: clone-path guard ---------------------------------------------------
def test_clone_guard_accepts_a_cache_path(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    target = (Path.home() / ".cache" / "wnmt-tests" / "wnmt-guard-test").resolve()
    assert rt.resolve_clone_dir(repo, str(target)) == target
    default = rt.resolve_clone_dir(repo, None)
    assert default == (Path.home() / ".cache" / "wnmt-tests" / "repo").resolve()


def test_clone_guard_refuses_the_repo_itself(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(rt.ClonePathError):
        rt.resolve_clone_dir(repo, str(repo))


def test_clone_guard_refuses_a_path_outside_the_cache(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(rt.ClonePathError):
        rt.resolve_clone_dir(repo, str(tmp_path / "elsewhere"))


def test_main_refuses_bad_clone_path_with_exit_2(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    if rt.detect_host(rt.repo_root()) != "wsl":
        pytest.skip("the ext4 clone path is only used on WSL")
    fake_repo = tmp_path / "repo"
    fake_repo.mkdir()
    # Isolate from the real repo's git state (there may be no checkout to
    # hash, e.g. when this test itself runs inside the ext4 clone).
    monkeypatch.setattr(rt, "repo_root", lambda: fake_repo)
    monkeypatch.setattr(rt, "compute_commit", lambda repo: "0" * 40)
    monkeypatch.setattr(rt, "compute_tree_hash", lambda repo: "0" * 40)
    monkeypatch.setattr(rt, "head_tree_hash", lambda repo: "0" * 40)
    assert rt.main(["--clone-dir", str(fake_repo)]) == 2
    assert "refus" in capsys.readouterr().err.lower()
    assert rt.main(["--clone-dir", str(tmp_path / "elsewhere")]) == 2
    assert "refus" in capsys.readouterr().err.lower()


# --- A2: flock on the clone -------------------------------------------------
def test_clone_lock_is_exclusive(tmp_path: Path) -> None:
    if rt.fcntl is None:
        pytest.skip("fcntl unavailable on this platform")
    clone = tmp_path / "clone"
    clone.mkdir()
    first = rt.acquire_clone_lock(clone)
    assert (clone / ".lock").is_file()
    second = os.open(str(clone / ".lock"), os.O_CREAT | os.O_RDWR)
    try:
        with pytest.raises(OSError) as exc:
            rt.fcntl.flock(second, rt.fcntl.LOCK_EX | rt.fcntl.LOCK_NB)
        assert exc.value.errno in (errno.EAGAIN, errno.EACCES)
    finally:
        os.close(second)
        rt.fcntl.flock(first, rt.fcntl.LOCK_UN)
        os.close(first)


def test_clone_lock_second_caller_waits_then_proceeds(tmp_path: Path, capsys) -> None:
    if rt.fcntl is None:
        pytest.skip("fcntl unavailable on this platform")
    clone = tmp_path / "clone"
    clone.mkdir()
    first = rt.acquire_clone_lock(clone)
    acquired: dict[str, int] = {}

    def second() -> None:
        acquired["fd"] = rt.acquire_clone_lock(clone)

    worker = threading.Thread(target=second)
    worker.start()
    try:
        time.sleep(0.3)
        assert worker.is_alive(), "the second caller must block while held"
        rt.fcntl.flock(first, rt.fcntl.LOCK_UN)
        os.close(first)
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert "waiting" in capsys.readouterr().err
    finally:
        if "fd" in acquired:
            rt.fcntl.flock(acquired["fd"], rt.fcntl.LOCK_UN)
            os.close(acquired["fd"])


# --- the `--files` .js branch ([ap:SFK1C9]): partition, node, exit-code fold ---
def _write_js_harness(repo: Path, name: str, exit_code: int) -> str:
    """A minimal dependency-free harness under tests/js/; returns its rel path."""
    js_dir = repo / "tests" / "js"
    js_dir.mkdir(parents=True, exist_ok=True)
    rel = f"tests/js/{name}"
    (js_dir / name).write_text(
        f"console.log('harness {name}');\nprocess.exit({exit_code});\n",
        encoding="utf-8",
    )
    return rel


def test_partition_file_targets_splits_by_extension() -> None:
    py, js = rt.partition_file_targets(
        ["tests/test_a.py", "tests/js/h1.js", "tests/js/h2.js", "tests/test_b.py"]
    )
    assert py == ["tests/test_a.py", "tests/test_b.py"]  # order preserved
    assert js == ["tests/js/h1.js", "tests/js/h2.js"]


def test_partition_file_targets_py_only_and_js_only() -> None:
    assert rt.partition_file_targets(["tests/test_a.py"]) == (["tests/test_a.py"], [])
    assert rt.partition_file_targets(["tests/js/h1.js"]) == ([], ["tests/js/h1.js"])
    assert rt.partition_file_targets([]) == ([], [])


def test_partition_file_targets_keeps_node_ids_and_other_suffixes_on_pytest() -> None:
    """Everything that is not `.js` keeps today's behaviour: pytest sees it
    (pytest node ids, stray non-test files — pytest errors on those, as before).
    A directory whose NAME ends in `.js` must not confuse the suffix check."""
    py, js = rt.partition_file_targets(
        ["tests/test_a.py::test_x", "tests/js/README.md", "tests/js.d/odd.py"]
    )
    assert js == []
    assert py == ["tests/test_a.py::test_x", "tests/js/README.md", "tests/js.d/odd.py"]


def test_partition_file_targets_accepts_uppercase_js_suffix() -> None:
    py, js = rt.partition_file_targets(["tests/js/H1.JS"])
    assert js == ["tests/js/H1.JS"] and py == []


def test_fold_js_results_counts_exit_codes_not_summary_lines() -> None:
    """JS results are exit-code accounting: one harness = one passed/failed
    unit, failing harnesses NAMED in failed_tests, first nonzero exit wins."""
    counts = {"passed": 5, "failed": 0, "skipped": 2, "errors": 0, "xfailed": 0}
    failed_tests = ["tests/test_a.py::test_x"]  # a pytest failure stays first
    js_exit = rt.fold_js_results(
        counts,
        failed_tests,
        [
            ("tests/js/h1.js", 0),
            ("tests/js/h2.js", 1),
            ("tests/js/h3.js", 2),
        ],
    )
    assert counts == {"passed": 6, "failed": 2, "skipped": 2, "errors": 0, "xfailed": 0}
    assert js_exit == 1  # the FIRST nonzero code, not the last
    assert failed_tests == [
        "tests/test_a.py::test_x",
        "tests/js/h2.js (node exit 1)",
        "tests/js/h3.js (node exit 2)",
    ]


def test_fold_js_results_all_green_leaves_everything_quiet() -> None:
    counts = {"passed": 0, "failed": 0, "skipped": 0, "errors": 0, "xfailed": 0}
    failed_tests: list[str] = []
    assert rt.fold_js_results(counts, failed_tests, [("tests/js/h1.js", 0)]) == 0
    assert counts["passed"] == 1 and counts["failed"] == 0
    assert failed_tests == []


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_run_js_harness_captures_exit_code_and_output(tmp_path: Path) -> None:
    node = shutil.which("node")
    (tmp_path / "ok.js").write_text(
        "console.log('ALL PASS');process.exit(0);\n", encoding="utf-8"
    )
    (tmp_path / "bad.js").write_text(
        "console.error('1 FAILURES');process.exit(3);\n", encoding="utf-8"
    )
    code, out, dur = rt.run_js_harness(node, "ok.js", tmp_path)
    assert code == 0 and "ALL PASS" in out and dur >= 0.0
    code, out, _ = rt.run_js_harness(node, "bad.js", tmp_path)
    assert code == 3 and "1 FAILURES" in out  # the REAL node exit code survives


def test_format_run_log_includes_js_sections_and_omits_absent_passes() -> None:
    log = rt.format_run_log(
        "wsl-ext4", "files", None, "", None, "",
        js_runs=[("node tests/js/h1.js", "ALL PASS\n")],
    )
    assert "# js harness: node tests/js/h1.js" in log
    assert "ALL PASS" in log
    assert "pass 1" not in log  # a .js-only run never started pytest
    # The pre-existing pytest shape is unchanged.
    log2 = rt.format_run_log(
        "wsl-ext4", "files", "pytest cmd", "3 passed in 0.1s\n", None, ""
    )
    assert "# pass 1 (parallel): pytest cmd" in log2
    assert "3 passed in 0.1s" in log2
    assert "js harness" not in log2


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_main_files_js_only_never_starts_pytest(
    temp_repo: Path, monkeypatch, capsys
) -> None:
    """The trap this branch must not fall into: an empty pytest target list
    means 'collect the WHOLE suite', so a .js-only --files run must skip the
    pytest pass entirely and still write one folded receipt."""
    # main() derives the repo from its own file location (inside the ext4
    # clone, which is not a git repo) — point it at the temp repo instead.
    monkeypatch.setattr(rt, "repo_root", lambda: temp_repo)
    rel = _write_js_harness(temp_repo, "ok.js", 0)

    def _no_pytest(*args, **kwargs):
        raise AssertionError("pytest must not run for a .js-only --files set")

    monkeypatch.setattr(rt, "run_pytest", _no_pytest)
    assert rt.main(["--in-place", "--files", rel]) == 0
    receipt = rt.load_receipt(temp_repo)
    assert receipt["tier"] == "files"
    assert receipt["files"] == [rel]
    assert receipt["pytest_exit"] == 0
    assert receipt["passed"] == 1 and receipt["failed"] == 0  # exit-code fold
    assert receipt["failed_tests"] == []
    assert rel in receipt["command"] and "pytest" not in receipt["command"]
    log = (temp_repo / rt.LOG_REL).read_text(encoding="utf-8")
    assert "# js harness:" in log and "pass 1" not in log


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_main_files_js_failure_makes_a_red_receipt_naming_the_harness(
    temp_repo: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(rt, "repo_root", lambda: temp_repo)
    rel = _write_js_harness(temp_repo, "bad.js", 3)

    def _no_pytest(*args, **kwargs):
        raise AssertionError("pytest must not run for a .js-only --files set")

    monkeypatch.setattr(rt, "run_pytest", _no_pytest)
    assert rt.main(["--in-place", "--files", rel]) == 1  # the wrapper goes red
    receipt = rt.load_receipt(temp_repo)
    assert receipt["failed"] == 1 and receipt["passed"] == 0
    assert receipt["pytest_exit"] == 3  # the REAL node exit code, folded
    assert receipt["failed_tests"] == [f"{rel} (node exit 3)"]  # harness NAMED
    log = (temp_repo / rt.LOG_REL).read_text(encoding="utf-8")
    assert "harness bad.js" in log  # a red receipt is diagnosable from its log


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_main_files_mixed_py_and_js_partitions_targets(
    temp_repo: Path, monkeypatch, capsys
) -> None:
    """Mixed set: pytest sees ONLY the .py side; node runs the .js side; one
    receipt accounts for both."""
    monkeypatch.setattr(rt, "repo_root", lambda: temp_repo)
    rel = _write_js_harness(temp_repo, "ok.js", 0)
    calls: list[list[str]] = []

    def fake_run_pytest(py, args, cwd, extra_env=None):
        calls.append(list(args))
        return 0, (
            "================ slowest durations ================\n"
            "0.02s call tests/test_a.py::test_one\n"
            "0.01s setup tests/test_a.py::test_one\n"
            "0.00s call tests/test_a.py::test_two\n"
            "2 passed in 0.05s\n"
        ), 0.05

    monkeypatch.setattr(rt, "run_pytest", fake_run_pytest)
    assert rt.main(["--in-place", "--files", "tests/test_a.py", rel]) == 0
    assert len(calls) == 1
    assert "tests/test_a.py" in calls[0]
    assert rel not in calls[0]  # the .js target never reaches pytest
    assert "--durations=0" in calls[0] and "--durations-min=0" in calls[0]
    receipt = rt.load_receipt(temp_repo)
    assert receipt["passed"] == 3  # 2 pytest + 1 node harness
    assert receipt["failed"] == 0 and receipt["pytest_exit"] == 0
    assert "pytest" in receipt["command"] and rel in receipt["command"]
    assert " ; " in receipt["command"]  # both invocations named
    assert receipt["file_durations_s"] == {"parallel": {"tests/test_a.py": 0.03}, "timing": {}}
    assert receipt["test_durations_s"]["parallel"] == {
        "tests/test_a.py::test_one": 0.03, "tests/test_a.py::test_two": 0.0,
    }
    output = capsys.readouterr().out
    assert "slowest files (parallel, summed phase seconds)" in output
    assert output.strip().splitlines()[-1].startswith("==> receipt ")


def test_main_files_js_without_node_fails_closed(
    temp_repo: Path, monkeypatch, capsys
) -> None:
    """No node on PATH is a loud red receipt (exit 127, harness named), never
    a silent skip — the JS mutation check must not vanish quietly."""
    monkeypatch.setattr(rt, "repo_root", lambda: temp_repo)
    rel = _write_js_harness(temp_repo, "ok.js", 0)
    monkeypatch.setattr(rt, "shutil", types.SimpleNamespace(which=lambda name: None))
    assert rt.main(["--in-place", "--files", rel]) == 1
    assert "not found" in capsys.readouterr().err.lower()
    receipt = rt.load_receipt(temp_repo)
    assert receipt["failed"] == 1 and receipt["passed"] == 0
    assert receipt["pytest_exit"] == rt.NODE_NOT_FOUND_EXIT == 127
    assert receipt["failed_tests"] == [f"{rel} (node exit 127)"]
