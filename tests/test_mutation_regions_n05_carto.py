"""Both N05 CARTO directions and observation costs, all files under tmp_path.

No stage2/lease harness, external daemon, credentials or liveness oracle.
"""

from __future__ import annotations

import json
from pathlib import Path
import asyncio
from contextlib import asynccontextmanager

import pytest

from coherence_harness import ACCOUNT_A
from n05_region_harness import graph_cache, node_uuid, region_client, model_chain
from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import mutation_locks as locks
from workflowy_mcp import mutation_lease_governance as regions
from workflowy_mcp.coherence.operation_cache import cache_operation_boundary, create_isolated_context_task


def _claim(job_id="n05-job"):
    return gov.build_claim(
        job_id=job_id, job_type="CARTO_REFRESH", dedupe_key="b" * 64,
        account_scope_id=ACCOUNT_A,
        footprint=gov.compute_footprint(None, node_uuid("a"), graph_cache(), kind="file"),
        launcher="agent", parent_job_id=None, launcher_pid=1, pid=1,
        pid_create_time=1.0, handoff_state="running", spawn_started_at=None,
        execution_owner="launcher",
    )


def _fail(*args, **kwargs):
    raise AssertionError("claim observation performed a forbidden scan/read/mutex/liveness call")


def test_claim_observer_idle_cost_and_invalidation(tmp_path, monkeypatch):
    claim = _claim()
    gov.write_claim(claim, tmp_path)
    counts = {"stat": 0, "scan": 0, "json": 0}
    stamp = [1]
    original_glob, original_read = Path.glob, gov._read_json
    def stat(path):
        counts["stat"] += 1
        return (1, 2, stamp[0])
    def glob(path, pattern):
        assert pattern == "*.lock.json"
        counts["scan"] += 1
        return original_glob(path, pattern)
    def read(path):
        counts["json"] += 1
        return original_read(path)
    monkeypatch.setattr(gov, "_claim_directory_stamp", stat)
    monkeypatch.setattr(Path, "glob", glob)
    monkeypatch.setattr(gov, "_read_json", read)
    monkeypatch.setattr(gov, "sweep_region_governance_locked", _fail)
    monkeypatch.setattr(gov, "classify_owner_liveness", _fail)
    monkeypatch.setattr(gov, "os_lock", _fail)
    observed = gov.read_interactive_carto_claims(tmp_path)
    assert len(observed) == 1 and observed[0]["claim_id"] == claim["claim_id"]
    assert counts == {"stat": 2, "scan": 1, "json": 1}
    counts.update(stat=0, scan=0, json=0)
    assert gov.read_interactive_carto_claims(tmp_path) is observed
    assert counts == {"stat": 1, "scan": 0, "json": 0}
    with pytest.raises(TypeError):
        observed[0]["root_uuid"] = node_uuid("q")
    gov.invalidate_interactive_carto_claims(tmp_path)
    assert gov.read_interactive_carto_claims(tmp_path) == observed
    assert counts == {"stat": 3, "scan": 1, "json": 1}
    stamp[0] = 2
    gov.read_interactive_carto_claims(tmp_path)
    assert counts == {"stat": 5, "scan": 2, "json": 2}


def test_claim_observer_missing_directory_and_changing_scan(tmp_path, monkeypatch):
    assert gov.read_interactive_carto_claims(tmp_path) == ()
    claim = _claim()
    gov.write_claim(claim, tmp_path)
    stamps = iter(((1, 2, 1), (1, 2, 2), (1, 2, 2), (1, 2, 2)))
    monkeypatch.setattr(gov, "_claim_directory_stamp", lambda path: next(stamps))
    original, scans = Path.glob, []
    def counted(path, pattern):
        scans.append(pattern)
        return original(path, pattern)
    monkeypatch.setattr(Path, "glob", counted)
    first = gov.read_interactive_carto_claims(tmp_path)
    assert len(first) == 1
    assert len(scans) == 1  # no spin/re-read inside the unstable observation
    assert gov.read_interactive_carto_claims(tmp_path) == first
    assert len(scans) == 2  # it was not cached as a stable hit


def test_claim_write_invalidates_before_next_observation(tmp_path, monkeypatch):
    paths = gov.governance_paths(tmp_path)
    paths.claims_dir.mkdir(parents=True)
    monkeypatch.setattr(gov, "_claim_directory_stamp", lambda path: (1, 2, 3))
    assert gov.read_interactive_carto_claims(tmp_path) == ()
    claim = _claim()
    gov.write_claim(claim, tmp_path)
    assert [c["claim_id"] for c in gov.read_interactive_carto_claims(tmp_path)] == [claim["claim_id"]]


