"""One set of AI settings per reproduction (a paper with its checks, or a package without a paper).

Until something runs, a reproduction follows the service's default profiles, except for the tasks someone chose a profile for. The first
run fixes the settings of every task, so a later change of the defaults reaches only reproductions that haven't started. Work under way
keeps what it started with.

The settings can still be changed. What was made with others is then out of date (``outdated``) until it is made again. That compares the
settings with what each result records, so changing them back makes it current again. Such a change is refused (``ai_settings_in_use``)
unless the caller says that it is meant (``breaking``), like a change to an extraction in use. Naming a profile for a run is such a
change too, but what that run makes again doesn't count.

Lock order: the settings' lock is taken last, so nothing here takes a package's lock.
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Literal, NamedTuple

from pydantic import BaseModel, Field, computed_field

from . import codegen, jobs, llm, papers, versions
from .config import resolve_effort, resolve_model
from .errors import ApiError, conflict
from .package import Package, atomic_write, dump_json, package_lock
from .schemas.ai_settings import AiChoice, AiSettingsFile, EarlierResult, Section, Task
from .schemas.common import now
from .schemas.jobs import Job

FILE = "paper-ai.json"
OWN_FILE = "jobs/ai/settings.json"  # in a folder: a .json directly in jobs/ is read as a job
TASKS: tuple[Task, ...] = ("extraction", "coding", "interpretation", "descriptive")
TITLES: dict[Task, str] = {"extraction": "extraction", "coding": "code generation", "interpretation": "the interpretation",
                           "descriptive": "the descriptive check"}
AGAIN: dict[Task, str] = {"extraction": "Start Full AI again or extract the analysis steps again",
                          "coding": "Start Full AI again or have the agent work on the code again",
                          "interpretation": "Generate it again", "descriptive": "Run it again"}
REPLACED = "Made with other AI settings"  # why a run is left out once another replaced it


class TaskSettings(BaseModel):
    choice: AiChoice | None = Field(description="what the next run uses; null when the default profile names no model or effort")
    source: str = Field(description="default: follows the service's default; chosen: picked for this reproduction; fixed: since its first run")
    problem: str | None = Field(default=None, description="why it can't run as it is")
    used_by: list[Section] = Field(default_factory=list, description="what was made with this choice: another one puts it out of date")
    outdated: list[Section] = Field(default_factory=list, description="what was made with another choice")


class AiSettings(BaseModel):
    started: bool = Field(description="something ran, so the settings no longer follow the service's defaults")
    tasks: dict[Task, TaskSettings]

    @computed_field(description="what was made with other settings than these")  # type: ignore[prop-decorator]
    @property
    def outdated(self) -> list[Section]:
        return list(dict.fromkeys(s for t in self.tasks.values() for s in t.outdated))


class _Home(NamedTuple):
    lock: Path
    file: Path
    packages: list[Package]


def _home(pkg: Package) -> _Home:
    root = pkg.root.resolve()
    paper = papers.read(root.parent)
    if paper is not None and root in (paper.extraction_folder(root.parent), *(paper.folder(root.parent, t) for t in papers.TRACKS)):
        listed = [papers._listed_package(paper, root.parent, t) for t in (None, *papers.TRACKS)]
        return _Home(root.parent, root.parent / FILE, [p for p in listed if p is not None])
    return _Home(root, root / OWN_FILE, [pkg])


# ---------- what the results record ----------


def _json(pkg: Package, rel: str) -> dict:
    path = pkg.path(rel)
    if versions.regular_stat(pkg.root, path) is None:
        return {}
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _recorded(raw: object) -> AiChoice | None:
    if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) and raw[k] for k in ("profile", "model", "effort")):
        return None  # a record from before runs named all three
    return AiChoice(profile=raw["profile"], model=raw["model"], effort=raw["effort"])


def _runs_in_use(pkg: Package, rel: str) -> list[tuple[str, AiChoice | None]]:
    """The extraction runs in use, with their settings. One that came with targets taken from another package was not made here."""
    return [(run["id"], _recorded(call)) for run in _json(pkg, rel).get("llm_runs") or [] if not run.get("disabled")
            and (call := run.get("call") or {}).get("id") and pkg.path(f"llm-calls/{call['id']}/call.json").is_file()]


def _planned(pkg: Package) -> list[tuple[str, AiChoice | None]]:
    """The extraction runs whose analysis steps the script was written for. They can have been replaced since."""
    calls = {o["llm_call"] for o in _json(pkg, "analysis_plan.json").get("origins") or [] if o.get("llm_call")}
    return [(run["id"], _recorded(call)) for run in _json(pkg, "actions.json").get("llm_runs") or [] if (call := run.get("call") or {}).get("id") in calls
            and pkg.path(f"llm-calls/{call['id']}/call.json").is_file()]


def _coded(pkg: Package) -> list[tuple[str, AiChoice | None]]:
    """The last job in which an agent worked on the code."""
    done = [j for j in jobs.list_jobs(pkg) if j.type in ("codegen", "original_code_assist") and j.status == "succeeded"]
    return [(last.id, _recorded({**last.request, "profile": last.profile})) for last in [max(done, key=lambda j: j.created_at)]] if done else []


def made(pkg: Package) -> dict[Task, list[AiChoice]]:
    """What this package's results were last made with, by task. The targets and the analysis steps are extracted separately. New steps
    count once the script is written for them: until then the results are those of the earlier ones."""
    shared = papers.extraction_for(pkg) is not None
    extracted = [(_planned(pkg) or _runs_in_use(pkg, "actions.json"))[-1:], *([] if shared else [_runs_in_use(pkg, "targets.json")[-1:]])]
    found: dict[Task, list[AiChoice | None]] = {
        "extraction": [choice for runs in extracted for _, choice in runs],
        "interpretation": [_recorded(_json(pkg, "interpretation.json").get("provenance"))],
        "descriptive": [_recorded(_json(pkg, "descriptive.json").get("provenance"))],
        "coding": [] if pkg.load().reprocrowd.track is None else [choice for _, choice in _coded(pkg)],
    }
    return {task: known for task, choices in found.items() if (known := [c for c in choices if c])}


def _section(pkg: Package, task: Task) -> Section:
    if task in ("interpretation", "descriptive"):
        return task  # type: ignore[return-value]
    track = pkg.load().reprocrowd.track
    return {"original_code": "computational", "recreation": "recreation"}.get(track or "", "extraction")  # type: ignore[return-value]


# ---------- the stored settings ----------


def _load(home: _Home) -> AiSettingsFile | None:
    if versions.regular_stat(home.lock, home.file) is None:
        return None
    try:
        return AiSettingsFile.model_validate_json(home.file.read_bytes())
    except (OSError, ValueError) as e:
        raise conflict("ai_settings_invalid", f"{home.file} can't be read; fix it, or remove it to take the settings that the results record") from e


def _state(home: _Home) -> AiSettingsFile:
    """The stored settings. Without any, what the results so far record: a reproduction from before the settings were kept."""
    if stored := _load(home):
        return stored
    state = AiSettingsFile()
    for pkg in home.packages:
        for task, choices in made(pkg).items():
            for choice in choices:
                if state.tasks.setdefault(task, choice) != choice:
                    state.earlier.append(EarlierResult(package=pkg.root.name, task=task, choice=choice))
        if state.started_at is None and (state.tasks or pkg.path("jobs/automation.json").is_file() or jobs.list_jobs(pkg)):
            state.started_at = now()
    return state


def _save(home: _Home, state: AiSettingsFile) -> bytes:
    home.file.parent.mkdir(parents=True, exist_ok=True)
    data = dump_json(state)
    atomic_write(home.file, data)
    return data


def _fill(state: AiSettingsFile) -> AiSettingsFile:
    """Something ran, so the tasks without settings keep today's defaults."""
    for task in TASKS:
        if task not in state.tasks:
            with suppress(ApiError):  # a default that can't run is taken once it can
                state.tasks[task] = _choose(task, None, None)
    return state


