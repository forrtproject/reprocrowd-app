import json
import shutil
from pathlib import Path

import httpx
import pytest
import respx

from conftest import FIXTURES

WORK = {
    "id": "https://openalex.org/W1",
    "title": "The Extent and Consequences of P-Hacking in Science",
    "publication_year": 2015,
    "ids": {"openalex": "https://openalex.org/W1", "doi": "https://doi.org/10.1371/journal.pbio.1002106",
            "pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/4359000"},
    "authorships": [{"author": {"display_name": "M. L. Head"}}],
    "best_oa_location": {"pdf_url": "https://example.org/paper.pdf"},
    "locations": [{"pdf_url": "https://example.org/landing.pdf", "source": {"display_name": "Mirror"}}],
    "has_content": {"pdf": True},
}


def mock_openalex():
    respx.get(url__regex=r"https://api\.openalex\.org/works/doi:10\.1371/journal\.pbio\.1002106.*").mock(return_value=httpx.Response(200, json=WORK))
    respx.get(url__regex=r"https://api\.openalex\.org/works/doi:10\.1234/missing.*").mock(return_value=httpx.Response(404))
    respx.get("https://example.org/paper.pdf").mock(return_value=httpx.Response(200, content=(FIXTURES / "paper.pdf").read_bytes()))
    respx.get("https://example.org/landing.pdf").mock(return_value=httpx.Response(200, text="<html>landing page</html>"))
    respx.get(url__regex=r"https://www\.ebi\.ac\.uk/.*PMC4359000/fullTextXML").mock(
        return_value=httpx.Response(200, content=(FIXTURES / "paper.jats.xml").read_bytes()))


def problem(r, status, code):
    assert r.status_code == status, r.text
    assert r.headers["content-type"].startswith("application/problem+json")
    body = r.json()
    assert body["code"] == code and body["type"] == f"/v1/problems/{code}" and body["status"] == status
    return body


# ---------- packages and metadata ----------


@respx.mock
def test_package_and_metadata(client, tmp_path):
    mock_openalex()
    r = client.post("/v1/packages", json={"path": str(tmp_path / "p1"), "identifier": "https://doi.org/10.1371/JOURNAL.PBIO.1002106", "fetch_metadata": True})
    assert r.status_code == 201 and r.headers["location"] == "/v1/packages/p1"
    body = r.json()
    assert body["identifier"] == {"scheme": "doi", "value": "10.1371/journal.pbio.1002106"}
    assert body["identifiers"]["pmcid"] == "PMC4359000" and body["title"].startswith("The Extent")
    assert (tmp_path / "p1" / "datapackage.json").exists() and (tmp_path / "p1" / "schemas" / "document.schema.json").exists()

    problem(client.post("/v1/packages/p1/metadata", json={}), 409, "metadata_exists")
    problem(client.post("/v1/packages/p1/metadata", json={"identifier": "10.1234/other"}), 409, "metadata_exists")
    assert client.put("/v1/packages/p1/metadata", json={}).status_code == 200
    problem(client.put("/v1/packages/p1/metadata", json={"identifier": "10.1234/missing"}), 404, "openalex_not_found")
    assert client.get("/v1/packages/p1/metadata").json()["publication_year"] == 2015

    problem(client.post("/v1/packages", json={"path": str(tmp_path / "p1")}), 409, "package_exists")
    problem(client.post("/v1/packages", json={"path": str(tmp_path / "x"), "identifier": "nonsense"}), 400, "invalid_identifier")
    problem(client.get("/v1/packages/nope"), 404, "not_found")
    problem(client.post("/v1/packages", json={"path": 3, "bogus": 1}), 422, "request_invalid")

    assert client.delete("/v1/packages/p1").status_code == 204
    r = client.post("/v1/packages", json={"path": str(tmp_path / "p1"), "adopt": True})
    assert r.status_code == 201 and r.json()["title"].startswith("The Extent")


def test_metadata_needs_identifier(client, tmp_path):
    client.post("/v1/packages", json={"path": str(tmp_path / "noid")})
    problem(client.post("/v1/packages/noid/metadata", json={}), 400, "no_identifier")


# ---------- full texts ----------


@respx.mock
def test_fulltexts(client, pkg, tmp_path):
    mock_openalex()
    for name in ("paper.tei.xml", "paper.jats.xml", "paper.docling.json", "paper.pdf"):
        r = client.post(f"/v1/packages/{pkg}/fulltexts", json={"path": str(FIXTURES / name)})
        assert r.status_code == 201, r.text
    names = [r["name"] for r in client.get(f"/v1/packages/{pkg}/fulltexts").json()]
    assert names == ["ft-paper-tei", "ft-paper-jats", "ft-paper-docling", "ft-paper-pdf"]
    res = client.get(f"/v1/packages/{pkg}/fulltexts/ft-paper-tei").json()
    assert res["reprocrowd"]["flavor"] == "tei" and res["hash"].startswith("sha256:") and res["reprocrowd"]["check"]["passed"]

    problem(client.post(f"/v1/packages/{pkg}/fulltexts", json={"path": str(FIXTURES / "paper.pdf")}), 409, "duplicate_fulltext")
    bad = tmp_path / "bad.xml"
    bad.write_text("<TEI><text>")
    body = problem(client.post(f"/v1/packages/{pkg}/fulltexts", json={"path": str(bad)}), 422, "integrity_check_failed")
    assert "not well-formed" in body["problems"][0]
    problem(client.post(f"/v1/packages/{pkg}/fulltexts", json={"path": str(tmp_path / "nope.pdf")}), 400, "not_a_file")
    assert not list((Path(client.get(f"/v1/packages/{pkg}").json()["path"]) / "fulltext").glob(".incoming*"))

    # candidates need metadata first
    problem(client.get(f"/v1/packages/{pkg}/fulltexts/candidates"), 409, "metadata_missing")
    client.post(f"/v1/packages/{pkg}/metadata", json={})
    c = client.get(f"/v1/packages/{pkg}/fulltexts/candidates").json()
    labels = {x["label"]: x for x in c["candidates"]}
    assert set(labels) == {"best open-access location", "location: Mirror", "Europe PMC JATS (PMC4359000)", "PLOS JATS"}
    assert list(labels).index("Europe PMC JATS (PMC4359000)") < list(labels).index("PLOS JATS")  # its archive has the figures
    assert any("API key" in n for n in c["notes"])
    landing = labels["location: Mirror"]["id"]
    problem(client.post(f"/v1/packages/{pkg}/fulltexts", json={"candidate": landing}), 422, "integrity_check_failed")
    jats = labels["Europe PMC JATS (PMC4359000)"]["id"]
    problem(client.post(f"/v1/packages/{pkg}/fulltexts", json={"candidate": jats}), 409, "duplicate_fulltext")
    client.delete(f"/v1/packages/{pkg}/fulltexts/ft-paper-jats")
    r = client.post(f"/v1/packages/{pkg}/fulltexts", json={"candidate": jats, "document_role": "article"})
    assert r.status_code == 201 and r.json()["reprocrowd"]["origin"]["type"] == "url"
    assert r.json()["reprocrowd"]["document_role"] == "article"
    assert client.get(f"/v1/packages/{pkg}/fulltexts/{r.json()['name']}/content").content.startswith(b"<?xml")


