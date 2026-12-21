"""A cited extraction keeps its text (#172): refs are passage ids, so replacing the text under them would move a citation to
other words while the report, the archive's fingerprints and the model's answers still name the same id."""
import json
from pathlib import Path

from reprocrowd import llm
from test_api import problem
from test_run import FIXTURES, package_with_targets


def changed_copy(tmp_path: Path) -> Path:
    """The same paper with one reported number changed and the structure (so every passage id) unchanged."""
    p = tmp_path / "changed.tei.xml"
    p.write_text((FIXTURES / "paper.tei.xml").read_text().replace("2.31", "9.99"))
    return p


def test_a_cited_extraction_cannot_be_replaced_but_an_unused_one_can(client, pkg, tmp_path):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    assert client.post(P + "/fulltexts", json={"path": str(changed_copy(tmp_path))}).status_code == 201
    before = (root / "extractions" / "ex-paper-tei.json").read_bytes()

    e = problem(client.put(P + "/extractions/ex-paper-tei", json={"method": "parse", "fulltext": "ft-changed-tei"}), 409, "in_use")
    assert {"T001", "A01"} <= set(e["used_by"]) and "results_schema.json:T001" in e["used_by"] and "analysis_plan.json:A01" in e["used_by"]
    assert (root / "extractions" / "ex-paper-tei.json").read_bytes() == before
    # parsing the same full text again gives the same text: no change, so allowed
    assert client.put(P + "/extractions/ex-paper-tei", json={"method": "parse", "fulltext": "ft-paper-tei"}).status_code == 200

    # an extraction nothing cites stays replaceable
    assert client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-changed-tei", "name": "ex-spare"}).status_code == 201
    assert client.put(P + "/extractions/ex-spare", json={"method": "parse", "fulltext": "ft-paper-tei"}).status_code == 200


def test_frozen_citations_protect_an_extraction_after_the_curated_items_are_gone(client, pkg, tmp_path):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    assert client.delete(P + "/actions/A01").status_code == 204
    for t in ("T001", "T002", "T003", "T004"):
        assert client.delete(f"{P}/targets/{t}").status_code == 204
    assert client.post(P + "/fulltexts", json={"path": str(changed_copy(tmp_path))}).status_code == 201
    # results_schema.json and analysis_plan.json still cite it: the archive would fingerprint other text for the same ids
    e = problem(client.put(P + "/extractions/ex-paper-tei", json={"method": "parse", "fulltext": "ft-changed-tei"}), 409, "in_use")
    assert e["used_by"][0].startswith("results_schema.json:")
    problem(client.delete(P + "/extractions/ex-paper-tei"), 409, "in_use")
    assert "2.31" in (root / "extractions" / "ex-paper-tei.json").read_text()


def test_a_model_answer_is_dropped_if_its_extraction_changed_during_the_call(client, pkg, tmp_path, monkeypatch):
    from reprocrowd import extractions
    from reprocrowd.package import Registry

    P = f"/v1/packages/{pkg}"
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.tei.xml")})
    client.post(P + "/fulltexts", json={"path": str(changed_copy(tmp_path))})
    client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"})
    real = llm.run

    def replaced_meanwhile(*args, **kw):
        call = real(*args, **kw)
        # another request replaces the (still unused) extraction while the model answers
        extractions.parse(Registry().get(pkg), "ft-changed-tei", "ex-paper-tei", replace=True)
        return call

    monkeypatch.setattr(llm, "run", replaced_meanwhile)
    e = problem(client.post(P + "/targets/runs", json={"extraction": "ex-paper-tei"}), 409, "extraction_changed")
    assert e["call"] and e["extraction"] == "ex-paper-tei"
    root = Path(client.get(P).json()["path"])
    assert json.loads((root / "targets.json").read_text())["llm_runs"] == []  # nothing cites the new text by the old ids
    monkeypatch.setattr(llm, "run", real)
    assert client.post(P + "/targets/runs", json={"extraction": "ex-paper-tei"}).status_code == 201


def test_an_extraction_replaced_after_freezing_blocks_the_archive(client, pkg, tmp_path, monkeypatch):
    """A package from before the protection: the extraction was replaced after the targets were frozen, here within the same
    second (times are kept in whole seconds), and after the ZIP was made."""
    from reprocrowd import extractions
    from reprocrowd.package import Registry
    from test_jobs import wait
    from test_run import SCRIPT

    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    (root / "analysis.py").write_text(SCRIPT)
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(P + "/report", json={}).status_code == 201
    assert client.put(P + "/archive").status_code == 201
    assert client.post(P + "/fulltexts", json={"path": str(changed_copy(tmp_path))}).status_code == 201
    package = Registry().get(pkg)
    frozen_at = next(r for r in package.load().resources if r.path == "results_schema.json").reprocrowd.added_at
    monkeypatch.setattr(extractions, "users", lambda *a: [])  # as before #172: nothing stopped the replacement
    monkeypatch.setattr(extractions, "now", lambda: frozen_at)
    extractions.parse(package, "ft-changed-tei", "ex-paper-tei", replace=True)
    monkeypatch.undo()
    # the ZIP made before still matches the manifest's basis for some checks; it is refused all the same
    problem(client.get(P + "/archive"), 409, "extraction_replaced")
    assert client.put(P + "/report", json={}).status_code == 200  # the report alone can't tell
    e = problem(client.put(P + "/archive"), 409, "extraction_replaced")
    assert e["extractions"] == ["ex-paper-tei"]


