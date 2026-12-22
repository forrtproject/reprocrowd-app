"""Track B attempts (attempts.json): the blinded first attempt and the informed revisions after it.

The first attempt is everything a coding agent and the person do before the comparison with the paper is revealed. Revealing
it freezes the attempt. Each later change of the code, inputs, plan or targets that is run is an informed revision. Running
unchanged code again is a repeat run of the same attempt. The record never changes a comparison or a verdict.
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from .common import Model
from .curation import Ref

POLICY = "reprocrowd-attempts/1"
BLINDING_POLICY = "reprocrowd-blinding/1"

BlindingStatus = Literal["blinded", "partial", "unverified", "not_blinded", "not_recorded"]
BLINDING_LABELS: dict[str, str] = {
    "blinded": "blinded",
    "partial": "partly blinded",
    "unverified": "blinding not verified",
    "not_blinded": "not blinded",
    "not_recorded": "blinding not recorded",
}
#: Worst first: an attempt's status is the worst of its agent jobs.
BLINDING_ORDER: tuple[str, ...] = ("not_recorded", "not_blinded", "unverified", "partial", "blinded")


class Leak(Model):
    where: str = Field(description='"prompt" or the package path of a file the agent could read')
    target: str = Field(description="the target whose withheld value was found")
    value: str = Field(description="the value as printed in the paper")


class FileDigest(Model):
    path: str
    sha256: str


class Blinding(Model):
    """What a coding agent was kept from seeing, and how that was checked (policy reprocrowd-blinding/1)."""

    policy: Literal["reprocrowd-blinding/1"] = BLINDING_POLICY
    status: BlindingStatus = Field(description=(
        "blinded: the OS file mask hid the expected values and no withheld value was found in what the agent could read; "
        "partial: the mask held, but a withheld value (or a short one left in the text) was found; "
        "unverified: no OS file mask, so the agent could open files that hold the expected values; "
        "not_blinded: the person started the job without blinding; not_recorded: made before blinding was recorded"))
    summary: str = Field(description="the status in plain words")
    file_mask: str | None = Field(default=None, description="code_context of the job: macos_sandbox_exec, linux_bwrap, staged (a copy outside the project, no OS mask) or data_only (older records)")
    withheld_files: list[str] = Field(default_factory=list, description="package paths the OS mask hid from the agent, or (file_mask staged) left out of its staged copy, where they stayed readable elsewhere on the computer")
    withheld_fields: list[str] = Field(default_factory=list, description="target fields left out of the targets the agent got")
    withheld_sections: list[str] = Field(default_factory=list, description="sections of the article left out because they report results")
    withheld_passages: list[str] = Field(default_factory=list, description="passages (extraction#id) that report a target, left out")
    redacted_values: list[str] = Field(default_factory=list, description="printed values replaced by [withheld] in the text the agent got")
    short_values_visible: list[str] = Field(default_factory=list, description=(
        "values too common to replace (fewer than three significant digits, bounds), found in the text the agent got outside withheld passages"))
    provided: list[FileDigest] = Field(default_factory=list, description="the blinded files written for the agent")
    scanned: list[FileDigest] = Field(default_factory=list, description='what was searched for withheld values: "prompt" and every readable text file')
    not_scanned: list[str] = Field(default_factory=list, description="readable paths not searched (study inputs, the agent's outputs, binary files)")
    leaks: list[Leak] = Field(default_factory=list)
    planner_saw_results: bool = Field(default=False, description=(
        "true if a model extracted the analysis plan from the whole article, results included; its plan text reached the agent only "
        "after redaction and the search"))
    limits: list[str] = Field(default_factory=list, description="what this blinding does not cover")


class AgentJob(Model):
    job: str
    started_at: datetime
    allow_exec: bool
    blinding: Blinding
    status: str | None = Field(default=None, description="the job's final status, once it has ended")
    scripts_after: dict[str, str] = Field(default_factory=dict, description="hashes of the analysis code when the job ended")


RunStatus = Literal["succeeded", "run_failed", "outputs_invalid", "no_run"]


class AttemptRun(Model):
    job: str
    status: RunStatus = Field(description="succeeded, run_failed (the job didn't succeed) or outputs_invalid (outputs/results.json has errors)")
    runs: Literal[1, 2] = Field(description="1, or 2 for a determinism check")
    snapshot_sha256: str = Field(description="hash of the run's launch snapshot (code, used inputs, plan, targets)")
    results_sha256: str | None = None
    repeat: bool = Field(default=False, description="the same snapshot as an earlier run of this attempt")


class AttemptOutcome(Model):
    recorded_at: datetime
    reason: Literal["comparison_revealed", "report", "revision_opened", "run"]
    run_status: RunStatus
    run_job: str | None = None
    snapshot: dict[str, str] = Field(default_factory=dict, description="launch snapshot of the run the outcome comes from")
    targets: list[str] = Field(description="ids of the frozen targets, figures included; total is the denominator")
    results_schema_sha256: str | None = None
    results_sha256: str | None = None
    statuses: dict[str, str] = Field(default_factory=dict, description=(
        "comparison status per target (the reprocrowd-compare policy of the time, rounding as reported, default settings); empty without results"))
    matched: int = 0
    within: int = Field(default=0, description="outcomes recorded up to reprocrowd-compare/11: targets within its relative tolerance. Later ones have `partial` in statuses")
    total: int = Field(description="targets other than figures")
    script_diff: str | None = Field(default=None, description=(
        "unified diff of the analysis code from the previous attempt, generated source-text comments left out"))
    script_diff_truncated: bool = False


RevisionBasis = Literal["ambiguity", "departure", "correction"]
REVISION_BASIS_LABELS: dict[str, str] = {
    "ambiguity": "the paper leaves this open",
    "departure": "departs from a method the paper states",
    "correction": "fixes a coding error",
}


class RevisionChange(Model):
    basis: RevisionBasis = Field(description=(
        "ambiguity: the paper leaves the choice open (cite the passage); departure: the revision departs from a method the paper "
        "states explicitly; correction: fixes a coding error without changing how the paper is read"))
    targets: list[str] = Field(default_factory=list, description="targets the change is meant to affect")
    note: str = Field(min_length=1, max_length=4000)
    refs: list[Ref] = Field(default_factory=list, description="passages of the article that support (or state) the reading")


class Attempt(Model):
    number: int = Field(ge=1)
    kind: Literal["first", "revision"]
    opened_at: datetime
    frozen: bool = Field(default=False, description="first attempt: frozen when the comparison was revealed; revision: a later attempt exists")
    frozen_at: datetime | None = None
    blinding_status: BlindingStatus = Field(description="first attempt: the worst of its agent jobs; revisions are informed (not_blinded)")
    rationale: str | None = Field(default=None, max_length=8000, description="why this revision was made; null: none recorded")
    changes: list[RevisionChange] = Field(default_factory=list)
    rationale_recorded_at: datetime | None = None
    agent_jobs: list[AgentJob] = Field(default_factory=list)
    runs: list[AttemptRun] = Field(default_factory=list)
    edited_outside_agent: bool | None = Field(default=None, description=(
        "first attempt: the analysis code that was frozen is not the code any of its agent jobs left (a person edited it)"))
    outcome: AttemptOutcome | None = None


class AttemptsFile(Model):
    schema_version: Literal["1.0"] = "1.0"
    policy: Literal["reprocrowd-attempts/1"] = POLICY
    recorded_from_start: bool = Field(description="false: the package had code generation or runs before attempts were recorded")
    attempts: list[Attempt] = Field(default_factory=list)


# ---------- derived summary (API and report) ----------

TargetChangeKind = Literal["gained", "lost", "unchanged", "added", "removed"]


class TargetChange(Model):
    target: str
    description: str = ""
    first: str | None = Field(description="status in the first attempt; null if it wasn't in scope or had no results")
    latest: str | None
    change: TargetChangeKind = Field(description="gained/lost: became / stopped being a match; added/removed: scope changed")
    changed_in: int | None = Field(default=None, description="the attempt since which the change has held")
    lost_in: list[int] = Field(default_factory=list, description="attempts in which the target stopped matching relative to the scored attempt before; shows regressions that a later revision undid")


class AttemptBrief(Model):
    number: int
    kind: Literal["first", "revision"]
    blinding_status: BlindingStatus
    run_status: RunStatus | None
    matched: int | None
    partial: int | None = Field(description="targets off by a few units in the last digit")
    within: int | None = Field(description="recorded up to reprocrowd-compare/11: targets within its relative tolerance")
    total: int | None
    frozen: bool
    rationale: str | None
    changes: list[RevisionChange] = Field(default_factory=list)
    repeat_runs: int = 0
    edited_outside_agent: bool | None = None


class AttemptsSummary(Model):
    headline: str = Field(description='e.g. "First attempt (blinded): 7 of 10 matched. After 2 informed revisions: 9 of 10 matched."')
    first: AttemptBrief | None
    latest: AttemptBrief | None
    revisions: int
    attempts: list[AttemptBrief]
    scope_changed: bool
    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    changes: list[TargetChange] = Field(default_factory=list)
    rationale_missing: list[int] = Field(default_factory=list, description="revisions without a recorded rationale")
    stage: Literal["first", "revision"] = Field(description="what a coding agent started now would be: the blinded first attempt or a revision")
