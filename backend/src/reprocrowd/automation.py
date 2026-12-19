"""Automated workflow: one coordinator that takes a package from its paper and inputs to a local report.

It strings together the existing steps (target and action extraction, master script, editing-only code generation, the
run, the report; for original code: freezing the targets, the authors' run and the verdict) and never adds its own. Each
pass works out from the package's files and job records what is done, does the next step, and stops where a person is
needed: missing prerequisites, a target review, original-code set-up, mappings to review, the sandbox, or consent to
run the analysis. Sharing, interpretation and deposits are never automated.

A pass runs in a thread of the service, so a client may disconnect, poll or come back after a reload. At most one pass
runs per package (claimed atomically before any model is called). ``jobs/automation.json`` (local, not archived) keeps
the mode, options, stage, jobs and last outcome or problem. Consent to run is never stored. A
record that says ``running`` without a live pass (the service stopped) reads as ``interrupted``. Nothing continues
without an explicit ``resume``.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field

from . import codegen, curation, evidence, jobs, original_code, recreation, report, run, sandbox, scripts
from .config import settings
from .curation import Curation, load_frozen, target_set_sha256
from .errors import ApiError, conflict
from .extractions import Scope
from .package import Package, atomic_write, dump_json
from .schemas.comparison import CompareSettings
from .schemas.common import now
from .schemas.jobs import Job
from .schemas.original_code import COMPOUND_KINDS

log = logging.getLogger("reprocrowd.automation")

FILE = "jobs/automation.json"
DEFAULT_TEMPLATE = "python"

Mode = Literal["full", "review_targets"]
Status = Literal["running", "paused", "completed", "failed", "cancelled", "interrupted"]
Stage = Literal["prerequisites", "targets", "review", "actions", "script", "codegen", "setup", "mappings", "consent", "run", "report", "done"]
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
    report: str | None = None
    run_job: str | None = None
    run_status: str | None = Field(default=None, description="how the analysis run ended; a failed original-code attempt still gets a report")
    matched: int | None = None
    reproduced: str | None = None
    package_status: str | None = Field(default=None, description="original code: the verdict's package status")
    claim_counts: dict[str, int] | None = None
    figures_pending: list[str] = Field(default_factory=list, description="original code: figure targets awaiting a person's visual attestation")
    unmapped: list[str] = Field(default_factory=list, description="original code: targets no extraction mapping points to; add mappings (step 5), then run again")
    not_extracted: list[MissingOutput] = Field(default_factory=list, description="original code: mapped targets the run extracted nothing for, "
                                                                                 "with the file the mapping expected")
    hint: str | None = Field(default=None, description="what to do next when the run left targets without results")


class AutomationOptions(BaseModel):
    extraction: str | None = Field(default=None, description="the extraction to use for targets and actions when there are several")
    template: str | None = Field(default=None, description=f"master-script template for a new script (default {DEFAULT_TEMPLATE})")
    llm_profile: str | None = None
    llm_model: str | None = None
    agent_profile: str | None = None
    agent_model: str | None = None


class AutomationState(BaseModel):
    schema_version: Literal["1"] = "1"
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


class AutomationRequest(AutomationOptions):
    model_config = {"extra": "forbid"}

    action: Literal["start", "resume"] = Field(description="start: a new pass (refused while one is running or paused); resume: continue a paused, "
                                                           "interrupted, failed or cancelled pass")
    mode: Mode = Field(default="full", description="start only. full: up to the local report; review_targets: prepare the targets and stop for review")
    allow_execution: bool = Field(default=False, description="consent to run the analysis in this pass (never stored); without it the pass "
                                                             "pauses before the run")


class _Pause(Exception):
    def __init__(self, problem: AutomationProblem, status: Status = "paused"):
        super().__init__(problem.detail)
        self.problem, self.status = problem, status


def _pause(code: str, detail: str, *, place: Place | None = None, hint: str | None = None, status: Status = "paused", **data) -> _Pause:
    return _Pause(AutomationProblem(code=code, detail=detail, place=place, hint=hint, data=data), status)


# ---------- the record ----------

_lock = threading.Lock()
_passes: dict[str, "_Pass"] = {}  # package folder → the pass running there
_stopping = False


def start_accepting() -> None:
    global _stopping
    with _lock:
        _stopping = False


def _load(pkg: Package) -> AutomationState | None:
    p = pkg.path(FILE)
    if not p.is_file():
        return None
    try:
        return AutomationState.model_validate_json(p.read_bytes())
    except ValueError:
        return None


def _save(pkg: Package, state: AutomationState) -> None:
    state.updated_at = now()
    pkg.path("jobs").mkdir(exist_ok=True)
    atomic_write(pkg.path(FILE), dump_json(state))


def status(pkg: Package) -> AutomationState | None:
    """The record as it is now; a pass that says ``running`` but isn't live was interrupted. Writes nothing."""
    with _lock:
        live = str(pkg.root) in _passes
        state = _load(pkg)
    if state and state.status == "running" and not live:
        state.status = "interrupted"
        state.problem = AutomationProblem(code="automation_interrupted", detail="The service stopped while the automated workflow ran.",
                                          hint="Resume it (rc automation resume) once you have checked the package.")
    return state


