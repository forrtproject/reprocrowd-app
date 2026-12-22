"""A paper's main claims: what the model sees, how its answer is read, what a person decides, and that nothing else depends on them."""
from __future__ import annotations

import json
import re

import pytest
from typer.testing import CliRunner

from reprocrowd import blinding, cli, extractions, files, llm, main_claims, recipes, same_results, scripts, step_settings, versions
from reprocrowd.curation import Curation
from reprocrowd.errors import ApiError
from reprocrowd.schemas.common import now
from reprocrowd.schemas.curation import Ref
from reprocrowd.schemas.document import Document
from reprocrowd.schemas.manifest import ExtractionMeta
from test_api import problem
from test_fast_targets import _make_call
from test_library import _no_user_file, settings, ws  # noqa: F401
from test_original_code_stage1 import pkg_a  # noqa: F401

ROWS = [["Group", "Healed (95% CI)", "Difference"], ["Short", "78.1% (74 to 82)", ""], ["Long", "77.5% (73 to 81)", "-0.6 (-6 to 5)"]]
HARMS = [["Group", "Events"], ["Short", "4"], ["Long", "12"]]
CLAIM, BOTH, REACH = "A short course heals as well as a long one.", "Healing was alike, but harms were more common with the long course.", "It will spare many patients."


def paper(claim: str = CLAIM) -> Document:
    def sec(i, title, *texts):
        return {"id": f"sec{i}", "title": title, "level": 1, "paragraphs": [
            {"id": f"sec{i}.p1", "sentences": [{"id": f"sec{i}.p1.s{k}", "text": t} for k, t in enumerate(texts, 1)]}]}

    def tab(i, caption, rows):
        return {"id": f"tab{i}", "label": f"Table {i}", "section": "sec2", "caption": [{"id": f"tab{i}.s1", "text": caption}], "rows": rows}

    return Document.model_validate({
        "title": "A trial", "source": {"method": "parse", "format": "jats", "fulltexts": ["ft-x"]},
        "sections": [sec(1, "Abstract", "We compared two courses.", BOTH, claim, REACH),
                     sec(2, "Results", "The difference in healing was -0.6 points."), sec(3, "References", "Someone 2001.")],
        "tables": [tab(1, "Healing.", ROWS), tab(2, "Harms.", HARMS)]})


def ref(i: str) -> Ref:
    return Ref(extraction="ex-x", id=i)


@pytest.fixture
def pkg(ws, tmp_path):  # noqa: F811
    p = ws.create_package(tmp_path / "pkg")._pkg
    extractions._store(p, "ex-x", paper(), ExtractionMeta(added_at=now(), method="parse", fulltexts=["ft-x"]), False)
    cur = Curation(p, "targets")
    cur.add({"type": "number", "expected": "-0.6", "description": "Difference in healing", "refs": [ref("sec2.p1.s1").model_dump()]})
    cur.add({"type": "table", "expected": ROWS, "description": "Healing by course", "refs": [ref("tab1").model_dump()]})
    return p


def answers(monkeypatch, claims, prompts=None):
    """The model's claims, with sentences named by their text or id."""
    def run(pkg, task, prompt, **kwargs):
        assert task == "targets" and kwargs["no_tools"]
        if prompts is not None:
            prompts.append(prompt)
        targets = main_claims._targets(pkg)
        label = main_claims.Material(main_claims._documents(pkg, targets), targets).label
        named = lambda xs: [label.get(("ex-x", x), x) for x in xs]  # noqa: E731
        out = {"claims": [{"quotes": named(q), "direct": d, "context": c, "not_extracted": named(n)} for q, d, c, n in claims]}
        return _make_call(pkg.root, task, prompt, json.dumps(out), recipe=kwargs["recipe"])
    monkeypatch.setattr(llm, "run", run)


HEALING = (["sec1.p1.s3", "sec1.p1.s2"], ["T001"], ["T002[1,1]"], [])
HARM = (["sec1.p1.s2"], [], [], ["tab2"])
SPARE = (["sec1.p1.s4"], [], [], [])


