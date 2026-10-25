"""N04 G1 Layer-C faces: real held grants, governed fake HTTP, source copies."""
import asyncio
import ast
import inspect
import os
import textwrap

import httpx
import pytest

from test_n03_transition_create import Account, OTHER, PARENT, PREDECESSOR, setup_client, transaction
from workflowy_mcp.client.create_transport import PlacementIntent
from workflowy_mcp.coherence import transition_create as tc
from workflowy_mcp.models import NodeCreateRequest, RateLimitError
from n07_job_harness import real_job_environment, scrubbed_runtime, launch_real_job


def _damage(monkeypatch, name, old, new):
    source = textwrap.dedent(inspect.getsource(getattr(tc.TransitionCreateTransaction, name)))
    assert old in source
    namespace = dict(vars(tc))
    exec(compile(source.replace(old, new), "<n04-source-copy>", "exec"), namespace)
    monkeypatch.setattr(tc.TransitionCreateTransaction, name, namespace[name])


def _drop_forwarded_grant(module, function, callee, expected=1):
    """Source-copy one real forwarding edge; optional receiver defaults avoid setup errors."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and getattr(node.func, "attr", getattr(node.func, "id", None)) == callee
             and any(keyword.arg == "held_grant" for keyword in node.keywords)]
    if len(calls) != expected:
        raise RuntimeError(f"forwarding mutant seam moved: {function.__name__} / {callee}: {len(calls)} != {expected}")
    for call in calls:
        call.keywords = [keyword for keyword in call.keywords if keyword.arg != "held_grant"]
    namespace = dict(vars(module))
    exec(compile(tree, "<n04-drop-forwarded-grant>", "exec"), namespace)
    return namespace[function.__name__]


@pytest.mark.parametrize("transport", ["llm", "v1"])
@pytest.mark.parametrize("damage", [False, True])
def test_t10_decoding_error_verifies_committed_identity(tmp_path, monkeypatch, transport, damage):
    if damage or os.getenv("N04_MUTANT") == "omit_decoding_verification":
        _damage(monkeypatch, "create", "httpx.DecodingError, ", "")
    async def run():
        account = Account()
        client, _, _, _ = setup_client(tmp_path, account, forced=transport == "v1")
        async def server(request):
            response = await account(request)
            if request.method == "POST":
                raise httpx.DecodingError("reply decoder failed after commit")
            return response
        await client._client.aclose()
        client._client = httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(server))
        async with client._client, transaction(client) as tx:
            return await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"), PlacementIntent.after(PREDECESSOR)), account
    if damage:
        with pytest.raises(httpx.DecodingError):
            asyncio.run(run())
    else:
        result, account = asyncio.run(run())
        assert result.created_ids == tuple(account.ids)
        assert len(result.created_ids) == 1
        assert account.list_count == 1


@pytest.mark.parametrize("damage", [False, True])
def test_t10_unrelated_adopted_dirt_does_not_add_prelisting(tmp_path, monkeypatch, damage):
    if damage or os.getenv("N04_MUTANT") == "restore_unrelated_dirt_veto":
        _damage(monkeypatch, "_baseline", 'if (not getattr(status, "external_dirty", False)',
                'if (not snapshot.dirty_ids and not getattr(status, "external_dirty", False)')
    async def run():
        account = Account()
        client, _, _, _ = setup_client(tmp_path, account)
        client._mark_nodes_export_dirty([OTHER])
        async with client._client, transaction(client) as tx:
            result = await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"), PlacementIntent.after(PREDECESSOR))
            assert len(tx.verified_prefix) == 1
            return result, account.list_count
    _, listings = asyncio.run(run())
    assert listings == (2 if damage else 1)


def test_t03_preselected_probe_is_not_selected_again_and_is_released(tmp_path, monkeypatch):
    async def run():
        account = Account()
        client, _, _, _ = setup_client(tmp_path, account)
        controller = client._insert_capability
        selection = controller.select_for_insert()
        def forbidden():
            raise AssertionError("a supplied one-use selection must not select again")
        monkeypatch.setattr(controller, "select_for_insert", forbidden)
        async with client._client, transaction(client) as tx:
            result = await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"),
                                     PlacementIntent.after(PREDECESSOR), selection=selection)
            assert result.transport == "llm"
            assert controller.snapshot().state.value == "AVAILABLE"
    asyncio.run(run())


def test_a1_only_endpoint_response_tags_rate_error(tmp_path):
    async def run():
        account = Account("rate")
        client, _, _, _ = setup_client(tmp_path, account)
        async with client._client, transaction(client) as tx:
            with pytest.raises(RateLimitError) as caught:
                await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"), PlacementIntent.after(PREDECESSOR))
            assert caught.value.llm_endpoint_429 is True
            assert caught.value.llm_dispatch_started is True
            assert caught.value.retry_after == 3
            assert not getattr(RateLimitError(3), "llm_endpoint_429", False)
            assert account.llm_count == 1 and account.list_count == 0
    asyncio.run(run())


def test_t03_preselected_probe_is_neutral_on_preflight_rate(tmp_path, monkeypatch):
    async def run():
        account = Account()
        client, _, _, _ = setup_client(tmp_path, account)
        controller = client._insert_capability
        selected = controller.select_for_insert()
        original = RateLimitError(3)
        async def refused(self):
            raise original
        monkeypatch.setattr(tc.TransitionCreateTransaction, "_preflight", refused)
        async with client._client, transaction(client) as tx:
            with pytest.raises(RateLimitError) as caught:
                await tx.create(NodeCreateRequest(parent_id=PARENT, name="ours"),
                    PlacementIntent.after(PREDECESSOR), selection=selected)
            assert caught.value is original
            assert not getattr(original, "llm_endpoint_429", False)
            assert controller.snapshot().state.value == "UNKNOWN"
            assert account.llm_count == account.v1_count == account.list_count == 0
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["file", "folder", "markdown", "bulk", "persistent_new", "temp_override", "ast"])
async def test_t03_real_job_forwards_the_very_yielded_grant(real_job_environment, monkeypatch, family, mutation=None):
    """Actual job core/family dispatch, with pass-through ownership spies only."""
    from contextlib import asynccontextmanager
    from workflowy_mcp import server, markdown_generate_pipeline as pipeline
    from workflowy_mcp.client import api_client_nexus as nexus
    from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus
    from workflowy_mcp.coherence.operation_cache import current_operation_cache
    from workflowy_mcp.mutation_locks import MUTATION_LOCK_STATE
    env = real_job_environment
    yielded, seen = [], []
    implementations = {}
    original_runner = server._run_carto_job
    original_scope = server.mutation_region_locks

    @asynccontextmanager
    async def scope(*args, **kwargs):
        async with original_scope(*args, **kwargs) as held:
            yielded.append(held)
            yield held
    monkeypatch.setattr(server, "mutation_region_locks", scope)

    def spy(owner, name):
        implementations[owner, name] = getattr(owner, name)
        async def forwarded(*args, **kwargs):
            held = kwargs.get("held_grant")
            assert yielded and held is yielded[-1], (name, "dropped or replaced grant")
            assert held.is_active and held._state is MUTATION_LOCK_STATE.get()
            assert held.snapshot.operation_id == current_operation_cache().operation_id
            seen.append(name)
            return await implementations[owner, name](*args, **kwargs)
        monkeypatch.setattr(owner, name, forwarded)

    spy(server, "_execute_carto_job")
    spy(server, "_run_carto_bulk_visible_apply_job")
    spy(WorkFlowyClientNexus, "refresh_file_node_beacons")
    spy(WorkFlowyClientNexus, "refresh_folder_cartographer_sync")
    spy(pipeline, "run_markdown_generate_pipeline")
    spy(pipeline, "_run_phase8_refresh_inline")
    mutation = mutation or os.getenv("N04_FORWARD_MUTANT")
    if mutation in {"runner", "drop_runner_grant"}:
        monkeypatch.setattr(server, "_run_carto_job",
            _drop_forwarded_grant(server, original_runner, "_execute_carto_job", expected=2))
    elif mutation:
        sites = {
            "execute-file": (server, server, "_execute_carto_job", "refresh_file_node_beacons"),
            "execute-folder": (server, server, "_execute_carto_job", "refresh_folder_cartographer_sync"),
            "execute-markdown": (server, server, "_execute_carto_job", "run_markdown_generate_pipeline"),
            "execute-bulk": (server, server, "_execute_carto_job", "_run_carto_bulk_visible_apply_job"),
            "folder-file": (nexus, WorkFlowyClientNexus, "refresh_folder_cartographer_sync", "refresh_file_node_beacons"),
            "pipeline-inline": (pipeline, pipeline, "run_markdown_generate_pipeline", "_run_phase8_refresh_inline"),
            "inline-file": (pipeline, pipeline, "_run_phase8_refresh_inline", "refresh_file_node_beacons"),
            "bulk-file": (server, server, "_run_carto_bulk_visible_apply_job", "refresh_file_node_beacons"),
        }
        module, owner, name, callee = sites[mutation]
        implementations[owner, name] = _drop_forwarded_grant(module, implementations[owner, name], callee)
    acknowledgement = await launch_real_job(env, family)
    assert acknowledgement["success"], acknowledgement
    job_id = acknowledgement["job_id"]
    await asyncio.wait_for(env.tasks[job_id], 20)
    terminal = env.controls[job_id].terminal_result
    assert terminal["status"] in {"completed", "completed_with_warnings"}, terminal
    assert len(yielded) == 1
    assert "_execute_carto_job" in seen and "refresh_file_node_beacons" in seen
    if family == "folder":
        assert "refresh_folder_cartographer_sync" in seen
    elif family == "markdown":
        assert {"run_markdown_generate_pipeline", "_run_phase8_refresh_inline"} <= set(seen)
    elif family == "bulk":
        assert "_run_carto_bulk_visible_apply_job" in seen


@pytest.mark.asyncio
@pytest.mark.parametrize("family,mutation", [
    ("file", "runner"), ("file", "execute-file"), ("folder", "execute-folder"),
    ("markdown", "execute-markdown"), ("bulk", "execute-bulk"),
    ("folder", "folder-file"), ("markdown", "pipeline-inline"),
    ("markdown", "inline-file"), ("bulk", "bulk-file"),
])
async def test_t03_each_real_forwarding_edge_has_a_meaningful_source_copy_red(
        real_job_environment, monkeypatch, family, mutation):
    # The normal family cases above prove the same fixture succeeds. The only
    # changed production statement is the missing keyword; receivers still run
    # and assert the missing grant, rather than failing with a signature error.
    with pytest.raises(AssertionError):
        await test_t03_real_job_forwards_the_very_yielded_grant(
            real_job_environment, monkeypatch, family, mutation=mutation)


def test_t03_file_directory_reroute_forwards_the_same_grant(tmp_path, monkeypatch, mutation=False):
    from test_n04_reconcile_insert_after import (
        FILE, FakeAccount, small_interior, _build_client, _install_outer_preparation, _source,
    )
    from workflowy_mcp.client import api_client_nexus as acn
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
    from workflowy_mcp.mutation_locks import mutation_region_locks
    from workflowy_mcp.mutation_lease_governance import build_region_subtree
    if mutation:
        monkeypatch.setattr(acn.WorkFlowyClientNexus, "refresh_file_node_beacons",
            _drop_forwarded_grant(acn, acn.WorkFlowyClientNexus.refresh_file_node_beacons,
                                  "refresh_folder_cartographer_sync"))
    async def run():
        account, geometry = FakeAccount(), small_interior()
        account.seed(FILE, geometry.rows)
        client, _, _, _, _, _ = _build_client(tmp_path, account)
        _install_outer_preparation(monkeypatch, tmp_path, _source(geometry.source_nodes), [])
        monkeypatch.setattr(acn, "_prepare_carto_file_facts", lambda *args: {
            "source_path": str(tmp_path), "repo_root_abs": None, "is_directory": True})
        async with client._client, cache_operation_boundary(client, "n04-reroute"):
            async with mutation_region_locks(client=client, operation_label="n04-reroute",
                    region_factory=lambda snapshot: (build_region_subtree(FILE, cache_by_id=snapshot.nodes_by_id),)) as held:
                async def folder(**kwargs):
                    assert kwargs.get("held_grant") is held and held.is_active
                    return {"success": True}
                monkeypatch.setattr(client, "refresh_folder_cartographer_sync", folder)
                result, failure = None, None
                try:
                    result = await client.refresh_file_node_beacons(FILE, held_grant=held)
                except Exception as error:
                    failure = error
                assert failure is None, failure
                assert result["success"] is True
                assert result["routed_from"] == "refresh_file_node_beacons"
        assert account.counts["llm_ops"] == account.counts["v1_create"] == 0
    asyncio.run(run())


def test_t03_directory_reroute_keyword_has_its_own_source_copy_red(tmp_path, monkeypatch):
    with pytest.raises(AssertionError):
        test_t03_file_directory_reroute_forwards_the_same_grant(tmp_path, monkeypatch, mutation=True)


@pytest.mark.asyncio
async def test_t03_empty_bulk_none_grant_has_no_graph_or_cpu_work(monkeypatch):
    from types import SimpleNamespace
    from workflowy_mcp import server
    monkeypatch.setattr(server, "get_client", lambda: object())
    async def forbidden(*args, **kwargs):
        raise AssertionError("empty bulk performed graph or data work")
    monkeypatch.setattr(server, "_run_carto_bulk_visible_apply_job", forbidden)
    monkeypatch.setattr(server, "run_carto_cpu", forbidden)
    control = SimpleNamespace()
    result = await server._execute_carto_job(
        SimpleNamespace(job_type="CARTO_BULK_APPLY", bulk_groups=()), control, held_grant=None)
    assert result == {"success": True, "message": "No eligible visible AST/beacon nodes found."}


def test_t04_order_adoption_detaches_immutable_snapshot_rows(monkeypatch):
    from types import MappingProxyType
    from workflowy_mcp.client import carto_reconcile_cpu as cpu
    from test_n03_transition_create import TAIL
    from test_n03_create_transport import CREATED
    def witness():
        published = MappingProxyType({"id": PREDECESSOR, "priority": 100, "name": "left"})
        target = {PREDECESSOR: published, TAIL: {"id": TAIL, "priority": 200},
                  CREATED: {"id": CREATED, "priority": 300}}
        children = {PARENT: [PREDECESSOR, TAIL, CREATED]}
        result = cpu.ReconcileCreateResult((CREATED,), ("after",), (PREDECESSOR, CREATED, TAIL))
        failure = None
        try:
            cpu._adopt_create_order(target, children, PARENT, result)
        except TypeError as error:
            failure = error
        assert failure is None, "order adoption attempted to mutate the published row"
        assert published["priority"] == 100
        assert target[PREDECESSOR] is not published
        assert children[PARENT] == [PREDECESSOR, CREATED, TAIL]
    source = textwrap.dedent(inspect.getsource(cpu._adopt_create_order))
    old = 'target[identifier] = {**dict(target[identifier]), "priority": rank}'
    assert source.count(old) == 1
    namespace = dict(vars(cpu))
    exec(compile(source.replace(old, 'target[identifier]["priority"] = rank'),
                 "<n04-mutant-mutate-cache-alias>", "exec"), namespace)
    with monkeypatch.context() as damaged:
        damaged.setattr(cpu, "_adopt_create_order", namespace["_adopt_create_order"])
        with pytest.raises(AssertionError, match="mutate the published row"):
            witness()
    witness()


def test_t09_cancelled_commit_accounts_prefix_under_hold_and_outside_write_proceeds(tmp_path, monkeypatch):
    from test_n04_reconcile_insert_after import (
        FILE, OTHER as OUTSIDE, LLM_PATH, FakeAccount, small_interior, _build_client,
        _install_outer_preparation, _source, _invoke,
    )
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary, create_isolated_context_task
    from workflowy_mcp.mutation_locks import mutation_region_locks
    from workflowy_mcp.mutation_lease_governance import build_region_subtree, build_region_child_set
    if os.getenv("N04_MUTANT") == "drop_verified_prefix":
        _damage(monkeypatch, "_verify", "self.verified_prefix += tuple(", "discarded_prefix = tuple(")
    async def run():
        geometry, account = small_interior(), FakeAccount()
        account.seed(FILE, geometry.rows)
        client, governor, _, _, _, _ = _build_client(tmp_path, account)
        _install_outer_preparation(monkeypatch, tmp_path, _source(geometry.source_nodes), [])
        entered, release = asyncio.Event(), asyncio.Event()
        active_on_post_listing, conclusions, tickets = [], [], []
        held = None
        async def server(request):
            response = await account(request)
            if request.url.path.endswith(LLM_PATH):
                entered.set()
                await release.wait()
            elif request.method == "GET" and request.url.params.get("parent_id") == FILE:
                active_on_post_listing.append(held.is_active)
            return response
        await client._client.aclose()
        client._client = httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(server))
        acquire = governor.acquire_write_slot
        async def counted(*args, **kwargs):
            ticket = await acquire(*args, **kwargs)
            tickets.append(ticket)
            return ticket
        monkeypatch.setattr(governor, "acquire_write_slot", counted)
        conclude = tc.TransitionCreateTransaction.conclude
        async def concluded(self, *, relist=False):
            conclusions.append((self.held_region is held, held.is_active, relist))
            return await conclude(self, relist=relist)
        monkeypatch.setattr(tc.TransitionCreateTransaction, "conclude", concluded)
        async def outside():
            async with cache_operation_boundary(client, "n04-outside"):
                async with mutation_region_locks(client=client, operation_label="n04-outside",
                        region_factory=lambda snapshot: (build_region_child_set(OUTSIDE, cache_by_id=snapshot.nodes_by_id),)):
                    return await client.create_node(NodeCreateRequest(parent_id=OUTSIDE, name="outside", position="bottom"),
                                                    _internal_call=True, fetch_created_node=False)
        async with client._client, cache_operation_boundary(client, "n04-cancel"):
            async with mutation_region_locks(client=client, operation_label="n04-cancel",
                    region_factory=lambda snapshot: (build_region_subtree(FILE, cache_by_id=snapshot.nodes_by_id),)) as grant:
                held = grant
                primary = asyncio.create_task(_invoke(client, held))
                await asyncio.wait_for(entered.wait(), 5)
                peer = create_isolated_context_task(outside())
                peer_node = await asyncio.wait_for(peer, 5)
                # The unrelated writer completed while the primary HTTP await
                # was still blocked, through the very same sender/governor.
                assert not primary.done()
                primary.cancel()
                result, error = await asyncio.wait_for(primary, 5)
                assert result is None and isinstance(error, asyncio.CancelledError)
                assert active_on_post_listing == [True]
                assert conclusions == [(True, True, False)]
                inserted = account.rows[FILE][1]["id"]
                assert geometry.source_nodes[geometry.new_indices[0]].get("id") == inserted
                assert error.reconcile_create_result.created_ids == (inserted,)
                current = client._cache_view_publisher.capture().nodes_by_id
                assert inserted in current and peer_node.id in current
                assert FILE in client._capture_view_and_dirty()[1]
                assert account.counts["llm_ops"] == 1
                assert account.counts["v1_create"] == 1  # peer only, never a replacement
                assert account.counts["move_top"] == account.counts["move_bottom"] == 0
                assert len(tickets) == 2
    asyncio.run(run())
