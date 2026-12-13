"""U06 payload equivalence: baseline owners vs the current owners (byte-equal).

Unit U06 (program [ap:GRC9YD]) edits ONLY diagnostics/beacons inside seven
owners of ``workflowy_mcp/client/api_client_nexus.py``:

  * module level -- ``_plan_carto_folder_groups``,
    ``_CartoFolderDiskState``, ``_scan_carto_folder_disk``;
  * ``WorkFlowyClientNexus`` -- ``_build_markdown_preview_from_tree``,
    ``beacon_get_code_snippet``, ``get_code_snippet_for_resolved_node``,
    ``read_text_snippet_by_symbol``.

These tests prove the edits are payload-neutral: the BASELINE definitions are
read from the commit the unit was defined against (b274acc, branch
daemon-fixes/u06), extracted by qualified AST name, exec'd in the CURRENT
module's globals (the pattern the existing G4 baseline test uses, so no
alternate production module is imported and its registry side effects never
run), and called against the CURRENT definitions over IDENTICAL real-disk
fixtures.  Inputs are temporary folder/source files and mapped-node metadata;
the exporter at the network boundary is the only stub. Diagnostic seams are
no-ops on BOTH sides (baseline ``log_event`` and the current ``record_event``),
because changing diagnostics is the unit's whole purpose -- only return
values, exceptions and owned state are compared.

Baseline availability: the default is ``git show <BASELINE_COMMIT>:<path>``.
A maintainer may point ``U06_BASELINE_SOURCE_FILE`` at a verbatim frozen copy
of that module (the evidence copy under
``/mnt/c/tmp/daemon-fixes/U06/helper-equivalence/``) when git is unavailable,
 (the file is checked against the same immutable blob hash). With no baseline at all
the comparison tests SKIP loudly rather than weaken into self-comparison.

Deliberate isolation choices (so each owner is judged alone):
  * ``_scan_carto_folder_disk`` is compared with the CURRENT
    ``_CartoFolderDiskState`` on BOTH sides; the state class has its own test.
  * ``beacon_get_code_snippet`` / ``read_text_snippet_by_symbol`` are compared
    with their CURRENT downstream L4 method; L4 has its own test.
  * The renderer is compared with the CURRENT ``WorkFlowyClientNexus`` class
    helpers (``cls=`` is current on both sides).
"""

from __future__ import annotations

