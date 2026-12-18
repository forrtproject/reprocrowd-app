import sys
import httpx
import respx

from conftest import FIXTURES, HERE
from test_api import problem


@respx.mock
def test_convert_pdf(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    grobid = respx.post("http://grobid.test/api/processFulltextDocument").mock(
        return_value=httpx.Response(200, content=(FIXTURES / "paper.tei.xml").read_bytes()))
    assert {c["name"]: c["configured"] for c in client.get("/v1/converters").json()} == {"grobid": True, "docling": True}
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.pdf")})
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.jats.xml")})

    r = client.post(P + "/fulltexts", json={"source": "ft-paper-pdf", "converter": "grobid"})
    assert r.status_code == 201, r.text
    res = r.json()
    assert res["reprocrowd"]["flavor"] == "tei" and res["path"] == "fulltext/paper.grobid.tei.xml"
    assert res["reprocrowd"]["origin"] == {"type": "conversion", "source": "ft-paper-pdf", "converter": "grobid", "detail": "http://grobid.test"}
    sent = grobid.calls.last.request.content
    assert b'name="segmentSentences"' in sent and b'name="teiCoordinates"' in sent and b"%PDF-" in sent

    r = client.post(P + "/fulltexts", json={"source": "ft-paper-pdf", "converter": "docling"})
    assert r.status_code == 201 and r.json()["reprocrowd"]["flavor"] == "docling", r.text
    assert client.post(P + "/extractions", json={"method": "parse", "fulltext": r.json()["name"]}).status_code == 201

    problem(client.post(P + "/fulltexts", json={"source": "ft-paper-jats", "converter": "grobid"}), 422, "not_convertible")
    problem(client.post(P + "/fulltexts", json={"source": "ft-paper-pdf", "converter": "ocr"}), 400, "unknown_converter")
    grobid.mock(return_value=httpx.Response(503, text="busy"))
    problem(client.post(P + "/fulltexts", json={"source": "ft-paper-pdf", "converter": "grobid"}), 502, "conversion_failed")
    grobid.mock(return_value=httpx.Response(200, text="<html>error page</html>"))
    problem(client.post(P + "/fulltexts", json={"source": "ft-paper-pdf", "converter": "grobid"}), 422, "integrity_check_failed")


def test_converter_available(client, tmp_path):
    from reprocrowd.config import settings

    view = lambda: {c["name"]: (c["configured"], c["available"]) for c in client.get("/v1/converters").json()}
    assert view() == {"grobid": (True, True), "docling": (True, True)}
    settings().docling_argv = ["no-such-docling-command", "--output", "{outdir}", "{input}"]
    assert view()["docling"] == (True, False)  # configured (the default argv), but not installed
    settings().docling_argv = []
    assert view()["docling"] == (False, False)
    # A command line naming files (a runner script, a models folder): available once they exist, without a restart.
    runner, models = tmp_path / "run.py", tmp_path / "models"
    settings().docling_argv = [sys.executable, "-I", str(runner), "--artifacts-path", str(models), "--output", "{outdir}", "{input}"]
    assert view()["docling"] == (True, False)
    runner.write_text("")
    models.mkdir()
    assert view()["docling"] == (True, True)


def test_docling_too_old(client, pkg):
    from reprocrowd.config import settings

    P = f"/v1/packages/{pkg}"
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.pdf")})
    settings().docling_argv = [sys.executable, str(HERE / "fake_docling.py"), "--pretend-old", "--fail-on", "partial", "--output", "{outdir}", "{input}"]
    r = problem(client.post(P + "/fulltexts", json={"source": "ft-paper-pdf", "converter": "docling"}), 502, "conversion_failed")
    assert "needs Docling 2.156 or later" in r["detail"]


def test_converter_not_configured(client, pkg):
    from reprocrowd.config import settings

    settings().grobid_url = ""
    client.post(f"/v1/packages/{pkg}/fulltexts", json={"path": str(FIXTURES / "paper.pdf")})
    problem(client.post(f"/v1/packages/{pkg}/fulltexts", json={"source": "ft-paper-pdf", "converter": "grobid"}), 409, "converter_not_configured")


@respx.mock
def test_document_role(client, pkg):
    """#130: a full text says what it is (article, supplement, ...) when added, uploaded or converted, and can be changed
    later; a conversion is the same document, so it inherits the role and follows changes."""
    P = f"/v1/packages/{pkg}"
    respx.post("http://grobid.test/api/processFulltextDocument").mock(
        return_value=httpx.Response(200, content=(FIXTURES / "paper.tei.xml").read_bytes()))
    role = lambda name: client.get(f"{P}/fulltexts/{name}").json()["reprocrowd"]["document_role"]  # noqa: E731

    pdf = client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.pdf"), "document_role": "article"}).json()
    assert pdf["reprocrowd"]["document_role"] == "article"
    with open(FIXTURES / "paper.jats.xml", "rb") as f:
        up = client.post(P + "/fulltexts", data={"document_role": "supplement"}, files={"file": ("supp.jats.xml", f)})
    assert up.status_code == 201 and up.json()["reprocrowd"]["document_role"] == "supplement"
    docling = client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.docling.json")}).json()
    assert docling["reprocrowd"]["document_role"] is None
    problem(client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.tei.xml"), "document_role": "appendix"}), 422, "request_invalid")

    tei = client.post(P + "/fulltexts", json={"source": pdf["name"], "converter": "grobid"}).json()
    assert tei["reprocrowd"]["document_role"] == "article"

    r = client.patch(f"{P}/fulltexts/{pdf['name']}", json={"document_role": "preregistration"})
    assert r.status_code == 200 and r.json()["reprocrowd"]["document_role"] == "preregistration"
    assert role(tei["name"]) == "preregistration" and role(up.json()["name"]) == "supplement"
    assert client.patch(f"{P}/fulltexts/{pdf['name']}", json={}).json()["reprocrowd"]["document_role"] == "preregistration"
    assert client.patch(f"{P}/fulltexts/{pdf['name']}", json={"document_role": None}).json()["reprocrowd"]["document_role"] is None
    problem(client.patch(f"{P}/fulltexts/ft-nope", json={"document_role": "other"}), 404, "not_found")
