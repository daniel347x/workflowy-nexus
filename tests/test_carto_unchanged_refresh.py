"""C11.2 witnesses: a refresh skips every unchanged source file.

Specification: the C11.2 ``## Specification`` in [ap:IR931K] (rev 1, amended).
After one successful mapping establishes FILE-header receipts, a second job
over the same bytes must send nothing, map nothing, read each eligible source
file once and owe no terminal cache export.

These witnesses drive the real daemon job harness
(``real_job_environment`` / ``launch_real_job``): the real client, parser,
governor, reconcile engine and an HTTP-only account probe. Nothing fakes a
successful reconcile; the witnesses are the probe account's own state and the
physical source reads counted at ``open``.

Harness facts this file relies on (not production behaviour):

* The fixture normally borrows one warm lineage for PRE freshness. The folder
  acceptance witness first fetches the probe account through the real export
  codec and epoch adoption; the job then selects that basis. Other witnesses
  count freshness selection events. Terminal export obligations are asserted
  through zero mutating sends, ``cache_refresh_required`` and the control's
  may-have-effects latch.
* The account probe models parent changes for MOVE but not sibling order, so
  the one reorder witness installs a faithful top/bottom placement model and
  republishes the account between jobs (what the next PRE export is).
* The terminal memory cooldown is cleared between jobs with the existing
  fixture pattern (``locks._LOCKS.cooldowns.clear()``), never by sleeping.
"""

from __future__ import annotations

import asyncio
import builtins
import copy
import hashlib
import io
import json
import os
import re
import threading
from pathlib import Path

import pytest

import nexus_map_codebase as nmc
from n05_region_harness import publish_fixture_nodes
from n07_job_harness import real_job_environment, scrubbed_runtime, launch_real_job, real_note_edit  # noqa: F401
from test_beacon_integration_contract import _joined_complete_detail
from test_carto_refresh_export_reads import _PhysicalReadSpy, _assert_single_physical_read
from workflowy_mcp import beacon_refresh_support as support
from workflowy_mcp import mutation_locks as locks
from workflowy_mcp import server as srv
from workflowy_mcp.client import api_client_nexus as acn
from workflowy_mcp.client import workflowy_move_reconcile as driver
from workflowy_mcp.coherence.operation_cache import cache_operation_boundary

WAIT = 60.0


# ---------------------------------------------------------------------------
# Small value helpers
# ---------------------------------------------------------------------------


def _realpath(path):
    raw = os.fspath(path)
    if isinstance(raw, bytes):
        raw = os.fsdecode(raw)
    return os.path.realpath(raw)


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _relpath(env, path):
    return os.path.relpath(_realpath(path), _realpath(env.repo)).replace(os.sep, "/")


def _note_first_line(note):
    lines = str(note or "").splitlines()
    return lines[0].strip() if lines else ""


def _under_folder(env, node):
    """True when this node lives in the fixture's mapped folder subtree."""
    seen = set()
    current = node
    while current is not None:
        identifier = str(current.get("id"))
        if identifier == str(env.ids["folder"]):
            return True
        if identifier in seen:
            return False
        seen.add(identifier)
        parent = current.get("parent_id")
        current = env.probe.nodes.get(str(parent)) if parent else None
    return False


def _file_node(env, path):
    """The one FILE node whose owned header names this repository path."""
    relpath = path if not os.path.isabs(str(path)) else _relpath(env, path)
    matches = []
    for node in env.probe.nodes.values():
        if not _under_folder(env, node):
            continue
        note = node.get("note") or ""
        if acn._file_note_header(note) is None:
            continue
        value = _note_first_line(note).split(":", 1)[1].strip() if ":" in _note_first_line(note) else ""
        if value == relpath:
            matches.append(node)
    assert len(matches) == 1, (relpath, [node.get("name") for node in matches])
    return matches[0]


def _mapped_files(env):
    """Repository files in the fixture folder that carry a Path FILE node."""
    files = {}
    for node in env.probe.nodes.values():
        if not _under_folder(env, node):
            continue
        note = node.get("note") or ""
        if acn._file_note_header(note) is None:
            continue
        value = _note_first_line(note).split(":", 1)[1].strip()
        if os.path.isabs(value):
            absolute = value
        else:
            absolute = os.path.join(str(env.repo), *value.split("/"))
        if os.path.isfile(absolute):
            files[_realpath(absolute)] = node
    return files


def _children(env, parent_id):
    rows = [node for node in env.probe.nodes.values() if node.get("parent_id") == parent_id]
    return sorted(rows, key=lambda node: (node.get("priority") is None, node.get("priority") or 0))


# ---------------------------------------------------------------------------
# Receipts
# ---------------------------------------------------------------------------