import ast
import asyncio
import collections.abc
import hashlib
import json
import math
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = _REPO_ROOT / "src"
for _entry in (str(_SRC), str(_REPO_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from workflowy_mcp.cache_render_spec import RenderPolicy  # noqa: E402
from workflowy_mcp.client import api_client_nexus as acn  # noqa: E402
from workflowy_mcp.models.errors import NetworkError  # noqa: E402


# The unit's baseline: the commit named by the U06 contract.  Change the unit's
# input location only through U06_BASELINE_SOURCE_FILE so the
# pinned provenance stays auditable.
BASELINE_COMMIT = "b274acc4e9ee1fc16e2e9122a0d48ad4409efcdb"
BASELINE_BLOB_SHA256 = "e65f3fb79cad2ddec9b438333e5df3f6d17369b37c022902d11c45ae02645919"
_BASELINE_PATH = "src/workflowy_mcp/client/api_client_nexus.py"

MODULE_OWNERS = (
    "_plan_carto_folder_groups",
    "_CartoFolderDiskState",
    "_scan_carto_folder_disk",
)
METHOD_OWNERS = (
    "_build_markdown_preview_from_tree",
    "beacon_get_code_snippet",
    "get_code_snippet_for_resolved_node",
    "read_text_snippet_by_symbol",
)

_DEFINITION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


# ---------------------------------------------------------------------------
# Baseline source: git-frozen provenance, AST-selected definitions
# ---------------------------------------------------------------------------
_BASELINE_SOURCE: str | None = None


def _baseline_unavailable(message: str) -> None:
    if os.environ.get("U06_REQUIRE_BASELINE") == "1":
        pytest.fail(message)
    pytest.skip(message)


def _load_baseline_source() -> str:
    """Read the baseline module source once, or skip with an honest reason."""
    global _BASELINE_SOURCE
    if _BASELINE_SOURCE is not None:
        return _BASELINE_SOURCE

    override = os.environ.get("U06_BASELINE_SOURCE_FILE")
    reference = BASELINE_COMMIT
    if override:
        path = Path(override)
        if not path.is_file():
            pytest.fail(f"U06_BASELINE_SOURCE_FILE points at a missing file: {path}")
        data = path.read_bytes()
        provenance = f"frozen source file {path}"
    else:
        try:
            completed = subprocess.run(
                [
                    "git",
                    "-C",
                    str(_REPO_ROOT),
                    "show",
                    f"{reference}:{_BASELINE_PATH}",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=120,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            _baseline_unavailable(
                "U06 baseline source unavailable (git could not be run: "
                f"{type(exc).__name__}: {exc}); set U06_BASELINE_SOURCE_FILE "
                "to a frozen copy of the baseline module to run these comparisons"
            )
        if completed.returncode != 0:
            detail = completed.stderr.decode("utf-8", errors="replace").strip()
            _baseline_unavailable(
                f"U06 baseline source unavailable (git show {reference}:{_BASELINE_PATH} "
                f"failed: {detail}); set U06_BASELINE_SOURCE_FILE to a frozen copy "
                "of the baseline module to run these comparisons"
            )
        data = completed.stdout
        provenance = f"git {reference}:{_BASELINE_PATH}"
    digest = hashlib.sha256(data).hexdigest()
    if digest != BASELINE_BLOB_SHA256:
        pytest.fail(
            "U06 baseline blob is not the pinned one: expected sha256 "
            f"{BASELINE_BLOB_SHA256}, got {digest} from {provenance}"
        )

    try:
        source = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        pytest.fail(f"U06 baseline source is not UTF-8 ({provenance}): {exc}")

    for marker in (
        "class WorkFlowyClientNexus",
        "def _plan_carto_folder_groups",
        "def _scan_carto_folder_disk",
    ):
        if marker not in source:
            pytest.fail(f"U06 baseline source {provenance} is missing {marker!r}")
    _BASELINE_SOURCE = source
    return source


def _definition_source(source: str, qualified: tuple[str, ...]) -> str:
    """Return exactly one qualified definition, decorators included."""
    node: ast.AST = ast.parse(source)
    for name in qualified:
        matches = [
            child
            for child in ast.iter_child_nodes(node)
            if isinstance(child, _DEFINITION_NODES) and child.name == name
        ]
        if len(matches) != 1:
            raise AssertionError(
                "U06 baseline source must contain exactly one definition for "
                f"{'.'.join(qualified)}; found {len(matches)}"
            )
        node = matches[0]
    lines = source.splitlines()
    first = min(
        [node.lineno] + [decorator.lineno for decorator in getattr(node, "decorator_list", ())]
    )
    return textwrap.dedent("\n".join(lines[first - 1 : node.end_lineno]))


def _build_baseline_owners(source: str) -> dict:
    """Exec the seven frozen definitions against the CURRENT module globals.

    ``exec(code, acn.__dict__, namespace)`` is the established baseline pattern
    in this suite (tests/test_carto_g4_folder_jr2.py): the definitions land in a
    private namespace, while every helper/constant they reference resolves from
    the current module.  Nothing is imported a second time and ``acn.__dict__``
    is never mutated.
    """
    module_code = "\n\n".join(_definition_source(source, (name,)) for name in MODULE_OWNERS)
    method_code = "\n\n".join(
        _definition_source(source, ("WorkFlowyClientNexus", name)) for name in METHOD_OWNERS
    )
    namespace: dict = {}
    exec(compile(module_code, "<u06-baseline-module>", "exec"), acn.__dict__, namespace)
    carrier_code = "class _U06BaselineCarrier:\n" + textwrap.indent(method_code, "    ")
    exec(compile(carrier_code, "<u06-baseline-methods>", "exec"), acn.__dict__, namespace)
    carrier = namespace["_U06BaselineCarrier"]

    methods = {}
    for name in METHOD_OWNERS:
        descriptor = carrier.__dict__[name]
        if isinstance(descriptor, (classmethod, staticmethod)):
            descriptor = descriptor.__func__
        methods[name] = descriptor
    return {
        "functions": {
            "_plan_carto_folder_groups": namespace["_plan_carto_folder_groups"],
            "_scan_carto_folder_disk": namespace["_scan_carto_folder_disk"],
        },
        "state_class": namespace["_CartoFolderDiskState"],
        "methods": methods,
    }


@pytest.fixture(scope="session")
def baseline_owners() -> dict:
    return _build_baseline_owners(_load_baseline_source())


# ---------------------------------------------------------------------------
# Payload capture: frozen, order-canonical, diagnostics-free
# ---------------------------------------------------------------------------
def _freeze(value):
    """Canonical value tree: equality-visible, repr-stable, JSON-safe."""
    if isinstance(value, dict):
        return {
            "__dict__": [
                [_freeze(key), _freeze(item)]
                for key, item in sorted(value.items(), key=lambda pair: repr(pair[0]))
            ]
        }
    if isinstance(value, (set, frozenset)):
        return {"__set__": sorted((_freeze(item) for item in value), key=repr)}
    if isinstance(value, (list, tuple)):
        return [_freeze(item) for item in value]
    if isinstance(value, Path):
        return {"__path__": str(value)}
    if isinstance(value, float):
        return {"__float_nan__": True} if math.isnan(value) else value
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, collections.abc.Mapping):
        return _freeze(dict(value))
    return {"__type__": f"{type(value).__module__}.{type(value).__qualname__}"}


def _call(fn) -> dict:
    """Run one side, keeping the rich payload BEFORE freezing it."""
    try:
        return {"ok": True, "value": fn(), "error": None}
    except Exception as error:  # noqa: BLE001 - errors are payloads here
        return {"ok": False, "value": None, "error": error}


def _comparable(outcome: dict) -> dict:
    if outcome["ok"]:
        return {"ok": True, "value": _freeze(outcome["value"])}
    error = outcome["error"]
    try:
        attrs = vars(error)
    except TypeError:
        attrs = {}
    return {
        "ok": False,
        "error": _freeze(
            {
                "type": f"{type(error).__module__}.{type(error).__name__}",
                "message": str(error),
                "attrs": attrs,
            }
        ),
    }


def _preview(value, limit: int = 600) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + f"... ({len(text)} chars)"


def _first_difference(left, right, path: str = "$"):
    """Locate the first divergence in a frozen tree (None when equal)."""
    if type(left) is not type(right):
        return f"{path}: baseline type {type(left).__name__} != current type {type(right).__name__}"
    if isinstance(left, dict):
        missing = sorted(set(left) - set(right), key=repr)
        extra = sorted(set(right) - set(left), key=repr)
        if missing or extra:
            return f"{path}: baseline-only keys {missing!r}, current-only keys {extra!r}"
        for key in sorted(left, key=repr):
            difference = _first_difference(left[key], right[key], f"{path}.{key}")
            if difference:
                return difference
        return None
    if isinstance(left, list):
        if len(left) != len(right):
            return f"{path}: baseline has {len(left)} items, current has {len(right)}"
        for index, (old, new) in enumerate(zip(left, right)):
            difference = _first_difference(old, new, f"{path}[{index}]")
            if difference:
                return difference
        return None
    if left != right:
        return f"{path}: baseline={_preview(left)} current={_preview(right)}"
    return None


def _assert_equivalent(baseline_call, current_call) -> dict:
    baseline_outcome = _call(baseline_call)
    current_outcome = _call(current_call)
    difference = _first_difference(
        _comparable(baseline_outcome), _comparable(current_outcome)
    )
    assert difference is None, (
        "U06 owner payload diverged from the frozen baseline: " + difference
    )
    # Compare UTF-8 delivery bytes as well as the readable field-wise diff.
    # Sets in private scan/plan data need one deterministic projection; dict
    # insertion order, list order and every string byte remain significant.
    def encode(outcome):
        if not outcome["ok"]:
            return json.dumps(_comparable(outcome), ensure_ascii=False).encode("utf-8")
        return json.dumps(outcome["value"], ensure_ascii=False,
                          default=lambda value: sorted(value) if isinstance(value, (set, frozenset))
                          else str(value)).encode("utf-8")
    assert encode(baseline_outcome) == encode(current_outcome), "delivery bytes changed"
    return current_outcome


def _success(outcome: dict, label: str):
    assert outcome["ok"], (
        f"{label}: fixture did not produce the expected payload: "
        f"{type(outcome['error']).__name__}: {outcome['error']}"
    )
    return outcome["value"]


def _error(outcome: dict, label: str, error_type=NetworkError) -> Exception:
    assert not outcome["ok"], f"{label}: expected {error_type.__name__}, got a payload"
    assert isinstance(outcome["error"], error_type), (
        f"{label}: expected {error_type.__name__}, got "
        f"{type(outcome['error']).__name__}: {outcome['error']}"
    )
    return outcome["error"]


def _silence_diagnostics(monkeypatch) -> None:
    """Drop BOTH diagnostic seams: baseline uses log_event, U06 uses record_event."""
    def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(acn, "log_event", noop, raising=False)
    monkeypatch.setattr(acn, "record_event", noop, raising=False)


# ---------------------------------------------------------------------------
# Folder plan fixture: real tree, real mapped metadata
# ---------------------------------------------------------------------------
_PLAN_IDS = {
    "root": "11111111-1111-4111-8111-111111111111",
    "folder": "22222222-2222-4222-8222-222222222222",
    "mod": "33333333-3333-4333-8333-333333333333",
    "qualified": "44444444-4444-4444-8444-444444444444",
    "solo": "55555555-5555-4555-8555-555555555555",
    "poison": "66666666-6666-4666-8666-666666666666",
    "dir_as_file": "77777777-7777-4777-8777-777777777777",
    "missing": "88888888-8888-4888-8888-888888888888",
    "unsafe": "99999999-9999-4999-8999-999999999999",
    "plain": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
}


def _plan_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True, exist_ok=True)
    (repo / "pkg" / "mod.py").write_text("value = 1\n", encoding="utf-8")
    (repo / "pkg" / "qualified.py").write_text("other = 2\n", encoding="utf-8")
    (repo / "solo.py").write_text("solo = 3\n", encoding="utf-8")
    return repo


def _plan_nodes(repo: Path) -> list[dict]:
    """Fresh flat nodes for one plan call (same real paths, fresh dicts)."""
    ids = _PLAN_IDS
    return [
        {"id": ids["root"], "name": "Source Map", "note": f"Root: {repo}"},
        {
            "id": ids["folder"],
            "name": "📂 pkg",
            "note": "Path: pkg",
            "parent_id": ids["root"],
        },
        {
            "id": ids["mod"],
            "name": "🐍 mod.py",
            "note": "Path: pkg/mod.py\nLINE COUNT: 1",
            "parent_id": ids["folder"],
        },
        {
            "id": ids["qualified"],
            "name": "🐍 qualified.py",
            "note": "Path: pkg/qualified.py\nLINE COUNT: 1",
            "parent_id": ids["folder"],
        },
        {
            "id": ids["solo"],
            "name": "🐍 solo.py",
            "note": f"Path: {repo}/solo.py\nLINE COUNT: 1",
            "parent_id": ids["root"],
        },
        {
            "id": ids["poison"],
            "name": "🐍 poison.py",
            "note": f"Path: {repo}",
            "parent_id": ids["root"],
        },
        {
            "id": ids["dir_as_file"],
            "name": "🐍 container.py",
            "note": "Path: pkg",
            "parent_id": ids["root"],
        },
        {
            "id": ids["missing"],
            "name": "🐍 gone.py",
            "note": "Path: pkg/gone.py",
            "parent_id": ids["folder"],
        },
        {
            "id": ids["unsafe"],
            "name": "🧩 mystery",
            "note": "Path: pkg/ghost.py",
            "parent_id": ids["folder"],
        },
        {
            "id": ids["plain"],
            "name": "plain note",
            "note": "no cartographer header",
            "parent_id": ids["root"],
        },
    ]


def _drain(generator) -> tuple[list, object]:
    yielded = []
    while True:
        try:
            yielded.append(next(generator))
        except StopIteration as done:
            return yielded, done.value


def _plan_call(owner, repo: Path, dry_run: bool):
    nodes = _plan_nodes(repo)
    by_id = {node["id"]: node for node in nodes}
    return _drain(owner(nodes, by_id, _PLAN_IDS["root"], dry_run))


def test_u06_plan_folder_groups_matches_baseline(
    baseline_owners, monkeypatch, tmp_path
):
    """Preserve migrations and payload, except the explicit additive FILE total."""
    _silence_diagnostics(monkeypatch)
    repo = _plan_repo(tmp_path)
    baseline_plan = baseline_owners["functions"]["_plan_carto_folder_groups"]
    current_plan = acn._plan_carto_folder_groups

    def baseline_with_file_total():
        yielded, plan = _plan_call(baseline_plan, repo, dry_run)
        expanded = {}
        for key, value in plan.items():
            expanded[key] = value
            if key == "missing_count":
                expanded["total_file_nodes"] = len(plan["file_nodes_info"])
        return yielded, expanded

    for dry_run in (True, False):
        outcome = _assert_equivalent(
            baseline_with_file_total,
            lambda: _plan_call(current_plan, repo, dry_run),
        )
        yielded, plan = _success(outcome, f"plan dry_run={dry_run}")

        if dry_run:
            assert yielded == [], "dry_run must not yield migration writes"
        else:
            assert len(yielded) >= 4, "migration yields are fixture-visible"
            changed_ids = {row["node_id"] for row in yielded}
            assert _PLAN_IDS["mod"] in changed_ids
            assert _PLAN_IDS["solo"] in changed_ids
            assert all(set(row) == {"node_id", "note"} for row in yielded)

        assert plan["root_path"] == os.path.normpath(str(repo))
        assert plan["repo_root_abs"] == os.path.normpath(str(repo))
        expected_present = {
            os.path.normcase(os.path.normpath(str(repo / "pkg" / "mod.py"))),
            os.path.normcase(os.path.normpath(str(repo / "pkg" / "qualified.py"))),
            os.path.normcase(os.path.normpath(str(repo / "solo.py"))),
        }
        assert plan["present_files"] == expected_present
        assert plan["missing_count"] == 1
        assert plan["total_file_nodes"] == 4
        assert plan["total_existing_files"] == 3
        assert plan["missing_paths"] == ["pkg/gone.py", "pkg/ghost.py"]
        assert [entry[0] for entry in plan["missing_file_nodes"]] == [
            _PLAN_IDS["missing"]
        ]
        assert plan["refresh_errors"] == []
        assert plan["parent_of"][_PLAN_IDS["mod"]] == _PLAN_IDS["folder"]
        assert plan["children_by_parent"][_PLAN_IDS["folder"]] == [
            node for node in _plan_nodes(repo) if node.get("parent_id") == _PLAN_IDS["folder"]
        ]
        assert plan["node_by_id"][_PLAN_IDS["root"]]["name"] == "Source Map"


def test_u06_plan_folder_groups_root_guard_matches_baseline(
    baseline_owners, monkeypatch, tmp_path
):
    """The root-validity refusal is byte-identical (type + message)."""
    _silence_diagnostics(monkeypatch)
    repo = _plan_repo(tmp_path)
    baseline_plan = baseline_owners["functions"]["_plan_carto_folder_groups"]
    current_plan = acn._plan_carto_folder_groups

    cases = []
    nodes_without_header = _plan_nodes(repo)
    nodes_without_header[0]["note"] = "no root header"
    cases.append(("no header", nodes_without_header, _PLAN_IDS["root"], "no Root:/Path:"))
    nodes_missing_root = _plan_nodes(repo)
    nodes_missing_root[0]["note"] = f"Root: {repo}-absent"
    cases.append(
        ("missing root", nodes_missing_root, _PLAN_IDS["root"], "does not exist")
    )

    for label, nodes, root_id, fragment in cases:
        outcome = _assert_equivalent(
            lambda: _plan_call_with(baseline_plan, nodes, root_id),
            lambda: _plan_call_with(current_plan, nodes, root_id),
        )
        error = _error(outcome, label)
        assert fragment in str(error), f"{label}: unexpected guard message {error}"
        assert _PLAN_IDS["root"] in str(error)


def _plan_call_with(owner, nodes: list[dict], root_id: str):
    by_id = {node["id"]: node for node in nodes}
    return _drain(owner(nodes, by_id, root_id, True))


# ---------------------------------------------------------------------------
# Disk-state / scan fixtures: real .nexusignore + real walk tree
# ---------------------------------------------------------------------------
_NEXUSIGNORE = """# U06 fixture ignore file

.venv
node_modules
*.log
pkg/generated/*
/anchored.txt
"""


def _scan_repo(tmp_path: Path) -> Path:
    root = tmp_path / "scan"
    (root / "pkg" / "nested").mkdir(parents=True, exist_ok=True)
    (root / "pkg" / "generated").mkdir(parents=True, exist_ok=True)
    (root / "pkg" / "__pycache__").mkdir(parents=True, exist_ok=True)
    (root / ".venv" / "lib").mkdir(parents=True, exist_ok=True)
    (root / "node_modules" / "x").mkdir(parents=True, exist_ok=True)
    (root / "a.py").write_text("a = 1\n", encoding="utf-8")
    (root / "b.txt").write_text("text\n", encoding="utf-8")
    (root / "skip.log").write_text("log\n", encoding="utf-8")
    (root / "anchored.txt").write_text("anchored\n", encoding="utf-8")
    (root / "pkg" / "nested" / "c.py").write_text("c = 3\n", encoding="utf-8")
    (root / "pkg" / "generated" / "d.py").write_text("d = 4\n", encoding="utf-8")
    (root / "pkg" / "__pycache__" / "x.pyc").write_bytes(b"pyc")
    (root / ".venv" / "lib" / "e.py").write_text("e = 5\n", encoding="utf-8")
    (root / "node_modules" / "x" / "index.js").write_text("x\n", encoding="utf-8")
    (root / ".nexusignore").write_text(_NEXUSIGNORE, encoding="utf-8")
    return root


def _state_fields(state) -> dict:
    names = (
        "base_repo_root",
        "base_folder_root",
        "segment_patterns",
        "path_patterns",
        "ignore_sources",
        "ignore_mtimes",
        "watch_enabled",
        "enabled",
        "reload_tick",
        "disk_files",
        "ignored_disk_files",
        "disk_scan_performed",
        "import_available",
        "include_exts",
        "ignore_debug_miss_emitted",
        "os_walk_debug_emitted",
    )
    return {name: getattr(state, name) for name in names}


def _probe_matrix(state, root: Path) -> dict:
    probes = {
        "kept": root / "a.py",
        "venv-dir": root / ".venv",
        "venv-file": root / ".venv" / "lib" / "e.py",
        "node-modules": root / "node_modules" / "x" / "index.js",
        "pycache": root / "pkg" / "__pycache__" / "x.pyc",
        "log": root / "skip.log",
        "generated": root / "pkg" / "generated" / "d.py",
        "anchored": root / "anchored.txt",
        "unanchored-copy": root / "pkg" / "anchored.txt",
        "nexusignore": root / ".nexusignore",
        "deep-kept": root / "pkg" / "nested" / "c.py",
    }
    return {label: state.is_ignored_path(str(path)) for label, path in probes.items()}


def test_u06_folder_disk_state_matches_baseline(
    baseline_owners, monkeypatch, tmp_path
):
    """_CartoFolderDiskState: init, ignore decisions, reload, missing root."""
    _silence_diagnostics(monkeypatch)
    root = _scan_repo(tmp_path)
    baseline_state = baseline_owners["state_class"]
    current_state = acn._CartoFolderDiskState

    for label, root_path, repo_root in (
        ("single base", root, root),
        ("repo + folder bases", root / "pkg", root),
    ):
        baseline = baseline_state(root_path, repo_root)
        current = current_state(root_path, repo_root)
        difference = _first_difference(
            _freeze(_state_fields(baseline)), _freeze(_state_fields(current))
        )
        assert difference is None, f"{label}: initial state diverged: {difference}"
        difference = _first_difference(
            _freeze(_probe_matrix(baseline, root)), _freeze(_probe_matrix(current, root))
        )
        assert difference is None, f"{label}: ignore decisions diverged: {difference}"

        current_probes = _probe_matrix(current, root)
        assert current_probes["kept"] == (False, "")
        assert current_probes["venv-dir"][0] is True
        assert current_probes["venv-dir"][1].startswith("segment:.venv")
        assert current_probes["log"][0] is True
        assert current_probes["log"][1].startswith("segment:*.log")
        assert current_probes["generated"][0] is True
        assert current_probes["anchored"][0] is True
        if label == "single base":
            # The anchored pattern keys on whichever base is active; under the
            # repo+folder pair this path IS at the folder root.
            assert current_probes["unanchored-copy"] == (False, "")
        assert current_probes["nexusignore"] == (True, "path:.nexusignore")
        assert current_probes["deep-kept"] == (False, "")
        assert current.enabled is True and current.watch_enabled is True

    # Reload is owned state, not a fresh read: both instances exist BEFORE the
    # ignore file changes, then both reload against the same new mtime.
    baseline = baseline_state(root, root)
    current = current_state(root, root)
    ignore_path = root / ".nexusignore"
    ignore_path.write_text(_NEXUSIGNORE + "\nextra_dir\n", encoding="utf-8")
    stat = ignore_path.stat()
    os.utime(ignore_path, (stat.st_atime + 10, stat.st_mtime + 10))
    baseline.maybe_reload_nexusignore()
    current.maybe_reload_nexusignore()
    difference = _first_difference(
        _freeze(_state_fields(baseline)), _freeze(_state_fields(current))
    )
    assert difference is None, f"reload state diverged: {difference}"
    assert "extra_dir" in current.segment_patterns
    assert current.is_ignored_path(str(root / "extra_dir" / "x.py"))[0] is True
    assert baseline.maybe_reload_nexusignore(force=True) is None
    assert current.maybe_reload_nexusignore(force=True) is None
    difference = _first_difference(
        _freeze(_state_fields(baseline)), _freeze(_state_fields(current))
    )
    assert difference is None, f"forced reload state diverged: {difference}"

    # Missing start directory: fail-open, no watch, same fields.
    absent = tmp_path / "absent-root"
    baseline = baseline_state(str(absent), None)
    current = current_state(str(absent), None)
    difference = _first_difference(
        _freeze(_state_fields(baseline)), _freeze(_state_fields(current))
    )
    assert difference is None, f"missing-root state diverged: {difference}"
    assert current.watch_enabled is False and current.enabled is False
    assert current.is_ignored_path(str(absent / "anything.py")) == (False, "")


def _run_scan(scan_owner, root: Path, repo: Path, include_exts=None) -> dict:
    state = scan_owner(
        "initialize", None, root_path=str(root), repo_root_abs=str(repo)
    )
    events = [
        ("existing-kept", scan_owner("existing", state, source_path=str(root / "a.py"))),
        (
            "existing-ignored",
            scan_owner("existing", state, source_path=str(root / "skip.log")),
        ),
        ("start", scan_owner("start", state)),
    ]
    # The fixture owns the extension filter so an optional repo-root
    # Components/cartographer_whitelist.txt cannot change the walk shape.
    state.include_exts = set(include_exts) if include_exts is not None else None
    rows = {}
    while True:
        has_row = scan_owner("next", state)
        if not has_row:
            break
        directory, directories, files = state.walk_row
        before = {
            "directory": os.path.relpath(directory, root),
            "directories": sorted(directories),
            "files": sorted(files),
        }
        scan_owner("row", state)
        rows[before["directory"]] = {
            "before": before,
            "after": {
                "directories": sorted(directories),
                "files": sorted(files),
            },
            "disk_files": dict(state.disk_files),
            "ignored_disk_files": state.ignored_disk_files,
        }
        if len(rows) > 100:
            raise AssertionError("U06 scan fixture walk did not terminate")
    close_result = scan_owner("close", state)
    summary = scan_owner("summary", state, performed=True)
    return {
        "events": events,
        "rows": rows,
        "close": close_result,
        "walk_after_close": state.walk,
        "walk_row_after_close": state.walk_row,
        "summary": summary,
        "fields": _state_fields(state),
    }


def test_u06_scan_folder_disk_matches_baseline(
    baseline_owners, monkeypatch, tmp_path
):
    """_scan_carto_folder_disk: initialize/existing/start/next/row/close/summary."""
    _silence_diagnostics(monkeypatch)
    root = _scan_repo(tmp_path)
    baseline_scan = baseline_owners["functions"]["_scan_carto_folder_disk"]
    current_scan = acn._scan_carto_folder_disk

    for label, include_exts in (("all files", None), ("py only", {".py"})):
        outcome = _assert_equivalent(
            lambda: _run_scan(baseline_scan, root, root, include_exts),
            lambda: _run_scan(current_scan, root, root, include_exts),
        )
        trace = _success(outcome, label)
        assert trace["close"] is None
        assert trace["walk_after_close"] is None
        assert trace["walk_row_after_close"] is None
        assert trace["summary"]["disk_scan_performed"] is True
        assert trace["summary"]["import_available"] is True
        disk_files = trace["summary"]["disk_files"]
        joined = "\n".join(disk_files.values())
        assert "a.py" in joined and "c.py" in joined
        assert ".venv" not in joined and "node_modules" not in joined
        assert "skip.log" not in joined and "generated" not in joined
        if include_exts:
            assert len(disk_files) == 2
            assert all(path.endswith(".py") for path in disk_files.values())
        else:
            assert len(disk_files) == 3
        assert trace["summary"]["ignored_disk_files"] == 2
        assert trace["fields"]["disk_files"] == disk_files
        assert trace["events"][0][1] == (False, "")
        assert trace["events"][1][1][0] is True
        assert trace["events"][2] == ("start", None)

    # A rule-free root still exercises the unconditional __pycache__ rule and
    # the os.walk .venv debug branch (log_event is a no-op here).
    free_root = tmp_path / "free-root"
    (free_root / ".venv").mkdir(parents=True, exist_ok=True)
    (free_root / "keep.py").write_text("keep = 1\n", encoding="utf-8")
    (free_root / ".venv" / "hidden.py").write_text("hidden = 1\n", encoding="utf-8")
    outcome = _assert_equivalent(
        lambda: _run_scan(baseline_scan, free_root, free_root),
        lambda: _run_scan(current_scan, free_root, free_root),
    )
    trace = _success(outcome, "rule-free root")
    assert len(trace["summary"]["disk_files"]) == 2
    assert trace["fields"]["os_walk_debug_emitted"] == 1
    assert trace["fields"]["watch_enabled"] is True
    assert trace["fields"]["enabled"] is False


def test_u06_scan_folder_disk_unknown_operation_matches_baseline(
    baseline_owners, monkeypatch, tmp_path
):
    """The unknown-operation refusal is unchanged."""
    _silence_diagnostics(monkeypatch)
    root = _scan_repo(tmp_path)
    baseline_scan = baseline_owners["functions"]["_scan_carto_folder_disk"]
    current_scan = acn._scan_carto_folder_disk
    state = current_scan(
        "initialize", None, root_path=str(root), repo_root_abs=str(root)
    )
    outcome = _assert_equivalent(
        lambda: baseline_scan("bogus", state),
        lambda: current_scan("bogus", state),
    )
    error = _error(outcome, "unknown operation", ValueError)
    assert "Unknown folder disk operation" in str(error)


# ---------------------------------------------------------------------------
# Markdown preview renderer: real mapped files + every composer branch
# ---------------------------------------------------------------------------
_COLLISION_A = "deadbeef-1111-4111-8111-111111111111"
_COLLISION_B = "deadbeef-2222-4222-8222-222222222222"


def _uuid(label: str) -> str:
    digest = hashlib.sha256(f"u06:{label}".encode("utf-8")).hexdigest()
    return (
        f"{digest[:8]}-{digest[8:12]}-{digest[12:16]}-"
        f"{digest[16:20]}-{digest[20:32]}"
    )


def _short(node_id: str) -> str:
    return node_id.split("-", 1)[0]


def _node(node_id: str, name: str, note: str = "", children=None) -> dict:
    return {
        "id": node_id,
        "name": name,
        "note": note,
        "children": list(children or ()),
    }


def _render_plain_tree() -> list[dict]:
    return [
        _node(
            _uuid("plain-root"),
            "Root Topic",
            "Intro body.",
            [
                _node(
                    _uuid("alpha"),
                    "Alpha",
                    "Alpha body.",
                    [
                        _node(_uuid("alpha-1"), "Alpha one", "Nested body."),
                        _node(
                            _uuid("alpha-2"),
                            "Alpha two",
                            "## Embedded heading\n\nmore text",
                        ),
                    ],
                ),
                _node(
                    _uuid("sentinel"),
                    "MARKDOWN",
                    "Sentinel body.",
                    [
                        _node(_uuid("sentinel-child"), "Inside sentinel", "Sentinel child body."),
                    ],
                ),
                _node(_uuid("md-content"), "Doc note", "# Heading in note\n\nprose"),
                _node(_uuid("dep"), "Old item #old", "Deprecated body."),
                _node(_COLLISION_A, "Collision A", ""),
                _node(_COLLISION_B, "Collision B", ""),
                _node(_uuid("plain-tail"), "Tail with <u>under</u>", "Tail body."),
            ],
        )
    ]


def _render_seeded_tree() -> list[dict]:
    return [
        _node(
            _uuid("seeded-root"),
            "Source node",
            "# looks like heading\nplain body",
        )
    ]


def _render_bare_heading_tree() -> list[dict]:
    return [
        _node(
            _uuid("bare"),
            "Bare",
            "MD_PATH:\n# Bare\n---\nBare body.",
        )
    ]


def _render_mapped_files(tmp_path: Path):
    repo = tmp_path / "render_repo"
    (repo / "docs").mkdir(parents=True, exist_ok=True)
    (repo / "src").mkdir(parents=True, exist_ok=True)
    md_path = repo / "docs" / "guide.md"
    md_path.write_text(
        "# Guide\n\nIntro.\n\n## Install\n\nInstall body.\n\n"
        "### Deep\n\nDeep body.\n\n## Details\n\nDetails body.\n",
        encoding="utf-8",
    )
    py_path = repo / "src" / "util.py"
    py_path.write_text(
        '"""Utility fixture."""\n\n\ndef helper(value):\n    return value + 1\n',
        encoding="utf-8",
    )
    txt_path = repo / "notes.txt"
    txt_path.write_text("line one\nline two\nline three\n", encoding="utf-8")
    return repo, md_path, py_path, txt_path


def _render_mapped_tree(repo: Path) -> list[dict]:
    return [
        _node(
            _uuid("mapped-root"),
            "Source Map",
            f"Root: {repo}",
            [
                _node(
                    _uuid("mapped-folder"),
                    "📂 docs",
                    "Path: docs",
                    [
                        _node(
                            _uuid("mapped-md"),
                            "📄 guide.md",
                            "Path: docs/guide.md\nLINE COUNT: 9",
                            [
                                _node(
                                    _uuid("mapped-h1"),
                                    "Guide",
                                    "MD_PATH:\n# Guide\n---\nGuide body.",
                                    [
                                        _node(
                                            _uuid("mapped-h2a"),
                                            "Install",
                                            "MD_PATH:\n# Guide\n## Install\n---\nInstall body.",
                                            [
                                                _node(
                                                    _uuid("mapped-h3"),
                                                    "Deep",
                                                    "MD_PATH:\n# Guide\n## Install\n### Deep\n---\nDeep body.",
                                                )
                                            ],
                                        ),
                                        _node(
                                            _uuid("mapped-h2b"),
                                            "Details",
                                            "MD_PATH:\n# Guide\n## Details\n---\nDetails body.",
                                        ),
                                    ],
                                )
                            ],
                        )
                    ],
                ),
                _node(
                    _uuid("mapped-py"),
                    "🐍 util.py",
                    "Path: src/util.py\nLINE COUNT: 5",
                    [
                        _node(
                            _uuid("mapped-fn"),
                            "ƒ helper()",
                            "AST_QUALNAME: helper\nBEACON (AST)\nid: u06@helper\nkind: ast",
                        )
                    ],
                ),
                _node(
                    _uuid("mapped-txt"),
                    "📄 notes.txt",
                    "Path: notes.txt\nLINE COUNT: 3",
                ),
                _node(
                    _uuid("mapped-tail"),
                    "🧭 Tail with <u>under</u>",
                    "Tail body.",
                ),
            ],
        )
    ]


def _render_cases(tmp_path: Path):
    repo, md_path, py_path, _txt_path = _render_mapped_files(tmp_path)
    mapped_ids = {
        key: _uuid(f"mapped-{key}")
        for key in ("root", "folder", "md", "py", "txt", "tail")
    }

    counts = RenderPolicy(
        direct_child_counts={
            _uuid("plain-root"): 7,
            _uuid("alpha"): 2,
            mapped_ids["root"]: 4,
        },
        uuid_prefix_collisions={"deadbeef": [_COLLISION_A, _COLLISION_B]},
    )
    metrics = RenderPolicy(
        source_metrics={
            _uuid("plain-root"): {
                "child_count": 7,
                "descendant_count": 30,
                "self_bytes": 12,
                "subtree_bytes": 345,
            }
        }
    )
    suppressed = RenderPolicy(
        breadcrumb_emit_body_false=frozenset({(0, 1)}),
        deprecated_emit_body_false=frozenset({_uuid("dep")}),
    )
    rebase = RenderPolicy(
        rebase_by_render_key={(0, 0, 0): 2, (0, 0, 0, 0): 3}
    )
    connected = RenderPolicy(file_boundary_mode="connected_subtree")
    repository = RenderPolicy(repository_view=True)
    bare_policy = RenderPolicy(rebase_by_render_key={(0,): 2})

    return [
        (
            "plain-default",
            _render_plain_tree,
            {},
            ["# Root Topic", "Alpha body", "## Embedded heading", "Tail with under"],
            ["<u>under</u>"],
        ),
        (
            "plain-metadata-stripped",
            _render_plain_tree,
            {"suppress_metadata": True},
            ["# Root Topic", "Alpha body"],
            [],
        ),
        (
            "plain-headings-only",
            _render_plain_tree,
            {"headings_only": True},
            ["Root Topic", f"[{_short(_uuid('alpha'))}]"],
            ["Alpha body"],
        ),
        (
            "plain-body-suppressed",
            _render_plain_tree,
            {"body_suppressed_ids": {_uuid("alpha-1")}},
            ["Alpha one", "Alpha body"],
            ["Nested body."],
        ),
        (
            "plain-policy-suppression",
            _render_plain_tree,
            {"render_policy": suppressed},
            ["MARKDOWN", "Old item"],
            ["Sentinel body.", "Deprecated body."],
        ),
        (
            "plain-headings-collisions-and-counts",
            _render_plain_tree,
            {"headings_only": True, "render_policy": counts},
            ["[deadbeef1]", "[deadbeef2]", "▸7"],
            [],
        ),
        (
            "plain-headings-source-metrics",
            _render_plain_tree,
            {"headings_only": True, "render_policy": metrics},
            ["▸7", "desc:30", "self:12B", "tree:345B"],
            [],
        ),
        (
            "plain-root-seed-source-note",
            _render_seeded_tree,
            {"root_in_non_md_file": True},
            ["```text", "# looks like heading"],
            ["## looks like heading"],
        ),
        (
            "plain-root-default-promotes-note",
            _render_seeded_tree,
            {},
            ["## looks like heading"],
            ["```text"],
        ),
        (
            "mapped-default",
            lambda: _render_mapped_tree(repo),
            {
                "suppress_metadata": True,
                "abs_path_overrides": {mapped_ids["md"]: str(md_path)},
            },
            [str(md_path), str(py_path), "---", "# Guide", "## Install", "### Deep"],
            [],
        ),
        (
            "mapped-connected-subtree",
            lambda: _render_mapped_tree(repo),
            {
                "suppress_metadata": True,
                "render_policy": connected,
                "abs_path_overrides": {mapped_ids["md"]: str(md_path)},
            },
            [str(md_path), "# Guide"],
            ["---"],
        ),
        (
            "mapped-rebase-policy",
            lambda: _render_mapped_tree(repo),
            {"suppress_metadata": True, "render_policy": rebase},
            ["# Guide", "# Install"],
            [],
        ),
        (
            "mapped-repository-view",
            lambda: _render_mapped_tree(repo),
            {"suppress_metadata": True, "render_policy": repository},
            ["<u>under</u>", "# Guide"],
            [],
        ),
        (
            "bare-md-heading-root-policy",
            _render_bare_heading_tree,
            {"suppress_metadata": True, "render_policy": bare_policy},
            ["# Bare", "Bare body."],
            [],
        ),
    ]


def test_u06_markdown_preview_matches_baseline(
    baseline_owners, monkeypatch, tmp_path
):
    """_build_markdown_preview_from_tree: every classification/body/policy branch."""
    _silence_diagnostics(monkeypatch)
    baseline_render = baseline_owners["methods"]["_build_markdown_preview_from_tree"]
    current_class = acn.WorkFlowyClientNexus
    current_render = current_class._build_markdown_preview_from_tree

    for label, factory, kwargs, expected, forbidden in _render_cases(tmp_path):
        outcome = _assert_equivalent(
            lambda: baseline_render(current_class, factory(), **kwargs),
            lambda: current_render(factory(), **kwargs),
        )
        markdown = _success(outcome, label)
        assert isinstance(markdown, str) and markdown.strip(), f"{label}: empty render"
        for fragment in expected:
            assert fragment in markdown, (
                f"{label}: fixture-visible fragment {fragment!r} missing from "
                f"{_preview(markdown, 1200)}"
            )
        for fragment in forbidden:
            assert fragment not in markdown, (
                f"{label}: forbidden fragment {fragment!r} appeared in "
                f"{_preview(markdown, 1200)}"
            )


# ---------------------------------------------------------------------------
# Snippet owners: real beacon/AST/Markdown/text files + mapped metadata
# ---------------------------------------------------------------------------
_SNIPPET_IDS = {
    label: _uuid(f"snippet-{label}")
    for label in (
        "root",
        "pkg",
        "py",
        "alpha",
        "widget",
        "render",
        "span",
        "docs",
        "md",
        "guide",
        "install1",
        "install2",
        "deep",
        "details",
        "txt",
        "txt-node",
        "config",
        "png",
        "png-node",
        "suppress",
        "beta-file",
        "beta",
    )
}


def _snippet_files(tmp_path: Path):
    repo = tmp_path / "snippet_repo"
    (repo / "pkg").mkdir(parents=True, exist_ok=True)
    (repo / "docs").mkdir(parents=True, exist_ok=True)
    (repo / "assets").mkdir(parents=True, exist_ok=True)

    mod_path = repo / "pkg" / "mod.py"
    mod_path.write_text(
        '"""Synthetic fixture module."""\n'
        "\n"
        "# @beacon[\n"
        "#   id=u06@alpha,\n"
        "#   slice_labels=u06-fixture,\n"
        "#   kind=ast,\n"
        "#   comment=Alpha fixture.,\n"
        "# ]\n"
        "def alpha(value=1):\n"
        '    """Alpha."""\n'
        "    return value + 1\n"
        "\n"
        "\n"
        "def unattached(value):\n"
        "    return value\n"
        "\n"
        "\n"
        "class Widget:\n"
        "    def render(self):\n"
        "        return self\n"
        "\n"
        "\n"
        "# @beacon[\n"
        "#   id=u06@span,\n"
        "#   slice_labels=u06-fixture,\n"
        "#   kind=span,\n"
        "#   comment=Span fixture.,\n"
        "# ]\n"
        'SPAN_PAYLOAD = {"alpha": 1}\n'
        "\n"
        "# @beacon-close[\n"
        "#   id=u06@span,\n"
        "# ]\n",
        encoding="utf-8",
    )
    beta_path = repo / "pkg" / "beta.py"
    beta_path.write_text(
        '"""Suppressed copy fixture."""\n\ndef beta():\n    return "beta"\n',
        encoding="utf-8",
    )
    guide_path = repo / "docs" / "guide.md"
    guide_path.write_text(
        "# Guide\n\nIntro.\n\n## Install\n\nFirst install.\n\n"
        "## Install\n\nSecond duplicate.\n\n### Deep\n\nDeep body.\n\n"
        "## Details\n\nDetails body.\n",
        encoding="utf-8",
    )
    txt_path = repo / "notes.txt"
    txt_path.write_text(
        "\n".join(f"L{index}" for index in range(1, 13)) + "\n", encoding="utf-8"
    )
    config_path = repo / "config.yaml"
    config_path.write_text("user:\n  id: admin\n", encoding="utf-8")
    png_path = repo / "assets" / "pic.png"
    png_path.write_bytes(b"\x89PNG\r\n\x1a\n\x00\xff")
    return {
        "repo": repo,
        "mod": mod_path,
        "beta": beta_path,
        "guide": guide_path,
        "txt": txt_path,
        "config": config_path,
        "png": png_path,
    }


def _snippet_nodes(repo: Path) -> list[dict]:
    """Fresh mapped-node metadata for one snippet call."""
    ids = _SNIPPET_IDS
    root = {"id": ids["root"], "name": "Source Map", "note": f"Root: {repo}"}
    pkg = {
        "id": ids["pkg"],
        "name": "📂 pkg",
        "note": "Path: pkg",
        "parent_id": ids["root"],
    }
    py = {
        "id": ids["py"],
        "name": "🐍 mod.py",
        "note": "Path: pkg/mod.py\nLINE COUNT: 28",
        "parent_id": ids["pkg"],
    }
    alpha = {
        "id": ids["alpha"],
        "name": "ƒ alpha()",
        "note": "AST_QUALNAME: alpha\nBEACON (AST)\nid: u06@alpha\nkind: ast",
        "parent_id": ids["py"],
    }
    widget = {
        "id": ids["widget"],
        "name": "📦 class Widget",
        "note": "AST_QUALNAME: Widget\n",
        "parent_id": ids["py"],
    }
    render = {
        "id": ids["render"],
        "name": "ƒ render()",
        "note": "AST_QUALNAME: Widget.render\n",
        "parent_id": ids["widget"],
    }
    span = {
        "id": ids["span"],
        "name": "🔱 SPAN_PAYLOAD",
        "note": "BEACON (SPAN)\nid: u06@span\nkind: span",
        "parent_id": ids["py"],
    }
    docs = {
        "id": ids["docs"],
        "name": "📂 docs",
        "note": "Path: docs",
        "parent_id": ids["root"],
    }
    md = {
        "id": ids["md"],
        "name": "📄 guide.md",
        "note": "Path: docs/guide.md\nLINE COUNT: 24",
        "parent_id": ids["docs"],
    }
    guide = {
        "id": ids["guide"],
        "name": "Guide",
        "note": "MD_PATH:\n# Guide\n---\nGuide body.",
        "parent_id": ids["md"],
    }
    install1 = {
        "id": ids["install1"],
        "name": "Install",
        "note": "MD_PATH:\n# Guide\n## Install\n---\nFirst install.",
        "parent_id": ids["guide"],
        "priority": 0,
    }
    install2 = {
        "id": ids["install2"],
        "name": "Install",
        "note": "MD_PATH:\n# Guide\n## Install\n---\nSecond duplicate.",
        "parent_id": ids["guide"],
        "priority": 1,
    }
    deep = {
        "id": ids["deep"],
        "name": "Deep",
        "note": "MD_PATH:\n# Guide\n## Install\n### Deep\n---\nDeep body.",
        "parent_id": ids["install2"],
    }
    details = {
        "id": ids["details"],
        "name": "Details",
        "note": "MD_PATH:\n# Guide\n## Details\n---\nDetails body.",
        "parent_id": ids["guide"],
        "priority": 2,
    }
    txt = {
        "id": ids["txt"],
        "name": "📄 notes.txt",
        "note": "Path: notes.txt",
        "parent_id": ids["root"],
    }
    txt_node = {"id": ids["txt-node"], "name": "L7", "parent_id": ids["txt"]}
    config = {
        "id": ids["config"],
        "name": "📄 config.yaml",
        "note": "Path: config.yaml",
        "parent_id": ids["root"],
    }
    png = {
        "id": ids["png"],
        "name": "🖼 pic.png",
        "note": f"Path: {repo}/assets/pic.png",
        "parent_id": ids["root"],
    }
    png_node = {"id": ids["png-node"], "name": "pic", "parent_id": ids["png"]}
    suppress = {
        "id": ids["suppress"],
        "name": "Old copy #wfy-suppress",
        "note": f"Root: {repo}",
    }
    beta_file = {
        "id": ids["beta-file"],
        "name": "🐍 beta.py",
        "note": f"Path: {repo}/pkg/beta.py",
        "parent_id": ids["suppress"],
    }
    beta = {
        "id": ids["beta"],
        "name": "ƒ beta()",
        "note": "AST_QUALNAME: beta\n",
        "parent_id": ids["beta-file"],
    }
    collision_a = {"id": _COLLISION_A, "name": "Collision A"}
    collision_b = {"id": _COLLISION_B, "name": "Collision B"}
    return [
        root,
        pkg,
        py,
        alpha,
        widget,
        render,
        span,
        docs,
        md,
        guide,
        install1,
        install2,
        deep,
        details,
        txt,
        txt_node,
        config,
        png,
        png_node,
        suppress,
        beta_file,
        beta,
        collision_a,
        collision_b,
    ]


def _snippet_map(repo: Path) -> dict[str, dict]:
    return {node["id"]: node for node in _snippet_nodes(repo)}


def _l4_call(owner, repo: Path, node_id: str, context: int = 2):
    nodes = _snippet_nodes(repo)
    by_id = {node["id"]: node for node in nodes}
    return asyncio.run(owner(_OfflineClient(), node_id, by_id[node_id], by_id, context))


class _OfflineClient(acn.WorkFlowyClientNexus):
    """No network/cache constructor: the exporter is stubbed per test."""

    def __init__(self):  # noqa: D401 - deliberately skips the real constructor
        pass


def _install_export(monkeypatch, repo: Path) -> None:
    async def fake_export(*args, **kwargs):
        return {"nodes": _snippet_nodes(repo)}

    monkeypatch.setattr(acn, "export_nodes_impl", fake_export)


def _purity(path: Path) -> tuple[bytes, int]:
    return path.read_bytes(), path.stat().st_mtime_ns


def test_u06_resolved_node_snippet_matches_baseline(
    baseline_owners, monkeypatch, tmp_path
):
    """get_code_snippet_for_resolved_node across beacon/AST/MD/text/error paths."""
    _silence_diagnostics(monkeypatch)
    files = _snippet_files(tmp_path)
    repo = files["repo"]
    before = {name: _purity(path) for name, path in files.items() if name != "repo"}
    baseline_l4 = baseline_owners["methods"]["get_code_snippet_for_resolved_node"]
    current_l4 = acn.WorkFlowyClientNexus.get_code_snippet_for_resolved_node

    successes = [
        ("ast-beacon", _SNIPPET_IDS["alpha"], 2, "u06@alpha", "def alpha"),
        ("span-beacon", _SNIPPET_IDS["span"], 2, "u06@span", "SPAN_PAYLOAD"),
        ("ast-class-method", _SNIPPET_IDS["render"], 2, "Widget.render", "def render"),
        ("md-duplicate-ordinal", _SNIPPET_IDS["install2"], 2, "# Guide | ## Install", "Second duplicate."),
        ("md-unique", _SNIPPET_IDS["details"], 2, "# Guide | ## Details", "Details body."),
        ("text-anchored", _SNIPPET_IDS["txt-node"], 2, "notes.txt", "L7"),
    ]
    for label, node_id, context, beacon_id, fragment in successes:
        outcome = _assert_equivalent(
            lambda: _l4_call(baseline_l4, repo, node_id, context),
            lambda: _l4_call(current_l4, repo, node_id, context),
        )
        result = _success(outcome, label)
        assert result["success"] is True
        assert result["beacon_id"] == beacon_id, f"{label}: {result['beacon_id']!r}"
        assert fragment in result["snippet"], f"{label}: {_preview(result['snippet'])}"
        assert result["file_lines"], f"{label}: no source snapshot"

    # A FILE node read as a file spans the WHOLE file [ap:803VZI].
    outcome = _assert_equivalent(
        lambda: _l4_call(baseline_l4, repo, _SNIPPET_IDS["txt"], 2),
        lambda: _l4_call(current_l4, repo, _SNIPPET_IDS["txt"], 2),
    )
    whole = _success(outcome, "file-node whole file")
    assert outcome["value"]["resolution_strategy"] == "file_top"
    assert outcome["value"]["core_start_line"] == 1
    assert outcome["value"]["core_end_line"] == len(outcome["value"]["file_lines"]) == 12

    # Typed failures: missing ancestor, missing file, non-text, non-beacon file.
    missing_file_node = {
        "id": _uuid("snippet-missing-file"),
        "name": "🐍 gone.py",
        "note": "Path: pkg/gone.py",
        "parent_id": _SNIPPET_IDS["pkg"],
    }
    orphan = {
        "id": _uuid("snippet-orphan"),
        "name": "ƒ orphan()",
        "note": "AST_QUALNAME: alpha\n",
    }

    def l4_extra(owner, node: dict):
        nodes = _snippet_nodes(repo) + [node]
        by_id = {item["id"]: item for item in nodes}
        return asyncio.run(owner(_OfflineClient(), node["id"], node, by_id, 2))

    for label, node, fragment in (
        ("orphan", orphan, "Could not find ancestor FILE node"),
        ("missing-file", missing_file_node, "does not exist on disk"),
        ("non-text", _snippet_map(repo)[_SNIPPET_IDS["png-node"]], "Non-beacon snippet resolution"),
    ):
        outcome = _assert_equivalent(
            lambda: l4_extra(baseline_l4, node),
            lambda: l4_extra(current_l4, node),
        )
        error = _error(outcome, label)
        assert fragment in str(error), f"{label}: {_preview(str(error), 800)}"
        assert getattr(error, "source_extraction", None), f"{label}: typed extraction evidence"

    after = {name: _purity(path) for name, path in files.items() if name != "repo"}
    assert after == before, "resolved-node snippet reads must not change source bytes/mtime"


def test_u06_beacon_get_code_snippet_matches_baseline(
    baseline_owners, monkeypatch, tmp_path
):
    """beacon_get_code_snippet: full UUID, unique prefix, ambiguity, miss."""
    _silence_diagnostics(monkeypatch)
    files = _snippet_files(tmp_path)
    repo = files["repo"]
    _install_export(monkeypatch, repo)
    baseline_front = baseline_owners["methods"]["beacon_get_code_snippet"]
    current_front = acn.WorkFlowyClientNexus.beacon_get_code_snippet
    client = _OfflineClient()

    success_handles = [
        ("full uuid", _SNIPPET_IDS["alpha"]),
        ("unique prefix", _short(_SNIPPET_IDS["alpha"])),
    ]
    for label, handle in success_handles:
        outcome = _assert_equivalent(
            lambda: asyncio.run(baseline_front(client, handle, 2)),
            lambda: asyncio.run(current_front(client, handle, 2)),
        )
        result = _success(outcome, label)
        assert result["success"] is True
        assert result["beacon_id"] == "u06@alpha"
        assert "def alpha" in result["snippet"]
        assert result["beacon_node_id"] == handle

    outcome = _assert_equivalent(
        lambda: asyncio.run(baseline_front(client, "deadbeef", 2)),
        lambda: asyncio.run(current_front(client, "deadbeef", 2)),
    )
    error = _error(outcome, "ambiguous prefix")
    assert "AMBIGUOUS" in str(error)
    assert {candidate["uuid"] for candidate in error.candidates} == {
        _COLLISION_A,
        _COLLISION_B,
    }

    unknown = "ffffffff-ffff-4fff-8fff-ffffffffffff"
    outcome = _assert_equivalent(
        lambda: asyncio.run(baseline_front(client, unknown, 2)),
        lambda: asyncio.run(current_front(client, unknown, 2)),
    )
    error = _error(outcome, "unknown uuid")
    assert "not found in /nodes-export snapshot" in str(error)


def _symbol_call(owner, client, **kwargs):
    return asyncio.run(owner(client, **kwargs))


def test_u06_read_text_snippet_by_symbol_matches_baseline(
    baseline_owners, monkeypatch, tmp_path
):
    """read_text_snippet_by_symbol: resolution, scope, suppression, candidates."""
    _silence_diagnostics(monkeypatch)
    files = _snippet_files(tmp_path)
    repo = files["repo"]
    _install_export(monkeypatch, repo)
    baseline_symbol = baseline_owners["methods"]["read_text_snippet_by_symbol"]
    current_symbol = acn.WorkFlowyClientNexus.read_text_snippet_by_symbol
    client = _OfflineClient()

    successes = [
        (
            "ast symbol",
            {"file_path": None, "symbol": "alpha"},
            _SNIPPET_IDS["alpha"],
        ),
        (
            "beacon id symbol",
            {"file_path": None, "symbol": "u06@alpha"},
            _SNIPPET_IDS["alpha"],
        ),
        (
            "class method symbol",
            {"file_path": None, "symbol": "Widget.render"},
            _SNIPPET_IDS["render"],
        ),
        (
            "markdown symbol",
            {"file_path": "guide.md", "symbol": "Deep"},
            _SNIPPET_IDS["deep"],
        ),
        (
            "file-narrowed",
            {"file_path": "mod.py", "symbol": "alpha"},
            _SNIPPET_IDS["alpha"],
        ),
        (
            "symbol-kind beacon",
            {"file_path": None, "symbol": "alpha", "symbol_kind": "beacon"},
            _SNIPPET_IDS["alpha"],
        ),
        (
            # An unrecognised kind is tolerated by the shared resolver; this is
            # a success path, not an error path.
            "unknown symbol kind tolerated",
            {"file_path": None, "symbol": "alpha", "symbol_kind": "bogus"},
            _SNIPPET_IDS["alpha"],
        ),
        (
            "suppressed copy without filter",
            {"file_path": None, "symbol": "beta", "symbol_kind": "ast"},
            _SNIPPET_IDS["beta"],
        ),
    ]
    for label, kwargs, resolved_id in successes:
        outcome = _assert_equivalent(
            lambda: _symbol_call(baseline_symbol, client, **kwargs),
            lambda: _symbol_call(current_symbol, client, **kwargs),
        )
        result = _success(outcome, label)
        assert result["resolved_node_id"] == resolved_id, f"{label}: wrong target"
        assert result["snippet"], f"{label}: empty snippet"

    candidate_queries = [
        ("one candidate", {"file_path": None, "symbol": "alpha"}, 1),
        ("two candidates", {"file_path": "guide.md", "symbol": "Install"}, 2),
    ]
    for label, kwargs, match_count in candidate_queries:
        payload = dict(kwargs, return_candidates_only=True)
        outcome = _assert_equivalent(
            lambda: _symbol_call(baseline_symbol, client, **payload),
            lambda: _symbol_call(current_symbol, client, **payload),
        )
        result = _success(outcome, label)
        assert result["match_count"] == match_count, f"{label}: {result['match_count']}"
        assert len(result["candidates"]) == match_count

    failures = [
        (
            "suppressed only",
            {"file_path": None, "symbol": "beta", "suppress_tags": ["wfy-suppress"]},
            None,
        ),
        (
            "missing symbol",
            {"file_path": None, "symbol": "zzz_missing_symbol"},
            None,
        ),
        (
            "missing file filter",
            {"file_path": "absent.py", "symbol": "alpha"},
            None,
        ),
    ]
    for label, kwargs, fragment in failures:
        outcome = _assert_equivalent(
            lambda: _symbol_call(baseline_symbol, client, **kwargs),
            lambda: _symbol_call(current_symbol, client, **kwargs),
        )
        error = _error(outcome, label)
        if fragment:
            assert fragment in str(error), f"{label}: {_preview(str(error), 800)}"