# ---------- extractions ----------


def add_fulltexts(client, pkg):
    for name in ("paper.tei.xml", "paper.pdf"):
        assert client.post(f"/v1/packages/{pkg}/fulltexts", json={"path": str(FIXTURES / name)}).status_code == 201


def package_files(pkg_root: Path) -> dict[str, bytes]:
    return {str(p): p.read_bytes() for p in pkg_root.rglob("*") if p.is_file() and ".git" not in p.parts}


def test_previews_show_what_a_call_sends_and_store_nothing(client, pkg):
    add_fulltexts(client, pkg)
    P = f"/v1/packages/{pkg}"
    client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"})
    root = Path(client.get(P).json()["path"])
    before = package_files(root)

    body = {"extraction": "ex-paper-tei", "scope": {"sections": ["sec3"]}, "instructions": "only the main test", "profile": "structured"}
    r = client.post(P + "/targets/runs:preview", json=body)
    assert r.status_code == 200, r.text
    target_preview = r.json()
    assert target_preview["profile"] == "structured" and target_preview["model"] == "fake-1" and target_preview["effort"] == "low"
    assert target_preview["output_schema"] == "target-llm-output"
    assert "[sec3.p1.s1]" in target_preview["prompt"] and "[sec2.p1.s1]" not in target_preview["prompt"] and "only the main test" in target_preview["prompt"]

    reconcile = {"method": "reconcile", "sources": ["ft-paper-tei", "ft-paper-pdf"], "profile": "structured"}
    r = client.post(P + "/extractions:preview", json=reconcile)
    assert r.status_code == 200, r.text
    reconcile_preview = r.json()
    path = client.get(P + "/fulltexts/ft-paper-tei").json()["path"]
    assert f"- {path} (" in reconcile_preview["prompt"] and reconcile_preview["output_schema"] == "document-draft"

    action_preview = client.post(P + "/actions/runs:preview", json={"extraction": "ex-paper-tei"}).json()
    assert action_preview["profile"] == "ok" and action_preview["output_schema"] is None  # the default profile, without structured output

    assert package_files(root) == before  # no llm-calls/ folder, no run, no change to the manifest

    call = client.post(P + "/targets/runs", json=body).json()["call"]
    assert (call["prompt"], call["argv"]) == (target_preview["prompt"], target_preview["argv"])
    assert (call["model"], call["model_used"]) == ("fake-1", "fake-1-2026")  # asked for, and what the CLI says it ran
    assert {k: call["vetting"][k] for k in ("requested", "reported", "mismatch", "effort", "status")} == {
        "requested": "fake-1", "reported": "fake-1-2026", "mismatch": True, "effort": "low", "status": "unknown"}  # both recorded; the report is checked, and names another model
    row, = client.get(P + "/usage").json()["calls"]
    assert row["vetting"] == call["vetting"]
    assert (row["id"], row["model"], row["model_used"], row["usage"]) == (call["id"], "fake-1", "fake-1-2026", None)
    assert client.post(P + "/extractions", json=reconcile).status_code == 201
    calls = [json.loads(p.read_text(encoding="utf-8")) for p in (root / "llm-calls").glob("reconcile-*/call.json")]
    assert [(c["prompt"], c["argv"]) for c in calls] == [(reconcile_preview["prompt"], reconcile_preview["argv"])]

    problem(client.post(P + "/targets/runs:preview", json={**body, "scope": {"items": ["sec7.p1.s1"]}}), 422, "unknown_ids")
    problem(client.post(P + "/targets/runs:preview", json={**body, "extraction": "ex-none"}), 404, "not_found")
    problem(client.post(P + "/targets/runs:preview", json={**body, "profile": "none"}), 400, "unknown_profile")
    # A profile without a model runs only with one picked for the run; a blank pick doesn't count (no CLI default).
    from reprocrowd.config import settings
    settings().llm_profiles["blank"] = settings().llm_profiles["ok"].model_copy(update={"model": ""})
    for extra in ({}, {"model": ""}):
        problem(client.post(P + "/targets/runs:preview", json={**body, "profile": "blank", **extra}), 409, "model_missing")
        problem(client.post(P + "/targets/runs", json={**body, "profile": "blank", **extra}), 409, "model_missing")
    assert client.post(P + "/targets/runs:preview", json={**body, "profile": "blank", "model": "picked"}).json()["model"] == "picked"
    settings().llm_profiles["lazy"] = settings().llm_profiles["ok"].model_copy(update={"effort": ""})
    problem(client.post(P + "/targets/runs:preview", json={**body, "profile": "lazy"}), 409, "effort_missing")
    problem(client.post(P + "/targets/runs", json={**body, "profile": "lazy"}), 409, "effort_missing")
    problem(client.post(P + "/extractions:preview", json={**reconcile, "sources": ["ft-none"]}), 404, "not_found")


