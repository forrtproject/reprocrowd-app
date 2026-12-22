"""How well the paper specifies each step: what the model sees, how its answer is checked, what people and the code add."""
from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from reprocrowd import blinding, cli, extractions, files, llm, recipes, scripts, step_settings, versions
from reprocrowd.curation import Curation
from reprocrowd.errors import ApiError
from reprocrowd.schemas.common import now
from reprocrowd.schemas.document import Document
from reprocrowd.schemas.manifest import ExtractionMeta
from test_api import problem
from test_fast_targets import _make_call
from test_library import _no_user_file, settings, ws  # noqa: F401
from test_jobs import wait
from test_original_code_stage1 import pkg_a  # noqa: F401
from test_run import SCRIPT, package_with_targets

TRIM = {"steps": ["A01"], "aspect": "sample", "question": "From which reading time on is a trial left out?", "status": "open",
        "detail": "No limit is given.", "options": ["3 seconds", "2.5 SD"], "targets": ["T001", "T099"]}
TEST = {"steps": ["A02"], "aspect": "test", "question": "Which test compares the groups?", "status": "stated", "value": "Welch's t-test",
        "ref": "sec2.p1.s2", "quote": "Welch’s t-test"}
SEX = {"steps": ["A01", "A02"], "aspect": "coding", "question": "Which code is which group?", "status": "data", "value": "1 is the fast group", "detail": "data.csv, group"}


def paper() -> Document:
    def sec(i, title, *texts):
        return {"id": f"sec{i}", "title": title, "level": 1, "paragraphs": [
            {"id": f"sec{i}.p1", "sentences": [{"id": f"sec{i}.p1.s{k}", "text": t} for k, t in enumerate(texts, 1)]}]}

    return Document.model_validate({
        "title": "A paper", "source": {"method": "parse", "format": "jats", "fulltexts": ["ft-x"]},
        "sections": [sec(1, "Abstract", "Reading was faster (417.3 ms)."),
                     sec(2, "Methods", "Slow trials were left out.", "Groups were compared with Welch's  t-test.", "A pilot gave 417.3 ms."),
                     sec(3, "Results", "The mean was 417.3 ms, by Student's test.")]})


@pytest.fixture
def pkg(ws, tmp_path):  # noqa: F811
    handle = ws.create_package(tmp_path / "pkg")
    p = handle._pkg
    extractions._store(p, "ex-x", paper(), ExtractionMeta(added_at=now(), method="parse", fulltexts=["ft-x"]), False)
    (tmp_path / "data.csv").write_text("group;time\n1;417.3\n0;\n1;390\n")
    handle.add_input(tmp_path / "data.csv")
    ref = lambda i: [{"extraction": "ex-x", "id": i}]  # noqa: E731
    Curation(p, "targets").add({"type": "number", "expected": "417.3", "description": "Mean reading time (417.3 ms)", "refs": ref("sec3.p1.s1")})
    actions = Curation(p, "actions")
    actions.add({"kind": "transform", "summary": "Drop slow trials", "refs": ref("sec2.p1.s1")})
    actions.add({"kind": "analysis", "summary": "Compare the groups; the mean is 417.3", "refs": ref("sec2.p1.s2"), "depends_on": ["A01"], "produces": ["T001"]})
    return p


def answers(monkeypatch, items, prompts=None):
    def run(pkg, task, prompt, **kwargs):
        assert task == "actions" and kwargs["no_tools"]
        if prompts is not None:
            prompts.append(prompt)
        return _make_call(pkg.root, task, prompt, json.dumps({"settings": items}), recipe=kwargs["recipe"])
    monkeypatch.setattr(llm, "run", run)


def script(pkg, text):
    pkg.path("analysis.py").write_text(text, encoding="utf-8")
    files.sync(pkg)


def test_the_model_sees_no_result_and_an_outline_of_the_data(pkg, monkeypatch):
    prompts = []
    answers(monkeypatch, [], prompts)
    step_settings.find(pkg)
    assert "417.3" not in prompts[0] and "Student" not in prompts[0]
    assert "Slow trials were left out." in prompts[0] and "- A02 (analysis): Compare the groups; the mean is [withheld]" in prompts[0]
    assert '"group": str | distinct: "0", "1"' in prompts[0] and '"time": str | 1 blank' in prompts[0] and '["1"' not in prompts[0]


def test_labels_quotes_and_unknown_ids(pkg, monkeypatch):
    answers(monkeypatch, [TRIM, TEST, SEX, {**TRIM, "steps": ["A09"]}, {"steps": ["A01"]}])
    out = step_settings.find(pkg)
    trim, sex, test = out.settings  # in the order of the steps
    assert (trim.id, trim.label, trim.targets, trim.options) == ("S001", "unspecified", ["T001"], ["3 seconds", "2.5 SD"])
    assert (test.label, test.stated.ref.id, test.value) == ("unambiguous", "sec2.p1.s2", "Welch's t-test")
    assert (sex.label, sex.chosen_by) == ("assumed", "data")
    assert out.steps == {"A01": "unspecified", "A02": "assumed"} and not out.stale and out.search.recipe == recipes.default("step-settings").name


