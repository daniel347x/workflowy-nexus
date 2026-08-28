"""S03-B2 Gate (c) — detached-worker manifest bootstrap tests (§10/§14.5).

The governed worker adopts the CURRENT coherence manifest (base + contiguous
journal through head) after exact claim adoption and before any mutation
work.  The launcher-selected job-basis snapshot remains job-premise
validation (preparation lineage), never the cache authority.  Claim adoption
precedes coherence adoption; mismatch/gap fails before mutation with zero
mutation and the existing job-failure + claim finalization path; no
/nodes-export call, no newest-timestamp search; one view for the entire
worker operation.
"""

from __future__ import annotations

import asyncio
import os
from functools import wraps
from pathlib import Path

import pytest
from coherence_harness import NOW, s02_node

from workflowy_mcp.coherence import (
    initialize_manifest_if_absent,
    manifest_with_updates,
    new_bootstrap_manifest,
    write_manifest,
)
from workflowy_mcp.coherence.effects import SemanticEffect
from workflowy_mcp.coherence.journal_store import append_journal_transaction
from workflowy_mcp.coherence.operation_cache import (
    current_operation_cache,
    pin_worker_operation_cache,
)
from workflowy_mcp.coherence.schema import JournalProducer
from workflowy_mcp.coherence.snapshot_store import (
    new_snapshot_candidate_path,
    write_snapshot_candidate,
)


