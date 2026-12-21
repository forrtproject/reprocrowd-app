"""Extraction with a recipe, apart from saving (issue #269): a document, a recipe and a model in; the model's answer and the items
read from it out. Nothing here writes targets or actions: ``Curation.generate`` saves a result to a package, an experiment
keeps it in a folder of its own.

What is checked here needs only the document: the answer is JSON that the recipe's adapter can read, each item has the shape of
the task's item, and each cites only passages the prompt showed. Where a recipe groups items into bundles, each bundle is checked
the same way, and its key, parent and items must fit together in the answer; a bundle that doesn't is rejected with everything in it
and below it. What needs a package (item IDs, bundles, inputs, other targets,
an action's dependencies) is checked when the items are saved to one.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import Any, Mapping

from pydantic import BaseModel, ValidationError

from .. import llm
from ..cycles import find_cycle
from ..errors import invalid, pydantic_errors
from ..extractions import Scope, check_scope, effective_scope, listing_with_ids
from ..package import Package
from ..schemas.common import LlmCall
from ..schemas.curation import ActionLlmItem, BundledTargetLlmItem, BundleLlmItem, Rejected, TargetLlmItem
from ..schemas.document import Document
from . import Recipe, Task

#: The shape of one item of each task, whatever the answer format of the recipe.
ITEMS: dict[Task, type[BaseModel]] = {"targets": TargetLlmItem, "actions": ActionLlmItem}

#: What a prompt shows besides the document and the answer format: an action prompt lists the package's inputs and targets.
CONTEXT: dict[Task, tuple[str, ...]] = {"targets": (), "actions": ("inputs", "targets")}


@dataclass(frozen=True)
class Candidate:
    """One item the recipe's adapter found in the answer."""

    raw: Any  # as the adapter gave it
    item: BaseModel | None  # as the task's item (TargetLlmItem, ActionLlmItem); None when it isn't one
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Extracted:
    recipe: Recipe
    call: LlmCall  # the model's answer is in call.output; the call's files are in llm-calls/<call.id>/
    answer: Any  # the JSON read from the answer
    candidates: list[Candidate]  # in the answer's order
    #: The bundles the candidates are in (as BundleLlmItem), in the answer's order; empty when the recipe doesn't group items.
    bundles: list[Candidate] = field(default_factory=list)
    #: The effective scope shown to the model (records kept sections/floats when unscoped backmatter exclusion omitted sections).
    scope: Scope = field(default_factory=Scope)

    @property
    def items(self) -> list[BaseModel]:
        """The candidates without errors."""
        return [c.item for c in self.candidates if not c.errors]

    @property
    def rejected(self) -> list[Rejected]:
        """Bundles first, then items."""
        return [Rejected(item=c.raw, errors=c.errors) for c in self.bundles + self.candidates if c.errors]


def prompt(recipe: Recipe, doc: Document, scope: Scope = Scope(), *, instructions: str = "", template: str | None = None,
           context: Mapping[str, str] | None = None) -> tuple[str, set[str]]:
    """The prompt, and the ids of the passages it shows: the only ones the answer may cite. ``template``: the caller's prompt in
    place of the recipe's; ``context``: the values of ``CONTEXT[recipe.task]``."""
    check_scope(doc, scope)
    context = dict(context or {})
    missing = [k for k in CONTEXT[recipe.task] if k not in context]
    if missing:
        raise invalid("request_invalid", f"a {recipe.task} prompt needs {', '.join(missing)}", {"missing": missing})
    document, supplied = listing_with_ids(doc, scope, exclude_backmatter=True)
    values = {
        "document": document,
        "schema": recipe.schema_text,
        "instructions": f"\nAdditional instructions:\n{instructions.strip()}\n" if instructions.strip() else "",
    } | {k: context[k] for k in CONTEXT[recipe.task]}
    required = ("document", "schema") + CONTEXT[recipe.task]
    return llm.render(template if template is not None else recipe.prompt, values, required=required), supplied


