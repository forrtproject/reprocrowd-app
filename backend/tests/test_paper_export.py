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
from fake_snakemake import snakefile
from test_api import FIXTURES, WORK, problem
from test_jobs import wait
from test_run import REF, SCRIPT, package_with_targets
from test_zenodo import ready_published

QUOTE = "Under the violet lamp a patient observer recorded each group before assigning the final condition."
PDF_URL = "https://example.org/licensed.pdf"
TEXT = "The effect was significant, t(38) = 2.31, p = .026."


def text_pdf(text):
    writer = PdfWriter()
    page = writer.add_blank_page(width=900, height=200)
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


@pytest.mark.parametrize("location", [{"pdf_url": PDF_URL, "license": "cc-by-nd"},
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
    source.write_bytes(text_pdf(f"Caption. Repeated. Repeated. {QUOTE}"))
    texts = {"tab1": "Caption.", "sec1.p1.s1": "Repeated.", "sec1.p1.s2": "Local-only wording."}
    rows = [PaperPassage(extraction="ex-paper", id=ref, kind="table" if ref == "tab1" else "sentence",
                         sha256=paper_export.digest(text), targets=["T001"]) for ref, text in texts.items()]
    verified = next(words for words, _, _ in paper_export._windows(QUOTE))
    absent = next(words for words, _, _ in paper_export._windows("An unrelated sentence that happens to contain enough words to be checked."))
    _, locations, licensed = paper_export._annotate(source, rows, {("ex-paper", ref): text for ref, text in texts.items()},
                                                    "Test PDF", candidate_windows={verified, absent})
    assert locations == {("ex-paper", "tab1"): (1, "Caption.")}
    assert licensed == {verified}


@pytest.mark.parametrize("source_status", ["verified", "different_text", "missing_authors", "unlicensed", "unreadable"])
@respx.mock
def test_workflow_allows_verified_pdf_excerpts_and_archives_credit_source(client, pkg, tmp_path, source_status):
    p = f"/v1/packages/{pkg}"
    work = WORK | {"best_oa_location": {"pdf_url": PDF_URL, "license": "cc-by" if source_status != "unlicensed" else None}}
    if source_status == "missing_authors":
        work["authorships"] = []
    respx.get(url__regex=r"https://api\.openalex\.org/works/doi:.*").mock(return_value=httpx.Response(200, json=work))
    pdf_text = TEXT if source_status == "different_text" else QUOTE
    content = b"access denied" if source_status == "unreadable" else text_pdf(pdf_text)
    respx.get(PDF_URL).mock(return_value=httpx.Response(200, content=content))
    assert client.post(p + "/metadata", json={}).is_success
    root = package_with_targets(client, pkg)
    tei = tmp_path / "canary.tei.xml"
    tei.write_text((FIXTURES / "paper.tei.xml").read_text().replace(TEXT, QUOTE))
    assert client.post(p + "/fulltexts", json={"path": str(tei)}).is_success
    # A description that overlaps the source even with changes in capitalization and punctuation.
    description = QUOTE.rstrip(".").upper()
    if source_status == "verified":
        result = client.post(p + "/inputs", json={"path": str(FIXTURES / "data.csv"), "note": QUOTE})
        assert result.is_success, result.text
    assert client.patch(p + "/targets/T001", json={"description": description}).is_success
    before = (root / "results_schema.json").read_bytes()
    script = client.put(p + "/script", json={"template": "snakemake"})
    if source_status != "verified":
        assert problem(script, 409, "verbatim_overlap")["file"] == "Target T001 description"
        assert (root / "results_schema.json").read_bytes() == before
        assert problem(client.post(p + "/targets:freeze"), 409, "verbatim_overlap")["file"] == "Target T001 description"
        assert client.patch(p + "/targets/T001", json={"description": "Difference between groups"}).is_success
        assert client.put(p + "/script", json={"template": "snakemake"}).is_success
        if source_status == "unlicensed":
            before_plan = (root / "analysis_plan.json").read_bytes()
            assert client.patch(p + "/actions/A01", json={"summary": description}).is_success
            result = client.put(p + "/script", json={"template": "snakemake"})
            assert problem(result, 409, "verbatim_overlap")["file"] == "Action A01 summary"
            assert (root / "analysis_plan.json").read_bytes() == before_plan
        return
    assert script.is_success, script.text
    (root / "Snakefile").write_text(snakefile(SCRIPT))
    run = client.post(p + "/jobs", json={"type": "run"})
    assert wait(client, pkg, run.json()["id"])["status"] == "succeeded"
    # The crate's root dataset name includes the manifest name.
    with Registry().get(pkg).edit() as manifest:
        manifest.name = "-".join(QUOTE.rstrip(".").lower().split())
    assert client.put(p + "/report", json={}).is_success

    frozen = (root / "results_schema.json").read_bytes()
    for kind in ("archive", "extraction-archive"):
        result = client.put(p + "/" + kind)
        assert result.is_success, result.text
        with zipfile.ZipFile(root / result.json()["path"]) as z:
            results = z.read("results_schema.json")
            assert json.loads(results)["results"][0]["description"] == description
            if kind == "archive":
                assert results == frozen
            entries = {entry["path"]: entry for entry in json.loads(z.read("licenses.json"))["files"]}
            paths = ["results_schema.json", "ro-crate-metadata.json"]
            if kind == "archive":
                paths += ["report.html", "datapackage.json", "inputs.json"]
            for path in paths:
                entry = entries[path]
                assert (entry["source_license"], entry["source"]) == ("cc-by", PDF_URL)
                assert WORK["authorships"][0]["author"]["display_name"] in entry["note"]
            graph = {node["@id"]: node for node in json.loads(z.read("ro-crate-metadata.json"))["@graph"]}
            assert f"sha256:{hashlib.sha256(z.read('licenses.json')).hexdigest()}" == graph["licenses.json"]["sha256"]
        if kind == "archive":
            with zipfile.ZipFile(root / result.json()["without_inputs"]["path"]) as z:
                entries = {entry["path"]: entry for entry in json.loads(z.read("licenses.json"))["files"]}
                assert entries["results_schema.json"]["source_license"] == "cc-by"
                assert entries["ro-crate-metadata.json"]["source_license"] == "cc-by"
                assert entries["datapackage.json"]["source_license"] is None
                assert entries["inputs.json"]["source_license"] is None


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
    assert client.put(path + "/script", json={"template": "snakemake"}).is_success
    assert "[withheld: reports T001]" in (root / "Snakefile").read_text()  # the blinded first attempt's scaffold
    assert client.post(path + "/attempts", json={"rationale": "hand-written revision"}).status_code == 201
    assert client.put(path + "/script", json={"template": "snakemake"}).is_success  # an informed revision quotes the passage
    generated = (root / "Snakefile").read_text()
    rest = generated[generated.index("# Source text:"):].splitlines(keepends=True)
    header = "".join(rest[:next(i for i, line in enumerate(rest) if not line.startswith("#"))])
    (root / "Snakefile").write_text(snakefile(header + SCRIPT + f"\nprint({QUOTE!r})\n"))
    run = client.post(path + "/jobs", json={"type": "run"})
    assert wait(client, pkg, run.json()["id"])["status"] == "succeeded"
    assert client.put(path + "/report", json={}).is_success
    error = problem(client.put(path + "/archive"), 409, "verbatim_overlap")
    assert error["file"] == "Snakefile"
    (root / "Snakefile").write_text(snakefile(header + SCRIPT))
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
        assert "Under the violet lamp" in (root / "Snakefile").read_text()
    pk = Registry().get(pkg)
    with pk.edit() as m:
        m.reprocrowd.archive = ArchiveInfo.model_validate(m.reprocrowd.archive.model_dump(
            exclude={"paper_access", "pdf_status", "source_manifest_sha256", "annotated_passages"}))
    problem(client.get(path + "/archive"), 409, "archive_stale")
    problem(client.get(path + "/archive/status"), 409, "archive_stale")


def test_saved_script_and_report_stop_before_reusing_unverified_target_text(client, pkg, tmp_path):
    p = f"/v1/packages/{pkg}"
    root = package_with_targets(client, pkg)
    assert client.patch(p + "/targets/T001", json={"description": QUOTE}).is_success
    assert client.put(p + "/script", json={"template": "snakemake"}).is_success
    (root / "Snakefile").write_text(snakefile(SCRIPT))
    run = client.post(p + "/jobs", json={"type": "run"})
    assert wait(client, pkg, run.json()["id"])["status"] == "succeeded"
    assert client.put(p + "/report", json={}).is_success
    paths = [root / name for name in ("outputs/results.json", "comparison.json", "report.html")]
    before = [path.read_bytes() for path in paths]

    tei = tmp_path / "canary.tei.xml"
    tei.write_text((FIXTURES / "paper.tei.xml").read_text().replace(TEXT, QUOTE))
    assert client.post(p + "/fulltexts", json={"path": str(tei)}).is_success
    for kind in ("codegen", "run"):
        assert problem(client.post(p + "/jobs", json={"type": kind}), 409, "verbatim_overlap")["file"] == "Target T001 description"
    assert problem(client.put(p + "/report", json={}), 409, "verbatim_overlap")["file"] == "Target T001 description"
    assert problem(client.put(p + "/archive"), 409, "verbatim_overlap")["file"] == "results_schema.json.results[0].description"
    assert problem(client.put(p + "/extraction-archive"), 409, "verbatim_overlap")["file"] == "results_schema.json.results[0].description"
    assert [path.read_bytes() for path in paths] == before


def test_bundle_verbatim_finding_has_an_editable_field(client, pkg, tmp_path):
    from reprocrowd.curation import Curation
    from reprocrowd.schemas.curation import TargetBundle

    p = f"/v1/packages/{pkg}"
    package_with_targets(client, pkg)
    tei = tmp_path / "canary.tei.xml"
    tei.write_text((FIXTURES / "paper.tei.xml").read_text().replace(TEXT, QUOTE))
    assert client.post(p + "/fulltexts", json={"path": str(tei)}).is_success
    cur = Curation(Registry().get(pkg), "targets")
    f = cur.load()
    f.bundles.append(TargetBundle(id="B001", description="Group comparison", method=QUOTE))
    cur._save(f)
    assert client.patch(p + "/targets/T001", json={"bundle": "B001"}).is_success
    finding, = client.get(p + "/targets/verbatim").json()
    assert (finding["item"], finding["field"]) == ("B001", "method")
    assert problem(client.put(p + "/script", json={"template": "snakemake"}), 409, "verbatim_overlap")["file"] == "Bundle B001 method"
    assert client.patch(p + "/target-bundles/B001", json={"method": "Independent groups test"}).is_success
    assert client.get(p + "/targets/verbatim").json() == []
    assert client.put(p + "/script", json={"template": "snakemake"}).is_success


@pytest.mark.parametrize("outcome", ["interrupted", "success"])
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

    if outcome == "interrupted":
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


def test_archive_rejects_local_report_path(client, pkg):
    from test_submit import ready

    root = ready(client, pkg)
    package = Registry().get(pkg)
    rel = ".reprocrowd/report.html"
    (root / rel).write_bytes((root / "report.html").read_bytes())
    with package.edit() as manifest:
        manifest.get("report").path = rel
    response = client.put(f"/v1/packages/{pkg}/archive")
    problem(response, 409, "package_invalid")
    assert "local package state" in response.text
    for path in (root / "archive").glob("*.zip"):
        with zipfile.ZipFile(path) as archive:
            assert rel not in archive.namelist()


def test_redacted_edit_provenance(client, pkg):
    import jsonschema

    from reprocrowd import history, package_provenance
    from reprocrowd.schemas.history import FileChange
    from reprocrowd.schemas.package_provenance import ExportedEditProvenance

    ready_published(client, pkg)
    package = Registry().get(pkg)
    manifest = package.load()
    registered_private = [
        r.path for r in manifest.resources
        if r.reprocrowd.kind in {"input", "fulltext", "extraction", "figure"}
    ]
    assert {r.reprocrowd.kind for r in manifest.resources if r.path in registered_private} >= {"fulltext", "extraction"}
    private = [
        "targets.json", "actions.json", "metadata/openalex.json", "interpretation.json",
        "evidence/run.log", "AGENT_PROMPT.md",
        *registered_private,
        "fulltexts/private.pdf", "extractions/private.json", "targets/figures/private.png",
        "inputs/private.csv", "figures/private.png", "deleted.py", ".reprocrowd/history/events.jsonl",
    ]
    private = list(dict.fromkeys(private))
    digest = history.store_blob(package, b"private blob bytes")
    event = history.record_event(package, actor="person", action=QUOTE, component="extraction",
                                 detail=TEXT, job_id="targets.json", llm_call_id=QUOTE, automation_id=TEXT,
                                 files=[FileChange(path=p, after_blob=digest, after_sha256=digest)
                                        for p in [*private, "Snakefile"]], update_tracked=False)
    state = package_provenance.get(package)
    state.mode = "edited_ai"
    part = state.components["extraction"]
    part.status = "edited_ai"
    part.changed_files = private
    part.event_ids = [event.id]
    package_provenance._save(package, state)
    p = f"/v1/packages/{pkg}"
    assert client.put(p + "/archive").is_success
    with archive_download(client, p) as z:
        raw = z.read("evidence/edit-provenance.json").decode()
        schema = json.loads(z.read(schema_path("edit-provenance")))
        jsonschema.validate(json.loads(raw), schema)
        assert all(s not in raw for s in [*private, QUOTE, TEXT, event.id, "private blob bytes", "_blob", "detail", "event_ids"])
        result = ExportedEditProvenance.model_validate_json(raw)
        assert result.mode == "edited_ai"
        assert result.components["extraction"].private_changed_count == len(private)
        assert result.components["extraction"].changed_files == []
        changes = result.events[event.seq - 1].files
        assert all(f.private and f.path is None and f.after_sha256 == digest for f in changes[:-1])
        assert changes[-1].path == "Snakefile" and not changes[-1].private
        with pytest.raises(ValidationError):
            ExportedEditProvenance.model_validate(json.loads(raw) | {"components": {}})
        with pytest.raises(ValidationError):
            type(changes[0])(path="Snakefile", private=False, before_sha256=TEXT)
        with pytest.raises(ValidationError):
            type(changes[0])(path="targets.json", private=True)
        with pytest.raises(ValidationError):
            type(changes[0])(path=None, private=False)
