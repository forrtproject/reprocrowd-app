import hashlib
import io
import json
import zipfile

import httpx
import pytest
import respx
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from pydantic import ValidationError

from reprocrowd import paper_export
from reprocrowd.package import Registry
from reprocrowd.schemas import json_schema_text, schema_path
from reprocrowd.schemas.manifest import ArchiveInfo
from reprocrowd.schemas.paper import PaperEvidence, PaperPassage
from test_api import FIXTURES, WORK, problem
from test_jobs import wait
from test_run import REF, SCRIPT, package_with_targets
from test_zenodo import ready_published

QUOTE = "Under the violet lamp a patient observer recorded each group before assigning the final condition."
PDF_URL = "https://example.org/licensed.pdf"
TEXT = "The effect was significant, t(38) = 2.31, p = .026."


def text_pdf(text):
    writer = PdfWriter()
    page = writer.add_blank_page(width=450, height=200)
    font = DictionaryObject({NameObject(f"/{k}"): NameObject(f"/{v}") for k, v in
                             {"Type": "Font", "Subtype": "Type1", "BaseFont": "Helvetica"}.items()})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    content = DecodedStreamObject()
    escaped = text.replace("(", "\\(").replace(")", "\\)")
    content.set_data(f"BT /F1 12 Tf 30 140 Td ({escaped}) Tj ET".encode())
    page.replace_contents(content)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def archive_download(client, path):
    result = client.get(path + "/archive")
    assert result.status_code == 200, result.text
    return zipfile.ZipFile(io.BytesIO(result.content))


@pytest.mark.parametrize("has_authors", [True, False])
@respx.mock
def test_exact_pdf_location_is_annotated_and_rechecked(client, pkg, tmp_path, has_authors):
    work = WORK | {"best_oa_location": {"pdf_url": PDF_URL, "license": "cc-by"}}
    if not has_authors:
        work["authorships"] = []
    article = respx.get(url__regex=r"https://api\.openalex\.org/works/doi:.*").mock(return_value=httpx.Response(200, json=work))
    original = text_pdf(TEXT)
    source = respx.get(PDF_URL).mock(return_value=httpx.Response(200, content=original))
    ready_published(client, pkg)
    p = f"/v1/packages/{pkg}"
    assert client.post(p + "/metadata", json={}).is_success
    result = client.put(p + "/archive")
    assert result.is_success, result.text
    assert result.json()["paper_access"] == "open" and result.json()["annotated_passages"] == 1
    assert source.call_count == 1
    with archive_download(client, p) as z:
        assert z.read(schema_path("paper-evidence")).decode("utf-8") == json_schema_text("paper-evidence")
        evidence = json.loads(z.read(paper_export.FILE))
        with pytest.raises(ValidationError, match="closed access"):
            PaperEvidence.model_validate(evidence | {"access": "closed"})
        with pytest.raises(ValidationError, match="requires an annotated PDF"):
            ArchiveInfo.model_validate(result.json() | {"pdf_status": "no_licensed_pdf"})
        assert evidence["pdf"]["source_sha256"] == hashlib.sha256(original).hexdigest()
        assert evidence["pdf"]["source_title"] == WORK["title"]
        assert evidence["pdf"]["source_authors"] == [a["author"]["display_name"] for a in work["authorships"]]
        passage, = evidence["passages"]
        assert passage["pdf_page"] == 1 and passage["sha256"] == paper_export.digest(TEXT)
        if has_authors:
            assert passage["quote"] == TEXT
            with pytest.raises(ValidationError, match="a quote requires a location"):
                PaperPassage.model_validate(passage | {"pdf_page": None})
            with pytest.raises(ValidationError, match="quotes require the PDF source title and authors"):
                PaperEvidence.model_validate(evidence | {"pdf": evidence["pdf"] | {"source_title": None}})
        else:
            assert "quote" not in passage
            with pytest.raises(ValidationError, match="quotes require the PDF source title and authors"):
                PaperEvidence.model_validate(evidence | {"passages": [passage | {"quote": TEXT}]})
        path = evidence["pdf"]["path"]
        pdf = PdfReader(io.BytesIO(z.read(path)))
        assert pdf.pages[0].extract_text() == TEXT
        annots = [a.get_object() for a in pdf.pages[0]["/Annots"]]
        highlight, = [a for a in annots if a["/Subtype"] == "/Highlight"]
        assert "sec3.p1.s1" in highlight["/Contents"]
        assert "T001" in highlight["/Contents"]
        assert 29 <= float(highlight["/Rect"][0]) < 32
        report = z.read("report.html")
        assert b"annotated.pdf#page=1" in report
        assert TEXT.encode() not in report
        assert (b"The file also includes uniquely matched sentences" in report) == has_authors
        assert all("fulltext/" not in name and "extractions/" not in name for name in z.namelist())
        licences = {f["path"]: f for f in json.loads(z.read("licenses.json"))["files"]}
        assert licences[path]["source_license"] == "cc-by"
        assert licences[path]["rights"] == "third-party" and licences[path]["license"] is None
        quote_rights = licences[paper_export.FILE]
        assert quote_rights["license"] == "CC0-1.0"
        assert (quote_rights["source_license"], quote_rights["source"]) == (("cc-by", PDF_URL) if has_authors else (None, None))
        (tmp_path / "annotated.pdf").write_bytes(z.read(path))
    assert "/Annots" not in PdfReader(io.BytesIO(original)).pages[0]
    article.mock(return_value=httpx.Response(200, json=WORK))
    problem(client.post(p + "/deposits:preview", json={}), 409, "paper_access_changed")
    problem(client.post(p + "/pilots:preview", json={}), 409, "paper_access_changed")


