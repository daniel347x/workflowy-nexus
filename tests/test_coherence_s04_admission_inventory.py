"""S04 A4 — the extended S03 boundary inventory: every mutating boundary
carries an explicit coherence-admission classification.

Permanent inventory test: an UNCLASSIFIED mutating boundary fails loudly —
covering consolidated MCP fronts, legacy-profile tools, browser WS
ingresses, CARTO launches, and worker jobs.  The classifications live in
``tests/coherence_s03b_registry.json`` under ``admission_classes``.
"""

from __future__ import annotations

import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
REGISTRY_PATH = REPO / "tests" / "coherence_s03b_registry.json"

MUTATING_EFFECTS = {"workflowy_mutation", "config_mutation", "disk_mutation"}

NAMED_NON_MCP_BOUNDARIES = {
    "ws:mutate_node_tags",
    "ws:merge_slice_groups",
    "carto:refresh_launch",
    "carto:markdown_generate_launch",
    "carto:bulk_apply_launch",
    "carto:phase8_refresh_launch",
    "job:background_task",
    "worker:weave_worker.main",
    "legacy:mutation_tools",
    "ws:save_nodes_export_cache",
}


def _registries():
    from workflowy_mcp import server

    return (
        server.NODE_REGISTRY,
        server.TAG_REGISTRY,
        server.ANCHOR_REGISTRY,
        server.SLICE_GROUP_REGISTRY,
        server.BEACON_REGISTRY,
        server.SYSTEM_REGISTRY,
        server.GLIMPSE_REGISTRY,
        server.LIGHTNING_ROD_REGISTRY,
    )


def _admission_classes() -> dict:
    return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))["admission_classes"]


def collect_unclassified_mutating_boundaries(
    registries=None, admission_classes: dict | None = None
) -> list[str]:
    """Every mutating OperationSpec must have an ``mcp:`` admission class.

    Returns the list of UNCLASSIFIED mutating boundaries (must be empty).
    """

    from workflowy_mcp.coherence.admission import (
        ADMISSION_CLASS_PROCEED,
        mutation_admission_class,
    )

    if registries is None:
        registries = _registries()
    if admission_classes is None:
        admission_classes = _admission_classes()
    missing: list[str] = []
    for registry in registries:
        for spec in registry.operations():
            if not (set(spec.side_effects) & MUTATING_EFFECTS):
                continue
            cls = mutation_admission_class(
                spec.canonical_name, spec.side_effects, spec.cache_backed
            )
            if cls == ADMISSION_CLASS_PROCEED:
                continue  # proceed-class (cache-free config mutations et al.)
            if f"mcp:{spec.canonical_name}" not in admission_classes:
                missing.append(spec.canonical_name)
    return missing


def test_every_mutating_mcp_operation_is_classified():
    assert collect_unclassified_mutating_boundaries() == []


def test_named_non_mcp_boundaries_are_classified():
    classes = _admission_classes()
    missing = NAMED_NON_MCP_BOUNDARIES - set(classes)
    assert missing == set(), f"non-MCP mutating boundaries without classification: {missing}"
    for name in NAMED_NON_MCP_BOUNDARIES:
        entry = classes[name]
        for field in ("class", "gate", "owner", "first_side_effect"):
            assert entry.get(field), f"{name}: admission entry missing {field}"


def test_mcp_entry_classes_match_the_runtime_authority():
    from workflowy_mcp.coherence.admission import mutation_admission_class

    classes = _admission_classes()
    for registry in _registries():
        for spec in registry.operations():
            entry = classes.get(f"mcp:{spec.canonical_name}")
            if entry is None:
                continue
            runtime = mutation_admission_class(
                spec.canonical_name, spec.side_effects, spec.cache_backed
            )
            assert entry["class"] == runtime, spec.canonical_name