def test_claim_terminal_status_is_not_release(tmp_path, monkeypatch):
    claim = _claim()
    path = gov.write_claim(claim, tmp_path)
    (tmp_path / "n05-job.json").write_text(json.dumps({"id": "n05-job", "status": "completed"}))
    monkeypatch.setattr(gov, "_claim_directory_stamp", lambda path: (1, 2, 3))
    observed = gov.read_interactive_carto_claims(tmp_path)
    assert len(observed) == 1, "terminal job status released its live claim"
    def failed_write(*args):
        raise OSError("injected tombstone failure")
    blocked = gov._finalize_claim_locked_outcome(claim["claim_id"], tmp_path, atomic_writer=failed_write)
    assert blocked.status == "blocked" and path.exists()
    assert gov.read_interactive_carto_claims(tmp_path) is observed
    released = gov._finalize_claim_locked_outcome(claim["claim_id"], tmp_path)
    assert released.status == "released" and not path.exists()
    assert gov.read_interactive_carto_claims(tmp_path) == (), "released claim remained observed"
    # An already-absent token also invalidates a previous observation.
    gov.write_claim(claim, tmp_path)
    gov.read_interactive_carto_claims(tmp_path)
    path.unlink()
    assert gov._finalize_claim_locked_outcome(claim["claim_id"], tmp_path).status == "already_absent"
    assert gov.read_interactive_carto_claims(tmp_path) == ()


def test_claim_observer_metadata_and_malformed_projection(tmp_path, monkeypatch, caplog):
    paths = gov.governance_paths(tmp_path)
    paths.claims_dir.mkdir(parents=True)
    valid = _claim()
    valid.update(job_type="UNKNOWN_FUTURE_JOB", additive={"arbitrary": True})
    good = paths.claims_dir / "good.lock.json"
    good.write_text(json.dumps(valid))
    debris = paths.claims_dir / "debris.lock.json"
    secret_fixture = "invalid-file-contents-never-log-me"
    debris.write_text(secret_fixture)
    (paths.claims_dir / "list.lock.json").write_text("[]")
    (paths.claims_dir / "missing.lock.json").write_text(json.dumps({"root_uuid": node_uuid("p")}))
    monkeypatch.setattr(gov, "_claim_directory_stamp", lambda path: (1, 2, 3))
    with caplog.at_level("WARNING", logger=gov.LOGGER.name):
        first = gov.read_interactive_carto_claims(tmp_path)
        assert gov.read_interactive_carto_claims(tmp_path) is first
    assert len(first) == 4
    usable = [c for c in first if "_problem" not in c]
    assert len(usable) == 1 and usable[0]["root_uuid"] == node_uuid("a")
    assert "additive" not in usable[0] and "job_type" not in usable[0]
    warnings = [r.message for r in caplog.records if "interactive region test" in r.message]
    assert len(warnings) == 3
    assert str(debris) in "\n".join(warnings)
    assert secret_fixture not in caplog.text
    assert debris.read_text() == secret_fixture


def test_claim_sweep_publication_needs_no_duplicate_scan(tmp_path, monkeypatch, caplog):
    claim = _claim()
    gov.write_claim(claim, tmp_path)
    paths = gov.governance_paths(tmp_path)
    unknown = {**claim, "job_type": "FUTURE_JOB"}
    future = paths.claims_dir / "future.lock.json"
    future.write_text(json.dumps(unknown))
    q3 = paths.leases_dir / "bad.json"
    sweep = gov.SweepResult(live_claims=[claim], unclassifiable_artifacts=[str(future), str(q3)])
    monkeypatch.setattr(Path, "glob", _fail)
    gov.publish_interactive_carto_claims(sweep, jobs_root=tmp_path)
    monkeypatch.setattr(gov, "_read_json", _fail)
    observed = gov.read_interactive_carto_claims(tmp_path)
    assert len(observed) == 2 and all("_problem" not in c for c in observed)
    assert all(c["root_uuid"] == node_uuid("a") for c in observed)
    assert caplog.records == []


def test_claim_observer_neutralizations(tmp_path, monkeypatch):
    original = gov.invalidate_interactive_carto_claims
    def witness(root):
        paths = gov.governance_paths(root)
        paths.claims_dir.mkdir(parents=True)
        assert gov.read_interactive_carto_claims(root) == ()
        claim = _claim()
        gov.write_claim(claim, root)
        assert len(gov.read_interactive_carto_claims(root)) == 1, "daemon claim invalidation was omitted"
    monkeypatch.setattr(gov, "_claim_directory_stamp", lambda path: (1, 2, 3))
    witness(tmp_path / "before")
    with monkeypatch.context() as patch:
        patch.setattr(gov, "invalidate_interactive_carto_claims", lambda jobs_root=None: None)
        with pytest.raises(AssertionError, match="daemon claim invalidation was omitted"):
            witness(tmp_path / "disabled")
    assert gov.invalidate_interactive_carto_claims is original
    witness(tmp_path / "restored")