def _receipt_note(env, path):
    return _file_node(env, path).get("note") or ""


def _receipt(env, path):
    """The one owned successful-map receipt, read by the shared header reader."""
    note = _receipt_note(env, path)
    header = acn._file_note_header(note)
    assert header is not None, (path, note)
    assert len(header["receipt_lines"]) == 1, (path, note)
    payload = header["receipt"]
    assert isinstance(payload, dict), (path, note)
    return payload


def _receipt_lines(note):
    header = acn._file_note_header(note)
    if header is None:
        return []
    lines = str(note or "").splitlines()
    return [lines[index] for index in header["receipt_lines"]]


def _assert_receipt(receipt, path):
    assert receipt.get("schema") == 1, receipt
    assert receipt.get("source_sha256") == _sha256(path), receipt
    for key in ("mapping_version", "source_path_sha256", "tree_sha256"):
        assert re.fullmatch(r"[0-9a-f]+", str(receipt.get(key) or "")), (key, receipt.get(key))
    count = receipt.get("line_count")
    assert isinstance(count, int) and not isinstance(count, bool), receipt
    assert count == len(Path(path).read_text(encoding="utf-8").splitlines()), receipt


# ---------------------------------------------------------------------------
# Rows and summaries
# ---------------------------------------------------------------------------


def _rows_by_path(run):
    rows = run.summary.get("files")
    assert isinstance(rows, list) and rows, run.summary
    return {_realpath(row["file"]): row for row in rows}


def _row_for(run, path):
    rows = _rows_by_path(run)
    target = _realpath(path)
    assert target in rows, (target, sorted(rows))
    return rows[target]


def _assert_skipped_row(row, path):
    """Clause 2's completed unchanged row, exactly."""

    assert row["status"] == "completed", row
    assert row["success"] is True, row
    assert row["skipped_unchanged"] is True, row
    assert row["changed"] is False, row
    assert not row.get("warnings"), row.get("warnings")
    assert not row.get("events"), row.get("events")
    assert not row.get("findings"), row.get("findings")
    for key in ("nodes_created", "nodes_updated", "nodes_deleted", "nodes_moved"):
        assert row.get(key, 0) == 0, (key, row.get(key))
    assert row.get("api_calls", 0) == 0, row.get("api_calls")
    assert row.get("file_sha256") == _sha256(path), row.get("file_sha256")
    assert row.get("source_files_hashed") == 1, row.get("source_files_hashed")
    target = row.get("check_target") or {}
    assert target.get("verb") == "check", target
    assert _realpath((target.get("params") or {}).get("file_path", "")) == _realpath(path), target


def _assert_unchanged_summary(run, paths):
    summary = run.summary
    assert run.terminal["status"] == "completed", run.terminal
    assert run.detail.get("status") == "completed", run.detail.get("status")
    assert run.detail.get("outcome") == "completed", run.detail.get("outcome")
    assert run.detail.get("has_warnings") is False, run.detail.get("has_warnings")
    assert summary.get("status") == "completed", summary
    assert summary.get("success") is True, summary
    assert summary.get("warnings_total") == 0, summary.get("warnings_total")
    assert summary.get("failed") == 0 and summary.get("skipped") == 0, summary
    assert summary.get("files_skipped_unchanged") == len(paths), summary.get("files_skipped_unchanged")
    assert summary.get("source_files_hashed") == len(paths), summary.get("source_files_hashed")
    assert summary.get("changed") is False, summary.get("changed")
    assert summary.get("files_changed") == [], summary.get("files_changed")
    rows = _rows_by_path(run)
    assert set(rows) == set(paths), (set(rows) ^ set(paths))
    for path in paths:
        _assert_skipped_row(rows[path], path)


# ---------------------------------------------------------------------------
# Physical read + parser witnesses
# ---------------------------------------------------------------------------


