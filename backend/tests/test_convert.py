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
    assert client.patch(f"{P}/fulltexts/{pdf['name']}", json={"document_role": None}, headers={
        "Content-Type": "application/merge-patch+json"}).json()["reprocrowd"]["document_role"] is None
    assert role(tei["name"]) is None
    # a conversion given a role of its own keeps it when its source's role changes
    client.delete(f"{P}/fulltexts/{tei['name']}")
    own = client.post(P + "/fulltexts", json={"source": pdf["name"], "converter": "grobid", "document_role": "other"}).json()
    assert own["reprocrowd"]["document_role"] == "other"
    client.patch(f"{P}/fulltexts/{pdf['name']}", json={"document_role": "article"})
    assert role(own["name"]) == "other"
    problem(client.patch(f"{P}/fulltexts/{own['name']}", json={"document_role": "codebook", "extra": 1}), 422, "request_invalid")
    problem(client.patch(f"{P}/fulltexts/ft-nope", json={"document_role": "other"}), 404, "not_found")


def test_cli_document_role(monkeypatch, tmp_path):
    """rc passes --role as document_role, and `rc fulltext role ... none` clears it."""
    from typer.testing import CliRunner

    from reprocrowd import cli

    sent = []
    monkeypatch.setattr(cli, "call", lambda method, path, body=None, **kw: sent.append((method, path, body, "upload" in kw)) or {})
    f = tmp_path / "s1.pdf"
    f.write_bytes(b"%PDF")
    runner = CliRunner()
    for args in (["fulltext", "add", "p", str(f), "--role", "supplement"], ["fulltext", "add", "p", str(f), "--upload", "--role", "codebook"],
                 ["fulltext", "fetch", "p", "c-1", "--role", "article"], ["fulltext", "convert", "p", "ft-s1-pdf", "--converter", "grobid"],
                 ["fulltext", "convert", "p", "ft-s1-pdf", "--converter", "grobid", "--role", "other"],
                 ["fulltext", "role", "p", "ft-s1-pdf", "preregistration"], ["fulltext", "role", "p", "ft-s1-pdf", "none"]):
        assert runner.invoke(cli.app, args).exit_code == 0, args
    assert [(m, b["document_role"], up) for m, _, b, up in sent] == [
        ("POST", "supplement", False), ("POST", "codebook", True), ("POST", "article", False), ("POST", None, False), ("POST", "other", False),
        ("PATCH", "preregistration", False), ("PATCH", None, False)]


def test_docling_adds_no_ocr_only_for_text_layer_pdfs_and_respects_explicit_flags(client, pkg, tmp_path):
    import json
    from reprocrowd.config import settings
    from test_paper_export import text_pdf

    recorder = tmp_path / "record_docling.py"
    recorded = tmp_path / "argv.json"
    recorder.write_text(
        "import json, shutil, sys\n"
        "from pathlib import Path\n"
        f"Path({str(recorded)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        "args = sys.argv[1:]\n"
        "out, inp = Path(args[args.index('--output') + 1]), Path(args[-1])\n"
        f"shutil.copy({str(FIXTURES / 'paper.docling.json')!r}, out / f'{{inp.stem}}.json')\n"
    )
    base_argv = [sys.executable, str(recorder), "--to", "json", "--output", "{outdir}", "{input}"]
    P = f"/v1/packages/{pkg}"

    # 1. Text-layer PDF: --no-ocr is automatically inserted before --output.
    digital = tmp_path / "digital.pdf"
    digital.write_bytes(text_pdf("The effect was significant, t(38) = 2.31, p = .026."))
    ft_digital = client.post(P + "/fulltexts", json={"path": str(digital)}).json()["name"]
    settings().docling_argv = list(base_argv)
    r = client.post(P + "/fulltexts", json={"source": ft_digital, "converter": "docling"})
    assert r.status_code == 201, r.text
    args = json.loads(recorded.read_text())
    assert "--no-ocr" in args and args.index("--no-ocr") < args.index("--output")
    client.delete(f"{P}/fulltexts/{r.json()['name']}")

    # 2. Image-only / blank-page PDF (fixture paper.pdf has no text layer): --no-ocr is NOT added.
    ft_scan = client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.pdf")}).json()["name"]
    r = client.post(P + "/fulltexts", json={"source": ft_scan, "converter": "docling"})
    assert r.status_code == 201, r.text
    args = json.loads(recorded.read_text())
    assert "--no-ocr" not in args
    client.delete(f"{P}/fulltexts/{r.json()['name']}")

    # 3. Explicit --ocr in config is respected on a text-layer PDF.
    settings().docling_argv = [sys.executable, str(recorder), "--to", "json", "--ocr", "--output", "{outdir}", "{input}"]
    r = client.post(P + "/fulltexts", json={"source": ft_digital, "converter": "docling"})
    assert r.status_code == 201, r.text
    args = json.loads(recorded.read_text())
    assert "--ocr" in args and "--no-ocr" not in args
    client.delete(f"{P}/fulltexts/{r.json()['name']}")

    # 4. Explicit --no-ocr in config is not duplicated.
    settings().docling_argv = [sys.executable, str(recorder), "--to", "json", "--no-ocr", "--output", "{outdir}", "{input}"]
    r = client.post(P + "/fulltexts", json={"source": ft_digital, "converter": "docling"})
    assert r.status_code == 201, r.text
    args = json.loads(recorded.read_text())
    assert args.count("--no-ocr") == 1