def _admission(root, claim_root, view):
    return {
        "job_file": root / "candidate.json", "job_payload": {"id": "candidate", "type": "CARTO_REFRESH"},
        "job_type": "CARTO_REFRESH", "dedupe_key": "c" * 64,
        "account_scope_id": ACCOUNT_A,
        "footprint": gov.compute_footprint(None, node_uuid(claim_root), view, kind="file"),
        "launcher": "agent", "parent_job_id": None, "prepared": False,
        "jobs_root": root, "live_mutation_lease_view": view,
    }


def _region(kind, view):
    if kind == "ap_core":
        return regions.build_region_ap_core("ABC123")
    if kind == "special":
        return regions.build_region_child_set(regions.ReservedMutationParent.INBOX, cache_by_id=view)
    return {
        "exact_node": regions.build_region_exact_node,
        "child_set": regions.build_region_child_set,
        "subtree": regions.build_region_subtree,
    }[kind](node_uuid("p"), cache_by_id=view)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["exact_node", "child_set", "subtree", "ap_core", "special"])
@pytest.mark.parametrize("claim_root", ["vault", "a", "p", "x", "g"])
async def test_forward_consult_typed_region_matrix(tmp_path, kind, claim_root):
    client = region_client(tmp_path)
    root = client._write_governor.paths.jobs_root
    view = graph_cache()
    expected = (claim_root in model_chain("p") or kind == "subtree" and "p" in model_chain(claim_root)) if kind not in ("ap_core", "special") else False
    async with cache_operation_boundary(client, "forward"):
        async with locks.mutation_region_locks(client=client, operation_label="forward", region_factory=lambda snapshot: (_region(kind, snapshot.nodes_by_id),)):
            if expected:
                try:
                    gov.admit_carto_job_locked(**_admission(root, claim_root, view))
                except gov.AdmissionRefusal as refusal:
                    assert refusal.kind == "overlap_conflict"
                    assert refusal.details["conflict"]["node_id"] == node_uuid("p")
                    assert refusal.details["conflict"]["region"]["kind"] == kind
                else:
                    raise AssertionError("typed held region was ignored by launch")
                assert not (root / "candidate.json").exists()
            else:
                assert gov.admit_carto_job_locked(**_admission(root, claim_root, view))["admitted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["exact_node", "child_set", "subtree", "ap_core", "special"])
async def test_reverse_task_hold_matrix(tmp_path, kind, monkeypatch):
    client = region_client(tmp_path)
    monkeypatch.setattr(locks, "_long_lived_retry_after_seconds", lambda: 60.0)
    monkeypatch.setattr(gov, "read_interactive_carto_claims", _fail)
    sent = []
    ready, release = asyncio.Event(), asyncio.Event()
    owner = []
    async def hold():
        async with cache_operation_boundary(client, "carto:reverse-job") as snapshot:
            owner.append(snapshot.operation_id)
            async with _carto_task_hold(client):
                ready.set()
                await release.wait()
    task = create_isolated_context_task(hold())
    try:
        await asyncio.wait_for(ready.wait(), 10)
        async with cache_operation_boundary(client, "reverse"):
            async def enter():
                async with locks.mutation_region_locks(client=client, operation_label="reverse", region_factory=lambda snapshot: (_region(kind, snapshot.nodes_by_id),)):
                    sent.append(True)
            if kind in ("ap_core", "special"):
                await enter()
                assert sent == [True]
            else:
                try:
                    await enter()
                except locks.MutationSerializationConflictError as refusal:
                    assert refusal.reason == "long_lived_holder"
                    assert refusal.holder_id == owner[0]  # opaque operation id, not claim/job id
                    assert refusal.retry_after == 60
                else:
                    raise AssertionError("interactive typed job hold was ignored")
                assert sent == []
                assert locks._LOCKS.waiters == []
    finally:
        release.set()
        await task


@asynccontextmanager
async def _carto_task_hold(client):
    async with locks.mutation_region_locks(
        client=client, operation_label="carto:reverse-job",
        region_factory=lambda s: (regions.build_region_subtree(node_uuid("a"), cache_by_id=s.nodes_by_id),),
        hold_mode="long_lived", expected_duration_seconds=None,
    ):
        yield


@pytest.mark.asyncio
async def test_edit_first_blocks_daemon_claim_between_probe_and_send(tmp_path, monkeypatch):
    from test_mutation_regions_n05_fences import real_region_probe
    from test_mutation_serialization import dispatch
    from workflowy_mcp import server
    client, probe, ids = real_region_probe(tmp_path, monkeypatch)
    at_send, release = asyncio.Event(), asyncio.Event()
    async def paused(request, held, required):
        at_send.set()
        await release.wait()
    probe.before_send = paused
    async def edit():
        return await dispatch(server.build_node_registry(), "edit", {"node_handle": ids["source"], "name": "Owned through HTTP"})
    task = create_isolated_context_task(edit())
    try:
        await asyncio.wait_for(at_send.wait(), 10)
        root = client._write_governor.paths.jobs_root
        view = client._cache_view_publisher.capture().nodes_by_id
        args = _admission(root, "a", graph_cache())
        args.update(footprint=gov.compute_footprint(None, ids["origin"], view, kind="file"), live_mutation_lease_view=view)
        for attempt in range(2):
            with pytest.raises(gov.AdmissionRefusal) as info:
                gov.admit_carto_job_locked(**args)
            assert info.value.kind == "overlap_conflict"
            assert not (root / "candidate.json").exists()
            assert not list(gov.governance_paths(root).claims_dir.glob("*.lock.json"))
        release.set()
        assert (await task)["success"] is True and not probe.violations
        assert gov.admit_carto_job_locked(**args)["admitted"]  # only after release
    finally:
        release.set()
        await task
        await client.close()


@pytest.mark.asyncio
async def test_task_grant_precedes_first_effect_and_blocks_next_mutation(tmp_path, monkeypatch):
    client = region_client(tmp_path)
    ready, release = asyncio.Event(), asyncio.Event()
    async def job():
        async with cache_operation_boundary(client, "carto:ordered"):
            async with _carto_task_hold(client):
                assert locks.held_mutation_lock_regions(), "job effect preceded typed grant"
                ready.set()  # first possible effect occurs only after the grant
                await release.wait()
    task = create_isolated_context_task(job())
    try:
        # Join a failed pre-effect assertion rather than hiding it in a wait timeout.
        ready_task = asyncio.create_task(ready.wait())
        await asyncio.wait({task, ready_task}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            ready_task.cancel()
            await asyncio.gather(ready_task, return_exceptions=True)
            await task
        await ready_task
        async with cache_operation_boundary(client, "after-launch"):
            entered = False
            try:
                async with locks.mutation_region_locks(client=client, operation_label="after-launch", region_factory=lambda snapshot: (_region("exact_node", snapshot.nodes_by_id),)):
                    entered = True
            except locks.MutationSerializationConflictError as refusal:
                assert refusal.reason == "long_lived_holder"
            assert not entered, "job effect preceded typed grant"
    finally:
        release.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["exact_node", "child_set", "subtree"])
@pytest.mark.parametrize("mutation", ["registry", "predicate"])
async def test_reverse_task_hold_neutralizations(tmp_path, monkeypatch, kind, mutation):
    with monkeypatch.context() as patch:
        if mutation == "registry":
            patch.setattr(locks, "_scan_region_blockers", lambda *args, **kwargs: ())
        else:
            patch.setattr(locks, "regions_intersect", lambda *args, **kwargs: False)
        with pytest.raises(AssertionError, match="interactive typed job hold was ignored"):
            await test_reverse_task_hold_matrix(tmp_path / "missing", kind, patch)
    await test_reverse_task_hold_matrix(tmp_path / "restored", kind, monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["exact_node", "child_set", "subtree"])
async def test_forward_typed_reader_neutralization(tmp_path, monkeypatch, kind):
    with monkeypatch.context() as patch:
        patch.setattr(locks, "registry_held_regions", lambda: locks.RegistryMutationRegions((), None, True))
        with pytest.raises(AssertionError, match="typed held region was ignored by launch"):
            await test_forward_consult_typed_region_matrix(tmp_path / "missing", kind, "a")
    await test_forward_consult_typed_region_matrix(tmp_path / "restored", kind, "a")


@pytest.mark.asyncio
async def test_grant_before_first_effect_neutralization(tmp_path, monkeypatch):
    import sys
    @asynccontextmanager
    async def missing_grant(client):
        yield
    with monkeypatch.context() as patch:
        patch.setattr(sys.modules[__name__], "_carto_task_hold", missing_grant)
        with pytest.raises(AssertionError, match="job effect preceded typed grant"):
            await test_task_grant_precedes_first_effect_and_blocks_next_mutation(tmp_path / "missing", patch)
    await test_task_grant_precedes_first_effect_and_blocks_next_mutation(tmp_path / "restored", monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["child_set", "subtree"])
async def test_forward_w8_checks_all_real_keys_before_positive_overlap(tmp_path, monkeypatch, kind):
    from dataclasses import replace
    client = region_client(tmp_path)
    publisher = client._cache_view_publisher
    async with cache_operation_boundary(client, "all-held-w8"):
        async with locks.mutation_region_locks(client=client, operation_label="all-held-w8",
                region_factory=lambda s: (_region("exact_node", s.nodes_by_id),
                    (regions.build_region_child_set if kind == "child_set" else regions.build_region_subtree)(node_uuid("q"), cache_by_id=s.nodes_by_id))):
            view = publisher.capture()
            current = {key: value for key, value in view.nodes_by_id.items() if key != node_uuid("q")}
            # No holder can be acquired malformed: only the newer proof view
            # loses this held key, after both regions were validly acquired.
            publisher.publish(type(view).build(epoch_number=view.epoch_number, epoch_id=view.epoch_id,
                adopted_sequence=view.adopted_sequence, nodes_export={"nodes": list(current.values())}))
            with pytest.raises(gov.AdmissionRefusal) as info:
                gov.admit_carto_job_locked(**_admission(client._write_governor.paths.jobs_root, "a", graph_cache()))
            conflict = info.value.details["conflict"]
            assert conflict["reason"] == "held_key_not_in_admission_view"
            assert conflict["node_id"] == node_uuid("q") and conflict["region"] is None


@pytest.mark.asyncio
async def test_retained_watcher_publishes_observer_under_existing_lock(tmp_path, monkeypatch):
    """N07 retires only the detached observation window, not this memo publisher."""
    from types import SimpleNamespace
    from contextlib import asynccontextmanager
    from workflowy_mcp import server
    client = region_client(tmp_path)
    root = client._write_governor.paths.jobs_root
    paths = gov.governance_paths(root)
    paths.claims_dir.mkdir(parents=True)
    monkeypatch.setattr(gov, "_claim_directory_stamp", lambda path: (1, 2, 3))
    assert gov.read_interactive_carto_claims(root) == ()
    claim = _claim()
    inside = []
    @asynccontextmanager
    async def existing_sweep_lock(*args, **kwargs):
        inside.append(True)
        try:
            yield
        finally:
            inside.pop()
    publish = gov.publish_interactive_carto_claims
    def observed_publish(sweep, **kwargs):
        assert inside == [True], "watcher observation escaped the existing locked span"
        return publish(sweep, **kwargs)
    monkeypatch.setattr(server, "get_server_config", lambda: SimpleNamespace(
        governance=SimpleNamespace(mutex_wait_seconds=60.),
        admission=SimpleNamespace(cooldown_seconds=1., start_grace_seconds=1., spawn_grace_seconds=1., orphan_grace_seconds=1.)))
    monkeypatch.setattr(server, "_get_carto_jobs_base_dir", lambda: root)
    monkeypatch.setattr(server, "async_os_lock", existing_sweep_lock)
    monkeypatch.setattr(server, "sweep_region_governance_locked", lambda *args, **kwargs: gov.SweepResult(live_claims=[claim]))
    monkeypatch.setattr(server, "cleanup_carto_auxiliary_artifacts_locked", lambda *args, **kwargs: None)
    monkeypatch.setattr(gov, "publish_interactive_carto_claims", observed_publish)
    await server._sweep_carto_governance("existing-watcher-test")
    assert [row["claim_id"] for row in gov.read_interactive_carto_claims(root)] == [claim["claim_id"]]


@pytest.mark.asyncio
async def test_classifiable_claim_beside_debris_foreign_scope_and_warning(tmp_path, monkeypatch, caplog):
    from coherence_harness import ACCOUNT_B
    client = region_client(tmp_path)
    root = client._write_governor.paths.jobs_root
    paths = gov.governance_paths(root)
    paths.claims_dir.mkdir(parents=True)
    debris = paths.claims_dir / "debris.lock.json"
    debris_bytes = "test-only-corrupt-artifact-do-not-log-content"
    debris.write_text(debris_bytes, encoding="utf-8")
    foreign = {**_claim("foreign"), "account_scope_id": ACCOUNT_B}
    gov.write_claim(foreign, root)
    # These existing planes are deliberately not part of the interactive
    # observer; malformed records there must not broaden the graph test.
    paths.leases_dir.mkdir(parents=True, exist_ok=True)
    paths.tombstones_dir.mkdir(parents=True, exist_ok=True)
    (paths.leases_dir / "irrelevant.json").write_text("bad q3")
    (paths.tombstones_dir / "irrelevant.json").write_text("bad tombstone")
    read = gov._read_json
    opened = []
    def only_claim_files(path):
        opened.append(path)
        assert path.parent == paths.claims_dir, "interactive observer read Q3/tombstone/job state"
        return read(path)
    monkeypatch.setattr(gov, "_read_json", only_claim_files)
    monkeypatch.setattr(gov, "classify_owner_liveness", _fail)
    entered = []
    with caplog.at_level("WARNING", logger=gov.LOGGER.name):
        try:
            first = gov.read_interactive_carto_claims(root)
            entered.append(True)
        except (regions.MutationRegionError, locks.MutationSerializationConflictError) as exc:
            raise AssertionError("unclassifiable debris refused ordinary graph work") from exc
        assert entered == [True]
        assert gov.read_interactive_carto_claims(root) is first
        warnings = [r.message for r in caplog.records if "interactive region test" in r.message]
        assert len(warnings) == 1 and str(debris) in warnings[0], "missing debris warning"
        assert debris_bytes not in caplog.text
        assert debris.read_text() == debris_bytes
        valid = {**_claim("future-kind"), "job_type": "FUTURE_ADDITIVE_JOB", "extra_metadata": {"new": True}}
        # The production writer validates its current schema. An unknown
        # future kind is an external additive footprint projection here.
        (paths.claims_dir / "future.lock.json").write_text(json.dumps(valid), encoding="utf-8")
        gov.invalidate_interactive_carto_claims(root)
        observed = gov.read_interactive_carto_claims(root)
        usable_here = [row for row in observed if "_problem" not in row and row["account_scope_id"] == ACCOUNT_A]
        assert [row["claim_id"] for row in usable_here] == [valid["claim_id"]], "classifiable neighboring claim was ignored"
        assert debris.read_text() == debris_bytes and len(opened) == 5  #2 files then3 files, no duplicate hit scan
        warnings = [r.message for r in caplog.records if "interactive region test" in r.message]
        assert len(warnings) == 2  # one warning in EACH complete observation


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["refuse_debris", "drop_warning"])
async def test_debris_policy_neutralizations(tmp_path, monkeypatch, caplog, mutation):
    with monkeypatch.context() as patch:
        if mutation == "refuse_debris":
            read = gov.read_interactive_carto_claims
            def refuse(root=None):
                rows = read(root)
                if any("_problem" in c for c in rows):
                    raise regions.MutationRegionError("test-mutant refusal of debris")
                return rows
            patch.setattr(gov, "read_interactive_carto_claims", refuse)
            marker = "unclassifiable debris refused ordinary graph work"
        else:
            patch.setattr(gov, "_warn_interactive_claim_problems", lambda claims: None)
            marker = "missing debris warning"
        with pytest.raises(AssertionError, match=marker):
            await test_classifiable_claim_beside_debris_foreign_scope_and_warning(tmp_path / "missing", patch, caplog)
    caplog.clear()
    await test_classifiable_claim_beside_debris_foreign_scope_and_warning(tmp_path / "restored", monkeypatch, caplog)