@pytest.mark.parametrize("ref, quote, found", [
    ("sec2.p1.s2", "welch's t-test", "sec2.p1.s2"),
    ("sec2.p1.s1", "Welch's t-test", "sec2.p1.s2"),  # the wrong id, but only one passage has it
    ("sec2.p1.s2", "Student's t-test", None),
    ("sec3.p1.s1", "by Student's test", None),  # withheld from the model, so it can't have read it
    ("sec2.p1.s2", "t", None), (None, None, None)])
def test_a_quote_counts_only_where_the_model_could_read_it(pkg, monkeypatch, ref, quote, found):
    answers(monkeypatch, [{**TEST, "ref": ref, "quote": quote}])
    s = step_settings.find(pkg).settings[0]
    assert (s.stated and s.stated.ref.id) == found and s.label == ("unambiguous" if found else "unspecified")
    assert found or (s.value is None and "its quote isn't in the paper" in s.detail)


def test_a_value_the_model_knows_from_elsewhere_is_withheld(pkg, monkeypatch):
    answers(monkeypatch, [{**TRIM, "detail": "The mean of 417.3 ms needs a limit.", "options": ["417.3"]}])
    assert "417.3" not in step_settings.find(pkg).model_dump_json()
    answers(monkeypatch, [{**SEX, "value": "417.3 is the fast group"}])
    assert step_settings.find(pkg).settings[0].label == "unspecified"  # a choice with a gap in it is none


def test_what_a_person_decided_survives_a_new_search(pkg, monkeypatch):
    prompts = []
    answers(monkeypatch, [TRIM, TEST, SEX], prompts)
    step_settings.find(pkg)
    out = step_settings.edit(pkg, "S001", {"value": "3 seconds"})
    s = next(s for s in out.settings if s.id == "S001")
    assert (s.label, s.chosen_by, s.reviewed) == ("assumed", "person", True)
    step_settings.edit(pkg, "S003", {}, removed=True)
    step_settings.add(pkg, {"actions": ["A02"], "aspect": "measure", "question": "Mean or median?"})
    answers(monkeypatch, [TEST], prompts)
    out = step_settings.find(pkg)
    assert [s.id for s in out.settings] == ["S001", "S004", "S005"] and [s.id for s in out.removed] == ["S003"]
    known = prompts[1].split("already dealt with")[1].split("## The results")[0]
    assert "From which reading time" in known and "Mean or median?" in known and "Which code is which group?" in known
    assert step_settings.edit(pkg, "S001", {"value": None}).settings[0].label == "unspecified"
    step_settings.reset(pkg, "S003")
    out = step_settings.load(pkg)
    assert out.removed == [] and [s.id for s in out.settings] == ["S001", "S004", "S005"]  # the new search had left S003 out


@pytest.mark.parametrize("fields, code", [
    ({"actions": ["A07"]}, "not_found"), ({"targets": ["T044"]}, "not_found"), ({"aspect": "mood"}, "request_invalid"), ({"id": "S009"}, "request_invalid"),
    ({"stated": {"ref": {"extraction": "ex-x", "id": "sec2.p1.s1"}, "quote": "never said"}}, "quote_not_found")])
def test_a_persons_entry_is_checked(pkg, fields, code):
    with pytest.raises(ApiError) as e:
        step_settings.add(pkg, {"actions": ["A01"], "aspect": "other", "question": "?", **fields})
    assert e.value.code == code and step_settings.load(pkg).settings == []


def test_a_changed_step_makes_its_settings_stale(pkg, monkeypatch):
    answers(monkeypatch, [TRIM, TEST])
    step_settings.find(pkg)
    Curation(pkg, "actions").patch("A02", {"summary": "Compare the medians"})
    out = step_settings.load(pkg)
    assert out.stale and out.changed_steps == ["A02"] and [s.changed_steps for s in out.settings] == [[], ["A02"]]


CODE = """# ==== A01 [transform]: Drop slow trials ====
# Source text:
# ASSUMPTION [S001]: trials above 3 seconds are slow,
#   because the pilot used that.
x = 1
y = 2  # ASSUMPTION: blanks are missing
# ==== A02 [analysis]: Compare ====
# ASSUMPTION [S002, S044]: two-sided
# DATA_SOURCE: raw | inputs/data.csv
"""


