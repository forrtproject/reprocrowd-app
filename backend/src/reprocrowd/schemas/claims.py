"""Per-claim results and statuses (GET …/claims:status) and the claims trace (GET …/claims:trace, claims_trace.json).
Must not import from curation.py (which embeds ClaimResult); shared types come from refs.py."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from .common import Model
from .comparison import Status
from .refs import SkippedSentence

Verdict = Literal["reproduced", "partly", "not_reproduced", "not_computed"]
ClaimRunStatus = Literal["running", "succeeded", "failed", "stopped", "interrupted"]
ClaimRunStage = Literal["script", "codegen", "run", "done"]
ClaimState = Literal["review", "ready", "running", "reproduced", "partly", "not_reproduced", "not_computed", "not_testable"]


class EvidenceResult(Model):
    target: str
    status: Status
    expected_text: str
    reproduced_text: str


class SubClaimResult(Model):
    id: str
    verdict: Verdict
    matched: int = Field(description="evidence values that match or are within tolerance")
    tested: int = Field(description="evidence values that were computed (match, within or deviation)")
    evidence: list[EvidenceResult]


class ClaimResult(Model):
    """A claim's result from the comparison: every evidence value of the claim and its sub-claims pooled."""

    claim: str
    verdict: Verdict
    matched: int
    tested: int
    by_sub_claim: list[SubClaimResult] = Field(description="results of the sub-claims, beside the pooled one")
    evidence: list[EvidenceResult] = Field(description="the claim's own evidence (an atomic claim's)")


class ClaimStatus(Model):
    claim: str
    state: ClaimState
    stale: bool = Field(description="the claim changed since it last ran; `result` is then the old one")
    ran_at: datetime | None
    result: ClaimResult | None


# ---------- claim runs (jobs/claim-runs/<id>.json) ----------


class ClaimRun(Model):
    """One reproduction of a claim from the desktop app: script, code generation, then a run of that claim. Kept up to date
    by the backend (the jobs' finish hooks), so it is accurate even when no window follows it."""

    id: str = Field(description='"cr-YYYYmmdd-HHMMSS-xxxx"')
    claim: str
    status: ClaimRunStatus = Field(description="running until the run succeeds, a step fails or is stopped, or nothing advances it "
                                               "(interrupted: no job is running and none was started for a while)")
    stage: ClaimRunStage = Field(description="the step it is at (or ended in): script, codegen, run; done after a successful run")
    settings: dict[str, Any] = Field(description="template, profile, allow_exec, instructions as launched")
    codegen_job: str | None = None
    run_job: str | None = None
    commit: str | None = Field(default=None, description="the commit the code generation left (its commit_after, or commit_before when it changed "
                                           "nothing), or the claim's run's commit when no code generation ran; the claim's "
                                           "files are read at it")
    error: str | None = None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None = None
    reported_at: datetime | None = Field(default=None, description="when the user was told it ended (set with PATCH reported)")


# ---------- the claims trace (one object per broad claim) ----------


class TraceEvidence(Model):
    """One reported value. There is no per-value tolerance: values are compared with the package-wide rule."""

    id: str = Field(description="the target's id")
    label: str = Field(description="the target's description")
    value: float | int | str | list[list[str]] | None = Field(default=None, description="the value as the paper reports it")
    comparator: str = Field(description='how the paper states it: "=", "<", …')
    unit: str | None = None
    decimals: int | None = Field(default=None, description="decimals as printed")
    source: str | None = Field(default=None, description="readable location of the target's first reference (section, table, figure)")


class TraceSubClaim(Model):
    id: str
    claim: str
    method: str | None = Field(default=None, description="id of the method in the claim's `methods`")
    quantitative_evidence: list[TraceEvidence]


class TraceMethod(Model):
    id: str
    summary: str
    quote: str


class ClaimTrace(Model):
    """A broad claim in the user's trace format, with ids, mode, links, methods, flagged assumptions and its result."""

    id: str | None = Field(default=None, description="the paper's DOI")
    title: str | None = Field(default=None, description="the paper's title")
    claim_id: str
    main_claim: str
    mode: Literal["quote", "paraphrase"]
    original_quote: str
    testable: bool
    depends_on: list[str]
    traced_under: list[str]
    sub_claims: list[TraceSubClaim]
    quantitative_evidence: list[TraceEvidence] = Field(description="an atomic claim's own evidence")
    methods: list[TraceMethod]
    assumptions: list[str] = Field(description="the coding agent's `# ASSUMPTION:` comments in the claim's file and the prepare file")
    status: ClaimState
    result: ClaimResult | None = Field(default=None, description="the last run's result; absent when the claim has not run")


class TracePaper(Model):
    doi: str | None = None
    title: str | None = None


class ClaimsTrace(Model):
    """claims_trace.json: every effective claim's trace, and the sentences the enabled claims run passed over."""

    paper: TracePaper
    claims: list[ClaimTrace]
    skipped: list[SkippedSentence]
