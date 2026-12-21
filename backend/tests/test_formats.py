from pathlib import Path

from reprocrowd import formats
from reprocrowd.formats.builder import build_document
from reprocrowd.formats.segment import split_sentences
from reprocrowd.schemas.document import DocumentSource

from conftest import FIXTURES


def parse(name: str):
    fmt, report = formats.check(FIXTURES / name)
    assert report.passed, report.problems
    return build_document(fmt.parse(FIXTURES / name), DocumentSource(method="parse", format=fmt.name, fulltexts=["ft"]))


def test_tei():
    d = parse("paper.tei.xml")
    assert d.title == "A Test Paper"
    assert [(s.id, s.title, s.level) for s in d.sections] == [("sec1", "Abstract", 1), ("sec2", "Methods", 1), ("sec3", "Results", 1)]
    s = d.sections[1].paragraphs[0].sentences[0]
    assert (s.id, s.text) == ("sec2.p1.s1", "We ran a t-test on 40 participants.")
    assert s.boxes[0].page == 1 and s.boxes[0].x1 == 110
    assert [(f.id, f.label, f.section) for f in d.figures] == [("fig1", "Figure 1", "sec3")]
    t = d.tables[0]
    assert (t.id, t.label, t.section, t.rows) == ("tab1", "Table 1", "sec3", [["Group", "M"], ["A", "512.4"]])
    assert t.caption[0].id == "tab1.s1"


def test_jats_floats_inside_paragraphs_and_nesting():
    d = parse("paper.jats.xml")
    assert [(s.title, s.level) for s in d.sections] == [("Abstract", 1), ("Methods", 1), ("Sub", 2)]
    methods = [s.text for s in d.sections[1].paragraphs[0].sentences]
    assert methods == ["We ran a t-test on 40 participants (see Fig. 1).", "Data were cleaned first.", "Then we analysed them."]
    assert d.figures[0].section == "sec2" and d.figures[0].caption[0].text == "Reaction times."
    assert d.tables[0].section == "sec2" and d.tables[0].rows == [["Group", "M"], ["A", "512.4"]]
    assert [s.text for s in d.sections[2].paragraphs[0].sentences] == ["Nested text, e.g. here.", "Second sentence."]


def test_docling():
    d = parse("paper.docling.json")
    assert d.title == "A Test Paper"
    assert [s.title for s in d.sections] == ["Methods"]
    assert [[s.text for s in p.sentences] for p in d.sections[0].paragraphs] == [["We ran a test.", "It worked."], ["First item."]]
    assert d.sections[0].paragraphs[0].boxes[0].origin == "bottom"
    assert d.tables[0].label == "Table 1" and d.tables[0].rows[1] == ["A", "512.4"]


def test_docling_skips_icons(tmp_path: Path):
    """A captionless picture under an inch on both sides (an ORCID icon) isn't a figure; a larger one is."""
    import json

    doc = json.loads((FIXTURES / "paper.docling.json").read_text(encoding="utf-8"))
    box = lambda w, h: [{"page_no": 1, "bbox": {"l": 100, "t": 500 + h, "r": 100 + w, "b": 500, "coord_origin": "BOTTOMLEFT"}}]
    doc["pictures"] = [{"self_ref": "#/pictures/0", "label": "picture", "captions": [], "children": [], "prov": box(10, 10)},
                       {"self_ref": "#/pictures/1", "label": "picture", "captions": [], "children": [], "prov": box(400, 300)}]
    doc["body"]["children"] += [{"$ref": "#/pictures/0"}, {"$ref": "#/pictures/1"}]
    (tmp_path / "p.docling.json").write_text(json.dumps(doc), encoding="utf-8")
    fmt = formats.BY_NAME["docling"]
    d = build_document(fmt.parse(tmp_path / "p.docling.json"), DocumentSource(method="parse", format="docling", fulltexts=["ft"]))
    assert [f.boxes[0].x1 - f.boxes[0].x0 for f in d.figures] == [400]