def test_parse_and_reconcile(client, pkg):
    add_fulltexts(client, pkg)
    r = client.post(f"/v1/packages/{pkg}/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"})
    assert r.status_code == 201 and r.json()["name"] == "ex-paper-tei"
    assert r.json()["jsonSchema"] == "schemas/document.schema.json"
    problem(client.post(f"/v1/packages/{pkg}/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"}), 409, "extraction_exists")
    assert client.put(f"/v1/packages/{pkg}/extractions/ex-paper-tei", json={"method": "parse", "fulltext": "ft-paper-tei"}).status_code == 200
    assert client.post(f"/v1/packages/{pkg}/extractions", json={"method": "parse", "fulltext": "ft-paper-pdf"}).status_code == 201
    doc = client.get(f"/v1/packages/{pkg}/extractions/ex-paper-tei").json()
    assert doc["sections"][2]["paragraphs"][0]["sentences"][1]["id"] == "sec3.p1.s2"
    outline = client.get(f"/v1/packages/{pkg}/extractions/ex-paper-tei", params={"view": "outline"})
    assert outline.headers["content-type"].startswith("text/plain") and "[sec3.p1.s1] The effect was significant" in outline.text
    problem(client.delete(f"/v1/packages/{pkg}/fulltexts/ft-paper-tei"), 409, "in_use")

    body = {"method": "reconcile", "sources": ["ft-paper-tei", "ft-paper-pdf"]}
    r = client.post(f"/v1/packages/{pkg}/extractions", json=body)
    assert r.status_code == 201, r.text
    meta = r.json()["reprocrowd"]
    assert meta["method"] == "reconcile" and meta["fulltexts"] == ["ft-paper-tei", "ft-paper-pdf"]
    root = Path(client.get(f"/v1/packages/{pkg}").json()["path"])
    call = json.loads((root / "llm-calls" / meta["llm_call"] / "call.json").read_text(encoding="utf-8"))
    assert call["model"] == "fake-1" and call["effort"] == "low" and call["template"] == "default"
    assert "fulltext/paper.tei.xml" in call["prompt"] and '"DraftSection"' in call["prompt"]
    doc = client.get(f"/v1/packages/{pkg}/extractions/{r.json()['name']}").json()
    assert doc["source"]["llm_call"] == meta["llm_call"] and doc["tables"][0]["section"] == "sec1"

    # custom prompt without placeholders: files and schema are appended
    r = client.post(f"/v1/packages/{pkg}/extractions", json=body | {"prompt": "You are reconciling. Be careful.", "name": "ex-custom"})
    assert r.status_code == 201
    call = json.loads((root / "llm-calls" / r.json()["reprocrowd"]["llm_call"] / "call.json").read_text(encoding="utf-8"))
    assert call["template"] == "custom" and "## files" in call["prompt"]

    # error classes
    e = problem(client.post(f"/v1/packages/{pkg}/extractions", json=body | {"profile": "garbage"}), 422, "llm_output_invalid")
    assert e["stage"] == "json" and e["raw_output"].endswith("stdout.txt")
    e = problem(client.post(f"/v1/packages/{pkg}/extractions", json=body | {"profile": "badschema"}), 422, "llm_output_invalid")
    assert e["stage"] == "schema" and any("sentences" in x for x in e["errors"])
    e = problem(client.post(f"/v1/packages/{pkg}/extractions", json=body | {"profile": "fail"}), 502, "llm_call_failed")
    assert "overloaded" in e["stderr"]
    problem(client.post(f"/v1/packages/{pkg}/extractions", json=body | {"profile": "sleep"}), 504, "llm_timeout")
    problem(client.post(f"/v1/packages/{pkg}/extractions", json=body | {"profile": "nope"}), 400, "unknown_profile")
    problem(client.post(f"/v1/packages/{pkg}/extractions", json=body | {"argv": ["rm", "-rf", "/"]}), 422, "request_invalid")


# ---------- inputs ----------


def test_inputs(client, pkg):
    r = client.post(f"/v1/packages/{pkg}/inputs", json={"path": str(FIXTURES / "data.csv"), "note": "raw RTs"})
    assert r.status_code == 201 and r.json()[0]["reprocrowd"]["role"] == "data"
    assert r.json()[0]["reprocrowd"]["origin"] == {"type": "local", "path": "data.csv"}  # not the full path: it would be published
    r = client.post(f"/v1/packages/{pkg}/inputs", json={"path": str(FIXTURES / "replication.zip")})
    rs = r.json()
    assert [x["path"] for x in rs] == ["inputs/replication.zip", "inputs/replication/replication/analysis.R", "inputs/replication/replication/data/raw.csv"]
    assert [x["reprocrowd"]["role"] for x in rs] == ["other", "code", "data"]
    member = rs[1]["name"]
    problem(client.delete(f"/v1/packages/{pkg}/inputs/{member}"), 409, "archive_member")
    r = client.patch(f"/v1/packages/{pkg}/inputs/{member}", json={"used": False, "note": "not needed"},
                     headers={"Content-Type": "application/merge-patch+json"})
    assert r.status_code == 200 and r.json()["reprocrowd"]["used"] is False
    problem(client.patch(f"/v1/packages/{pkg}/inputs/{member}", json={"path": "x"}), 422, "request_invalid")
    assert client.delete(f"/v1/packages/{pkg}/inputs/{rs[0]['name']}").status_code == 204
    left = [x["path"] for x in client.get(f"/v1/packages/{pkg}/inputs").json()]
    assert left == ["inputs/data.csv"]
    root = Path(client.get(f"/v1/packages/{pkg}").json()["path"])
    assert not (root / "inputs" / "replication").exists()


def test_zip_limits(client, pkg, tmp_path, monkeypatch):
    """Zip bombs and huge archives are refused before anything is unpacked, and nothing is left behind."""
    import zipfile
    from reprocrowd.config import settings
    P = f"/v1/packages/{pkg}"
    bomb = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("zeros.csv", b"0" * 50_000_000)  # 50 MB of one byte compresses about 1000:1
    body = problem(client.post(P + "/inputs", json={"path": str(bomb)}), 422, "archive_too_large")
    assert "zip bomb" in body["detail"]
    many = tmp_path / "many.zip"
    with zipfile.ZipFile(many, "w") as z:
        for i in range(4):
            z.writestr(f"f{i}.csv", "a,b\n1,2\n")
    monkeypatch.setattr(settings(), "max_unpack_files", 3)
    problem(client.post(P + "/inputs", json={"path": str(many)}), 422, "archive_too_large")
    monkeypatch.setattr(settings(), "max_unpack_files", 20000)
    monkeypatch.setattr(settings(), "max_unpack_mb", 0.000001)
    problem(client.post(P + "/inputs", json={"path": str(many)}), 422, "archive_too_large")
    assert client.get(P + "/inputs").json() == []
    root = Path(client.get(P).json()["path"])
    assert not any((root / "inputs").iterdir())


def test_local_origin_keeps_only_the_name():
    """Older packages recorded the full source path; it is cut to the name when they are loaded."""
    from reprocrowd.schemas.manifest import LocalOrigin
    assert LocalOrigin(path="/home/jane.doe/IRB/participants_raw.csv").path == "participants_raw.csv"
    assert LocalOrigin(path=r"C:\Users\jane\study\data.xlsx").path == "data.xlsx"
    assert LocalOrigin(path="data.csv").path == "data.csv"


