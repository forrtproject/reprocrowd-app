"""Extraction with a recipe, apart from saving (issue #269): a document, a recipe and a model in; the model's answer and the items
read from it out. Nothing here writes targets or actions: ``Curation.generate`` saves a result to a package, an experiment
keeps it in a folder of its own.

What is checked here needs only the document: the answer is JSON that the recipe's adapter can read, each item has the shape of
the task's item, and each cites only passages the prompt showed. What needs a package (item IDs, bundles, inputs, other targets,
an action's dependencies) is checked when the items are saved to one.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import Any, Mapping

from pydantic import BaseModel, ValidationError

from .. import llm
from ..errors import invalid, pydantic_errors
from ..extractions import Scope, check_scope, listing_with_ids
from ..package import Package
from ..schemas.common import LlmCall
from ..schemas.curation import ActionLlmItem, Rejected, TargetLlmItem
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

    @property
    def items(self) -> list[BaseModel]:
        """The candidates without errors."""
        return [c.item for c in self.candidates if not c.errors]

    @property
    def rejected(self) -> list[Rejected]:
        return [Rejected(item=c.raw, errors=c.errors) for c in self.candidates if c.errors]


def prompt(recipe: Recipe, doc: Document, scope: Scope = Scope(), *, instructions: str = "", template: str | None = None,
           context: Mapping[str, str] | None = None) -> tuple[str, set[str]]:
    """The prompt, and the ids of the passages it shows: the only ones the answer may cite. ``template``: the caller's prompt in
    place of the recipe's; ``context``: the values of ``CONTEXT[recipe.task]``."""
    check_scope(doc, scope)
    context = dict(context or {})
    missing = [k for k in CONTEXT[recipe.task] if k not in context]
    if missing:
        raise invalid("request_invalid", f"a {recipe.task} prompt needs {', '.join(missing)}", {"missing": missing})
    document, supplied = listing_with_ids(doc, scope)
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
        found = recipe.adapter(answer).items
    except ValueError as e:
        raise llm.output_invalid(call, "schema", [str(e)])
    index = doc.index()
    return Extracted(recipe, call, answer, [_candidate(recipe.task, raw, name, index, supplied) for raw in found])


def _candidate(task: Task, raw: Any, name: str, index: Mapping[str, object], supplied: set[str]) -> Candidate:
    try:
        item = ITEMS[task].model_validate(_sanitize_options(raw) if task == "targets" else raw)
    except ValidationError as e:
        return Candidate(raw, None, pydantic_errors(e))
    # A model can only cite what it was shown; another passage of the same extraction is a guess.
    errors = [f"refs: {r!r} is not in {name}" for r in item.refs if r not in index]
    errors += [f"refs: {r!r} is in {name} but not in the text supplied for this request" for r in item.refs if r in index and r not in supplied]
    return Candidate(raw, item, errors)


def _sanitize_options(raw: Any) -> Any:
    """A model's item with ``options`` that aren't a list of strings left out, before the item is validated: a malformed
    list of answers (a null or a number among them) drops the list, never the target."""
    if isinstance(raw, dict) and raw.get("options") is not None:
        opts = raw["options"]
        if not (isinstance(opts, list) and all(isinstance(o, str) for o in opts)):
            return raw | {"options": None}
    return raw