@pytest.mark.parametrize("mutation", ["terminal_status_release", "finalizer_invalidation", "per_hit_sweep"])
def test_terminal_and_cost_observer_neutralizations(tmp_path, monkeypatch, mutation):
    with monkeypatch.context() as patch:
        if mutation == "terminal_status_release":
            read = gov.read_interactive_carto_claims
            def prematurely_release(root=None):
                observed = read(root)
                return () if (Path(root) / "n05-job.json").exists() else observed
            patch.setattr(gov, "read_interactive_carto_claims", prematurely_release)
            witness, marker = test_claim_terminal_status_is_not_release, "terminal job status released its live claim"
        elif mutation == "finalizer_invalidation":
            patch.setattr(gov, "invalidate_interactive_carto_claims", lambda jobs_root=None: None)
            witness, marker = test_claim_terminal_status_is_not_release, "released claim remained observed"
        else:
            read = gov.read_interactive_carto_claims
            def expensive(root=None):
                gov.sweep_region_governance_locked(root)
                return read(root)
            patch.setattr(gov, "read_interactive_carto_claims", expensive)
            witness, marker = test_claim_observer_idle_cost_and_invalidation, "claim observation performed a forbidden scan/read/mutex/liveness call"
        with pytest.raises(AssertionError, match=marker):
            witness(tmp_path / "missing", patch)
    witness(tmp_path / "restored", monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["exact_node", "child_set", "subtree"])