def test_inputs_bulk_delete(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    merge = {"Content-Type": "application/merge-patch+json"}
    names = lambda: sorted(x["name"] for x in client.get(P + "/inputs").json())  # noqa: E731
    (tmp_path / "extra.csv").write_text("a,b\n1,2\n")
    client.post(P + "/inputs", json={"path": str(FIXTURES / "data.csv")})
    client.post(P + "/inputs", json={"path": str(tmp_path / "extra.csv")})
    zip_, *members = client.post(P + "/inputs", json={"path": str(FIXTURES / "replication.zip")}).json()
    client.patch(P + "/inputs/in-extra.csv", json={"used": False}, headers=merge)

    # a partly used archive stays, with its unused member
    client.patch(P + f"/inputs/{members[0]['name']}", json={"used": False}, headers=merge)
    r = client.post(P + "/inputs:delete", json={"which": "unused"})
    assert r.status_code == 200 and r.json() == {"deleted": ["in-extra.csv"]}
    assert len(names()) == 2 + len(members)

    # an archive none of whose members is used goes, with its members and their folder
    client.patch(P + f"/inputs/{members[1]['name']}", json={"used": False}, headers=merge)
    r = client.post(P + "/inputs:delete", json={"which": "unused"})
    assert sorted(r.json()["deleted"]) == sorted([zip_["name"], *(m["name"] for m in members)])
    assert names() == ["in-data.csv"]
    root = Path(client.get(P).json()["path"])
    assert not (root / "inputs" / "replication").exists()
    assert client.post(P + "/inputs:delete", json={"which": "unused"}).json() == {"deleted": []}

    # all or nothing: an input used by an action blocks the whole deletion
    (tmp_path / "extra.csv").write_text("a,b\n3,4\n")
    client.post(P + "/inputs", json={"path": str(tmp_path / "extra.csv")})
    r = client.post(P + "/actions", json={"kind": "transform", "summary": "Load", "unreferenced": True, "note": "n", "inputs": ["in-data.csv"]})
    assert r.status_code == 201, r.text
    e = problem(client.post(P + "/inputs:delete", json={"which": "all"}), 409, "in_use")
    assert e["used_by"] == [r.json()["id"]] and e["inputs"] == ["in-data.csv"] and e["by_input"] == {"in-data.csv": [r.json()["id"]]}
    assert names() == ["in-data.csv", "in-extra.csv"]
    client.delete(P + f"/actions/{r.json()['id']}")
    assert sorted(client.post(P + "/inputs:delete", json={"which": "all"}).json()["deleted"]) == ["in-data.csv", "in-extra.csv"]
    assert names() == []
    problem(client.post(P + "/inputs:delete", json={"which": "some"}), 422, "request_invalid")


# ---------- targets, actions, script, validation ----------


def setup_paper(client, pkg):
    add_fulltexts(client, pkg)
    client.post(f"/v1/packages/{pkg}/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"})
    client.post(f"/v1/packages/{pkg}/inputs", json={"path": str(FIXTURES / "data.csv")})


def test_targets(client, pkg):
    setup_paper(client, pkg)
    T = f"/v1/packages/{pkg}/targets"
    ref = {"extraction": "ex-paper-tei", "id": "sec3.p1.s2"}
    # the body is validated against the target schema before anything else: request_invalid
    e = problem(client.post(T, json={"type": "number", "description": "mean RT", "expected": 512.4}), 422, "request_invalid")
    assert any("unreferenced" in x["msg"] for x in e["errors"])
    e = problem(client.post(T, json={"type": "number", "description": "x", "expected": 1, "unreferenced": True}), 422, "request_invalid")
    assert any("note" in x["msg"] for x in e["errors"])
    problem(client.post(T, json={"type": "number", "description": "x", "expected": "a lot", "refs": [ref]}), 422, "request_invalid")
    e = problem(client.post(T, json={"type": "number", "description": "x", "expected": 1, "refs": [{"extraction": "ex-paper-tei", "id": "sec9.p1.s1"}]}), 422, "invalid_reference")
    r = client.post(T, json={"type": "number", "description": "mean RT", "expected": 512.4, "decimals": 1, "unit": "ms", "refs": [ref]})
    assert r.status_code == 201 and r.json()["id"] == "T001" and r.headers["location"].endswith("/targets/T001")
    r = client.post(T, json={"type": "categorical", "description": "from the authors", "expected": "yes", "unreferenced": True, "note": "email from the authors"})
    assert r.json()["id"] == "T002"

    run = client.post(T + "/runs", json={"extraction": "ex-paper-tei", "scope": {"sections": ["sec3"]}})
    assert run.status_code == 201, run.text
    run = run.json()
    assert run["id"] == "run1" and [e["base"]["id"] for e in run["entries"]] == ["T003", "T004", "T005"]
    assert len(run["rejected"]) == 1 and "sec9.p1.s1" in run["rejected"][0]["errors"][0]
    assert run["entries"][0]["base"]["expected"] == 2.31 and run["entries"][0]["base"]["decimals"] == 2
    assert run["entries"][1]["base"].get("comparator") is None
    call = run["call"]
    assert call["profile"] == "ok" and call["model"] == "fake-1" and call["effort"] == "low" and "[sec3.p1.s1]" in call["prompt"]
    assert "[sec2.p1.s1]" not in call["prompt"]  # out of scope
    problem(client.post(T + "/runs", json={"extraction": "ex-paper-tei", "scope": {"items": ["sec7.p1.s1"]}}), 422, "unknown_ids")
    problem(client.post(T + "/runs", json={"extraction": "ex-paper-tei", "profile": "badschema"}), 422, "llm_output_invalid")

    # non-destructive edits
    r = client.patch(T + "/T003", json={"description": "t(38)", "unit": "t"})
    assert r.json()["item"]["description"] == "t(38)" and r.json()["origin"] == {"source": "llm", "run": "run1", "edited": True, "disabled": False, "disabled_reason": None}
    raw = client.get(T, params={"view": "raw"}).json()
    entry = raw["llm_runs"][0]["entries"][0]
    assert entry["base"]["description"] == "t statistic" and entry["edit"] == {"description": "t(38)", "unit": "t"}
    problem(client.patch(T + "/T003", json={"expected": "x"}), 422, "schema_invalid")
    client.patch(T + "/T004", json={"disabled": True})
    ids = [v["item"]["id"] for v in client.get(T).json()]
    assert ids == ["T001", "T002", "T003", "T005"]
    assert len(client.get(T, params={"include_disabled": True}).json()) == 5
    r = client.delete(T + "/T003/edit")
    assert r.status_code == 200 and r.json()["description"] == "t statistic"
    problem(client.delete(T + "/T003"), 409, "llm_entry")
    problem(client.patch(T + "/T001", json={"disabled": True}), 409, "manual_item")
    problem(client.delete(T + "/T001/edit"), 409, "manual_item")
    assert client.patch(T + "/T001", json={"note": "checked"}).json()["item"]["note"] == "checked"

    client.patch(T + "/runs/run1", json={"disabled": True})
    assert [v["item"]["id"] for v in client.get(T).json()] == ["T001", "T002"]
    client.patch(T + "/runs/run1", json={"disabled": False})
    assert client.delete(T + "/T002").status_code == 204
    problem(client.get(T + "/T002"), 404, "not_found")
    # ids are never reused
    assert client.post(T, json={"type": "figure", "description": "fig", "refs": [{"extraction": "ex-paper-tei", "id": "fig1"}]}).json()["id"] == "T006"