def shape(out):
    return [([q.id for q in c.quotes], [e.key for e in c.direct]) for c in out.claims]


def test_the_prompt_labels_sentences_targets_and_cells(pkg, monkeypatch):
    prompts = []
    answers(monkeypatch, [], prompts)
    main_claims.find(pkg)
    shown = prompts[0].split("## The paper")[1].split("## Your answer")[0]
    assert f"S3: {CLAIM}" in shown and "Someone 2001" not in shown
    assert "T001: -0.6 | Difference in healing | S5" in shown
    assert "Long | T002[2,1] 77.5% (73 to 81) | T002[2,2] -0.6 (-6 to 5)" in shown
    assert "S6: Table 1: Healing." in shown and "Short | 4" in shown  # a table that isn't a target is shown as part of the paper
    assert shown.count("78.1%") == 1  # and one that is, only once


def test_quotes_are_the_papers_words_and_no_support_is_an_answer(pkg, monkeypatch):
    answers(monkeypatch, [HEALING, HARM, SPARE])
    out = main_claims.find(pkg)
    assert [[q.text for q in c.quotes] for c in out.claims] == [[CLAIM, BOTH], [BOTH], [REACH]]
    healing, harm, spare = out.claims
    assert [(e.key, e.printed, e.place) for e in healing.direct] == [("T001", "-0.6", "Results")]
    assert [(e.key, e.printed, e.description) for e in healing.context] == [("T002[1,1]", "78.1% (74 to 82)", "Short")]
    assert not harm.direct and [p.text for p in harm.not_extracted] == ["Table 2: Harms."]
    assert not spare.direct and not spare.not_extracted
    assert not out.stale and out.search


def test_labels_that_dont_exist_are_ignored(pkg, monkeypatch):
    answers(monkeypatch, [(["sec1.p1.s3", "S99"], ["T001", "T009", "T002[0,0]", "T002[2, 2]", "T002"], ["T001"], ["S0"]), (["S99"], ["T001"], [], []),
                          (["tab1"], ["T001"], [], [])])
    c, = main_claims.find(pkg).claims
    assert [e.key for e in c.direct] == ["T001", "T002[2,2]"] and [e.key for e in c.context] == ["T002"] and c.not_extracted == []


def test_claims_have_distinct_ids(pkg, monkeypatch):
    answers(monkeypatch, [HEALING, HARM, SPARE])
    ids = [c.id for c in main_claims.find(pkg).claims]
    assert len(set(ids)) == 3 and all(re.fullmatch(r"F[0-9a-f]{10}", i) for i in ids)


def test_at_most_five_claims(pkg, monkeypatch):
    answers(monkeypatch, [SPARE] * 7)
    assert len(main_claims.find(pkg).claims) == main_claims.MAX_CLAIMS


def test_support_through_a_same_result_link_says_so(pkg, monkeypatch):
    same_results.decide(pkg, "same", ["T001", "T002[2,2]"])
    answers(monkeypatch, [HEALING])
    c, = main_claims.find(pkg).claims
    assert [(e.key, e.through) for e in c.direct] == [("T001", None), ("T002[2,2]", "T001")]
    same_results.decide(pkg, "undo", ["T001", "T002[2,2]"])
    assert [e.key for e in main_claims.load(pkg).claims[0].direct] == ["T001"]


