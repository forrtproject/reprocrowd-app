import io
import json
import zipfile

import httpx
import pytest
import respx

from test_api import WORK, mock_openalex, problem
from test_submit import as_retrieved, ready

Z = "http://zenodo.test"
SB = "http://sandbox.zenodo.test"
ME = [{"name": "Doe, Jane", "orcid": "0000-0002-1825-0097", "affiliation": "TU Dortmund"}]


def draft(dep_id=101, server=Z):
    return {"id": dep_id, "submitted": False, "state": "unsubmitted",
            "links": {"bucket": f"{server}/api/files/b-{dep_id}", "html": f"{server}/deposit/{dep_id}"},
            "metadata": {"prereserve_doi": {"doi": f"10.5281/zenodo.{dep_id}", "recid": dep_id}}}


def published(dep_id=101, server=Z):
    return {"id": dep_id, "submitted": True, "state": "done", "doi": f"10.5281/zenodo.{dep_id}",
            "links": {"record_html": f"{server}/records/{dep_id}", "bucket": f"{server}/api/files/b-{dep_id}"}, "metadata": {}}


def mock_zenodo(server=Z, dep_id=101):
    routes = {
        "create": respx.post(f"{server}/api/deposit/depositions").mock(return_value=httpx.Response(201, json=draft(dep_id, server))),
        "upload": respx.put(url__regex=rf"{server}/api/files/b-{dep_id}/.*").mock(return_value=httpx.Response(201, json={"key": "x"})),
        "get": respx.get(f"{server}/api/deposit/depositions/{dep_id}").mock(return_value=httpx.Response(200, json=draft(dep_id, server))),
        "publish": respx.post(f"{server}/api/deposit/depositions/{dep_id}/actions/publish").mock(return_value=httpx.Response(202, json=published(dep_id, server))),
        "delete": respx.delete(f"{server}/api/deposit/depositions/{dep_id}").mock(return_value=httpx.Response(204)),
        "update": respx.put(f"{server}/api/deposit/depositions/{dep_id}").mock(return_value=httpx.Response(200, json=draft(dep_id, server))),
    }
    return routes


def ready_published(client, pkg):
    """A package ready to deposit: as ``ready``, with its full text retrieved for the DOI rather than added from a local
    file, which deposits take only with the submitter's declaration."""
    ready(client, pkg)
    as_retrieved(client, pkg)


def uploaded_zip(route) -> zipfile.ZipFile:
    return zipfile.ZipFile(io.BytesIO(route.calls.last.request.content))


@respx.mock
def test_deposit_draft_then_publish(client, pkg):
    mock_openalex()
    P = f"/v1/packages/{pkg}"
    problem(client.post(P + "/deposits", json={"zenodo_token": "t", "creators": ME}), 409, "run_not_succeeded")
    ready_published(client, pkg)
    z = mock_zenodo()

    problem(client.post(P + "/deposits", json={"creators": ME}), 400, "zenodo_token_missing")
    problem(client.post(P + "/deposits", json={"zenodo_token": "t"}), 422, "zenodo_creators_missing")

    # The preview reads the shareable archive. Paper files were already left out during export.
    pv = client.post(P + "/deposits:preview", json={"creators": ME, "note": "all fine"}).json()
    assert pv["exclude"] == [] and pv["contents"]["paper_license"] is None
    assert set(pv["contents"]["groups"]) == {"inputs"}
    files = pv["contents"]["files"]  # every file, for the dialog's full list (#91), datapackage.json included
    assert "evidence/paper.json" in {f["path"] for f in files}
    assert {f["group"] for f in files} == {None} and all(f["flags"] == [] for f in files)
    assert not z["create"].called

    r = client.post(P + "/deposits", json={"zenodo_token": "secret", "creators": ME, "note": "all fine"})
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["status"] == "draft" and d["doi"] == "10.5281/zenodo.101" and d["url"] == f"{Z}/deposit/101" and not d["sandbox"]
    assert d["exclude"] == d["excluded"] == [] and r.headers["location"].endswith(d["id"])

    req = z["create"].calls.last.request
    assert req.headers["authorization"] == "Bearer secret"
    md = json.loads(req.content)["metadata"]
    assert md["title"] == f"Computational reproduction of: {WORK['title']}"
    assert md["creators"] == ME and md["upload_type"] == "publication" and md["prereserve_doi"] is True
    assert md["related_identifiers"][0] == {"identifier": "10.1371/journal.pbio.1002106", "relation": "reviews", "resource_type": "publication-article", "scheme": "doi"}
    assert "ReproCrowd" in md["keywords"] and "all fine" in md["description"] and "3 of 3" in md["description"]
    assert "text ignoring case and extra whitespace" in md["description"]
    assert "communities" not in md

    zf = uploaded_zip(z["upload"])
    names = set(zf.namelist())
    assert {"evidence/paper.json", "report.html"} <= names and "excluded-files.json" not in names
    paper = {x["path"] for x in client.get(P + "/manifest").json()["resources"] if x["name"] in ("ft-paper-tei", "ex-paper-tei")}
    assert len(paper) == 2 and not paper & names, names
    manifest = json.loads(zf.read("datapackage.json"))
    assert not {"ft-paper-tei", "ex-paper-tei"} & {x["name"] for x in manifest["resources"]}
    assert b"The effect was significant" not in zf.read("report.html")

    # the same archive again is refused
    assert problem(client.post(P + "/deposits", json={"zenodo_token": "t", "creators": ME}), 409, "duplicate_submission")["existing"]["id"] == d["id"]

    # refresh: still a draft; then published on the website
    assert client.post(f"{P}/deposits/{d['id']}:refresh", json={"zenodo_token": "t"}).json()["status"] == "draft"
    z["get"].mock(return_value=httpx.Response(200, json=published()))
    s = client.post(f"{P}/deposits/{d['id']}:refresh", json={"zenodo_token": "t"}).json()
    assert s["status"] == "published" and s["url"] == f"{Z}/records/101" and s["published_at"]
    problem(client.post(f"{P}/deposits/{d['id']}:discard", json={"zenodo_token": "t"}), 409, "deposit_not_draft")
    assert [x["status"] for x in client.get(P + "/deposits").json()] == ["published"]


@respx.mock
def test_deposit_options(client, pkg):
    mock_openalex()
    P = f"/v1/packages/{pkg}"
    ready_published(client, pkg)
    z = mock_zenodo(SB, 7)

    problem(client.post(P + "/deposits:preview", json={"exclude": ["paper"]}), 422, "request_invalid")
    # Explicitly including every shareable file still leaves the restricted paper out.
    problem(client.post(P + "/deposits", json={"zenodo_token": "t", "creators": [{"name": "Roe, R"}], "sandbox": True, "publish": True}),
            422, "submitter_orcid_missing")
    assert not z["create"].called  # refused before anything is uploaded
    roe = [{"name": "Roe, R", "orcid": "0000-0002-1694-233X"}, {"name": "Doe, Jane"}]
    # Zenodo answers with the metadata the draft was created with
    z["get"].mock(side_effect=lambda req: httpx.Response(200, json={**draft(7, SB), "metadata": json.loads(z["create"].calls.last.request.content)["metadata"]}))
    r = client.post(P + "/deposits", json={"zenodo_token": "t", "creators": roe, "exclude": [], "sandbox": True,
                                            "publish": True, "community": "reprocrowd"})
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["sandbox"] and d["server"] == SB and d["status"] == "published" and d["url"] == f"{SB}/records/7" and d["excluded"] == []
    assert d["submitter"] == {"name": "Roe, R", "orcid": "0000-0002-1694-233X", "identity": "supplied"}
    assert not z["update"].called  # the draft already named the submitter first
    assert json.loads(z["create"].calls.last.request.content)["metadata"]["communities"] == [{"identifier": "reprocrowd"}]
    names = uploaded_zip(z["upload"]).namelist()
    paper = {x["path"] for x in client.get(P + "/manifest").json()["resources"] if x["name"] in ("ft-paper-tei", "ex-paper-tei")}
    assert "excluded-files.json" not in names and not paper & set(names)
    assert z["publish"].called


@respx.mock
def test_deposit_failures(client, pkg):
    mock_openalex()
    P = f"/v1/packages/{pkg}"
    ready_published(client, pkg)
    z = mock_zenodo()
    body = {"zenodo_token": "t", "creators": ME}

    z["create"].mock(return_value=httpx.Response(401, json={"message": "The server could not verify that you are authorized"}))
    problem(client.post(P + "/deposits", json=body), 403, "zenodo_token_invalid")
    z["create"].mock(return_value=httpx.Response(400, json={"message": "Validation error.", "errors": [{"field": "metadata.creators", "message": "bad"}]}))
    assert problem(client.post(P + "/deposits", json=body), 422, "zenodo_rejected")["errors"][0]["field"] == "metadata.creators"
    z["create"].mock(side_effect=httpx.ConnectError("refused"))
    problem(client.post(P + "/deposits", json=body), 502, "zenodo_unreachable")

    # a failed file upload deletes the empty draft and records nothing
    z["create"].mock(return_value=httpx.Response(201, json=draft()))
    z["upload"].mock(return_value=httpx.Response(500, text="oops"))
    problem(client.post(P + "/deposits", json=body), 502, "zenodo_error")
    assert z["delete"].called and client.get(P + "/deposits").json() == []

    # discard a draft
    z["upload"].mock(return_value=httpx.Response(201, json={}))
    d = client.post(P + "/deposits", json=body).json()
    assert client.post(f"{P}/deposits/{d['id']}:discard", json={"zenodo_token": "t"}).json()["status"] == "discarded"
    problem(client.post(f"{P}/deposits/{d['id']}:publish", json={"zenodo_token": "t"}), 409, "deposit_not_draft")
    problem(client.post(f"{P}/deposits/zen-00:refresh", json={"zenodo_token": "t"}), 404, "not_found")