def test_delete_run(client, pkg, tmp_path):
    setup_paper(client, pkg)
    T = f"/v1/packages/{pkg}/targets"
    A = f"/v1/packages/{pkg}/actions"
    ref = {"extraction": "ex-paper-tei", "id": "sec3.p1.s2"}
    assert client.post(T, json={"type": "number", "description": "mean RT", "expected": 512.4, "decimals": 1, "unit": "ms", "refs": [ref]}).status_code == 201
    assert client.post(T, json={"type": "categorical", "description": "from the authors", "expected": "yes", "unreferenced": True, "note": "email from the authors"}).status_code == 201
    run = client.post(T + "/runs", json={"extraction": "ex-paper-tei", "scope": {"sections": ["sec3"]}}).json()
    assert run["id"] == "run1" and [e["base"]["id"] for e in run["entries"]] == ["T003", "T004", "T005"]
    # an action that produces T003 blocks deleting the run
    a = client.post(A, json={"kind": "analysis", "summary": "compute T003", "produces": ["T003"], "refs": [ref]})
    assert a.status_code == 201
    problem(client.delete(T + "/runs/run1"), 409, "in_use")
    # once nothing references the run's items, it is deleted
    assert client.delete(A + "/" + a.json()["id"]).status_code == 204
    # a cropped figure of one of the run's targets goes with it
    from PIL import Image

    from reprocrowd import figures
    from reprocrowd.package import Package
    p = Package(pkg, tmp_path / "pkg")
    figures._store(p, "T003", figures._save(p, "T003", Image.new("RGB", (4, 4))), "crop")
    assert client.delete(T + "/runs/run1").status_code == 204
    raw = client.get(T, params={"view": "raw"}).json()
    assert raw["llm_runs"] == [] and (raw["last_item"], raw["last_run"]) == (5, 1)
    assert p.load().get("figure-t003") is None and not p.path("targets/figures/T003.png").exists()
    problem(client.delete(T + "/runs/run1"), 404, "not_found")
    # the ids and the number of the deleted run are not issued again (stopgap until issue #65)
    assert client.post(T, json={"type": "categorical", "description": "x", "expected": "y", "unreferenced": True, "note": "n"}).json()["id"] == "T006"
    run = client.post(T + "/runs", json={"extraction": "ex-paper-tei", "scope": {"sections": ["sec3"]}}).json()
    assert run["id"] == "run2" and [e["base"]["id"] for e in run["entries"]] == ["T007", "T008", "T009"]
    assert client.post(A, json={"kind": "analysis", "summary": "x", "refs": [ref]}).json()["id"] == "A02"


def test_delete_action_run(client, pkg):
    setup_paper(client, pkg)
    P = f"/v1/packages/{pkg}"
    ref = [{"extraction": "ex-paper-tei", "id": "sec2.p1.s1"}]
    client.post(P + "/targets", json={"type": "number", "description": "t", "expected": 2.31, "refs": [{"extraction": "ex-paper-tei", "id": "sec3.p1.s1"}]})
    run = client.post(P + "/actions/runs", json={"extraction": "ex-paper-tei"}).json()
    assert [e["base"]["id"] for e in run["entries"]] == ["A01", "A02"] and run["entries"][1]["base"]["depends_on"] == ["A01"]
    # A02 depends on A01, but both are in the run: no conflict. A step outside the run that depends on one does block.
    a = client.post(P + "/actions", json={"kind": "analysis", "summary": "robustness", "refs": ref, "depends_on": ["A02"]}).json()["id"]
    assert problem(client.delete(P + "/actions/runs/run1"), 409, "in_use")["used_by"] == [a]
    assert client.delete(P + f"/actions/{a}").status_code == 204
    assert client.delete(P + "/actions/runs/run1").status_code == 204
    assert client.post(P + "/actions", json={"kind": "analysis", "summary": "x", "refs": ref}).json()["id"] == "A04"