def extract(recipe: Recipe, doc: Document, name: str, *, calls: Package | Path, scope: Scope = Scope(), instructions: str = "",
            template: str | None = None, context: Mapping[str, str] | None = None, profile: str | None = None,
            model: str | None = None, cancel: Event | None = None) -> Extracted:
    """Ask a model for ``recipe.task`` in ``doc``, the extraction called ``name``. ``calls``: the package the call is made for, or
    the folder whose llm-calls/ gets its record (``llm.run_outside``). The other arguments are as for ``prompt``.

    Raises the errors of ``llm.run``, and ``llm_output_invalid`` when the answer isn't JSON or its adapter can't read it."""
    text, supplied = prompt(recipe, doc, scope, instructions=instructions, template=template, context=context)
    shown_scope = effective_scope(doc, scope, exclude_backmatter=True, supplied=supplied)
    common = {"profile_name": profile, "instructions": instructions, "recipe": recipe.use(template), "schema": recipe.schema,
              "model": model, "cancel": cancel}
    if isinstance(calls, Package):
        call = llm.run(calls, recipe.task, text, **common)
    else:
        call = llm.run_outside(calls, recipe.task, text, **common)
    # The call succeeded; problems from here on are the output's fault.
    try:
        answer = llm.output_json(call)
    except ValueError as e:
        raise llm.output_invalid(call, "json", [str(e)])
    try:
        found = recipe.adapter(answer)
    except ValueError as e:
        raise llm.output_invalid(call, "schema", [str(e)])
    index = doc.index()
    if found.bundles is None:
        return Extracted(recipe, call, answer, [_candidate(recipe.task, raw, name, index, supplied) for raw in found.items], scope=shown_scope)
    bundles = _bundles(found.bundles, name, index, supplied)
    by_key = {c.item.key: c for c in bundles if c.item is not None}
    unreadable = {c.raw["key"] for c in bundles if c.item is None and isinstance(c.raw, dict) and isinstance(c.raw.get("key"), str)}
    items = []
    for raw in found.items:
        c = _candidate(recipe.task, raw, name, index, supplied, BundledTargetLlmItem)
        if c.item is not None and c.item.bundle is not None:
            if c.item.bundle in unreadable - set(by_key) or (c.item.bundle in by_key and by_key[c.item.bundle].errors):
                c.errors.append(f"bundle: bundle {c.item.bundle!r} was rejected")
            elif c.item.bundle not in by_key:
                c.errors.append(f"bundle: no bundle {c.item.bundle!r} in the answer")
        items.append(c)
    return Extracted(recipe, call, answer, items, bundles, scope=shown_scope)


def _candidate(task: Task, raw: Any, name: str, index: Mapping[str, object], supplied: set[str],
               model: type[BaseModel] | None = None) -> Candidate:
    """``raw`` as ``model`` (default the task's item), and what is wrong with its refs."""
    try:
        item = (model or ITEMS[task]).model_validate(_sanitize_options(raw) if task == "targets" else raw)
    except ValidationError as e:
        return Candidate(raw, None, pydantic_errors(e))
    # A model can only cite what it was shown; another passage of the same extraction is a guess.
    errors = [f"refs: {r!r} is not in {name}" for r in item.refs if r not in index]
    errors += [f"refs: {r!r} is in {name} but not in the text supplied for this request" for r in item.refs if r in index and r not in supplied]
    return Candidate(raw, item, errors)


def _bundles(found: list[Any], name: str, index: Mapping[str, object], supplied: set[str]) -> list[Candidate]:
    """The bundles of an answer, checked like items, then together: a key used twice (which of them an item means can't be told, so
    all of them are rejected), a parent that isn't in the answer, a cycle, and every bundle below a rejected one."""
    out = [_candidate("targets", raw, name, index, supplied, BundleLlmItem) for raw in found]
    keys = Counter(c.item.key for c in out if c.item is not None)
    for c in out:
        if c.item is not None and keys[c.item.key] > 1:
            c.errors.append(f"key: {c.item.key!r} is the key of {keys[c.item.key]} bundles")
    first = {c.item.key: c for c in out if c.item is not None}  # one per key; for a key used twice, a rejected one
    for c in first.values():
        if c.item.parent is not None and c.item.parent not in first:
            c.errors.append(f"parent: no bundle {c.item.parent!r} in the answer")
    parents = {k: [c.item.parent] if c.item.parent in first else [] for k, c in first.items()}
    while cycle := find_cycle(parents):
        for k in set(cycle):
            first[k].errors.append(f"parent: cycle {' → '.join(cycle)}")
            parents[k] = []
    rejected = {k for k, c in first.items() if c.errors}
    while below := [k for k, c in first.items() if k not in rejected and c.item.parent in rejected]:
        for k in below:
            first[k].errors.append(f"parent: bundle {first[k].item.parent!r} was rejected")
            rejected.add(k)
    return out


def _sanitize_options(raw: Any) -> Any:
    """A model's item with ``options`` that aren't a list of strings left out, before the item is validated: a malformed
    list of answers (a null or a number among them) drops the list, never the target."""
    if isinstance(raw, dict) and raw.get("options") is not None:
        opts = raw["options"]
        if not (isinstance(opts, list) and all(isinstance(o, str) for o in opts)):
            return raw | {"options": None}
    return raw
