"""Wide carries use hashed membership without changing ordered delta semantics."""
from dataclasses import replace

import pytest

from workflowy_mcp import archive_store, cache_index as ci, dock_peek_metrics
from workflowy_mcp import f8_slice_policy, glimpse_since_policy
from workflowy_mcp.client import api_client_etch, api_client_nexus
from test_carried_index import canonical, fresh, isolated_registry, view


class OrderedIdsWithoutLinearSearch(tuple):
    def __contains__(self, value):
        raise AssertionError("A carry must not linearly search an ordered change tuple")


FAMILIES = (
    ci.TOPOLOGY,
    archive_store.ARCHIVE_TOPOLOGY,
    api_client_etch.EXPORT_TOPOLOGY,
    api_client_nexus.BEACON_TWIN_TOPOLOGY,
    dock_peek_metrics.DOCK_CHILD_TOPOLOGY,
    f8_slice_policy.SELECTION_TOPOLOGY,
    f8_slice_policy.COLLECTOR_TOPOLOGY,
    glimpse_since_policy.POLICY_SCOPE_TOPOLOGY,
)


def changes_without_linear_membership(before, after):
    changes = ci.identity_order_diff(before, after)
    delta = replace(
        changes._delta,
        adds=OrderedIdsWithoutLinearSearch(changes.adds),
        removes=OrderedIdsWithoutLinearSearch(changes.removes),
    )
    return ci.ChangeSet(delta, before.nodes_by_id, after.nodes_by_id)


def test_membership_sets_are_cached_immutable_and_keep_the_ordered_delta():
    before = view([{"id": "root"}, {"id": "old-b"}, {"id": "old-a"}])
    after = view([{"id": "root"}, {"id": "new-b"}, {"id": "new-a"}])
    changes = changes_without_linear_membership(before, after)
    assert tuple(changes.adds) == ("new-b", "new-a")
    assert tuple(changes.removes) == ("old-b", "old-a")
    assert changes.added_ids == frozenset(("new-a", "new-b"))
    assert changes.removed_ids == frozenset(("old-a", "old-b"))
    assert changes.added_ids is changes.added_ids
    assert changes.removed_ids is changes.removed_ids


@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize("kind", ("add", "remove", "replace", "mixed"))
def test_each_topology_carry_avoids_linear_membership_and_matches_fresh(family, kind):
    roots = [{"id": "root", "name": "Root"}, {"id": "other", "name": "Other"}]
    old = [
        {"id": f"old-{n:04}", "parent_id": "root", "name": f"Old {n}", "priority": n}
        for n in range(200)
    ]
    added = [
        {"id": f"new-{n:04}", "parent_id": "other", "name": f"New {n}", "priority": n}
        for n in range(200)
    ]
    before = view(roots + old)
    if kind == "add":
        rows = [*before.nodes_export["nodes"], *added]
    elif kind == "remove":
        rows = list(before.nodes_export["nodes"][:2])
    elif kind == "replace":
        rows = [
            {**record, "note": "Changed words only"} if record["id"].startswith("old-") else record
            for record in before.nodes_export["nodes"]
        ]
    else:
        rows = [
            *before.nodes_export["nodes"][:2],
            *({**record, "parent_id": "other", "priority": -n}
              for n, record in enumerate(before.nodes_export["nodes"][2:102])),
            *added,
        ]
    after = view(rows)
    changes = changes_without_linear_membership(before, after)
    spec = ci._FAMILIES[family]
    actual = spec.patch_facts(
        fresh(before, family), changes,
        {name: fresh(after, name) for name in spec.depends}, after, before,
    )
    assert canonical(family, actual) == canonical(family, fresh(after, family))