def test_no_stale_mcp_entries():
    classes = _admission_classes()
    live = set()
    for registry in _registries():
        for spec in registry.operations():
            live.add(spec.canonical_name)
    stale = sorted(
        key[len("mcp:") :]
        for key in classes
        if key.startswith("mcp:") and key[len("mcp:") :] not in live
    )
    assert stale == [], f"admission_classes entries for removed operations: {stale}"


def test_unclassified_mutating_boundary_fails_the_check():
    """A4: an injected unclassified mutating boundary is reported loudly."""

    from workflowy_mcp.mcp_api_registry import OperationRegistry, OperationSpec

    async def _handler(params):
        return {}

    rogue = OperationRegistry("rogue", "rogue family")
    rogue.register(
        OperationSpec(
            family="rogue",
            verb="mutate",
            cache_backed=True,
            summary="Unclassified mutating operation.",
            side_effects=("workflowy_mutation",),
            async_mode="never",
            params_schema={"type": "object", "properties": {}, "additionalProperties": False},
            returns={"description": "x"},
            examples=(),
            related=(),
            handler=_handler,
        )
    )
    missing = collect_unclassified_mutating_boundaries(
        registries=(rogue,), admission_classes=_admission_classes()
    )
    assert missing == ["rogue.mutate"]


def test_every_legacy_mutation_tool_resolves_to_a_classified_canonical():
    from workflowy_mcp import server
    from workflowy_mcp.coherence.admission import (
        ADMISSION_CLASS_REFUSE_HARD_DIRT,
        mutation_admission_class,
    )
    from workflowy_mcp.legacy_tool_mapping import LEGACY_TOOL_MAPPING

    checked = 0
    for entry in LEGACY_TOOL_MAPPING:
        tool_name = str(getattr(entry, "legacy_tool", ""))
        if not tool_name:
            continue
        if tool_name == "lightning_rod":
            # The split-by-mode legacy tool: each mutation MODE must classify.
            for mode in ("ensure_beacons", "remove_beacon_tags", "mutate_node_tags"):
                spec = server._legacy_admission_spec(tool_name, {"mode": mode})
                assert spec is not None, mode
                assert (
                    mutation_admission_class(
                        spec.canonical_name, spec.side_effects, spec.cache_backed
                    )
                    == ADMISSION_CLASS_REFUSE_HARD_DIRT
                ), mode
                checked += 1
            continue
        spec = server._legacy_admission_spec(tool_name, {})
        if spec is None:
            continue  # read-safe or cache-free legacy tools
        if set(spec.side_effects) & MUTATING_EFFECTS:
            assert (
                mutation_admission_class(
                    spec.canonical_name, spec.side_effects, spec.cache_backed
                )
                == ADMISSION_CLASS_REFUSE_HARD_DIRT
            ), tool_name
            checked += 1
    assert checked > 0


def test_carto_recheck_descriptions_are_current():
    """S04 Remediation Chain 2 (work-order item 4) — currency assertion:
    the CARTO recheck descriptions record the PREPARED execution recheck
    (before preparation side effects) and the DETACHED WORKER recheck
    (before mutation dispatch); the stale 'launch-gated / no mid-flight
    abort' wording must never return."""

    classes = _admission_classes()
    blob = json.dumps(classes).lower()
    assert "launch-gated" not in blob, "stale 'launch-gated' wording returned"
    assert "mid-flight abort" not in blob, "stale 'no mid-flight abort' wording returned"
    refresh = str(classes["carto:refresh_launch"]["recheck"]).lower()
    assert "prepared" in refresh, "prepared execution recheck not recorded"
    assert "before preparation" in refresh, "preparation-side-effect timing not recorded"
    assert "mutation dispatch" in refresh, "detached worker recheck not recorded"
    assert "weave_worker.main" in refresh
    for name in ("carto:markdown_generate_launch", "carto:phase8_refresh_launch"):
        recheck = str(classes[name]["recheck"]).lower()
        assert "mutation dispatch" in recheck, f"{name}: worker recheck not recorded"
        assert "weave_worker.main" in recheck, f"{name}: worker gate not named"
