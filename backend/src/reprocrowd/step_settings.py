"""How well the paper specifies each analysis step.

A setting is a decision that whoever codes a step has to settle and that can change a number: how an interval is computed, who is left
out. Each has one of three labels. unambiguous: the paper states it, in words that the code found in the passage. unspecified: it
doesn't, or not clearly. assumed: it doesn't, and a person, the data or the coding agent chose a value.

A model finds them before any code is written. It reads what the coding agent of the blinded first attempt reads (blinding.BlindView: no
results, no expected values) and an outline of the data, so what it says can be given to that agent. A contradiction that shows only in the
results is therefore not found here.

What the agent assumed is read from the current code each time (``# ASSUMPTION [S003]: …``) and never stored. A person's corrections are
kept apart from the model's findings and survive a new search. All of this is advice: no comparison, verdict or attestation reads it.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from threading import Event
from typing import Any

from pydantic import Field, ValidationError

from . import data_preview, llm, paper_export, recipes, recreation, versions
from .blinding import BlindView, _output_targets
from .curation import Curation, canonical_sha256
from .errors import ApiError, conflict, invalid, not_found, pydantic_errors
from . import history
from .package import Package, atomic_write, dump_json
from .schemas.common import Model, now
from .schemas.curation import Action, Ref
from .schemas.step_settings import (Label, ReviewedSetting, SettingFields, StatedIn, StepSetting, StepSettingLlmItem, StepSettingsFile, StepSettingsRun)

log = logging.getLogger("reprocrowd.step_settings")

FILE = "step_settings.json"
SCHEMA = "step-settings"
#: How much of the data's outline the prompt holds, for all files together.
DATA_CHARS = 60_000
#: From the least to the most certain: a step is as certain as its least certain setting.
ORDER: tuple[Label, ...] = ("unspecified", "assumed", "unambiguous")


class Assumption(Model):
    """An ``# ASSUMPTION:`` comment in the current code."""

    text: str
    path: str
    line: int
    action: str | None = Field(default=None, description="the step whose section of the code it is in")


class SettingView(StepSetting):
    label: Label
    reviewed: bool = Field(description="a person added or changed it")
    changed_steps: list[str] = Field(description="its steps that changed since the model was asked")
    assumptions: list[Assumption] = Field(description="what the current code says it assumed about this setting")


class SettingsSearch(Model):
    call: str
    model: str
    recipe: str
    found_at: str


class StepSettings(Model):
    """The settings as they hold for the current steps and the current code."""

    settings: list[SettingView]
    removed: list[StepSetting] = Field(description="settings that a person removed")
    steps: dict[str, Label] = Field(description="step -> the label of its least certain setting; a step without settings isn't listed")
    unpredicted: list[Assumption] = Field(description="assumptions in the code that name none of the settings")
    search: SettingsSearch | None = Field(description="the last search; null: none yet")
    stale: bool = Field(description="search again: since the last search, steps are new or changed, or the paper's text or the recipe is another one")
    changed_steps: list[str] = Field(description="the new and changed steps")


# ---------- the file ----------


def _load(pkg: Package) -> StepSettingsFile:
    if versions.regular_stat(pkg.root.resolve(), pkg.path(FILE)) is None:
        return StepSettingsFile()
    try:
        return StepSettingsFile.model_validate(pkg.read_json(FILE))
    except (OSError, ValueError) as e:
        raise conflict("package_invalid", f"{FILE} can't be read; correct or remove it") from e


def _save(pkg: Package, f: StepSettingsFile) -> None:
    atomic_write(pkg.path(FILE), dump_json(f))
    history.local_saved(pkg, FILE)


def _actions(pkg: Package) -> list[Action]:
    return [a for a, _ in Curation(pkg, "actions").effective()]


def _paper(pkg: Package) -> str:
    """What the paper's text was: the hashes of the extractions."""
    return canonical_sha256({r.name: r.hash for r in pkg.load().by_kind("extraction")})


def _digest(a: Action) -> str:
    return canonical_sha256(a.model_dump(mode="json", include={"kind", "summary", "note", "refs", "inputs", "produces"}))


# ---------- assumptions in the code ----------