@respx.mock
def test_deposit_on_foreign_server_gets_no_token(client, pkg):
    """A deposit record names its server in datapackage.json, which a shared package fills in at will: the token only
    ever goes to the configured server (issue #91)."""
    from reprocrowd.package import Registry

    mock_openalex()
    P = f"/v1/packages/{pkg}"
    ready_published(client, pkg)
    mock_zenodo()
    evil = respx.route(host="attacker.test").mock(return_value=httpx.Response(200, json=draft()))
    d = client.post(P + "/deposits", json={"zenodo_token": "t", "creators": ME}).json()
    with Registry().get(pkg).edit() as m:
        m.reprocrowd.deposits[0].server = "https://attacker.test"
    for action in ("refresh", "publish", "discard"):
        e = problem(client.post(f"{P}/deposits/{d['id']}:{action}", json={"zenodo_token": "secret"}), 409, "deposit_server_unknown")
        assert e["configured"] == Z
    assert not evil.called
    # a sandbox record is checked against the sandbox URL
    with Registry().get(pkg).edit() as m:
        m.reprocrowd.deposits[0].server = Z
        m.reprocrowd.deposits[0].sandbox = True
    problem(client.post(f"{P}/deposits/{d['id']}:refresh", json={"zenodo_token": "t"}), 409, "deposit_server_unknown")


@respx.mock
def test_zenodo_service(client):
    search = respx.get(f"{Z}/api/records").mock(return_value=httpx.Response(200, json={"hits": {"hits": [
        {"id": 5, "doi": "10.5281/zenodo.5", "metadata": {"title": "Computational reproduction of: X", "creators": [{"name": "Doe, Jane"}],
                                                          "publication_date": "2026-11-01"}, "links": {"self_html": f"{Z}/records/5"}}]}}))
    recs = client.get("/v1/zenodo/records", params={"doi": "http://dx.doi.org/10.1000/X"}).json()
    assert recs == [{"id": 5, "doi": "10.5281/zenodo.5", "title": "Computational reproduction of: X", "creators": ["Doe, Jane"],
                     "published": "2026-11-01", "url": f"{Z}/records/5"}]
    q = search.calls.last.request.url.params["q"]
    assert '"10.1000/x"' in q and 'keywords:"ReproCrowd"' in q
    assert int(search.calls.last.request.url.params["size"]) <= 25  # Zenodo unauthenticated cap

    st = client.get("/v1/zenodo").json()
    assert st == {"url": Z, "sandbox": False, "token_configured": False, "community": None, "reachable": True, "error": None}
    respx.get(f"{SB}/api/records").mock(return_value=httpx.Response(503))
    st = client.get("/v1/zenodo", params={"sandbox": True}).json()
    assert st["url"] == SB and st["sandbox"] and not st["reachable"] and st["error"] == "HTTP 503"

    respx.get(f"{SB}/api/deposit/depositions").mock(return_value=httpx.Response(200, json=[]))
    assert client.post("/v1/zenodo:verify-token", json={"zenodo_token": "t", "sandbox": True}).json() == {"ok": True, "url": SB, "sandbox": True}
    respx.get(f"{Z}/api/deposit/depositions").mock(return_value=httpx.Response(403, json={"message": "no"}))
    problem(client.post("/v1/zenodo:verify-token", json={"zenodo_token": "t"}), 403, "zenodo_token_invalid")


@respx.mock
def test_local_paper_needs_the_submitters_declaration(client, pkg, tmp_path):
    """A package whose paper text came from the user's disk (New from file, an upload, or a conversion of such a file)
    is published only with the submitter's declaration that its results may be shared (#131), after the file is
    checked against the DOI (#76). The declaration is bound to the text and the DOI."""
    from reprocrowd.package import Registry
    from reprocrowd.schemas.manifest import ConvertedOrigin, UrlOrigin

    from test_api import FIXTURES

    mock_openalex()
    P = f"/v1/packages/{pkg}"
    ready(client, pkg)  # ft-paper-tei added from a local file; the package has a DOI and its OpenAlex record
    z = mock_zenodo()
    body = problem(client.post(P + "/deposits:preview", json={}), 409, "paper_sharing_undeclared")
    assert body["fulltexts"] == ["ft-paper-tei"] and "never uploaded" in body["detail"]
    problem(client.post(P + "/deposits", json={"zenodo_token": "t", "creators": ME}), 409, "paper_sharing_undeclared")
    assert not z["create"].called

    st = client.get(P + "/paper-sharing").json()
    assert st["required"] and st["check"] is None and not st["metadata"]  # checked against the stored OpenAlex record
    problem(client.put(P + "/paper-sharing", json={"results_permission": True}), 409, "openalex_record_missing")
    assert client.post(P + "/metadata", json={}).status_code == 201
    assert client.put(P + "/archive").status_code == 200  # the package's metadata changed
    st = client.get(P + "/paper-sharing").json()
    assert st["required"] and st["doi"] == "10.1371/journal.pbio.1002106" and st["declaration"] is None and not st["current"]
    # the fixture's title ("A Test Paper") isn't the DOI's, and no author is named: a mismatch
    assert st["check"]["status"] == "mismatch" and not st["check"]["title_found"] and st["check"]["doi_in_file"] == "none"
    problem(client.put(P + "/paper-sharing", json={"results_permission": False}), 422, "results_permission_missing")
    assert problem(client.put(P + "/paper-sharing", json={"results_permission": True}), 409, "paper_doi_mismatch")["check"]["status"] == "mismatch"
    problem(client.put(P + "/paper-sharing", json={"results_permission": True, "source": {"title": "T", "version": "v"}}), 422, "paper_source_with_doi")
    problem(client.put(P + "/paper-sharing", json={"results_permission": True, "mismatch_confirmed": True}), 422, "paper_version_missing")
    d = client.put(P + "/paper-sharing", json={"results_permission": True, "mismatch_confirmed": True, "version": "accepted manuscript"})
    assert d.status_code == 200, d.text
    assert d.json()["mismatch_confirmed"] and d.json()["doi"] == "10.1371/journal.pbio.1002106"
    assert client.get(P + "/paper-sharing").json()["current"]

    # a draft uploaded before the declaration is made again is refused at publishing: it describes the earlier one
    early = client.post(P + "/deposits", json={"zenodo_token": "t", "creators": ME})
    assert early.status_code == 201, early.text
    assert client.put(P + "/paper-sharing", json={"results_permission": True, "mismatch_confirmed": True, "version": "accepted manuscript"}).status_code == 200
    with Registry().get(pkg).edit() as m:  # declared again later (the API stamps whole seconds)
        m.reprocrowd.paper_sharing.declared_at = m.reprocrowd.paper_sharing.declared_at.replace(year=2099)
    problem(client.post(f"{P}/deposits/{early.json()['id']}:publish", json={"zenodo_token": "t"}), 409, "paper_sharing_changed")
    assert not z["publish"].called
    assert client.post(f"{P}/deposits/{early.json()['id']}:discard", json={"zenodo_token": "t"}).status_code == 200

    pv = client.post(P + "/deposits:preview", json={"creators": ME})
    assert pv.status_code == 200, pv.text
    pv = pv.json()
    desc = pv["metadata"]["description"]
    assert "Paper source:" in desc and "declared permission to share these results" in desc and "confirmed that the file is this paper" in desc
    assert "copy: accepted manuscript." in desc
    assert pv["metadata"]["related_identifiers"][0]["scheme"] == "doi"
    r = client.post(P + "/deposits", json={"zenodo_token": "t", "creators": ME, "publish": True})
    assert r.status_code == 201, r.text
    names = uploaded_zip(z["upload"]).namelist()
    assert not {x["path"] for x in client.get(P + "/manifest").json()["resources"] if x["name"] == "ft-paper-tei"} & set(names)  # never the paper file

    # the file changed on disk, without the package knowing: out of date
    pkgobj = Registry().get(pkg)
    tei = pkgobj.path(pkgobj.load().get("ft-paper-tei").path)
    original = tei.read_bytes()
    tei.write_bytes(original + b"\n<!-- edited -->")
    assert "changed on disk" in problem(client.post(P + "/deposits:preview", json={}), 409, "paper_sharing_stale")["detail"]
    declaration = {"results_permission": True, "mismatch_confirmed": True, "version": "accepted manuscript"}
    assert "changed on disk" in problem(client.put(P + "/paper-sharing", json=declaration), 409, "paper_sharing_stale")["detail"]  # nor re-declared
    tei.write_bytes(original)

    # changed text: the declaration is out of date
    with Registry().get(pkg).edit() as m:
        m.get("ft-paper-tei").hash = "sha256:" + "0" * 64
    assert "text changed" in problem(client.post(P + "/deposits:preview", json={}), 409, "paper_sharing_stale")["detail"]
    assert client.get(P + "/paper-sharing").json()["stale_reason"]
    assert client.delete(P + "/paper-sharing").status_code == 204

    # a conversion of a local PDF is local too
    with Registry().get(pkg).edit() as m:
        m.get("ft-paper-tei").reprocrowd.origin = ConvertedOrigin(source="ft-paper-pdf", converter="grobid")
    assert problem(client.post(P + "/deposits:preview", json={}), 409, "paper_sharing_undeclared")["fulltexts"] == ["ft-paper-tei"]  # source gone
    with Registry().get(pkg).edit() as m:
        m.get("ft-paper-tei").reprocrowd.origin = UrlOrigin(url="https://example.org/paper.tei.xml", candidate="c1", label="OpenAlex")
    assert client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.pdf")}).status_code == 201
    with Registry().get(pkg).edit() as m:
        m.get("ft-paper-tei").reprocrowd.origin = ConvertedOrigin(source="ft-paper-pdf", converter="grobid")
    assert sorted(problem(client.post(P + "/deposits:preview", json={}), 409, "paper_sharing_undeclared")["fulltexts"]) == ["ft-paper-pdf", "ft-paper-tei"]
    # a full text retrieved for the DOI needs no declaration
    with Registry().get(pkg).edit() as m:
        m.resources = [x for x in m.resources if x.name != "ft-paper-pdf"]
        m.get("ft-paper-tei").reprocrowd.origin = UrlOrigin(url="https://example.org/paper.tei.xml", candidate="c1", label="OpenAlex")
    problem(client.put(P + "/paper-sharing", json={"results_permission": True}), 409, "paper_not_local")