class _Witness:
    """Count physical source reads and parser/reconcile/source-artifact calls.

    Reads are counted at ``builtins.open`` and ``io.open`` (pathlib funnels
    through ``io.open``), restricted to files beneath ``env.repo``; evidence is
    written outside the repository, so it can never satisfy the count. Cached
    subtree projections are not file reads and never count.
    """

    def __init__(self, repo):
        self._root = _realpath(repo) + os.sep
        self._lock = threading.Lock()
        self.reads = {}
        self.prepares = []
        self.maps = []
        self.reconciles = []
        self.artifacts = []

    def install(self, monkeypatch):
        counting = self._counting_open
        real_builtin = builtins.open
        real_io = io.open

        def builtin_open(file, mode="r", *args, **kwargs):
            counting(file, mode)
            return real_builtin(file, mode, *args, **kwargs)

        def io_open(file, mode="r", *args, **kwargs):
            counting(file, mode)
            return real_io(file, mode, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", builtin_open)
        monkeypatch.setattr(io, "open", io_open)

        real_prepare = support.prepare_beacon_source
        real_map = nmc.map_source_snapshot
        real_reconcile = driver.reconcile_tree
        real_artifact = acn._write_carto_file_artifact
        witness = self

        def prepare(*args, **kwargs):
            witness.prepares.append(_realpath(args[0]))
            return real_prepare(*args, **kwargs)

        def mapped(*args, **kwargs):
            canonical = getattr(args[0], "canonical_path", None)
            witness.maps.append(None if canonical is None else _realpath(canonical))
            return real_map(*args, **kwargs)

        async def reconcile(*args, **kwargs):
            witness.reconciles.append(kwargs.get("parent_uuid"))
            return await real_reconcile(*args, **kwargs)

        def artifact(kind, values):
            witness.artifacts.append((kind, str((values or {}).get("path") or "")))
            return real_artifact(kind, values)

        monkeypatch.setattr(support, "prepare_beacon_source", prepare)
        monkeypatch.setattr(nmc, "map_source_snapshot", mapped)
        monkeypatch.setattr(driver, "reconcile_tree", reconcile)
        monkeypatch.setattr(acn, "_write_carto_file_artifact", artifact)
        return self

    def _counting_open(self, file, mode):
        try:
            key = _realpath(file)
        except (TypeError, ValueError):
            return
        if not key.startswith(self._root):
            return
        if os.path.basename(key) == ".nexusignore":
            return
        if "r" not in str(mode) or "+" in str(mode):
            return
        with self._lock:
            self.reads[key] = self.reads.get(key, 0) + 1

    def reset(self):
        with self._lock:
            self.reads = {}
            self.prepares = []
            self.maps = []
            self.reconciles = []
            self.artifacts = []

    def snapshot(self):
        """Freeze the job's read counts before assertion helpers read a file."""
        with self._lock:
            return dict(self.reads)

    def count(self, path):
        return self.reads.get(_realpath(path), 0)

    def artifact_kinds(self):
        return {kind for kind, _path in self.artifacts}


# ---------------------------------------------------------------------------
# Job runner
# ---------------------------------------------------------------------------


def _prepare_repository(env):
    """Make every fixture source file healthy before the baseline mapping."""
    (env.repo / "broken.py").write_text("def broken():\n    return 0\n", encoding="utf-8")


async def _run(env, family="folder"):
    """Launch one real job after clearing this fixture's terminal cooldown."""

    # Existing fixture pattern (test_cut_2b_memory_plane): the post-terminal
    # memory cooldown is what blocks an identical second admission.
    locks._LOCKS.cooldowns.clear()
    event_start = len(env.events)
    ack = await launch_real_job(env, family)
    assert ack.get("success"), ack
    job_id = ack["job_id"]
    await asyncio.wait_for(env.tasks[job_id], WAIT)
    await asyncio.sleep(0)
    assert not env.probe.violations, env.probe.violations
    detail = await _joined_complete_detail(job_id)
    control = env.controls[job_id]
    return _Run(env=env, job_id=job_id, ack=ack, detail=detail,
                terminal=control.terminal_result, control=control,
                events=env.events[event_start:])


class _Run:
    def __init__(self, *, env, job_id, ack, detail, terminal, control, events):
        self.env = env
        self.job_id = job_id
        self.ack = ack
        self.detail = detail
        self.terminal = terminal
        self.control = control
        self.events = events

    @property
    def summary(self):
        return self.detail.get("result_summary") or {}

    def sends(self):
        return [event for event in self.env.events
                if event.get("job") == self.job_id and event.get("kind") == "send"]

    def freshness(self):
        # Ordinary PRE runs before admission creates the job context. Count
        # this launch's event window, not a job id the PRE event cannot carry.
        return [event for event in self.events if event.get("kind") == "freshness"]


async def _baseline(env, *, witness=None):
    """One real folder job establishes a receipt for every healthy file."""

    if witness is not None:
        witness.reset()
    run = await _run(env, "folder")
    assert run.terminal["status"] in {"completed", "completed_with_warnings"}, run.terminal
    assert run.sends(), "the baseline folder job must map from source"
    if witness is not None:
        assert witness.prepares, "the baseline must prepare sources"
    files = _mapped_files(env)
    assert files, "the baseline left no mapped FILE nodes"
    for path in files:
        _assert_receipt(_receipt(env, path), path)
    return run


def _assert_no_writes(run):
    assert run.sends() == [], run.sends()
    assert run.freshness(), "the job must still take its PRE basis"
    assert run.terminal.get("cache_refresh_required") is False, run.terminal
    assert run.control.may_have_workflowy_effects is False, run.control.may_have_workflowy_effects


# ---------------------------------------------------------------------------
# Workflowy-side setup helpers (the probe account is Workflowy here)
# ---------------------------------------------------------------------------


def _sync_cache_from_account(env):
    """Publish the account's rows as the next PRE export would observe them."""
    publish_fixture_nodes(env.client, list(env.probe.nodes.values()))


async def _edit(env, key, **fields):
    async with cache_operation_boundary(env.client, f"c11-2-edit:{key}"):
        return await srv._node_edit_impl(env.ids.get(key, key), **fields)


async def _complete(env, key):
    async with cache_operation_boundary(env.client, f"c11-2-complete:{key}"):
        return await srv._node_complete_impl(env.ids.get(key, key))


def _model_move_order(env):
    """Account model: a top/bottom MOVE places the node in that visual slot.

    The fixture probe records the parent edge of a MOVE but not the sibling
    order Workflowy produces from ``position``; without this, the next export
    could never observe a converged reorder.
    """

    async def before_send(request, held, required):  # noqa: ARG001 - probe hook signature
        if request.method != "POST" or not request.url.path.rstrip("/").endswith("/move"):
            return
        body = json.loads(request.content) if request.content else {}
        parts = request.url.path.rstrip("/").split("/")
        node_id = parts[-2]
        parent = body.get("parent_id", body.get("parentId"))
        position = body.get("position") or "top"
        siblings = [row for row in env.probe.nodes.values()
                    if str(row.get("parent_id")) == str(parent) and str(row.get("id")) != str(node_id)]
        priorities = [int(row.get("priority") or 0) for row in siblings]
        if not priorities:
            env.probe.nodes[node_id]["priority"] = 0
        elif position == "top":
            env.probe.nodes[node_id]["priority"] = min(priorities) - 1
        else:
            env.probe.nodes[node_id]["priority"] = max(priorities) + 1

    env.probe.before_send = before_send


# ---------------------------------------------------------------------------
# The acceptance witness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unchanged_folder_refresh_sends_nothing_and_reads_each_source_once(
        real_job_environment, monkeypatch):
    env = real_job_environment
    _prepare_repository(env)
    witness = _Witness(env.repo).install(monkeypatch)
    await _baseline(env, witness=witness)

    files = _mapped_files(env)
    assert len(files) == 5, sorted(os.path.basename(path) for path in files)
    notes = {path: _receipt_note(env, path) for path in files}
    assert len({_receipt(env, path)["mapping_version"] for path in files}) == 1, (
        "one daemon mapping version establishes every receipt")
    node_state = copy.deepcopy(env.probe.nodes)
    witness.reset()
    export_reads = _PhysicalReadSpy().install(monkeypatch)
    # The shared probe models node CRUD, not the full-export endpoint. Extend
    # its HTTP account model here, leaving the real fetch, codec, publication
    # and local adoption intact. Without this route it retries a KeyError.
    import httpx

    original_request = env.probe.request
    export_fetches = []

    async def account_request(request):
        if request.method == "GET" and request.url.path.endswith("/nodes-export"):
            export_fetches.append(request.url.path)
            return httpx.Response(200, json={"nodes": copy.deepcopy(list(env.probe.nodes.values()))})
        return await original_request(request)

    monkeypatch.setattr(env.probe, "request", account_request)
    # Exercise the actual network-export codec and epoch adoption, not just
    # the fixture's borrowed warm view. The job's PRE selector then captures
    # this fresh basis. Its terminal zero-send proof must add no second export.
    preflight = await asyncio.wait_for(
        env.client.refresh_nodes_export_cache(
            max_retries=1, refresh_kind="carto_preflight", settle_seconds=0,
        ),
        WAIT,
    )
    assert preflight["success"] is True, preflight
    candidate = preflight["base_snapshot_path"]
    sends_before = len(env.probe.sends)
    run = await _run(env, "folder")
    counts = witness.snapshot()

    _assert_no_writes(run)
    assert len(run.freshness()) == 1, run.freshness()
    assert env.probe.sends[sends_before:] == []
    _assert_unchanged_summary(run, files)
    assert witness.prepares == [] and witness.maps == []
    assert witness.reconciles == []
    _assert_single_physical_read(export_reads, candidate)
    assert len(export_fetches) == 1, export_fetches
    assert not ({"source", "journal-open", "retention"} & witness.artifact_kinds())
    for path in files:
        assert counts.get(_realpath(path), 0) == 1, (path, counts.get(_realpath(path), 0))
        assert _receipt_note(env, path) == notes[path], path
        receipt = _receipt(env, path)
        _assert_receipt(receipt, path)
        # Clause 7: only the owned receipt line is hidden from the preview parse.
        line = _receipt_lines(notes[path])[0]
        rendered = json.dumps(acn.parse_cartographer_note_for_preview(notes[path]), ensure_ascii=False)
        assert line.split(":", 1)[0] not in rendered, path
        assert receipt["tree_sha256"] not in rendered, path
    assert env.probe.nodes == node_state, "a skipped refresh wrote the account"


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["file", "ast"])
async def test_unchanged_single_file_refresh_skips(real_job_environment, monkeypatch, family):
    """Direct FILE and descendant-resolved F12+1 both reuse the receipt."""
    env = real_job_environment
    _prepare_repository(env)
    witness = _Witness(env.repo).install(monkeypatch)
    await _baseline(env, witness=witness)

    files = _mapped_files(env)
    target = _realpath(env.repo / "source.py")
    notes = {path: _receipt_note(env, path) for path in files}
    sends_before = len(env.probe.sends)

    witness.reset()
    run = await _run(env, family)
    counts = witness.snapshot()

    _assert_no_writes(run)
    assert env.probe.sends[sends_before:] == []
    row = _row_for(run, target) if "files" in run.summary else run.summary
    assert _realpath(row["file"]) == target, row.get("file")
    _assert_skipped_row(row, target)
    assert witness.prepares == [] and witness.maps == [] and witness.reconciles == []
    # AST gestures retain their existing pre-refresh beacon-writeback read.
    # The FILE refresh itself hashes once and skips; the folder acceptance
    # above has no such gesture preparation and remains one physical read.
    assert counts.get(target, 0) == (2 if family == "ast" else 1), counts.get(target, 0)
    for path in files:
        assert _receipt_note(env, path) == notes[path], path


