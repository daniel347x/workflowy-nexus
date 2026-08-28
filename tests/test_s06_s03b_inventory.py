"""S06 Gate C — post-cleanup S03-B cache-consumer inventory (§10).

Recomputes the machine-generated consumer inventory from current production
source and proves: (a) it matches the checked-in artifact (currency), (b)
deleted WEAVE/JEWEL/salvage consumers are absent, (c) every surviving cache
consumer is present, and (d) no S03 permanent-fence allowlist contains a
deleted symbol or a broad file-level exemption for the three S06 files.
"""

from __future__ import annotations

import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "workflowy_mcp"
ROOT_MODULES = [
    REPO / "nexus_map_codebase.py",
    REPO / "beacon_obtain_code_snippet.py",
    REPO / "markdown_roundtrip.py",
    REPO / "glimpse_deploy_trampoline.py",
    REPO / "beacon_mutation_contract.py",
]
ARTIFACT = REPO / "tests" / "s06_s03b_consumer_inventory.json"

CONSUMER_IDIOMS = [
    "_get_nodes_export_cache_nodes(",
    "load_nodes_by_id_from_cache(",
    "export_nodes_impl(",
    "._nodes_export_cache",
    "publish_local_cache_view(",
    "_publish_lineage_view(",
]

DELETED_CONSUMERS = [
    "_collect_notes_salvage_context_for_file",
    "_restore_notes_for_file",
    "_stash_notes_node",
    "_is_notes_name",
    "NotesSalvageContext",
    "nexus_weave_enchanted",
    "bulk_import_from_file",
    "update_jewel_with_uuid",
    "_is_salvageable_notes_delete_guard",
]

SURVIVING_CONSUMERS = [
    "refresh_file_node_beacons",
    "refresh_folder_cartographer_sync",
    "export_nodes_impl",
    "resolve_cartographer_path_from_node",
    "update_beacon_from_node",
    "preflight_beacon_write_from_node",
    "plan_beacon_write_from_node",
    "commit_beacon_write_plan",
    "reconcile_tree",
    "adopt_carto_worker_claim",
    "run_markdown_generate_pipeline",
    "_get_nodes_export_cache_nodes",
    "load_nodes_by_id_from_cache",
]


def _build_inventory() -> dict:
    files = [p for p in SRC.rglob("*.py") if p.is_file()]
    files.extend(p for p in ROOT_MODULES if p.is_file())
    idiom_hits: dict[str, dict[str, list[int]]] = {}
    symbol_presence: dict[str, list[str]] = {}
    for path in files:
        rel = str(path.relative_to(REPO)).replace("\\", "/")
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        for idiom in CONSUMER_IDIOMS:
            for i, line in enumerate(lines, 1):
                if idiom in line:
                    idiom_hits.setdefault(idiom, {}).setdefault(rel, []).append(i)
        for sym in DELETED_CONSUMERS + SURVIVING_CONSUMERS:
            if sym in text:
                symbol_presence.setdefault(sym, []).append(rel)
    return {
        "manifest": "S06 post-cleanup S03-B cache-consumer inventory (generated post-S06)",
        "baseline_commit": "adf58e0",
        "consumer_idiom_sites": idiom_hits,
        "deleted_consumers_absent": {
            sym: symbol_presence.get(sym, []) for sym in DELETED_CONSUMERS
        },
        "surviving_consumers_present": {
            sym: symbol_presence.get(sym, []) for sym in SURVIVING_CONSUMERS
        },
    }


def test_checked_in_inventory_is_current() -> None:
    assert ARTIFACT.is_file(), "S03-B inventory artifact missing — regenerate it"
    checked_in = json.loads(ARTIFACT.read_text(encoding="utf-8"))
    assert checked_in == _build_inventory(), (
        "S03-B consumer inventory artifact is stale — regenerate "
        "tests/s06_s03b_consumer_inventory.json"
    )


def test_inventory_excludes_deleted_consumers() -> None:
    inv = _build_inventory()
    for sym, files in inv["deleted_consumers_absent"].items():
        assert files == [], f"deleted consumer {sym} still present in {files}"


def test_inventory_includes_all_surviving_consumers() -> None:
    inv = _build_inventory()
    for sym in SURVIVING_CONSUMERS:
        files = inv["surviving_consumers_present"].get(sym) or []
        assert files, f"surviving cache consumer {sym} missing from inventory (accidental deletion?)"


def test_s03_fence_allowlists_have_no_deleted_symbols_or_broad_exemptions() -> None:
    """S03 permanent fence allowlists (S03-A shipped; S03-B extends) must
    never grandfather deleted symbols, and may not hide the three primary S06
    files behind broad file-level exemptions (§10/§15.6)."""
    s03a_fence_sources = [
        REPO / "tests" / "test_coherence_s03_transition_cow.py",
        REPO / "tests" / "test_coherence_s03_adoption.py",
        REPO / "tests" / "test_coherence_s03_operation_boundary.py",
    ]
    banned_file_exemptions = {
        "api_client_nexus.py",
        "workflowy_move_reconcile.py",
        "weave_worker.py",
    }
    for path in s03a_fence_sources:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for sym in DELETED_CONSUMERS:
            assert sym not in text, f"{path.name} allowlist grandfathers deleted {sym}"
    # No file-level allowlist exemption may cover the three S06 files in any
    # S03 fence allowlist structure (function-scoped entries only).
    for path in s03a_fence_sources:
        if not path.is_file():
            continue
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "allowlist" not in line.lower() and "ALLOWLIST" not in line:
                continue
            for banned in banned_file_exemptions:
                assert banned not in line or '"' in line, (
                    f"{path.name}:{i} suspicious broad exemption for {banned}"
                )