@pytest.mark.parametrize("location", [{"license": "cc-by"}, {"pdf_url": PDF_URL, "license": "cc-by-nd"},
                                       {"pdf_url": PDF_URL, "license": "cc-by"}])
@respx.mock
def test_access_without_an_eligible_readable_pdf(client, pkg, location):
    p = f"/v1/packages/{pkg}"
    abstract_marker = "rcAbstractCanary"
    respx.get(url__regex=r"https://api\.openalex\.org/works/doi:.*").mock(return_value=httpx.Response(
        200, json=WORK | {"open_access": {"is_oa": True}, "best_oa_location": location, "abstract_inverted_index": {abstract_marker: [0]}}))
    unreadable = respx.get(PDF_URL).mock(return_value=httpx.Response(200, content=b"access denied"))
    ready_published(client, pkg)
    assert client.post(p + "/metadata", json={}).is_success
    result = client.put(p + "/archive")
    assert result.is_success, result.text
    status = "pdf_unavailable" if location["license"] == "cc-by" and "pdf_url" in location else "no_licensed_pdf"
    assert result.json()["paper_access"] == "closed" and result.json()["pdf_status"] == status
    assert unreadable.called == (status == "pdf_unavailable")
    with archive_download(client, p) as z:
        assert all(not name.endswith(".pdf") for name in z.namelist())
        evidence = json.loads(z.read(paper_export.FILE))
        assert evidence["passages"] and all("quote" not in item for item in evidence["passages"])
        assert "metadata/openalex.json" not in z.namelist()
        assert all(abstract_marker.encode() not in z.read(name) for name in z.namelist())
        assert b"Closed-access package" in z.read("report.html")


def test_quotes_only_include_unique_pdf_sentences_and_captions(tmp_path):
    source = tmp_path / "licensed.pdf"
    source.write_bytes(text_pdf("Caption. Repeated. Repeated."))
    texts = {"tab1": "Caption.", "sec1.p1.s1": "Repeated.", "sec1.p1.s2": "Local-only wording."}
    rows = [PaperPassage(extraction="ex-paper", id=ref, kind="table" if ref == "tab1" else "sentence",
                         sha256=paper_export.digest(text), targets=["T001"]) for ref, text in texts.items()]
    _, locations = paper_export._annotate(source, rows, {("ex-paper", ref): text for ref, text in texts.items()}, "Test PDF")
    assert locations == {("ex-paper", "tab1"): (1, "Caption.")}


