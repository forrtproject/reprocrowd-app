"""The nested target recipe, targets/coastal-island (issue #269): findings come as bundles holding their numbers, tables and figures
apart, and are saved as one target per number with the bundles of issue #288.

The scenario model answers it with a comparison B1 (A minus B, 14.30 ms) above the group means B2 (512.40) and B3 (498.10), and
Table 1 in B1.
"""
from __future__ import annotations

import json

import pytest

from reprocrowd import ApiError, llm, recipes
from reprocrowd.curation import Curation
from reprocrowd.recipes import extract
from reprocrowd.recipes.adapters import nested_targets
from test_automation import client, new_package  # noqa: F401  (client is a fixture)
from test_library import _no_user_file, ready, settings, ws  # noqa: F401  (fixtures)

NESTED = recipes.RECIPES["targets/coastal-island"]
FLAT = recipes.RECIPES["targets/linen-lantern"]
OUTSIDE = "but not in the text supplied for this request"


@pytest.fixture
def pkg(ws, tmp_path):
    return ready(ws, tmp_path / "pkg")


def bundle(key, parent=None, numbers=(), **more):
    return {"key": key, "parent": parent, "kind": "descriptive", "description": f"finding {key}", "refs": ["sec3.p1.s1"],
            "numbers": list(numbers), **more}


def point(value, **more):
    return {"role": "point", "expected": value, **more}


def stored(pkg):
    """targets.json, with its bundles (the library has no method for them yet)."""
    return Curation(pkg._pkg, "targets").load()


def answer(monkeypatch, out):
    monkeypatch.setattr(llm, "output_json", lambda call: out)


# ---------- the recipe ----------


def test_the_nested_prompt_differs_from_the_flat_one_only_in_its_shape_guidelines():
    """So that a comparison of the two changes only the answer's shape (issue #269)."""
    flat, nested = FLAT.prompt.splitlines(), NESTED.prompt.splitlines()
    shape = [line for line in flat if line.startswith("- One item per distinct reported number")]
    assert len(shape) == 1
    start = flat.index(shape[0])
    end = nested.index(flat[start + 1])  # the first guideline both share after the shape
    assert nested[:start] + nested[end:] == flat[:start] + flat[start + 1:]
    assert all(line.startswith("- ") for line in nested[start:end]) and "bundles" in nested[start]
    assert NESTED.derived_from == FLAT.name and NESTED.schema == "target-nested-llm-output"


def test_the_adapter_makes_one_target_per_number_finding_table_and_figure():
    out = {"bundles": [
        {"key": "B1", "kind": "comparison", "description": "Mean difference in mouth opening", "refs": ["s1"],
         "numbers": [point("5.2", unit="mm"), {"role": "interval_lower", "label": "95% CI", "expected": "3.1", "refs": ["s2"]},
                     {"role": "statistic", "label": "t", "expected": "4.5"}, {"role": "p_value", "expected": ".002", "comparator": "<"}],
         "findings": [{"expected": "significant", "options": ["significant", "not significant"]}]},
        {"key": "B2", "parent": "B1", "kind": "descriptive", "description": "Mean before", "refs": ["s1"], "numbers": [point("20")]},
    ], "tables": [{"description": "Outcomes", "expected": [["a"]], "refs": ["tab1"], "bundle": "B1"}],
        "figures": [{"description": "Trend", "refs": ["fig1"]}]}
    converted = nested_targets.convert(out)
    assert [b["key"] for b in converted.bundles] == ["B1", "B2"] and "numbers" not in converted.bundles[0]
    assert [(i["type"], i["description"], i.get("bundle"), i.get("role")) for i in converted.items] == [
        ("number", "Mean difference in mouth opening", "B1", "point"),
        ("number", "Mean difference in mouth opening, lower bound of the interval (95% CI)", "B1", "interval_lower"),
        ("number", "Mean difference in mouth opening, test statistic (t)", "B1", "statistic"),
        ("number", "Mean difference in mouth opening, p-value", "B1", "p_value"),
        ("categorical", "Mean difference in mouth opening", "B1", None),
        ("number", "Mean before", "B2", "point"),
        ("table", "Outcomes", "B1", None),
        ("figure", "Trend", None, None),
    ]
    numbers = [i for i in converted.items if i["type"] == "number"]
    assert [i["refs"] for i in numbers] == [["s1"], ["s2"], ["s1"], ["s1"], ["s1"]]  # a number's own refs, else its bundle's
    assert numbers[0]["unit"] == "mm" and numbers[3]["comparator"] == "<"
    assert converted.items[-1]["expected"] is None


@pytest.mark.parametrize("out", [{"targets": []}, [], {"bundles": [], "tables": {}}])
def test_an_answer_that_is_not_nested_is_refused_as_a_whole(out):
    with pytest.raises(ValueError):
        nested_targets.convert(out)


def test_a_flat_recipe_groups_nothing():
    assert FLAT.adapter({"targets": []}).bundles is None