def test_a_persons_decisions_survive_a_new_search(pkg, monkeypatch):
    answers(monkeypatch, [HEALING, HARM, SPARE])
    healing, harm, spare = main_claims.find(pkg).claims
    main_claims.correct(pkg, healing.id, [ref("sec1.p1.s3")], ["T002[2,2]"])
    main_claims.remove(pkg, spare.id)
    out = main_claims.add(pkg, [ref("sec1.p1.s2")], context=["T001"])
    expected = [(["sec1.p1.s3"], ["T002[2,2]"]), (["sec1.p1.s2"], []), (["sec1.p1.s2"], [])]
    assert shape(out) == expected and [c.by_person for c in out.claims] == [True, False, True]
    # The next answer words things a little differently: the same claims are still recognised, whatever their order.
    answers(monkeypatch, [(["sec1.p1.s4"], ["T001"], [], []), (["sec1.p1.s2"], [], [], ["sec2.p1.s1"]), (["sec1.p1.s3"], ["T001"], [], [])])
    out = main_claims.find(pkg)
    assert (["sec1.p1.s3"], ["T002[2,2]"]) in shape(out) and [r.quotes[0].text for r in out.removed] == [REACH]
    assert ["sec1.p1.s4"] not in [q for q, _ in shape(out)] and len(out.claims) == 2  # the added claim now stands for the model's
    restored = main_claims.restore(pkg, out.removed[0].id)
    assert (["sec1.p1.s4"], ["T001"]) in shape(restored) and restored.removed == []


def test_one_sentence_can_state_two_claims(pkg, monkeypatch):
    answers(monkeypatch, [(["sec1.p1.s2"], ["T001"], [], []), HARM])
    first, second = main_claims.find(pkg).claims
    out = main_claims.remove(pkg, second.id)
    assert shape(out) == [(["sec1.p1.s2"], ["T001"])]
    out = main_claims.remove(pkg, first.id)
    assert out.claims == [] and len(out.removed) == 2


def test_a_corrected_claim_can_be_removed_and_restored(pkg, monkeypatch):
    answers(monkeypatch, [HEALING])
    c, = main_claims.find(pkg).claims
    mine, = main_claims.correct(pkg, c.id, [ref("sec1.p1.s3")]).claims
    assert mine.corrected and mine.direct == []
    mine, = main_claims.correct(pkg, mine.id, [ref("sec1.p1.s3")], ["T001"]).claims
    out = main_claims.remove(pkg, mine.id)
    assert out.claims == [] and shape(main_claims.restore(pkg, out.removed[0].id)) == [(["sec1.p1.s3", "sec1.p1.s2"], ["T001"])]
    added = main_claims.add(pkg, [ref("sec1.p1.s4")]).claims[-1]
    assert main_claims.remove(pkg, added.id).removed == []  # nothing of the model's to go back to


def test_changed_targets_and_sentences_make_it_stale(pkg, monkeypatch):
    answers(monkeypatch, [HEALING, SPARE])
    main_claims.find(pkg)
    Curation(pkg, "targets").patch("T001", {"description": "Something else"})
    out = main_claims.load(pkg)
    assert out.stale and out.changed_targets == ["T001"] and shape(out)[0] == (["sec1.p1.s3", "sec1.p1.s2"], [])
    main_claims.find(pkg)
    monkeypatch.setattr(extractions, "users", lambda *_: [])
    extractions._store(pkg, "ex-x", paper("Other words."), ExtractionMeta(added_at=now(), method="parse", fulltexts=["ft-x"]), True)
    out = main_claims.load(pkg)
    assert out.stale and [q.id for q in out.claims[0].quotes] == ["sec1.p1.s2"]  # never other words than those that were chosen


def test_a_target_that_is_gone_makes_it_stale(pkg, monkeypatch):
    answers(monkeypatch, [HEALING])
    assert main_claims.find(pkg).stale is False
    Curation(pkg, "targets").delete("T001")
    out = main_claims.load(pkg)
    assert out.stale and out.changed_targets == [] and shape(out)[0][1] == []


def test_the_text_a_persons_claim_quotes_cant_be_deleted(pkg):
    main_claims.add(pkg, [ref("sec1.p1.s3")])
    assert "main claim P1" in extractions.users(pkg, "ex-x")
    main_claims.remove(pkg, "P1")
    assert "main claim P1" not in extractions.users(pkg, "ex-x")


