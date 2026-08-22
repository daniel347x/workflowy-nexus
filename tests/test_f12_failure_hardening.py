"""Regression locks for F12 fail-fast, cancellation, and duplicate admission."""

import asyncio

import httpx
import pytest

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


def test_retry_sleep_observes_detached_worker_cancellation_immediately():
    async def run():
        client = WorkFlowyClientCore(APIConfiguration(api_key="test-dummy-key"))
        client.set_operation_cancel_callback(lambda: True)

        with pytest.raises(OperationCancelledError):
            await client._sleep_with_operation_cancel(512.0, "CARTO refresh retry")

    asyncio.run(run())


def test_start_carto_refresh_reuses_exact_active_job(monkeypatch, tmp_path):
    async def run():
        existing_file = tmp_path / "active.json"
        existing_log = tmp_path / "active.log"

        monkeypatch.setattr(server, "_get_carto_jobs_base_dir", lambda: str(tmp_path))
        monkeypatch.setattr(server, "_gc_carto_jobs", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(
            server,
            "_scan_carto_job_files",
            lambda *_args, **_kwargs: [
                {
                    "job_id": "carto-refresh-folder-existing",
                    "kind": "CARTO_REFRESH",
                    "status": "running",
                    "mode": "folder",
                    "root_uuid": "root-1",
                    "pid": 1234,
                    "carto_job_file": str(existing_file),
                    "log_file": str(existing_log),
                }
            ],
        )
        monkeypatch.setattr(server, "log_event", lambda *_args, **_kwargs: None)

        result = await server._start_carto_refresh_job("root-1", "folder")

        assert result["success"] is True
        assert result["deduplicated"] is True
        assert result["job_id"] == "carto-refresh-folder-existing"
        assert result["pid"] == 1234
        assert list(tmp_path.iterdir()) == []

    asyncio.run(run())