def submit(pkg: Package, req: AutomationRequest) -> AutomationState:
    """Claim the package for one pass and start it in a thread. Atomic: a second submit while one runs is refused."""
    with _lock:
        if _stopping:
            raise ApiError(503, "automation_stopping", "The service is stopping. Start or resume the workflow after it restarts.")
        key = str(pkg.root)
        if key in _passes:
            raise conflict("automation_running", "the automated workflow is already running in this package", {"automation": _dump(_load(pkg))})
        previous = _load(pkg)
        if previous and previous.status == "running":  # no pass is live: the service stopped while it ran
            previous.status = "interrupted"
        if req.action == "start" and previous and previous.status in ("paused", "interrupted"):
            raise conflict("automation_paused", f"the automated workflow is {previous.status} "
                           f"at {previous.stage}; resume it, or explicitly discard its record to start again",
                           {"automation": _dump(previous)})
        if req.action == "resume" and (previous is None or previous.status == "completed"):
            raise conflict("automation_not_resumable", "there is no paused, interrupted, failed or cancelled automated workflow to resume",
                           {"automation": _dump(previous)})
        if job := jobs.active(pkg):
            raise conflict("job_running", f"{job.id} ({job.type}) is running in this package; wait for it or cancel it", {"job": job.id})
        track = pkg.load().reprocrowd.track
        t = now()
        overrides = req.model_dump(include=set(AutomationOptions.model_fields), exclude_unset=True)
        if req.action == "start":
            state = AutomationState(mode=req.mode, status="running", stage="prerequisites", track=track, started_at=t, updated_at=t,
                                    options=AutomationOptions(**overrides))
        else:
            state = previous.model_copy(update={"status": "running", "problem": None, "outcome": None, "cancel_requested": False, "warnings": [],
                                                "options": previous.options.model_copy(update=overrides)})
            if previous.stage == "review" and previous.problem and previous.problem.code == "targets_review":
                state.review_resumed_at = t  # the explicit resume after the review pause, nothing more
        _save(pkg, state)
        p = _Pass(pkg, state, req.allow_execution)
        _passes[key] = p
        initial = state.model_copy(deep=True)
        try:
            threading.Thread(target=p.drive, daemon=True, name=f"automation-{pkg.id}").start()
        except Exception:
            _passes.pop(key)
            raise
        return initial


def cancel(pkg: Package) -> AutomationState | None:
    """Ask a live pass to stop. A pass that has just finished keeps its record."""
    # The extraction checks this event under the same lock before saving curation.
    with pkg.locked(), _lock:
        p = _passes.get(str(pkg.root))
        if p is not None:
            p.cancelled.set()
            state = p.state
            state.cancel_requested = True
            _save(pkg, state)
            return state.model_copy(deep=True)
    return status(pkg)


def discard(pkg: Package) -> None:
    """Forget a stopped pass without touching workflow artifacts."""
    with _lock:
        if str(pkg.root) in _passes:
            raise conflict("automation_running", "cancel the automated workflow and let it stop before discarding its record")
        pkg.path(FILE).unlink(missing_ok=True)