# ---------- checks in the answer ----------


def test_a_package_run_saves_bundles_with_ids_parents_roles_and_its_run(pkg):
    extraction, = pkg.extractions()
    run = pkg.extract_targets(extraction.name, recipe="targets/coastal-island")
    assert run.call.recipe == NESTED.use() and run.rejected == []
    assert [(e.base.id, e.base.type, e.base.expected, e.base.bundle, e.base.role) for e in run.entries] == [
        ("T001", "number", 14.3, "B001", "point"), ("T002", "number", 512.4, "B002", "point"), ("T003", "number", 498.1, "B003", "point"),
        ("T004", "table", [["Group", "M"], ["A", "512.40"], ["B", "498.10"]], "B001", None)]
    assert run.entries[1].base.description == "Mean response time in group A"
    f = stored(pkg)
    assert [(b.id, b.parent, b.kind, b.measure, b.run, [r.id for r in b.refs]) for b in f.bundles] == [
        ("B001", None, "comparison", "mean difference", "run1", ["sec3.p1.s2"]),
        ("B002", "B001", "descriptive", "mean", "run1", ["sec3.p1.s1"]),
        ("B003", "B001", "descriptive", "mean", "run1", ["sec3.p1.s1"])]
    assert f.last_bundle == 3

    again = pkg.extract_targets(extraction.name, recipe="targets/coastal-island")
    assert [e.base.bundle for e in again.entries] == ["B004", "B005", "B006", "B004"]
    assert [b.run for b in stored(pkg).bundles][3:] == ["run2"] * 3

    frozen = pkg.freeze_targets()
    assert [b.id for b in frozen.bundles] == ["B001", "B002", "B003", "B004", "B005", "B006"]


def test_bundles_are_checked_together_and_a_rejected_one_takes_what_is_in_it(ws, pkg, tmp_path, monkeypatch):
    extraction, = pkg.extractions()
    doc = pkg.path / extraction.path
    answer(monkeypatch, {"bundles": [
        bundle("B1", numbers=[point("512.40")]),
        bundle("B1", numbers=[point("1")]),  # the key again
        bundle("B2", "B9", numbers=[point("2")]),  # no such parent
        bundle("B3", "B4"), bundle("B4", "B3", numbers=[point("3")]),  # a cycle
        bundle("B5", refs=["sec3.p1.s2"]),  # cites what the prompt didn't show
        bundle("B6", "B5", numbers=[point("4")]),  # below a rejected bundle
        bundle("B7", "B6", numbers=[point("5")]),  # further below
    ], "tables": [{"description": "t", "expected": [["a"]], "refs": ["sec3.p1.s1"], "bundle": "B8"}]})
    result = ws.extract(doc, tmp_path / "experiment", recipe="targets/coastal-island", items=["sec3.p1.s1"])
    assert [(c.item.key if c.item else None, c.errors) for c in result.bundles] == [
        ("B1", ["key: 'B1' is the key of 2 bundles"]),
        ("B1", ["key: 'B1' is the key of 2 bundles"]),
        ("B2", ["parent: no bundle 'B9' in the answer"]),
        ("B3", ["parent: cycle B3 → B4 → B3"]),
        ("B4", ["parent: cycle B3 → B4 → B3"]),
        ("B5", [f"refs: 'sec3.p1.s2' is in {doc.name.removesuffix('.json')} {OUTSIDE}"]),
        ("B6", ["parent: bundle 'B5' was rejected"]),
        ("B7", ["parent: bundle 'B6' was rejected"]),
    ]
    assert result.items == []
    by_value = {c.raw.get("expected") if isinstance(c.raw.get("expected"), str) else "table": c.errors for c in result.candidates}
    assert by_value["512.40"] == by_value["1"] == ["bundle: bundle 'B1' was rejected"]  # which of the two is meant can't be told
    assert by_value["2"] == ["bundle: bundle 'B2' was rejected"]
    assert by_value["4"] == ["bundle: bundle 'B6' was rejected"]
    assert by_value["table"] == ["bundle: no bundle 'B8' in the answer"]
    assert len(result.rejected) == 8 + 7  # bundles first, then items
    assert result.rejected[0].item["key"] == "B1" and result.rejected[-1].item["type"] == "table"


def test_a_bundle_in_which_nothing_was_accepted_is_rejected_and_leaves_no_gap(pkg, monkeypatch):
    extraction, = pkg.extractions()
    answer(monkeypatch, {"bundles": [
        bundle("B1", numbers=[point("not a number")]),  # its only number fails as a target
        bundle("B2", numbers=[point("512.40")]),
        bundle("B3"),  # nothing in it
        bundle("B4", "B5"), bundle("B5", numbers=[point("498.10")]),  # B4's parent comes later
    ]})
    run = pkg.extract_targets(extraction.name, recipe="targets/coastal-island")
    f = stored(pkg)
    assert [(b.id, b.parent, b.description) for b in f.bundles] == [("B001", None, "finding B2"), ("B002", None, "finding B5")]
    assert [(e.base.id, e.base.bundle) for e in run.entries] == [("T001", "B001"), ("T002", "B002")]
    unused = ["no accepted target is in this bundle or below it"]
    assert [(r.item.get("key"), r.errors == unused) for r in run.rejected[:3]] == [("B1", True), ("B3", True), ("B4", True)]
    assert run.rejected[3].item["expected"] == "not a number"
    assert f.last_bundle == 2