def test_a_model_item_keeps_its_extraction_while_a_person_edits_its_refs_away(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.tei.xml")})
    client.post(P + "/fulltexts", json={"path": str(changed_copy(tmp_path))})
    client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"})
    run = client.post(P + "/targets/runs", json={"extraction": "ex-paper-tei"})
    assert run.status_code == 201, run.text
    tid = run.json()["entries"][0]["base"]["id"]
    for t in run.json()["entries"][1:]:
        assert client.patch(f"{P}/targets/{t['base']['id']}", json={"refs": [], "unreferenced": True, "note": "n"}).status_code == 200
    r = client.patch(f"{P}/targets/{tid}", json={"refs": [], "unreferenced": True, "note": "checked by hand"})
    assert r.status_code == 200, r.text
    # dropping the edit would restore the extracted refs, so the extraction stays cited
    e = problem(client.put(P + "/extractions/ex-paper-tei", json={"method": "parse", "fulltext": "ft-changed-tei"}), 409, "in_use")
    assert tid in e["used_by"]


def test_reconciling_into_a_cited_extraction_is_refused_before_the_model_is_called(client, pkg, monkeypatch):
    package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"

    def no_call(*a, **kw):
        raise AssertionError("the model was called")

    monkeypatch.setattr(llm, "run", no_call)
    problem(client.put(P + "/extractions/ex-paper-tei", json={"method": "reconcile", "sources": ["ft-paper-tei"]}), 409, "in_use")


def test_reparsing_the_same_text_leaves_the_extraction_untouched(client, pkg):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    before = client.get(P + "/manifest").json()
    assert client.put(P + "/extractions/ex-paper-tei", json={"method": "parse", "fulltext": "ft-paper-tei"}).status_code == 200
    after = client.get(P + "/manifest").json()
    pick = lambda m: next(r for r in m["resources"] if r["name"] == "ex-paper-tei")
    assert pick(after) == pick(before)  # not even its time, which the archive compares with the frozen files'


def test_an_unreadable_frozen_file_still_protects_its_extraction(client, pkg, tmp_path):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    assert client.post(P + "/fulltexts", json={"path": str(changed_copy(tmp_path))}).status_code == 201
    assert client.delete(P + "/actions/A01").status_code == 204
    for t in ("T001", "T002", "T003", "T004"):
        assert client.delete(f"{P}/targets/{t}").status_code == 204
    (root / "analysis_plan.json").write_text('{"schema_version": "1.1", "steps": 3}')  # valid JSON, wrong shape
    (root / "results_schema.json").write_text("{not json")
    e = problem(client.put(P + "/extractions/ex-paper-tei", json={"method": "parse", "fulltext": "ft-changed-tei"}), 409, "in_use")
    assert e["used_by"] == ["results_schema.json (unreadable)", "analysis_plan.json (unreadable)"]


def test_an_unused_extraction_with_a_broken_file_can_be_deleted(client, pkg):
    P = f"/v1/packages/{pkg}"
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.tei.xml")})
    assert client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"}).status_code == 201
    root = Path(client.get(P).json()["path"])
    (root / "extractions" / "ex-paper-tei.json").write_text("{broken")
    assert client.delete(P + "/extractions/ex-paper-tei").status_code == 204
    problem(client.delete(P + "/extractions/ex-paper-tei"), 404, "not_found")


def test_left_out_targets_frozen_in_the_selection_protect_their_extraction(client, pkg, tmp_path):
    """The report's "What was not checked" names left-out targets and what each run was shown, by passage id."""
    from reprocrowd import curation, extractions
    from reprocrowd.package import Registry

    P = f"/v1/packages/{pkg}"
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.tei.xml")})
    client.post(P + "/fulltexts", json={"path": str(changed_copy(tmp_path))})
    client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"})
    run = client.post(P + "/targets/runs", json={"extraction": "ex-paper-tei"}).json()
    assert client.patch(f"{P}/targets/runs/{run['id']}", json={"disabled": True, "disabled_reason": "out of scope"}).status_code == 200
    curation.freeze_targets(Registry().get(pkg))
    assert client.delete(f"{P}/targets/runs/{run['id']}").status_code == 204  # the curated items are gone, the frozen record stays
    e = problem(client.put(P + "/extractions/ex-paper-tei", json={"method": "parse", "fulltext": "ft-changed-tei"}), 409, "in_use")
    left = run["entries"][0]["base"]["id"]
    assert f"results_schema.json:selection:{left}" in e["used_by"] and f"results_schema.json:selection:{run['id']}" in e["used_by"]
    problem(client.delete(P + "/extractions/ex-paper-tei"), 409, "in_use")

    package = Registry().get(pkg)  # a selection that can't be read may cite it too
    data = package.read_json("results_schema.json")
    for broken in ("broken", "", {}):
        data["selection"] = {"left_out": broken}
        package.path("results_schema.json").write_text(json.dumps(data))
        assert extractions.users(package, "ex-paper-tei") == ["results_schema.json (unreadable)"]
