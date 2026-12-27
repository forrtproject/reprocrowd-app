"""jobs/automation.json: the automated workflow's state. Program state, not part of the reproduction record: it is local,
never archived, and a record this version can't read counts as no automated workflow (the next start replaces it)."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

Mode = Literal["full", "review_targets", "extraction"]
Status = Literal["running", "paused", "completed", "failed", "cancelled", "interrupted"]
Stage = Literal["prerequisites", "passages", "targets", "same_results", "main_claims", "snapshot", "review", "actions", "script", "codegen", "correction", "revision", "setup", "mappings", "consent", "dependencies", "run", "report", "figures", "done"]
#: Where a client takes the person to act on a pause.
Place = Literal["inputs", "targets", "actions", "script", "codegen", "original_code", "run", "report", "settings"]


class AutomationProblem(BaseModel):
    code: str = Field(description="a problem code (see /v1/problems), e.g. targets_review or execution_consent_required")
    detail: str
    data: dict[str, Any] = Field(default_factory=dict)
    place: Place | None = Field(default=None, description="the wizard step where the person can act")
    hint: str | None = Field(default=None, description="what to do next, with the rc command where there is one")


class MissingOutput(BaseModel):
    target_id: str
    entrypoint: str | None = None
    artifact_relpath: str | None = Field(default=None, description="the file the mapping reads, relative to the script's working folder")


class AutomationOutcome(BaseModel):
    extraction_snapshot: int | None = Field(default=None, ge=1)
    extraction_sha256: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    target_count: int | None = Field(default=None, ge=0)
    report: str | None = None
    run_job: str | None = None
    run_status: str | None = Field(default=None, description="how the analysis run ended; a failed original-code attempt still gets a report")
    matched: int | None = None
    reproduced: str | None = None
    package_status: str | None = Field(default=None, description="original code: the verdict's package status")
    judged_by: str | None = None
    headline: str | None = None
    claim_counts: dict[str, int] | None = None
    figures_pending: list[str] = Field(default_factory=list, description="original code: figure targets awaiting a person's visual attestation")
    unmapped: list[str] = Field(default_factory=list, description="original code: targets no extraction mapping points to; add mappings (step 5), then run again")
    not_extracted: list[MissingOutput] = Field(default_factory=list, description="original code: mapped targets the run extracted nothing for, "
                                                                                 "with the file the mapping expected")
    hint: str | None = Field(default=None, description="what to do next when the run left targets without results")


class AutomationOptions(BaseModel):
    max_revisions: int = Field(default=2, ge=0, le=5, strict=True, description="Recreation: maximum informed revisions after the first attempt (0 disables them)")
    extraction: str | None = Field(default=None, description="the extraction to use for targets and actions when there are several")
    template: str | None = Field(default=None, description="master-script template for a new script (default targets where R is installed, otherwise snakemake; null when the pass started with an existing script)")
    targets_recipe: str | None = Field(default=None, description="the recipe to extract the targets with, e.g. targets/inland-slate-thistle to group "
                                                                 "values by finding; null: the default, or the other track's targets whatever their recipe")
    actions_recipe: str | None = Field(default=None, description="Recreation recipe for a fresh analysis plan. Existing steps are kept.")
    select_passages: bool = Field(default=True, description="ask a model first which passages the extraction of targets and of actions each need; "
                                                            "false: they read the whole document, as they do for a short one")
    link_same_results: bool = Field(default=True, description="Link numbers that report the same result")
    find_step_settings: bool = Field(default=True, description="Recreation: find what the paper leaves open in each step")
    find_main_claims: bool = Field(default=True, description="Find the paper's main claims and the estimates behind them")
    compare_figures: bool = Field(default=False, description="after the report, ask the LLM profile what differs between each original and reproduced figure. "
                                                             "Advice only, for profiles that take images")
    llm_profile: str | None = None
    llm_model: str | None = None
    agent_profile: str | None = None
    agent_model: str | None = None


class AutomationState(BaseModel):
    schema_version: Literal["12"] = "12"
    revision_jobs: list[str] = Field(default_factory=list, description="Recreation: informed editing jobs launched by this pass, in order")
    installed_packages: dict[str, dict[str, str]] = Field(default_factory=dict, description="R and Python package versions installed by this workflow, including after setup")
    mode: Mode
    status: Status
    stage: Stage
    track: str | None = None
    options: AutomationOptions = Field(default_factory=AutomationOptions)
    job: str | None = Field(default=None, description="the job this pass started and waits for (or last waited for)")
    jobs: dict[str, str] = Field(default_factory=dict, description="stage → the last job this automation started for it")
    review_resumed_at: datetime | None = Field(default=None, description="when someone explicitly resumed after the target review")
    problem: AutomationProblem | None = None
    outcome: AutomationOutcome | None = None
    warnings: list[str] = Field(default_factory=list)
    cancel_requested: bool = False
    started_at: datetime
    updated_at: datetime