@pytest.mark.asyncio
async def test_same_length_edit_with_restored_mtime_remaps_then_settles(
        real_job_environment, monkeypatch):
    """Bytes decide, never size or mtime."""
    env = real_job_environment
    _prepare_repository(env)
    witness = _Witness(env.repo).install(monkeypatch)
    await _baseline(env, witness=witness)

    path = env.repo / "other.py"
    old = path.stat()
    # Same byte length, different bytes: only content can decide.
    path.write_text("def oth3r():\n    return 9\n", encoding="utf-8")
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    now = path.stat()
    assert now.st_size == old.st_size and now.st_mtime_ns == old.st_mtime_ns

    witness.reset()
    run = await _run(env, "folder")
    row = _row_for(run, path)
    assert row.get("skipped_unchanged") is not True, row
    assert row["status"] == "refreshed" and row["changed"] is True, row
    assert row["file_sha256"] == _sha256(path), row
    assert _realpath(path) in witness.prepares, witness.prepares
    _assert_receipt(_receipt(env, path), path)
    assert any("oth3r()" in str(node.get("name") or "") for node in env.probe.nodes.values()), (
        "the edited symbol must be remapped")
    for other in _mapped_files(env):
        if _realpath(other) != _realpath(path):
            assert _row_for(run, other).get("skipped_unchanged") is True, other

    witness.reset()
    settled = await _run(env, "folder")
    counts = witness.snapshot()
    _assert_no_writes(settled)
    _assert_unchanged_summary(settled, _mapped_files(env))
    for each in _mapped_files(env):
        assert counts.get(_realpath(each), 0) == 1, (each, counts.get(_realpath(each), 0))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["name", "note", "delete"])
