"""Where each stage of a package's workflow stands, worked out from what the package records. Nothing here is stored.

What a stage is made from can change after it ran: the paper's extraction, or the AI settings. The stage is then out of date, and so is
every stage below it, however they ended: a failure with what was there before says nothing about what is there now. A later attempt, with
what is there now, counts. ``Basis`` holds that rule for everyone who shows a state: the stages here, a check's status on the paper's page
(``papers``) and the package list (``activity``). Undoing a change makes everything count again.

Lock order: reads the paper's extraction too, so call ``basis`` and ``stages`` before taking the package's lock. A ``Basis`` can be asked
while holding it.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field

from . import ai_settings, automation, curation, extraction_stage, history, jobs, papers, report, shared_extraction
from .errors import ApiError
from .package import Package
from .schemas.ai_settings import Task
from .schemas.automation import AutomationState
from .schemas.automation import Stage as Step
from .schemas.jobs import Job, JobStatus

log = logging.getLogger(__name__)

Stage = Literal["inputs", "targets", "actions", "script", "codegen", "original_code", "mappings", "run", "report"]
State = Literal["done", "running", "failed", "stopped", "outdated", "todo"]

RECREATION: tuple[Stage, ...] = ("inputs", "targets", "actions", "script", "codegen", "run", "report")
ORIGINAL_CODE: tuple[Stage, ...] = ("inputs", "targets", "actions", "original_code", "mappings", "run", "report")
EXTRACTION: tuple[Stage, ...] = ("inputs", "targets")
_JOB_STATE: dict[JobStatus, State] = {"running": "running", "succeeded": "done", "failed": "failed", "timeout": "stopped", "cancelled": "stopped",
                                      "interrupted": "stopped"}
#: The stage each step of the automated workflow works in, by its place in the list.
_STEPS: dict[Step, int] = {"prerequisites": 0, "consent": 0, **dict.fromkeys(("passages", "targets", "same_results", "main_claims", "snapshot", "review"), 1),
                           "actions": 2, "script": 3, "setup": 3, **dict.fromkeys(("mappings", "codegen", "correction", "revision"), 4),
                           "run": 5, "figures": 6, "report": 6}
UNREADABLE = "The paper's extraction can't be read, so it isn't known whether this check's results still count."


class StageState(BaseModel):
    stage: Stage
    state: State | None = Field(description="null: nothing recorded says")
    reason: str | None = Field(default=None, description="why it is out of date")


@dataclass(frozen=True)
class Basis:
    """What a package's stages were made from, against what is there now."""

    pkg: Package
    extraction: str | None = None  # why the shared extraction leaves the results out of date (shared_extraction.outdated)
    ai: dict[Task, str] = field(default_factory=dict)  # the same for the AI settings, by task
    taken: datetime | None = None  # when the check took the extraction it has now

    @property
    def reason(self) -> str | None:
        """Why what the package made no longer counts, or None."""
        return self.extraction or next(iter(self.ai.values()), None)

    def superseded(self, at: datetime, *, by_current_ai: bool = False) -> str | None:
        """Why something from ``at`` no longer counts, or None. ``by_current_ai``: it was itself made with the AI settings as they are."""
        if self.extraction and self.extraction != shared_extraction.RERUN:
            return self.extraction
        if self.taken and _utc(at) < _utc(self.taken) and (self.extraction or self._replaced_extraction()):
            return shared_extraction.RERUN
        return None if by_current_ai else next(iter(self.ai.values()), None)

    def job(self, job: Job) -> str | None:
        """Why how this job ended no longer counts, or None."""
        coding = job.type in ("codegen", "original_code_assist") and "extraction" not in self.ai
        return self.superseded(job.created_at, by_current_ai=bool(self.ai) and coding and ai_settings.current_job(self.pkg, job))

    def automation(self, state: AutomationState) -> str | None:
        """Why how the automated workflow ended no longer counts, or None."""
        o = state.options
        current = bool(self.ai) and all(ai_settings.is_set(self.pkg, task, *((o.agent_profile, o.agent_model) if task == "coding" else (o.llm_profile, o.llm_model)))
                                        for task in self.ai)
        return self.superseded(state.updated_at, by_current_ai=current)

    def _replaced_extraction(self) -> bool:
        """Whether the check had taken another extraction before this one. Before its first, nothing was made from any."""
        try:
            events = history.read_events(self.pkg, component="extraction").events
        except (OSError, ValueError):
            return False
        return sum(e.action == "extraction_snapshot_applied" for e in events) > 1


def _utc(at: datetime) -> datetime:
    return at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at


