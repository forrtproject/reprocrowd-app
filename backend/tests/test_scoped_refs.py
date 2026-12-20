"""A scoped LLM run (“extract from marked text only”) may only cite the passages its prompt showed (issue #173).

The scenario model always cites sec3.p1.s1, sec3.p1.s2 and tab1 for targets, and sec2.p1.s2 / sec2.p1.s1 for actions.
"""
from __future__ import annotations

from reprocrowd.extractions import Scope, listing, listing_with_ids
from reprocrowd.schemas.document import Document
from test_automation import FIXTURES, client, new_package  # noqa: F401  (client is a fixture)

PATCH = {"Content-Type": "application/merge-patch+json"}
OUTSIDE = "but not in the text supplied for this request"


def run(client, url, kind, scope=None):
    body = {"extraction": "ex-scenario-jats", "profile": "scenario"} | ({"scope": scope} if scope is not None else {})
    r = client.post(f"{url}/{kind}/runs", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def cited(run_json):
    return [[ref["id"] for ref in e["base"]["refs"]] for e in run_json["entries"]]


def rejected(run_json):
    return {tuple(r["item"]["refs"]): r["errors"] for r in run_json["rejected"]}


def test_scoped_targets_keep_only_citations_of_the_supplied_text(client, tmp_path):
    url = new_package(client, tmp_path)
    r = run(client, url, "targets", {"items": ["sec3.p1.s1"]})
    assert cited(r) == [["sec3.p1.s1"]]  # a mixed answer: the valid item is kept
    errors = rejected(r)
    assert set(errors) == {("sec3.p1.s2",), ("tab1",)}
    assert errors[("sec3.p1.s2",)] == [f"refs: 'sec3.p1.s2' is in ex-scenario-jats {OUTSIDE}"]
    assert errors[("tab1",)] == [f"refs: 'tab1' is in ex-scenario-jats {OUTSIDE}"]
    assert [t["item"]["refs"][0]["id"] for t in client.get(url + "/targets").json()] == ["sec3.p1.s1"]

    # People may still cite anything in the extraction: a manual item, an edit of the accepted entry, a restore.
    T = r["entries"][0]["base"]["id"]
    manual = {"type": "number", "description": "A minus B", "expected": "14.30", "refs": [{"extraction": "ex-scenario-jats", "id": "sec3.p1.s2"}]}
    assert client.post(url + "/targets", json=manual).status_code == 201
    p = client.patch(f"{url}/targets/{T}", json={"refs": [{"extraction": "ex-scenario-jats", "id": "tab1"}]}, headers=PATCH)
    assert p.status_code == 200, p.text
    restored = client.delete(f"{url}/targets/{T}/edit")
    assert restored.status_code == 200 and [ref["id"] for ref in restored.json()["refs"]] == ["sec3.p1.s1"]


def test_one_citation_outside_the_supplied_text_rejects_the_whole_item(client, tmp_path, monkeypatch):
    from reprocrowd import llm

    url = new_package(client, tmp_path)
    item = {"type": "number", "description": "Mean A", "expected": "512.40", "refs": ["sec3.p1.s1", "sec3.p1.s2"]}
    monkeypatch.setattr(llm, "output_json", lambda call: {"targets": [item]})
    r = run(client, url, "targets", {"items": ["sec3.p1.s1"]})
    assert r["entries"] == [] and r["rejected"] == [{"item": item, "errors": [f"refs: 'sec3.p1.s2' is in ex-scenario-jats {OUTSIDE}"]}]
    assert client.get(url + "/targets").json() == []


def test_the_reported_actions_case_stores_nothing(client, tmp_path):
    url = new_package(client, tmp_path)
    run(client, url, "targets")
    a = run(client, url, "actions", {"items": ["sec3.p1.s1"]})
    assert a["entries"] == []
    assert {r["item"]["key"]: r["errors"] for r in a["rejected"]}["A1"] == [f"refs: 'sec2.p1.s2' is in ex-scenario-jats {OUTSIDE}"]


def test_scoped_sections_include_their_tables(client, tmp_path):
    url = new_package(client, tmp_path)
    r = run(client, url, "targets", {"sections": ["sec3"]})
    assert cited(r) == [["sec3.p1.s1"], ["sec3.p1.s2"], ["tab1"]] and r["rejected"] == []


def test_unrestricted_runs_are_unchanged(client, tmp_path):
    url = new_package(client, tmp_path)
    r = run(client, url, "targets")
    assert cited(r) == [["sec3.p1.s1"], ["sec3.p1.s2"], ["tab1"]] and r["rejected"] == []
    a = run(client, url, "actions")
    assert cited(a) == [["sec2.p1.s2"], ["sec2.p1.s1"]]  # A3 fails only on its unknown dependency


def test_scoped_actions_keep_only_citations_of_the_supplied_text(client, tmp_path):
    url = new_package(client, tmp_path)
    run(client, url, "targets")
    a = run(client, url, "actions", {"items": ["sec2.p1.s2"]})
    assert cited(a) == [["sec2.p1.s2"]]
    by_key = {r["item"]["key"]: r["errors"] for r in a["rejected"]}
    assert by_key["A2"] == [f"refs: 'sec2.p1.s1' is in ex-scenario-jats {OUTSIDE}"]
    # Every problem is listed: those the text shows (recipes.extract) and those the package does (Curation).
    assert by_key["A3"] == [f"refs: 'sec2.p1.s1' is in ex-scenario-jats {OUTSIDE}", "depends_on: A9 are not keys of earlier actions"]

    A = a["entries"][0]["base"]["id"]
    manual = {"kind": "analysis", "summary": "By hand", "refs": [{"extraction": "ex-scenario-jats", "id": "sec3.p1.s1"}]}
    assert client.post(url + "/actions", json=manual).status_code == 201
    p = client.patch(f"{url}/actions/{A}", json={"refs": [{"extraction": "ex-scenario-jats", "id": "sec2.p1.s1"}]}, headers=PATCH)
    assert p.status_code == 200, p.text


def test_a_table_the_scoped_text_mentions_may_be_cited(client, tmp_path):
    jats = tmp_path / "mentions.jats.xml"
    jats.write_text((FIXTURES / "scenario.jats.xml").read_text(encoding="utf-8")
                    .replace("A minus B was 14.30 ms.", "A minus B was 14.30 ms (Table 1)."), encoding="utf-8")
    url = new_package(client, tmp_path, paper=False)
    assert client.post(url + "/fulltexts", json={"path": str(jats)}).status_code == 201
    assert client.post(url + "/extractions", json={"method": "parse", "fulltext": "ft-mentions-jats", "name": "ex-scenario-jats"}).status_code == 201
    r = run(client, url, "targets", {"items": ["sec3.p1.s2"]})
    assert cited(r) == [["sec3.p1.s2"], ["tab1"]]
    assert list(rejected(r)) == [("sec3.p1.s1",)]


def _doc() -> Document:
    return Document.model_validate({
        "title": "T", "source": {"method": "parse", "fulltexts": ["ft-x"]},
        "sections": [{"id": "sec1", "title": "Results", "level": 1, "paragraphs": [{"id": "sec1.p1", "sentences": [
            {"id": "sec1.p1.s1", "text": "See Figure 1."}, {"id": "sec1.p1.s2", "text": "Nothing else."}]}]}],
        "figures": [{"id": "fig1", "label": "Figure 1", "section": "sec1", "caption": [{"id": "fig1.s1", "text": "Times."}]}],
        "tables": [{"id": "tab1", "label": "Table 1", "section": None, "caption": [{"id": "tab1.s1", "text": "Means."}, {"id": "tab1.s2", "text": "SDs."}], "rows": [["A", "1"]]}],
    })


def test_listing_ids_are_exactly_the_ids_it_shows():
    doc = _doc()
    cases = {
        (): set(doc.index()),  # unrestricted: everything
        ("sec1.p1.s1",): {"sec1.p1.s1", "fig1", "fig1.s1"},  # the mentioned figure and its caption
        ("tab1",): {"tab1", "tab1.s1", "tab1.s2"},  # a float brings its captions
        ("tab1.s2",): {"tab1", "tab1.s1", "tab1.s2"},  # a caption sentence brings its float
    }
    for items, want in cases.items():
        text, ids = listing_with_ids(doc, Scope(items=list(items)))
        assert ids == want, items
        assert text == listing(doc, Scope(items=list(items)))
        assert {i for i in doc.index() if f"[{i}]" in text} == ids, items  # the set mirrors the brackets shown