async def test_workflowy_descendant_change_forces_disk_truth_remap(
        real_job_environment, monkeypatch, case):
    """A GUI name/note edit or child deletion invalidates the tree digest."""
    env = real_job_environment
    _prepare_repository(env)
    await _baseline(env)

    path = env.repo / "other.py"
    sentinel = env.ids["other-symbol"]
    if case == "note":
        await real_note_edit(env, "other-symbol", "AST_QUALNAME: other\nGUI edit")
    elif case == "name":
        await _edit(env, "other-symbol", name="ƒ renamed by GUI")
    else:
        remaining = [node for node in env.probe.nodes.values()
                     if str(node["id"]) != sentinel and str(node.get("parent_id")) != sentinel]
        env.probe.nodes = {node["id"]: node for node in remaining}
        publish_fixture_nodes(env.client, remaining)

    run = await _run(env, "folder")
    row = _row_for(run, path)
    assert row.get("skipped_unchanged") is not True, row
    assert row["changed"] is True and row["status"] == "refreshed", row
    _assert_receipt(_receipt(env, path), path)

    file_node = _file_node(env, "other.py")
    children = _children(env, file_node["id"])
    assert len(children) == 1, children
    assert "other()" in str(children[0].get("name") or ""), children
    assert str(children[0].get("note") or "").strip() == "AST_QUALNAME: other", children
    if case == "name":
        # The AST identity lives in the note, so the GUI rename keeps the UUID.
        assert str(children[0]["id"]) == sentinel, children
    if case == "delete":
        assert str(children[0]["id"]) != sentinel, "the deleted child must be recreated"

    settled = await _run(env, "folder")
    _assert_no_writes(settled)
    _assert_unchanged_summary(settled, _mapped_files(env))