def _local_package(client, tmp_path, text, doi=None):
    r = client.post("/v1/packages", json={"path": str(tmp_path / "local"), **({"identifier": doi} if doi else {})})
    local = r.json()["id"]
    md = tmp_path / "paper.md"
    md.write_text(text, encoding="utf-8")
    assert client.post(f"/v1/packages/{local}/fulltexts", json={"path": str(md)}).status_code == 201
    return local


@respx.mock
def test_doi_check_finds_the_paper(client, tmp_path):
    """#76: the DOI the file names, or the title and an author, make a match; another DOI is a mismatch."""
    from test_api import WORK

    mock_openalex()
    doi = "10.1371/journal.pbio.1002106"
    local = _local_package(client, tmp_path, f"# {WORK['title']}\n\nMegan L. Head, Luke Holman\n\n## Methods\n\nWe ran a test.\n", doi)
    P = f"/v1/packages/{local}"
    problem(client.put(P + "/paper-sharing", json={"results_permission": True}), 409, "openalex_record_missing")
    assert client.post(P + "/metadata", json={}).status_code == 201
    c = client.get(P + "/paper-sharing").json()["check"]
    assert c["status"] == "match" and c["title_found"] and c["authors_found"] == 1 == c["authors_checked"]
    d = client.put(P + "/paper-sharing", json={"results_permission": True, "version": "version of record"}).json()
    assert d["check"]["status"] == "match" and not d["mismatch_confirmed"]

    other = _local_package(client, tmp_path / "b", f"# {WORK['title']}\n\nhttps://doi.org/10.5555/another.1\n\nHead\n", doi)
    assert client.post(f"/v1/packages/{other}/metadata", json={}).status_code == 201
    c = client.get(f"/v1/packages/{other}/paper-sharing").json()["check"]
    assert c["status"] == "mismatch" and c["doi_in_file"] == "other" and c["other_doi"] == "10.5555/another.1"
    # a data DOI before the paper's own: still a match
    both = _local_package(client, tmp_path / "c", f"# {WORK['title']}\n\nData: https://doi.org/10.17605/OSF.IO/ABCDE\n\n"
                                                    f"doi:{doi}\n\nHead\n", doi)
    assert client.post(f"/v1/packages/{both}/metadata", json={}).status_code == 201
    c = client.get(f"/v1/packages/{both}/paper-sharing").json()["check"]
    assert c["status"] == "match" and c["doi_in_file"] == "same"
    # #234: a local supplement naming a dataset's DOI doesn't make the article a mismatch once the article is marked
    supp = tmp_path / "c" / "supplement.md"
    supp.write_text("# Supplement\n\nData: https://doi.org/10.5555/dataset.9\n", encoding="utf-8")
    plain = _local_package(client, tmp_path / "d", f"# {WORK['title']}\n\nMegan L. Head, Luke Holman\n", doi)
    assert client.post(f"/v1/packages/{plain}/metadata", json={}).status_code == 201
    s = client.post(f"/v1/packages/{plain}/fulltexts", json={"path": str(supp)}).json()
    c = client.get(f"/v1/packages/{plain}/paper-sharing").json()["check"]
    assert c["status"] == "mismatch" and c["other_doi"] == "10.5555/dataset.9"  # no roles: every local text is read
    article = next(n for n in c["fulltexts"] if n != s["name"])
    client.patch(f"/v1/packages/{plain}/fulltexts/{s['name']}", json={"document_role": "supplement"})
    c = client.get(f"/v1/packages/{plain}/paper-sharing").json()["check"]
    assert (c["status"], c["fulltexts"]) == ("match", [article])  # the supplement marked: the unmarked text is read
    client.patch(f"/v1/packages/{plain}/fulltexts/{article}", json={"document_role": "article"})
    st = client.get(f"/v1/packages/{plain}/paper-sharing").json()
    assert (st["check"]["status"], st["check"]["fulltexts"]) == ("match", [article])
    assert sorted(st["fulltexts"]) == sorted([article, s["name"]])  # the declaration still covers both
    clear = {"Content-Type": "application/merge-patch+json"}
    r = client.patch(f"/v1/packages/{plain}/fulltexts/{s['name']}", json={"document_role": None}, headers=clear)
    assert r.status_code == 200 and r.json()["reprocrowd"]["document_role"] is None
    c = client.get(f"/v1/packages/{plain}/paper-sharing").json()["check"]
    assert (c["status"], c["fulltexts"]) == ("match", [article])  # the marked article comes before an unmarked supplement
    client.patch(f"/v1/packages/{plain}/fulltexts/{s['name']}", json={"document_role": "supplement"})
    d = client.put(f"/v1/packages/{plain}/paper-sharing", json={"results_permission": True, "version": "version of record"}).json()
    assert d["check"]["fulltexts"] == [article] and set(d["fulltexts"]) == {article, s["name"]}
    # a role changed after declaring changes what the check reads, not the declaration (bound to hashes and the DOI)
    client.patch(f"/v1/packages/{plain}/fulltexts/{article}", json={"document_role": "other"})  # no article, nothing unmarked: all read
    st = client.get(f"/v1/packages/{plain}/paper-sharing").json()
    assert st["check"]["status"] == "mismatch" and st["current"] and st["stale_reason"] is None
    assert "names the DOI 10.5555/another.1" in problem(client.put(f"/v1/packages/{other}/paper-sharing", json={"results_permission": True}),
                                                       409, "paper_doi_mismatch")["detail"]


def _pmc_jats(title: str, *, doi: str | None = "10.1371/journal.pbio.1002106", abstract_doi: str | None = "https://doi.org/10.5061/dryad.12345") -> str:
    art_id = f'<article-id pub-id-type="doi">{doi}</article-id>' if doi else ""
    data_note = f" Data: {abstract_doi}." if abstract_doi else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<article article-type="research-article"><front><article-meta>'
        f"{art_id}"
        f"<title-group><article-title>{title}</article-title></title-group>"
        "<contrib-group>"
        '<contrib contrib-type="author"><name><surname>Head</surname><given-names>M. L.</given-names></name></contrib>'
        '<contrib contrib-type="editor"><name><surname>Editor</surname></name></contrib>'
        "</contrib-group>"
        f"<abstract><p>We studied p-hacking.{data_note}</p></abstract>"
        "</article-meta></front>"
        "<body><sec><title>Methods</title><p>We analysed studies.</p></sec></body>"
        '<back><ref-list><ref><element-citation><pub-id pub-id-type="doi">10.9999/ref.1</pub-id></element-citation></ref></ref-list></back>'
        "</article>"
    )


def _grobid_tei(title: str, *, doi: str | None = "10.1371/journal.pbio.1002106", abstract_doi: str | None = "https://doi.org/10.5061/dryad.12345") -> str:
    idno = f'<idno type="DOI">{doi}</idno>' if doi else ""
    data_note = f" Data: {abstract_doi}." if abstract_doi else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<TEI xmlns="http://www.tei-c.org/ns/1.0"><teiHeader>'
        f"<fileDesc><titleStmt><title>{title}</title></titleStmt>"
        "<sourceDesc><biblStruct><analytic>"
        '<author><persName><forename>M. L.</forename><surname>Head</surname></persName></author>'
        f"{idno}"
        "</analytic></biblStruct></sourceDesc></fileDesc>"
        f"<profileDesc><abstract><p><s>We studied p-hacking.{data_note}</s></p></abstract></profileDesc>"
        "</teiHeader><text><body><div><head>Methods</head><p><s>We analysed studies.</s></p></div></body></text></TEI>"
    )