async def test_forward_continuation_coclaim_never_exempts_typed_holder(tmp_path, monkeypatch, kind):
    """A parent is a legitimate claim co-owner, never a region-owner bypass.

    Acquire the interactive hold FIRST, then represent the already-running
    parent's claim. This stages the forward consult without bypassing the
    interactive reverse check to manufacture a holder under an existing claim.
    """
    client = region_client(tmp_path)
    root = client._write_governor.paths.jobs_root
    paths = gov.governance_paths(root)
    identity = gov.current_process_identity()
    parent = {**_claim("parent-job"), "job_type": "CARTO_MARKDOWN_GENERATE",
              "launcher_pid": identity.pid, "pid": identity.pid,
              "pid_create_time": identity.create_time, "pid_start_ticks": identity.start_ticks,
              "pid_boot_id": identity.boot_id}
    args = {**_admission(root, "a", graph_cache()), "parent_job_id": "parent-job"}
    async with cache_operation_boundary(client, "typed-continuation"):
        async with locks.mutation_region_locks(client=client, operation_label="typed-continuation",
                region_factory=lambda s: (_region(kind, s.nodes_by_id),)):
            gov.write_claim(parent, root)
            # Prove the fixture is a VALID co-claim, not an unrelated owner
            # refused by the preceding persisted-claim gate.
            assert gov._validated_continuation_parent(
                parent_job_id="parent-job", child_job_type="CARTO_REFRESH",
                account_scope_id=ACCOUNT_A, footprint=args["footprint"],
                live_claims=[parent]) == parent
            try:
                gov.admit_carto_job_locked(**args)
            except gov.AdmissionRefusal as exc:
                assert exc.kind == "overlap_conflict"
                assert exc.details["conflict"]["owner_kind"] == "mutation_lock"
                assert exc.details["conflict"]["region"]["kind"] == kind
            else:
                raise AssertionError("continuation co-claim bypassed the typed holder")
            assert not args["job_file"].exists()
            assert [gov.read_claim(path)["claim_id"] for path in paths.claims_dir.glob("*.lock.json")] == [parent["claim_id"]]
    # A legitimate continuation still works once the interactive hold ends.
    admitted = gov.admit_carto_job_locked(**args)
    assert admitted["admitted"] and admitted["continuation_parent"] == parent


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["exact_node", "child_set", "subtree"])
async def test_forward_continuation_typed_consult_neutralization(tmp_path, monkeypatch, kind):
    with monkeypatch.context() as patch:
        patch.setattr(locks, "registry_held_regions", lambda: locks.RegistryMutationRegions((), None, True))
        with pytest.raises(AssertionError, match="continuation co-claim bypassed the typed holder"):
            await test_forward_continuation_coclaim_never_exempts_typed_holder(tmp_path / "missing", patch, kind)
    await test_forward_continuation_coclaim_never_exempts_typed_holder(tmp_path / "restored", monkeypatch, kind)


