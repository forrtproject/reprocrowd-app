"""Numbers that report the same result: what the model sees, how its links hold, what a person decides, and what the values say."""
from __future__ import annotations

import json
import re

import pytest
from typer.testing import CliRunner

from reprocrowd import blinding, cli, curation, extractions, files, llm, recipes, same_results, scripts, versions
from reprocrowd.curation import Curation
from reprocrowd.errors import ApiError
from reprocrowd.printed_results import Reading, Slot, _find, shifted, table_slots, value_cells
from reprocrowd.recipes import extract
from reprocrowd.schemas.curation import ActionLlmItem, Target
from reprocrowd.schemas.document import Document
from reprocrowd.schemas.manifest import ExtractionMeta
from reprocrowd.schemas.common import now
from reprocrowd.schemas.same_results import ResultRef
from test_api import problem
from test_fast_targets import _make_call
from test_library import _no_user_file, settings, ws  # noqa: F401
from test_original_code_stage1 import pkg_a  # noqa: F401

ROWS = [["Age", "N", "Percentage", "Mean change (mm)", "P-value"],
        ["Age (n = 90)", "", "", "", "0.002***"],
        ["", "0–3", "44", "47.8%", "4.47", "--"],
        ["", ">3", "46", "50.0%", "8.95", "--"],
        ["Sex (n = 90)", "", "", "", "0.41"],
        ["", "Female", "40", "44.4%", "5.02", "--"]]


def paper() -> Document:
    def sec(i, title, *texts):
        return {"id": f"sec{i}", "title": title, "level": 1, "paragraphs": [
            {"id": f"sec{i}.p1", "sentences": [{"id": f"sec{i}.p1.s{k}", "text": t} for k, t in enumerate(texts, 1)]}]}

    return Document.model_validate({
        "title": "A paper", "source": {"method": "parse", "format": "jats", "fulltexts": ["ft-x"]},
        "sections": [sec(1, "Abstract", "The change was larger above three years (8.9 mm)."),
                     sec(2, "Results", "We compared two age groups after 12 months.", "The mean change was 4.5 mm at 0–3 years and 8.9 mm above.",
                         "The groups differed by 4.5 mm (p < 0.01), so 8.95 was the larger.")],
        "tables": [{"id": "tab1", "label": "Table 1", "section": "sec2", "caption": [{"id": "tab1.s1", "text": "Change by age."}], "rows": ROWS}]})


@pytest.fixture
def pkg(ws, tmp_path):  # noqa: F811
    p = ws.create_package(tmp_path / "pkg")._pkg
    extractions._store(p, "ex-x", paper(), ExtractionMeta(added_at=now(), method="parse", fulltexts=["ft-x"]), False)
    cur = Curation(p, "targets")
    for ref, value, words in (("sec1.p1.s1", "8.9", "Mean change above 3 years"), ("sec2.p1.s2", "4.5", "Mean change at 0–3 years"),
                              ("sec2.p1.s2", "8.9", "Mean change above 3 years"), ("sec2.p1.s3", "4.5", "Difference between the age groups")):
        cur.add({"type": "number", "expected": value, "description": words, "refs": [{"extraction": "ex-x", "id": ref}]})
    cur.add({"type": "table", "expected": ROWS, "description": "Change by age", "refs": [{"extraction": "ex-x", "id": "tab1"}]})
    return p


def answers(monkeypatch, groups, prompts=None):
    """The model's groups, by key; the numbers it was given are read from the package."""
    def run(pkg, task, prompt, **kwargs):
        assert task == "targets" and kwargs["no_tools"]
        if prompts is not None:
            prompts.append(prompt)
        number = Reading(pkg, same_results._targets(pkg)).number
        out = {"groups": [{"quantity": q, "members": [number[k] if isinstance(k, str) else k for k in keys], "certainty": c} for q, c, keys in groups]}
        return _make_call(pkg.root, task, prompt, json.dumps(out), recipe=kwargs["recipe"])
    monkeypatch.setattr(llm, "run", run)


def keys(groups):
    return [[m.key for m in g.members] for g in groups]


ABOVE = ("mean change above 3 years", "same", ["T001", "T003", "T005[3,4]"])
YOUNG = ("mean change at 0–3 years", "same", ["T002", "T005[2,4]"])


