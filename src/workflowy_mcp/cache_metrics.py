"""Identity-only compatibility adapter for the carried read index.

Private lists keep their own computation. The identity proof has one owner,
cache_index.pinned_view; markers and equal content never establish provenance.
"""
from .cache_index import pinned_view


# @beacon[
#   id=cache-metrics@map-from-pinned-list,
#   role=cache map provenance,
#   slice_labels=glimpse-render,ra-workflowy-cache,
#   kind=ast,
#   comment=Delegates the exact-container proof to pinned_view and borrows its ID map only for proven operation data. Private lists retain their own filtering and rebuild semantics; no acquisition adoption or content comparison.,
# ]
def map_for_pinned_nodes(nodes):
    return view.nodes_by_id if isinstance(nodes, list) and (view := pinned_view(nodes)) is not None else None
