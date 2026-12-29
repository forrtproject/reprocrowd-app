"""Automated workflow: one coordinator that takes a package from its paper and inputs to a local report.

Recreation generates a master script. Computational discovers the authors' scripts and lets an editing assistant
configure and repair them, then checks the extractions after both repeats. Consent to execute or install packages
applies to a single request. Sharing, interpretation and deposits are never automated.

A pass runs in a thread of the process that started it (the service, a script), so a client may disconnect, poll or come
back after a reload. At most one pass runs per package, in any process: the one running it holds the package's
automation slot (locks.automation_slot), claimed before any model is called and released after the pass's last record.
``jobs/automation.json`` (local, not archived) keeps the mode, options, stage, jobs and last outcome or problem. Consent
to run is never stored. A record that says ``running`` while nobody holds the slot (its process stopped) reads as
``interrupted``. Nothing continues without an explicit ``resume``.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from concurrent.futures import Future, ThreadPoolExecutor, as_completed, wait
from contextvars import copy_context
from pathlib import Path
from typing import Callable, Literal

from pydantic import Field

from . import ai_settings, attempts, attestations, codegen, correction, curation, data_preview, deps, discovery, evidence, extraction_stage, figure_check, figures, files, jobs, locks, main_claims, original_code, original_code_agent, original_code_run, papers, passages, recipes, recreation, report, revision, run, scripts, shared_extraction, step_settings
from .curation import Curation, load_frozen, target_set_sha256
from .errors import ApiError, conflict
from . import history, package_provenance, paper_export
from .package import Package, atomic_write, dump_json
from .schemas.attempts import AgentJob
from .schemas.automation import (AutomationOptions, AutomationOutcome, AutomationProblem, AutomationState, MissingOutput, Mode, Place, Stage, Status)
from .schemas.common import now
from .schemas.comparison import CompareSettings
from .schemas.curation import Target
from .schemas.jobs import InstallDepsResult, Job, OriginalCodeAssistResult, RunResult, UnavailableDependency
from .schemas.main_claims import MainClaimsRun
from .schemas.original_code import COMPOUND_KINDS, OriginalCodeSpec

log = logging.getLogger("reprocrowd.automation")

FILE = "jobs/automation.json"
#: Every bump so far only added values, so an older record reads as the current version. A bump that doesn't must change this.
_CURRENT: str = AutomationState.model_fields["schema_version"].default
_OLDER = tuple(str(n) for n in range(1, int(_CURRENT)))
#: The monolithic script templates that recreations were written from before they became targets or Snakemake workflows.
_REMOVED_TEMPLATES = frozenset({"python", "r"})
MAX_ASSISTS = 3
MAX_MAPPING_ROUNDS = 2


class AutomationRequest(AutomationOptions):
    model_config = {"extra": "forbid"}

    action: Literal["start", "resume"] = Field(description="start: a new pass (refused while one is running or paused); resume: continue a paused, "
                                                           "interrupted, failed or cancelled pass")
    mode: Mode = Field(default="full", description="start only. full: up to the local report; review_targets: prepare the targets and stop for review; extraction: save a paper snapshot")
    allow_execution: bool = Field(default=False, description="consent to install missing packages outside the sandbox and run the analysis in this pass (never stored); without it the pass "
                                                             "pauses before the run")
    expected_started_at: datetime | None = Field(default=None, description="resume only: refuse with automation_stale if the current pass has a different started_at")
    expected_updated_at: datetime | None = Field(default=None, description="resume only: refuse with automation_stale if the pass record changed since it was reviewed")


def _same_instant(a: datetime, b: datetime) -> bool:
    if (a.tzinfo is None) != (b.tzinfo is None):
        return False
    return a.astimezone(timezone.utc) == b.astimezone(timezone.utc) if a.tzinfo is not None else a == b


class _Pause(Exception):
    def __init__(self, problem: AutomationProblem, status: Status = "paused"):
        super().__init__(problem.detail)
        self.problem, self.status = problem, status


def _pause(code: str, detail: str, *, place: Place | None = None, hint: str | None = None, status: Status = "paused", **data) -> _Pause:
    return _Pause(AutomationProblem(code=code, detail=detail, place=place, hint=hint, data=data), status)


# ---------- the record ----------

_lock = threading.Lock()
_passes: dict[str, "_Pass"] = {}  # automation slot (its lock file, so every spelling of the folder is one) → the pass this process runs there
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
        record = pkg.read_json(FILE)
        if isinstance(record, dict) and record.get("schema_version") in _OLDER:
            record["schema_version"] = _CURRENT
            # Passes before informed editing never requested it.
            if isinstance(record.setdefault("options", {}), dict):
                record["options"].setdefault("max_revisions", 0)
                # Nor did passes before the selection of passages ask for that.
                record["options"].setdefault("select_passages", False)
        return AutomationState.model_validate(record)
    except (ValueError, ApiError):
        return None


def _save(pkg: Package, state: AutomationState) -> None:
    state.updated_at = datetime.now(timezone.utc)
    pkg.path("jobs").mkdir(exist_ok=True)
    atomic_write(pkg.path(FILE), dump_json(state))


def _key(pkg: Package) -> str:
    return str(locks.automation_slot(pkg.root))


def _elsewhere(pkg: Package) -> bool:
    """Whether another process runs a pass in the package now. Where that can't be told (no lock files), it doesn't."""
    return locks.held_elsewhere(locks.automation_slot(pkg.root))


def _pass_name(state: AutomationState | None) -> str:
    return "the extraction" if state and state.mode == "extraction" else "the Full AI run"


def _running_elsewhere(pkg: Package) -> ApiError:
    return conflict("automation_running", "a Full AI run or an extraction is already running in this package; wait for it, or cancel it where it was started",
                    {"automation": _dump(_load(pkg)), "elsewhere": True})


def status(pkg: Package) -> AutomationState | None:
    """The record as it is now; a pass that says ``running`` but isn't live was interrupted. Writes nothing."""
    with _lock:  # throughout: a pass started by another thread meanwhile would hold the slot here, and so not count as elsewhere
        state = _load(pkg)
        if state is None or state.status != "running" or _key(pkg) in _passes or _elsewhere(pkg):
            return state
        state = _load(pkg)  # its process may have saved the outcome before it let go of the slot
    if state and state.status == "running":
        state.status = "interrupted"
        state.problem = AutomationProblem(code="automation_interrupted", detail=f"The process running {_pass_name(state)} stopped.",
                                          hint="Resume it (rc automation resume) once you have checked the package.")
    return state


def submit(pkg: Package, req: AutomationRequest, *, breaking: bool = False) -> AutomationState:
    """Claim the package for one pass and start it in a thread. Atomic: a second submit while one runs, in this process or
    another, is refused. ``breaking``: naming other profiles may put results out of date."""
    recipes.get(req.actions_recipe, "actions")
    recipes.get(req.targets_recipe, "targets")  # an unknown recipe is refused now, not after the pass has started
    # Match cancel(): provenance initialization re-enters the package lock.
    with pkg.locked(), _lock:
        if _stopping:
            raise ApiError(503, "automation_stopping", "The service is stopping. Start or resume the workflow after it restarts.")
        key = _key(pkg)
        if key in _passes:
            raise conflict("automation_running", f"{_pass_name(_passes[key].state)} is already running in this package", {"automation": _dump(_load(pkg))})
        slot = locks.hold(locks.automation_slot(pkg.root))
        if slot is None:
            raise _running_elsewhere(pkg)
        try:
            return _start(pkg, req, key, slot, breaking)
        except BaseException:
            _passes.pop(key, None)
            slot.release()
            raise