def test_actions_script_validation(client, pkg):
    setup_paper(client, pkg)
    P = f"/v1/packages/{pkg}"
    ref = [{"extraction": "ex-paper-tei", "id": "sec2.p1.s1"}]
    client.post(P + "/targets", json={"type": "number", "description": "t", "expected": 2.31, "refs": [{"extraction": "ex-paper-tei", "id": "sec3.p1.s1"}]})
    problem(client.put(P + "/script", json={"template": "r"}), 422, "nothing_to_script")

    run = client.post(P + "/actions/runs", json={"extraction": "ex-paper-tei"}).json()
    assert [e["base"]["id"] for e in run["entries"]] == ["A01", "A02"]
    assert run["entries"][0]["base"]["inputs"] == ["in-data.csv"]
    assert run["entries"][1]["base"]["depends_on"] == ["A01"] and run["entries"][1]["base"]["produces"] == ["T001"]
    assert "A9" in run["rejected"][0]["errors"][0]

    problem(client.post(P + "/actions", json={"kind": "analysis", "summary": "x", "refs": ref, "inputs": ["in-nope"]}), 422, "invalid_reference")
    problem(client.post(P + "/actions", json={"kind": "analysis", "summary": "x", "refs": ref, "produces": ["T999"]}), 422, "invalid_reference")
    r = client.post(P + "/actions", json={"kind": "analysis", "summary": "Robustness check", "refs": ref, "depends_on": ["A02"]})
    assert r.json()["id"] == "A03"
    e = problem(client.patch(P + "/actions/A01", json={"depends_on": ["A03"]}), 422, "invalid_reference")
    assert "cycle" in e["errors"][0]
    problem(client.delete(P + "/targets/T001"), 409, "in_use")
    problem(client.delete(P + "/inputs/in-data.csv"), 409, "in_use")

    # an action the paper doesn't describe: its note goes into the plan and the step header
    note = "Reverse-code items 3 and 7 first, as the authors' R script does."
    assert client.patch(P + "/actions/A03", json={"refs": [], "unreferenced": True, "note": note}).status_code == 200

    # script
    templates = {t["id"] for t in client.get("/v1/templates").json()}
    assert templates == {"r", "python", "targets", "snakemake"}
    r = client.put(P + "/script", json={"template": "r"})
    assert r.status_code == 201, r.text
    root = Path(client.get(P).json()["path"])
    script = (root / "analysis.R").read_text()
    assert "# ==== L01 [load]: Load inputs/data.csv ====" in script and "# ==== A02 [analysis]: Run the t-test ====" in script
    assert "TODO(LLM): implement OUT" in script
    a02 = script[script.index("# ==== A02"):script.index("# ==== A03")]
    doc = client.get(P + "/extractions/ex-paper-tei").json()
    text = next(x["text"] for sec in doc["sections"] for par in sec["paragraphs"] for x in par["sentences"] if x["id"] == "sec2.p1.s1")
    assert "# Source text:\n" in a02 and f"[sec2.p1.s1] {text}" in a02.replace("\n#   ", " ")
    a03 = script[script.index("# ==== A03"):script.index("# ==== OUT")]
    assert "Source text" not in a03 and f"# Note:\n#   {note}\n" in a03
    plan = json.loads((root / "analysis_plan.json").read_text())
    assert plan["steps"][3]["note"] == note and "note" not in plan["steps"][2]
    assert [s["id"] for s in plan["steps"]] == ["L01", "A01", "A02", "A03", "OUT"]
    assert plan["steps"][1]["depends_on"] == ["L01"] and plan["steps"][-1]["depends_on"] == ["A03"]
    assert client.put(P + "/script", json={"template": "snakemake"}).status_code == 200
    assert not (root / "analysis.R").exists()
    snake = (root / "Snakefile").read_text()
    assert 'rule a02:\n    input: "outputs/.steps/A01.done"' in snake
    for t in ("targets", "python"):
        assert client.put(P + "/script", json={"template": t}).status_code == 200
    (root / "analysis.py").write_text("print('implemented')\n")
    e = problem(client.put(P + "/script", json={"template": "python"}), 409, "script_modified")
    assert e["files"] == ["analysis.py"]
    assert client.put(P + "/script", json={"template": "python", "on_modified": "overwrite"}).status_code == 200

    report = client.get(P + "/validation").json()
    assert report["valid"], report
    # tampering is caught by the frictionless integrity check
    (root / "targets.json").write_text((root / "targets.json").read_text().replace("2.31", "9.99"))
    (root / "stray.txt").write_text("x")
    report = client.get(P + "/validation").json()
    assert not report["valid"]
    assert {(i["stage"], i["resource"]) for i in report["errors"]} >= {("frictionless", "targets")}
    assert any("untracked file stray.txt" in w["message"] for w in report["warnings"]) or report["errors"]


def test_etag_and_auth(client, pkg, tmp_path, monkeypatch):
    r = client.get(f"/v1/packages/{pkg}")
    tag = r.headers["etag"]
    assert r.headers["x-request-id"]
    body = {"type": "number", "description": "x", "expected": 1, "unreferenced": True, "note": "n"}
    r = client.post(f"/v1/packages/{pkg}/targets", json=body, headers={"If-Match": tag})
    assert r.status_code == 201 and r.headers["etag"] != tag
    problem(client.post(f"/v1/packages/{pkg}/targets", json=body, headers={"If-Match": tag}), 412, "precondition_failed")

    from reprocrowd.config import settings

    settings().token = "s3cret"
    try:
        problem(client.get("/v1/packages"), 401, "unauthorized")
        assert client.get("/v1/packages", headers={"Authorization": "Bearer s3cret"}).status_code == 200
        assert client.get("/v1/health").status_code == 200
    finally:
        settings().token = ""


def test_problem_catalog_complete(client):
    """Every code raised in the code base is documented in the catalog."""
    import re

    from reprocrowd.api.problems import CATALOG

    src = Path(__file__).parent.parent / "src" / "reprocrowd"
    codes = set()
    for p in src.rglob("*.py"):
        text = p.read_text(encoding="utf-8")
        codes |= set(re.findall(r'ApiError\(\d+, "([a-z_]+)"', text))
        codes |= set(re.findall(r'(?:conflict|invalid)\("([a-z_]+)"', text))
    assert codes - set(CATALOG) == set()
    assert client.get("/v1/problems/llm_output_invalid").json()["status"] == 422


def test_openapi_docs(client):
    assert client.get("/docs").status_code == 200 and client.get("/redoc").status_code == 200
    spec = client.get("/openapi.json").json()
    assert spec["components"]["securitySchemes"]["HTTPBearer"]["scheme"] == "bearer"
    assert "application/problem+json" in spec["paths"]["/v1/packages/{pkg}/fulltexts"]["post"]["responses"]["422"]["content"]


def test_outdated_schema_copies_are_refreshed(client, pkg):
    """Packages made by an older version may have stale schema copies; writing a resource updates its schema."""
    root = Path(client.get(f"/v1/packages/{pkg}").json()["path"])
    (root / "schemas" / "targets.schema.json").write_text('{"type": "object", "required": ["old"]}')
    client.post(f"/v1/packages/{pkg}/targets", json={"type": "number", "description": "x", "expected": 1, "unreferenced": True, "note": "n"})
    assert client.get(f"/v1/packages/{pkg}/validation").json()["valid"]


def test_structured_output(client, pkg):
    """Profiles with json_schema_argv get the task's output schema; the envelope's structured_output is used."""
    setup_paper(client, pkg)
    P = f"/v1/packages/{pkg}"
    run = client.post(P + "/targets/runs", json={"extraction": "ex-paper-tei", "profile": "structured"})
    assert run.status_code == 201, run.text
    call = run.json()["call"]
    assert call["output_format"] == "claude-json" and call["output_schema"] == "target-llm-output"
    passed = json.loads(call["argv"][-1])
    assert call["argv"][-2] == "--json-schema" and passed["title"].startswith("TargetLlmOutput")
    assert "$schema" not in passed and "$id" not in passed  # Claude Code's validator rejects the 2020-12 meta-schema URI
    assert len(run.json()["entries"]) == 3
    r = client.post(P + "/extractions", json={"method": "reconcile", "sources": ["ft-paper-tei"], "profile": "structured"})
    assert r.status_code == 201, r.text
    e = problem(client.post(P + "/targets/runs", json={"extraction": "ex-paper-tei", "profile": "structured-error"}), 502, "llm_call_failed")
    assert e["subtype"] == "error_max_turns" and "ran out of turns" in e["result"]


# ---------- JATS availability (before a package exists) ----------

JATS_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC4359000/fullTextXML"
PLOS_URL = "https://journals.plos.org/plosone/article/file?id=10.1371%2Fjournal.pbio.1002106&type=manuscript"