def test_another_text_of_the_paper_makes_the_search_stale(pkg, monkeypatch):
    answers(monkeypatch, [TRIM])
    assert not step_settings.find(pkg).stale
    extractions._store(pkg, "ex-y", paper(), ExtractionMeta(added_at=now(), method="parse", fulltexts=["ft-x"]), False)
    out = step_settings.load(pkg)
    assert out.stale and out.changed_steps == []


def test_assumptions_in_the_code_are_linked_to_settings(pkg, monkeypatch):
    answers(monkeypatch, [TRIM, TEST])
    step_settings.find(pkg)
    script(pkg, CODE)
    out = step_settings.load(pkg)
    trim, test = out.settings
    assert (trim.label, trim.chosen_by, trim.value) == ("assumed", "agent", "trials above 3 seconds are slow, because the pilot used that.")
    assert test.label == "unambiguous" and [a.text for a in test.assumptions] == ["two-sided"]  # the paper states it all the same
    assert [(a.text, a.action, a.line) for a in out.unpredicted] == [("blanks are missing", "A01", 6)]
    out = step_settings.edit(pkg, "S001", {"value": "2 seconds"})
    assert (out.settings[0].chosen_by, out.settings[0].value, len(out.settings[0].assumptions)) == ("person", "2 seconds", 1)
    script(pkg, "x = 1\n")
    step_settings.reset(pkg, "S001")
    assert step_settings.load(pkg).settings[0].label == "unspecified"  # nothing about the code was stored


def test_assumptions_in_an_old_stata_file(pkg):
    pkg.path("code").mkdir()
    pkg.path("code/clean.do").write_bytes("* ASSUMPTION: caf\xe9 is a place\n* and no name\ngen x = 1\n".encode("latin-1"))
    files.sync(pkg)
    a = step_settings.load(pkg).unpredicted[0]
    assert a.path == "code/clean.do" and a.text.endswith("is a place and no name")


def test_an_answer_without_a_usable_setting_changes_nothing(pkg, monkeypatch):
    answers(monkeypatch, [TRIM])
    step_settings.find(pkg)
    answers(monkeypatch, [{"steps": ["A01"], "aspect": "?"}])
    with pytest.raises(ApiError) as e:
        step_settings.find(pkg)
    assert e.value.code == "llm_output_invalid" and len(step_settings.load(pkg).settings) == 1


def test_the_file_stays_on_this_computer_and_hidden_from_the_agent(pkg):
    step_settings.add(pkg, {"actions": ["A01"], "aspect": "other", "question": "?"})
    assert step_settings.FILE not in {p.name for p in files.disk_files(pkg)} and step_settings.FILE in blinding.SENSITIVE
    assert step_settings.FILE in {rel for _, rel in versions._stored_files(pkg.root, {})}
    pkg.path(step_settings.FILE).write_text("{")
    with pytest.raises(ApiError):
        step_settings.load(pkg)


def test_no_steps(ws, tmp_path):  # noqa: F811
    with pytest.raises(ApiError) as e:
        step_settings.find(ws.create_package(tmp_path / "empty")._pkg)
    assert e.value.code == "no_steps"


def test_the_api_and_the_cli(client, pkg_a, monkeypatch):  # noqa: F811
    Curation(pkg_a, "actions").add({"kind": "analysis", "summary": "Compare", "unreferenced": True, "note": "text"})
    url = f"/v1/packages/{pkg_a.id}/step-settings"
    assert client.get(url).json() == {"settings": [], "removed": [], "steps": {}, "unpredicted": [], "search": None, "stale": False, "changed_steps": []}
    answers(monkeypatch, [TRIM])
    found = client.post(url, json={})
    assert found.status_code == 200 and found.json()["steps"] == {"A01": "unspecified"}, found.text
    chosen = client.patch(url + "/items/S001", json={"value": "3 seconds"}).json()["settings"][0]
    assert (chosen["label"], chosen["chosen_by"], chosen["detail"]) == ("assumed", "person", "No limit is given.")
    added = client.post(url + "/items", json={"actions": ["A01"], "aspect": "test", "question": "One-sided?"})
    assert added.headers["Location"] == url
    assert added.status_code == 201 and [s["id"] for s in added.json()["settings"]] == ["S001", "S002"]
    assert [s["id"] for s in client.patch(url + "/items/S002", json={"removed": True}).json()["removed"]] == ["S002"]
    assert client.delete(url + "/items/S002/review").json()["removed"] == []
    problem(client.patch(url + "/items/S009", json={"value": "x"}), 404, "not_found")
    problem(client.patch(url + "/items/S001", json={"question": None}), 422, "request_invalid")

    monkeypatch.setattr(cli, "call", lambda method, path, body=None, **_: [method, path, body])

    def run(*args):
        return json.loads(CliRunner().invoke(cli.app, ["step-settings", *args]).stdout)

    at = "/packages/p/step-settings"
    assert run("show", "p") == ["GET", at, None]
    assert run("find", "p", "--model", "m") == ["POST", at, {"llm_profile": None, "llm_model": "m"}]
    assert run("choose", "p", "S001", "Welch") == ["PATCH", at + "/items/S001", {"value": "Welch"}]
    assert run("choose", "p", "S001")[2] == {"value": None}
    assert run("quote", "p", "S001", "sec2.p1.s1", "the words")[2] == {"stated": {"ref": {"extraction": "ex-jats", "id": "sec2.p1.s1"}, "quote": "the words"}, "value": None}
    assert run("remove", "p", "S001")[2] == {"removed": True} and run("reset", "p", "S001")[:2] == ["DELETE", at + "/items/S001/review"]
    assert run("add", "p", "How?", "--step", "A01", "--option", "a")[2]["options"] == ["a"]