def _start(pkg: Package, req: AutomationRequest, key: str, slot: locks.Held, breaking: bool) -> AutomationState:
    """Under _lock and holding the package's automation slot, so a record that says ``running`` was left by a process that ended."""
    previous = _load(pkg)
    if previous and previous.status == "running":
        previous.status = "interrupted"
    if req.action == "start" and previous and previous.status in ("paused", "interrupted"):
        raise conflict("automation_paused", f"{_pass_name(previous)} is {previous.status} "
                       f"at {previous.stage}; resume it, or explicitly discard its record to start again",
                       {"automation": _dump(previous)})
    if req.action == "resume" and (previous is None or previous.status == "completed"):
        raise conflict("automation_not_resumable", "there is no paused, interrupted, failed or cancelled run to resume",
                       {"automation": _dump(previous)})
    if req.action == "resume":
        if req.expected_started_at is not None and not _same_instant(previous.started_at, req.expected_started_at):
            raise conflict("automation_stale", "The workflow pass changed since you reviewed it. Check its current state before resuming.",
                           {"automation": _dump(previous)})
        if req.expected_updated_at is not None and not _same_instant(previous.updated_at, req.expected_updated_at):
            raise conflict("automation_stale", "The workflow state or options changed since you reviewed it. Check its current state before resuming.",
                           {"automation": _dump(previous)})
    jobs.ensure_idle(pkg)
    if (req.mode if req.action == "start" else previous.mode) == "extraction":
        shared_extraction.refuse_own(pkg)
    track = pkg.load().reprocrowd.track
    t = datetime.now(timezone.utc)  # also identifies the pass across resumes, including rapid restarts
    overrides = req.model_dump(include=set(AutomationOptions.model_fields), exclude_unset=True)
    if req.action == "start":
        state = AutomationState(mode=req.mode, status="running", stage="prerequisites", track=track, started_at=t, updated_at=t,
                                options=AutomationOptions(**overrides))
    else:
        # A consent pause can follow code generation. Its agent still worked without those previews.
        warnings = [w for w in previous.warnings if w.startswith(data_preview.WARNING_PREFIX)]
        state = previous.model_copy(update={"status": "running", "problem": None, "outcome": None, "cancel_requested": False, "warnings": warnings,
                                            "options": previous.options.model_copy(update=overrides)})
        if previous.stage == "review" and previous.problem and previous.problem.code == "targets_review":
            state.review_resumed_at = t  # the explicit resume after the review pause, nothing more
    if state.mode != "extraction" and track != "original_code":  # now, not at the script stage: by then the extractions have been paid for
        if state.options.template is None and req.action == "start" and scripts.current_template(pkg) is None:
            state.options.template = scripts.default_template()  # stored, so it holds and shows from here on
        if req.action == "resume" and "template" not in overrides and previous.options.template in _REMOVED_TEMPLATES:
            # Not translated to another template: that would choose the pass's language for its user.
            raise ApiError(400, "unknown_template", f"This pass was started with the {previous.options.template} script template, "
                                                    "which no longer exists: a recreation is now a targets or Snakemake workflow. "
                                                    "Resume with the template targets or snakemake to write one, or discard the pass "
                                                    "and start a new one.")
        if state.options.template is not None:
            scripts.require_template(state.options.template)
    # The pass keeps these whatever changes meanwhile. The profiles it runs with are the reproduction's; those in the request change them.
    opts = state.options
    opts.llm_profile, opts.llm_model = ai_settings.fix(pkg, "extraction", overrides.get("llm_profile"), overrides.get("llm_model"), breaking=breaking, remakes=False, required=False).choice
    if state.mode != "extraction":
        opts.agent_profile, opts.agent_model = ai_settings.fix(pkg, "coding", overrides.get("agent_profile"), overrides.get("agent_model"), breaking=breaking, remakes=False, required=False).choice
    resumes = req.action == "resume" and (
        previous.status == "interrupted" or bool(previous.problem and previous.problem.code == "execution_consent_required"))
    if state.mode != "extraction":
        package_provenance.begin_auto(pkg, full=state.mode == "full", resumes=resumes, automation_id=state.started_at.isoformat())
    _save(pkg, state)
    p = _Pass(pkg, state, req.allow_execution, key, slot)
    _passes[key] = p
    initial = state.model_copy(deep=True)
    with history.actor_context("automation", automation_id=state.started_at.isoformat()):
        history.note(pkg, "automation_started" if req.action == "start" else "automation_resumed", "package")
        threading.Thread(target=copy_context().run, args=(p.drive,), daemon=True, name=f"automation-{pkg.id}").start()
    return initial


def cancel(pkg: Package, *, expected_started_at: datetime | None = None) -> AutomationState | None:
    """Ask a live pass to stop. A pass that has just finished keeps its record."""
    # The extraction checks this event under the same lock before saving curation.
    with pkg.locked(), _lock:
        p = _passes.get(_key(pkg))
        if p is not None:
            if expected_started_at is not None and not _same_instant(p.state.started_at, expected_started_at):
                return p.state.model_copy(deep=True)
            p.cancelled.set()
            state = p.state
            state.cancel_requested = True
            _save(pkg, state)
            return state.model_copy(deep=True)
    if _elsewhere(pkg):
        if expected_started_at is not None:
            current = _load(pkg)
            if current is not None and not _same_instant(current.started_at, expected_started_at):
                return current
        raise conflict("automation_elsewhere", f"{_pass_name(_load(pkg))} is in another process; cancel it there", {"automation": _dump(_load(pkg))})
    return status(pkg)


def discard(pkg: Package) -> None:
    """Forget a stopped pass without touching workflow artifacts."""
    with _lock:
        if _key(pkg) in _passes:
            raise conflict("automation_running", f"cancel {_pass_name(_passes[_key(pkg)].state)} and let it stop before discarding its record")
        slot = locks.hold(locks.automation_slot(pkg.root))  # held meanwhile: no process starts a pass whose record this would remove
        if slot is None:
            raise _running_elsewhere(pkg)
        try:
            pkg.path(FILE).unlink(missing_ok=True)
        finally:
            slot.release()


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
        if (claims := p.claims) is not None:
            wait([claims], timeout=5)  # its call ends as soon as it sees the cancellation


def running() -> list[tuple[Path, Mode]]:
    """(package folder, mode) of every pass this process runs now."""
    with _lock:
        return [(p.pkg.root, p.state.mode) for p in _passes.values()]


def _dump(state: AutomationState | None) -> dict | None:
    return state.model_dump(mode="json") if state else None


# ---------- one pass ----------