def test_the_cells_with_values_are_told_from_labels_that_look_like_numbers():
    assert set(value_cells(ROWS)) == {(1, 4), (2, 2), (2, 3), (2, 4), (3, 2), (3, 3), (3, 4), (4, 4), (5, 2), (5, 3), (5, 4)}
    assert shifted(ROWS)
    straight = [["Year", "N", "M (95% CI)"], ["1990", "118", "6.8 (3.5–12.8)"], ["1996", "112", "-0.4 (−1.2–0.3)"]]
    assert not shifted(straight)
    t = Target(id="T001", type="table", expected=straight, description="x", unreferenced=True, note="x")
    assert [(s.ref.key, s.printed) for s in table_slots(t)] == [
        ("T001[1,1]", "118"), ("T001[1,2]", "6.8"), ("T001[1,2]#1", "3.5"), ("T001[1,2]#2", "12.8"),
        ("T001[2,1]", "112"), ("T001[2,2]", "-0.4"), ("T001[2,2]#1", "-1.2"), ("T001[2,2]#2", "0.3")]


@pytest.mark.parametrize("cell, printed", [
    ("4.5 (95% CI 1.2 to 7.8)", ["4.5", "1.2", "7.8"]), ("1.2 - 3.4", ["1.2", "3.4"]), ("(–1.2, –0.3)", ["-1.2", "-0.3"]), ("4.5 -0.2", ["4.5", "-0.2"]),
    ("12% – 15%", ["12", "15"]), ("p < 0.001", ["0.001"]), ("(95% CI)", []), ("4.5 (95% confidence interval 1.2, 7.8)", ["4.5", "1.2", "7.8"])])
def test_numbers_in_one_cell(cell, printed):
    t = Target(id="T001", type="table", expected=[["Group", "Value"], ["A", cell]], description="x", unreferenced=True, note="x")
    assert [s.printed for s in table_slots(t)] == printed


def test_a_target_is_found_at_the_number_with_its_sign():
    text = "It rose by 0.2 in one group and fell by -0.2 in the other."
    at = [_find(text, Target(id="T001", type="number", expected=v, description="x", unreferenced=True, note="x"), set()) for v in ("-0.2", "0.2")]
    assert [text[a:b] for a, b in at] == ["-0.2", "0.2"]
    number = lambda v: Target(id="T001", type="number", expected=v, description="x", unreferenced=True, note="x")  # noqa: E731
    place = lambda text, v, taken: text[slice(*_find(text, number(v), taken))]  # noqa: E731
    assert place("CI: 1.2 – 3.4", "3.4", set()) == "3.4" and place("below (< -0.2)", "-0.2", set()) == "< -0.2"
    taken: set[int] = set()
    words = "Two of the first and two of the second group left."
    assert [_find(words, number("2"), taken) for _ in range(3)] == [(0, 3), (21, 24), None]


def test_a_negative_bound_in_a_cell():
    t = Target(id="T001", type="table", expected=[["Group", "Value"], ["A", "< -0.2"]], description="x", unreferenced=True, note="x")
    assert [(s.printed, s.comparator) for s in table_slots(t)] == [("-0.2", "<")]


def test_a_number_printed_twice_in_a_sentence_is_hidden_twice(pkg):
    Curation(pkg, "targets").add({"type": "number", "expected": "12", "description": "Months", "refs": [{"extraction": "ex-x", "id": "sec2.p1.s1"}]})
    r = Reading(pkg, same_results._targets(pkg))
    slot = next(s for s in r.slots if s.ref.target == "T006")
    assert r._hidden("In group 12 we saw 12 people.", [Slot(slot.ref, "12", None, {"p": (9, 11)})], "p") == f"In group ⟦{r.number['T006']}⟧ we saw # people."


def test_percentages_under_another_heading_mark_a_shift_too():
    assert shifted([["Group", "Percentage", "Mean"], ["A", "4.1", "12%"], ["B", "4.2", "13%"]])
    assert not shifted([["Group", "Percentage", "Mean"], ["A", "12%", "4.1"], ["B", "13%", "4.2"]])


