"""Jobs: long-running processes (agents, pipeline runs, dependency installs) recorded in jobs/<id>.json."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, Union

from pydantic import Field

from .common import Model, Vetting

JobType = Literal["codegen", "run", "install_deps", "original_code_assist"]
JobStatus = Literal["running", "succeeded", "failed", "cancelled", "timeout", "interrupted"]


class JobEvent(Model):
    """One step of a job's progress, read from its stdout."""

    seq: int = Field(ge=1, description="1-based position; use as Last-Event-ID / ?after=")
    kind: Literal["start", "text", "tool_use", "tool_result", "result", "log"] = Field(
        description="start: agent session started · text: agent message · tool_use: the agent calls a tool · "
                    "tool_result: the tool's answer · result: final message · log: any other output line")
    text: str
    tool: str | None = Field(default=None, description="tool name (tool_use)")
    is_error: bool | None = None


class TodoLine(Model):
    line: int = Field(ge=1)
    text: str


class TodoFile(Model):
    path: str
    remaining: int
    lines: list[TodoLine]


class TodoStatus(Model):
    """Actionable TODO(LLM): markers left in the template's files. The header line that explains the marker
    ("Every TODO(LLM) block must be implemented…") is not counted: only the marker followed by a colon is."""

    remaining: int
    files: list[TodoFile]


class CodegenResult(Model):
    type: Literal["codegen"] = "codegen"
    commit_before: str | None = Field(default=None, description="package git commit before the agent ran")
    commit_after: str | None = Field(default=None, description="commit of the agent's changes (null: nothing changed)")
    changed_files: list[str] = Field(default_factory=list)
    todo: TodoStatus
    revision_refusal: str | None = Field(default=None, description="why the proposed edit was refused before application")
    revision_warning: str | None = Field(default=None, description="possible coincidences with reported values in accepted code")
    git_note: str | None = Field(default=None, description="why git was skipped, if it was")


DeterminismStatus = Literal["identical", "numerically_close", "different", "failed"]


class DeterminismDiff(Model):
    """One difference observed between two consecutive runs of the master script."""

    target: str | None = Field(default=None, description="target id in outputs/results.json, if applicable")
    path: str | None = Field(default=None, description="package-relative output file path, if applicable")
    kind: Literal["missing_in_run", "value_changed", "table_changed", "file_changed", "parse_error"]
    detail: str
    max_rel_diff: float | None = Field(default=None, description="largest relative numeric change between runs, if numeric")
    looks_like_clock: bool = Field(default=False, description="heuristic: the difference looks like a clock/timestamp reading")


class DeterminismCheck(Model):
    """Outcome of running the master script twice and comparing outputs/results.json and produced output files."""

    runs: int = Field(ge=2)
    status: DeterminismStatus
    run1_results_sha256: str | None = None
    run2_results_sha256: str | None = None
    differences: list[DeterminismDiff] = Field(default_factory=list)
    summary: str
    invalid_runs: list[int] | None = Field(default=None, description="recreation: runs whose outputs/results.json was missing or failed "
                                           "validation; such runs are not compared (status failed)")
    run1_output_errors: list[str] | None = Field(default=None, description="recreation: outputs/results.json problems of run 1, checked "
                                                 "before run 2 replaced its outputs; run 2's are the result's output_errors (or, with no file, results_file false)")


class RunIsolation(Model):
    """Clean-room settings applied to the script run (honest record, not an OS container)."""

    network_denied_by: Literal["namespace", "sandbox", "proxy"] = Field(
        description="how network access was denied: Linux network namespace, macOS sandbox-exec, or dead-proxy env vars only")
    clean_home: bool = Field(default=True, description="private empty HOME/TMPDIR and scratch R library (user libraries stay readable)")
    tz: str = Field(default="UTC")
    locale: str = Field(default="C.UTF-8")
    runtime_caches: list[str] = Field(default_factory=list, description="runtime cache files left behind in the package by the run")
    platform: str | None = None
    backend: Literal["macos_sandbox_exec", "linux_bwrap", "none"] | None = None
    confined: bool | None = None
    fs_write_confined: bool | None = None
    home_read_denied: bool | None = None
    localhost_allowed: bool | None = None
    sandbox_inactive_platform: str | None = None
    override_unconfined: bool | None = None
    requested_policy: str | None = None
    residual_risks: list[str] = Field(default_factory=list)


class EntrypointRunRecord(Model):
    id: str
    path: str
    staged_path: str
    runner: str
    status: Literal["succeeded", "failed", "blocked", "skipped", "timeout", "cancelled"]
    exit_code: int | None = None
    duration_ms: int | None = None
    sentinel_ok: bool | None = None
    blocker_code: str | None = None
    error: str | None = None
    log_path: str | None = None
    artifacts: dict[str, str] = Field(default_factory=dict)
    copied_from_workspace: list[str] = Field(default_factory=list)
    provenance: Literal["unmodified_author_code", "technical_adaptation", "approved_change", "translated", "translated_with_approved_change",
                        "code_correction"] | None = Field(default=None, description=(
        "the entrypoint's provenance, ProvenanceClass of the verdict; code_correction: approved_change, as runs recorded it before "
        "reprocrowd-verdict/2"))
    applied_patch_ids: list[str] = Field(default_factory=list)


FailureHintKind = Literal["missing_package", "path", "network", "encoding", "session_state", "permission", "syntax", "memory"]


class FailureHint(Model):
    """Actionable hint parsed from a failed run's log."""

    kind: FailureHintKind
    detail: str
    suggestion: str


