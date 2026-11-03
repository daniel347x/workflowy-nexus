"""Small golden-definition and exact-byte comparator cells."""

import pytest

from archive_u0 import goldens as g


def test_queries_cover_all_sixteen_verbs_both_flags_and_four_lenses():
    queries = g.fixed_queries()
    plain = [row for row in queries if not row["id"].startswith("manager-")]
    assert len(queries) == 48 and len(plain) == 32
    assert len({(row["family"], row["verb"]) for row in plain}) == 16
    assert all({row["params"]["include_archives"] for row in plain if (row["family"], row["verb"]) == pair} == {False, True}
               for pair in {(row["family"], row["verb"]) for row in plain})
    assert set(g.LENSES) == {"44437d2a", "1b629c25", "fe91e78a", "1beea0e4"}
    assert len({row["id"] for row in queries}) == 48
    human = [row for row in queries if row["id"].startswith("manager-fe91e78a")]
    assert all(row["params"]["sort_by"] == "modified" and row["params"]["sort_direction"] == "asc" for row in human)


def test_fixed_queries_validate_against_registered_schemas():
    from workflowy_mcp import server
    from workflowy_mcp.mcp_api_registry import (
        _apply_param_aliases, _apply_harmless_param_drop,
        _apply_tolerated_key_slips, _apply_search_literal, validate_params,
    )
    registries = {"node": server.NODE_REGISTRY, "anchor": server.ANCHOR_REGISTRY,
                  "slice_group": server.SLICE_GROUP_REGISTRY, "glimpse": server.GLIMPSE_REGISTRY,
                  "lightning_rod": server.LIGHTNING_ROD_REGISTRY}
    for query in g.fixed_queries():
        spec = registries[query["family"]].resolve(query["verb"])
        params = dict(query["params"])
        for normalize in (_apply_param_aliases, _apply_harmless_param_drop, _apply_tolerated_key_slips, _apply_search_literal):
            params = normalize(spec, params)
        validate_params(spec, params)


def test_exact_payload_comparison_rejects_changed_or_missing_bytes(tmp_path):
    pin = g.store_payload(tmp_path, "cell", "🌱\nverbatim\n", None)
    assert g.store_payload(tmp_path, "cell", "🌱\nverbatim\n", {"cases": [pin]}) == pin
    for value in ("🌱\nchanged\n", "🌱\nverbatim"):
        with pytest.raises(g.FixtureError, match="payload mismatch"):
            g.store_payload(tmp_path, "cell", value, {"cases": [pin]})
    with pytest.raises(g.FixtureError, match="missing from manifest"):
        g.store_payload(tmp_path, "other", "same", {"cases": [pin]})


def test_failed_query_can_never_be_frozen_as_green(tmp_path):
    with pytest.raises(g.FixtureError, match="never freeze an error"):
        g.store_payload(tmp_path, "error", {"success": False, "error": {"code": "unavailable"}}, None)
    assert list(tmp_path.iterdir()) == []


def test_json_encoding_is_stable_without_normalizing_content():
    assert g.payload_bytes("🌱&amp;\n") == "🌱&amp;\n".encode("utf-8")
    assert g.payload_bytes({"b": "🌱", "a": 1}) == '{\n  "a": 1,\n  "b": "🌱"\n}\n'.encode("utf-8")
    assert g.payload_bytes({"b": "🌱", "a": 1}) == g.payload_bytes({"a": 1, "b": "🌱"})
    assert g.payload_bytes("&amp;\n") != g.payload_bytes("&\n")
