"""Session-wide test-runtime isolation (S02 round 4, F1).

Two guarantees for the whole suite:

1. **Isolation.** ``WORKFLOWY_MCP_TEST_RUNTIME_DIR`` is set for the entire
   session, so ``get_runtime_base_dir()`` and ``get_cartographer_jobs_dir()``
   resolve beneath a private temp directory.  Because spawned subprocesses
   inherit the environment, real-subprocess tests are covered too — no test
   (client construction warm start, bootstrap, GC, or harness code) can
   write into the operator's real runtime/governance directories.

2. **Regression proof.** A before/after inventory of the REAL runtime
   directories (the per-user ``workflowy-mcp`` state home's
   ``cartographer_jobs`` and ``nodes_export_cache``) asserts the suite
   leaves them byte-identical: no new files, no deleted files, no mtime
   changes.  Pre-existing content is fine; drift is not.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

_TEST_RUNTIME_DIR = Path(tempfile.mkdtemp(prefix="workflowy-mcp-test-runtime-"))


def pytest_configure(config):  # noqa: ARG001 - pytest hook signature
    """Activate test-runtime isolation at COLLECTION time (S03 seal O1).

    The session-scoped fixture below activates at fixture setup, which is
    too late for any future module-scope client construction during test
    collection.  Setting the environment variable here (pytest's earliest
    hook) guarantees no collection-time code can touch the operator's real
    runtime/governance directories.
    """

    os.environ["WORKFLOWY_MCP_TEST_RUNTIME_DIR"] = str(_TEST_RUNTIME_DIR)


def _real_runtime_dirs() -> list[Path]:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if not base:
        return []
    root = Path(base) / "workflowy-mcp"
    return [root / "cartographer_jobs", root / "nodes_export_cache"]


def _inventory() -> dict[str, tuple[float, int]]:
    """Map of absolute file path -> (mtime, size) for the real runtime dirs."""

    entries: dict[str, tuple[float, int]] = {}
    for directory in _real_runtime_dirs():
        if not directory.exists():
            continue
        for path in directory.rglob("*"):
            if path.is_file():
                try:
                    stat = path.stat()
                except OSError:
                    continue
                entries[str(path)] = (stat.st_mtime, stat.st_size)
    return entries


@pytest.fixture(autouse=True, scope="session")
def _isolate_test_runtime_dirs():
    os.environ["WORKFLOWY_MCP_TEST_RUNTIME_DIR"] = str(_TEST_RUNTIME_DIR)
    yield
    os.environ.pop("WORKFLOWY_MCP_TEST_RUNTIME_DIR", None)


@pytest.fixture(autouse=True, scope="session")
def _prove_real_runtime_dirs_untouched():
    """Session-level fence: the real runtime dirs must be byte-identical
    before and after the suite (spec §16.7)."""

    before = _inventory()
    yield
    after = _inventory()
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(
        path for path in set(before) & set(after) if before[path] != after[path]
    )
    problems: list[str] = []
    if added:
        problems.append(f"NEW files in real runtime dirs: {added}")
    if removed:
        problems.append(f"REMOVED files from real runtime dirs: {removed}")
    if changed:
        problems.append(f"MODIFIED files in real runtime dirs: {changed}")
    assert not problems, (
        "Test suite leaked into the real runtime directories (§16.7). "
        + " | ".join(problems)
    )
