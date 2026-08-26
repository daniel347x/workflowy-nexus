"""S01 §13.5 — CacheView and copy-on-write publication tests."""

from __future__ import annotations

import os
import threading

import pytest

from workflowy_mcp.coherence import (
    ApplicationMode,
    CacheView,
    CacheViewPublisher,
    SemanticEffect,
    apply_journal_transaction,
)
from workflowy_mcp.coherence.errors import CacheViewError, EffectApplicationError
from workflowy_mcp.coherence.schema import JournalProducer, JournalTransaction

NOW = "2026-11-01T00:00:00+00:00"
EPOCH = "e" * 32


def _payload() -> dict:
    return {
        "nodes": [
            {"id": "A", "name": "alpha", "priority": 100},
            {"id": "B", "name": "beta", "priority": 200, "note": "b"},
        ],
        "_meta": 1,
    }


def _view(payload=None, seq: int = 0) -> CacheView:
    return CacheView.build(
        epoch_number=1, epoch_id=EPOCH, adopted_sequence=seq, nodes_export=payload or _payload()
    )


def _tx(sequence: int, effects) -> JournalTransaction:
    return JournalTransaction(
        schema_version=1,
        account_scope_id="a" * 32,
        sequence=sequence,
        previous_sequence=sequence - 1,
        transaction_id=f"tx{sequence:030d}",
        published_epoch_id=EPOCH,
        operation_kind="test",
        committed_at=NOW,
        producer=JournalProducer(
            pid=os.getpid(), pid_create_time=1.0, owner_kind="process", ownership_kind="none"
        ),
        verification=(),
        effects=tuple(effects),
    )


def test_index_and_payload_share_owned_identity_within_view():
    view = _view()
    node_from_index = view.nodes_by_id["A"]
    node_from_list = next(n for n in view.nodes_export["nodes"] if n["id"] == "A")
    assert node_from_index is node_from_list


def test_caller_mutation_after_build_cannot_affect_view():
    payload = _payload()
    view = _view(payload)
    payload["nodes"][0]["name"] = "MUTATED"
    payload["nodes"].append({"id": "X"})
    payload["_meta"] = 999
    assert view.nodes_by_id["A"]["name"] == "alpha"
    assert "X" not in view.nodes_by_id
    assert view.nodes_export["_meta"] == 1


def test_no_alias_between_views():
    view1 = _view()
    tx = _tx(1, [SemanticEffect.node_fields("A", ["name"], {"name": "v2"})])
    view2 = apply_journal_transaction(view1, tx, expected_sequence=1)
    assert view2.nodes_by_id["A"] is not view1.nodes_by_id["A"]
    assert view1.nodes_by_id["A"]["name"] == "alpha"


def test_cow_transform_leaves_captured_old_view_unchanged():
    publisher = CacheViewPublisher(_view())
    captured = publisher.capture()

    def transform(view: CacheView) -> CacheView:
        tx = _tx(1, [SemanticEffect.node_fields("A", ["name"], {"name": "v2"})])
        return apply_journal_transaction(view, tx, expected_sequence=1)

    published = publisher.build_and_publish(transform, expected_current=captured)
    assert published.nodes_by_id["A"]["name"] == "v2"
    assert captured.nodes_by_id["A"]["name"] == "alpha"
    assert publisher.capture() is published


def test_transform_returning_input_rejected():
    publisher = CacheViewPublisher(_view())
    with pytest.raises(CacheViewError):
        publisher.build_and_publish(lambda view: view)


def test_publisher_readers_see_whole_generation_a_or_b():
    publisher = CacheViewPublisher(_view())
    errors: list[str] = []
    stop = threading.Event()

    def reader() -> None:
        while not stop.is_set():
            view = publisher.capture()
            a_name = view.nodes_by_id["A"]["name"]
            b_note = view.nodes_by_id["B"].get("note")
            # generation A: alpha/b ; generation B: v2/b2 — never mixed
            if (a_name, b_note) not in (("alpha", "b"), ("v2", "b2")):
                errors.append(f"mixed generation: {a_name}/{b_note}")

    def writer() -> None:
        for _ in range(50):
            tx = _tx(1, [
                SemanticEffect.node_fields("A", ["name"], {"name": "v2"}),
                SemanticEffect.node_fields("B", ["note"], {"note": "b2"}),
            ])
            publisher.build_and_publish(
                lambda view, tx=tx: apply_journal_transaction(view, tx, expected_sequence=1)
            )

    thread = threading.Thread(target=reader)
    thread.start()
    writer()
    stop.set()
    thread.join(timeout=5)
    assert not errors


def test_stale_expected_current_publication_fails():
    publisher = CacheViewPublisher(_view())
    captured = publisher.capture()
    publisher.publish(_view(_payload(), seq=2))
    with pytest.raises(CacheViewError):
        publisher.publish(_view(_payload(), seq=3), expected_current=captured)
    with pytest.raises(CacheViewError):
        publisher.build_and_publish(lambda v: _view(_payload(), seq=3), expected_current=captured)


def test_duplicate_and_missing_ids_fail_before_publication():
    with pytest.raises(CacheViewError):
        _view({"nodes": [{"id": "A"}, {"id": "A"}]})
    with pytest.raises(CacheViewError):
        _view({"nodes": [{"name": "no id"}]})
    with pytest.raises(CacheViewError):
        _view({"no_nodes": []})
    with pytest.raises(CacheViewError):
        CacheView.build(epoch_number=1, epoch_id=EPOCH, adopted_sequence=0, nodes_export={"nodes": [{"id": " "}]})


def test_journal_apply_advances_sequence_only_after_full_success():
    view = _view()
    good = _tx(1, [SemanticEffect.node_fields("A", ["name"], {"name": "v2"})])
    view1 = apply_journal_transaction(view, good, expected_sequence=1)
    assert view1.adopted_sequence == 1
    bad = _tx(2, [SemanticEffect.node_fields("GHOST", ["name"], {"name": "x"})])
    with pytest.raises(EffectApplicationError):
        apply_journal_transaction(view1, bad, expected_sequence=2, mode=ApplicationMode.PUBLICATION_STRICT)
    assert view1.adopted_sequence == 1  # unchanged