def basis(pkg: Package, state: AutomationState | None = None) -> Basis:
    """``state``: the automated workflow's, if it was read already."""
    if pkg.load().reprocrowd.track not in papers.TRACKS:
        return Basis(pkg) if shared_extraction._is_shared(pkg) else Basis(pkg, ai=_ai(pkg))  # nothing is above the paper's extraction
    try:
        extraction = shared_extraction.outdated(pkg)
        ref = extraction_stage.snapshot_ref(pkg) if shared_extraction.source_of(pkg) is not None else None
        if extraction != shared_extraction.UNAVAILABLE and shared_extraction.reviewing(pkg, state or automation.status(pkg)):
            return Basis(pkg)  # it only waits for its targets to be reviewed: a change leaves nothing of it out of date
        return Basis(pkg, extraction, _ai(pkg), ref.applied_at if ref else None)
    except (ApiError, OSError, ValueError):
        log.warning("the extraction that %s shares is unreadable", pkg.id, exc_info=True)
        return Basis(pkg, UNREADABLE)


def _ai(pkg: Package) -> dict[Task, str]:
    tasks: tuple[Task, ...] = ("extraction", "coding")
    return {task: why for task in tasks if (why := ai_settings.outdated(pkg, (task,)))}


def _count(pkg: Package, kind: Literal["targets", "actions"]) -> State | None:
    try:
        source = shared_extraction.targets_of(pkg) if kind == "targets" else pkg
        return "done" if curation.Curation(source, kind).effective() else "todo"
    except (ApiError, OSError, ValueError):
        return None


def stages(pkg: Package) -> list[StageState]:
    """The stages in their order. The paper's extraction has only the first two."""
    m = pkg.load()
    state = automation.status(pkg)
    if shared_extraction._is_shared(pkg):
        return _extraction_stages(pkg, state)
    original = m.reprocrowd.track == "original_code"
    names = ORIGINAL_CODE if original else RECREATION
    now = basis(pkg, state)
    last = {j.type: j for j in jobs.list_jobs(pkg)}  # by when they started: the latest of each type
    of: dict[int, Job | None] = {5: last.get("run"), **({3: last.get("original_code_assist")} if original else {4: last.get("codegen")})}

    def ended(k: int, otherwise: State | None) -> State | None:
        return _JOB_STATE[job.status] if (job := of[k]) else otherwise

    # The original-code verdict doesn't use the analysis plan, and nothing records whether its mappings are complete. Code written without
    # the agent leaves no job: once the package has run, that isn't "not started".
    found: list[State | None] = [
        "done" if m.by_kind("input") else "todo",
        _count(pkg, "targets"),
        None if original else _count(pkg, "actions"),
        ended(3, None) if original else "done" if m.by_kind("script") else "todo",
        None if original else ended(4, None if "run" in last else "todo"),
        ended(5, "todo"),
        "done" if any(r.path == report.REPORT for r in m.resources) else "todo",
    ]

    # The first stage whose own result is out of date. A check that took a changed extraction keeps its earlier steps and code.
    since: dict[int, str] = {}
    if now.extraction:
        since[5 if now.extraction == shared_extraction.RERUN else 1] = now.extraction
    if why := now.ai.get("extraction"):
        since[2 if shared_extraction.source_of(pkg) is not None else 1] = why
    if why := now.ai.get("coding"):
        since[3 if original else 4] = why
    out = []
    for k, (name, st) in enumerate(zip(names, found)):
        above = next((why for first, why in sorted(since.items()) if first <= k), None)
        why = None
        if st == "done":
            why = above
        elif st in ("failed", "stopped") and (job := of.get(k)):
            why = now.job(job)
        elif k == 1 and above:
            why = above  # also with no targets left
        out.append(StageState(stage=name, state="outdated" if why else st, reason=why))

    if state and state.status == "running" and (step := _STEPS.get(state.stage, (3 if original else 5) if state.stage == "dependencies" else None)) is not None:
        out[step] = StageState(stage=names[step], state="running")
    if (deps := last.get("install_deps")) and deps.status == "running":
        k = 3 if original else 5
        out[k] = StageState(stage=names[k], state="running")
    return out


def _extraction_stages(pkg: Package, state: AutomationState | None) -> list[StageState]:
    text: State = "done" if pkg.load().by_kind("extraction") else "todo"
    targets: State | None = _count(pkg, "targets")
    progress = extraction_stage.progress(pkg)  # a run outside the automated workflow
    status = progress[0] if progress else state.status if state else "completed"
    if status != "completed":
        targets = "running" if status == "running" else "failed" if status == "failed" else "stopped"
    why = ai_settings.outdated(pkg) if targets == "done" else None  # nothing is above it, so a new attempt that failed shows
    return [StageState(stage="inputs", state=text), StageState(stage="targets", state="outdated" if why else targets, reason=why)]
