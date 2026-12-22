"""The nested target recipes, targets/coastal-island and targets/inland-slate-thistle (issue #269): findings come as bundles holding their numbers, tables and figures
apart, and are saved as one target per number with the bundles of issue #288.

The scenario model answers it with a comparison B1 (A minus B, 14.30 ms) above the group means B2 (512.40) and B3 (498.10), and
Table 1 in B1.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from reprocrowd import ApiError, llm, recipes
from reprocrowd.curation import Curation
from reprocrowd.recipes import extract
from reprocrowd.recipes.adapters import nested_targets
from reprocrowd.schemas import json_schema
from reprocrowd.schemas.common import now
from reprocrowd.schemas.manifest import ExtractionMeta
from test_automation import client, new_package  # noqa: F401  (client is a fixture)
from test_fast_targets import _large_doc, _make_call
from test_library import _no_user_file, ready, settings, ws  # noqa: F401  (fixtures)

NESTED = recipes.RECIPES["targets/coastal-island"]
FLAT = recipes.RECIPES["targets/linen-lantern"]
COMPACT_NESTED = recipes.RECIPES["targets/inland-slate-thistle"]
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


def test_the_compact_nested_prompt_differs_from_the_default_flat_one_only_in_its_shape_guidelines():
    flat, nested = recipes.RECIPES["targets/windy-russet-thicket"].prompt.splitlines(), COMPACT_NESTED.prompt.splitlines()
    assert COMPACT_NESTED.prompt.index("$document") < COMPACT_NESTED.prompt.index("Guidelines:")
    shape = ("- One item per distinct reported number", '- "table":', '- "figure":')
    grouping = [line for line in NESTED.prompt.splitlines() if line not in FLAT.prompt.splitlines()]
    assert [line for line in nested if line not in flat and not line.startswith(shape)] == grouping
    assert [line for line in flat if line not in nested] == [line for line in flat if line.startswith(shape)]
    table, = json_schema(COMPACT_NESTED.schema)["$defs"]["TableRefLlmItem"]["properties"].keys() - {"description", "refs"}
    assert table == "bundle"  # no rows to transcribe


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


def test_the_compact_nested_recipe_fills_in_table_rows(pkg):
    extraction, = pkg.extractions()
    run = pkg.extract_targets(extraction.name, recipe=COMPACT_NESTED.name)
    assert run.call.recipe == COMPACT_NESTED.use() and run.rejected == []
    assert [(e.base.id, e.base.bundle, e.base.role) for e in run.entries] == [
        ("T001", "B001", "point"), ("T002", "B002", "point"), ("T003", "B003", "point"), ("T004", "B001", None)]
    assert run.entries[3].base.expected == [["Group", "M"], ["A", "512.40"], ["B", "498.10"]]


# ---------- choosing it ----------


def test_runs_name_a_registered_recipe_for_their_task(pkg):
    extraction, = pkg.extractions()
    for name in ("targets/no-such-recipe", "actions/mossy-lantern"):
        with pytest.raises(ApiError) as e:
            pkg.extract_targets(extraction.name, recipe=name)
        assert e.value.code == "unknown_recipe" and e.value.details == {"recipes": ["targets/linen-lantern", "targets/coastal-island", "targets/windy-russet-thicket",
                                                                                   "targets/inland-slate-thistle"]}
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


# ---------- large papers, read in chunks ----------


@pytest.fixture
def in_chunks(tmp_path, monkeypatch):
    """Extract from a paper of five sections with a fake model that answers each chunk with ``answers[section]``, for the first of
    ``answers`` that is a section of the chunk."""
    doc = _large_doc(with_backmatter=False)

    def run(answers):
        def fake(root, task, prompt, *, profile_name, recipe=None, model=None, **_):
            out = next((a for section, a in answers.items() if f"[{section}.p1.s1]" in prompt), {"bundles": []})
            return _make_call(Path(root), task, prompt, json.dumps(out), profile_name=profile_name, recipe=recipe, model=model)

        monkeypatch.setattr(llm, "run_outside", fake)
        return extract.extract(COMPACT_NESTED, doc, "ex-large", calls=tmp_path)

    scopes = extract.chunk_scopes(doc)
    assert [sc.sections[0] for sc in scopes[:2]] == ["sec1", "sec2"] and len(scopes) >= 3
    return run


def grouped(result):
    """What each bundle of a merged result directly holds."""
    return {c.item.key: [i.expected if i.type == "number" else i.type for i in result.items if i.bundle == c.item.key]
            for c in result.bundles if not c.errors}


def test_bundles_of_chunks_get_keys_of_their_own(in_chunks):
    first = {"bundles": [bundle("B1", numbers=[point("11.25")], refs=["sec1.p1.s1"]),
                         bundle("B2", "B1", numbers=[point("11.25")], refs=["sec1.p1.s2"])]}
    second = {"bundles": [bundle("B1", numbers=[point("12.25")], refs=["sec2.p1.s1"]),
                          bundle("B2", "B9", numbers=[point("7")], refs=["sec2.p1.s1"])]}
    result = in_chunks({"sec1": first, "sec2": second})
    assert grouped(result) == {"C1.B1": ["11.25"], "C1.B2": ["11.25"], "C2.B1": ["12.25"]}
    assert result.bundles[1].item.parent == "C1.B1"
    assert [(r.item.get("key"), r.errors) for r in result.rejected] == [
        ("C2.B2", ["parent: no bundle 'C2.B9' in the answer"]), (None, ["bundle: bundle 'C2.B2' was rejected"])]
    # The answer is in the recipe's own format, numbers inside their bundles.
    assert [(b["key"], b["parent"], b["numbers"][0]["expected"]) for b in result.answer["bundles"]] == [
        ("C1.B1", None, "11.25"), ("C1.B2", "C1.B1", "11.25"), ("C2.B1", None, "12.25"), ("C2.B2", "C2.B9", "7")]
    assert [b.item.key for ch in result.chunks for b in ch.bundles] == [b.item.key for b in result.bundles]


def test_a_finding_repeated_in_another_chunk_is_dropped_only_as_a_whole(in_chunks):
    interval = [{"role": "interval_lower", "expected": "10"}, {"role": "interval_upper", "expected": "15"}]
    table1 = {"refs": ["tab1.s1"]}
    group = bundle("B2", "B1", numbers=[point("12.34")], **table1)
    whole = {"bundles": [bundle("B1", numbers=[point("3.33")], **table1), group]}
    result = in_chunks({"sec1": {"bundles": []}, "sec2": whole, "sec3": whole})
    assert grouped(result) == {"C2.B1": ["3.33"], "C2.B2": ["12.34"]} and result.rejected == []

    # The same estimate with its interval, or above another group, is not the same finding: each keeps all its values.
    more = {"bundles": [bundle("B1", numbers=[point("3.33"), *interval], **table1), group]}
    result = in_chunks({"sec1": {"bundles": []}, "sec2": whole, "sec3": more})
    assert grouped(result) == {"C2.B1": ["3.33"], "C2.B2": ["12.34"], "C3.B1": ["3.33", "10", "15"], "C3.B2": ["12.34"]}
    other = {"bundles": [whole["bundles"][0], bundle("B2", "B1", numbers=[point("15.67")], **table1)]}
    result = in_chunks({"sec1": {"bundles": []}, "sec2": whole, "sec3": other})
    assert grouped(result) == {"C2.B1": ["3.33"], "C2.B2": ["12.34"], "C3.B1": ["3.33"], "C3.B2": ["15.67"]}


def test_a_table_read_in_two_chunks_stays_with_its_finding(in_chunks):
    table = {"description": "Summary", "refs": ["tab1"]}
    alone = {"bundles": [], "tables": [table]}
    holds_it = {"bundles": [bundle("B1", refs=["tab1"]), bundle("B2", "B1", numbers=[point("9")], refs=["tab1.s1"])],
                "tables": [table | {"bundle": "B1"}]}
    result = in_chunks({"sec1": {"bundles": []}, "sec2": alone, "sec3": holds_it})
    assert grouped(result) == {"C3.B1": ["table"], "C3.B2": ["9"]} and len(result.items) == 2
    assert next(i for i in result.items if i.type == "table").expected[1] == ["Control", "12.34", "2.10"]  # the paper's rows

    # A bundle whose table was read with another finding before goes with it, silently; one that never held anything stays, so that
    # saving reports it.
    only_it = {"bundles": [bundle("B1", refs=["tab1"]), bundle("B2", refs=["sec3.p1.s1"])], "tables": [table | {"bundle": "B1"}]}
    result = in_chunks({"sec1": {"bundles": []}, "sec2": holds_it, "sec3": only_it})
    assert [b.item.key for b in result.bundles] == ["C2.B1", "C2.B2", "C3.B2"]


def test_a_large_paper_is_saved_with_the_bundles_of_every_chunk(pkg, monkeypatch):
    doc = _large_doc()
    with pkg._pkg.edit() as m:
        pkg._pkg.write_json(m, "ex-large", "extractions/ex-large.json", doc, schema="document",
                            meta=ExtractionMeta(added_at=now(), method="parse", fulltexts=["ft-large"]))

    def fake(p, task, prompt, *, profile_name, recipe=None, model=None, **_):
        section = next(i for i in range(1, 6) if f"[sec{i}.p1.s1]" in prompt)
        out = {"bundles": [bundle("B1", refs=[f"sec{section}.p1.s1"]), bundle("B2", "B1", numbers=[point(f"{10 + section}.25")], refs=[f"sec{section}.p1.s1"])]}
        return _make_call(p.root, task, prompt, json.dumps(out), profile_name=profile_name, recipe=recipe, model=model)

    monkeypatch.setattr(llm, "run", fake)
    pkg.extract_targets("ex-large", recipe=COMPACT_NESTED.name)
    f = stored(pkg)
    count = len(f.llm_runs)
    assert count >= 3 and all(run.rejected == [] for run in f.llm_runs)
    assert [(b.id, b.parent, b.run) for b in f.bundles] == [
        row for k in range(count) for row in ((f"B{2 * k + 1:03d}", None, f"run{k + 1}"), (f"B{2 * k + 2:03d}", f"B{2 * k + 1:03d}", f"run{k + 1}"))]
    assert [e.base.bundle for run in f.llm_runs for e in run.entries] == [f"B{2 * k + 2:03d}" for k in range(count)]
    assert len(pkg.freeze_targets().bundles) == 2 * count
