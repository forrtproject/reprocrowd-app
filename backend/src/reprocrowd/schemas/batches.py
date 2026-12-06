"""Claim batches: claims to run one after another or N at a time, as a stored record (jobs/claim-batches/<id>.json)."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from .claims import ClaimRunStatus
from .common import Model

BatchMode = Literal["serial", "parallel"]
BatchStatus = Literal["running", "paused", "stopping", "stopped", "done"]
BatchClaimState = Literal["waiting", "running", "done", "removed"]
PauseReason = Literal["user", "usage_limit", "restart", "prepare_failed"]


class BatchClaim(Model):
    claim: str = Field(description='claim id, "C1"')
    state: BatchClaimState = Field(description="waiting to start, running, done (see outcome), or removed from the batch before it started")
    run: str | None = Field(default=None, description="the claim run of its current or last attempt")
    runs: list[str] = Field(default_factory=list, description="every claim run started for it (a retry adds one)")
    outcome: ClaimRunStatus | None = Field(default=None, description="how the last claim run ended")


class ClaimBatch(Model):
    """Claims to run, one after another (serial) or `concurrency` at a time in git worktrees (parallel). Managed by the
    backend: while it is running, the package's files are locked against edits (409 batch_running)."""

    id: str = Field(description='"bt-YYYYmmdd-HHMMSS-xxxx"')
    mode: BatchMode
    concurrency: int = Field(ge=1, le=8, description="claims at a time in parallel mode")
    settings: dict[str, Any] = Field(description="the claim runs' settings: template, profile, allow_exec, instructions, skip_agent")
    claims: list[BatchClaim]
    status: BatchStatus = Field(description="running; paused (nothing new starts; see pause_reason); stopping (running claims are being "
                                            "stopped); stopped; done (every claim ended)")
    pause_reason: PauseReason | None = None
    resume_at: datetime | None = Field(default=None, description="when a batch paused by a usage limit resumes by itself")
    prepare_claim: str | None = Field(default=None, description="the claim whose run is preparing the shared inputs first")
    report_error: str | None = Field(default=None, description="why the final report could not be written")
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None = None