def test_the_model_never_sees_a_value(pkg, monkeypatch):
    prompts = []
    answers(monkeypatch, [], prompts)
    same_results.find(pkg)
    shown = prompts[0].split("## The text")[1].split("## Your answer")[0]
    numbers = re.findall(r"\d+(?:\.\d+)?", re.sub(r"⟦\d+⟧", "", shown))
    for slot in Reading(pkg, same_results._targets(pkg)).slots:
        assert slot.printed not in numbers, slot
    assert "***" not in shown
    assert "at 0–3 years and ⟦3⟧ mm above" in shown and "after 12 months" in shown  # what the numbers are about stays
    assert "so # was the larger" in shown  # a value that no target cites
    assert "headings of this table may stand above the wrong column" in shown


def test_links_are_made_by_meaning_and_compared_afterwards(pkg, monkeypatch):
    answers(monkeypatch, [ABOVE, YOUNG, ("maybe", "unsure", ["T004", "T002"])])
    out = same_results.find(pkg)
    assert keys(out.linked) == [["T001", "T003", "T005[3,4]"], ["T002", "T005[2,4]"]]
    assert [g.agreement for g in out.linked] == ["rounded", "rounded"]
    assert keys(out.unsure) == [["T002", "T004"]] and out.unsure[0].agreement == "same"  # printed alike, and still not linked
    cell = out.linked[0].members[2]
    assert (cell.description, cell.place, cell.printed) == (">3", "Table 1", "8.95")  # no heading: it may be another column's
    assert not out.stale and out.search.recipe == recipes.default("same-results").name


def test_a_conflict_is_shown_and_stays_linked(pkg, monkeypatch):
    Curation(pkg, "targets").patch("T003", {"expected": "9.8"})
    answers(monkeypatch, [ABOVE])
    group = same_results.find(pkg).linked[0]
    assert group.agreement == "conflict" and group.conflicts == [("T001", "T003"), ("T003", "T005[3,4]")]
    assert [[r.key for r in g] for g in same_results.computed_once(pkg)] == [["T001", "T003", "T005[3,4]"]]


def test_numbers_that_do_not_exist_and_contradictory_groups_link_nothing(pkg, monkeypatch):
    answers(monkeypatch, [("a", "same", ["T001", 999]), ("b", "same", ["T002", "T003"]), ("c", "same", ["T003", "T004"])])
    out = same_results.find(pkg)
    assert out.linked == [] and keys(out.unsure) == [["T002", "T003"], ["T003", "T004"]]


def test_a_person_decides_and_a_new_search_keeps_it(pkg, monkeypatch):
    answers(monkeypatch, [ABOVE, ("maybe", "unsure", ["T002", "T004"])])
    same_results.find(pkg)
    out = same_results.decide(pkg, "different", ["T001"], ["T003", "T005[3,4]"])
    assert keys(out.linked) == [["T003", "T005[3,4]"]] and out.separated == [("T001", "T003"), ("T001", "T005[3,4]")]
    out = same_results.decide(pkg, "same", ["T002", "T004"])
    assert keys(out.linked)[0] == ["T002", "T004"] and out.linked[0].by_person and out.unsure == []
    out = same_results.find(pkg)
    assert keys(out.linked) == [["T002", "T004"], ["T003", "T005[3,4]"]]
    same_results.decide(pkg, "undo", ["T001"], ["T003", "T005[3,4]"])
    out = same_results.decide(pkg, "undo", ["T002", "T004"])
    assert keys(out.linked) == [["T001", "T003", "T005[3,4]"]] and keys(out.unsure) == [["T002", "T004"]] and out.separated == []


def test_decisions_that_contradict_each_other_are_refused(pkg):
    same_results.decide(pkg, "same", ["T001", "T002"])
    same_results.decide(pkg, "same", ["T002", "T003"])
    with pytest.raises(ApiError) as e:
        same_results.decide(pkg, "different", ["T001", "T003"])
    assert e.value.code == "links_contradict" and same_results.load(pkg).separated == []
    for bad, code in ((["T001"], "request_invalid"), (["T001", "T005[0,1]"], "not_found")):
        with pytest.raises(ApiError) as e:
            same_results.decide(pkg, "same", bad)
        assert e.value.code == code