class RunResult(Model):
    commit_before: str | None = Field(default=None, description="git commit of the package just before the run")
    snapshot: dict[str, str] | None = Field(default=None, description='package path -> "sha256:<hex>" of the targets, plan, scripts/code and used inputs at launch; null for older runs. '
                                                         'original_code.json: "launch2-sha256:<hex>" of its content without blockers, suggested_blockers and the source locator '
                                                         '(older runs: "launch-sha256:<hex>" or the bytes\' hash); results_schema.json: "launch-sha256:<hex>" of its content without '
                                                         'the selection (older runs: the bytes\' hash)')
    results_sha256: str | None = Field(default=None, description='"sha256:<hex>" of outputs/results.json at finish; null if none was written')
    log_sha256: str | None = Field(default=None, description='"sha256:<hex>" of the complete run log at finish')
    type: Literal["run"] = "run"
    command: str
    log: str = Field(description="package-relative path of the run log")
    results_file: bool = Field(description="outputs/results.json exists after the run")
    output_errors: list[str] = Field(default_factory=list, description="outputs/results.json problems (format, unknown ids)")
    output_warnings: list[str] = Field(default_factory=list, description="coverage problems (targets missing from the output)")
    commit_after: str | None = None
    runs: int = Field(default=1, ge=1, description="number of script runs requested (2 = determinism check)")
    determinism: DeterminismCheck | None = Field(default=None, description="two-run determinism check result when runs=2")
    isolation: RunIsolation | None = Field(default=None, description="clean-room environment and network isolation applied to the run")
    failure_hints: list[FailureHint] = Field(default_factory=list, description="structured failure hints parsed from the run log when a run fails")
    attempt_file: str | None = None
    extraction_file: str | None = None
    entrypoints: list[EntrypointRunRecord] = Field(default_factory=list)
    quarantined_preexisting: dict[str, str] = Field(default_factory=dict)
    applied_patches: list[dict[str, Any]] = Field(default_factory=list)
    staged_sha256: dict[str, str] = Field(default_factory=dict, description="original code: each file as it was staged in the run's "
                                          "workspace (with any approved repairs), by its path there; empty for older runs")
    environment_snapshot: dict[str, Any] | None = None
    claim_determinism: DeterminismCheck | None = None


class UnavailableDependency(Model):
    language: Literal["r", "python"]
    package: str
    reason: str


class InstallDepsResult(Model):
    """What an install job did. Packages that don't exist or don't install are listed, and don't make the job fail: it fails only
    if the installer itself couldn't do its work (no network, no pip, a Python that refuses user installs)."""

    type: Literal["install_deps"] = "install_deps"
    scope: Literal["isolated", "global"]
    r_lib_path: str | None = Field(default=None, description="library the R packages went to; null: no R packages were asked for")
    python_lib_path: str | None = None
    installed: dict[str, dict[str, str]] = Field(default_factory=lambda: {"r": {}, "python": {}}, description="language → package → version, of the packages this job installed")
    already_installed: dict[str, list[str]] = Field(default_factory=lambda: {"r": [], "python": []})
    unavailable: list[UnavailableDependency] = Field(default_factory=list, description="packages that don't exist or couldn't be installed, and why")
    r_github: dict[str, str] = Field(default_factory=dict, description="R packages installed from GitHub: package → owner/repo@commit it was built from")


class OriginalCodeAssistResult(Model):
    """What the assistant of an original-code package left behind, after the server's checks."""

    type: Literal["original_code_assist"] = "original_code_assist"
    commit_before: str | None = Field(default=None, description="package git commit before the agent ran")
    commit_after: str | None = Field(default=None, description="commit of the agent's admitted changes (null: nothing changed)")
    changed_files: list[str] = Field(default_factory=list)
    ports_created: list[str] = Field(default_factory=list, description="new files under ports/. Manual setup requires approval. Automated setup marks applied translations as unreviewed.")
    repairs_proposed: list[str] = Field(default_factory=list, description="IDs of proposed repairs. See repairs.json for decisions and attribution.")
    rejected: list[str] = Field(default_factory=list, description="proposals and settings that weren't admitted, and why: those that failed the server's checks, removals only a person may make (a stored mapping left out, or the entrypoint it reads), which keep the stored version, and confirmations cleared because the agent changed the script a mapping reads")
    violations: list[str] = Field(default_factory=list, description="changes the agent may not make, undone by the server; any makes the job fail")
    allow_install: bool
    git_note: str | None = None


JobResult = Annotated[Union[CodegenResult, RunResult, InstallDepsResult, OriginalCodeAssistResult], Field(discriminator="type")]


class JobOwner(Model):
    """The process a job runs in, named when another process asks about the job (it can't cancel it)."""

    pid: int
    host: str


class Job(Model):
    """jobs/<id>.json"""

    schema_version: Literal["1.3"] = "1.3"
    id: str = Field(pattern=r"^job-[0-9a-z-]+$")
    type: JobType
    status: JobStatus
    profile: str | None = Field(default=None, description="agent profile (codegen, original_code_assist)")
    argv: list[str] = Field(description="the command that runs (configured, never caller-supplied)")
    request: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    finished_at: datetime | None = None
    duration_ms: int | None = None
    exit_code: int | None = None
    stdout: str = Field(description="package-relative path of the raw stdout")
    stderr: str
    events_format: Literal["claude-stream-json", "opencode-json", "codex-json", "agy-stream-json", "text"]
    model_used: str | None = Field(default=None, description="session model reported by the agent CLI, if known")
    vetting: Vetting | None = Field(default=None, description="advisory decision recorded at the time, absent in older records")
    result: JobResult | None = None
    error: str | None = None
    owner: JobOwner | None = Field(default=None, description="the process that ran the job; absent in records made before it was recorded")