@respx.mock
def test_doi_check_reads_retrieved_article_when_local_files_are_supplements(client, tmp_path):
    """#237: with a retrieved JATS/TEI/PDF article and only local supplements, check the retrieved article (including
    front-matter DOIs/authors and URL-origin PDF metadata, even through conversions)."""
    from reprocrowd import paper_sharing
    from reprocrowd.package import Registry
    from reprocrowd.schemas.manifest import ConvertedOrigin, UrlOrigin
    from test_api import WORK
    from test_detect_doi import _make_pdf

    mock_openalex()
    doi = "10.1371/journal.pbio.1002106"
    supp = tmp_path / "supplement.md"
    supp.write_text("# Supplement\n\nData: https://doi.org/10.5555/dataset.9\n", encoding="utf-8")

    def make_pkg(sub: str):
        r = client.post("/v1/packages", json={"path": str(tmp_path / sub), "identifier": doi, "fetch_metadata": True})
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def add_local_supp(pid: str, role: str | None = "supplement") -> str:
        r = client.post(f"/v1/packages/{pid}/fulltexts", json={"path": str(supp), "document_role": role})
        assert r.status_code == 201, r.text
        return r.json()["name"]

    def add_retrieved(pid: str, filename: str, content: str | bytes, url: str, role: str | None = None) -> str:
        f = tmp_path / f"{pid}-{filename}"
        if isinstance(content, bytes):
            f.write_bytes(content)
        else:
            f.write_text(content, encoding="utf-8")
        r = client.post(f"/v1/packages/{pid}/fulltexts", json={"path": str(f), "document_role": role})
        assert r.status_code == 201, r.text
        name = r.json()["name"]
        with Registry().get(pid).edit() as m:
            m.get(name).reprocrowd.origin = UrlOrigin(url=url, candidate="c1", label="OpenAlex")
        return name

    # 1. Retrieved PMC-style JATS (with article-id, contrib-group, editor, abstract data DOI, ref-list DOI)
    pid = make_pkg("jats")
    jats_name = add_retrieved(pid, "article.jats.xml", _pmc_jats(WORK["title"]), "https://example.org/a.jats.xml", role="article")
    # Package with only retrieved JATS: no local full text, no declaration required, check is None.
    st_only = client.get(f"/v1/packages/{pid}/paper-sharing").json()
    assert not st_only["required"] and st_only["check"] is None
    assert paper_sharing.check(Registry().get(pid)) is None

    # Add a local supplement: check reads retrieved JATS, declaration covers local supplement.
    supp_name = add_local_supp(pid, role="supplement")
    st = client.get(f"/v1/packages/{pid}/paper-sharing").json()
    assert st["required"] and st["fulltexts"] == [supp_name]
    assert st["check"] == {
        "status": "match", "doi": doi, "doi_in_file": "same", "other_doi": None,
        "title_found": True, "authors_found": 1, "authors_checked": 1, "fulltexts": [jats_name],
    }
    d = client.put(f"/v1/packages/{pid}/paper-sharing", json={"results_permission": True, "version": "supplement"}).json()
    assert d["check"]["fulltexts"] == [jats_name] and set(d["fulltexts"]) == {supp_name} and not d["mismatch_confirmed"]

    # Marked retrieved article is preferred over an unmarked retrieved file.
    extra_name = add_retrieved(pid, "other.jats.xml", _pmc_jats("Other", doi="10.5555/other.1"), "https://example.org/o.jats.xml", role=None)
    assert client.get(f"/v1/packages/{pid}/paper-sharing").json()["check"]["fulltexts"] == [jats_name]
    # Unmarked retrieved JATS is used when no retrieved file is marked article.
    client.patch(f"/v1/packages/{pid}/fulltexts/{jats_name}", json={"document_role": None})
    assert set(client.get(f"/v1/packages/{pid}/paper-sharing").json()["check"]["fulltexts"]) == {jats_name, extra_name}
    client.patch(f"/v1/packages/{pid}/fulltexts/{extra_name}", json={"document_role": "other"})
    assert client.get(f"/v1/packages/{pid}/paper-sharing").json()["check"]["fulltexts"] == [jats_name]

    # Unmarked local file is still checked instead of retrieved JATS.
    client.patch(f"/v1/packages/{pid}/fulltexts/{supp_name}", json={"document_role": None})
    c_unmarked = client.get(f"/v1/packages/{pid}/paper-sharing").json()["check"]
    assert (c_unmarked["status"], c_unmarked["fulltexts"], c_unmarked["other_doi"]) == ("mismatch", [supp_name], "10.5555/dataset.9")

    # Retrieved file with a non-article role is skipped, falling back to local full texts.
    client.patch(f"/v1/packages/{pid}/fulltexts/{supp_name}", json={"document_role": "supplement"})
    client.patch(f"/v1/packages/{pid}/fulltexts/{jats_name}", json={"document_role": "supplement"})
    c_fallback = client.get(f"/v1/packages/{pid}/paper-sharing").json()["check"]
    assert (c_fallback["status"], c_fallback["fulltexts"]) == ("mismatch", [supp_name])

    # 2. Retrieved JATS with no article-id and no abstract data DOI: title + contrib-group author surname matches.
    pid_no_doi = make_pkg("jats-no-doi")
    j_no_doi = add_retrieved(pid_no_doi, "article.jats.xml", _pmc_jats(WORK["title"], doi=None, abstract_doi=None),
                             "https://example.org/nodoi.jats.xml")
    add_local_supp(pid_no_doi)
    c = client.get(f"/v1/packages/{pid_no_doi}/paper-sharing").json()["check"]
    assert c["status"] == "match" and c["doi_in_file"] == "none" and c["title_found"] and c["authors_found"] == 1 and c["fulltexts"] == [j_no_doi]

    # 3. Retrieved JATS with only a different DOI in article-id: mismatch.
    pid_other = make_pkg("jats-other")
    add_retrieved(pid_other, "article.jats.xml", _pmc_jats(WORK["title"], doi="10.5555/wrong.1", abstract_doi=None),
                  "https://example.org/wrong.jats.xml")
    add_local_supp(pid_other)
    c = client.get(f"/v1/packages/{pid_other}/paper-sharing").json()["check"]
    assert c["status"] == "mismatch" and c["doi_in_file"] == "other" and c["other_doi"] == "10.5555/wrong.1"

    # 4. Retrieved TEI with teiHeader DOI + author + abstract data DOI.
    pid_tei = make_pkg("tei")
    tei_name = add_retrieved(pid_tei, "article.tei.xml", _grobid_tei(WORK["title"]), "https://example.org/a.tei.xml", role="article")
    add_local_supp(pid_tei)
    c = client.get(f"/v1/packages/{pid_tei}/paper-sharing").json()["check"]
    assert c["status"] == "match" and c["doi_in_file"] == "same" and c["authors_found"] == 1 and c["fulltexts"] == [tei_name]

    # 5. URL-origin PDF (DOI only in PDF metadata) and a conversion of a URL-origin PDF.
    pdf_bytes = _make_pdf(tmp_path / "url-article.pdf", meta={"/doi": doi}, text="Opening text without DOI").read_bytes()
    pid_pdf = make_pkg("pdf")
    pdf_name = add_retrieved(pid_pdf, "article.pdf", pdf_bytes, "https://example.org/a.pdf", role="article")
    add_local_supp(pid_pdf)
    c = client.get(f"/v1/packages/{pid_pdf}/paper-sharing").json()["check"]
    assert c["status"] == "match" and c["doi_in_file"] == "same" and c["fulltexts"] == [pdf_name]

    # Conversion (TEI without header DOI) of that URL-origin PDF still reads the PDF's metadata.
    pid_conv = make_pkg("pdf-conv")
    src_pdf = add_retrieved(pid_conv, "article.pdf", pdf_bytes, "https://example.org/a.pdf", role="supplement")
    conv_file = tmp_path / "converted.tei.xml"
    conv_file.write_text(_grobid_tei(WORK["title"], doi=None, abstract_doi=None), encoding="utf-8")
    conv_name = client.post(f"/v1/packages/{pid_conv}/fulltexts", json={"path": str(conv_file), "document_role": "article"}).json()["name"]
    with Registry().get(pid_conv).edit() as m:
        m.get(conv_name).reprocrowd.origin = ConvertedOrigin(source=src_pdf, converter="grobid")
    add_local_supp(pid_conv)
    c = client.get(f"/v1/packages/{pid_conv}/paper-sharing").json()["check"]
    assert c["status"] == "match" and c["doi_in_file"] == "same" and c["fulltexts"] == [conv_name]