def test_the_library(ws, tmp_path, monkeypatch):  # noqa: F811
    handle = ws.create_package(tmp_path / "lib")
    handle.add_action(kind="analysis", summary="Compare", unreferenced=True, note="text")
    answers(monkeypatch, [TRIM])
    assert handle.find_step_settings().steps == handle.step_settings().steps == {"A01": "unspecified"}
    assert handle.edit_step_setting("S001", value="3 seconds").settings[0].chosen_by == "person"
    assert handle.add_step_setting(actions=["A01"], aspect="other", question="?").settings[1].id == "S002"
    assert handle.reset_step_setting("S002").settings[0].id == "S001"


def test_the_coding_agent_is_told_what_is_open_and_no_reported_value(pkg, monkeypatch):
    tpl = next(iter(scripts.templates().values()))
    assert "leaves these decisions open" not in scripts.agent_prompt(pkg, tpl, open_settings=True)
    answers(monkeypatch, [TRIM, TEST, SEX])
    step_settings.find(pkg)
    step_settings.add(pkg, {"actions": ["A02"], "aspect": "measure", "question": "Is 417.3 the mean?", "value": "the mean, 417.3"})
    prompt = scripts.agent_prompt(pkg, tpl, open_settings=True)
    assert "- S001 (A01): From which reading time on is a trial left out? Options: 3 seconds; 2.5 SD\n" in prompt
    assert "- S003 (A01, A02): Which code is which group? The data suggest: 1 is the fast group\n" in prompt
    assert "- S004 (A02): Is [withheld] the mean? Decided by a person: the mean, [withheld]\n" in prompt
    assert "417.3" not in prompt and "S002" not in prompt  # the paper states that one
    assert "417.3" in scripts.agent_prompt(pkg, tpl, blind=False, open_settings=True)
    script(pkg, "# ==== A01 [transform]: Drop slow trials ====\n# ASSUMPTION [S001]: 3 seconds\n")
    assert scripts.agent_prompt(pkg, tpl, open_settings=True) == prompt
    assert "S001" not in scripts.agent_prompt(pkg, tpl)  # AGENT_PROMPT.md
    pkg.path(step_settings.FILE).write_text("{")
    assert "leaves these decisions open" not in scripts.agent_prompt(pkg, tpl, open_settings=True)


def test_the_report_lists_what_the_paper_leaves_open(client, tmp_path, monkeypatch):
    from reprocrowd.package import Registry

    made = client.post("/v1/packages", json={"path": str(tmp_path / "study"), "identifier": "10.1371/journal.pbio.1002106"}).json()["id"]
    root, P = package_with_targets(client, made), f"/v1/packages/{made}"
    p = Registry().get(made)
    step = [a.id for a, _ in Curation(p, "actions").effective()][-1]
    answers(monkeypatch, [{**TRIM, "steps": [step], "targets": []}, {**TEST, "steps": [step], "question": "Which <b>test</b>?"},
                          {**SEX, "steps": [step], "value": "1 is fast"}])
    client.post(P + "/step-settings", json={})
    (root / "analysis.py").write_text(f"# ==== {step} [analysis]: x ====\n# ASSUMPTION [S001]: left out from 3 s\n# ASSUMPTION: blanks are zero\n# ASSUMPTION [S003]: 1 is slow\n" + SCRIPT)
    assert wait(client, made, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(P + "/report", json={}).status_code == 201
    html = client.get(P + "/report").text
    plan = html[html.index('id="plan"'):html.index("</section>", html.index('id="plan"'))]
    assert '<b class="set-assumed">Assumed</b> From which reading time' in plan and "Chosen by the coding agent: left out from 3 s" in plan
    assert '<b class="set-unspecified">Unspecified</b> Which &lt;b&gt;test' in plan  # its quote isn't in this paper
    assert "Taken from the data: 1 is fast" in plan and "The code says: 1 is slow" in plan and "Other assumptions in the code" in plan and "blanks are zero" in plan
