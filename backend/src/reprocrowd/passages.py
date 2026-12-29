"""Selecting what each extraction of the automated workflow reads of the paper.

One model call sees the whole text (tables by caption) and names what the target extraction and the action extraction can each do
without, with a reason. The code decides what follows from that:

- some passages stay whatever the model says: the abstract and the results tables for targets, the data and methods sections for
  actions. An unknown id is ignored, so a mistake keeps text rather than losing it.
- a selection that failed, can't be read or would leave nothing is not used: both extractions read the whole document.
- passages left out for targets that print numbers get one limited extraction of their own afterwards.

What each extraction was shown, and what was left out why, is recorded with its run (``LlmRun.request["shown"]``). The selection itself
is kept in ``jobs/passages/selection.json`` (local, never archived), bound to the text, the recipe and the AI settings it was
made with, so a resumed workflow doesn't ask again.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from threading import Event
from typing import Literal

from pydantic import BaseModel, ValidationError

from . import ai_settings, llm, recipes
from .curation import Curation
from .errors import ApiError, conflict
from .extractions import Scope, backmatter_sections, listing_with_ids
from .extractions import get as get_extraction
from .package import Package, atomic_write, dump_json
from .recipes import extract
from .schemas.document import Document, Table, ref_kind

log = logging.getLogger("reprocrowd.passages")

FILE = "jobs/passages/selection.json"  # in a folder: a .json directly in jobs/ is read as a job
#: The follow-up extraction reads at most this much of what was left out; the rest is named in a warning.
FOLLOW_UP_CHARS = 12_000
#: A shorter text is read whole: a selection call would cost more than it saves.
MIN_CHARS = extract.CHUNK_MIN_CHARS

Task = Literal["targets", "actions"]

_NUMBERING = re.compile(r"^[\dIVX]+(?:\.\d+)*[.)]?\s+")
_ABSTRACT = re.compile(r"(?:structured\s+)?(?:abstract|summary)\b", re.I)
_METHODS = re.compile(r"\b(?:method(?:s|ology)?|materials?|procedures?|participants?|subjects|patients|samples?|sampling|measure(?:s|ments?)|instruments?|"
                      r"data(?:sets?)?|statistic(?:s|al)|analy(?:s[ei]s|tic(?:al)?)|design|variables?|population|coding|preprocessing|exclusions?|models?)\b", re.I)
#: Digits that aren't results: years, numbered references and mentions of figures, tables and sections.
_NOT_RESULTS = re.compile(r"\b(?:1[89]|20)\d\d[a-z]?\b|\[[\d,;\s–-]+\]|\b(?:fig(?:ure)?s?|tab(?:le)?s?|sections?|appendix|eqs?|equations?|studies|study|experiments?)\b\.?\s*"
                          r"S?\d+[a-z]?(?:\s*(?:,|and|–|-)\s*S?\d+[a-z]?)*", re.I)


class LeftOut(BaseModel):
    task: Task
    id: str
    reason: str


class PassageSelection(BaseModel):
    """jobs/passages/selection.json"""

    schema_version: Literal["1"] = "1"
    extraction: str
    sha256: str  # of the extraction the model read
    recipe: str  # its digest
    call: str
    left_out: list[LeftOut]


@dataclass(frozen=True)
class Chosen:
    """What the extractions read: ``scope(task)`` with who chose it, for the text with this hash."""

    sha256: str
    scopes: dict[Task, Scope] = field(default_factory=dict)
    selected: dict[Task, extract.Selected] = field(default_factory=dict)
    warning: str | None = None


def select(pkg: Package, extraction: str, *, profile: str | None = None, model: str | None = None, cancel: Event | None = None) -> Chosen | None:
    """Ask for the passages each extraction can do without; None: the text is short enough to read whole. Only a cancelled call raises: any other failure means the whole document."""
    recipe = recipes.default("passages")
    with pkg.locked():
        resource, doc = get_extraction(pkg, extraction)
    document, _ = listing_with_ids(doc, with_tables=False, exclude_backmatter=True)
    if len(document) < MIN_CHARS:
        return None
    call = None
    try:
        selection = _load(pkg, extraction, resource.hash, recipe.digest())
        if selection is None or not ai_settings.made_with(pkg, selection.call, profile, model):
            prompt = llm.render(recipe.prompt, {"document": document, "schema": recipe.schema_text, "instructions": ""}, required=("document", "schema"))
            # Recorded as a call for targets, whose recipe says what it was: a task of its own would make every existing package read-only.
            made = llm.run(pkg, "targets", prompt, profile_name=profile, instructions="", recipe=recipe.use(), schema=recipe.schema, model=model, cancel=cancel)
            call = made.id
            selection = PassageSelection(extraction=extraction, sha256=resource.hash, recipe=recipe.digest(), call=call,
                                         left_out=recipe.adapter(llm.output_json(made)).items)
        call = selection.call
        chosen = apply(doc, selection)
    except (ApiError, ValueError) as e:
        if isinstance(e, ApiError) and e.code == "llm_call_cancelled":
            raise
        reason = e.message if isinstance(e, ApiError) else str(e).splitlines()[0]
        call = call or (e.details.get("call") if isinstance(e, ApiError) and isinstance(e.details, dict) else None)
        log.warning("no passage selection for %s: %s", pkg.id, reason)
        whole = extract.Selected("fallback", call, note=reason)
        return Chosen(resource.hash, {"targets": Scope(), "actions": Scope()}, {"targets": whole, "actions": whole},
                      f"The passages to read could not be selected ({reason}). The extractions read the whole document.")
    pkg.path(FILE).parent.mkdir(parents=True, exist_ok=True)
    atomic_write(pkg.path(FILE), dump_json(selection))
    return chosen


def _load(pkg: Package, extraction: str, sha256: str, recipe: str) -> PassageSelection | None:
    try:
        found = PassageSelection.model_validate(pkg.read_json(FILE)) if pkg.path(FILE).is_file() else None
    except (ApiError, OSError, ValidationError, ValueError):
        return None
    return found if found and (found.extraction, found.sha256, found.recipe) == (extraction, sha256, recipe) else None


def apply(doc: Document, selection: PassageSelection) -> Chosen:
    """The scope of each extraction. Raises ValueError when a selection leaves an extraction without text."""
    out = Chosen(selection.sha256)
    for task in ("targets", "actions"):
        scope, left_out = _scope(doc, task, [x for x in selection.left_out if x.task == task])
        out.scopes[task] = scope
        out.selected[task] = extract.Selected("selection", selection.call, left_out)
    return out


def _below(doc: Document, section: str) -> list[str]:
    """The section and its subsections."""
    out: list[str] = []
    level = None
    for sec in doc.sections:
        if level is not None and sec.level <= level:
            break
        if sec.id == section:
            level = sec.level
        if level is not None:
            out.append(sec.id)
    return out


def _paths(doc: Document) -> dict[str, list[str]]:
    """Each section's heading after those of the sections it is in."""
    out, path = {}, []
    for sec in doc.sections:
        path = [(level, title) for level, title in path if level < sec.level] + [(sec.level, _NUMBERING.sub("", sec.title.strip()))]
        out[sec.id] = [title for _, title in path]
    return out


