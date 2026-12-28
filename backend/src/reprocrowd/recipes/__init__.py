"""Extraction recipes: named, immutable ways of asking a model for targets or actions (issue #269), or for the passages that each of
these two extractions reads (``passages``: see ``reprocrowd.passages``), which numbers report the same result (``same-results``:
see ``reprocrowd.same_results``), what the paper's main claims rest on (``main-claims``: see ``reprocrowd.main_claims``), or how well
the paper specifies each step (``step-settings``: see ``reprocrowd.step_settings``).

A recipe bundles a prompt, the answer format it asks for (a ``prompt`` schema in SCHEMAS) and the adapter that turns such an
answer into items. Recipes are alternatives, not versions of one another, so they have codenames rather than numbers; what a
recipe does is in its description. Each task has one default, set apart from the recipes: changing it renames nothing.

A published recipe (one on ``main``) never changes: a different prompt, answer format or adapter is a new recipe, with a new
codename and ``derived_from``. ``published/<task>/<codename>.json`` holds each recipe's digest; ``reprocrowd-schemas export``
writes the record of a new recipe, ``check`` fails when a recipe no longer has the digest it was published with, and CI refuses
changes to the records. They stay when a recipe is retired, so that no codename is used twice.

``recipes.extract`` asks a model with a recipe and reads the answer, without saving it; ``Curation.generate`` saves the result to a
package, ``Workspace.extract`` leaves it to the caller.

To add one: put its prompt in ``prompts/``, write or pick an adapter in ``adapters/``, draw a codename with
``python -m reprocrowd.recipes.codenames``, add it to ``_ALL`` and run ``export``.
"""
from __future__ import annotations

import hashlib
import inspect
import json
from collections import Counter
from dataclasses import dataclass, replace
from importlib import resources
from pathlib import Path
from typing import Literal

from ..errors import ApiError
from ..schemas import json_schema
from ..schemas.common import RecipeUse
from .adapters import Adapter, compact_actions, compact_nested_targets, compact_targets, flat_actions, flat_compact_actions, flat_targets, main_claims, nested_targets, passage_selection, same_results, step_settings

Task = Literal["targets", "actions", "passages", "same-results", "main-claims", "step-settings"]


@dataclass(frozen=True)
class Recipe:
    task: Task
    codename: str
    description: str
    prompt: str  # the template, with $placeholders
    schema: str  # name in SCHEMAS of the answer format
    adapter: Adapter
    derived_from: str | None = None

    @property
    def name(self) -> str:
        return f"{self.task}/{self.codename}"

    @property
    def schema_text(self) -> str:
        """The answer format as the prompt shows it."""
        return json.dumps(json_schema(self.schema), indent=1)

    @property
    def adapter_source(self) -> str:
        return _source(self.adapter)

    def digest(self) -> str:
        """Hash of the prompt, the answer format as sent (its wording is part of the prompt) and the adapter's source file. Code
        that every recipe's items go through afterwards, such as their validation, isn't covered."""
        parts = {"prompt": self.prompt, "schema": self.schema_text,
                 "adapter": {"function": self.adapter.__name__, "source": self.adapter_source}}
        return "sha256:" + hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def use(self, prompt: str | None = None) -> RecipeUse:
        """The record of a run with this recipe, or with a caller's ``prompt`` in place of its own."""
        used = self if prompt is None else replace(self, prompt=prompt)
        return RecipeUse(name=self.name, digest=used.digest(), custom_prompt=prompt is not None)


def _source(adapter: Adapter) -> str:
    path = inspect.getsourcefile(adapter)
    if path is None:
        raise ValueError(f"the adapter {adapter!r} has no source file")
    return Path(path).read_text(encoding="utf-8")  # universal newlines: the same on a Windows checkout


def _prompt(name: str) -> str:
    return resources.files(__name__).joinpath("prompts", f"{name}.md").read_text(encoding="utf-8")