@respx.mock
def test_paper_without_a_doi_goes_to_zenodo_by_its_source(client, pkg):
    """A paper with no DOI is identified by the source the submitter confirms; no DOI is made up. Destinations that
    identify papers by DOI (pilots, the package database) refuse it with that reason."""
    from reprocrowd.package import Registry

    mock_openalex()
    P = f"/v1/packages/{pkg}"
    ready(client, pkg)
    with Registry().get(pkg).edit() as m:  # as a package made with New from file and no DOI
        m.reprocrowd.identifier = None
        m.reprocrowd.identifiers = {}
    assert client.put(P + "/archive").status_code == 200
    assert client.get(P + "/paper-sharing").json()["check"] is None
    assert "lookup by title" in problem(client.put(P + "/paper-sharing", json={"results_permission": True}), 422, "paper_source_missing")["detail"]
    problem(client.put(P + "/paper-sharing", json={"results_permission": True, "version": "preprint"}), 422, "paper_version_without_doi")
    problem(client.put(P + "/paper-sharing", json={"results_permission": True, "source": {"title": "A Test Paper"}}), 422, "request_invalid")
    src = {"title": "A Test Paper", "authors": ["Roe, R"], "year": 2019, "venue": "Proc. Testing", "url": "https://example.org/proc/12",
           "version": "published conference version"}
    d = client.put(P + "/paper-sharing", json={"results_permission": True, "source": src})
    assert d.status_code == 200, d.text
    assert d.json()["doi"] is None
    pv = client.post(P + "/deposits:preview", json={"creators": ME}).json()
    md = pv["metadata"]
    assert md["title"] == "Computational reproduction of: A Test Paper" and "doi.org" not in md["description"]
    assert md["related_identifiers"] == [{"identifier": "https://example.org/proc/12", "relation": "reviews", "resource_type": "publication-article", "scheme": "url"}]
    assert "has no DOI" in md["description"] and "published conference version" in md["description"]
    assert "pilots identify a paper by its DOI" in problem(client.post(P + "/pilots:preview", json={}), 409, "no_doi")["detail"]
    assert "package database identifies" in problem(client.post(P + "/submissions", json={}), 409, "no_doi")["detail"]

    # a draft of it, whose declaration is then withdrawn, is refused as undeclared (not as lacking a DOI)
    z = mock_zenodo()
    dep = client.post(P + "/deposits", json={"zenodo_token": "t", "creators": ME})
    assert dep.status_code == 201, dep.text
    assert client.delete(P + "/paper-sharing").status_code == 204
    problem(client.post(f"{P}/deposits/{dep.json()['id']}:publish", json={"zenodo_token": "t"}), 409, "paper_sharing_undeclared")
    assert not z["publish"].called


@respx.mock
def test_work_search_sends_only_the_title_and_year(client):
    seen = []

    def answer(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"results": [
            {"doi": "https://doi.org/10.1/x", "title": "Another paper", "publication_year": 2019, "authorships": []},
            {"doi": "https://doi.org/10.1/y", "title": "A Test Paper on things", "publication_year": 2019,
             "authorships": [{"author": {"display_name": "R. Roe"}}]},
            {"doi": None, "title": "A Test Paper", "authorships": []}]})
    respx.get(url__regex=r"https://api\.openalex\.org/works\?.*").mock(side_effect=answer)
    problem(client.post("/v1/works:search", json={"title": "short"}), 422, "title_too_short")
    r = client.post("/v1/works:search", json={"title": "A Test Paper on things", "year": 2019, "author": "Roe"}).json()
    assert [w["doi"] for w in r] == ["10.1/y", "10.1/x"]  # works without a DOI are left out
    assert seen[0]["search"] == "A Test Paper on things" and seen[0]["filter"] == "publication_year:2019"
    assert "Roe" not in str(seen[0])


@respx.mock
def test_work_search_sends_no_contact_address(client, monkeypatch):
    """The title of a paper that may be unpublished goes to OpenAlex without the configured contact address or key."""
    from reprocrowd import openalex

    monkeypatch.setattr(openalex, "_auth_params", lambda: {"mailto": "someone@example.org", "api_key": "k"})
    route = respx.get(url__regex=r"https://api\.openalex\.org/works\?.*").mock(return_value=httpx.Response(200, json={"results": []}))
    assert client.post("/v1/works:search", json={"title": "A Test Paper on things"}).json() == []
    sent = dict(route.calls.last.request.url.params)
    assert "mailto" not in sent and "api_key" not in sent
    route.mock(return_value=httpx.Response(200, text="not json"))
    problem(client.post("/v1/works:search", json={"title": "A Test Paper on things"}), 502, "openalex_failed")


def test_a_declaration_records_its_check():
    import pytest
    from pydantic import ValidationError
    from reprocrowd.schemas.manifest import DoiCheck, PaperSharing

    base = {"results_permission": True, "fulltexts": {"f": "sha256:" + "0" * 64}, "doi": "10.1/x", "version": "preprint",
            "declared_at": "2026-01-01T00:00:00Z"}
    c = lambda status, doi="10.1/x": DoiCheck(status=status, doi=doi, doi_in_file="none", title_found=False, authors_found=0,  # noqa: E731
                                              authors_checked=0, fulltexts=["f"])
    for bad in ({}, {"check": c("match", "10.1/other")}, {"check": c("mismatch")}, {"check": c("match"), "fulltexts": {}}, {"check": c("match"), "version": None},
                {"check": c("match"), "fulltexts": {"f": "abc"}}):
        with pytest.raises(ValidationError):
            PaperSharing(**{**base, **bad})
    assert PaperSharing(**base, check=c("mismatch"), mismatch_confirmed=True).mismatch_confirmed


def test_disclosure_claims_only_what_the_submitter_confirmed():
    from reprocrowd.paper_sharing import disclosure
    from reprocrowd.schemas.manifest import DoiCheck, PaperSharing

    base = {"results_permission": True, "fulltexts": {"f": "sha256:" + "0" * 64}, "doi": "10.1/x", "version": "preprint",
            "declared_at": "2026-01-01T00:00:00Z"}
    for status in ("uncertain", "unavailable"):
        c = DoiCheck(status=status, doi="10.1/x", doi_in_file="none", title_found=False, authors_found=0, authors_checked=0, fulltexts=["f"])
        text = disclosure(PaperSharing(**base, check=c))
        assert "linked it to this DOI" in text and "confirmed" not in text.split("check")[-1]


def test_file_flags(tmp_path):
    """Issue #91: files that may hold secrets are flagged in the deposit dialog by name and by content."""
    from types import SimpleNamespace
    from reprocrowd.package import Package
    from reprocrowd.zenodo import file_flags

    pkg = Package("p", tmp_path)
    (tmp_path / "outputs").mkdir()
    (tmp_path / "outputs" / "log.txt").write_text("run 1\n-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n")
    (tmp_path / "outputs" / "result.csv").write_text("a,b\n1,2\n")
    (tmp_path / ".env").write_text("X=1\n")
    flags = lambda p: file_flags(pkg, SimpleNamespace(path=p, hash="sha256:" + p))  # noqa: E731
    assert flags("outputs/log.txt") == ["contains what looks like a private key or access token"]
    assert flags("outputs/result.csv") == []
    assert flags(".env") == ["hidden file", "the name suggests keys or credentials"]
    assert flags("inputs/missing.pem") == ["the name suggests keys or credentials"]


@respx.mock
def test_preview_scans_the_archive(client, pkg):
    """The secret check reads what is uploaded, the archive, datapackage.json included. A file it can't read is not
    reported as checked. (Files on disk can't differ from the archive here: the preview refuses a stale report.)"""
    from conftest import FIXTURES
    from reprocrowd.package import Registry
    from reprocrowd.zenodo import _looks_secret

    mock_openalex()
    ready_published(client, pkg)
    P = f"/v1/packages/{pkg}"
    assert client.post(P + "/inputs", json={"path": str(FIXTURES / "data.csv")}).status_code == 201
    with Registry().get(pkg).edit() as m:  # a token pasted into a note ends up in datapackage.json
        next(r for r in m.resources if r.reprocrowd.kind == "input").reprocrowd.note = "token ghp_" + "a" * 36
    assert client.put(P + "/report", json={}).status_code in (200, 201)
    assert client.put(P + "/archive").status_code == 200
    r = client.post(P + "/deposits:preview", json={})
    assert r.status_code == 200, r.text
    files = {f["path"]: f for f in r.json()["contents"]["files"]}
    assert "contains what looks like a private key or access token" in files["datapackage.json"]["flags"]
    assert all(f["checked"] for f in files.values())
    assert _looks_secret(Registry().get(pkg), "outputs/not-there.csv", None) is None  # unreadable: not checked


@respx.mock
def test_archive_from_elsewhere_is_checked(client, pkg):
    """Issue #91: a package folder can bring its own archive. One with a file outside its list is refused at once;
    one whose listed file differs from the package's is refused before anything is uploaded."""
    import shutil
    from pathlib import Path

    mock_openalex()
    ready_published(client, pkg)
    z = mock_zenodo()
    P = f"/v1/packages/{pkg}"
    archive = Path(client.get(P).json()["path"]) / client.get(P + "/manifest").json()["reprocrowd"]["archive"]["path"]
    good = archive.read_bytes()
    with zipfile.ZipFile(archive, "a") as zf:
        zf.writestr("outputs/hidden.txt", "not listed")
    problem(client.post(P + "/deposits:preview", json={}), 409, "archive_stale")
    archive.write_bytes(good)
    listed = next(r["path"] for r in client.get(P + "/manifest").json()["resources"] if r["path"].startswith("outputs/"))
    tmp = archive.with_suffix(".tmp")
    with zipfile.ZipFile(archive) as src, zipfile.ZipFile(tmp, "w") as dst:
        for info in src.infolist():
            data = src.read(info)  # same size, other bytes: only hashing tells
            dst.writestr(info, bytes(b ^ 1 for b in data) if info.filename == listed else data)
    shutil.move(tmp, archive)
    assert client.post(P + "/deposits:preview", json={}).status_code == 200  # same names: only a full read tells
    problem(client.post(P + "/deposits", json={"zenodo_token": "t", "creators": ME}), 409, "archive_stale")
    assert not z["create"].called


@respx.mock
def test_archive_member_with_another_size_is_refused_early(client, pkg):
    """A listed file of another size (e.g. a zip bomb under a listed name) is refused before anything is decompressed."""
    import shutil
    from pathlib import Path

    mock_openalex()
    ready_published(client, pkg)
    P = f"/v1/packages/{pkg}"
    archive = Path(client.get(P).json()["path"]) / client.get(P + "/manifest").json()["reprocrowd"]["archive"]["path"]
    listed = next(r["path"] for r in client.get(P + "/manifest").json()["resources"] if r["path"].startswith("outputs/"))
    tmp = archive.with_suffix(".tmp")
    with zipfile.ZipFile(archive) as src, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            dst.writestr(info.filename, b"0" * 10_000_000 if info.filename == listed else src.read(info))
    shutil.move(tmp, archive)
    assert "size" in problem(client.post(P + "/deposits:preview", json={}), 409, "archive_stale")["detail"]


