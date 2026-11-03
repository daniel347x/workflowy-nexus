"""RT-1 before-append goldens on real F2 plus the frozen F3′ live view.

Only settings/GET transport are substituted, by the already tested RT-0
fixture adapter. All sixteen surfaces use their registered production paths.
Golden payloads are exact bytes; no content-normalization or missing-data skip.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
import json
from pathlib import Path

from archive_u0.fixtures import ARCHIVES, MANAGER, FixtureError, digest, file_sha256, load_fixture
from archive_u0.rt0 import write_json
from archive_u0.rt0_child import dispatch, warm_client, wire_server

LENSES = {
    "44437d2a": {"tags": ["sift-sessions"]},
    "1b629c25": {"tags": ["sift-programs"]},
    "fe91e78a": {"tags": ["prog-human"], "sort_by": "modified", "sort_direction": "asc"},
    "1beea0e4": {"tags": ["mgr-sessions"]},
}
WORD = "[ap:IQRW9K]"


def fixed_queries() -> list[dict]:
    """Frozen inline equivalents of the four supplied Manager lens definitions."""
    lens = {"tags": ["sift-programs"], "root": MANAGER}
    cases = [
        ("node", "search", {"root_handle": MANAGER, "query": WORD, "literal": True, "max_matches": 20, "include_completed": True}),
        ("node", "scry", {"root_handle": ARCHIVES, "allow_anchor_dock": True, "depth": 1, "size_limit": 20000}),
        ("anchor", "search", {"dock_handle": MANAGER, "query": WORD, "literal": True, "max_matches": 20,
                                  "descend_policy": "all", "include_completed": True}),
        ("anchor", "dock.peek", {"dock_handle": ARCHIVES, "detail": "full", "recursive": False, "include_completed": True}),
        ("anchor", "dock.render", {"dock_handle": ARCHIVES, "headings_only": True, "recursive": True, "descend_policy": "all"}),
        ("anchor", "dock.list", {"detail": "full", "include_local": True, "favorites_only": False}),
        ("slice_group", "render", {"lens": lens, "headings_only": True}),
        ("slice_group", "sift", {"lens": lens, "query": WORD, "literal": True, "max_matches": 20}),
        ("slice_group", "merge.render", {"lens": {"kind": "merge", "operation": "union", "inputs": [
            {"kind": "subtree", "root_handle": MANAGER}, {"kind": "subtree", "root_handle": ARCHIVES}]}, "headings_only": True}),
        ("glimpse", "run", {"root_handle": ARCHIVES, "allow_anchor_dock": True, "headings_only": True, "descend_policy": "all"}),
        ("glimpse", "estate", {"handle": {"subtree": ARCHIVES}, "headings_only": True}),
        ("lightning_rod", "gather", {"root_handle": ARCHIVES}),
        ("lightning_rod", "render_tags", {"root_handle": MANAGER, "tags": ["sift-programs"], "headings_only": True}),
        ("lightning_rod", "render_search", {"root_handle": ARCHIVES, "query": WORD, "literal": True, "headings_only": True}),
        ("lightning_rod", "render_nodes", {"symbols": [{"uuid": ARCHIVES, "expand": True}], "headings_only": True}),
        ("lightning_rod", "render_symbols", {"symbols": [{"uuid": ARCHIVES, "expand": True}], "root_handles": MANAGER, "headings_only": True}),
    ]
    result = []
    for family, verb, params in cases:
        for flag in (False, True):
            result.append({"id": f"{family}.{verb}-include-{int(flag)}", "family": family, "verb": verb,
                           "params": {**params, "include_archives": flag}})
    for short, definition in LENSES.items():
        for verb in ("render", "sift"):
            params = {"lens": {"tags": definition["tags"], "root": MANAGER}}
            params.update({key: value for key, value in definition.items() if key != "tags"})
            if verb == "render":
                params["headings_only"] = True
            else:
                params.update(query=WORD, literal=True, max_matches=20)
            for flag in (False, True):
                result.append({"id": f"manager-{short}-{verb}-include-{int(flag)}", "family": "slice_group", "verb": verb,
                               "params": {**params, "include_archives": flag}})
    return result


def payload_bytes(result) -> bytes:
    if isinstance(result, dict) and (result.get("success") is False or result.get("error")):
        raise FixtureError(f"golden query failed, never freeze an error as green: {str(result)[:1200]}")
    if isinstance(result, str):
        return result.encode("utf-8")
    return (json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def assert_payload(pin: dict, raw: bytes) -> None:
    if len(raw) != pin["bytes"] or digest(raw) != pin["sha256"]:
        raise FixtureError(f"golden payload mismatch: {pin['id']}")


def verify_golden_files(directory: Path, manifest: dict) -> None:
    if len(manifest["cases"]) != 61:
        raise FixtureError("RT-1 manifest must contain inventory + 12 direct reads + 48 fixed queries")
    for pin in manifest["cases"]:
        try:
            raw = (directory / pin["file"]).read_bytes()
        except OSError as error:
            raise FixtureError(f"golden unavailable: {pin['file']}: {error}") from error
        assert_payload(pin, raw)


def store_payload(directory: Path, case_id: str, result, expected: dict | None) -> dict:
    raw = payload_bytes(result)
    if expected is not None:
        pin = next((row for row in expected["cases"] if row["id"] == case_id), None)
        if pin is None:
            raise FixtureError(f"golden case missing from manifest: {case_id}")
        assert_payload(pin, raw)
        return pin
    name = case_id.replace(".", "-") + ".payload"
    path = directory / name
    if path.exists() and path.read_bytes() != raw:
        raise FixtureError(f"golden payload already exists with different bytes: {name}")
    if not path.exists():
        path.write_bytes(raw)
    pin = {"id": case_id, "file": name, "bytes": len(raw), "sha256": digest(raw),
           "kind": "text" if isinstance(result, str) else "json"}
    assert_payload(pin, path.read_bytes())
    return pin


def run_goldens(root: Path, runtime: Path, monkeypatch, *, freeze=False) -> dict:
    from workflowy_mcp.archive_store import ArchiveStore, set_archive_store_for_tests
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary

    directory = root / "goldens"
    directory.mkdir(exist_ok=True)
    path = directory / "rt1-manifest.json"
    expected = json.loads(path.read_text()) if path.exists() else None
    if not freeze and expected is None:
        raise FixtureError("RT-1 goldens unavailable; select freeze mode explicitly for the B0 capture")
    if expected is not None:
        verify_golden_files(directory, expected)  # fail wrong input before any rendering
    source = json.loads((directory / "nexus-source.json").read_text())
    if freeze:
        baseline = json.loads((root / "baseline/rt0-method.json").read_text())
        if source["production_src_tree"] != baseline["source"]["production_src_tree"]:
            raise FixtureError("B0 golden freeze must use the same production source tree as RT-0")
    fixtures = load_fixture(root, "F2")
    snapshot = load_fixture(root, "F3")[0]
    client = warm_client(runtime, monkeypatch, snapshot.records)
    vocabulary = json.loads((root / "baseline/rt0-method.json").read_text())["vocabulary"]
    server = wire_server(monkeypatch, client, snapshot.records, vocabulary)

    async def slice_settings(target_tab):
        return [], None, {"auto_expand": "expand", "suppress": "suppress", "deprecated": "deprecated"}, ["wfy-suppress"], dict(vocabulary)

    monkeypatch.setattr(server, "_resolve_slice_group_config", slice_settings)
    store = ArchiveStore(folder_provider=lambda: str(root / "fixtures/f2"))
    set_archive_store_for_tests(store)

    async def collect():
        cases = []
        async with cache_operation_boundary(client, "rt1-inventory") as boundary:
            inventory = [asdict(row) for row in store.inventory(boundary.view)]
        assert len(inventory) == 9 and not any(row["state"] == "unreadable" for row in inventory)
        cases.append(store_payload(directory, "inventory-states-parents", inventory, expected))
        for fixture in fixtures:
            roots = fixture.document["archive"]["root_ids"]
            assert len(roots) == 1
            result = await dispatch(server, "node", "read", {"node_handle": roots[0], "max_lines": 0})
            cases.append(store_payload(directory, "read-file-" + Path(fixture.pin["path"]).stem, result, expected))
        for core in ("IQRW9K", "9UP8DB", "UCG4QO"):
            result = await dispatch(server, "node", "read", {"node_handle": f"[ap:{core}]", "max_lines": 0})
            cases.append(store_payload(directory, "read-ap-" + core, result, expected))
        queries = fixed_queries()
        for query in queries:
            result = await dispatch(server, query["family"], query["verb"], query["params"])
            cases.append(store_payload(directory, query["id"], result, expected))
        return cases, queries

    try:
        cases, queries = asyncio.run(collect())
        result = {"schema": "archive-u0-rt1-goldens/1", "stage": "B0 before append; append not exercised", "source": source,
                  "fixture_pins": [f.pin for f in fixtures + [snapshot]], "queries": queries, "cases": cases,
                  "settings_stub": {"dock_vocabulary": vocabulary, "postfixes": ["expand", "suppress", "deprecated"],
                                    "global_suppression": ["wfy-suppress"], "manager_lenses": LENSES},
                  "normalization": "none; exact text bytes or stable-key JSON encoding of returned structures",
                  "query_windows": "fixed grep pages and explicit scry depth/size; not product capacity limits"}
        if expected is None:
            write_json(path, result)
        verify_golden_files(directory, result)
        for fixture in fixtures + [snapshot]:
            fixture.recheck()
        return result
    finally:
        set_archive_store_for_tests(None)