def _forward_no_holder_observations(root, *, authority=gov):
    """Complete decision/shape observations; only generated IDs/time are masked.

    The oracle was frozen by executing the actual 76d5fd59 governance module
    in scratch, not computed from this implementation at test runtime.
    The old CUT-1 controls also remain unchanged in their retained module.
    """
    from coherence_harness import make_coherence_root
    from workflowy_mcp.coherence.schema import read_manifest, manifest_with_updates, write_manifest
    def mask(value, branch_root):
        if isinstance(value, dict):
            generated = {"claim_id", "epoch_id", "basis_epoch_id", "current_epoch_id", "pid",
                         "launcher_pid", "pid_create_time", "pid_start_ticks", "pid_boot_id",
                         "launched_at", "spawn_started_at", "last_terminal_at"}
            return {key: "<generated>" if key in generated and item is not None else mask(item, branch_root)
                    for key, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [mask(item, branch_root) for item in value]
        return value.replace(str(branch_root), "<root>") if isinstance(value, str) else value
    observed = {}
    for branch in ("success", "dedupe", "active", "cooldown", "unclassifiable", "stale", "epoch"):
        branch_root = root / branch
        paths = make_coherence_root(branch_root)
        jobs = branch_root / "cartographer_jobs"
        args = {**_admission(jobs, "a", graph_cache()), "now_epoch": 1700000000.}
        if branch in {"dedupe", "active", "cooldown"}:
            identity = authority.current_process_identity()
            claim = {**_claim("existing"), "launcher_pid": identity.pid, "pid": identity.pid,
                     "pid_create_time": identity.create_time, "pid_start_ticks": identity.start_ticks,
                     "pid_boot_id": identity.boot_id}
            if branch == "dedupe":
                claim["dedupe_key"] = args["dedupe_key"]
            authority.write_claim(claim, jobs)
            if branch == "cooldown":
                authority.finalize_claim(claim["claim_id"], jobs, now_epoch=1700000000.)
        elif branch == "unclassifiable":
            claim_paths = authority.governance_paths(jobs)
            claim_paths.claims_dir.mkdir(parents=True)
            (claim_paths.claims_dir / "broken.lock.json").write_text("{not json", encoding="utf-8")
        elif branch in {"stale", "epoch"}:
            manifest = read_manifest(paths)
            changed = manifest_with_updates(manifest, journal_head_seq=1) if branch == "stale" else manifest_with_updates(
                manifest, epoch_number=1, epoch_id="2" * 32, previous_epoch_id=manifest.epoch_id)
            write_manifest(paths, changed, expected_epoch_id=manifest.epoch_id, expected_head_seq=0)
            args.update(footprint_basis_sequence=0, footprint_basis_epoch_id=manifest.epoch_id)
        try:
            value = authority.admit_carto_job_locked(**args)
        except authority.AdmissionRefusal as exc:
            value = exc.to_result()
        observed[branch] = mask(value, branch_root)
    return observed


# Frozen from git-show 76d5fd59:carto_job_governance.py, 2026-10-18.
# Small shared literal shapes compress the snapshot without deleting ANY
# decision fields. UUIDs are fixture literals, never read from the live view.
_BASE_FOOTPRINT = {"kind": "file", "path": None,
    "root_uuid": "4f908749-15f9-5602-ba99-d6b39f4a7c56",
    "ancestor_chain": ["4f908749-15f9-5602-ba99-d6b39f4a7c56", "57b938c4-0cb7-51fc-93ca-fcf8503c6382"]}
_BASE_CLAIM = {**_BASE_FOOTPRINT, "claim_id": "<generated>", "job_id": "candidate", "job_type": "CARTO_REFRESH",
    "dedupe_key": "c" * 64, "account_scope_id": "a" * 32, "launcher": "agent", "parent_job_id": None,
    "launched_at": "<generated>", "launcher_pid": "<generated>", "pid": "<generated>",
    "pid_create_time": "<generated>", "pid_start_ticks": "<generated>", "pid_boot_id": "<generated>",
    "handoff_state": "spawning", "spawn_started_at": "<generated>", "execution_owner": "launcher"}
_BASE_STALE = {"success": False, "error_kind": "head_basis_stale", "retry_after": 0.,
    "error": "The manifest journal head advanced past the CARTO footprint's basis view; adopt the head and re-derive the footprint before retrying (S05 A1c head-currency).",
    "conflict": {"current_epoch_id": "<generated>", "current_head": 1, "basis_epoch_id": "<generated>", "basis_sequence": 0}}
_NO_HOLDER_BASE = {
    "success": {"success": True, "admitted": True, "deduplicated": False, "claim": _BASE_CLAIM,
        "claim_path": "<root>/cartographer_jobs/.refresh_locks/89b2821dcac040b8f14dcc59e40e55a642428c7cf42cd5b21a499f88272edf0b.candidate.lock.json",
        "job_file": "<root>/cartographer_jobs/candidate.json", "continuation_parent": None,
        "job_payload": {"id": "candidate", "type": "CARTO_REFRESH", "claim_id": "<generated>", "dedupe_key": "c" * 64,
            "account_scope_id": "a" * 32, "footprint": _BASE_FOOTPRINT, "launcher": "agent", "parent_job_id": None,
            "status": "spawning", "handoff_state": "spawning", "spawn_started_at": "<generated>", "execution_owner": "launcher",
            "pid": "<generated>", "pid_create_time": "<generated>", "pid_start_ticks": "<generated>", "pid_boot_id": "<generated>"}},
    "dedupe": {"success": True, "job_id": "existing", "pid": "<generated>", "detached": True, "deduplicated": True,
        "root_uuid": "4f908749-15f9-5602-ba99-d6b39f4a7c56", "job_file": None, "log_file": None, "freshness_disposition": None,
        "note": "Existing active governed job reused; no second preparation ran."},
    # N07 CF12 / [ap:BKP1Q5]: only this prescribed additive reply changed.
    "active": {"success": False, "error_kind": "overlap_conflict", "retry_after": 60.0,
        "error": "Active owner 'existing' overlaps '4f908749-15f9-5602-ba99-d6b39f4a7c56'. Retry after about 60s; check system.job.status because the job may still be running.",
        "conflict": {**_BASE_CLAIM, "job_id": "existing", "dedupe_key": "b" * 64, "handoff_state": "running", "spawn_started_at": None}},
    "cooldown": {"success": False, "error_kind": "cooldown_active", "retry_after": 60.,
        "error": "The target overlaps a recently-terminal CARTO region; retry after cooldown. For several node beacon edits, use F12+2 Bulk Apply.",
        "conflict": {**_BASE_FOOTPRINT, "account_scope_id": "a" * 32, "dedupe_key": "b" * 64,
                     "last_terminal_at": "<generated>", "job_id": "existing"}},
    "unclassifiable": {"success": False, "error_kind": "governance_state_unclassifiable",
        "error": "Governance state is unclassifiable at '<root>/cartographer_jobs/.refresh_locks/broken.lock.json'; inspect or remove it manually.",
        "path": "<root>/cartographer_jobs/.refresh_locks/broken.lock.json"},
    "stale": _BASE_STALE,
    "epoch": {**_BASE_STALE, "conflict": {**_BASE_STALE["conflict"], "current_head": 0}},
}


def test_forward_consult_no_holder_compatibility(tmp_path):
    assert not locks.registry_held_keys()
    assert _forward_no_holder_observations(tmp_path) == _NO_HOLDER_BASE


def test_forward_no_holder_decision_field_snapshot_sensitivity(tmp_path, monkeypatch):
    """A compatibility control deliberately passes BASE; stray decisions don't."""
    actual = gov.admit_carto_job_locked
    with monkeypatch.context() as patch:
        def changed(**kwargs):
            result = actual(**kwargs)
            return {**result, "deduplicated": True} if result.get("admitted") else result
        patch.setattr(gov, "admit_carto_job_locked", changed)
        with pytest.raises(AssertionError):
            test_forward_consult_no_holder_compatibility(tmp_path / "changed")
    test_forward_consult_no_holder_compatibility(tmp_path / "restored")