def _always_kept(doc: Document, task: Task) -> set[str]:
    """The paragraphs, figures and tables an extraction reads whatever the model says."""
    paths = _paths(doc)
    is_methods = {s for s, path in paths.items() if any(_METHODS.search(t) for t in path)}
    if task == "actions":
        sections = is_methods
        floats = {f.id for f in [*doc.figures, *doc.tables] if f.section in is_methods}
    else:
        sections = {s for s, path in paths.items() if any(_ABSTRACT.match(t) for t in path)}
        floats = {t.id for t in doc.tables if t.section not in is_methods and _prints_numbers(t)}
        floats |= {f.id for f in [*doc.figures, *doc.tables] if f.section in sections}
    return floats | {p.id for sec in doc.sections if sec.id in sections for p in sec.paragraphs}


def _prints_numbers(item: Table | str) -> bool:
    if isinstance(item, Table):
        return any(re.search(r"\d", cell) for row in item.rows for cell in row)
    return bool(re.search(r"\d", _NOT_RESULTS.sub(" ", item)))


def _scope(doc: Document, task: Task, entries: list[LeftOut]) -> tuple[Scope, list[dict[str, str]]]:
    backmatter = backmatter_sections(doc)
    floats = [f for f in [*doc.figures, *doc.tables] if f.section not in backmatter]
    inside: dict[str, set[str]] = {f.id: {f.id} for f in floats}
    for sec in doc.sections:
        if sec.id not in backmatter:
            inside |= {p.id: {p.id} for p in sec.paragraphs}
    own = {sec.id: {p.id for p in sec.paragraphs} | {f.id for f in floats if f.section == sec.id} for sec in doc.sections if sec.id not in backmatter}
    for sec_id in own:
        inside[sec_id] = set().union(*(own.get(s, set()) for s in _below(doc, sec_id)))
    kept = _always_kept(doc, task)
    reasons: dict[str, str] = {}
    for x in entries:
        for unit in inside.get(x.id, set()) - kept:
            reasons.setdefault(unit, x.reason)
    if not reasons:
        return Scope(), []
    scope = Scope()
    for sec in doc.sections:
        if sec.id not in own:
            continue
        units = inside[sec.id]
        if reasons.keys().isdisjoint(own[sec.id]) and (own[sec.id] or units - reasons.keys()):  # an empty heading above kept text stays too
            scope.sections.append(sec.id)
            continue
        scope.items += [s.id for p in sec.paragraphs if p.id not in reasons for s in p.sentences]
        scope.items += [f.id for f in floats if f.section == sec.id and f.id not in reasons]
    scope.items += [f.id for f in floats if f.section is None and f.id not in reasons]
    _, shown = listing_with_ids(doc, scope) if not scope.empty() else ("", set())
    if not any(ref_kind(i) == "sentence" and i.startswith("sec") for i in shown):
        raise ValueError(f"the selection leaves nothing to read for {task}")
    return scope, _summary(doc, entries, reasons, inside, own, shown)


