"""Regression locks for F12 fail-fast, cancellation, and duplicate admission."""

import asyncio
import os

import httpx
import psutil
import pytest

from workflowy_mcp import carto_job_governance as gov
from workflowy_mcp import server
from workflowy_mcp.client import api_client_core
from workflowy_mcp.client.api_client_core import WorkFlowyClientCore
from workflowy_mcp.models import (
    APIConfiguration,
    APIResponseError,
    NodeCreateRequest,
    OperationCancelledError,
)


def test_handle_response_classifies_plain_403_as_non_retryable_api_error():
    async def run():
        client = WorkFlowyClientCore(APIConfiguration(api_key="test-dummy-key"))
        request = httpx.Request("POST", "https://workflowy.com/api/v1/nodes/")
        response = httpx.Response(403, text="forbidden by policy", request=request)

        with pytest.raises(APIResponseError) as exc_info:
            await client._handle_response(response)

        err = exc_info.value
        assert err.status_code == 403
        assert "forbidden by policy" in str(err)
        assert err.details["status_code"] == 403
        assert err.details["response_body"] == "forbidden by policy"

    asyncio.run(run())


def test_create_node_does_not_backoff_retry_permanent_403(monkeypatch):
    async def run():
        calls = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(403, text="permanent denial", request=request)

        monkeypatch.setattr(api_client_core, "API_RATE_LIMIT_DELAY", 0.0)
        client = WorkFlowyClientCore(APIConfiguration(api_key="test-dummy-key"))

        class PassGovernor:
            async def acquire_write_slot(self, *_args, **_kwargs):
                return type("Ticket", (), {"is_probe": False, "probe_claim_id": None})()

            async def recheck_before_send(self, *_args, **_kwargs):
                return None

        client._write_governor = PassGovernor()
        client._client = httpx.AsyncClient(
            base_url=client.base_url,
            transport=httpx.MockTransport(handler),
        )

        try:
            with pytest.raises(APIResponseError):
                await client.create_node(
                    NodeCreateRequest(name="x", parent_id="parent", position="bottom"),
                    _internal_call=True,
                    max_retries=10,
                    fetch_created_node=False,
                )
        finally:
            await client.close()

        assert calls == 1

    asyncio.run(run())


def test_retry_sleep_observes_task_local_user_cancellation_immediately():
    async def run():
        client = WorkFlowyClientCore(APIConfiguration(api_key="test-dummy-key"))
        with api_client_core.operation_cancel_scope(lambda: True):
            with pytest.raises(OperationCancelledError):
                await client._sleep_with_operation_cancel(512.0, "CARTO refresh retry")

    asyncio.run(run())


def test_start_carto_refresh_reuses_exact_active_claim_before_freshness(tmp_path):
    jobs = tmp_path / "jobs"
    account = "a" * 32
    dedupe = gov.derive_dedupe_key(
        account_scope_id=account,
        job_type="CARTO_REFRESH",
        mode="folder",
        root_uuid="root-1",
    )
    footprint = gov.compute_footprint(
        tmp_path / "repo",
        "root-1",
        {"root-1": {"id": "root-1"}},
        kind="folder",
    )
    process = psutil.Process(os.getpid())
    claim = gov.build_claim(
        job_id="carto-refresh-folder-existing",
        job_type="CARTO_REFRESH",
        dedupe_key=dedupe,
        account_scope_id=account,
        footprint=footprint,
        launcher="system",
        parent_job_id=None,
        launcher_pid=os.getpid(),
        pid=os.getpid(),
        pid_create_time=process.create_time(),
        handoff_state="running",
        spawn_started_at=None,
        execution_owner="detached_worker",
    )
    gov.write_claim(claim, jobs)
    job_file = jobs / "active.json"
    gov.atomic_write_json(
        job_file,
        {
            "id": claim["job_id"],
            "type": "CARTO_REFRESH",
            "status": "running",
            "pid": os.getpid(),
            "logs_path": str(jobs / "active.log"),
        },
    )

    result = asyncio.run(gov.negative_exact_intent_gate(dedupe_key=dedupe, jobs_root=jobs))
    assert result["success"] is True
    assert result["deduplicated"] is True
    assert result["job_id"] == claim["job_id"]
    assert "no second preparation ran" in result["note"]