@pytest.mark.asyncio
async def test_deleted_file_node_is_recreated_with_a_receipt_and_converges(
        real_job_environment, monkeypatch):
    """Deleting the FILE removes its receipt; the disk walk recreates it."""
    env = real_job_environment
    before_tree = "def other():\n    return 9\n\ndef second():\n    return 10\n"
    (env.repo / "other.py").write_text(before_tree, encoding="utf-8")
    _prepare_repository(env)
    await _baseline(env)

    path = env.repo / "other.py"
    old = _file_node(env, path)
    old_id = str(old["id"])
    remaining = [node for node in env.probe.nodes.values()
                 if str(node["id"]) != old_id and str(node.get("parent_id")) != old_id]
    env.probe.nodes = {node["id"]: node for node in remaining}
    publish_fixture_nodes(env.client, remaining)

    run = await _run(env, "folder")
    recreated = _file_node(env, path)
    assert str(recreated["id"]) != old_id, "recreation must mint a fresh FILE node"
    assert str(recreated.get("parent_id")) == str(env.ids["folder"]), recreated
    _assert_receipt(_receipt(env, path), path)
    row = _row_for(run, path)
    assert row.get("new_file") is True, row
    assert row["status"] == "refreshed" and row["changed"] is True, row
    assert [str(child.get("name") or "") for child in _children(env, recreated["id"])] == [
        "ƒ other()", "ƒ second()"], _children(env, recreated["id"])
    assert run.summary.get("new_files_created") == 1, run.summary.get("new_files_created")

    # The creation's desired order is the completed tree: the next job skips.
    settled = await _run(env, "folder")
    _assert_no_writes(settled)
    _assert_unchanged_summary(settled, _mapped_files(env))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["new", "renamed", "deleted"])
async def test_disk_file_add_rename_delete(real_job_environment, monkeypatch, case):
    """Added, renamed and deleted disk files keep normal Cartographer behaviour."""
    env = real_job_environment
    _prepare_repository(env)
    await _baseline(env)
    files_before = set(_mapped_files(env))

    if case == "new":
        target = env.repo / "extra.py"
        target.write_text("def extra():\n    return 4\n", encoding="utf-8")
    elif case == "renamed":
        target = env.repo / "renamed.py"
        os.rename(env.repo / "other.py", target)
    else:
        target = env.repo / "broken.py"
        os.unlink(target)

    run = await _run(env, "folder")
    if case == "new":
        assert run.summary.get("new_files_created") == 1, run.summary.get("new_files_created")
        _assert_receipt(_receipt(env, target), target)
        assert _row_for(run, target).get("new_file") is True, _row_for(run, target)
    elif case == "renamed":
        assert run.summary.get("files_deleted") == 1, run.summary.get("files_deleted")
        assert run.summary.get("new_files_created") == 1, run.summary.get("new_files_created")
        _assert_receipt(_receipt(env, target), target)
        assert not [node for node in env.probe.nodes.values()
                    if _note_first_line(node.get("note")) == "Path: other.py"]
    else:
        assert run.summary.get("files_deleted") == 1, run.summary.get("files_deleted")
        assert not [node for node in env.probe.nodes.values()
                    if _note_first_line(node.get("note")) == "Path: broken.py"]

    expected = _mapped_files(env)
    assert set(expected) != files_before, "the disk mutation must change the mapped tree"
    settled = await _run(env, "folder")
    _assert_no_writes(settled)
    _assert_unchanged_summary(settled, expected)