_ALL = (
    Recipe("targets", "linen-lantern",
        "Lists each result separately, even when several numbers describe the same finding. The model reads all "
        "selected passages together and transcribes table rows.",
        _prompt("targets-flat"), "target-llm-output", flat_targets.convert),
    Recipe("targets", "coastal-island",
        "Groups related results, such as an estimate and its confidence interval, under one finding. The model reads "
        "all selected passages together and transcribes table rows.",
        _prompt("targets-nested"), "target-nested-llm-output", nested_targets.convert, derived_from="targets/linen-lantern"),
    Recipe("targets", "windy-russet-thicket",
        "Lists each result separately and copies table rows directly from the parsed paper. Long selections can be "
        "split into sections that the model reads in parallel.",
        _prompt("targets-compact"), "target-llm-output", compact_targets.convert, derived_from="targets/linen-lantern"),
    Recipe("targets", "rainy-silver-acorn",
        "Lists each result separately and copies table rows from the paper. Keeps plots of findings and analysed sample "
        "sizes while skipping explanatory diagrams, worked examples and screening counts.",
        _prompt("targets-rainy-silver-acorn"), "target-llm-output", compact_targets.convert,
           derived_from="targets/windy-russet-thicket"),
    Recipe("targets", "inland-slate-thistle",
        "Groups related results by finding and copies table rows directly from the parsed paper. On long selections, "
        "the model may read sections separately, so a finding can appear in more than one group.",
        _prompt("targets-inland-slate-thistle"), "target-nested-compact-llm-output", compact_nested_targets.convert,
           derived_from="targets/windy-russet-thicket"),
    Recipe("passages", "inland-amber-ember",
        "Suggests which passages to skip when extracting results and which to skip when planning the analysis. It "
        "gives a reason for each omission and uses captions to judge tables.",
        _prompt("passages-inland-amber-ember"), "passage-selection-llm-output", passage_selection.convert),
    Recipe("same-results", "autumn-linen-cavern",
        "Finds numbers that report the same result in different places, such as the text and a table. The model sees "
        "the context with the values hidden, so it can link results even when rounding differs.",
        _prompt("same-results-autumn-linen-cavern"), "same-results-llm-output", same_results.convert),
    Recipe("main-claims", "wooded-velvet-meadow",
        "Summarizes the paper’s main claims and links each one to the estimates that directly support it. Use these "
        "links to decide which results to check.",
        _prompt("main-claims-wooded-velvet-meadow"), "main-claims-llm-output", main_claims.convert),
    Recipe("step-settings", "inland-jade-dune",
        "Identifies choices that could change each step’s results, such as how to calculate a confidence interval. "
        "With results hidden, the model checks how clearly the paper specifies each choice.",
        _prompt("step-settings-inland-jade-dune"), "step-settings-llm-output", step_settings.convert),
    Recipe("actions", "mossy-lantern",
        "Turns the reported methods into a sequence of preparation and analysis steps, following the paper’s order "
        "where possible. It leaves the choice of starting dataset open.",
        _prompt("actions-mossy-lantern"), "action-llm-output", flat_actions.convert),
    Recipe("actions", "foggy-linen-hare",
        "Plans how to rebuild the analysis from the least processed data available, including exclusions, joins and "
        "scoring. The model can see the numbers in selected tables.",
        _prompt("actions"), "action-llm-output", flat_actions.convert, derived_from="actions/mossy-lantern"),
    Recipe("actions", "starry-copper-plover",
        "Plans how to rebuild the analysis from the least processed data available, including exclusions, joins and "
        "scoring. The model sees table captions and skips grids of numeric cells.",
        _prompt("actions-compact"), "action-llm-output", compact_actions.convert, derived_from="actions/foggy-linen-hare"),
    Recipe("actions", "snowy-lilac-cove",
        "Plans how to rebuild the analysis from the least processed data available, as steps linked to their passages, "
        "input files and results, leaving their order to the analysis code. The model sees table captions and skips grids of numeric cells.",
        _prompt("actions-flat-compact"), "action-flat-llm-output", flat_compact_actions.convert,
           derived_from="actions/starry-copper-plover"),
)
RECIPES: dict[str, Recipe] = {r.name: r for r in _ALL}
DEFAULTS: dict[Task, str] = {"targets": "targets/rainy-silver-acorn", "actions": "actions/snowy-lilac-cove",
                              "passages": "passages/inland-amber-ember", "same-results": "same-results/autumn-linen-cavern",
                              "main-claims": "main-claims/wooded-velvet-meadow",
                              "step-settings": "step-settings/inland-jade-dune"}

#: Where the records of published recipes are, from the backend's root.
PUBLISHED = Path("src") / "reprocrowd" / "recipes" / "published"


def default(task: Task) -> Recipe:
    return RECIPES[DEFAULTS[task]]


def get(name: str | None, task: Task | None = None) -> Recipe:
    """The registered recipe called ``name`` (for ``task``, if given), or the task's default when ``name`` is None."""
    if name is None and task is not None:
        return default(task)
    found = RECIPES.get(name or "")
    if found is None or (task is not None and found.task != task):
        known = [n for n, r in RECIPES.items() if task is None or r.task == task]
        raise ApiError(400, "unknown_recipe", f"no {task + ' ' if task else ''}recipe {name!r}; registered: {', '.join(known)}", {"recipes": known})
    return found


def problems(root: Path, *, write: bool, recipes: tuple[Recipe, ...] = _ALL) -> list[str]:
    """Recipes that changed after they were published, codenames used twice, unknown origins, and (when not writing) recipes
    without a record. Writing adds the record of a new recipe, unless a name is wrong; it never changes an existing one."""
    names = {r.name for r in recipes} | {f"{p.parent.name}/{p.stem}" for p in (root / PUBLISHED).glob("*/*.json")}
    registered = Counter(r.name for r in recipes)
    codenames = Counter(n.split("/")[1] for n in names)
    out = [f"{n}: registered more than once" for n, k in registered.items() if k > 1]
    out += [f"{c}: the codename of more than one recipe, current or retired" for c, k in codenames.items() if k > 1]
    out += [f"{r.name}: derived from {r.derived_from}, which is no recipe, current or retired" for r in recipes
            if r.derived_from is not None and r.derived_from not in names - {r.name}]
    write = write and not out
    for r in recipes:
        path, digest = root / PUBLISHED / r.task / f"{r.codename}.json", r.digest()
        if not path.exists():
            if write:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"recipe": r.name, "digest": digest}, indent=2) + "\n", encoding="utf-8")
            else:
                out.append(f"{r.name}: no record yet; run export")
        elif json.loads(path.read_text(encoding="utf-8"))["digest"] != digest:
            out.append(f"{r.name}: its prompt, answer format or adapter changed after it was published; keep it as it was and add a "
                       "new recipe with a new codename")
    return out