@respx.mock
def test_jats_available(client):
    mock_openalex()
    respx.get(JATS_URL).mock(return_value=httpx.Response(200, content=(FIXTURES / "paper.jats.xml").read_bytes()))
    r = client.get("/v1/jats", params={"doi": "https://doi.org/10.1371/journal.pbio.1002106"})
    assert r.status_code == 200, r.text
    assert r.json() | {"title": None} == {"doi": "10.1371/journal.pbio.1002106", "available": True, "source": "Europe PMC", "pmcid": "PMC4359000",
                                          "url": JATS_URL, "title": None, "reason": None}


@respx.mock
def test_jats_unavailable(client):
    xml = respx.get(JATS_URL).mock(return_value=httpx.Response(404))  # before mock_openalex's route for the same URL
    respx.get(PLOS_URL).mock(return_value=httpx.Response(404))
    mock_openalex()
    j = client.get("/v1/jats", params={"doi": "10.1371/journal.pbio.1002106"}).json()
    assert not j["available"] and "open-access subset" in j["reason"] and "PLOS has no JATS XML" in j["reason"]
    assert j["pmcid"] == "PMC4359000" and j["url"] == JATS_URL and j["source"] is None
    xml.mock(return_value=httpx.Response(200, text="<html>error</html>"))
    assert "isn't JATS" in client.get("/v1/jats", params={"doi": "10.1371/journal.pbio.1002106"}).json()["reason"]
    xml.mock(side_effect=httpx.ConnectError("down"))
    problem(client.get("/v1/jats", params={"doi": "10.1371/journal.pbio.1002106"}), 502, "jats_check_failed")
    problem(client.get("/v1/jats", params={"doi": "10.1234/missing"}), 404, "openalex_not_found")
    problem(client.get("/v1/jats", params={"doi": "W123"}), 400, "invalid_identifier")


@respx.mock
def test_jats_from_plos(client):
    """A PLOS article Europe PMC has no JATS XML for (issue 75): PLOS's own is used."""
    epmc = respx.get(JATS_URL).mock(return_value=httpx.Response(404))
    plos = respx.get(PLOS_URL).mock(return_value=httpx.Response(200, content=(FIXTURES / "paper.jats.xml").read_bytes()))
    mock_openalex()
    j = client.get("/v1/jats", params={"doi": "10.1371/journal.pbio.1002106"}).json()
    assert j | {"title": None} == {"doi": "10.1371/journal.pbio.1002106", "available": True, "source": "PLOS", "pmcid": None, "url": PLOS_URL,
                                   "title": None, "reason": None}
    # Europe PMC can't be reached: PLOS is still asked
    epmc.mock(side_effect=httpx.ConnectError("down"))
    before = epmc.call_count, plos.call_count
    assert client.get("/v1/jats", params={"doi": "10.1371/journal.pbio.1002106"}).json()["source"] == "PLOS"
    assert (epmc.call_count, plos.call_count) == (before[0] + 1, before[1] + 1)  # Europe PMC was tried, then PLOS
    # Europe PMC times out: PLOS is still asked
    epmc.mock(side_effect=httpx.ReadTimeout("slow"))
    assert client.get("/v1/jats", params={"doi": "10.1371/journal.pbio.1002106"}).json()["source"] == "PLOS"
    # neither has it, and one couldn't be asked: not known, so not a refusal
    plos.mock(return_value=httpx.Response(404))
    e = problem(client.get("/v1/jats", params={"doi": "10.1371/journal.pbio.1002106"}), 502, "jats_check_failed")
    assert "could not reach Europe PMC" in e["detail"] and "PLOS has no JATS XML" in e["detail"]
    plos.mock(return_value=httpx.Response(200, content=(FIXTURES / "paper.jats.xml").read_bytes()))
    # and without a PMCID at all
    work = WORK | {"ids": {"openalex": "https://openalex.org/W3", "doi": "https://doi.org/10.1371/journal.pcsy.0000125"}}
    respx.get(url__regex=r"https://api\.openalex\.org/works/doi:10\.1371/journal\.pcsy\.0000125.*").mock(return_value=httpx.Response(200, json=work))
    respx.get(url__regex=r"https://www\.ebi\.ac\.uk/europepmc/webservices/rest/search.*").mock(return_value=httpx.Response(200, json={"resultList": {"result": []}}))
    pcsy = respx.get("https://journals.plos.org/plosone/article/file", params={"id": "10.1371/journal.pcsy.0000125", "type": "manuscript"}).mock(
        return_value=httpx.Response(200, content=(FIXTURES / "paper.jats.xml").read_bytes()))
    j = client.get("/v1/jats", params={"doi": "10.1371/journal.pcsy.0000125"}).json()
    assert j["available"] and j["source"] == "PLOS" and j["pmcid"] is None and pcsy.called


@respx.mock
def test_jats_check_keeps_to_its_budget(client, monkeypatch):
    """Every step hangs as long as it may: Europe PMC is given up in time, PLOS gets what is left, and the whole check
    ends within CHECK_BUDGET, below the app's 60-s limit (src/main/api.ts)."""
    from reprocrowd import openalex
    clock = [0.0]
    monkeypatch.setattr(openalex, "_now", lambda: clock[0])
    timeouts: list[float] = []
    real = openalex._client

    def hanging_client(timeout: float = 60):
        timeouts.append(timeout)
        clock[0] += timeout  # the step used all of its time
        return real(timeout)
    monkeypatch.setattr(openalex, "_client", hanging_client)
    respx.get(JATS_URL).mock(return_value=httpx.Response(404))
    respx.get(PLOS_URL).mock(return_value=httpx.Response(200, content=(FIXTURES / "paper.jats.xml").read_bytes()))
    mock_openalex()
    assert client.get("/v1/jats", params={"doi": "10.1371/journal.pbio.1002106"}).json()["source"] == "PLOS"
    T, budget = openalex.CHECK_TIMEOUT, openalex.CHECK_BUDGET
    assert timeouts == [T, T, budget - 2 * T], "OpenAlex and Europe PMC at most CHECK_TIMEOUT each; PLOS the rest"
    assert clock[0] <= budget < 60


@respx.mock
def test_jats_check_gives_up_on_a_trickle(monkeypatch):
    """httpx's timeout is per wait: a server sending a byte at a time is stopped by the check's own deadline."""
    from reprocrowd import openalex
    from reprocrowd.errors import ApiError
    clock = [0.0]

    def tick():
        clock[0] += 1
        return clock[0]
    monkeypatch.setattr(openalex, "_now", tick)
    respx.get(JATS_URL).mock(return_value=httpx.Response(200, content=iter([b"x"] * 1000)))
    c = openalex.Candidate("c-1", "Europe PMC JATS (PMC4359000)", JATS_URL, "jats", "europepmc.jats.xml")
    with pytest.raises(ApiError) as e:
        openalex._jats_head(c, timeout=5)
    assert e.value.code == "jats_check_failed" and "within 5 s" in e.value.message