def test_docling_unlinked_captions(tmp_path: Path):
    """Docling doesn't always link a caption to its figure: one that starts like a caption joins the nearest float on
    its page; a line of body text labelled caption ("Figure 4).") stays text. Either way its numbers are kept."""
    import json

    doc = json.loads((FIXTURES / "paper.docling.json").read_text(encoding="utf-8"))
    prov = lambda page, y: [{"page_no": page, "bbox": {"l": 100, "t": y + 20, "r": 400, "b": y, "coord_origin": "BOTTOMLEFT"}}]
    n = len(doc["texts"])
    doc["texts"] += [
        {"self_ref": f"#/texts/{n}", "label": "caption", "text": "Figure 2 Variance components.", "prov": prov(2, 700)},
        {"self_ref": f"#/texts/{n + 1}", "label": "caption", "text": "Note. Bars show 95% intervals; .50 is chance.", "prov": prov(2, 300)},
        {"self_ref": f"#/texts/{n + 2}", "label": "caption", "text": "Figure 4).", "prov": prov(2, 200)},
        {"self_ref": f"#/texts/{n + 3}", "label": "caption", "text": "Table 9 Nothing on this page takes it.", "prov": prov(3, 500)},
    ]
    doc["pictures"] = [{"self_ref": "#/pictures/0", "label": "picture", "captions": [], "children": [],
                        "prov": [{"page_no": 2, "bbox": {"l": 80, "t": 680, "r": 500, "b": 320, "coord_origin": "BOTTOMLEFT"}}]}]
    doc["body"]["children"] += [{"$ref": f"#/texts/{n}"}, {"$ref": "#/pictures/0"}, *({"$ref": f"#/texts/{n + i}"} for i in (1, 2, 3))]
    (tmp_path / "p.docling.json").write_text(json.dumps(doc), encoding="utf-8")
    fmt = formats.BY_NAME["docling"]
    d = build_document(fmt.parse(tmp_path / "p.docling.json"), DocumentSource(method="parse", format="docling", fulltexts=["ft"]))
    fig = d.figures[0]
    assert fig.label == "Figure 2"
    assert " ".join(c.text for c in fig.caption) == "Figure 2 Variance components. Note. Bars show 95% intervals; .50 is chance."
    body = [x.text for sec in d.sections for p in sec.paragraphs for x in p.sentences]
    assert "Figure 4)." in body and "Table 9 Nothing on this page takes it." in body
    assert [loc.caption for loc in fmt.locate(tmp_path / "p.docling.json") if loc.kind == "figure"] == [
        "Figure 2 Variance components. Note. Bars show 95% intervals; .50 is chance."]


def test_docling_footnotes_and_columns(tmp_path: Path):
    """A table's linked footnote is part of its caption (its numbers kept, once). An unlinked caption goes to the float
    in its own column, not one in the other column that is vertically closer. "Figure 2b)." in text is no caption."""
    import json

    doc = json.loads((FIXTURES / "paper.docling.json").read_text(encoding="utf-8"))
    box = lambda page, l, b, r, t: [{"page_no": page, "bbox": {"l": l, "t": t, "r": r, "b": b, "coord_origin": "BOTTOMLEFT"}}]
    n = len(doc["texts"])
    doc["texts"] += [
        {"self_ref": f"#/texts/{n}", "label": "footnote", "text": "Note. N = 97 participants.", "prov": box(2, 50, 380, 290, 395),
         "parent": {"$ref": "#/tables/0"}},
        {"self_ref": f"#/texts/{n + 1}", "label": "caption", "text": "Table 1 Descriptives.", "prov": box(2, 50, 610, 290, 625)},
        {"self_ref": f"#/texts/{n + 2}", "label": "caption", "text": "Figure 2b).", "prov": box(2, 50, 200, 290, 215)},
    ]
    doc["tables"] = [{"self_ref": "#/tables/0", "label": "table", "captions": [], "footnotes": [{"$ref": f"#/texts/{n}"}],
                      "children": [{"$ref": f"#/texts/{n}"}], "prov": box(2, 50, 400, 290, 600),
                      "data": {"num_rows": 1, "num_cols": 2, "table_cells": [
                          {"text": "M", "start_row_offset_idx": 0, "start_col_offset_idx": 0},
                          {"text": "3.2", "start_row_offset_idx": 0, "start_col_offset_idx": 1}]}}]
    # a right-column figure whose middle is vertically nearer the left-column table caption than the table's is
    doc["pictures"] = [{"self_ref": "#/pictures/0", "label": "picture", "captions": [], "children": [],
                        "prov": box(2, 320, 560, 560, 680)}]
    assert {"$ref": "#/tables/0"} in doc["body"]["children"]  # the fixture's table, replaced above
    doc["body"]["children"] += [{"$ref": f"#/texts/{n + 1}"}, {"$ref": "#/pictures/0"}, {"$ref": f"#/texts/{n + 2}"}]
    (tmp_path / "p.docling.json").write_text(json.dumps(doc), encoding="utf-8")
    d = build_document(formats.BY_NAME["docling"].parse(tmp_path / "p.docling.json"), DocumentSource(method="parse", format="docling", fulltexts=["ft"]))
    assert len(d.tables) == 1
    table = d.tables[0]
    assert table.label == "Table 1"
    assert " ".join(c.text for c in table.caption) == "Table 1 Descriptives. Note. N = 97 participants."
    body = [x.text for sec in d.sections for p in sec.paragraphs for x in p.sentences]
    assert "Figure 2b)." in body and not any("N = 97" in t for t in body)


