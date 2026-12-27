"""Extraction recipes are immutable once published (issue #269)."""
from __future__ import annotations

import dataclasses
import itertools
import json
from pathlib import Path

import pytest

from reprocrowd import recipes
from reprocrowd.recipes import codenames
from reprocrowd.recipes.adapters import flat_targets
from reprocrowd.schemas import SCHEMAS
from reprocrowd.schemas.export import main

FLAT = recipes.RECIPES["targets/linen-lantern"]


@pytest.fixture
def root(tmp_path):
    """A backend root where the flat recipe is published."""
    assert recipes.problems(tmp_path, write=True, recipes=(FLAT,)) == []
    return tmp_path


def record(root: Path, recipe: recipes.Recipe) -> Path:
    return root / recipes.PUBLISHED / recipe.task / f"{recipe.codename}.json"


def test_a_published_recipe_cannot_change(root):
    changed = dataclasses.replace(FLAT, prompt=FLAT.prompt + " ")
    before = record(root, FLAT).read_bytes()
    for write in (False, True):  # export refuses too, and leaves the record alone
        [problem] = recipes.problems(root, write=write, recipes=(changed,))
        assert problem.startswith("targets/linen-lantern: its prompt, answer format or adapter changed after it was published")
    assert record(root, FLAT).read_bytes() == before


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


def test_a_flat_answer_without_its_list_is_refused():
    with pytest.raises(ValueError, match="expected an object with a 'targets' list"):
        flat_targets.convert({"actions": []})


def test_recipe_catalog_matches_the_active_definitions(client):
    catalog = client.get("/v1/recipes").json()
    assert {item["name"] for item in catalog} == set(recipes.RECIPES)
    assert {item["name"] for item in catalog if item["default"]} == set(recipes.DEFAULTS.values())
    for item in catalog:
        recipe = recipes.RECIPES[item["name"]]
        assert item["task"] == recipe.task
        assert item["description"] == recipe.description and recipe.description.strip()
        assert item["prompt"] == recipe.prompt
        assert item["schema_name"] == recipe.schema
        assert item["adapter_name"] == f"{recipe.adapter.__module__}.{recipe.adapter.__name__}"
        assert item["derived_from"] == recipe.derived_from
        assert item["schema_text"] == recipe.schema_text
        assert item["adapter_source"] == recipe.adapter_source
        assert item["digest"] == recipe.digest()


def test_the_default_action_recipe_asks_for_a_flat_list_of_methods_units():
    """Actions are methods units linked to passages, inputs and targets; which step uses which is the workflow code's."""
    from reprocrowd.recipes.adapters import flat_compact_actions

    recipe = recipes.default("actions")
    assert recipe.schema == "action-flat-llm-output" and recipe.adapter is flat_compact_actions.convert
    assert recipe.derived_from == "actions/starry-copper-plover" and not flat_compact_actions.WITH_TABLES
    item = json.loads(recipe.schema_text)["$defs"]["ActionFlatLlmItem"]
    assert set(item["properties"]) == {"kind", "summary", "refs", "inputs", "produces"}
    assert "analysis workflow code" in recipe.prompt and "Do not give actions keys" in recipe.prompt
    with pytest.raises(ValueError, match="expected an object with an 'actions' list"):
        flat_compact_actions.convert({"targets": []})


def test_an_older_action_recipes_key_and_depends_on_are_dropped():
    """Every action recipe's items are read as flat methods units, so a published recipe that still asks for keys and
    dependencies keeps working: what it says about the order of the steps is left out."""
    from reprocrowd.recipes import extract

    raw = {"key": "A2", "kind": "analysis", "summary": "Run the t-test", "refs": ["s1"], "depends_on": ["A1"], "produces": ["T001"]}
    c = extract._candidate("actions", raw, "ex", {"s1": ("sentence", None)}, {"s1"})
    assert c.errors == [] and c.raw == raw
    assert c.item.model_dump() == {"kind": "analysis", "summary": "Run the t-test", "refs": ["s1"], "inputs": [], "produces": ["T001"]}
