"""Durable presentation records for the existing in-process generic jobs.

These are answers to polls, not a queue or restart execution authority. Only
the live asyncio task can run or cancel work; a foreign nonterminal record is
projected lazily as an unknown outcome, without rewriting or resuming it.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .invocations import joined_durable_write, storage_identity

_JOB_ID = re.compile(r"[a-zA-Z0-9_.-]+-[0-9a-f]{32}\Z")
_TERMINAL = frozenset({"completed", "completed_with_warnings", "failed", "cancelled"})


def new_generic_job_id(kind: str) -> str:
    return f"{kind}-{uuid4().hex}"


def generic_job_store(jobs_root: str | Path | None = None) -> GenericJobStore:
    root, account, instance = storage_identity()
    return GenericJobStore(Path(jobs_root) if jobs_root is not None else root, account, instance)


async def lookup_generic_job(jobs_root: str | Path, job_id: str) -> dict[str, Any] | None:
    # Old/Cartographer identifiers need no new config or directory acquisition.
    if not _JOB_ID.fullmatch(job_id):
        return None
    return await generic_job_store(jobs_root).lookup(job_id)


# @beacon[
#   id=generic-jobs@store,
#   role=GenericJobStore: persisted generic job presentation,
#   slice_labels=nexus--mcp-api,ra-carto-jobs,ra-logging,
#   kind=ast,
#   comment=Persists UUID job identities status and full results off-loop without payloads tasks or locks; exact-id polls lazily project another instance's unfinished job as daemon_restarted and never resume it.,
# ]
class GenericJobStore:
    def __init__(self, jobs_root: Path, account_scope: str, instance_id: str):
        self.directory = Path(jobs_root) / ".generic-jobs"
        self.account_scope, self.instance_id = account_scope, instance_id

    def path(self, job_id: str) -> Path:
        return self.directory / f"{job_id}.json"

    async def write(self, job: dict[str, Any]) -> None:
        record = {key: value for key, value in job.items() if key != "payload" and not key.startswith("_")}
        record.update(protocol=1, account_scope=self.account_scope, instance_id=self.instance_id,
                      updated_at=datetime.now(timezone.utc).isoformat())
        await joined_durable_write(self.path(job["job_id"]), record)

    async def lookup(self, job_id: str) -> dict[str, Any] | None:
        if not _JOB_ID.fullmatch(job_id):
            return None
        def read():
            try:
                record = json.loads(self.path(job_id).read_text(encoding="utf-8"))
            except FileNotFoundError:
                return None
            if (record.get("protocol") != 1 or record.get("job_id") != job_id
                    or record.get("account_scope") != self.account_scope):
                return None
            if record.get("status") not in _TERMINAL and record.get("instance_id") != self.instance_id:
                record = {**record, "status": "failed", "error_kind": "daemon_restarted",
                          "error": "The daemon instance that ran this job ended without a terminal record.",
                          "outcome": "unknown", "recovery": "reconcile"}
            return record
        return await asyncio.to_thread(read)