def test_pdf_check():
    fmt, report = formats.check(FIXTURES / "paper.pdf")
    assert fmt.name == "pdf" and report.passed and fmt.parse is not None
    assert "1 page(s)" in report.notes


def test_pdf_check_pages_without_text(tmp_path: Path):
    """Pages without a text layer (scans) are listed: a plain-text parse loses them."""
    text = b"BT /F1 12 Tf 72 700 Td (We tested 40 participants.) Tj ET"
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 5 0 R /Resources << /Font << /F1 6 0 R >> >> >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",  # a page with no text: a scan, say
            b"<< /Length %d >>\nstream\n%s\nendstream" % (len(text), text), b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (i, o)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    (tmp_path / "mixed.pdf").write_bytes(bytes(out))
    fmt, report = formats.check(tmp_path / "mixed.pdf")
    assert report.passed and "no text layer on page(s) 2 (scanned?)" in report.notes


def test_markdown(tmp_path: Path):
    p = tmp_path / "paper.md"
    p.write_text("# A Test Paper\n\n## Methods\n\nWe ran a t-test on 40 participants. Data were cleaned first.\n\n## Results\n\nIt was significant.\n", encoding="utf-8")
    fmt, report = formats.check(p, p.name)
    assert report.passed, report.problems
    d = build_document(fmt.parse(p), DocumentSource(method="parse", format=fmt.name, fulltexts=["ft"]))
    assert d.title == "A Test Paper"
    assert [s.title for s in d.sections] == ["Methods", "Results"]
    assert [s.text for s in d.sections[0].paragraphs[0].sentences] == ["We ran a t-test on 40 participants.", "Data were cleaned first."]


def test_markdown_extension_alias(tmp_path: Path):
    """A .markdown file is Markdown by its name, even plain prose without Markdown syntax."""
    for name in ("paper.markdown", "PAPER.MARKDOWN"):
        p = tmp_path / name
        p.write_text("A Test Paper\n\nWe ran a t-test on 40 participants. Data were cleaned first.\n", encoding="utf-8")
        assert formats.detect(p) is None  # nothing to sniff
        fmt, report = formats.check(p, p.name)
        assert fmt.name == "md" and fmt.extension == ".md" and report.passed, report.problems
        d = build_document(fmt.parse(p), DocumentSource(method="parse", format=fmt.name, fulltexts=["ft"]))
        assert [s.text for par in d.sections[0].paragraphs for s in par.sentences][-2:] == [
            "We ran a t-test on 40 participants.", "Data were cleaned first."]