def test_changed_and_removed_targets(pkg, monkeypatch):
    answers(monkeypatch, [ABOVE, YOUNG])
    same_results.find(pkg)
    cur = Curation(pkg, "targets")
    cur.patch("T001", {"expected": "9.0"})  # the model didn't see the value, so its link holds
    assert keys(same_results.load(pkg).linked)[0] == ["T001", "T003", "T005[3,4]"] and not same_results.load(pkg).stale
    cur.patch("T001", {"description": "Something else"})
    out = same_results.load(pkg)
    assert out.stale and out.changed_targets == ["T001"] and keys(out.linked)[-1] == ["T003", "T005[3,4]"]
    cur.delete("T002")
    assert keys(same_results.load(pkg).linked) == [["T003", "T005[3,4]"]]


def test_a_failed_search_keeps_the_last_one(pkg, monkeypatch):
    answers(monkeypatch, [YOUNG])
    same_results.find(pkg)
    monkeypatch.setattr(llm, "run", lambda pkg, task, prompt, **k: _make_call(pkg.root, task, prompt, '{"links": []}', recipe=k["recipe"]))
    with pytest.raises(ApiError) as e:
        same_results.find(pkg)
    assert e.value.code == "llm_output_invalid" and keys(same_results.load(pkg).linked) == [["T002", "T005[2,4]"]]


def test_nothing_to_link(ws, tmp_path):  # noqa: F811
    p = ws.create_package(tmp_path / "empty")._pkg
    with pytest.raises(ApiError) as e:
        same_results.find(p)
    assert e.value.code == "nothing_to_link" and same_results.computed_once(p) == []
    p.path(same_results.FILE).write_text("{")
    assert same_results.computed_once(p) == []
    with pytest.raises(ApiError) as e:
        same_results.load(p)
    assert e.value.code == "package_invalid"


@pytest.mark.parametrize("a, b, expected", [
    ("8.9", "8.95", "rounded"), ("4.5", "4.47", "rounded"), ("51", "51.1", "rounded"), ("0.50", "0.5", "same"), ("6.8", "6.8", "same"),
    ("<0.0001", "<0.001", "rounded"), ("<0.001", "0.0004", "rounded"), ("<0.001", "0.02", "conflict"), ("<0.05", ">0.05", "conflict"),
    ("<0.05", "0.05", "rounded"), ("<0.05", "0.06", "conflict"), (">0.05", "<0.1", "rounded"),
    ("2.7", "3.3", "conflict"), ("48.2", "8.2", "conflict"), ("-0.2", "0.2", "conflict")])
def test_whether_two_printings_can_both_be_right(a, b, expected):
    def slot(text):
        comparator = text[0] if text[0] in "<>" else None
        return same_results.Slot(ResultRef(target="T001"), text.lstrip("<>"), comparator)
    assert same_results.agreement(slot(a), slot(b)) == same_results.agreement(slot(b), slot(a)) == expected


def test_the_api_and_the_cli(client, pkg_a, monkeypatch):
    cur = Curation(pkg_a, "targets")
    for value in ("8.9", "8.95"):
        cur.add({"type": "number", "expected": value, "description": f"Change {value}", "unreferenced": True, "note": "text"})
    url = f"/v1/packages/{pkg_a.id}/same-results"
    empty = client.get(url).json()
    assert empty["search"] is None and empty["linked"] == [] and not empty["stale"]
    answers(monkeypatch, [("change", "same", ["T001", "T002"])])
    found = client.post(url, json={})
    assert found.status_code == 200, found.text
    group, = found.json()["linked"]
    assert [m["key"] for m in group["members"]] == ["T001", "T002"] and group["agreement"] == "rounded"
    separated = client.post(url + "/decisions", json={"action": "different", "members": ["T001", "T002"]}).json()
    assert separated["linked"] == [] and separated["separated"] == [["T001", "T002"]]
    problem(client.post(url + "/decisions", json={"action": "same", "members": ["T001", "T009"]}), 404, "not_found")

    monkeypatch.setattr(cli, "call", lambda method, path, body=None, **_: [method, path, body])
    run = lambda *args: json.loads(CliRunner().invoke(cli.app, ["same-results", *args]).stdout)  # noqa: E731
    assert run("show", "p") == ["GET", "/packages/p/same-results", None]
    assert run("find", "p", "--model", "m") == ["POST", "/packages/p/same-results", {"llm_profile": None, "llm_model": "m"}]
    for name, action in (("link", "same"), ("separate", "different"), ("undo", "undo")):
        assert run(name, "p", "T001", "T006[3,1]") == ["POST", "/packages/p/same-results/decisions", {"action": action, "members": ["T001", "T006[3,1]"], "others": []}]
    assert run("separate", "p", "T001", "--from", "T002")[2]["others"] == ["T002"]


