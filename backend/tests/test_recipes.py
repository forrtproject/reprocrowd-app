"""Extraction recipes are immutable once published (issue #269)."""
from __future__ import annotations

import dataclasses
import itertools
import json
from pathlib import Path

import pytest

from reprocrowd import recipes
from reprocrowd.recipes import codenames
from reprocrowd.recipes.adapters import flat_actions, flat_targets
from reprocrowd.schemas import SCHEMAS
from reprocrowd.schemas.export import main

BACKEND = Path(__file__).resolve().parents[1]
FLAT = recipes.RECIPES["targets/linen-lantern"]


@pytest.fixture
def root(tmp_path):
    """A backend root where the flat recipe is published."""
    assert recipes.problems(tmp_path, write=True, recipes=(FLAT,)) == []
    return tmp_path


def record(root: Path, recipe: recipes.Recipe) -> Path:
    return root / recipes.PUBLISHED / recipe.task / f"{recipe.codename}.json"


def test_the_registered_recipes_are_as_published():
    assert recipes.problems(BACKEND, write=False) == []


def test_each_task_has_a_default_for_it():
    assert set(recipes.DEFAULTS) == {"targets", "actions", "passages", "same-results", "main-claims", "step-settings"}
    assert all(recipes.default(task).task == task for task in recipes.DEFAULTS)


def test_recipes_ask_for_a_prompt_format():
    assert all(SCHEMAS[r.schema].kind == "prompt" for r in recipes.RECIPES.values())


def other_adapter(answer):
    return flat_targets.convert(answer)


@pytest.mark.parametrize("change", [{"prompt": FLAT.prompt + " "}, {"schema": "action-llm-output"}, {"adapter": flat_actions.convert},
                                    {"adapter": other_adapter}])
def test_a_published_recipe_cannot_change(root, change):
    changed = dataclasses.replace(FLAT, **change)
    before = record(root, FLAT).read_bytes()
    for write in (False, True):  # export refuses too, and leaves the record alone
        [problem] = recipes.problems(root, write=write, recipes=(changed,))
        assert problem.startswith("targets/linen-lantern: its prompt, answer format or adapter changed after it was published")
    assert record(root, FLAT).read_bytes() == before


def test_the_description_is_not_part_of_the_digest(root):
    assert recipes.problems(root, write=False, recipes=(dataclasses.replace(FLAT, description="reworded"),)) == []


def test_a_new_recipe_needs_a_record(root):
    new = dataclasses.replace(FLAT, codename="amber-acorn", derived_from=FLAT.name)
    assert recipes.problems(root, write=False, recipes=(FLAT, new)) == ["targets/amber-acorn: no record yet; run export"]
    assert recipes.problems(root, write=True, recipes=(FLAT, new)) == []
    assert json.loads(record(root, new).read_text()) == {"recipe": "targets/amber-acorn", "digest": FLAT.digest()}


def test_a_codename_is_used_once_even_after_its_recipe_is_retired(root):
    again = dataclasses.replace(recipes.default("actions"), codename=FLAT.codename)
    problems = recipes.problems(root, write=True, recipes=(again,))  # FLAT is no longer registered, but its record stays
    assert problems[0] == "linen-lantern: the codename of more than one recipe, current or retired"
    assert not record(root, again).exists()  # a refused recipe leaves no record behind
    assert recipes.problems(root, write=False, recipes=(FLAT, FLAT)) == ["targets/linen-lantern: registered more than once"]


def test_a_recipe_derives_from_one_that_exists_or_existed(root):
    new = dataclasses.replace(FLAT, codename="amber-acorn", derived_from="targets/windy-willow")
    [problem, _] = recipes.problems(root, write=True, recipes=(new,))
    assert problem == "targets/amber-acorn: derived from targets/windy-willow, which is no recipe, current or retired"
    assert recipes.problems(root, write=True, recipes=(dataclasses.replace(new, derived_from=FLAT.name),)) == []  # FLAT is retired here


def test_check_and_export_cover_recipes(tmp_path, capsys):
    assert main(["export", str(tmp_path)]) == 0
    assert main(["check", str(tmp_path)]) == 0
    record(tmp_path, FLAT).unlink()
    assert main(["check", str(tmp_path)]) == 1
    assert "targets/linen-lantern: no record yet; run export" in capsys.readouterr().err


def test_new_codenames_avoid_every_published_one():
    taken = codenames.published()
    assert {r.codename for r in recipes.RECIPES.values()} <= taken
    lists = (codenames.QUALITIES, codenames.COLOURS, codenames.NOUNS)
    words = [w for words in lists for w in words]
    assert len(words) == len(set(words))  # no word twice, so no name like copper-copper-heron
    every = {"-".join(name) for name in itertools.product(*lists)}
    assert codenames.new_codename(every - {"misty-copper-heron"}) == "misty-copper-heron"


@pytest.mark.parametrize("answer", [None, [], {}, {"targets": None}, {"actions": []}])
def test_a_flat_answer_without_its_list_is_refused(answer):
    with pytest.raises(ValueError, match="expected an object with a 'targets' list"):
        flat_targets.convert(answer)