@pytest.mark.parametrize("change, code", [
    (lambda p: main_claims.add(p, []), "request_invalid"), (lambda p: main_claims.add(p, [ref("tab1")]), "request_invalid"),
    (lambda p: main_claims.add(p, [ref("sec9.p1.s1")]), "not_found"), (lambda p: main_claims.add(p, [ref("sec1.p1.s3")], ["T009"]), "not_found"),
    (lambda p: main_claims.add(p, [ref("sec1.p1.s3")], ["T002[0,0]"]), "not_found"), (lambda p: main_claims.add(p, [ref("sec1.p1.s3")], ["T002"]), "request_invalid"),
    (lambda p: main_claims.remove(p, "F1"), "not_found"), (lambda p: main_claims.restore(p, "P1"), "not_found")])
def test_refused_changes(pkg, change, code):
    with pytest.raises(ApiError) as e:
        change(pkg)
    assert e.value.code == code and not pkg.path(main_claims.FILE).exists()


def test_without_targets_there_is_nothing_to_link(ws, tmp_path):  # noqa: F811
    with pytest.raises(ApiError) as e:
        main_claims.find(ws.create_package(tmp_path / "empty")._pkg)
    assert e.value.code == "no_cited_targets"


def test_a_bad_answer_keeps_the_last_claims(pkg, monkeypatch):
    answers(monkeypatch, [SPARE])
    main_claims.find(pkg)
    monkeypatch.setattr(llm, "run", lambda p, task, prompt, **k: _make_call(p.root, task, prompt, '{"claims": [{"direct": 3}]}', recipe=k["recipe"]))
    with pytest.raises(ApiError) as e:
        main_claims.find(pkg)
    assert e.value.code == "llm_output_invalid" and shape(main_claims.load(pkg)) == [(["sec1.p1.s4"], [])]


def test_the_blind_agent_and_the_plan_never_see_claims(pkg, monkeypatch):
    """Claims say in words what the paper found."""
    answers(monkeypatch, [HEALING, HARM, SPARE])
    main_claims.find(pkg)
    main_claims.add(pkg, [ref("sec1.p1.s3")], ["T001"])
    assert main_claims.FILE in blinding.SENSITIVE
    view = blinding.BlindView(pkg)
    texts = [json.dumps(view.blind_targets()), view.paper(), json.dumps(view.blind_plan()), Curation(pkg, "actions")._targets_listing(),
             *(scripts.agent_prompt(pkg, template) for template in scripts.templates().values())]
    for text in texts:
        assert not any(words in text for words in (CLAIM, BOTH, REACH, "main claim", main_claims.FILE))


def test_the_agents_lists_of_open_decisions_and_same_results_name_no_claim(pkg, monkeypatch):
    """Both lists reach the blinded agent, and same results also extend a claim's support."""
    Curation(pkg, "actions").add({"kind": "analysis", "summary": "Compare healing", "refs": [ref("sec2.p1.s1").model_dump()]})
    step_settings.add(pkg, {"actions": ["A01"], "aspect": "test", "question": "One- or two-sided?", "options": ["one", "two"]})
    same_results.decide(pkg, "same", ["T001", "T002[2,2]"])
    prompts = lambda: [scripts.agent_prompt(pkg, t, open_settings=True) for t in scripts.templates().values()]  # noqa: E731
    before = prompts()
    assert all("One- or two-sided?" in p and "T002" in p for p in before)
    answers(monkeypatch, [HEALING, HARM, SPARE])
    main_claims.find(pkg)
    main_claims.add(pkg, [ref("sec1.p1.s3")], ["T001"])
    assert [e.through for e in main_claims.load(pkg).claims[0].direct] == [None, "T001"]
    assert prompts() == before
    search = step_settings.Reading(pkg).prompt(recipes.default("step-settings"))
    assert not any(words in search for words in (CLAIM, BOTH, REACH, main_claims.FILE))


def test_the_file_stays_local_and_is_checked(pkg):
    main_claims.add(pkg, [ref("sec1.p1.s3")])
    assert main_claims.FILE not in {p.name for p in files.disk_files(pkg)}
    assert main_claims.FILE in {rel for _, rel in versions._stored_files(pkg.root, {})}
    pkg.path(main_claims.FILE).write_text("{")
    with pytest.raises(ApiError) as e:
        main_claims.load(pkg)
    assert e.value.code == "package_invalid"