def _choose(task: Task, profile: str | None, model: str | None) -> AiChoice:
    name, p = codegen.agent_profile(profile) if task == "coding" else llm.profile(profile)
    return AiChoice(profile=name, model=resolve_model(name, p, model), effort=resolve_effort(name, p))


def _usable(task: Task, choice: AiChoice) -> AiChoice:
    """The settings are fixed, but the profile they name is in the service's configuration, where someone may have edited it."""
    if (effort := _choose(task, choice.profile, choice.model).effort) != choice.effort:
        raise conflict("ai_profile_changed", f"Profile {choice.profile!r} now has effort {effort!r}. This reproduction uses it for {TITLES[task]} with "
                       f"{choice.effort!r}. Choose its AI settings again.", {"task": task})
    return choice


def _alike(task: Task, a: AiChoice, b: AiChoice) -> bool:
    """Whether they run the same: two profiles can be the same command under different names."""
    if a == b or (a.model, a.effort) != (b.model, b.effort):
        return a == b
    get = codegen.agent_profile if task == "coding" else llm.profile
    try:
        return get(a.profile)[1].model_dump(exclude={"model"}) == get(b.profile)[1].model_dump(exclude={"model"})
    except ApiError:
        return False  # one of them is gone


def _current(state: AiSettingsFile, pkg: Package, task: Task, was: AiChoice, choice: AiChoice) -> bool:
    """Whether what was made with ``was`` counts under ``choice``."""
    return _alike(task, was, choice) or (state.tasks.get(task) == choice and any((e.package, e.task, e.choice) == (pkg.root.name, task, was) for e in state.earlier))