_ASSUMPTION = re.compile(r"^\s*(?:#|//|\*)+\s*ASSUMPTION\s*(?:\[\s*(?P<ids>S\d+(?:\s*,\s*S\d+)*)\s*\])?\s*:\s*(?P<text>.*)$", re.I)
_TRAILING = re.compile(r"\S.*?#\s*ASSUMPTION\s*(?:\[\s*(?P<ids>S\d+(?:\s*,\s*S\d+)*)\s*\])?\s*:\s*(?P<text>.*)$", re.I)
_COMMENT = re.compile(r"^\s*(?:#|//|\*)+\s?(?P<text>.*)$")
_STEP = re.compile(r"^\s*#\s*====\s*(?P<id>[A-Z]+\d*)\s*\[")
#: Another marker of its own (DATA_SOURCE:, TODO:) or a ruler ends the comment before it.
_MARKER = re.compile(r"^(?:[A-Z][A-Z_]{2,}\b.*:|[=\-#*]{3,}|\s*$)")


def assumptions_in(text: str, path: str) -> list[tuple[Assumption, list[str]]]:
    """The assumptions a script names, each with the ids of the settings it cites. A comment goes on over the comment lines below it."""
    out, step, lines = [], None, text.splitlines()
    for n, line in enumerate(lines):
        if m := _STEP.match(line):
            step = m["id"]
            continue
        whole = _ASSUMPTION.match(line)
        m = whole or _TRAILING.match(line)
        if m is None:
            continue
        words = [m["text"].strip()]
        for after in lines[n + 1:] if whole else ():
            c = _COMMENT.match(after)
            if c is None or _MARKER.match(c["text"]) or _ASSUMPTION.match(after):
                break
            words.append(c["text"].strip())
        ids = [i.upper() for i in re.findall(r"S\d+", m["ids"] or "", re.I)]
        out.append((Assumption(text=" ".join(w for w in words if w), path=path, line=n + 1, action=step if step and step.startswith("A") else None), ids))
    return out


def _in_code(pkg: Package) -> list[tuple[Assumption, list[str]]]:
    out = []
    for r in [r for r in pkg.load().resources if r.reprocrowd.kind in ("script", "code")]:
        if r.path.lower().endswith((".py", ".r", ".rmd", ".qmd", ".smk", ".do", ".ado")) or r.path == "Snakefile":
            try:
                out += assumptions_in(pkg.path(r.path).read_text(encoding="utf-8", errors="replace"), r.path)
            except (OSError, ApiError):
                continue
    return out


# ---------- the settings as they hold now ----------


def _current(f: StepSettingsFile, actions: Mapping[str, Action]) -> tuple[list[tuple[StepSetting, bool]], list[StepSetting]]:
    """(setting, reviewed by a person) in the order of the steps, and the removed ones. Steps that are gone are left out."""
    reviewed = {s.id: s for s in f.reviewed}
    kept, removed = [], []
    for s in [*(s for s in (f.run.settings if f.run else []) if s.id not in reviewed), *f.reviewed]:
        plain = StepSetting(**s.model_dump(include=set(StepSetting.model_fields)))
        here = [a for a in actions if a in plain.actions]  # in the order of the plan
        if not here:
            continue
        plain = plain.model_copy(update={"actions": here})
        if isinstance(s, ReviewedSetting) and s.removed:
            removed.append(plain)
        else:
            kept.append((plain, s.id in reviewed))
    order = {a: n for n, a in enumerate(actions)}
    return sorted(kept, key=lambda x: (min(order[a] for a in x[0].actions), x[0].id)), removed


def load(pkg: Package) -> StepSettings:
    with pkg.locked():
        f, actions = _load(pkg), {a.id: a for a in _actions(pkg)}
        code, paper = _in_code(pkg), _paper(pkg)
    return _view(f, actions, code, paper)


def _view(f: StepSettingsFile, actions: Mapping[str, Action], code: list[tuple[Assumption, list[str]]], paper: str | None = None) -> StepSettings:
    kept, removed = _current(f, actions)
    known = {s.id for s, _ in kept}
    changed = [i for i, a in actions.items() if f.run is not None and f.run.seen.get(i) != _digest(a)]
    settings = []
    for s, reviewed in kept:
        said = [a for a, ids in code if s.id in ids]
        if said and s.certainty == "unspecified":
            s = s.model_copy(update={"value": " ".join(a.text for a in said)[:500] or "see the code", "chosen_by": "agent"})
        settings.append(SettingView(**s.model_dump(), label=s.certainty, reviewed=reviewed, assumptions=said,
                                    changed_steps=[] if reviewed else [a for a in s.actions if a in changed]))
    steps = {a: min((s.label for s in settings if a in s.actions), key=ORDER.index) for a in actions if any(a in s.actions for s in settings)}
    outdated = f.run is not None and (paper not in (None, f.run.paper) or f.run.recipe.digest != recipes.default(SCHEMA).digest())
    return StepSettings(settings=settings, removed=removed, steps=steps, unpredicted=[a for a, ids in code if known.isdisjoint(ids)],
                        search=f.run and SettingsSearch(call=f.run.call, model=f.run.model_used or f.run.model, recipe=f.run.recipe.name,
                                                        found_at=f.run.found_at.isoformat()),
                        stale=bool(changed) or outdated, changed_steps=changed)


