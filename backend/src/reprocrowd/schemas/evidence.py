"""Backend-recorded process evidence, distinct from scientific validation."""
from typing import Any, Literal
from pydantic import Field
from .common import Model
from .curation import Ref
from .jobs import DeterminismCheck, EntrypointRunRecord, RunIsolation


class TargetEvidence(Model):
    target: str
    refs: list[Ref]
    step: str | None = None
    step_evidence: Literal["declared_matches_plan", "declared_conflicts_plan", "declared_unchecked", "planned_only", "none",
                           "extracted", "extraction_failed", "not_extracted"] = Field(
        description="recreation: the plan step the output names, against the plan; original code (the last three): the backend's extraction "
                    "from the files the entrypoint wrote")
    level: Literal["process"] = "process"
    artifact_relpath: str | None = Field(default=None, description="original code: the file the value was read from")
    artifact_sha256: str | None = None
    copied_from_workspace: bool | None = None
    provenance: str | None = None
    error_code: str | None = None


class ExecutionEvidence(Model):
    schema_version: Literal["1"] = "1"
    track: Literal["recreation", "original_code"] | None = None
    run: dict[str, Any] | None = None
    stale: list[str] | None = None
    stale_reason: str | None = None
    added_since_run: list[str] = Field(default_factory=list)
    stale_hashes: dict[str, str | None] = Field(default_factory=dict, description=(
        "current hash of each stale or added file (null if deleted), so a later edit to an already stale file is detected"))
    results_match_run: bool | None = None
    determinism: DeterminismCheck | None = Field(default=None, description="two-run determinism check recorded by the latest run, if run twice")
    isolation: RunIsolation | None = Field(default=None, description="clean-room isolation recorded by the latest run")
    codegen: dict[str, Any] | None = Field(default=None, description=(
        "the last code-generation job that succeeded and finished before the latest run started (null: none, or no run)"))
    code_origin: Literal["authors_code", "coding_agent_job", "not_recorded"] | None = Field(default=None, description=(
        "what the record shows about the code the latest run ran, never who wrote each line. authors_code: original code (the "
        "authors' scripts, with any disclosed changes); coding_agent_job: a code-generation job (codegen) succeeded before the run, "
        "and a person may have edited its code since; not_recorded: no such job (written by hand, outside the app, or before jobs "
        "were recorded)"))
    targets: list[TargetEvidence] = Field(default_factory=list)
    log_path: str | None = None
    log_truncated: bool = False
    log_sha256: str | None = None
    # original code
    launch_basis: dict[str, str] | None = Field(default=None, description="original code: hashes of the files a run would be launched from now")
    verdict_summary: dict[str, Any] | None = Field(default=None, description="original code: from verdict.json, if it is up to date")
    environment_snapshot: dict[str, Any] | None = None
    applied_patches: list[dict[str, Any]] = Field(default_factory=list)
    entrypoints: list[EntrypointRunRecord] = Field(default_factory=list)
    claim_determinism: DeterminismCheck | None = None