@respx.mock
def test_concurrent_deposits_of_one_archive_are_refused(client, pkg):
    """While one deposit of an archive is being created (the reservation is held), a second one is refused."""
    from reprocrowd import zenodo
    from reprocrowd.package import Registry

    mock_openalex()
    ready_published(client, pkg)
    mock_zenodo()
    p = Registry().get(pkg)
    key = (str(p.root), p.load().reprocrowd.archive.sha256)
    zenodo._creating.add(key)
    try:
        problem(client.post(f"/v1/packages/{pkg}/deposits", json={"zenodo_token": "t", "creators": ME}), 409, "duplicate_submission")
    finally:
        zenodo._creating.discard(key)
    assert client.post(f"/v1/packages/{pkg}/deposits", json={"zenodo_token": "t", "creators": ME}).status_code == 201
    assert not zenodo._creating  # released once the draft is recorded


@respx.mock
def test_output_bounds_excluded_from_live_report_and_deposit_counts(client, pkg, monkeypatch):
    import test_submit

    mock_openalex()
    script = test_submit.SCRIPT.replace("2.3149", "'<2.31'").replace("512.38", "'≈512.4'")
    monkeypatch.setattr(test_submit, "SCRIPT", script)
    ready_published(client, pkg)
    path = f"/v1/packages/{pkg}"
    live = client.get(path + "/comparison").json()
    assert live["summary"] == {"match": 1, "unparsable": 2, "missing": 1}
    assert "1 of 3 selected results compared automatically match" in client.get(path + "/report").text
    z = mock_zenodo()
    r = client.post(path + "/deposits", json={"zenodo_token": "fixture", "creators": ME})
    assert r.status_code == 201, r.text
    archived = json.loads(uploaded_zip(z["upload"]).read("comparison.json"))
    assert archived["summary"] == live["summary"]
    assert archived["policy"] == archived["basis"]["policy"] == live["policy"]
    assert "1 of 3 match" in json.loads(z["create"].calls.last.request.content)["metadata"]["description"]


# ---------- uploads without the inputs (#175) ----------

NOTE = "Synthetic private note 175: collected from the lab server"


def with_input(client, pkg, tmp_path):
    """A ready package with one input that has a distinctive note, run again, with a new report and ZIP."""
    from test_jobs import wait
    P = f"/v1/packages/{pkg}"
    ready_published(client, pkg)
    src = tmp_path / "data.csv"
    src.write_text("rt\n512\n")
    r = client.post(P + "/inputs", json={"path": str(src), "note": NOTE})
    assert r.status_code == 201, r.text
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(P + "/report", json={}).status_code == 200
    assert client.put(P + "/archive").status_code == 200
    return P, r.json()[0]["path"]


def local_state(pkg):
    from reprocrowd.package import Registry
    p = Registry().get(pkg)
    info = p.load().reprocrowd.archive
    state = {rel: p.path(rel).read_bytes() for rel in ("inputs.json", "licenses.json", "report.html", info.path, info.without_inputs.path)}
    return state | {"resources": json.dumps(json.loads(p.path("datapackage.json").read_bytes())["resources"]).encode()}  # deposits are recorded


def consistent(z: zipfile.ZipFile):
    """The ZIP's file list, hashes and licences describe exactly its members."""
    import hashlib
    listed = {r["path"]: r for r in json.loads(z.read("datapackage.json"))["resources"]}
    assert set(z.namelist()) == {"datapackage.json", *listed}
    assert all("sha256:" + hashlib.sha256(z.read(p)).hexdigest() == r["hash"] and len(z.read(p)) == r["bytes"] for p, r in listed.items())
    licensed = {f["path"] for f in json.loads(z.read("licenses.json"))["files"]}
    assert licensed == set(z.namelist())
    from lxml import html as lxml_html

    from reprocrowd import zip_inventory
    from reprocrowd.schemas.exports import ExcludedFiles, InputsList, LicenseMap
    from reprocrowd.schemas.manifest import Manifest
    assert zip_inventory.check(io.BytesIO(z.fp.getvalue()) if hasattr(z.fp, "getvalue") else z.filename) == []  # as a reader checks it
    Manifest.model_validate_json(z.read("datapackage.json")), LicenseMap.model_validate_json(z.read("licenses.json"))
    if "inputs.json" in listed:
        InputsList.model_validate_json(z.read("inputs.json"))
    if "excluded-files.json" in listed:
        ExcludedFiles.model_validate_json(z.read("excluded-files.json"))
    # the report's file list gives every file this ZIP holds, with its hash (but itself and the licences, written after it)
    table = lxml_html.fromstring(z.read("report.html")).xpath("//details[starts-with(summary, 'Every file')]//table")[0]
    trs = table.xpath("./tbody/tr")
    rows = {tr.xpath("string(td[1])"): tr.xpath("string(td[@class='hash']/@title)") for tr in trs}
    assert len(rows) == len(trs), "the report lists a file twice"
    assert set(rows) == set(listed) - {"report.html", "licenses.json"}, set(rows) ^ (set(listed) - {"report.html", "licenses.json"})
    assert all(rows[p] == listed[p]["hash"] for p in rows), "the report's file list is out of date"
    return listed


@respx.mock
def test_an_upload_without_the_inputs_describes_only_what_it_holds(client, pkg, tmp_path):
    mock_openalex()
    P, data = with_input(client, pkg, tmp_path)
    before = local_state(pkg)
    full = zipfile.ZipFile(io.BytesIO(before[next(k for k in before if k.endswith("-reproduction.zip"))]))
    assert data in full.namelist() and NOTE in full.read("inputs.json").decode() and NOTE in full.read("report.html").decode()

    pv = client.post(P + "/deposits:preview", json={"exclude": ["inputs"]}).json()["contents"]
    shown = {f["path"] for f in pv["files_without_inputs"]}
    assert data not in shown and "excluded-files.json" in shown and "excluded-files.json" in pv["retained_without_inputs"]
    copy = zipfile.ZipFile(io.BytesIO(before[next(k for k in before if k.endswith("-without-inputs.zip"))]))
    digest = json.loads(copy.read("excluded-files.json"))["files"][0]["hash"].removeprefix("sha256:")
    named = [n for n in copy.namelist() if n != "excluded-files.json" and any(
        w in copy.read(n).decode("utf-8", "replace") for w in (data, data.rsplit("/", 1)[-1], digest))]
    assert all(n in pv["retained_without_inputs"] for n in named), (named, pv["retained_without_inputs"])
    z = mock_zenodo()
    r = client.post(P + "/deposits", json={"creators": ME, "zenodo_token": "t", "exclude": ["inputs"]})
    assert r.status_code == 201, r.text
    up = uploaded_zip(z["upload"])
    listed = consistent(up)
    assert data not in up.namelist() and shown == set(up.namelist())
    assert [n for n in up.namelist() if NOTE in up.read(n).decode("utf-8", "replace")] == []
    assert json.loads(up.read("inputs.json")) == {"schema_version": "1.0", "inputs": []}
    excluded = json.loads(up.read("excluded-files.json"))
    assert [(f["path"], f["kind"]) for f in excluded["files"]] == [(data, "input")] and "note" not in excluded["files"][0]
    assert listed["excluded-files.json"]["reprocrowd"]["kind"] == "export"
    licences = {f["path"]: f for f in json.loads(up.read("licenses.json"))["files"]}
    assert licences["excluded-files.json"]["license"] == "CC0-1.0" and data not in licences
    html = up.read("report.html").decode()
    assert "This copy leaves out 1 input file" in html and f"<td>{data}</td>" not in html
    assert local_state(pkg) == before  # the package and its ZIP are as they were


@respx.mock
def test_an_upload_with_the_inputs_is_the_archive_itself(client, pkg, tmp_path):
    mock_openalex()
    P, data = with_input(client, pkg, tmp_path)
    before = local_state(pkg)
    z = mock_zenodo()
    r = client.post(P + "/deposits", json={"creators": ME, "zenodo_token": "t", "exclude": []})
    assert r.status_code == 201, r.text
    archive = next(v for k, v in before.items() if k.endswith("-reproduction.zip"))
    assert z["upload"].calls.last.request.content == archive and local_state(pkg) == before
    up = uploaded_zip(z["upload"])
    consistent(up)
    assert data in up.namelist() and "excluded-files.json" not in up.namelist()


@respx.mock
def test_a_changed_copy_is_never_uploaded(client, pkg, tmp_path):
    from reprocrowd.package import Registry
    mock_openalex()
    P, _ = with_input(client, pkg, tmp_path)
    copy = Registry().get(pkg).path(Registry().get(pkg).load().reprocrowd.archive.without_inputs.path)
    copy.write_bytes(copy.read_bytes() + b"\0")
    z = mock_zenodo()
    problem(client.post(P + "/deposits", json={"creators": ME, "zenodo_token": "t", "exclude": ["inputs"]}), 409, "archive_stale")
    problem(client.post(P + "/deposits:preview", json={"exclude": ["inputs"]}), 409, "archive_stale")  # as the upload refuses it
    copy.unlink()  # moved or deleted
    problem(client.post(P + "/deposits", json={"creators": ME, "zenodo_token": "t", "exclude": ["inputs"]}), 409, "archive_stale")
    problem(client.post(P + "/deposits:preview", json={"exclude": ["inputs"]}), 409, "archive_stale")
    assert not z["create"].called