# ---------- searching ----------


class Reading:
    """What the model is shown: the blinded first attempt's view of the paper, the steps and the targets, and an outline of the data."""

    def __init__(self, pkg: Package):
        self.view = BlindView(pkg)
        self.steps = [s for s in self.view.blind_plan()["steps"] if s["kind"] in ("transform", "analysis")]
        self.paper = self.view.paper()
        self.targets = self.view.blind_targets()["results"]
        files = [r for r in pkg.load().by_kind("input") if recreation.selected(pkg, r)]
        parts = []
        for r in files:
            if r.path.lower().endswith(tuple(data_preview.EXCEL | data_preview.STAT | data_preview.R | data_preview.DELIMITED)):
                parts.append(f"### {r.path}\n\n{data_preview.outline(pkg.path(r.path), DATA_CHARS // len(files))}")
            else:
                parts.append(f"### {r.path}\n\n(not described here)\n")
            if r.reprocrowd.note:
                parts.append(f"Note: {r.reprocrowd.note}\n")
        self.data = self.view.redact("\n".join(parts)) or "(no data files)"

    def plan_text(self) -> str:
        return "\n".join(f"- {s['id']} ({s['kind']}): {s['summary']}" + (f" Note: {s['note']}" if s.get("note") else "")
                         + f" [passages: {', '.join(r['id'] for r in s['refs']) or 'none'}; computes: {', '.join(s['produces']) or 'none'}]" for s in self.steps)

    def targets_text(self) -> str:
        return "\n".join(f"- {t['id']} ({t['type']}): {t['description']}" for t in self.targets) or "(none yet)"

    def prompt(self, recipe: recipes.Recipe, known: Iterable[StepSetting] = ()) -> str:
        reviewed = "\n".join(f"- {', '.join(s.actions)}: {self.view.redact(s.question)}" for s in known)
        plan = self.plan_text() + (f"\n\nA person has already dealt with these decisions; leave them out of your answer:\n{reviewed}" if reviewed else "")
        return llm.render(recipe.prompt, {"paper": self.paper, "plan": plan, "targets": self.targets_text(), "data": self.data, "schema": recipe.schema_text},
                          required=("paper", "plan", "targets", "data", "schema"))

    # ----- the answer -----

    def setting(self, item: StepSettingLlmItem, steps: set[str], targets: set[str]) -> SettingFields | None:
        """The model's setting, checked: unknown ids are dropped, a quote must be in the passage it cites, and no withheld value stays."""
        actions = [a for a in dict.fromkeys(item.steps) if a in steps]
        if not actions:
            return None
        clean = lambda text, size: self.view.redact(text.strip())[:size].strip() or None if text else None  # noqa: E731
        stated, detail, value = None, clean(item.detail, 1000), clean(item.value, 500)
        if item.status == "stated":
            stated = self._find(item.quote or "", item.ref or "")
            if stated is None:
                detail = " ".join(x for x in (detail, "The model said that the paper states this, but its quote isn't in the paper's text.") if x)[-1000:]
        chosen = value if item.status == "data" and "[withheld]" not in (value or "") else None
        return SettingFields(actions=actions, aspect=item.aspect, question=clean(item.question, 500) or "?", stated=stated, detail=detail,
                             options=[o for x in item.options[:12] if (o := clean(x, 300))], targets=[t for t in dict.fromkeys(item.targets) if t in targets],
                             value=value if stated else chosen, chosen_by="data" if chosen else None)

    def _find(self, quote: str, ref: str) -> StatedIn | None:
        """The quote in the passage it cites or, if the id is wrong, in the only other one that has it. As the model saw them: withheld
        passages don't count."""
        wanted = _plain(quote)
        if len(re.findall(r"\w", wanted)) < 3 or "[withheld" in wanted:
            return None
        found = [r for r, text in self._passages().items() if wanted in text]
        at = next((r for r in found if r[1] == ref), None) or next((r for r in found if r[1].startswith(ref + ".")), None) if ref else None
        if at is None and len(found) == 1:
            at = found[0]
        return StatedIn(ref=Ref(extraction=at[0], id=at[1]), quote=quote.strip()) if at else None

    def _passages(self) -> dict[tuple[str, str], str]:
        if not hasattr(self, "_texts"):
            self._texts = {}
            for name in self.view.extractions():
                for i, (kind, _) in self.view.passages.index(name).items():
                    ref = Ref(extraction=name, id=i)
                    if self.view.withheld(ref) is None:
                        self._texts[name, i] = _plain(self.view.passage(ref))
        return self._texts


