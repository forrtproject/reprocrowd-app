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


def test_an_extraction_replaced_after_freezing_blocks_the_archive(client, pkg, tmp_path):
    """A package from before the protection: the extraction was replaced after the targets were frozen."""
    from reprocrowd import extractions
    from reprocrowd.package import Registry
    from test_jobs import wait
    from test_run import SCRIPT

    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    (root / "analysis.py").write_text(SCRIPT)
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(P + "/report", json={}).status_code == 201
    assert client.post(P + "/fulltexts", json={"path": str(changed_copy(tmp_path))}).status_code == 201
    package = Registry().get(pkg)
    users, extractions.users = extractions.users, lambda *a: []  # as before #172: nothing stopped the replacement
    try:
        extractions.parse(package, "ft-changed-tei", "ex-paper-tei", replace=True)
    finally:
        extractions.users = users
    assert client.put(P + "/report", json={}).status_code == 200  # the report alone can't tell
    e = problem(client.put(P + "/archive"), 409, "extraction_changed")
    assert e["extractions"] == ["ex-paper-tei"]


def test_reparsing_the_same_text_leaves_the_extraction_untouched(client, pkg):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    before = client.get(P + "/manifest").json()
    assert client.put(P + "/extractions/ex-paper-tei", json={"method": "parse", "fulltext": "ft-paper-tei"}).status_code == 200
    after = client.get(P + "/manifest").json()
    pick = lambda m: next(r for r in m["resources"] if r["name"] == "ex-paper-tei")
    assert pick(after) == pick(before)  # not even its time, which the archive compares with the frozen files'
