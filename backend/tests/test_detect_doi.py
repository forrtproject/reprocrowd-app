"""DOI detection in local paper files (PDF metadata + opening pages, DOCX, Markdown) and API endpoint."""
from __future__ import annotations

from pathlib import Path

import docx
import pytest
from pypdf import PdfWriter

from reprocrowd.config import settings
from reprocrowd.identifiers import detect_doi, extract_doi_from_text
from test_api import problem


def _make_pdf(path: Path, *, meta: dict[str, str] | None = None, text: str | None = None) -> Path:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    if text:
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        esc = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 72 720 Td ({esc}) Tj ET".encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    if meta:
        writer.add_metadata(meta)
    with path.open("wb") as f:
        writer.write(f)
    return path


@pytest.mark.parametrize("text,expected", [
    ("Published online: https://doi.org/10.1037/pspi0000438.", "10.1037/pspi0000438"),
    ("Scheme-less: doi.org/10.1037/pspi0000438.", "10.1037/pspi0000438"),
    ("Cite as (doi: 10.1177/0956797620912345).", "10.1177/0956797620912345"),
    ("Legacy Wiley: 10.1002/(SICI)1097-0266(200001)21:1<1::AID-SMJ75>3.0.CO;2-N.", "10.1002/(sici)1097-0266(200001)21:1<1::aid-smj75>3.0.co;2-n"),
    ("<dc:identifier>10.1000/xml-wrapped</dc:identifier>", "10.1000/xml-wrapped"),
    ("Mentions 10.1234/bare first, then https://doi.org/10.5678/explicit.", "10.5678/explicit"),
    ("No identifier here at all.", None),
])
def test_extract_doi_from_text(text, expected):
    assert extract_doi_from_text(text) == expected


def test_detect_doi_pdf_docx_md(tmp_path):
    pdf_meta = _make_pdf(tmp_path / "meta.pdf", meta={"/doi": "10.1037/META001"}, text="Body with 10.9999/other")
    assert detect_doi(pdf_meta) == ("10.1037/meta001", "pdf_metadata")

    pdf_subject_vs_page = _make_pdf(tmp_path / "subj.pdf", meta={"/Subject": "Cites 10.9999/cited"}, text="Article doi.org/10.1037/paper001")
    assert detect_doi(pdf_subject_vs_page) == ("10.1037/paper001", "text")

    pdf_subject_fallback = _make_pdf(tmp_path / "subj_only.pdf", meta={"/Subject": "doi:10.1037/fallback001"}, text="Scanned or bare text")
    assert detect_doi(pdf_subject_fallback) == ("10.1037/fallback001", "pdf_metadata")

    pdf_text = _make_pdf(tmp_path / "text.pdf", text="Article DOI: https://doi.org/10.1371/journal.pone.0123456.")
    assert detect_doi(pdf_text) == ("10.1371/journal.pone.0123456", "text")

    pdf_none = _make_pdf(tmp_path / "draft.pdf", text="Unpublished manuscript draft")
    assert detect_doi(pdf_none) == (None, None)

    doc_path = tmp_path / "paper.docx"
    d = docx.Document()
    d.add_paragraph("My Study")
    d.add_paragraph("https://doi.org/10.1093/esr/jcad070")
    d.save(str(doc_path))
    assert detect_doi(doc_path) == ("10.1093/esr/jcad070", "text")

    md_path = tmp_path / "paper.md"
    md_path.write_text("# Title\n\nDOI: 10.1000/test-md-1\n", encoding="utf-8")
    assert detect_doi(md_path) == ("10.1000/test-md-1", "text")


def test_detect_doi_endpoint(client, tmp_path):
    pdf = _make_pdf(tmp_path / "article.pdf", text="https://doi.org/10.1093/esr/jcad070")
    r = client.post("/v1/fulltexts:detect-doi", json={"path": str(pdf)})
    assert r.status_code == 200 and r.json() == {"doi": "10.1093/esr/jcad070", "source": "text"}

    draft = _make_pdf(tmp_path / "draft.pdf", text="No DOI here")
    r2 = client.post("/v1/fulltexts:detect-doi", json={"path": str(draft)})
    assert r2.status_code == 200 and r2.json() == {"doi": None, "source": None}

    problem(client.post("/v1/fulltexts:detect-doi", json={"path": str(tmp_path / "missing.pdf")}), 400, "not_a_file")

    outside = tmp_path / "outside.pdf"
    _make_pdf(outside, text="10.1000/secret")
    settings().allowed_roots = [tmp_path / "only-here"]
    problem(client.post("/v1/fulltexts:detect-doi", json={"path": str(outside)}), 403, "path_not_allowed")