def _summary(doc: Document, entries: list[LeftOut], reasons: Mapping[str, str], inside: Mapping[str, set[str]], own: Mapping[str, set[str]],
             shown: set[str]) -> list[dict[str, str]]:
    """What isn't shown, by the ids the model used where all of a passage is left out; figures and tables that the kept text mentions
    are shown after all."""
    gone = {u for u in reasons if u not in shown and not any(i.startswith(u + ".") for i in shown)}
    titles = {sec.id: sec.title for sec in doc.sections} | {f.id: f.label for f in [*doc.figures, *doc.tables]}
    out, told = [], set()
    order = {i: n for n, i in enumerate([i for sec in doc.sections if sec.id in own for i in (sec.id, *(p.id for p in sec.paragraphs))]
                                        + [f.id for f in [*doc.figures, *doc.tables]])}
    for x in entries:
        units = inside.get(x.id, set())
        for i in [x.id] if units and units <= gone else sorted(units & gone, key=order.__getitem__):
            if not (now := inside[i] - told):
                continue
            told |= now
            out.append({"id": i, "title": titles[i.split(".")[0]], "reason": x.reason})
    return sorted(out, key=lambda x: order[x["id"]])


def _unread_numbers(doc: Document, shown: set[str]) -> tuple[Scope, list[str]]:
    """What the target extraction wasn't shown but prints numbers: (as much as the follow-up reads, the rest)."""
    backmatter = backmatter_sections(doc)
    found: list[tuple[str, list[str], int]] = []
    for sec in doc.sections:
        for p in sec.paragraphs:
            text = " ".join(s.text for s in p.sentences)
            if sec.id not in backmatter and not any(s.id in shown for s in p.sentences) and _prints_numbers(text):
                found.append((p.id, [s.id for s in p.sentences], len(text)))
    for t in doc.tables:
        if t.id not in shown and t.section not in backmatter and _prints_numbers(t):
            found.append((t.id, [t.id], sum(len(c) + 1 for row in t.rows for c in row) + sum(len(c.text) for c in t.caption)))
    for f in doc.figures:
        text = " ".join(s.text for s in f.caption)
        if f.id not in shown and f.section not in backmatter and _prints_numbers(text):
            found.append((f.id, [f.id], len(text)))
    scope, rest, size = Scope(), [], 0
    for name, items, length in found:
        if size + length > FOLLOW_UP_CHARS:
            rest.append(name)
            continue
        scope.items += items
        size += length
    return scope, rest


def _follow_up_instructions(result: extract.Extracted) -> str:
    found = "\n".join(f"- {c.item.description}: {c.item.expected}" if c.item.type == "number" else f"- {c.item.description}"
                      for c in result.candidates if c.item is not None and not c.errors)
    return ("The passages above were set aside as unlikely to report results of this paper. Return only results of the paper's own analyses, "
            "if there are any. An empty list is a good answer. Don't repeat these, which were found in the rest of the paper:\n" + (found or "- (none)"))


def read(cur: Curation, extraction: str, chosen: Chosen | None, *, profile: str | None = None, model: str | None = None, cancel: Event | None = None,
         recipe: str | None = None, context: Mapping[str, str] | None = None) -> tuple[extract.Extracted, str, list[str]]:
    """``Curation.extract_only`` on the chosen passages (None: the whole document), then the follow-up for targets. Returns the result, the
    hash of the text and warnings."""
    task: Task = cur.spec.kind
    ask = {"profile": profile, "model": model, "cancel": cancel, "recipe": recipe, "context": context}
    if chosen is None:
        return *cur.extract_only(extraction, Scope(), **ask), []
    result, sha256 = cur.extract_only(extraction, chosen.scopes[task], selected=chosen.selected[task], **ask)
    if sha256 != chosen.sha256:
        raise conflict("extraction_changed", f"{extraction} changed while the model read it; nothing was added. Generate again to use its current text",
                       {"call": result.call.id, "extraction": extraction})
    if task != "targets" or chosen.selected[task].by != "selection":
        return result, sha256, []
    with cur.pkg.locked():
        _, doc = get_extraction(cur.pkg, extraction)
    shown = {i for part in (result.chunks or (result,)) if part.shown for i in part.shown.passages}
    scope, rest = _unread_numbers(doc, shown)
    warnings = []
    if rest:
        warnings.append(f"Not read for results, although they print numbers: {', '.join(rest)}.")
    if not scope.empty():
        try:
            more, _ = cur.extract_only(extraction, scope, selected=replace(chosen.selected[task], by="follow_up", left_out=[]),
                                       instructions=_follow_up_instructions(result), **ask)
            result = extract.with_follow_up(result, more)
        except ApiError as e:
            if e.code == "llm_call_cancelled":
                raise
            warnings.append(f"The passages set aside before could not be checked for results ({e.message}).")
    return result, sha256, warnings
