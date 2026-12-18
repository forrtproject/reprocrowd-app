import io
import json
import zipfile

import httpx
import respx

from test_api import WORK, mock_openalex, problem
from test_submit import ready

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
    }
    return routes


def ready_published(client, pkg):
    """A package ready to deposit: as ``ready``, with its full text retrieved for the DOI (as the app fetches the JATS
    XML from Europe PMC) rather than added from a local file, which Zenodo deposits refuse."""
    from reprocrowd.package import Registry
    from reprocrowd.schemas.manifest import UrlOrigin

    ready(client, pkg)
    with Registry().get(pkg).edit() as m:
        for r in m.by_kind("fulltext"):
            r.reprocrowd.origin = UrlOrigin(url=f"https://www.ebi.ac.uk/europepmc/{r.name}", candidate="c1", label="Europe PMC")
    assert client.put(f"/v1/packages/{pkg}/archive").status_code == 200  # replaces the one ready() made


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
    r = client.post(P + "/deposits", json={"zenodo_token": "t", "creators": [{"name": "Roe, R"}], "exclude": [], "sandbox": True,
                                            "publish": True, "community": "reprocrowd"})
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["sandbox"] and d["server"] == SB and d["status"] == "published" and d["url"] == f"{SB}/records/7" and d["excluded"] == []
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
def test_local_paper_is_not_deposited(client, pkg, tmp_path):
    """A package whose paper text came from the user's disk (New from file, an upload, or a conversion of such a file)
    may be unpublished research: it can't be deposited, whatever DOI it has."""
    from reprocrowd.package import Registry
    from reprocrowd.schemas.manifest import ConvertedOrigin, UrlOrigin

    from test_api import FIXTURES

    mock_openalex()
    P = f"/v1/packages/{pkg}"
    ready(client, pkg)  # ft-paper-tei added from a local file, though the package has a DOI
    z = mock_zenodo()
    body = problem(client.post(P + "/deposits:preview", json={}), 409, "local_paper_text")
    assert body["fulltexts"] == ["ft-paper-tei"]
    problem(client.post(P + "/deposits", json={"zenodo_token": "t", "creators": ME}), 409, "local_paper_text")
    assert not z["create"].called

    # a conversion of a local PDF is local too
    with Registry().get(pkg).edit() as m:
        m.get("ft-paper-tei").reprocrowd.origin = ConvertedOrigin(source="ft-paper-pdf", converter="grobid")
    assert problem(client.post(P + "/deposits:preview", json={}), 409, "local_paper_text")["fulltexts"] == ["ft-paper-tei"]  # source gone
    with Registry().get(pkg).edit() as m:
        m.get("ft-paper-tei").reprocrowd.origin = UrlOrigin(url="https://example.org/paper.tei.xml", candidate="c1", label="OpenAlex")
    assert client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.pdf")}).status_code == 201
    with Registry().get(pkg).edit() as m:
        m.get("ft-paper-tei").reprocrowd.origin = ConvertedOrigin(source="ft-paper-pdf", converter="grobid")
    assert sorted(problem(client.post(P + "/deposits:preview", json={}), 409, "local_paper_text")["fulltexts"]) == ["ft-paper-pdf", "ft-paper-tei"]

    # a package without a DOI (New from file) is refused for its local text, not just for the missing DOI
    r = client.post("/v1/packages", json={"path": str(tmp_path / "local")})
    local = r.json()["id"]
    md = tmp_path / "paper.md"
    md.write_text("# A paper\n\n## Methods\n\nWe ran a test.\n", encoding="utf-8")
    assert client.post(f"/v1/packages/{local}/fulltexts", json={"path": str(md)}).status_code == 201
    problem(client.post(f"/v1/packages/{local}/deposits:preview", json={}), 409, "local_paper_text")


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
    assert "1 of 3 results match" in client.get(path + "/report").text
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
    assert json.loads(up.read("inputs.json")) == {"inputs": []}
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
    archive_dir = Registry().get(pkg).path("archive")
    assert not list(archive_dir.glob("*.part"))
    after = local_state(pkg)
    assert {k: v for k, v in after.items() if k.endswith(".zip")} == {k: v for k, v in before.items() if k.endswith(".zip")}