@pytest.mark.asyncio
async def test_nexusignore_add_skips_then_removal_decides_on_current_bytes(
        real_job_environment, monkeypatch):
    """Ignore selection runs before the skip; no ignored file is reread."""
    env = real_job_environment
    _prepare_repository(env)
    witness = _Witness(env.repo).install(monkeypatch)
    await _baseline(env, witness=witness)

    path = env.repo / "other.py"
    file_node = _file_node(env, path)
    receipt_before = _receipt_note(env, path)
    children_before = copy.deepcopy(_children(env, file_node["id"]))
    (env.repo / ".nexusignore").write_text("other.py\n", encoding="utf-8")
    path.write_text("def other2():\n    return 9\n", encoding="utf-8")

    witness.reset()
    run = await _run(env, "folder")
    counts = witness.snapshot()
    row = _row_for(run, path)
    assert row["status"] == "completed", row
    assert row.get("skipped_by_ignore") is True, row
    assert row.get("skipped_unchanged") is not True, row
    assert row.get("api_calls", 0) == 0, row.get("api_calls")
    assert counts.get(_realpath(path), 0) == 0, "an ignored file must never be reread"
    assert _realpath(path) not in witness.prepares
    assert run.sends() == [], run.sends()
    assert run.summary.get("files_skipped_unchanged") == len(_mapped_files(env)) - 1, run.summary
    assert _receipt_note(env, path) == receipt_before
    assert _children(env, file_node["id"]) == children_before

    os.unlink(env.repo / ".nexusignore")
    witness.reset()
    run2 = await _run(env, "folder")
    row2 = _row_for(run2, path)
    assert row2.get("skipped_unchanged") is not True, row2
    assert row2.get("skipped_by_ignore") is not True, row2
    assert row2["file_sha256"] == _sha256(path), row2
    assert _realpath(path) in witness.prepares, witness.prepares
    _assert_receipt(_receipt(env, path), path)
    assert any("other2()" in str(node.get("name") or "") for node in env.probe.nodes.values())

    witness.reset()
    settled = await _run(env, "folder")
    _assert_no_writes(settled)
    _assert_unchanged_summary(settled, _mapped_files(env))


@pytest.mark.asyncio
async def test_failed_parse_keeps_the_receipt_and_recovers(real_job_environment, monkeypatch):
    """A failed source map never advances the receipt; a repair maps again."""
    env = real_job_environment
    _prepare_repository(env)
    await _baseline(env)

    path = env.repo / "broken.py"
    old_note = _receipt_note(env, path)
    old_receipt = _receipt(env, path)
    path.write_text("def broken(:\n", encoding="utf-8")

    failed = await _run(env, "folder")
    row = _row_for(failed, path)
    assert row["status"] == "failed", row
    assert row.get("skipped_unchanged") is not True, row
    assert _receipt_note(env, path) == old_note, "a failed map must leave the old receipt"
    for other in _mapped_files(env):
        if _realpath(other) != _realpath(path):
            assert _row_for(failed, other).get("skipped_unchanged") is True, other

    path.write_text("def broken():\n    return 0\n\ndef repaired():\n    return 1\n", encoding="utf-8")
    repaired = await _run(env, "folder")
    row = _row_for(repaired, path)
    assert row["status"] == "refreshed" and row["changed"] is True, row
    assert row["file_sha256"] == _sha256(path), row
    receipt = _receipt(env, path)
    assert receipt["source_sha256"] != old_receipt["source_sha256"], receipt
    _assert_receipt(receipt, path)
    assert any("repaired()" in str(node.get("name") or "") for node in env.probe.nodes.values())

    settled = await _run(env, "folder")
    _assert_no_writes(settled)
    _assert_unchanged_summary(settled, _mapped_files(env))


@pytest.mark.asyncio
async def test_completion_and_layout_are_excluded_from_the_skip(real_job_environment, monkeypatch):
    """Workflowy completion/layout never colour a successful-map comparison."""
    env = real_job_environment
    _prepare_repository(env)
    await _baseline(env)

    await _complete(env, "symbol")
    await _edit(env, "file", layout_mode="h2")
    node_state = copy.deepcopy(env.probe.nodes)
    assert node_state[env.ids["symbol"]].get("completedAt") is not None

    run = await _run(env, "folder")
    _assert_no_writes(run)
    _assert_unchanged_summary(run, _mapped_files(env))
    assert env.probe.nodes == node_state, "the skip must not rewrite completion or layout"
    assert env.probe.nodes[env.ids["symbol"]].get("completedAt") is not None


@pytest.mark.asyncio
async def test_workflowy_reorder_converges_to_disk_order_then_skips(
        real_job_environment, monkeypatch):
    """The receipt records the completed desired order, not a stale view."""
    env = real_job_environment
    _prepare_repository(env)
    await _baseline(env)

    file_node = _file_node(env, env.repo / "source.py")
    children = _children(env, file_node["id"])
    assert [str(child.get("name") or "") for child in children] == ["ƒ existing()", "ƒ added()"], children
    existing, added = children

    # The GUI reorder: the second sibling now sits first.
    env.probe.nodes[existing["id"]]["priority"] = 1
    env.probe.nodes[added["id"]]["priority"] = 0
    _sync_cache_from_account(env)
    _model_move_order(env)

    run = await _run(env, "folder")
    row = _row_for(run, env.repo / "source.py")
    assert row.get("skipped_unchanged") is not True, row
    assert row["nodes_moved"] >= 1, row
    assert [str(child["id"]) for child in _children(env, file_node["id"])] == [
        str(existing["id"]), str(added["id"])], "Workflowy applied the reconcile's moves"
    _assert_receipt(_receipt(env, env.repo / "source.py"), env.repo / "source.py")

    # The next PRE export observes the moved order; the receipt then matches.
    _sync_cache_from_account(env)
    settled = await _run(env, "folder")
    _assert_no_writes(settled)
    _assert_unchanged_summary(settled, _mapped_files(env))
    assert [str(child["id"]) for child in _children(env, file_node["id"])] == [
        str(existing["id"]), str(added["id"])]