def test_the_library(ws, tmp_path, monkeypatch):  # noqa: F811
    handle = ws.create_package(tmp_path / "lib")
    extractions._store(handle._pkg, "ex-x", paper(), ExtractionMeta(added_at=now(), method="parse", fulltexts=["ft-x"]), False)
    handle.add_target(type="number", expected="-0.6", description="Difference in healing", refs=[ref("sec2.p1.s1")])
    answers(monkeypatch, [HEALING])
    c, = handle.find_main_claims().claims
    mine, = handle.correct_main_claim(c.id, [ref("sec1.p1.s3")], direct=["T001"]).claims
    removed, = handle.remove_main_claim(mine.id).removed
    assert handle.restore_main_claim(removed.id).claims == [c]
    assert handle.add_main_claim([ref("sec1.p1.s4")]).claims == handle.main_claims().claims


def test_the_api(client, pkg_a, monkeypatch):  # noqa: F811
    extractions._store(pkg_a, "ex-x", paper(), ExtractionMeta(added_at=now(), method="parse", fulltexts=["ft-x"]), False)
    url = f"/v1/packages/{pkg_a.id}/main-claims"
    problem(client.post(url, json={}), 409, "no_cited_targets")
    Curation(pkg_a, "targets").add({"type": "number", "expected": "-0.6", "description": "Difference", "refs": [ref("sec2.p1.s1").model_dump()]})
    assert client.get(url).json() == {"claims": [], "removed": [], "search": None, "stale": False, "changed_targets": []}
    answers(monkeypatch, [HEALING])
    claim, = client.post(url, json={}).json()["claims"]
    assert claim["quotes"][0]["text"] == CLAIM and [e["key"] for e in claim["direct"]] == ["T001"]
    quote = {"extraction": "ex-x", "id": "sec1.p1.s4"}
    corrected, = client.put(f"{url}/items/{claim['id']}", json={"quotes": [quote]}).json()["claims"]
    assert corrected["by_person"] and corrected["direct"] == []
    assert client.post(f"{url}/items/{corrected['id']}/restore").json()["claims"] == [claim]
    removed, = client.post(f"{url}/items/{claim['id']}/remove").json()["removed"]
    assert removed["quotes"][0]["text"] == CLAIM
    added = client.post(f"{url}/items", json={"quotes": [quote], "direct": ["T001"]})
    assert added.status_code == 201 and added.headers["Location"] == url and len(added.json()["claims"]) == 1
    problem(client.post(f"{url}/items", json={"quotes": [quote], "direct": ["T009"]}), 404, "not_found")
    problem(client.post(f"{url}/items/F1/remove"), 404, "not_found")


def test_the_cli(monkeypatch):
    monkeypatch.setattr(cli, "call", lambda method, path, body=None, **_: [method, path, body])
    run = lambda *args: json.loads(CliRunner().invoke(cli.app, ["main-claims", *args]).stdout)  # noqa: E731
    url = "/packages/p/main-claims"
    assert run("show", "p") == ["GET", url, None]
    assert run("find", "p", "--model", "m") == ["POST", url, {"llm_profile": None, "llm_model": "m"}]
    content = {"quotes": [{"extraction": "ex-x", "id": "sec1.p1.s3"}], "direct": ["T001", "T002[2,2]"], "context": [],
               "not_extracted": [{"extraction": "ex-x", "id": "tab2"}]}
    options = ["ex-x#sec1.p1.s3", "--direct", "T001", "--direct", "T002[2,2]", "--not-extracted", "ex-x#tab2"]
    assert run("add", "p", *options) == ["POST", url + "/items", content]
    assert run("correct", "p", "F1", *options) == ["PUT", url + "/items/F1", content]
    assert run("remove", "p", "F1") == ["POST", url + "/items/F1/remove", None]
    assert run("restore", "p", "R1") == ["POST", url + "/items/R1/restore", None]
    assert CliRunner().invoke(cli.app, ["main-claims", "add", "p", "sec1.p1.s3"]).exit_code == 2