def test_a_nested_answer_without_bundles_saves_flat_targets(pkg, monkeypatch):
    extraction, = pkg.extractions()
    answer(monkeypatch, {"bundles": [], "figures": [{"description": "Plot", "refs": ["sec3.p1.s1"]}]})
    run = pkg.extract_targets(extraction.name, recipe="targets/coastal-island")
    assert [(e.base.type, e.base.bundle) for e in run.entries] == [("figure", None)] and run.rejected == []


# ---------- choosing it ----------


def test_runs_name_a_registered_recipe_for_their_task(pkg):
    extraction, = pkg.extractions()
    for name in ("targets/no-such-recipe", "actions/mossy-lantern"):
        with pytest.raises(ApiError) as e:
            pkg.extract_targets(extraction.name, recipe=name)
        assert e.value.code == "unknown_recipe" and e.value.details == {"recipes": ["targets/linen-lantern", "targets/coastal-island", "targets/windy-russet-thicket"]}
    assert recipes.get(None, "targets") is recipes.default("targets") and recipes.get("targets/linen-lantern") is FLAT and recipes.get("targets/coastal-island") is NESTED


def test_the_api_takes_a_recipe(client, tmp_path):
    url = new_package(client, tmp_path)
    body = {"extraction": "ex-scenario-jats", "profile": "scenario"}
    preview = client.post(f"{url}/targets/runs:preview", json=body | {"recipe": "targets/coastal-island"})
    assert preview.status_code == 200, preview.text
    assert "Group the results into bundles" in json.dumps(preview.json())
    r = client.post(f"{url}/targets/runs", json=body | {"recipe": "targets/coastal-island"})
    assert r.status_code == 201, r.text
    assert r.json()["call"]["recipe"]["name"] == "targets/coastal-island" and [e["base"]["bundle"] for e in r.json()["entries"]] == ["B001", "B002", "B003", "B001"]
    bad = client.post(f"{url}/targets/runs", json=body | {"recipe": "targets/nope"})
    assert bad.status_code == 400 and bad.json()["code"] == "unknown_recipe"


def test_extract_checks_bundles_only_for_recipes_that_group():
    assert extract.ITEMS["targets"].__name__ == "TargetLlmItem"  # flat answers validate as before


def test_an_item_naming_a_bundle_that_isnt_saved_is_rejected_in_a_package_run(pkg, monkeypatch):
    """Not converted with a bundle ID it doesn't have (a KeyError before)."""
    extraction, = pkg.extractions()
    answer(monkeypatch, {"bundles": [bundle("B1", numbers=[point("512.40")])],
                         "tables": [{"description": "t", "expected": [["a"]], "refs": ["sec3.p1.s1"], "bundle": "B9"}]})
    run = pkg.extract_targets(extraction.name, recipe="targets/coastal-island")
    assert [e.base.bundle for e in run.entries] == ["B001"]
    assert [r.errors for r in run.rejected] == [["bundle: no bundle 'B9' in the answer"]]


def test_numbers_need_a_role_from_the_list(ws, pkg, tmp_path, monkeypatch):
    extraction, = pkg.extractions()
    answer(monkeypatch, {"bundles": [bundle("B1", numbers=[point("1"), {"role": "ci", "expected": "2"}, {"expected": "3"}])]})
    result = ws.extract(pkg.path / extraction.path, tmp_path / "experiment", recipe="targets/coastal-island")
    errors = {c.raw["expected"]: c.errors for c in result.candidates}
    assert errors["1"] == [] and len(errors["2"]) == 1 and "role" in errors["2"][0]
    assert errors["3"] == ["Value error, a number in a bundle needs a role"]


def test_what_is_in_a_bundle_without_a_key_or_with_a_bad_shape_is_rejected_with_it(ws, pkg, tmp_path, monkeypatch):
    extraction, = pkg.extractions()
    keyless = {k: v for k, v in bundle("x", findings=[{"expected": "significant"}]).items() if k != "key"}
    shapeless = bundle("B2", numbers=[point("2")]) | {"kind": "nonsense"}
    answer(monkeypatch, {"bundles": [keyless, shapeless]})
    result = ws.extract(pkg.path / extraction.path, tmp_path / "experiment", recipe="targets/coastal-island")
    assert result.items == [] and all(c.item is None for c in result.bundles)
    assert [c.errors for c in result.candidates] == [["bundle: no bundle 'bundle 1 (no key)' in the answer"], ["bundle: bundle 'B2' was rejected"]]