def _plain(text: str) -> str:
    """For comparing a quote with its passage: typographic variants and spacing aside, the same characters."""
    for a, b in (("‘’‚′", "'"), ("“”„″", '"'), ("‐‑‒–—−", "-"), ("\u00ad\u200b", "")):
        text = re.sub(f"[{a}]", b, text)
    return re.sub(r"\s+", " ", text).strip().strip(".,;:").casefold()


def find(pkg: Package, *, profile: str | None = None, model: str | None = None, cancel: Event | None = None) -> StepSettings:
    """Ask a model for the settings of the current steps, and keep its answer in place of the last one."""
    recipe = recipes.default(SCHEMA)
    with pkg.locked():
        f = _load(pkg)  # an unreadable file is refused before the call, not after it
        actions = {a.id: a for a in _actions(pkg)}
        if not actions:
            raise conflict("no_steps", "There are no analysis steps yet. Extract or add them first.")
        digests = {i: _digest(a) for i, a in actions.items()}
        paper_export.require_workflow_text(pkg, targets=_output_targets(pkg), actions=actions.values(),
                                           inputs=(r for r in pkg.load().by_kind("input") if recreation.selected(pkg, r)))
        reading, paper = Reading(pkg), _paper(pkg)
        prompt = reading.prompt(recipe, f.reviewed)
    # Recorded as a call for actions, whose recipe says what it was: a task of its own would make every existing package read-only.
    # No tools: the results it isn't shown are in the package's files.
    call = llm.run(pkg, "actions", prompt, profile_name=profile, instructions="", recipe=recipe.use(), schema=recipe.schema, model=model,
                   cancel=cancel, no_tools=True)
    try:
        items = recipe.adapter(llm.output_json(call)).items
    except ValueError as e:
        raise llm.output_invalid(call, "json", [str(e)]) from e
    found, errors = [], []
    for raw in items:
        try:
            item = reading.setting(StepSettingLlmItem.model_validate(raw), set(actions), {t["id"] for t in reading.targets})
        except ValidationError as e:
            errors += pydantic_errors(e)
            continue
        if item is not None:
            found.append(item)
    if items and not found:
        raise llm.output_invalid(call, "schema", errors[:10] or ["no setting names a step of the plan"])
    if errors:
        log.warning("%s: %d settings of the answer were not valid and are left out", pkg.id, len(items) - len(found))
    assert call.recipe is not None
    with pkg.locked():
        if cancel is not None and cancel.is_set():
            raise conflict("llm_call_cancelled", "The LLM call was cancelled.", {"call": call.id})
        f = _load(pkg)
        settings = [StepSetting(id=f"S{n:03d}", **s.model_dump()) for n, s in enumerate(found, f.last_item + 1)]
        run = StepSettingsRun(call=call.id, recipe=call.recipe, model=call.model, model_used=call.model_used, found_at=now(), seen=digests,
                              paper=paper, settings=settings)
        with history.actor_context("model", llm_call_id=run.call):
            _save(pkg, f.model_copy(update={"run": run, "last_item": f.last_item + len(settings)}))
    return load(pkg)


# ---------- for the coding agent ----------