def _differs(home: _Home, state: AiSettingsFile, task: Task, choice: AiChoice) -> list[tuple[Package, Section]]:
    """The results that were made with other settings than ``choice``."""
    return [(pkg, _section(pkg, task)) for pkg in home.packages if any(not _current(state, pkg, task, was, choice) for was in made(pkg).get(task, []))]


def _set(home: _Home, state: AiSettingsFile, task: Task, choice: AiChoice, *, breaking: bool, remade: Package | None = None) -> None:
    if state.tasks.get(task) == choice:
        return
    before = [s for p, s in _differs(home, state, task, state.tasks[task])] if task in state.tasks else []
    if not breaking:
        broken = [s for p, s in _differs(home, state, task, choice) if s not in before and (remade is None or p.root != remade.root)]
        if broken:
            names = " and ".join(s.capitalize() for s in dict.fromkeys(broken))
            raise conflict("ai_settings_in_use", f"{names} {'was' if len(set(broken)) == 1 else 'were'} made with the current AI settings for {TITLES[task]}, and "
                           f"changing them would put {'it' if len(set(broken)) == 1 else 'them'} out of date. Nothing was changed.",
                           {"task": task, "used_by": list(dict.fromkeys(broken))})
    state.tasks[task] = choice
    state.earlier = [e for e in state.earlier if e.task != task]


# ---------- for whoever starts a run ----------


def _resolved(state: AiSettingsFile, task: Task, profile: str | None, model: str | None) -> AiChoice:
    current = state.tasks.get(task)
    if profile or model:
        return _choose(task, profile or (current.profile if current else None), model)
    return _usable(task, current) if current else _choose(task, None, None)


class _Fixed(NamedTuple):
    choice: tuple[str | None, str | None]
    before: bytes | None
    written: bytes


def fix(pkg: Package, task: Task | None = None, profile: str | None = None, model: str | None = None, *, breaking: bool = False,
        remakes: bool = True, required: bool = True) -> _Fixed:
    """Fix the settings now that something runs, and give the profile and model for ``task`` (None: no model is called). ``profile`` and
    ``model`` change them. ``remakes``: the run makes this package's result of the task again, so that one isn't put out of date.
    ``required=False``: the run may turn out not to need the task, so a default that can't run gives (None, None) and is refused only once
    it is needed. Capture both sides of the write under the same lock for rollback."""
    home = _home(pkg)
    choice = None
    with package_lock(home.lock):
        before = home.file.read_bytes() if home.file.is_file() else None
        state = _state(home)
        if task:
            try:
                choice = _resolved(state, task, profile, model)
            except ApiError:
                if required or profile or model or task in state.tasks:
                    raise
        if task and choice:
            _set(home, state, task, choice, breaking=breaking, remade=pkg if remakes else None)
        state.started_at = state.started_at or now()
        written = _save(home, _fill(state))
    return _Fixed((choice.profile, choice.model) if choice else (None, None), before, written)


def _runs(home: _Home) -> set[str]:
    """What has run in the reproduction, by name."""
    return {str(p) for pkg in home.packages for p in (*pkg.root.glob("llm-calls/*"), *pkg.root.glob("jobs/*.json"))}


@contextmanager
def use(pkg: Package, task: Task | None = None, profile: str | None = None, model: str | None = None, *, breaking: bool = False,
        remakes: bool = True) -> Iterator[tuple[str | None, str | None]]:
    """``fix`` for the run that the block starts. If that is refused before anything ran, the settings are as they were."""
    home = _home(pkg)
    runs = _runs(home)
    choice, before, fixed = fix(pkg, task, profile, model, breaking=breaking, remakes=remakes)
    try:
        yield choice
    except BaseException:
        with package_lock(home.lock):
            if fixed != before and _runs(home) == runs and home.file.is_file() and home.file.read_bytes() == fixed:  # not if another run needs them
                if before is not None:
                    atomic_write(home.file, before)
                else:
                    home.file.unlink()
                    for folder in home.file.relative_to(home.lock).parents[:-1]:
                        with suppress(OSError):  # in use for something else
                            (home.lock / folder).rmdir()
        raise


@contextmanager
def use_once(pkg: Package, task: Task, profile: str | None = None, model: str | None = None) -> Iterator[tuple[str | None, str | None]]:
    """Like ``use``, but a profile or model named here is for this run alone: for advice that needs a special profile."""
    named = profile or model
    with use(pkg, None if named else task) as choice:
        yield peek(pkg, task, profile, model) if named else choice


def peek(pkg: Package, task: Task, profile: str | None = None, model: str | None = None) -> tuple[str, str]:
    """What ``use`` would give, for a preview. Writes nothing."""
    choice = _resolved(_state(_home(pkg)), task, profile, model)
    return choice.profile, choice.model


