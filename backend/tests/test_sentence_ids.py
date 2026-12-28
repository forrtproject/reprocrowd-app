"""Sentence-level output of the JATS parser (#5): IDs, section context and element type, against a sample output.

``fixtures/sentences.jats.xml`` is a synthetic article tagged like PMC open-access XML. ``fixtures/sentences.document.json``
is the document the parser makes from it, committed as the sample output. After an intended parser change, regenerate it
with ``REPROCROWD_UPDATE_SAMPLES=1 uv run --project backend pytest backend/tests/test_sentence_ids.py`` and review the diff.

The tests pin current behaviour. The ``xfail(strict=True)`` tests record known gaps (#4 owns the segmentation and ID
policy); fixing one makes its test pass, which fails the run until the marker is removed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

import pytest

from reprocrowd import formats
from reprocrowd.formats.builder import build_document
from reprocrowd.package import dump_json
from reprocrowd.schemas.document import Document, DocumentSource

from conftest import FIXTURES

XML = FIXTURES / "sentences.jats.xml"
SAMPLE = FIXTURES / "sentences.document.json"
ID = re.compile(r"^(?:sec\d+\.p\d+|fig\d+|tab\d+)\.s\d+$")


def parse(path: Path = XML) -> Document:
    fmt, report = formats.check(path)
    assert fmt is not None and fmt.name == "jats" and report.passed, report.problems
    return build_document(fmt.parse(path), DocumentSource(method="parse", format="jats", fulltexts=["paper"]))


def sentences(d: Document) -> list[dict]:
    """Every sentence with its context: element type, section ID and title, and the float it belongs to."""
    titles = {s.id: s.title for s in d.sections}
    out = [{"id": t.id, "text": t.text, "element": "paragraph", "section": s.id, "title": s.title, "paragraph": p.id}
           for s in d.sections for p in s.paragraphs for t in p.sentences]
    for kind, floats in (("figure", d.figures), ("table", d.tables)):
        out += [{"id": t.id, "text": t.text, "element": kind, "section": f.section, "title": titles.get(f.section), "float": f.id}
                for f in floats for t in f.caption]
    return out


def test_sample_output_matches():
    data = dump_json(parse())
    if os.environ.get("REPROCROWD_UPDATE_SAMPLES") == "1" and not os.environ.get("CI"):
        SAMPLE.write_bytes(data)
    sample = SAMPLE.read_text(encoding="utf-8")  # text mode, so a CRLF checkout compares equal
    assert data.decode("utf-8") == sample, "parser output changed: regenerate the sample (see module docstring) and review the diff"
    Document.model_validate(json.loads(sample))


def check_ids(rows: list[dict]):
    assert {r["element"] for r in rows} == {"paragraph", "figure", "table"}
    ids = [r["id"] for r in rows]
    assert len(ids) == len(set(ids))
    assert all(ID.match(i) for i in ids), [i for i in ids if not ID.match(i)]
    for r in rows:  # an ID says where its sentence is
        container = r.get("paragraph") or r["float"]
        assert r["id"].startswith(container + ".s")
        if r["element"] == "paragraph":
            assert r["paragraph"].startswith(r["section"] + ".p")


def test_ids_are_unique_well_formed_and_nested():
    check_ids(sentences(parse()))


def test_vieira_candidate():
    """Vieira et al. (2023), doi:10.1371/journal.pone.0287404 (CC BY 4.0). See docs/research/candidate-papers.md."""
    path = os.environ.get("REPROCROWD_VIEIRA_JATS")
    if not path:
        pytest.skip("set REPROCROWD_VIEIRA_JATS to check the real article")
    xml = Path(path)
    assert hashlib.sha256(xml.read_bytes()).hexdigest() == "ca0774e44e7b779ad6524619f88c104d61ca5fa59ed52fc70f1bc317932de9c0", (
        "Different source bytes. Check the PLOS version before comparing sentence IDs."
    )
    doc = parse(xml)
    rows = sentences(doc)
    check_ids(rows)
    assert (len(doc.sections), len(doc.figures), len(doc.tables)) == (25, 6, 4)
    by_id = {r["id"]: r for r in rows}
    for sid, section, title, element, start in [
        ("sec1.p1.s1", "sec1", "Abstract", "paragraph", "Behavioral change"),
        ("sec8.p1.s2", "sec8", "Participants", "paragraph", "We recruited 937"),
        ("sec20.p4.s1", "sec20", "Moderation analysis", "paragraph", "Table 4 contains"),
        ("tab4.s1", "sec20", "Moderation analysis", "table", "Regression model results"),
        ("fig6.s3", "sec20", "Moderation analysis", "figure", "The vertical lines"),
        ("sec25.p1.s6", "sec25", "Conclusions", "paragraph", "Finally, driving"),
    ]:
        row = by_id[sid]
        assert (row["section"], row["title"], row["element"]) == (section, title, element)
        assert row["text"].startswith(start), sid


def test_non_prose_elements():
    d = parse()
    texts = [r["text"] for r in sentences(d)]
    # list items and boxed text are paragraphs of their section; a display formula is one "sentence" of flattened MathML
    participants = next(s for s in d.sections if s.title == "Participants")
    assert [[t.text for t in p.sentences] for p in participants.paragraphs[1:]] == [
        ["one failed the attention check;"], ["one did not finish."]]
    assert "Box text is read as a paragraph of its section." in texts
    assert "(1)y=a+bx" in texts
    # references, footnotes and table footnotes are not sentences; acknowledgements and appendices are
    assert not any("Smith J." in t or "Footnote" in t or "Differs from control" in t for t in texts)
    assert "We thank the participants." in texts and "Full item wording is available online." in texts
    # table cells stay rows, not sentences
    assert d.tables[0].rows == [["Group", "M", "SD"], ["Control", "0.88", "0.05"], ["Treatment", "0.93a", "0.03"]]


@pytest.mark.xfail(strict=True, reason="a caption's <title> and <p> are joined without a space")
def test_gap_caption_title_kept_apart_from_caption_text():
    assert parse().figures[0].caption[0].text == "Design."


@pytest.mark.xfail(strict=True, reason="sections of a structured abstract become top-level sections; 'Abstract' is lost")
def test_gap_structured_abstract_keeps_its_context():
    assert parse().sections[0].title == "Abstract"