def test_the_file_stays_local(pkg):
    same_results.decide(pkg, "same", ["T001", "T003"])
    assert same_results.FILE not in {p.name for p in files.disk_files(pkg)} and same_results.FILE in blinding.SENSITIVE
    assert same_results.FILE in {rel for _, rel in versions._stored_files(pkg.root, {})}


def test_the_library(ws, tmp_path, monkeypatch):  # noqa: F811
    handle = ws.create_package(tmp_path / "lib")
    for value in ("1.5", "1.6"):
        handle.add_target(type="number", expected=value, description=f"Mean {value}", unreferenced=True, note="text")
    answers(monkeypatch, [])
    assert handle.find_same_results().linked == []
    assert handle.decide_same_results("same", ["T001", "T002"]).linked == handle.same_results().linked != []
    assert handle.same_results().linked[0].agreement == "conflict"


def test_the_agent_learns_which_numbers_belong_together_and_nothing_about_their_values(pkg, monkeypatch):
    cur = Curation(pkg, "targets")
    cur.patch("T003", {"expected": "9.8"})  # contradicts the other printings
    answers(monkeypatch, [ABOVE, YOUNG, ("maybe", "unsure", ["T004", "T002"])])
    same_results.find(pkg)
    lines = scripts._same_results(pkg)
    assert lines == ["T001 = T003 = T005 row 3 column 4", "T002 = T005 row 2 column 4"]
    layout = next(t for t in blinding.BlindView(pkg).blind_targets()["results"] if t["id"] == "T005")["table_layout"]
    assert layout[3][4] is None and layout[2][4] is None  # the places are those of the blinded table
    prompt = scripts.agent_prompt(pkg, next(iter(scripts.templates().values())))
    assert all(f"- {line}\n" in prompt for line in lines)
    assert not any(v in prompt for v in ("8.9", "9.8", "8.95", "4.47", "conflict", "Mean change"))
    curation.freeze_targets(pkg)
    cur.patch("T001", {"expected": "9.0"})  # the frozen target isn't the current one any more
    assert scripts._same_results(pkg) == ["T002 = T005 row 2 column 4", "T003 = T005 row 3 column 4"]


def test_one_step_produces_all_targets_of_a_result(pkg, monkeypatch):
    answers(monkeypatch, [ABOVE, YOUNG])
    same_results.find(pkg)
    listing = Curation(pkg, "actions")._targets_listing()
    assert "- T003 (number): Mean change above 3 years (same result as T001: the same step produces both)" in listing and listing.count("same result") == 1

    call = _make_call(pkg.root, "actions", "p", "{}", recipe=recipes.default("actions").use())
    steps = [ActionLlmItem(key=k, kind="analysis", summary=k, refs=["sec2.p1.s2"], produces=[]) for k in ("A1", "A2")]
    result = extract.Extracted(recipes.default("actions"), call, {}, [extract.Candidate(s.model_dump(), s) for s in steps])
    asked = []

    def link(pkg, task, prompt, **kwargs):
        asked.append(prompt)
        return call.model_copy(update={"output": json.dumps({"links": {"A1": ["T001", "T004"], "A2": ["T002", "T005"]}})})
    monkeypatch.setattr(llm, "run", link)
    linked = curation.link_actions_to_targets(pkg, "ex-x", result, same_results._targets(pkg))
    assert [c.item.produces for c in linked.candidates] == [["T001", "T003", "T004"], ["T002", "T005"]] and "- T003 " not in asked[0]
    steps[1].produces.append("T003")  # the model had already given one of them to a step
    linked = curation.link_actions_to_targets(pkg, "ex-x", result, same_results._targets(pkg))
    assert [c.item.produces for c in linked.candidates] == [["T004"], ["T003", "T001", "T002", "T005"]] and "- T001 " not in asked[1]
    steps[0].produces.append("T001")  # and the other one to another step
    linked = curation.link_actions_to_targets(pkg, "ex-x", result, same_results._targets(pkg))
    assert [c.item.produces for c in linked.candidates] == [["T001", "T003", "T004"], ["T002", "T005"]]