def test_docx(tmp_path: Path):
    import docx

    d = docx.Document()
    d.add_heading("A Test Paper", 0)
    d.add_heading("Methods", level=1)
    d.add_paragraph("We ran a t-test on 40 participants. Data were cleaned first.")
    d.add_heading("Results", level=1)
    d.add_paragraph("It was significant.")
    p = tmp_path / "paper.docx"
    d.save(str(p))
    fmt, report = formats.check(p, p.name)
    assert report.passed, report.problems
    doc = build_document(fmt.parse(p), DocumentSource(method="parse", format=fmt.name, fulltexts=["ft"]))
    assert doc.title == "A Test Paper"
    assert [s.title for s in doc.sections] == ["Methods", "Results"]
    # without a Title style, the first Heading 1 stays a section
    d2 = docx.Document()
    d2.add_heading("Introduction", level=1)
    d2.add_paragraph("Some text.")
    d2.save(str(p))
    assert [s.title for s in fmt.parse(p).sections] == ["Introduction"]
    assert [s.text for s in doc.sections[0].paragraphs[0].sentences] == ["We ran a t-test on 40 participants.", "Data were cleaned first."]


def _text_pdf(pages: list[str]) -> bytes:
    """A minimal PDF with one line of Helvetica text per page."""
    n = len(pages)
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % (4 + 2 * i) for i in range(n)) + b"] /Count %d >>" % n,
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i, text in enumerate(pages):
        stream = b"BT /F1 12 Tf 72 720 Td (" + text.encode() + b") Tj ET"
        objs.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (5 + 2 * i))
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % off for off in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def test_pdf_parse(tmp_path: Path):
    p = tmp_path / "paper.pdf"
    p.write_bytes(_text_pdf(["We ran a t-test on 40 participants.", "The effect was significant."]))
    fmt, report = formats.check(p, p.name)
    assert report.passed, report.problems
    out = build_document(fmt.parse(p), DocumentSource(method="parse", format=fmt.name, fulltexts=["ft"]))
    sents = [s.text for sec in out.sections for para in sec.paragraphs for s in para.sentences]
    assert "We ran a t-test on 40 participants." in sents
    assert "The effect was significant." in sents


def test_rejects(tmp_path: Path):
    cases = {
        "broken.xml": b"<TEI><text><body><p>unclosed</body></TEI>",
        "other.xml": b"<html><body>hi</body></html>",
        "fake.pdf": b"%PDF-1.4\nthis is not a pdf",
        "notdocling.json": b'{"schema_name": "DoclingDocument", "texts": []}',
        "empty.xml": b'<TEI xmlns="http://www.tei-c.org/ns/1.0"><teiHeader/></TEI>',
    }
    for name, data in cases.items():
        p = tmp_path / name
        p.write_bytes(data)
        _, report = formats.check(p)
        assert not report.passed, name


def test_xml_entities_not_resolved(tmp_path: Path):
    p = tmp_path / "xxe.xml"
    p.write_text('<?xml version="1.0"?><!DOCTYPE TEI [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
                 '<TEI><text><body><div><head>H</head><p>&x; text.</p></div></body></text></TEI>')
    fmt, report = formats.check(p)
    if report.passed:
        draft = fmt.parse(p)
        assert "root:" not in str(draft.model_dump())


def test_segmenter():
    assert split_sentences("See Fig. 2 for details. The mean was 3.5 (SD = 1.2). Next one!") == [
        "See Fig. 2 for details.", "The mean was 3.5 (SD = 1.2).", "Next one!"]
    assert split_sentences("Smith et al. found it. Then we did.") == ["Smith et al. found it.", "Then we did."]