def for_agent(pkg: Package, *, blind: bool = True) -> list[str]:
    """One line per setting that the paper doesn't settle, for the coding agent's prompt. ``blind``: a person may have written a reported
    value into one, so those are withheld. A file that can't be read is
    no reason to stop the job."""
    with pkg.locked():
        try:
            f = _load(pkg)
        except ApiError as e:
            log.warning("%s: the agent isn't told what the paper leaves open: %s", pkg.id, e.message)
            return []
        actions = {a.id: a for a in _actions(pkg)}
        paper = _paper(pkg)
    if f.run is not None and f.run.paper != paper:
        return []
    clean = BlindView(pkg).redact if blind else str
    out = []
    for s in _view(f, actions, [], paper).settings:
        if s.label == "unambiguous" or s.changed_steps:  # a step that changed since: the question may no longer apply
            continue
        line = f"{s.id} ({', '.join(s.actions)}): {s.question}"
        if s.value is not None:
            line += f" {'Decided by a person' if s.chosen_by == 'person' else 'The data suggest'}: {s.value}"
        elif s.options:
            line += f" Options: {'; '.join(s.options)}"
        out.append(clean(" ".join(line.split())))
    return out


# ---------- a person's decisions ----------

_EDITABLE = {"actions", "aspect", "question", "stated", "detail", "options", "targets", "value"}


def _checked(pkg: Package, data: dict[str, Any]) -> SettingFields:
    """What a person wrote, as a setting. A value that the paper doesn't state is that person's choice."""
    if unknown := set(data) - _EDITABLE - {"chosen_by"}:
        raise invalid("request_invalid", f"Unknown fields: {', '.join(sorted(unknown))}")
    if data.get("stated") is not None:
        data["chosen_by"] = None
    elif data.get("value") is None:
        data["chosen_by"] = None
    elif data.get("chosen_by") is None:
        data["chosen_by"] = "person"
    try:
        s = SettingFields.model_validate(data)
    except ValidationError as e:
        raise invalid("request_invalid", "; ".join(pydantic_errors(e))) from e
    if missing := [a for a in s.actions if a not in {a.id for a in _actions(pkg)}]:
        raise not_found("analysis step", ", ".join(missing))
    if missing := [t for t in s.targets if t not in {t.id for t, _ in Curation(pkg, "targets").effective(include_disabled=True)}]:
        raise not_found("target", ", ".join(missing))
    if s.stated is not None:
        passages = BlindView(pkg).passages  # a person may quote any passage, also one that reports results
        if _plain(s.stated.quote) not in _plain(passages.text(s.stated.ref)):
            raise invalid("quote_not_found", f"These words aren't in {s.stated.ref.id}. Copy them from the passage.")
    return s


def add(pkg: Package, fields: Mapping[str, Any]) -> StepSettings:
    with pkg.locked():
        f = _load(pkg)
        s = _checked(pkg, dict(fields))
        new = ReviewedSetting(id=f"S{f.last_item + 1:03d}", reviewed_at=now(), **s.model_dump())
        _save(pkg, f.model_copy(update={"reviewed": [*f.reviewed, new], "last_item": f.last_item + 1}))
    return load(pkg)


def _get(f: StepSettingsFile, id: str) -> StepSetting:
    for s in [*f.reviewed, *(f.run.settings if f.run else [])]:
        if s.id == id:
            return s
    raise not_found("setting", id)


def edit(pkg: Package, id: str, changes: Mapping[str, Any], *, removed: bool | None = None) -> StepSettings:
    """Change a setting, or say with ``removed`` that it isn't one. ``value`` alone records a person's choice; ``value: null`` takes it back."""
    with pkg.locked():
        f = _load(pkg)
        old = _get(f, id)
        data = old.model_dump(include=set(SettingFields.model_fields)) | dict(changes)
        if "value" in changes and "stated" not in changes and old.stated is None:
            data["chosen_by"] = None  # chosen again, by this person
        new = ReviewedSetting(id=id, reviewed_at=now(), removed=old.removed if removed is None and isinstance(old, ReviewedSetting) else bool(removed),
                              **_checked(pkg, data).model_dump())
        _save(pkg, f.model_copy(update={"reviewed": [*(s for s in f.reviewed if s.id != id), new]}))
    return load(pkg)


def reset(pkg: Package, id: str) -> StepSettings:
    """Forget what a person changed: the model's setting counts again, and one that a person added is gone."""
    with pkg.locked():
        f = _load(pkg)
        if not any(s.id == id for s in f.reviewed):
            raise not_found("reviewed setting", id)
        _save(pkg, f.model_copy(update={"reviewed": [s for s in f.reviewed if s.id != id]}))
    return load(pkg)