def async_test(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return wrapper


BASE_NODES = [s02_node("A", name="alpha"), s02_node("B", name="beta", parent_id="A")]


def _producer() -> JournalProducer:
    return JournalProducer(
        pid=os.getpid(), pid_create_time=1.0, owner_kind="process", ownership_kind="none"
    )


def _make_client(tmp_path: Path, monkeypatch):
    from pydantic import SecretStr

    from workflowy_mcp.client.api_client_core import WorkFlowyClientCore
    from workflowy_mcp.models import APIConfiguration

    jobs_root = tmp_path / "cartographer_jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    snapshot_dir = tmp_path / "snapshots"
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(
        "workflowy_mcp.carto_job_governance.get_cartographer_jobs_dir",
        lambda: jobs_root,
    )

    def _runtime_subdir(*parts):
        if parts == ("nodes_export_cache",):
            snapshot_dir.mkdir(parents=True, exist_ok=True)
            return snapshot_dir
        return tmp_path.joinpath(*parts)

    monkeypatch.setattr(
        "workflowy_mcp.client.api_client_core.get_runtime_subdir", _runtime_subdir
    )
    config = APIConfiguration(
        api_key=SecretStr("test-key-1234"), base_url="https://workflowy.com/api/v1"
    )
    return WorkFlowyClientCore(config), jobs_root, snapshot_dir


def _make_lineage_client(tmp_path: Path, monkeypatch, nodes=BASE_NODES):
    probe, _jr, snapshot_dir = _make_client(tmp_path, monkeypatch)
    paths = probe._coherence_paths()
    manifest = initialize_manifest_if_absent(
        paths, new_bootstrap_manifest(paths.account_root.name, now=NOW)
    )
    candidate = write_snapshot_candidate(
        new_snapshot_candidate_path(snapshot_dir),
        {"nodes": list(nodes)},
        account_scope_id=paths.account_root.name,
        epoch_number=manifest.epoch_number,
        epoch_id=manifest.epoch_id,
        incorporated_through_seq=0,
        publication_kind="full_refresh",
    )
    write_manifest(
        paths,
        manifest_with_updates(
            manifest, base_snapshot_path=candidate, coherence_mode="transition"
        ),
        expected_epoch_id=manifest.epoch_id,
        expected_head_seq=0,
    )
    client, _jr2, _sd2 = _make_client(tmp_path, monkeypatch)
    return client, paths, candidate


# ---------------------------------------------------------------------------
# §10.1/§10.2 — current-head adoption (never merely the job basis)
# ---------------------------------------------------------------------------


@async_test
async def test_worker_adopts_current_head_not_just_job_basis(tmp_path, monkeypatch):
    """The job-basis publish alone (the S03-A path) leaves the worker behind
    the journal head; Gate-(c) adoption replays the tail to head BEFORE any
    mutation work."""
    client, paths, _candidate = _make_lineage_client(tmp_path, monkeypatch)

    # A post-basis journal record (a governed mutation committed elsewhere).
    append_journal_transaction(
        paths,
        operation_kind="test",
        effects=[SemanticEffect.node_create(s02_node("C", name="gamma", parent_id="B"))],
        producer=_producer(),
    )

    # The worker's fresh client warm-started at the base (adopted seq 0);
    # WITHOUT current-head adoption it would miss C entirely.
    warm = client._cache_view_publisher.capture()
    assert warm.adopted_sequence == 0
    assert "C" not in warm.nodes_by_id

    # Gate (c): current manifest-head adoption, then the worker pin.
    result = await client._adopt_coherence_head()
    assert result.disposition == "tail_replayed"
    assert result.to_sequence == 1
    pinned = await pin_worker_operation_cache(client, "worker:carto_refresh:job-1")
    assert pinned.nodes_by_id["C"]["name"] == "gamma"
    assert pinned.view.adopted_sequence == 1
    # One view for the entire worker operation: the accessor serves it.
    assert client._get_nodes_export_cache_nodes() is pinned.view.nodes_export["nodes"]


@async_test
async def test_worker_does_not_re_adopt_mid_job(tmp_path, monkeypatch):
    """§10.3: unrelated records appended AFTER the worker's adoption are not
    picked up mid-job — the pinned snapshot is the whole job's view."""
    client, paths, _candidate = _make_lineage_client(tmp_path, monkeypatch)
    await client._adopt_coherence_head()
    pinned = await pin_worker_operation_cache(client, "worker:job-2")

    append_journal_transaction(
        paths,
        operation_kind="test",
        effects=[SemanticEffect.node_create(s02_node("C", name="gamma"))],
        producer=_producer(),
    )
    # The pinned worker snapshot is unchanged; the accessor serves it.
    assert "C" not in pinned.nodes_by_id
    assert "C" not in {
        node.get("id") for node in client._get_nodes_export_cache_nodes()
    }


@async_test
async def test_worker_bootstrap_gap_fails_before_mutation(tmp_path, monkeypatch):
    """§10.2: a journal gap/corruption fails the bootstrap loudly — zero
    mutation, no pinned snapshot (the worker's failure path finalizes the
    claim and records the job failed)."""
    from workflowy_mcp.coherence.errors import JournalIntegrityError
    from workflowy_mcp.coherence.paths import journal_record_filename

    client, paths, _candidate = _make_lineage_client(tmp_path, monkeypatch)
    append_journal_transaction(
        paths,
        operation_kind="test",
        effects=[SemanticEffect.node_create(s02_node("C", name="gamma"))],
        producer=_producer(),
    )
    # Corrupt the lineage: delete the committed record above the head so the
    # manifest points past a MISSING artifact, and force the head forward so
    # the gap is real.
    record = paths.journal_dir / journal_record_filename(1)
    assert record.exists()
    record.unlink()
    manifest = paths.manifest_path
    import json as _json

    raw = _json.loads(manifest.read_text(encoding="utf-8"))
    raw["journal_head_seq"] = 1
    manifest.write_text(_json.dumps(raw), encoding="utf-8")

    with pytest.raises(JournalIntegrityError):
        await client._adopt_coherence_head()
    assert current_operation_cache(required=False) is None
    # The worker's own view never advanced past the base.
    assert client._cache_view_publisher.capture().adopted_sequence == 0


@async_test
async def test_worker_pin_refuses_unpopulated_bootstrap(tmp_path, monkeypatch):
    """§10.2 + seal item 8: a bootstrap manifest with no base fails the
    worker's pin with actionable refresh-required guidance before mutation."""
    from workflowy_mcp.coherence.errors import CoherenceStateMissingError

    client, _jr, _sd = _make_client(tmp_path, monkeypatch)  # no manifest at all
    with pytest.raises(CoherenceStateMissingError, match="cache refresh"):
        await pin_worker_operation_cache(client, "worker:job-3")
    assert current_operation_cache(required=False) is None


# ---------------------------------------------------------------------------
# §10.1 ordering + job-basis validation retention
# ---------------------------------------------------------------------------


def test_worker_source_order_claim_then_coherence_then_pin() -> None:
    """§10.1 ordering lock on the shipped worker bootstrap: exact claim
    adoption FIRST, then client init, then job-basis lineage validation,
    then current manifest-head adoption, then the worker pin, then dispatch."""
    source = (Path(__file__).resolve().parents[1] / "src/workflowy_mcp/weave_worker.py").read_text(
        encoding="utf-8"
    )
    adoption = source.index("adopt_carto_worker_claim(args.carto_job_file)")
    client_import = source.index(
        "from workflowy_mcp.client.api_client import WorkFlowyClient"
    )
    validation = source.index("load_usable_nodes_export_snapshot(")
    head_adoption = source.index("client._adopt_coherence_head()")
    worker_pin = source.index("pin_worker_operation_cache(")
    dispatch = source.index('if mode == "carto_refresh":')
    assert adoption < client_import < validation < head_adoption < worker_pin < dispatch
    # The S03-A job-basis-only publish is retired from the worker bootstrap.
    assert "client._publish_lineage_view(" not in source
    # No /nodes-export call, no newest-timestamp search in the worker.
    assert "nodes-export" not in source.split("pin_worker_operation_cache(")[1].split("log_worker")[0]


def test_job_basis_lineage_validation_rejects_mismatch(tmp_path) -> None:
    """§10.2: the retained job-basis validation fails loudly when the job's
    declared lineage does not match its snapshot wrapper."""
    from workflowy_mcp.carto_job_governance import load_usable_nodes_export_snapshot
    from workflowy_mcp.coherence.snapshot_store import (
        new_snapshot_candidate_path,
        write_snapshot_candidate,
    )

    candidate = write_snapshot_candidate(
        new_snapshot_candidate_path(tmp_path / "snapshots"),
        {"nodes": [{"id": "A"}]},
        account_scope_id="a" * 32,
        epoch_number=3,
        epoch_id="e" * 32,
        incorporated_through_seq=7,
        publication_kind="full_refresh",
    )
    from workflowy_mcp.coherence.errors import CoherenceSchemaError

    usable = load_usable_nodes_export_snapshot(candidate)
    assert usable["payload"]["nodes_export"]["nodes"] == [{"id": "A"}]
    with pytest.raises(CoherenceSchemaError):
        load_usable_nodes_export_snapshot(
            candidate,
            expected_lineage={
                "account_scope_id": "a" * 32,
                "epoch_number": 3,
                "epoch_id": "f" * 32,  # wrong epoch identity
                "incorporated_through_seq": 7,
            },
        )