def stop_all() -> None:
    """Stop extraction processes and prevent further job launches before the service stops its jobs."""
    global _stopping
    with _lock:
        _stopping = True
        passes = list(_passes.values())
    for p in passes:
        with p.pkg.locked():
            p.interrupted = True
            p.cancelled.set()
    for p in passes:
        with p.phase_lock:
            pass


def _dump(state: AutomationState | None) -> dict | None:
    return state.model_dump(mode="json") if state else None


# ---------- one pass ----------


def isolation_ready() -> tuple[bool, str]:
    """An automated original-code run needs enforcement on and a verified OS sandbox, on every platform. (The manual run
    may go unconfined where there is none, e.g. on Windows; that stays a person's choice.)"""
    if not settings().run_enforce_sandbox:
        return False, "Sandbox enforcement is turned off in the settings ([run] enforce_sandbox = false)."
    cap = sandbox.probe_sandbox()
    return cap.available, cap.detail


class _Pass:
    def __init__(self, pkg: Package, state: AutomationState, allow_execution: bool):
        self.pkg, self.state, self.allow_execution = pkg, state, allow_execution
        self.cancelled = threading.Event()
        self.interrupted = False
        self.phase_lock = threading.Lock()

    def stage(self, stage: Stage, job: str | None = None) -> None:
        with _lock:
            self.state.stage, self.state.job = stage, job
            if job:
                self.state.jobs[stage] = job
            _save(self.pkg, self.state)

    def check_cancel(self) -> None:
        if self.cancelled.is_set():
            raise _pause("automation_cancelled", "Cancelled by request.", status="cancelled", hint="Resume it when you are ready (rc automation resume).")

    def drive(self) -> None:
        try:
            if self.state.track == "original_code":
                self.original_code()
            else:
                self.recreation()
            self.state.status, self.state.stage, self.state.job = "completed", "done", None
        except _Pause as p:
            self.state.status, self.state.problem = p.status, p.problem
        except ApiError as e:
            self.state.status = "failed" if e.status >= 500 or e.code == "llm_output_invalid" else "paused"
            place = "actions" if e.code == "llm_output_invalid" and self.state.stage == "actions" else PLACES.get(e.code)
            self.state.problem = AutomationProblem(code=e.code, detail=e.message, data=e.details if isinstance(e.details, dict) else
                                                   ({"details": e.details} if e.details is not None else {}), place=place)
        except Exception as e:  # never leave a record that says running
            log.exception("automation in %s failed", self.pkg.id)
            self.state.status = "failed"
            self.state.problem = AutomationProblem(code="internal_error", detail=f"{type(e).__name__}: {e}")
        finally:
            with _lock:
                if self.state.status != "completed" and self.interrupted:
                    self.state.status = "interrupted"
                    self.state.problem = AutomationProblem(code="automation_interrupted", detail="The service stopped the automated workflow.",
                                                           hint="Resume it (rc automation resume) once you have checked the package.")
                elif self.cancelled.is_set() and self.state.status in ("paused", "failed"):
                    self.state.status = "cancelled"
                    self.state.problem = AutomationProblem(code="automation_cancelled", detail="The automated workflow was cancelled.",
                                                           hint="Resume it when you are ready (rc automation resume).")
                try:
                    _save(self.pkg, self.state)
                finally:
                    _passes.pop(str(self.pkg.root), None)

    # ----- shared steps -----

    def start_job(self, stage: Stage, launch: Callable[[], Job]) -> Job:
        with self.phase_lock:
            self.check_cancel()
            job = launch()
        return self.wait(stage, job)

    def wait(self, stage: Stage, job: Job) -> Job:
        """Follow exactly the job this pass started until it ended and released the package. No timeout of its own: the job
        has its profile's or the run's."""
        self.stage(stage, job.id)
        asked = False
        while True:
            rec = jobs.load(self.pkg, job.id)
            if rec.status != "running" and rec.finished_at:
                active = jobs.active(self.pkg)
                if active is None or active.id != job.id:
                    return rec
            if self.cancelled.is_set() and not self.interrupted and not asked:
                asked = True
                try:
                    jobs.cancel(self.pkg, job.id)
                except ApiError:
                    pass  # it just ended
            time.sleep(0.2)

    def extraction(self, kind: str) -> str:
        names = [r.name for r in self.pkg.load().by_kind("extraction")]
        if source := self.state.options.extraction:
            if source not in names:
                raise _pause("source_missing", f"There is no extraction {source!r}.", place="inputs", extractions=names)
            return source
        if len(names) == 1:
            return names[0]
        if not names:
            fts = [r.name for r in self.pkg.load().by_kind("fulltext")]
            hint = (f"Parse the paper first: rc extract parse {self.pkg.id} {fts[0]}" if fts else
                    f"Add the paper's full text, then parse it: rc fulltext add {self.pkg.id} PAPER.pdf, then rc extract parse {self.pkg.id} FULLTEXT")
            raise _pause("source_missing", f"The {kind} are extracted from the paper's parsed text, and this package has none yet.", place="inputs",
                         hint=hint, fulltexts=fts)
        raise _pause("source_ambiguous", f"The package has several extractions; choose the one to extract the {kind} from.", place="inputs",
                     hint=f"Pass --extraction (one of {', '.join(names)}).", extractions=names)

    def items(self, kind: Literal["targets", "actions"]) -> list:
        """Extract with an LLM only in a package that never had any: a retry, or a set someone emptied or disabled, is kept."""
        cur = Curation(self.pkg, kind)
        f = cur.load()
        fresh = not f.manual and not f.llm_runs and not f.last_item and not f.last_run
        if fresh:
            source = self.extraction(kind)
            self.stage(kind)
            with self.phase_lock:
                self.check_cancel()
                cur.generate(source, Scope(), instructions="", prompt=None, profile=self.state.options.llm_profile,
                             model=self.state.options.llm_model, cancel=self.cancelled)
            self.check_cancel()
            f = cur.load()
        items = [i for i, _ in cur.effective()]
        if not items:
            rejected = sum(len(r.rejected) for r in f.llm_runs)
            if not f.manual and not any(r.entries for r in f.llm_runs):
                detail = f"The extraction found no usable {kind}" + (f" ({rejected} rejected as invalid)" if rejected else "") + "."
            else:
                detail = f"All {kind} are disabled or deleted; the automated workflow doesn't extract them again over your choices."
            raise _pause(f"{kind}_empty", detail, place=kind, hint=f"Add or enable {kind} (rc {kind[:-1]} add / rc {kind[:-1]} edit), then resume.",
                         rejected=rejected, fresh=fresh)
        return items

    def review(self) -> None:
        if self.state.mode == "review_targets" and self.state.review_resumed_at is None:
            raise _pause("targets_review", "The targets are ready for your review. Edit, disable or add targets, then resume; "
                         "the edited targets are used from here on.", place="targets",
                         hint=f"Review: rc target list {self.pkg.id}; then rc automation resume {self.pkg.id}")

    def consent(self) -> None:
        if not self.allow_execution:
            what = "the authors' code (twice, in the OS sandbox)" if self.state.track == "original_code" else "the generated analysis (twice)"
            raise _pause("execution_consent_required", f"Ready to run {what} on this computer. Starting it needs your explicit consent.", place="run",
                         hint=f"Resume with consent: rc automation resume {self.pkg.id} --allow-execution")

    def finished_run(self) -> Job | None:
        """Reuse a completed attempt on report retry only while its inputs and outputs still match."""
        jid = self.state.jobs.get("run")
        latest = evidence.latest_run(self.pkg)
        if not jid or latest is None or latest.id != jid or not latest.result or latest.result.type != "run":
            return None
        attempted_original_code = (
            self.state.track == "original_code"
            and latest.status in ("failed", "timeout")
            and bool(latest.result.entrypoints)
        )
        if latest.status != "succeeded" and not attempted_original_code:
            return None
        ev = evidence.get(self.pkg)
        return latest if ev.results_match_run and ev.stale_reason is None and not ev.stale and not ev.added_since_run else None

    def report(self, run_job: Job) -> None:
        self.check_cancel()
        self.stage("report")
        out = report.write_report(self.pkg, CompareSettings())
        outcome = AutomationOutcome(report=out["path"], run_job=run_job.id, run_status=run_job.status, matched=out.get("matched"),
                                    reproduced=out.get("reproduced"), package_status=out.get("package_status"), claim_counts=out.get("claim_counts"))
        if self.state.track == "original_code":
            from . import verdict

            v = verdict.recorded(self.pkg)
            claims = v.claims if v else []
            outcome.figures_pending = [c.target_id for c in claims if c.blocker_code == "figure_pending_visual"]
            outcome.unmapped = [c.target_id for c in claims if c.blocker_code == "no_mapping"]
            # the mapped file when the run didn't produce it; a compound mapping's missing log is named in the verdict's reason instead
            outcome.not_extracted = [MissingOutput(target_id=c.target_id, entrypoint=c.entrypoint,
                                                   artifact_relpath=None if c.artifact_sha256 else c.artifact_relpath)
                                     for c in claims if c.blocker_code == "artifact_missing"]
            no_results = v is not None and v.basis.results_sha256 is None and v.package_status != "blocked"
            if outcome.unmapped or outcome.not_extracted or no_results:
                outcome.hint = ("Some targets have no results, so the verdict can't check them. Add or correct their extraction mappings, or "
                                "make the scripts write the mapped files (step 4 and 5, or rc original-code set), then run again: "
                                f"rc automation start {self.pkg.id} --allow-execution")
        self.state.outcome = outcome

    # ----- track B: recreation -----

    def recreation(self) -> None:
        m = self.pkg.load()
        if not any(recreation.selected(self.pkg, r) and r.reprocrowd.role == "data" for r in m.by_kind("input")):
            raise _pause("inputs_missing", "Add the study's data (inputs used with role data) before the analysis can be recreated.", place="inputs",
                         hint=f"rc input add {self.pkg.id} DATA_FILE")
        self.items("targets")
        self.stage("review")
        self.review()
        self.items("actions")
        tpl = self.script()
        self.code(tpl)
        job = self.finished_run()
        if job is None:
            self.stage("consent")
            self.consent()

            def launch() -> Job:
                with self.pkg.locked():
                    missing, targets_changed, plan_changed = self.template_drift(tpl)
                    if missing or targets_changed or plan_changed or scripts.current_template(self.pkg) != tpl:
                        raise _pause("script_stale", "The targets or analysis plan changed during code generation, or template files are missing. "
                                     "Review the script before running.", place="script", missing=missing,
                                     targets_changed=targets_changed, plan_changed=plan_changed)
                    return run.start(self.pkg, runs=2)

            job = self.start_job("run", launch)
        if job.status != "succeeded":
            hints = [h.model_dump() for h in (job.result.failure_hints if job.result and job.result.type == "run" else [])]
            raise _pause("run_failed", f"The analysis run {job.id} ended with status {job.status}.", status="failed", place="run",
                         hint="Look at the run log and the hints, fix the script (step 5 or by hand), then resume.", job=job.id, failure_hints=hints)
        res = job.result
        det = res.determinism if res and res.type == "run" else None
        if det and det.invalid_runs:
            names = " and ".join(f"run {n}" for n in det.invalid_runs)
            run2 = (res.output_errors or [run.NO_RESULTS]) if 2 in det.invalid_runs else []
            raise _pause("outputs_invalid", f"{names[0].upper()}{names[1:]} of the repeated analysis did not record a valid outputs/results.json.",
                         status="failed", place="run", job=job.id, runs=det.invalid_runs,
                         errors=[f"run 1: {e}" for e in det.run1_output_errors or []] + [f"run 2: {e}" for e in run2])
        if not res or res.type != "run" or not res.results_file:
            raise _pause("outputs_invalid", "The run did not record a valid outputs/results.json.", status="failed", place="run", job=job.id)
        if res.output_errors:
            raise _pause("outputs_invalid", "outputs/results.json doesn't match the targets.", status="failed", place="run", job=job.id, errors=res.output_errors)
        self.report(job)

    def script(self) -> scripts.Template:
        self.stage("script")
        tpl = scripts.current_template(self.pkg)
        if tpl is None:
            scripts.write(self.pkg, self.state.options.template or DEFAULT_TEMPLATE, "refuse")
            return scripts.current_template(self.pkg)
        if (requested := self.state.options.template) and requested != tpl.id:
            self.state.warnings.append(f"kept the existing {tpl.id} script; template {requested} applies only to a new script")
        missing, stale_targets, stale_plan = self.template_drift(tpl)
        if not (missing or stale_targets or stale_plan):
            return tpl
        try:  # files nobody edited are simply rendered again; edited ones are never kept or overwritten silently
            scripts.write(self.pkg, tpl.id, "refuse")
        except ApiError as e:
            if e.code != "script_modified":
                raise
            why = ([f"missing: {', '.join(missing)}"] if missing else []) + (["the targets changed"] if stale_targets else []) + \
                  (["the analysis plan changed"] if stale_plan else [])
            raise _pause("script_stale", f"The master script was written for other targets or steps ({'; '.join(why)}), and it has been edited "
                         "since it was generated, so it is neither reused nor overwritten.", place="script",
                         hint=f"Regenerate it (rc script create {self.pkg.id} --template {tpl.id} --on-modified overwrite) or undo the changes "
                              "to the targets or steps, then resume.",
                         missing=missing, targets_changed=stale_targets, plan_changed=stale_plan, files=(e.details or {}).get("files", []))
        return scripts.current_template(self.pkg)

    def missing_template_files(self, tpl: scripts.Template) -> list[str]:
        return [f["dest"] for f in tpl.files if not self.pkg.path(f["dest"]).is_file()]

    def template_drift(self, tpl: scripts.Template) -> tuple[list[str], bool, bool]:
        frozen, plan = load_frozen(self.pkg), run.load_plan(self.pkg)
        targets = [t for t, _ in Curation(self.pkg, "targets").effective()]
        stale_targets = frozen is None or target_set_sha256(frozen.results) != target_set_sha256(targets)
        return self.missing_template_files(tpl), stale_targets, plan is None or plan.steps != scripts.resolve_plan(self.pkg).steps

    def code(self, tpl: scripts.Template) -> None:
        if scripts.todo_status(self.pkg, tpl).remaining == 0:
            return
        self.stage("codegen")
        try:
            opts = self.state.options
            job = self.start_job("codegen", lambda: codegen.start(self.pkg, profile=opts.agent_profile, allow_exec=False,
                                                                instructions="", model=opts.agent_model))
        except ApiError as e:
            if e.code == "exec_restriction_unsupported":
                raise _pause(e.code, e.message, place="settings", hint="Choose an agent profile that can run editing-only (Claude Code, Codex or "
                             "OpenCode presets), or implement the script yourself (step 5) and resume.")
            if e.code in ("model_missing", "model_not_passed", "effort_missing", "effort_not_passed"):
                raise _pause(e.code, e.message, place="settings", hint="Set the agent profile's model and effort level and make its arguments pass {model} and {effort}, then resume.")
            raise
        left = scripts.todo_status(self.pkg, tpl).remaining
        if job.status != "succeeded":
            raise _pause("codegen_failed", f"Code generation {job.id} ended with status {job.status}" + (f": {job.error}" if job.error else "") + ".",
                         status="failed", place="codegen", hint="Look at its log (step 5); resume to try again.", job=job.id)
        if missing := self.missing_template_files(tpl):
            raise _pause("script_missing", "Code generation removed files required by the master-script template.", status="failed",
                         place="script", job=job.id, missing=missing)
        if left:
            raise _pause("todo_remaining", f"The coding agent left {left} TODO(LLM): marker(s); the analysis is not run with unimplemented steps.",
                         status="failed", place="codegen", hint="Implement them (step 5 or by hand), or resume to let the agent try again.",
                         job=job.id, remaining=left)

    # ----- track A: original code -----

    def original_code(self) -> None:
        self.items("targets")
        self.stage("review")
        self.review()
        self.stage("setup")
        try:
            spec = original_code.load_spec(self.pkg)
        except ValueError as e:
            raise _pause("package_invalid", f"{original_code.FILE} can't be read: {e}", place="original_code")
        confirmed = {x.target_id for x in spec.mappings if (x.confirmed_by or "").strip()} if spec else set()
        curation.freeze_targets(self.pkg)  # the targets as edited now; confirmations given for other targets are cleared
        if spec is None or not any(e.enabled for e in spec.entrypoints):
            code = [r.path for r in self.pkg.load().by_kind("input") if r.reprocrowd.used and r.reprocrowd.role == "code"]
            detail = ("Set up the authors' code: entrypoints and where each target's value is in their outputs." if code else
                      "Add the authors' code to the inputs, then set up its entrypoints and mappings.")
            raise _pause("original_code_setup_required", detail + " The targets are frozen and ready.", place="original_code" if code else "inputs",
                         hint=f"rc original-code discover {self.pkg.id}; rc original-code set {self.pkg.id} SPEC.json (or step 4 in the app); then resume.",
                         code_inputs=code)
        self.stage("mappings")
        spec = original_code.load_spec(self.pkg)
        lost = sorted(x.target_id for x in spec.mappings if x.target_id in confirmed and not (x.confirmed_by or "").strip())
        if lost:
            raise _pause("mapping_review_required", "The targets changed, so the confirmations of these mappings no longer hold; review and confirm "
                         "them again (or leave them unconfirmed, which the verdict reports), then resume.", place="original_code",
                         hint="Confirm mappings in step 5, or rc original-code set with confirmed_by; then resume.", targets=lost)
        unconfirmed = [x.target_id for x in spec.mappings if (x.author == "llm" or x.outputs_seen or x.kind in COMPOUND_KINDS)
                       and not (x.confirmed_by or "").strip()]
        if unconfirmed:
            self.state.warnings.append(f"unconfirmed mappings stay unverified in the verdict: {', '.join(unconfirmed)}")
        job = self.finished_run()
        if job is None:
            ready, detail = isolation_ready()
            if not ready:
                raise _pause("isolation_unavailable", f"The automated workflow runs the authors' code only in a verified OS sandbox. {detail}",
                             place="run", hint="Use the manual run (step 6), where an unconfined run is your explicit choice and the verdict is at most "
                                               "inconclusive.")
            self.stage("consent")
            self.consent()
            job = self.start_job("run", lambda: run.start(self.pkg, runs=2, allow_unconfined=False))
        if job.status in ("cancelled", "interrupted"):
            raise _pause("run_stopped", f"The run {job.id} was {job.status}; no report was written.", status="cancelled" if job.status == "cancelled" else "failed",
                         place="run", job=job.id)
        if job.status != "succeeded" and not (job.result and getattr(job.result, "entrypoints", None)):
            raise _pause("run_failed", f"The run {job.id} ended ({job.status}) before any of the authors' scripts ran" + (f": {job.error}" if job.error else "")
                         + "; no report was written.", status="failed", place="run", job=job.id, error=job.error)
        try:
            self.report(job)  # a finished attempt, even a failed or blocked one, gets its report and verdict
        except ApiError as e:
            raise _pause(e.code, f"The run {job.id} ended ({job.status}), but its report could not be written: {e.message}", status="failed",
                         place=PLACES.get(e.code, "run"), run_job=job.id, run_status=job.status)


PLACES: dict[str, Place] = {
    "exec_restriction_unsupported": "settings", "unknown_profile": "settings", "model_missing": "settings", "model_not_passed": "settings", "effort_missing": "settings", "effort_not_passed": "settings", "script_missing": "script", "nothing_to_script": "actions",
    "unknown_template": "script", "program_not_found": "run", "original_code_blocked": "original_code", "port_unapproved": "original_code",
    "port_stale": "original_code", "patch_stale": "original_code", "staging_collision": "original_code", "isolation_unavailable": "run",
    "llm_call_failed": "settings", "llm_timeout": "settings", "llm_output_invalid": "targets", "results_missing": "run", "job_running": "run",
    "blinding_leak": "codegen", "run_required": "run",
}