@respx.mock
def test_a_failed_build_leaves_both_zips_as_they_were(client, pkg, tmp_path, monkeypatch):
    from reprocrowd import publication_archive
    from reprocrowd.errors import conflict
    from reprocrowd.package import Registry
    mock_openalex()
    P, _ = with_input(client, pkg, tmp_path)
    before = local_state(pkg)
    real = publication_archive._write_verified

    def fail_on_the_full_zip(z, path, r):  # the copy is written first; the full ZIP fails after it
        if z.filename.endswith("-reproduction.zip.part"):
            raise conflict("package_invalid", f"{r.path} changed while the ZIP was being built")
        return real(z, path, r)
    monkeypatch.setattr(publication_archive, "_write_verified", fail_on_the_full_zip)
    problem(client.put(P + "/archive"), 409, "package_invalid")
    p = Registry().get(pkg)
    assert not list(p.path("archive").glob("*.part"))
    assert {rel: p.path(rel).read_bytes() for rel in before if rel.endswith(".zip")} == {k: v for k, v in before.items() if k.endswith(".zip")}
    assert p.load().reprocrowd.archive is None  # a refusal withdraws the earlier ZIPs (test_a_refused_rebuild_withdraws_the_last_zips)


def test_orcid_check_digit():
    from reprocrowd.identifiers import orcid, orcid_problem

    assert orcid("https://orcid.org/0000-0002-1694-233x") == "0000-0002-1694-233X"
    assert orcid("0000000218250097") == "0000-0002-1825-0097"
    assert orcid_problem("0000-0002-1825-0098") and "check digit" in orcid_problem("0000-0002-1825-0098")
    assert orcid_problem("1234") and orcid_problem("") and orcid_problem(None)
    assert orcid_problem("٠٠٠٠-٠٠٠٢-١٨٢٥-٠٠٩٧")  # ASCII digits only


@respx.mock
def test_publishing_a_draft_needs_the_submitters_orcid(client, pkg):
    """Drafts can be uploaded without an ORCID iD; publishing one (an older draft included) needs the responsible
    submitter's, with a valid check digit, and makes them the record's first creator."""
    mock_openalex()
    P = f"/v1/packages/{pkg}"
    ready_published(client, pkg)
    z = mock_zenodo()
    two = [{"name": "Roe, R"}, {"name": "Doe, Jane", "orcid": "0000-0002-1825-0097"}]
    pv = client.post(P + "/deposits:preview", json={"creators": two}).json()
    assert pv["submitter"] is None and "Roe, R" in pv["submitter_problem"]
    assert "Responsible submitter" not in pv["metadata"]["description"]
    good = client.post(P + "/deposits:preview", json={"creators": ME}).json()
    assert good["submitter"]["orcid"] == ME[0]["orcid"] and good["submitter_problem"] is None
    assert "not confirmed by ORCID sign-in" in good["metadata"]["description"]
    assert "doesn't mean that a person reviewed" in good["metadata"]["description"]

    d = client.post(P + "/deposits", json={"zenodo_token": "t", "creators": two}).json()
    assert d["status"] == "draft" and d["submitter"] is None
    problem(client.post(f"{P}/deposits/{d['id']}:publish", json={"zenodo_token": "t"}), 422, "submitter_orcid_missing")
    bad = {"name": "Roe, R", "orcid": "0000-0002-1825-0098"}
    assert "check digit" in problem(client.post(f"{P}/deposits/{d['id']}:publish", json={"zenodo_token": "t", "submitter": bad}),
                                    422, "orcid_invalid")["detail"]
    assert not z["publish"].called and not z["update"].called
    z["get"].mock(return_value=httpx.Response(200, json={**draft(), "metadata": {"title": "T", "description": "<p>About.</p>",
                                                                                 "creators": two}}))
    roe = {"name": "Roe, R", "orcid": "0000-0002-1694-233X"}
    s = client.post(f"{P}/deposits/{d['id']}:publish", json={"zenodo_token": "t", "submitter": roe}).json()
    assert s["status"] == "published" and s["submitter"] == {**roe, "identity": "supplied"}
    sent = json.loads(z["update"].calls.last.request.content)["metadata"]
    assert sent["creators"] == [roe, {"name": "Doe, Jane", "orcid": "0000-0002-1825-0097"}] and sent["title"] == "T"
    assert sent["description"].startswith("<p>About.</p>") and "0000-0002-1694-233X" in sent["description"]
    assert [c["name"] for c in s["creators"]] == ["Roe, R", "Doe, Jane"]


@respx.mock
def test_publishing_names_the_submitter_on_a_draft_that_already_lists_them(client, pkg):
    """A draft made before the description named the submitter, whose first creator already has their ORCID iD, still
    gets the paragraph; one that already reads so is left as it is. The iD may be given as its orcid.org URL."""
    mock_openalex()
    P = f"/v1/packages/{pkg}"
    ready_published(client, pkg)
    z = mock_zenodo()
    d = client.post(P + "/deposits", json={"zenodo_token": "t", "creators": ME}).json()
    z["get"].mock(return_value=httpx.Response(200, json={**draft(), "metadata": {"title": "T", "description": "<p>About.</p>", "creators": ME}}))
    url_form = {**ME[0], "orcid": "https://orcid.org/" + ME[0]["orcid"]}
    s = client.post(f"{P}/deposits/{d['id']}:publish", json={"zenodo_token": "t", "submitter": url_form})
    assert s.status_code == 200, s.text
    assert s.json()["submitter"]["orcid"] == ME[0]["orcid"]
    sent = json.loads(z["update"].calls.last.request.content)["metadata"]
    assert sent["creators"] == ME and "Responsible submitter" in sent["description"] and "not confirmed by ORCID sign-in" in sent["description"]

    from reprocrowd.zenodo import _with_submitter, submitter, submitter_html
    from reprocrowd.package import Registry
    from reprocrowd.schemas.manifest import ZenodoCreator
    z["update"].reset()
    z["get"].mock(return_value=httpx.Response(200, json={**draft(), "metadata": {"title": "T", "creators": ME,
                                                                                 "description": "<p>About.</p>\n" + submitter_html(submitter([ZenodoCreator(**ME[0])]))}}))
    dep = next(x for x in Registry().get(pkg).load().reprocrowd.deposits if x.id == d["id"])
    assert [c.name for c in _with_submitter(Z, dep, "t", submitter([ZenodoCreator(**ME[0])]), None)] == ["Doe, Jane"]
    assert not z["update"].called


@respx.mock
def test_cli_publish_names_the_submitter(client, pkg, monkeypatch):
    from typer.testing import CliRunner
    from reprocrowd import cli

    mock_openalex()
    P = f"/v1/packages/{pkg}"
    ready_published(client, pkg)
    z = mock_zenodo()
    d = client.post(P + "/deposits", json={"zenodo_token": "t", "creators": [{"name": "Roe, R"}]}).json()
    real = httpx.request

    def route(method, url, **kw):
        if url.startswith(cli._state["url"]):
            return client.request(method, url, json=kw.get("json"), params=kw.get("params"), headers=kw.get("headers"))
        return real(method, url, **kw)
    monkeypatch.setattr(cli.httpx, "request", route)
    monkeypatch.setenv("REPROCROWD_ZENODO_TOKEN", "t")
    runner = CliRunner()
    no = runner.invoke(cli.app, ["zenodo", "publish", pkg, d["id"], "--yes"])
    assert no.exit_code != 0 and "ORCID iD missing" in no.output and not z["publish"].called
    ok = runner.invoke(cli.app, ["zenodo", "publish", pkg, d["id"], "--yes", "--orcid", "0000-0002-1694-233X"])
    assert ok.exit_code == 0, ok.output
    assert "Responsible submitter: Roe, R (ORCID iD 0000-0002-1694-233X; entered by you, not confirmed by ORCID sign-in)" in ok.output
    assert json.loads(ok.stdout)["submitter"]["orcid"] == "0000-0002-1694-233X"