@respx.mock
def test_small_requests_give_up_on_a_trickle(monkeypatch):
    """The OpenAlex lookup and the PMCID search keep to their time too, however slowly the answer arrives."""
    from reprocrowd import openalex
    clock = [0.0]

    def tick():
        clock[0] += 1
        return clock[0]
    monkeypatch.setattr(openalex, "_now", tick)
    respx.get(url__regex=r"https://www\.ebi\.ac\.uk/europepmc/webservices/rest/search.*").mock(
        return_value=httpx.Response(200, content=iter([b" "] * 1000 + [b'{"resultList": {"result": [{"pmcid": "PMC1"}]}}'])))
    assert openalex._europepmc_pmcid("10.1371/journal.pbio.1002106", timeout=5) is None  # gave up: no PMCID, PLOS next
    clock[0] = 0.0
    assert openalex._europepmc_pmcid("10.1371/journal.pbio.1002106", timeout=5000) == "PMC1"  # given the time, it is read


@respx.mock
def test_download_keeps_the_query_string(tmp_path):
    """A candidate URL with a query string (PLOS's JATS and PDF URLs) is fetched as it is."""
    from reprocrowd import openalex
    route = respx.get("https://journals.plos.org/plosone/article/file", params={"id": "10.1371/journal.pone.1", "type": "manuscript"}).mock(
        return_value=httpx.Response(200, content=b"<article/>"))
    c = openalex.Candidate("c-1", "PLOS JATS", "https://journals.plos.org/plosone/article/file?id=10.1371/journal.pone.1&type=manuscript",
                           "jats", "plos.jats.xml")
    openalex.download(c, tmp_path / "x.xml", 2**20)
    assert route.called and (tmp_path / "x.xml").read_bytes() == b"<article/>"


@respx.mock
def test_jats_no_pmcid(client):
    work = WORK | {"ids": {"openalex": "https://openalex.org/W2", "doi": "https://doi.org/10.1234/nopmc"}}
    respx.get(url__regex=r"https://api\.openalex\.org/works/doi:10\.1234/nopmc.*").mock(return_value=httpx.Response(200, json=work))
    respx.get(url__regex=r"https://www\.ebi\.ac\.uk/europepmc/webservices/rest/search.*").mock(return_value=httpx.Response(200, json={"resultList": {"result": []}}))
    r = client.get("/v1/jats", params={"doi": "10.1234/nopmc"})
    j = r.json()
    assert r.status_code == 200, r.text
    assert not j["available"] and j["pmcid"] is None and "no PMCID" in j["reason"]


@respx.mock
def test_acquire_preview_and_selection(client, pkg, monkeypatch):
    """`…/acquire:preview` lists the files with sizes without downloading; `selected` limits `…/acquire`."""
    from reprocrowd import acquire
    monkeypatch.setattr(acquire, "manuscript_text", lambda pkg, fulltext=None: "Data at https://doi.org/10.5281/zenodo.1")
    respx.get("https://zenodo.org/api/records/1").mock(return_value=httpx.Response(200, json={"files": [
        {"key": "data.csv", "size": 8, "links": {"self": "https://zenodo.org/api/files/1/data.csv"}},
        {"key": "big.zip", "size": 10**9, "links": {"self": "https://zenodo.org/api/files/1/big.zip"}}]}))
    data = respx.get("https://zenodo.org/api/files/1/data.csv").mock(return_value=httpx.Response(200, content=b"a,b\n1,2\n"))
    big = respx.get("https://zenodo.org/api/files/1/big.zip").mock(return_value=httpx.Response(200, content=b"x"))
    r = client.post(f"/v1/packages/{pkg}/acquire:preview", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total_bytes"] == 10**9 + 8 and body["limit_bytes"] > 0
    assert [f["key"] for f in body["files"]] == ["zenodo:1:data.csv", "zenodo:1:big.zip"]
    assert not data.called and not big.called
    r = client.post(f"/v1/packages/{pkg}/acquire", json={"selected": ["zenodo:1:data.csv"]})
    assert r.status_code == 200, r.text
    assert [x["name"] for x in r.json()["resources"]] == ["in-data.csv"]
    assert data.called and not big.called


def test_typed_operator_on_llm_target(client, pkg):
    """An LLM entry has no manual item: its type comes from the run (base plus edit), so a typed bound still applies."""
    setup_paper(client, pkg)
    T = f"/v1/packages/{pkg}/targets"
    run = client.post(T + "/runs", json={"extraction": "ex-paper-tei", "scope": {"sections": ["sec3"]}}).json()
    p_value = next(e["base"] for e in run["entries"] if e["base"]["description"] == "p value")
    # A stored bound, as when the LLM read "p < .001" ...
    r = client.patch(f"{T}/{p_value['id']}", json={"expected": "< .001", "comparator": "<"})
    assert r.status_code == 200 and r.json()["item"]["comparator"] == "<", r.text
    # ... then corrected by typing another operator with the value: it replaces the stored one.
    r = client.patch(f"{T}/{p_value['id']}", json={"expected": "> .05"})
    assert r.status_code == 200, r.text
    assert (r.json()["item"]["comparator"], r.json()["item"]["printed"]) == (">", ".05")


def test_script_headers_keep_package_text_in_comments():
    """Issue #91: titles, summaries, notes, source text and paths are package data; whatever line breaks they hold
    (\\r ends a line in Python and R too), every line of the header stays a comment."""
    from types import SimpleNamespace

    from reprocrowd.scripts import _env

    evil = 'x\rimport os; os.system("touch pwned")\n\u2028print(1)\x0bq\x85r\x0cs\x1ct\x1du\x1ev\u2029w\r\nz\x00'
    step = SimpleNamespace(id="A01", kind="analysis", summary=evil, refs=[SimpleNamespace(id="s1")], note=evil,
                           inputs=[f"inputs/{evil}.csv"], depends_on=["L01"], produces=["T001"])
    paper = SimpleNamespace(title=evil, identifiers={"doi": evil})
    env = _env()
    env.globals["passage_text"] = lambda r: evil
    tpl = SimpleNamespace(label="Python")
    for indent in ("", "  "):
        out = env.from_string('{% import "_macros.j2" as m %}{{ m.header(paper, tpl, "TODO") }}\n{{ m.step_header(s, ind) }}').render(
            paper=paper, tpl=tpl, s=step, ind=indent)
        lines = out.splitlines()  # splits on every kind of line break, like the stricter readers
        assert len(lines) > 10 and all(line.lstrip().startswith("#") for line in lines if line.strip()), out