def test_cited_text_hashes_and_gate_at_archive_build(client, pkg, tmp_path):
    path = f"/v1/packages/{pkg}"
    root = package_with_targets(client, pkg)
    tei = tmp_path / "canary.tei.xml"
    tei.write_text((FIXTURES / "paper.tei.xml").read_text().replace(TEXT, QUOTE))
    assert client.post(path + "/fulltexts", json={"path": str(tei)}).is_success
    assert client.post(path + "/extractions", json={"method": "parse", "fulltext": "ft-canary-tei"}).is_success
    ref = [{"extraction": "ex-canary-tei", "id": "sec3.p1.s1"}]
    assert client.patch(path + "/targets/T001", json={"refs": ref}).is_success
    assert client.patch(path + "/targets/T003", json={"refs": [{"extraction": REF[0]["extraction"], "id": "tab1"}]}).is_success
    assert client.patch(path + "/actions/A01", json={"refs": ref}).is_success
    assert client.put(path + "/script", json={"template": "python"}).is_success
    assert "[withheld: reports T001]" in (root / "analysis.py").read_text()  # the blinded first attempt's scaffold
    assert client.post(path + "/attempts", json={"rationale": "hand-written revision"}).status_code == 201
    assert client.put(path + "/script", json={"template": "python"}).is_success  # an informed revision quotes the passage
    generated = (root / "analysis.py").read_text()
    header = generated[generated.index("# Source text:"):].split("# Depends on:")[0]
    (root / "analysis.py").write_text(header + SCRIPT + f"\nprint({QUOTE!r})\n")
    run = client.post(path + "/jobs", json={"type": "run"})
    assert wait(client, pkg, run.json()["id"])["status"] == "succeeded"
    assert client.put(path + "/report", json={}).is_success
    error = problem(client.put(path + "/archive"), 409, "verbatim_overlap")
    assert error["file"] == "analysis.py"
    (root / "analysis.py").write_text(header + SCRIPT)
    run = client.post(path + "/jobs", json={"type": "run"})
    assert wait(client, pkg, run.json()["id"])["status"] == "succeeded"
    assert client.put(path + "/report", json={}).is_success
    notebook = root / "outputs" / "diagnostics.ipynb"
    split = QUOTE.index("each")
    fragments = [QUOTE[:split].strip(), QUOTE[split:]]
    for cell, field in [
        ({"cell_type": "markdown", "source": fragments}, "source"),
        ({"cell_type": "code", "outputs": [{"data": {"text/latex": fragments}}]}, "outputs[0].data.text/latex"),
        ({"cell_type": "code", "outputs": [{"traceback": fragments}]}, "outputs[0].traceback"),
    ]:
        notebook.write_text(json.dumps({"cells": [cell]}))
        assert client.post(path + ":sync").is_success
        assert client.put(path + "/report", json={}).is_success
        error = problem(client.put(path + "/archive"), 409, "verbatim_overlap")
        assert error["file"] == f"outputs/diagnostics.ipynb.cells[0].{field}"
    notebook.unlink()
    log_copy = root / "outputs" / "notes.txt"
    log_copy.write_bytes((QUOTE + " Café.").encode("cp1252"))
    assert client.post(path + ":sync").is_success
    assert client.put(path + "/report", json={}).is_success
    assert problem(client.put(path + "/archive"), 409, "verbatim_overlap")["file"] == "outputs/notes.txt"
    log_copy.unlink()
    assert client.post(path + ":sync").is_success
    assert client.put(path + "/report", json={}).is_success
    assert client.put(path + "/archive").is_success
    assert client.get(path + "/archive/status").is_success
    with archive_download(client, path) as z:
        paper = json.loads(z.read(paper_export.FILE))
        assert paper["access"] == "closed"
        expected = hashlib.sha256(QUOTE.encode()).hexdigest()
        assert any(a["sha256"] == expected and "T001" in a["targets"] for a in paper["passages"])
        table, = [item for item in paper["passages"] if item["kind"] == "table"]
        local_table = json.loads((root / "extractions/ex-paper-tei.json").read_text())["tables"][0]
        canonical = [local_table["label"], [s["text"] for s in local_table["caption"]], local_table["rows"]]
        assert table["sha256"] == hashlib.sha256(json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        assert all(QUOTE.encode() not in z.read(member) for member in z.namelist())
        assert QUOTE.encode() in (root / "report.html").read_bytes()
        assert "Under the violet lamp" in (root / "analysis.py").read_text()
    pk = Registry().get(pkg)
    with pk.edit() as m:
        m.reprocrowd.archive = ArchiveInfo.model_validate(m.reprocrowd.archive.model_dump(
            exclude={"paper_access", "pdf_status", "source_manifest_sha256", "annotated_passages"}))
    problem(client.get(path + "/archive"), 409, "archive_stale")
    problem(client.get(path + "/archive/status"), 409, "archive_stale")


def test_fingerprint_normalizes_whitespace_and_unicode():
    candidate = "E\u0301tude\u00a0 東京\u2009avec\nun test."
    expected = hashlib.sha256("Étude 東京 avec un test.".encode()).hexdigest()
    assert paper_export.digest(candidate) == expected
    assert paper_export.digest(candidate.replace(".", "!")) != expected


@pytest.mark.parametrize("outcome", ["stale", "redirect", "interrupted", "success"])
@respx.mock
def test_cli_archive_download_keeps_previous_file_on_failure(tmp_path, outcome):
    from typer.testing import CliRunner

    from reprocrowd.cli import app

    url = "http://backend.test/v1/packages/paper/archive"
    out = tmp_path / "paper.zip"
    out.write_bytes(b"previous archive")
    respx.put(url).mock(return_value=httpx.Response(200, json={}))

    class Interrupted(httpx.SyncByteStream):
        def __iter__(self):
            yield b"partial archive"
            raise httpx.ReadError("peer disconnected")

    if outcome == "stale":
        response = httpx.Response(409, json={"status": 409, "code": "archive_stale", "detail": "Recreate it before sharing."})
        message = "error 409 archive_stale: Recreate it before sharing."
    elif outcome == "redirect":
        response = httpx.Response(302, headers={"Location": "http://backend.test/other"}, text="redirect")
        message = "error 302: redirect"
    elif outcome == "interrupted":
        response = httpx.Response(200, stream=Interrupted())
        message = "download interrupted: peer disconnected"
    else:
        response = httpx.Response(200, content=b"complete archive")
        message = f"saved {out}"
    respx.get(url).mock(return_value=response)

    result = CliRunner().invoke(app, ["--url", "http://backend.test/v1", "archive", "paper", "--download", str(out)])
    assert result.exit_code == (0 if outcome == "success" else 1) and message in result.stderr
    assert out.read_bytes() == (b"complete archive" if outcome == "success" else b"previous archive")
    assert list(tmp_path.iterdir()) == [out]


def test_verbatim_check_always_scans_fulltexts_even_when_parsed_extraction_omits_text(client, pkg, tmp_path, monkeypatch):
    """P1 #5: VerbatimCheck always scans fulltexts and cannot miss text omitted from a parsed extraction."""
    from dataclasses import replace

    from reprocrowd import formats
    from reprocrowd.errors import ApiError

    pdf_file = tmp_path / "study.pdf"
    pdf_file.write_bytes(text_pdf(QUOTE))
    p = f"/v1/packages/{pkg}"
    ft = client.post(p + "/fulltexts", json={"path": str(pdf_file)}).json()
    ex = client.post(p + "/extractions", json={"method": "parse", "fulltext": ft["name"]}).json()

    # Replace the parsed extraction's sentence text so the extraction omits QUOTE while the fulltext still contains it.
    pk = Registry().get(pkg)
    ex_path = pk.path(ex["path"])
    doc_data = json.loads(ex_path.read_text(encoding="utf-8"))
    for sec in doc_data.get("sections", []):
        for para in sec.get("paragraphs", []):
            for sent in para.get("sentences", []):
                sent["text"] = "Short summary."
    ex_path.write_text(json.dumps(doc_data, indent=2) + "\n", encoding="utf-8")
    with pk.edit() as m:
        pk.refresh(m, ex["name"])

    pdf_parse_calls = 0
    real_fmt = formats.BY_NAME["pdf"]

    def spy_parse(path):
        nonlocal pdf_parse_calls
        pdf_parse_calls += 1
        return real_fmt.parse(path)

    monkeypatch.setitem(formats.BY_NAME, "pdf", replace(real_fmt, parse=spy_parse))
    check = paper_export.VerbatimCheck(pk)
    assert pdf_parse_calls == 1
    with pytest.raises(ApiError) as exc:
        check.check("notes.txt", QUOTE)
    assert exc.value.code == "verbatim_overlap"

    # Tampering with the PDF on disk fails closed.
    pk.path(ft["path"]).write_bytes(b"not a valid pdf")
    with pytest.raises(ApiError) as exc:
        paper_export.VerbatimCheck(pk)
    assert exc.value.code == "paper_scan_failed" and pdf_parse_calls == 2