class _Pass:
    def __init__(self, pkg: Package, state: AutomationState, allow_execution: bool, key: str, slot: locks.Held):
        self.pkg, self.state, self.allow_execution = pkg, state, allow_execution
        self.attempted: set[tuple[str, str]] = set()
        self.install_warnings: list[str] = []
        self.refusals: dict[str, str] = {}
        self.figures_tried = False
        self.retry_report = state.stage in ("report", "figures")  # the run is finished
        self.key, self.slot = key, slot  # kept, not looked up again: the folder may be renamed meanwhile
        self.cancelled = threading.Event()
        self.interrupted = False
        self.phase_lock = threading.Lock()
        self.claims: Future[MainClaimsRun] | None = None  # the search for the main claims, running beside the other steps

    def stage(self, stage: Stage, job: str | None = None) -> None:
        with _lock:
            self.state.stage, self.state.job = stage, job
            if job:
                if stage == "correction":
                    # The next run must be fresh even if the agent leaves the script unchanged.
                    self.state.jobs.pop("run", None)
                if stage == "revision":
                    self.state.revision_jobs.append(job)
                self.state.jobs[stage] = job
            _save(self.pkg, self.state)

    def check_cancel(self) -> None:
        if self.cancelled.is_set():
            raise _pause("automation_cancelled", "Cancelled by request.", status="cancelled", hint="Resume it when you are ready (rc automation resume).")

    def drive(self) -> None:
        try:
            if self.state.mode == "extraction":
                self.extraction_only()
            else:
                if self.state.track == "original_code":
                    self.original_code()
                else:
                    self.recreation()
                self.compare_figures()
                self._check_shared_extraction()
            self.state.status, self.state.stage, self.state.job = "completed", "done", None
        except _Pause as p:
            self.state.status, self.state.problem = p.status, p.problem
        except ApiError as e:
            self.state.status = "failed" if e.status >= 500 or e.code == "llm_output_invalid" else "paused"
            if e.code == "llm_call_cancelled":
                self.state.status = "cancelled"
            place = "actions" if e.code == "llm_output_invalid" and self.state.stage == "actions" else PLACES.get(e.code)
            if e.code == "verbatim_overlap" and isinstance(e.details, dict):
                field = e.details.get("file", "").split(" ", 1)[0]
                place = {"Action": "actions", "Input": "inputs"}.get(field, "targets")
            self.state.problem = AutomationProblem(code=e.code, detail=e.message, data=e.details if isinstance(e.details, dict) else
                                                   ({"details": e.details} if e.details is not None else {}), place=place)
        except Exception as e:  # never leave a record that says running
            log.exception("automation in %s failed", self.pkg.id)
            self.state.status = "failed"
            self.state.problem = AutomationProblem(code="internal_error", detail=f"{type(e).__name__}: {e}")
        finally:
            try:
                self.keep_main_claims()  # also of a pass that stops early: they were paid for
            except ApiError:
                pass  # cancelled, as the pass is
            except Exception:  # never leave a record that says running
                log.exception("the main claims of %s were not kept", self.pkg.id)
            with self.pkg.locked(), _lock:  # capture_baseline also needs the package lock
                if self.state.status != "completed" and self.interrupted:
                    self.state.status = "interrupted"
                    self.state.problem = AutomationProblem(code="automation_interrupted", detail=f"The service stopped {_pass_name(self.state)}.",
                                                           hint="Resume it (rc automation resume) once you have checked the package.")
                elif self.cancelled.is_set() and self.state.status in ("paused", "failed"):
                    self.state.status = "cancelled"
                    self.state.problem = AutomationProblem(code="automation_cancelled", detail="The extraction was cancelled." if self.state.mode == "extraction" else "The Full AI run was cancelled.",
                                                           hint="Resume it when you are ready (rc automation resume).")
                try:
                    if self.state.mode != "extraction" and self.state.status in ("completed", "paused"):
                        package_provenance.capture_baseline(self.pkg, automation_id=self.state.started_at.isoformat())
                    history.note(self.pkg, "automation_" + self.state.status, "package")
                    _save(self.pkg, self.state)
                finally:
                    _passes.pop(self.key, None)
                    self.slot.release()  # after the last record: whoever finds the slot free finds the outcome

    # ----- shared steps -----

    def _check_shared_extraction(self) -> None:
        state = shared_extraction.state(self.pkg)
        if state == "unavailable":
            raise _pause("extraction_unavailable", shared_extraction.UNAVAILABLE, place="targets",
                         hint="Restore or re-register the paper's extraction package, then resume.")
        if state == "outdated":
            raise _pause("extraction_outdated", shared_extraction.CHANGED, place="targets",
                         hint="Resume to use the paper's extraction as it is now and go on from there.")

    def start_job(self, stage: Stage, launch: Callable[[], Job]) -> Job:
        self._check_shared_extraction()
        with self.phase_lock:
            self.check_cancel()
            job = launch()
            # Persist the launched job immediately (including revision_jobs) so a crash before wait()
            # cannot reset the consumed revision budget on resume.
            self.stage(stage, job.id)
        return self.wait(stage, job)

    def wait(self, stage: Stage, job: Job) -> Job:
        """Follow exactly the job this pass started until it ended and released the package. No timeout of its own: the job
        has its profile's or the run's."""
        if self.state.job != job.id or self.state.stage != stage:
            self.stage(stage, job.id)
        asked = False
        while True:
            if (rec := jobs.ended(self.pkg, job.id)) is not None:
                return rec
            if self.cancelled.is_set() and not self.interrupted and not asked:
                asked = True
                try:
                    jobs.cancel(self.pkg, job.id)
                except ApiError:
                    pass  # it just ended
            time.sleep(0.2)

    @property
    def asking(self) -> extraction_stage.Asking:
        return extraction_stage.Asking(self.state.options.llm_profile, self.state.options.llm_model, self.cancelled)

    def extraction_only(self) -> None:
        extraction_stage.clear_progress(self.pkg)
        options = extraction_stage.Options(**self.state.options.model_dump(include=set(extraction_stage.Options.model_fields)))
        with self.phase_lock:
            try:
                self.state.warnings.extend(extraction_stage.run_steps(self.pkg, options, self.asking, self.stage))
            except extraction_stage.Stopped as e:
                place = "targets" if e.code == "targets_empty" else "inputs"
                raise _pause(e.code, e.message, place=place, hint=e.hint, **e.details)
            self.stage("snapshot")
            self.check_cancel()
            snap = extraction_stage.take_snapshot(self.pkg)
            self.state.outcome = AutomationOutcome(extraction_snapshot=snap.number, extraction_sha256=snap.sha256,
                                                   target_count=len(snap.targets))

    def extraction(self, kind: Literal["targets", "actions"]) -> str:
        try:
            return extraction_stage.source(self.pkg, self.state.options.extraction, kind)
        except extraction_stage.Stopped as e:
            raise _pause(e.code, e.message, place="inputs", hint=e.hint, **e.details)

    def passages(self, source: str) -> passages.Chosen | None:
        """What the extractions read of the paper; None: all of it."""
        if not self.state.options.select_passages:
            return None
        chosen = extraction_stage.select_passages(self.pkg, source, self.asking)
        if chosen and chosen.warning and chosen.warning not in self.state.warnings:
            self.state.warnings.append(chosen.warning)
        self.check_cancel()
        return chosen

    def _require_items(self, cur: Curation, kind: Literal["targets", "actions"], *, fresh: bool) -> list:
        try:
            items = extraction_stage.require_items(cur, fresh=fresh)
        except extraction_stage.Stopped as e:
            raise _pause(e.code, e.message, place=kind, hint=e.hint, **e.details)
        if kind == "targets" and self.state.track == "original_code":
            paper_export.require_workflow_text(self.pkg, targets=items, bundles=curation.active_bundles(self.pkg, items))
        return items

    def same_results(self, targets: list[Target], *, catch_up: bool = False) -> None:
        """Link the numbers that report the same result, so that the plan and the code compute it once. The workflow goes on without
        links if that fails. ``catch_up``: only if the targets as they are now were never searched, such as after a stop during the search or
        an edit in the review, and there is no script yet: new links would change the plan it was written for."""
        if not self.state.options.link_same_results:
            paper_export.require_workflow_text(self.pkg, targets=targets, bundles=curation.active_bundles(self.pkg, targets))
            return
        warning = extraction_stage.link_same_results(self.pkg, self.asking, catch_up=catch_up, workflow_preflight=True, targets=targets)
        if warning:
            self.state.warnings.append(warning)
        self.check_cancel()

    def start_main_claims(self) -> None:
        """Look for the paper's main claims, once, when the targets are settled: people and the report see which numbers matter most.
        Nothing in the workflow reads them, so the search runs beside the next steps. ``keep_main_claims`` waits for it."""
        if not self.state.options.find_main_claims or self.claims is not None or self.shares_extraction:
            return
        try:
            if not extraction_stage.needs_main_claims(self.pkg):
                return
        except ApiError as e:
            self.state.warnings.append(f"The search for the paper's main claims failed: {e.message}")
            return
        self.pkg.path("llm-calls").mkdir(exist_ok=True)  # a blinded agent's file mask covers only what is there when it starts
        ask, context, claims = self.asking, copy_context(), Future()

        def search() -> None:
            try:
                claims.set_result(context.run(extraction_stage.search_main_claims, self.pkg, ask))
            except BaseException as e:  # noqa: BLE001 - raised again where the pass waits for it
                claims.set_exception(e)

        with self.phase_lock:  # a shutdown either prevents the search or finds it here
            self.check_cancel()
            self.claims = claims
            threading.Thread(target=search, daemon=True, name=f"main-claims-{self.pkg.id}").start()

    def keep_main_claims(self) -> None:
        """Wait for the search and save what it found; the workflow goes on without the claims if it failed. Not before the first attempt
        has run: the file quotes results, and the mask of a blinded agent that already works wouldn't cover it."""
        if self.claims is None:
            return
        try:
            main_claims.keep(self.pkg, self.claims.result(), cancel=self.cancelled)
        except ApiError as e:
            if e.code == "llm_call_cancelled":
                raise
            if e.code != "no_cited_targets":
                self.state.warnings.append(f"The search for the paper's main claims failed: {e.message}")
        finally:
            self.claims = None  # not before: stop_all waits for a search that it finds here

    def open_settings(self) -> None:
        """Find what the paper leaves open in the steps, once, so that the agent can name what it assumes about each. The workflow goes on
        without that if the search fails."""
        if not self.state.options.find_step_settings:
            return
        try:
            found = step_settings.load(self.pkg)
            if found.search is None or found.stale:
                step_settings.find(self.pkg, profile=self.state.options.llm_profile, model=self.state.options.llm_model, cancel=self.cancelled)
        except ApiError as e:
            if e.code == "llm_call_cancelled":
                raise
            self.state.warnings.append(f"The search for what the paper leaves open in each step failed: {e.message}")
        self.check_cancel()

    def fresh_source(self, kind: Literal["targets", "actions"], recipe: str | None) -> str | None:
        """Return the text to read, or None when the other track's targets already filled this step."""
        self.stage(kind)
        self.check_cancel()
        source = self.extraction(kind)
        if kind == "targets" and papers.copy_matching_targets(self.pkg, source, recipe=recipe):
            return None
        return source

    @property
    def shares_extraction(self) -> bool:
        """The targets, links and main claims are the paper's: this check takes them and searches for none itself."""
        return shared_extraction.source_of(self.pkg) is not None or papers.missing_extraction(self.pkg)

    def shared_targets(self) -> list[Target]:
        """The targets of the paper's extraction as it is now, after extracting them if nobody has."""
        self.stage("targets")
        options = extraction_stage.Options(**self.state.options.model_dump(include=set(extraction_stage.Options.model_fields)))
        with self.phase_lock:
            self.check_cancel()
            try:
                for warning in shared_extraction.ensure(self.pkg, options, self.asking):
                    if warning not in self.state.warnings:
                        self.state.warnings.append(warning)
            except extraction_stage.Stopped as e:
                raise _pause(e.code, e.message, place="targets" if e.code == "targets_empty" else "inputs", hint=e.hint, **e.details)
        self.check_cancel()
        targets = self._require_items(Curation(self.pkg, "targets"), "targets", fresh=False)
        if self.state.track != "original_code":  # _require_items checks theirs
            paper_export.require_workflow_text(self.pkg, targets=targets, bundles=curation.active_bundles(self.pkg, targets))
        return targets

    def items(self, kind: Literal["targets", "actions"]) -> list:
        """Extract with an LLM only in a package that never had any, or whose AI settings changed since: a retry, or a set someone emptied
        or disabled, is kept."""
        if kind == "targets" and self.shares_extraction:
            return self.shared_targets()
        cur = Curation(self.pkg, kind)
        old = ai_settings.superseded(self.pkg, kind, self.state.options.llm_profile, self.state.options.llm_model)
        fresh = extraction_stage.is_fresh(cur) or bool(old)
        recipe = self.state.options.targets_recipe if kind == "targets" else self.state.options.actions_recipe
        if fresh:
            source = self.fresh_source(kind, recipe)
            if source is not None:
                with self.phase_lock:
                    self.check_cancel()
                    self.state.warnings.extend(extraction_stage.extract(cur, source, self.passages(source), self.asking, recipe=recipe, replaces=old))
            self.check_cancel()
        elif warning := extraction_stage.kept_targets_warning(cur, recipe):
            self.state.warnings.append(warning)
        if kind == "actions":
            # Hold phase_lock across the deferred linking call so stop_all() waits for it,
            # while releasing pkg.locked() before the LLM call so cancel()/stop_all() are not blocked.
            with self.phase_lock:
                with self.pkg.locked():
                    items = self._require_items(cur, kind, fresh=fresh)
                    has_pending = any(not r.disabled and r.request.get("pending_link") for r in cur.load().llm_runs)
                    if has_pending:
                        targets = [t for t, _ in Curation(self.pkg, "targets").effective()]
                        paper_export.require_workflow_text(self.pkg, targets=targets, actions=items)
                        link_token = cur.link_consistency_token()
                    else:
                        paper_export.require_workflow_text(self.pkg, actions=items)
                        link_token = None
                if has_pending:
                    self.check_cancel()
                    cur.finish_pending_action_links(profile=self.state.options.llm_profile, model=self.state.options.llm_model,
                                                    cancel=self.cancelled, preflight=False, expected_token=link_token)
                    with self.pkg.locked():
                        items = [a for a, _ in cur.effective()]
            return items
        items = self._require_items(cur, kind, fresh=fresh)
        if kind == "targets" and self.state.track != "original_code":
            self.same_results(items, catch_up=not fresh)
        return items

    def targets_and_actions_concurrent(self) -> None:
        """Run fresh targets and actions extractions concurrently in full recreation mode, then link produces."""
        cur_t, cur_a = Curation(self.pkg, "targets"), Curation(self.pkg, "actions")
        source = self.fresh_source("targets", self.state.options.targets_recipe)
        if source is None:
            self.check_cancel()
            targets = self._require_items(cur_t, "targets", fresh=True)
            self.same_results(targets)
            self.stage("review")
            self.review()
            self.items("actions")
            return
        local_cancel = threading.Event()

        class _CancelView:
            def __init__(self, outer: threading.Event, inner: threading.Event):
                self._outer, self._inner = outer, inner

            def is_set(self) -> bool:
                return self._inner.is_set() or self._outer.is_set()

        cancel = _CancelView(self.cancelled, local_cancel)
        opts = self.state.options
        action_ctx = {
            "inputs": cur_a._inputs_listing(),
            "targets": "(targets are being extracted concurrently; leave produces empty and they will be linked afterwards)",
        }

        def run_targets():
            return passages.read(cur_t, source, chosen, profile=opts.llm_profile, model=opts.llm_model, cancel=cancel, recipe=opts.targets_recipe)

        def run_actions():
            return passages.read(cur_a, source, chosen, profile=opts.llm_profile, model=opts.llm_model, cancel=cancel, context=action_ctx,
                                 recipe=opts.actions_recipe)

        def keep_targets(res) -> list:
            cur_t._save_run(res[0], source, res[0].scope, res[1], self.cancelled)
            self.state.warnings.extend(res[2])
            self.check_cancel()
            targets = self._require_items(cur_t, "targets", fresh=True)
            self.same_results(targets)  # needs only the targets, so it runs beside the actions; also if those fail: these targets are kept
            return targets

        with self.phase_lock:
            self.check_cancel()
            chosen = self.passages(source)
            with ThreadPoolExecutor(max_workers=2) as pool:
                ft = pool.submit(copy_context().run, run_targets)
                fa = pool.submit(copy_context().run, run_actions)
                targets = a_res = None
                t_err = a_err = None
                for fut in as_completed((ft, fa)):
                    try:
                        res = fut.result()
                        if fut is ft:
                            targets = keep_targets(res)
                        else:
                            a_res = res
                    except BaseException as exc:
                        if fut is ft:
                            t_err = exc
                        else:
                            a_err = exc
                        local_cancel.set()
            if t_err is not None and a_err is not None:
                t_cancel = isinstance(t_err, ApiError) and t_err.code == "llm_call_cancelled"
                a_cancel = isinstance(a_err, ApiError) and a_err.code == "llm_call_cancelled"
                if t_cancel and not a_cancel:
                    self.stage("actions")
                    raise a_err
                raise t_err
            if t_err is not None:
                raise t_err
            assert targets is not None
            self.stage("actions")
            if a_err is not None:
                raise a_err
            assert a_res is not None
            try:
                linked = curation.link_actions_to_targets(
                    self.pkg, source, a_res[0], targets, profile=opts.llm_profile, model=opts.llm_model, cancel=self.cancelled,
                )
            except ApiError as exc:
                if exc.code == "verbatim_overlap":
                    cur_a._save_run(a_res[0], source, a_res[0].scope, a_res[1], self.cancelled, pending_link=True)
                raise
            cur_a._save_run(linked, source, linked.scope, a_res[1], self.cancelled)
        self.check_cancel()
        self._require_items(cur_a, "actions", fresh=True)

    def review(self) -> None:
        if self.state.mode == "review_targets" and self.state.review_resumed_at is None:
            raise _pause("targets_review", "The targets are ready for your review. Edit, disable or add targets, then resume; "
                         "the edited targets are used from here on.", place="targets",
                         hint=f"Review: rc target list {self.pkg.id}; then rc automation resume {self.pkg.id}")

    def consent(self) -> deps.Missing:
        """Asks for consent to run (and to install what the scripts need first); returns what is to be installed."""
        need = deps.missing(self.pkg)
        if not self.allow_execution:
            limit = self.state.options.max_revisions
            informed = (f"The agent may use reported values and any comparison to revise the analysis, including repairs to a failed run. This pass allows at most {limit} "
                        f"revision{'s' if limit != 1 else ''} in total. "
                        "The workflow applies these revisions without human review. " if limit else "")
            what = ("the authors' code twice per attempt, including AI repairs and translations without human review. "
                    "This may install further dependencies outside the sandbox. Without OS isolation, staged code can read other files"
                    if self.state.track == "original_code" else
                    f"the generated analysis twice. The agent may make one blinded correction. {informed}"
                    "Each change can install new dependencies outside the sandbox and repeat both runs")
            names = [*need.install["r"], *need.install["python"]]
            install = (f"install the {'package' if len(names) == 1 else 'packages'} the scripts need and this computer doesn't have "
                       f"({', '.join(names)}; downloaded, outside the sandbox), then " if names else "")
            raise _pause("execution_consent_required", f"Ready to {install}run {what} on this computer. Starting it needs your explicit consent.",
                         place="run", hint=f"Resume with consent: rc automation resume {self.pkg.id} --allow-execution", packages=need.install)
        return need

    def dependencies(self, scan: deps.Missing) -> None:
        """Install what the scripts need and this computer doesn't have, where the setting says (by default the package's own
        library). A package that can't be installed is a warning, not a stop: the run shows whether it was needed."""
        self.unavailable(scan.unavailable)  # also when nothing can be installed: a language without its runtime
        need = {lang: [n for n in names if (lang, n) not in self.attempted] for lang, names in scan.install.items()}
        if not any(need.values()):
            return
        self.attempted.update((lang, n) for lang, names in need.items() for n in names)
        # exactly what the consent named, not a new scan that could have grown since
        job = self.start_job("dependencies", lambda: deps.start(self.pkg, r=need["r"], python=need["python"]))
        self.check_cancel()
        if not deps.installer_worked(job):
            raise _pause("dependency_install_failed", f"Installing the packages the scripts need ({job.id}) ended with status {job.status}"
                         + (f": {job.error}" if job.error else "") + ".", status="failed", place="run", job=job.id,
                         hint=f"Look at its log (rc job log {self.pkg.id} {job.id}), then resume.")
        res = job.result
        if isinstance(res, InstallDepsResult):
            for lang, packages in res.installed.items():
                self.state.installed_packages.setdefault(lang, {}).update(packages)
            self.unavailable(res.unavailable)

    def unavailable(self, packages: list[UnavailableDependency]) -> None:
        if packages:
            warning = "could not install " + "; ".join(f"{u.package} ({u.reason})" for u in packages)
            if warning not in self.install_warnings:
                self.state.warnings.append(warning)
                self.install_warnings.append(warning)

    def finished_run(self) -> Job | None:
        """Reuse a completed attempt only while its inputs and outputs still match."""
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
        if self.state.track != "original_code":
            det = latest.result.determinism
            if not latest.result.results_file or latest.result.output_errors or (det and det.invalid_runs):
                return None
        ev = evidence.get(self.pkg)
        return latest if ev.results_match_run and ev.stale_reason is None and not ev.stale and not ev.added_since_run else None

    def original_figures(self) -> None:
        """Get the original figures the package doesn't have yet, for the report to show next to the reproduced ones. They
        show results, so only once the first attempt is frozen. Without them the report is still complete: a warning."""
        if self.figures_tried:
            return
        self.figures_tried = True
        wanted = {t.id for t, _ in Curation(self.pkg, "targets").effective() if t.type == "figure"}
        wanted -= {f["target"] for f in figures.listing(self.pkg)}
        if self.state.track == "original_code":  # a comparison with the paper itself would no longer hold with an image to compare
            wanted -= {a.target_id for a in attestations.load(self.pkg).figures}
        if not wanted:
            return
        attempts.reveal(self.pkg, "report")
        try:
            failed = [f for f in figures.crop_all(self.pkg, only=wanted, stop=self.cancelled.is_set) if not f["ok"]]
        except Exception as e:  # noqa: BLE001 - never a reason to withhold the report
            log.warning("no original figures for %s", self.pkg.id, exc_info=True)
            failed = [{"target": ", ".join(sorted(wanted)), "error": getattr(e, "message", str(e))}]
        if failed:
            self.state.warnings.append("Could not get the original figures of " + "; ".join(f"{f['target']} ({f['error']})" for f in failed))

    def report(self, run_job: Job) -> dict[str, int]:
        self.check_cancel()
        self.stage("report")
        self.original_figures()
        self.keep_main_claims()
        self.check_cancel()
        self._check_shared_extraction()
        out = report.write_report(self.pkg, CompareSettings())
        outcome = AutomationOutcome(report=out["path"], run_job=run_job.id, run_status=run_job.status, matched=out.get("matched"),
                                    reproduced=out.get("reproduced"), package_status=out.get("package_status"), claim_counts=out.get("claim_counts"),
                                    judged_by=out.get("judged_by"), headline=out.get("headline"))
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
        if (summary := out.get("attempts")) and summary.revisions:
            outcome.headline = summary.headline
        self.state.outcome = outcome
        return out.get("summary", {})

    def compare_figures(self) -> None:
        """If asked for: a model's advice on the figures, once the report is written. It changes neither, and without it the pass is as complete."""
        opts = self.state.options
        if not opts.compare_figures or not any(t.type == "figure" for t, _ in Curation(self.pkg, "targets").effective()):
            return
        self.check_cancel()
        self.stage("figures")
        try:
            skipped = figure_check.compare(self.pkg, profile=opts.llm_profile, model=opts.llm_model, cancel=self.cancelled, in_workflow=True).skipped
            self.check_cancel()
        except _Pause:
            raise
        except Exception as e:  # noqa: BLE001 - never a reason to fail a pass that has its report
            self.check_cancel()
            log.warning("no figure comparison for %s", self.pkg.id, exc_info=True)
            self.state.warnings.append(f"The figures could not be compared ({getattr(e, 'message', str(e))}).")
            return
        if skipped:
            self.state.warnings.append("Figures not compared: " + "; ".join(f"{s.target} ({s.reason})" for s in skipped))

    # ----- track B: recreation -----

    def recreation(self) -> None:
        m = self.pkg.load()
        if not any(recreation.selected(self.pkg, r) and r.reprocrowd.role == "data" for r in m.by_kind("input")):
            raise _pause("inputs_missing", "Add the study's data (inputs used with role data) before the analysis can be recreated.", place="inputs",
                         hint=f"rc input add {self.pkg.id} DATA_FILE")
        if self.state.mode == "full" and not self.shares_extraction and extraction_stage.is_fresh(Curation(self.pkg, "targets")) and extraction_stage.is_fresh(Curation(self.pkg, "actions")):
            self.targets_and_actions_concurrent()
        else:
            self.items("targets")
            self.stage("review")
            self.review()
            self.items("actions")
        self.start_main_claims()
        tpl = self.script()
        try:
            job = self.recreation_attempt(tpl)
        except _Pause as exc:
            # An unsuccessful correction can leave a partial edit. Never run it. Use the last failed analysis as evidence.
            if (not self.state.options.max_revisions or self.state.stage != "correction"
                    or exc.problem.code not in ("codegen_failed", "todo_remaining")):
                raise
            job = evidence.latest_run(self.pkg)
            if not job or not self.run_problem(job):
                raise
            self.state.warnings.append(exc.problem.detail)
        # On resume, recover both the budget and any feedback still owed to the editor.
        for jid in self.state.revision_jobs:
            result = jobs.load(self.pkg, jid).result
            if result and result.type == "codegen" and result.revision_refusal:
                self.refusals[jid] = result.revision_refusal
        counts, failure = self.recreation_report(job)
        while self.needs_revision(counts):
            feedback = self.refusals.get(self.state.jobs.get("revision", ""))
            refused = self.code(tpl, revise=job, refusal=feedback)
            if refused:
                self.refusals[self.state.jobs["revision"]] = refused
                self.check_cancel()
                continue  # same run and evidence, no new report or attempt
            applied = any(j.job == self.state.jobs["revision"] for j in attempts.load(self.pkg).attempts[-1].agent_jobs)
            if applied:
                self.state.outcome = None  # the previous report no longer describes the script
            self.check_cancel()
            if not applied:
                break  # the editor found no defensible change
            job = self.recreation_run(tpl)
            counts, failure = self.recreation_report(job)
        self.state.warnings.extend(self.refusals.values())
        if failure:
            failure.problem.code = "run_failed"
            failure.problem.detail += " Informed revisions were tried, but the analysis still has no valid run."
            raise failure
        if self.refusals:
            report.refresh_html(self.pkg)  # disclose refusals even when the editor left the last valid run unchanged

    def recreation_report(self, job: Job) -> tuple[dict[str, int] | None, _Pause | None]:
        """Only report a valid run. A failed one can inform an edit but has no target statuses to compare."""
        self.check_cancel()
        failure = self.run_problem(job)
        if not failure:
            return self.report(job), None
        if not self.state.options.max_revisions or not isinstance(job.result, RunResult) or job.status in ("cancelled", "interrupted"):
            raise failure
        attempts.reveal(self.pkg, "revision_opened")
        return None, failure

    def recreation_attempt(self, tpl: scripts.Template) -> Job:
        self.code(tpl)
        # A stop before launching the correction keeps the original run and its diagnostics.
        job = evidence.latest_run(self.pkg) if "run" in self.state.jobs else None
        # A failed run frozen for an editor can be resumed without rerunning it. An applied edit awaits a fresh pair.
        if (job and self.state.options.max_revisions and job.id == self.state.jobs["run"]
                and isinstance(job.result, RunResult) and attempts.run_status(job.status, job.result) != "succeeded"):
            history = attempts.load(self.pkg)
            if history and history.attempts and history.attempts[0].frozen:
                last = history.attempts[-1]
                if last.runs and last.runs[-1].job == job.id:
                    return job
        feedback = self.correction_feedback(job)
        if not feedback and (job is None or self.finished_run() is None):
            job = self.recreation_run(tpl)
            feedback = self.correction_feedback(job)
        if feedback:
            try:
                self.code(tpl, correction=feedback)
            except ApiError as exc:
                if exc.code != "blinding_leak" or attempts.stage(self.pkg) != "first":
                    raise
                self.state.warnings.append("Skipped the correction because the agent could see a withheld value.")
            else:
                job = self.recreation_run(tpl)
        return job

    def needs_revision(self, counts: dict[str, int] | None) -> bool:
        """Every launched editor job uses one slot, including jobs before a resume."""
        if self.state.track != "recreation" or len(self.state.revision_jobs) >= self.state.options.max_revisions:
            return False
        if counts is not None and not any(counts.get(status) for status in revision.REVIEW_STATUSES):
            return False
        if not self.state.revision_jobs:
            return True
        history = attempts.load(self.pkg).attempts
        applied = {j.job for a in history for j in a.agent_jobs if j.job in self.state.revision_jobs}
        if len(self.state.revision_jobs) >= 2 and all(j in self.refusals for j in self.state.revision_jobs[-2:]):
            return False  # the retry was also refused
        last = self.state.revision_jobs[-1]
        if last not in applied:
            return jobs.load(self.pkg, last).status != "succeeded"  # retry a failed or cancelled editor, never a no-op
        if counts is None:  # no comparison for failed runs, so unchanged statuses cannot stop a repair
            return True
        before, after = history[-2].outcome, history[-1].outcome
        return not before or not after or before.statuses != after.statuses

    @staticmethod
    def run_problem(job: Job) -> _Pause | None:
        if job.status != "succeeded":
            hints = [h.model_dump() for h in (job.result.failure_hints if job.result and job.result.type == "run" else [])]
            return _pause("run_failed", f"The analysis run {job.id} ended with status {job.status}" + (f": {job.error}" if job.error else "") + ".",
                         status="failed", place="run",
                         hint="Look at the run log and the hints. Fix the script and run it yourself (step 6): Full AI doesn't run code edited by hand.", job=job.id, failure_hints=hints)
        res = job.result
        det = res.determinism if res and res.type == "run" else None
        if det and det.invalid_runs:
            names = " and ".join(f"run {n}" for n in det.invalid_runs)
            run2 = (res.output_errors or [run.NO_RESULTS]) if 2 in det.invalid_runs else []
            return _pause("outputs_invalid", f"{names[0].upper()}{names[1:]} of the repeated analysis did not record a valid outputs/results.json.",
                         status="failed", place="run", job=job.id, runs=det.invalid_runs,
                         errors=[f"run 1: {e}" for e in det.run1_output_errors or []] + [f"run 2: {e}" for e in run2])
        if not res or res.type != "run" or not res.results_file:
            return _pause("outputs_invalid", "The run did not record a valid outputs/results.json.", status="failed", place="run", job=job.id)
        if res.output_errors:
            return _pause("outputs_invalid", "outputs/results.json doesn't match the targets.", status="failed", place="run", job=job.id, errors=res.output_errors)
        return None

    def recreation_run(self, tpl: scripts.Template) -> Job:
        self.stage("consent")
        self.dependencies(self.consent())

        def launch() -> Job:
            with self.pkg.locked():
                missing, targets_changed, plan_changed = self.template_drift(tpl)
                if missing or targets_changed or plan_changed or scripts.current_template(self.pkg) != tpl:
                    raise _pause("script_stale", "The targets or analysis plan changed during code generation, or template files are missing. "
                                 "Review the script before running.", place="script", missing=missing,
                                 targets_changed=targets_changed, plan_changed=plan_changed)
                # Verify authorship on every recreation run (initial, blinded correction, and informed revision):
                # hand edits during dependency checks raise script_modified; reversion to bare template pauses here.
                if self.script_author() is None:
                    raise _pause("script_modified", "The analysis script was replaced by the template. Resume to implement it.", place="script")
                return run.start(self.pkg, runs=2, revision_jobs=self.state.revision_jobs)

        return self.start_job("run", launch)

    def correction_feedback(self, job: Job | None) -> str | None:
        """Only correct this workflow's own unedited implementation, once, before the first reveal."""
        started = self.state.jobs
        if not job or started.get("run") != job.id or "correction" in started or not isinstance(job.result, RunResult):
            return None
        history = attempts.load(self.pkg)
        if not history or not history.attempts or history.attempts[0].frozen:
            return None
        agents = [j for j in history.attempts[0].agent_jobs if j.status != "not_started"]
        if not agents or agents[-1].job != started.get("codegen") or agents[-1].status != "succeeded":
            return None
        if any(attempts.is_correction(j) or j.blinding.status == "not_blinded" for j in agents):
            return None
        snapshot = job.result.snapshot
        if not snapshot or agents[-1].scripts_after != attempts.scripts(snapshot) or evidence.snapshot(self.pkg) != evidence.launched_from("recreation", snapshot):
            return None
        if evidence.digest(self.pkg, run.RESULTS) != job.result.results_sha256:
            return None
        return correction.feedback(self.pkg, job, {t.id for t in run.frozen_targets(self.pkg)})

    def script(self) -> scripts.Template:
        self.stage("script")
        tpl = scripts.current_template(self.pkg)
        if tpl is None:
            # A pass stores its template when it starts; one from before that gets this computer's default.
            scripts.write(self.pkg, self.state.options.template or scripts.default_template(), "refuse")
            return scripts.current_template(self.pkg)
        if (requested := self.state.options.template) and requested != tpl.id:
            self.state.warnings.append(f"kept the existing {tpl.id} script; template {requested} applies only to a new script")
        missing, stale_targets, stale_plan = self.template_drift(tpl)
        # All of it an agent's, and that or what it was written for made with other AI settings.
        again = (self.code_superseded() or ai_settings.replanned(self.pkg, self.state.options.llm_profile, self.state.options.llm_model)) and self.script_author() is not None
        if not (missing or stale_targets or stale_plan or again):
            return tpl
        try:  # files nobody edited are simply rendered again; edited ones are never kept or overwritten silently
            scripts.write(self.pkg, tpl.id, "overwrite" if again else "refuse")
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

    def check_finished_edit(self, tpl: scripts.Template, stage: Literal["correction", "revision"]) -> None:
        if scripts.todo_status(self.pkg, tpl).remaining:
            if self.state.options.max_revisions:
                self.stage(stage)
            raise _pause("todo_remaining", f"The {stage} left unimplemented steps.", status="failed", place="codegen",
                         hint="Finish the script yourself and run it in step 6: Full AI doesn't run code edited by hand.")

    def code(self, tpl: scripts.Template, *, correction: str | None = None, revise: Job | None = None, refusal: str | None = None) -> str | None:
        if correction is None and revise is None and (author := self.script_author()) is not None:
            if author.job in self.state.revision_jobs:
                # Keep this pass's original codegen and correction history, but check all template files on resume.
                self.check_finished_edit(tpl, "revision")
                return
            # Agent work, possibly from an earlier pass: this pass continues from that job, so its correction rules apply.
            with _lock:
                if attempts.is_correction(author):
                    self.state.jobs["correction"] = author.job
                else:
                    self.state.jobs["codegen"] = author.job
                    self.state.jobs.pop("correction", None)  # one before this job corrected other code
            if attempts.is_correction(author):
                if author.status != "succeeded":
                    self.stage("correction", author.job)
                    raise self.correction_failed(jobs.load(self.pkg, author.job))
                self.check_finished_edit(tpl, "correction")
                return
            if author.status == "succeeded" and not scripts.todo_status(self.pkg, tpl).remaining and not self.code_superseded():
                return
            # a failed or unfinished job: the agent goes on from its own work
        stage = "revision" if revise else "correction" if correction is not None else "codegen"
        if stage == "codegen":
            self.open_settings()
        self.stage(stage)

        def launch() -> Job:
            # Keep the stage check and launch together. A concurrent reveal must never turn a correction into a revision.
            with self.pkg.locked():
                opts = self.state.options
                return codegen.start(self.pkg, profile=opts.agent_profile, allow_exec=False, instructions="",
                                     model=opts.agent_model, correction=correction, preview_warnings=self.state.warnings, revise=revise, refusal=refusal)

        try:
            job = self.start_job(stage, launch)
        except ApiError as e:
            if e.code == "exec_restriction_unsupported":
                raise _pause(e.code, e.message, place="settings", hint="Choose an agent profile that can run editing-only (Claude Code, Codex or "
                             "OpenCode presets), or implement the script yourself (step 5) and resume.")
            if e.code in ("model_missing", "model_not_passed", "effort_missing", "effort_not_passed"):
                raise _pause(e.code, e.message, place="settings", hint="Set the agent profile's model and effort level and make its arguments pass {model} and {effort}, then resume.")
            raise
        left = scripts.todo_status(self.pkg, tpl).remaining
        if job.status != "succeeded":
            if revise and job.result and job.result.type == "codegen" and job.result.revision_refusal:
                return job.result.revision_refusal
            if correction is not None:
                raise self.correction_failed(job)
            raise _pause("codegen_failed", f"Code generation {job.id} ended with status {job.status}" + (f": {job.error}" if job.error else "") + ".",
                         status="failed", place="codegen", hint="Look at its log (step 5); resume to try again.", job=job.id)
        if missing := self.missing_template_files(tpl):
            raise _pause("script_missing", "Code generation removed files required by the master-script template.", status="failed",
                         place="script", job=job.id, missing=missing)
        if left:
            raise _pause("todo_remaining", f"The coding agent left {left} TODO(LLM): marker(s); the analysis is not run with unimplemented steps.",
                         status="failed", place="codegen", hint="The agent will not retry. Finish the script yourself and run it in step 6: Full AI doesn't run code edited by hand." if correction else
                         "Resume to let the agent try again, or implement them yourself and run the analysis in step 6.",
                         job=job.id, remaining=left)

    def code_superseded(self) -> bool:
        """An agent worked on the code with other AI settings than this pass has."""
        return bool(ai_settings.superseded(self.pkg, "coding", self.state.options.agent_profile, self.state.options.agent_model))

    def script_author(self) -> AgentJob | None:
        """Who wrote the analysis code: None while the template is as rendered, else the coding agent job whose output it is,
        byte for byte. The workflow is automatic only as long as nobody else wrote any of it, so code that matches neither
        (edited by hand or by an agent following someone's own instructions) is neither run nor overwritten."""
        files.sync(self.pkg)  # a file nobody registered yet is code too: the run's own sync would add it
        code = attempts.scripts(evidence.snapshot(self.pkg))
        if scripts.as_rendered(self.pkg, code):
            return None
        history = attempts.load(self.pkg)
        ended = [j for a in history.attempts for j in a.agent_jobs if j.status not in (None, "not_started")] if history else []
        if ended and ended[-1].scripts_after == code and not jobs.load(self.pkg, ended[-1].job).request.get("instructions"):
            return ended[-1]
        raise _pause("script_modified", "The analysis code is neither the generated template nor what a coding agent of this workflow "
                     "wrote: it was edited since. Full AI runs only code it produced, so it neither runs nor overwrites it.",
                     place="script", hint="Run the edited code yourself (step 6), or undo the edits (or regenerate the script in step 5) "
                     "and resume.")

    @staticmethod
    def correction_failed(job: Job) -> _Pause:
        return _pause("codegen_failed", f"The correction job {job.id} ended with status {job.status}.",
                      status="failed", place="codegen", job=job.id,
                      hint="Review the job log. The agent will not retry. Finish the script yourself and run it in step 6: Full AI doesn't run code edited by hand.")

    # ----- Computational check -----

    def original_code(self) -> None:
        self.items("targets")
        self.stage("review")
        self.review()
        self.start_main_claims()
        self.stage("setup")
        try:
            spec = original_code.load_spec(self.pkg)
        except ValueError as e:
            raise _pause("package_invalid", f"{original_code.FILE} can't be read: {e}", place="original_code")
        confirmed = {x.target_id for x in spec.mappings if x.confirmed_by} if spec else set()
        targets = {t.id: t for t in curation.freeze_targets(self.pkg).results}
        self.stage("mappings")
        spec = original_code.load_spec(self.pkg)
        lost = sorted(x.target_id for x in spec.mappings if x.target_id in confirmed and not x.confirmed_by) if spec else []
        if lost:
            raise _pause("mapping_review_required", "The targets changed, so the confirmations of these mappings no longer hold.",
                         place="original_code", hint="Review the mappings in step 5 or resume with unconfirmed mappings.", targets=lost)
        job = self.finished_run() if self.retry_report else None
        if job is None:
            self.stage("consent")
            self.dependencies(self.consent())
            job = self.computational_run(spec, targets)
        spec = original_code.get_spec(self.pkg)
        unconfirmed = [x.target_id for x in spec.mappings if (x.author == "llm" or x.outputs_seen or x.kind in COMPOUND_KINDS)
                       and not (x.confirmed_by or "").strip()]
        if unconfirmed:
            self.state.warnings.append(f"{len(unconfirmed)} mappings remain unconfirmed by a person.")
        if job.request.get("code_context") == "staged":
            self.state.warnings.append("The Computational check ran in a staged copy without OS isolation. Other files on this computer remained readable.")
        try:
            self.report(job)  # a finished attempt, even a failed or blocked one, gets its report and verdict
        except ApiError as e:
            raise _pause(e.code, f"The run {job.id} ended ({job.status}), but its report could not be written: {e.message}", status="failed",
                         place=PLACES.get(e.code, "run"), run_job=job.id, run_status=job.status)

    def computational_run(self, spec: OriginalCodeSpec | None, targets: dict[str, Target]) -> Job:
        self.stage("setup")
        scan = discovery.discover(self.pkg)
        if not (scan.executable_entrypoints or scan.unsupported_language_files or (spec and spec.entrypoints)):
            raise _pause("original_code_setup_required", "Add the authors' scripts or syntax to the inputs.", place="inputs")
        translate = set(discovery.translation_candidates(scan))
        native = [e for e in scan.executable_entrypoints if e.path not in translate]
        if spec is None:
            # Give unavailable native runners the same starting point as syntax with no runner.
            spec = original_code.save_spec(self.pkg, OriginalCodeSpec(
                source_bundle={}, author_root=scan.author_root_candidates[0], entrypoints=native,
                quarantine_preexisting=scan.preexisting_outputs))
        else:
            # Respect a person's disabled scripts when filling in the pipeline.
            staged = original_code.staging_map(self.pkg, spec)
            disabled = {original_code.resolve_script(staged, e) for e in spec.entrypoints if not e.enabled}
            native = [e for e in native if e.path not in disabled]
        enabled = [e for e in spec.entrypoints if e.enabled]
        unmapped = targets.keys() - {m.target_id for m in spec.mappings}
        untranslated = translate - {e.ported_from for e in enabled}
        # When runnable native scripts exist and >= PARALLEL_MAPPING_MIN_TARGETS targets are unmapped, run the
        # scripts first so the parallel batched mapper can inspect real artifacts instead of guessing blindly.
        need_setup = self.code_superseded() or not enabled or bool(untranslated) or (bool(unmapped) and len(unmapped) < original_code_agent.PARALLEL_MAPPING_MIN_TARGETS)
        feedback = original_code_agent.RunFeedback()
        setup_rounds = mapping_rounds = 0
        parallel_mapped = False
        fallback = {}
        while True:
            reuse = feedback.job if feedback.mapping_only else None
            if feedback.job and not reuse and setup_rounds >= MAX_ASSISTS:
                # Retry once in clean workspaces. Never use a partial file left by a failed producer.
                prior = feedback.job
                if fallback or prior.result.snapshot != evidence.snapshot(self.pkg):
                    break
                fallback = dict.fromkeys(feedback.failed_preparation, prior.id)
                if not fallback:
                    break
                self.state.warnings.append(
                    "Preparation failed. Retrying in fresh workspaces. An analysis can use the authors’ supplied copies "
                    "only if they include every file it needs from the failed script.")
            elif need_setup or feedback.job:
                feedback.unavailable = self.install_warnings
                opts = self.state.options
                assistant = self.start_job("mappings" if reuse else "setup", lambda: original_code_agent.start(
                    self.pkg, profile=opts.agent_profile, model=opts.agent_model, feedback=feedback, preview_warnings=self.state.warnings))
                if reuse:
                    mapping_rounds += 1
                else:
                    setup_rounds += 1
                self.check_cancel()
                if assistant.status != "succeeded" or not isinstance(assistant.result, OriginalCodeAssistResult):
                    if reuse and assistant.status != "interrupted" and reuse.result.snapshot == evidence.snapshot(self.pkg):
                        self.state.warnings.append(f"Mapping assistant {assistant.id} failed. The last successful run was kept.")
                        break
                    raise _pause("original_code_blocked", f"Setup assistant {assistant.id} {assistant.status}: {assistant.error or 'see its log'}",
                                 place="original_code", status="failed", job=assistant.id)
                feedback.rejected = assistant.result.rejected
                self.state.warnings.extend(feedback.rejected)
                spec = original_code.get_spec(self.pkg)
                staged = original_code.staging_map(self.pkg, spec)
                if not any(e.enabled and original_code.resolve_script(staged, e) not in translate for e in spec.entrypoints):
                    reason = next((b.detail for b in spec.suggested_blockers if b.code == "unsupported_language" and b.detail.strip()), None)
                    if not reuse and not reason and setup_rounds < MAX_ASSISTS:
                        feedback.failures.append("No enabled entrypoint. Translate the script or explain why translation failed.")
                        continue
                    raise _pause("original_code_blocked", reason or "The assistant could not configure a runnable script.",
                                 place="original_code", job=assistant.id)
                # A suggestion alone does not change the launch basis. Keep the existing evidence.
                if feedback.job and isinstance(feedback.job.result, RunResult) and feedback.job.result.snapshot == evidence.snapshot(self.pkg):
                    if feedback.rejected and (mapping_rounds < MAX_MAPPING_ROUNDS if reuse else setup_rounds < MAX_ASSISTS):
                        continue
                    self.state.warnings.append("The setup assistant made no further changes. Some scripts or extractions remain unresolved.")
                    if not reuse:
                        setup_rounds = MAX_ASSISTS
                        continue
                    break
            if not reuse:
                parallel_mapped = False
                spec = original_code.save_spec(self.pkg, spec, available=native, failed=fallback)
                self.dependencies(self.consent())
            job = self.start_job("run", lambda: original_code_run.start(self.pkg, runs=2, automated=True, reuse=reuse))
            if job.status in ("cancelled", "interrupted"):
                raise _pause("run_stopped", f"The run {job.id} was {job.status}. No report was written.",
                             status="cancelled" if job.status == "cancelled" else "failed", place="run", job=job.id)
            if reuse and job.status != "succeeded":
                raise _pause("run_failed", f"Could not extract again from {reuse.id}. {job.error or 'See the job log.'}",
                             status="failed", place="run", job=job.id, error=job.error)
            if not isinstance(job.result, RunResult) or not job.result.entrypoints:
                raise _pause("run_failed", f"The run {job.id} ended ({job.status}) before any author scripts ran. {job.error or ''}",
                             status="failed", place="run", job=job.id, error=job.error)
            current = original_code_agent.run_feedback(self.pkg, job, targets)
            current.rejected = feedback.rejected
            current.ai_ports = feedback.ai_ports
            feedback = current
            if not current.mapping_only and job.status == "succeeded" and setup_rounds >= MAX_ASSISTS and not current.failed_preparation:
                # Optional scripts may still have failed. Give the surviving outputs their own mapping budget.
                if not reuse:
                    self.state.warnings.append("A script still failed after the setup assistant reached its limit.")
                current.mapping_only = True
            if current.mapping_only:
                if not current.unread and not (original_code_agent.direction_rejected(current.rejected)
                                               and mapping_rounds < MAX_MAPPING_ROUNDS):
                    return job
                if len(current.unread) >= original_code_agent.PARALLEL_MAPPING_MIN_TARGETS and not parallel_mapped:
                    parallel_mapped = True
                    self.stage("mappings")
                    opts = self.state.options
                    with self.phase_lock:
                        self.check_cancel()
                        pm = original_code_agent.map_targets_parallel(
                            self.pkg, job, targets, unread=current.unread, failures=current.failures,
                            profile=opts.llm_profile, model=opts.llm_model, cancel=self.cancelled,
                        )
                    self.check_cancel()
                    if pm.rejected:
                        current.rejected = [*current.rejected, *pm.rejected]
                        self.state.warnings.extend(pm.rejected)
                    if pm.admitted:
                        reextracted = self.start_job("run", lambda: original_code_run.start(self.pkg, runs=2, automated=True, reuse=job))
                        if reextracted.status in ("cancelled", "interrupted"):
                            raise _pause("run_stopped", f"The run {reextracted.id} was {reextracted.status}. No report was written.",
                                         status="cancelled" if reextracted.status == "cancelled" else "failed", place="run", job=reextracted.id)
                        if reextracted.status != "succeeded":
                            raise _pause("run_failed", f"Could not extract again from {job.id}. {reextracted.error or 'See the job log.'}",
                                         status="failed", place="run", job=reextracted.id, error=reextracted.error)
                        job = reextracted
                        updated = original_code_agent.run_feedback(self.pkg, job, targets)
                        updated.rejected = current.rejected
                        updated.ai_ports = current.ai_ports
                        feedback = current = updated
                        if not current.unread and not (original_code_agent.direction_rejected(current.rejected)
                                                       and mapping_rounds < MAX_MAPPING_ROUNDS):
                            return job
                if mapping_rounds >= MAX_MAPPING_ROUNDS:
                    self.state.warnings.append(f"Reached the limit of {MAX_MAPPING_ROUNDS} mapping rounds.")
                    break
            elif not current.failures or setup_rounds >= MAX_ASSISTS:
                if current.failures:
                    self.state.warnings.append(f"Reached the limit of {MAX_ASSISTS} setup assistant calls. Some scripts still failed.")
                    continue
                return job
        if feedback.job.status == "succeeded" and feedback.unread:
            n = len(feedback.unread)
            self.state.warnings.append(f"The code ran, but {n} result{'' if n == 1 else 's'} could not be read from its output.")
        return feedback.job


PLACES: dict[str, Place] = {
    "exec_restriction_unsupported": "settings", "unknown_profile": "settings", "model_missing": "settings", "model_not_passed": "settings", "effort_missing": "settings", "effort_not_passed": "settings", "script_missing": "script", "nothing_to_script": "actions",
    "unknown_template": "script", "program_not_found": "run", "original_code_blocked": "original_code", "port_unapproved": "original_code",
    "port_stale": "original_code", "patch_stale": "original_code", "staging_collision": "original_code", "mapping_stale": "original_code", "isolation_unavailable": "run",
    "extraction_outdated": "targets", "extraction_unavailable": "targets", "llm_call_failed": "settings", "llm_timeout": "settings", "llm_output_invalid": "targets", "results_missing": "run", "job_running": "run",
    "blinding_leak": "codegen", "run_required": "run", "curation_changed": "actions",
}