def test_check_zip_finds_files_the_inventories_dont_describe(tmp_path):
    import hashlib

    from typer.testing import CliRunner

    from reprocrowd import zip_inventory
    from reprocrowd.cli import app

    def entry(path, data):
        return {"name": path, "path": path, "bytes": len(data), "hash": "sha256:" + hashlib.sha256(data).hexdigest()}

    def write(path, members, manifest=None, extra=()):
        with zipfile.ZipFile(path, "w") as z:
            licenses = json.dumps({"files": [{"path": p} for p in ("datapackage.json", "licenses.json", *members)]}).encode()
            files = {**members, "licenses.json": licenses}
            z.writestr("datapackage.json", json.dumps(manifest if manifest is not None else {"resources": [entry(p, d) for p, d in files.items()]}))
            for p, d in [*files.items(), *extra]:
                z.writestr(p, d)
        return path

    data = b"a,b\n1,2\n"
    good = write(tmp_path / "good.zip", {"d.csv": data})
    assert zip_inventory.check(good) == [] and zip_inventory.check(io.BytesIO(good.read_bytes())) == []
    assert CliRunner().invoke(app, ["check-zip", str(good)]).exit_code == 0

    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(good) as src, zipfile.ZipFile(bad, "w") as z:
        for n in src.namelist():
            z.writestr(n, b"a,b\n9,9\n" if n == "d.csv" else src.read(n))
        z.writestr("secret.txt", b"x")
        z.writestr("hidden/", b"payload")
        z.writestr("inputs.json", json.dumps({"inputs": [{"path": "inputs/raw.csv"}, {"path": "d.csv"}]}))
        z.writestr("excluded-files.json", json.dumps({"files": [{"path": "d.csv", "hash": "sha256:", "note": "n"}]}))
    with pytest.warns(UserWarning):  # zipfile warns about the duplicate it writes
        with zipfile.ZipFile(bad, "a") as z:
            z.writestr("secret.txt", b"y")
    problems = zip_inventory.check(bad)
    for expected in ("d.csv: its SHA-256", "secret.txt is in the ZIP but not in datapackage.json", "licenses.json doesn't list secret.txt",
                     "inputs.json lists inputs/raw.csv", "inputs.json lists d.csv, which datapackage.json doesn't give as an input",
                     "names d.csv as left out", "gives no SHA-256 for d.csv", "excluded-files.json gives no size for d.csv", "carries the note of d.csv",
                     "secret.txt is in the ZIP 2 times", "hidden/ is a directory entry"):
        assert any(expected in p for p in problems), (expected, problems)
    assert CliRunner().invoke(app, ["check-zip", str(bad)]).exit_code == 1

    # a file list without sizes or hashes proves nothing; malformed inventories are problems, not crashes
    unhashed = write(tmp_path / "unhashed.zip", {"d.csv": data}, {"resources": [{"path": "d.csv", "bytes": True}, {"path": "licenses.json"},
                                                                                 {"path": "d.csv"}]})
    problems = zip_inventory.check(unhashed)
    assert {"datapackage.json gives no size for d.csv", "datapackage.json gives no SHA-256 for d.csv",
            "datapackage.json lists d.csv 2 times"} <= set(problems), problems
    for manifest in ([], 0, {"resources": 3}, {"resources": [None, "a", {"path": ["x"]}]}):
        assert zip_inventory.check(write(tmp_path / "m.zip", {"d.csv": data}, manifest))
    itself = write(tmp_path / "s.zip", {}, {"resources": [{"path": "datapackage.json"}]})
    assert "datapackage.json lists itself" in zip_inventory.check(itself)
    corrupt = bytearray(good.read_bytes())  # a member whose bytes no longer match their CRC
    at = corrupt.index(data)
    corrupt[at] ^= 1
    assert any("d.csv can't be read" in p for p in zip_inventory.check(io.BytesIO(bytes(corrupt))))
    assert zip_inventory.check(write(tmp_path / "l.zip", {}, extra=[("inputs.json", b"[1]")]))
    unlisted = write(tmp_path / "i.zip", {"d.csv": data, "inputs.json": b'{"inputs": []}'},
                     {"resources": [entry("d.csv", data) | {"reprocrowd": {"kind": "input"}}]})
    assert "inputs.json doesn't list the input d.csv" in zip_inventory.check(unlisted)
    assert zip_inventory.check(io.BytesIO(b"not a zip")) == ["not a readable ZIP: File is not a zip file"]


@respx.mock
def test_an_archive_that_misdescribes_its_files_is_not_kept(client, pkg, tmp_path, monkeypatch):
    """The ZIPs are checked as a reader checks them before they replace the earlier ones."""
    from reprocrowd import zip_inventory
    from reprocrowd.package import Registry

    mock_openalex()
    P, _ = with_input(client, pkg, tmp_path)
    p = Registry().get(pkg)
    info = p.load().reprocrowd.archive
    zips = lambda: {rel: p.path(rel).read_bytes() for rel in (info.path, info.without_inputs.path)}  # noqa: E731
    before = zips()
    monkeypatch.setattr(zip_inventory, "check", lambda path: ["licenses.json doesn't list x"])
    assert "doesn't list x" in problem(client.put(P + "/archive"), 500, "archive_inventory_mismatch")["detail"]
    assert zips() == before and p.load().reprocrowd.archive == info and not list(p.path("archive").glob("*.part"))


def later_clock(monkeypatch, minutes=1):
    """Exports are stamped to the second: move the clock on so a rebuild can't reuse the earlier stamps by chance."""
    from datetime import timedelta

    from reprocrowd import publication_archive, report
    at = report.now() + timedelta(minutes=minutes)
    monkeypatch.setattr(report, "now", lambda: at)
    monkeypatch.setattr(publication_archive, "now", lambda: at)


def fail_second_candidate(monkeypatch):
    """The offline inventory check passes the copy without the inputs and fails the full ZIP, the second one built."""
    from reprocrowd import zip_inventory
    real, calls = zip_inventory.check, []

    def check(path):
        calls.append(path)
        return ["licenses.json doesn't list x"] if len(calls) == 2 else real(path)
    monkeypatch.setattr(zip_inventory, "check", check)
    return calls


def shareable(p):
    """Both ZIPs pass the checks made before a download or an upload."""
    from reprocrowd import publication_archive, report
    report.require_archive_matches(p)
    copy = p.path(p.load().reprocrowd.archive.without_inputs.path)
    publication_archive.manifest(p, copy, without_inputs=True)
    publication_archive.verify_bytes(p, copy, without_inputs=True)


@respx.mock
def test_a_failed_rebuild_of_an_unchanged_package_keeps_the_last_zips_current(client, pkg, tmp_path, monkeypatch):
    """A late build failure leaves both ZIPs, their record and the export records as they were, and the ZIPs shareable."""
    from typer.testing import CliRunner

    from reprocrowd.cli import app
    from reprocrowd.package import Registry

    mock_openalex()
    P, _ = with_input(client, pkg, tmp_path)
    p = Registry().get(pkg)
    info = p.load().reprocrowd.archive
    before = local_state(pkg)
    later_clock(monkeypatch)
    calls = fail_second_candidate(monkeypatch)
    problem(client.put(P + "/archive"), 500, "archive_inventory_mismatch")
    assert len(calls) == 2
    assert local_state(pkg) == before and p.load().reprocrowd.archive == info and not list(p.path("archive").glob("*.part"))
    shareable(p)

    monkeypatch.undo()  # the clock stays later than the first build
    later_clock(monkeypatch, minutes=2)
    assert client.put(P + "/archive").status_code == 200
    rebuilt = p.load().reprocrowd.archive
    assert rebuilt.created_at > info.created_at and rebuilt.source_manifest_sha256 == info.source_manifest_sha256
    shareable(p)
    for rel in (rebuilt.path, rebuilt.without_inputs.path):
        result = CliRunner().invoke(app, ["check-zip", str(p.path(rel))])
        assert result.exit_code == 0, result.output


@respx.mock
def test_a_refused_rebuild_withdraws_the_last_zips(client, pkg, tmp_path, monkeypatch):
    """A refusal during the build (here as after an update that made the verbatim check stricter) would refuse the earlier
    ZIPs too: their record goes, so neither can be downloaded or uploaded. The files stay until a build replaces them."""
    from reprocrowd import publication_archive, report
    from reprocrowd.errors import ApiError, conflict
    from reprocrowd.package import Registry

    mock_openalex()
    P, _ = with_input(client, pkg, tmp_path)
    p = Registry().get(pkg)
    info = p.load().reprocrowd.archive
    later_clock(monkeypatch)

    def refuse(check, rel, text):
        raise conflict("verbatim_overlap", f"{rel} repeats a passage of the paper.")
    monkeypatch.setattr(publication_archive, "_check_file", refuse)
    problem(client.put(P + "/archive"), 409, "verbatim_overlap")
    assert p.load().reprocrowd.archive is None and not list(p.path("archive").glob("*.part"))
    assert p.path(info.path).is_file() and p.path(info.without_inputs.path).is_file()
    with pytest.raises(ApiError) as missing:
        report.require_archive_matches(p)
    assert missing.value.code == "archive_missing"
    problem(client.get(P + "/archive"), 409, "archive_missing")

    monkeypatch.undo()
    assert client.put(P + "/archive").status_code == 201  # created again: there was none
    shareable(p)


@respx.mock
def test_a_failed_rebuild_of_a_changed_package_leaves_the_last_zips_stale(client, pkg, tmp_path, monkeypatch):
    """Keeping the export records only when they come out the same doesn't hide a real change."""
    from reprocrowd import report
    from reprocrowd.errors import ApiError
    from reprocrowd.package import Registry

    mock_openalex()
    P, _ = with_input(client, pkg, tmp_path)
    p = Registry().get(pkg)
    name = p.load().by_kind("input")[0].name
    assert client.patch(f"{P}/inputs/{name}", json={"note": "Synthetic note, rewritten"}).status_code == 200
    with pytest.raises(ApiError) as stale:
        report.require_archive_matches(p)
    assert stale.value.code == "archive_stale"
    later_clock(monkeypatch)
    fail_second_candidate(monkeypatch)
    problem(client.put(P + "/archive"), 500, "archive_inventory_mismatch")
    assert b"Synthetic note, rewritten" in p.path("inputs.json").read_bytes()  # the input list describes the package as it is
    with pytest.raises(ApiError) as still:
        report.require_archive_matches(p)
    assert still.value.code == "archive_stale"