def test_jats_header(tmp_path: Path):
    p = tmp_path / "article.jats.xml"
    p.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<article xmlns:xlink="http://www.w3.org/1999/xlink">'
        "<front><article-meta>"
        '<article-id pub-id-type="pmid">123456</article-id>'
        '<article-id pub-id-type="doi">10.1371/journal.pbio.1002106</article-id>'
        '<article-id pub-id-type="DOI">https://doi.org/10.1371/journal.pbio.1002106.alt</article-id>'
        "<contrib-group>"
        '<contrib contrib-type="author"><name><surname>Head</surname><given-names>Megan L.</given-names></name></contrib>'
        '<contrib><string-name>Jane Doe</string-name></contrib>'
        '<contrib contrib-type="author"><collab>Open Science Consortium</collab></contrib>'
        '<contrib contrib-type="editor"><name><surname>EditorName</surname></name></contrib>'
        "</contrib-group>"
        "<title-group><article-title>Main Article</article-title></title-group>"
        "<abstract><p>Results here.</p></abstract>"
        "</article-meta></front>"
        "<body><sec><title>Intro</title><p>Text.</p></sec></body>"
        "<back><ref-list><ref><element-citation>"
        '<person-group><name><surname>CitedAuthor</surname></name></person-group>'
        '<pub-id pub-id-type="doi">10.9999/cited.1</pub-id>'
        "</element-citation></ref></ref-list></back>"
        "<sub-article><front-stub>"
        '<article-id pub-id-type="doi">10.9999/subarticle.1</article-id>'
        '<contrib-group><contrib contrib-type="author"><name><surname>SubAuthor</surname></name></contrib></contrib-group>'
        "</front-stub></sub-article>"
        "</article>",
        encoding="utf-8",
    )
    h = formats.BY_NAME["jats"].header(p)
    assert h.dois == ["10.1371/journal.pbio.1002106", "10.1371/journal.pbio.1002106.alt"]
    assert h.authors == ["Head", "Jane Doe", "Open Science Consortium"]


def test_tei_header(tmp_path: Path):
    p = tmp_path / "article.tei.xml"
    p.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<TEI xmlns="http://www.tei-c.org/ns/1.0">'
        "<teiHeader><fileDesc>"
        "<titleStmt><title>Main Article</title></titleStmt>"
        "<sourceDesc><biblStruct><analytic>"
        '<author><persName><forename>Megan</forename><surname>Head</surname></persName></author>'
        '<author><orgName>Repro Group</orgName></author>'
        '<author>Direct Author<affiliation>Some Dept</affiliation><email>a@b.org</email><idno type="ORCID">0000</idno></author>'
        '<idno type="MD5">deadbeef</idno>'
        '<idno type="doi">10.1371/journal.pbio.1002106</idno>'
        '<idno type="DOI">doi:10.1371/journal.pbio.1002106.v2</idno>'
        "</analytic></biblStruct></sourceDesc>"
        "</fileDesc></teiHeader>"
        "<text><body><div><head>Intro</head><p>Text.</p></div></body>"
        '<back><div type="references"><listBibl><biblStruct><analytic>'
        '<author><persName><surname>CitedAuthor</surname></persName></author>'
        '<idno type="DOI">10.9999/cited.2</idno>'
        "</analytic></biblStruct></listBibl></div></back>"
        "</text></TEI>",
        encoding="utf-8",
    )
    h = formats.BY_NAME["tei"].header(p)
    assert h.dois == ["10.1371/journal.pbio.1002106", "10.1371/journal.pbio.1002106.v2"]
    assert h.authors == ["Head", "Repro Group", "Direct Author"]

    one = tmp_path / "single.tei.xml"
    one.write_text(
        '<teiCorpus xmlns="http://www.tei-c.org/ns/1.0">'
        "<TEI><teiHeader><fileDesc><sourceDesc><biblStruct><analytic>"
        '<author><persName><surname>Solo</surname></persName></author>'
        '<idno type="DOI">10.1000/solo.1</idno>'
        "</analytic></biblStruct></sourceDesc></fileDesc></teiHeader></TEI>"
        "</teiCorpus>",
        encoding="utf-8",
    )
    h_one = formats.BY_NAME["tei"].header(one)
    assert h_one.dois == ["10.1000/solo.1"] and h_one.authors == ["Solo"]

    many = tmp_path / "corpus.tei.xml"
    many.write_text(
        '<teiCorpus xmlns="http://www.tei-c.org/ns/1.0">'
        '<TEI><teiHeader><idno type="DOI">10.1000/a</idno><author><persName><surname>Alpha</surname></persName></author></teiHeader></TEI>'
        '<TEI><teiHeader><idno type="DOI">10.1000/b</idno><author><persName><surname>Beta</surname></persName></author></teiHeader></TEI>'
        "</teiCorpus>",
        encoding="utf-8",
    )
    h_many = formats.BY_NAME["tei"].header(many)
    assert h_many.dois == [] and h_many.authors == []