@pytest.mark.asyncio
async def test_emoji_prefixed_descendant_counts_and_converges(real_job_environment, monkeypatch):
    """Every descendant counts, including a mapper-synthesized emoji node."""
    env = real_job_environment
    (env.repo / "lead.md").write_text(
        "Intro before headings.\n\n# Heading\n\nbody\n", encoding="utf-8")
    _prepare_repository(env)
    await _baseline(env)

    path = env.repo / "lead.md"
    node = _file_node(env, path)
    names = [str(child.get("name") or "") for child in _children(env, node["id"])]
    assert names[0] == "📄 Leading text", names
    assert "Heading" in names[1], names
    _assert_receipt(_receipt(env, path), path)

    settled = await _run(env, "folder")
    _assert_no_writes(settled)
    _assert_unchanged_summary(settled, _mapped_files(env))


@pytest.mark.asyncio
async def test_protection_removal_mutant_fails_the_skip_witness(
        real_job_environment, monkeypatch):
    """Sensitivity: without the comparison, a second job maps every file again.

    The comparison lives in the pure ``observe_carto_source``; forcing it to
    report a mismatch is the protection-removal mutant (no elaborate harness).
    An unchanged re-map of an already-correct graph sends nothing, so the
    witnesses that must fail are the parsing work and the completed-row shape.
    """
    env = real_job_environment
    _prepare_repository(env)
    witness = _Witness(env.repo).install(monkeypatch)
    await _baseline(env, witness=witness)

    from workflowy_mcp import carto_refresh

    real = carto_refresh.observe_carto_source

    def never_reusable(path, flat_nodes, file_node_id, header):
        observation = real(path, flat_nodes, file_node_id, header)
        observation["unchanged"] = False
        return observation

    witness.reset()
    with monkeypatch.context() as patch:
        patch.setattr(carto_refresh, "observe_carto_source", never_reusable)
        mutant = await _run(env, "folder")
    assert witness.prepares, "the mutant must fail the no-parse witness"
    assert witness.reconciles, "the mutant must fail the no-reconcile witness"
    files = _mapped_files(env)
    assert mutant.summary.get("files_skipped_unchanged") == 0, mutant.summary
    for path in files:
        assert _row_for(mutant, path).get("skipped_unchanged") is not True, path
        source = _row_for(mutant, path)
        assert source["status"] == "refreshed", source
    assert not [event for event in mutant.env.events
                if event.get("job") == mutant.job_id and event.get("kind") == "send"], (
        "an already-correct graph has nothing to write even when it is re-mapped")

    # With the comparison restored, the same bytes are reusable again.
    settled = await _run(env, "folder")
    _assert_no_writes(settled)
    _assert_unchanged_summary(settled, files)


@pytest.mark.asyncio
async def test_missing_or_malformed_receipt_maps_instead_of_refusing(
        real_job_environment, monkeypatch):
    """Protection-removal witness: without the receipt the skip cannot fire."""
    env = real_job_environment
    _prepare_repository(env)
    await _baseline(env)

    path = env.repo / "source.py"
    node = _file_node(env, path)
    note = node.get("note") or ""
    header = acn._file_note_header(note)
    assert header is not None and len(header["receipt_lines"]) == 1, note
    drop = set(header["receipt_lines"])
    stripped = "\n".join(line for index, line in enumerate(note.splitlines()) if index not in drop)
    env.probe.nodes[node["id"]]["note"] = stripped
    publish_fixture_nodes(env.client, list(env.probe.nodes.values()))
    sends_before = len(env.probe.sends)

    run = await _run(env, "folder")
    row = _row_for(run, path)
    assert row.get("skipped_unchanged") is not True, row
    assert row["changed"] is True, row
    assert env.probe.sends[sends_before:], "a receipt-less file must be mapped"
    _assert_receipt(_receipt(env, path), path)

    settled = await _run(env, "folder")
    _assert_no_writes(settled)
    _assert_unchanged_summary(settled, _mapped_files(env))