# ---------- for whoever shows or changes them ----------


def view(pkg: Package) -> AiSettings:
    home = _home(pkg)
    state = _state(home)
    tasks: dict[Task, TaskSettings] = {}
    for task in TASKS:
        choice, problem = state.tasks.get(task), None
        source = "default" if choice is None else "fixed" if state.started_at else "chosen"
        try:
            choice = _usable(task, choice) if choice else _choose(task, None, None)
        except ApiError as e:
            problem = e.message
        differs = list(dict.fromkeys(s for _, s in _differs(home, state, task, choice))) if choice else []
        used = dict.fromkeys(_section(p, task) for p in home.packages if task in made(p))
        tasks[task] = TaskSettings(choice=choice, source=source, problem=problem, used_by=[s for s in used if s not in differs], outdated=differs)
    return AiSettings(started=state.started_at is not None, tasks=tasks)


def change(pkg: Package, choices: dict[Task, tuple[str | None, str | None] | None], *, breaking: bool = False) -> AiSettings:
    """Choose (profile, model) for tasks, all or none. None: the service's default, which a reproduction that has started takes as it is now."""
    home = _home(pkg)
    with package_lock(home.lock):
        state = _state(home)
        for task, wanted in choices.items():
            if wanted is None and state.started_at is None:
                state.tasks.pop(task, None)
            else:
                choice = _resolved(state, task, *wanted) if wanted and any(wanted) else _choose(task, None, None)
                _set(home, state, task, choice, breaking=breaking)
        _save(home, _fill(state) if state.started_at else state)
    return view(pkg)


def outdated(pkg: Package, tasks: tuple[Task, ...] = ("coding", "extraction")) -> str | None:
    """Why what this package made no longer counts, or None: the settings changed since. By default for the check as a whole; its
    assessments ask for their own task."""
    home = _home(pkg)
    if (state := _load(home)) is None:
        return None
    was = made(pkg)
    for task in tasks:
        if task in was and task in state.tasks and any(p.root == pkg.root for p, _ in _differs(home, state, task, state.tasks[task])):
            again = "Run it again to replace it" if _section(pkg, task) == "extraction" else AGAIN[task]
            return f"The AI settings for {TITLES[task]} changed since this was made. {again}, or change the settings back."
    return None


def made_with(pkg: Package, call: str, profile: str | None, model: str | None) -> bool:
    """Whether what this extraction call gave counts for a run with this profile and model, which would otherwise ask again. A call that
    isn't recorded here came with an extraction taken from another package, and is that one's matter."""
    was = _recorded(_json(pkg, f"llm-calls/{call}/call.json"))
    return was is None or _alike("extraction", was, _choose("extraction", profile, model))


def is_set(pkg: Package, task: Task, profile: str | None, model: str | None) -> bool:
    """Whether the reproduction is set to this profile and model for the task."""
    state = _load(_home(pkg))
    return state is not None and (choice := state.tasks.get(task)) is not None and (choice.profile, choice.model) == (profile, model)


def current_job(pkg: Package, job: Job) -> bool:
    """Whether an agent's job, however it ended, ran with the settings that the reproduction has now."""
    state, was = _load(_home(pkg)), _recorded({**job.request, "profile": job.profile})
    return state is not None and was is not None and (choice := state.tasks.get("coding")) is not None and _alike("coding", was, choice)


def superseded(pkg: Package, kind: Literal["targets", "actions", "plan", "coding"], profile: str | None, model: str | None) -> list[str]:
    """The extraction runs, or the agent's job, that are out of date and that a run with this profile and model replaces. None if that is
    not what the reproduction is set to: a pass goes on with the settings it started with. ``plan``: the runs the script was written for."""
    task: Task = "coding" if kind == "coding" else "extraction"
    state = _load(_home(pkg))
    if state is None or (choice := state.tasks.get(task)) is None or (choice.profile, choice.model) != (profile, model):
        return []
    found = _coded(pkg) if kind == "coding" else _planned(pkg) if kind == "plan" else _runs_in_use(pkg, f"{kind}.json")
    old = [name for name, was in found if was and not _current(state, pkg, task, was, choice)]
    return old if found and found[-1][0] in old else []


def replanned(pkg: Package, profile: str | None, model: str | None) -> bool:
    """Whether the targets or steps that the script was written for were made again because the AI settings changed, and not by a person."""
    calls = {o["llm_call"] for o in _json(pkg, "results_schema.json").get("origins") or [] if o.get("llm_call")}
    targets = [run for run in _json(pkg, "targets.json").get("llm_runs") or [] if run.get("disabled_reason") == REPLACED and (run.get("call") or {}).get("id") in calls]
    return bool(targets or superseded(pkg, "plan", profile, model))
