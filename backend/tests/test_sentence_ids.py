"""Sentence-level output of the JATS parser (#5): IDs, section context and element type, against a sample output.

``fixtures/sentences.jats.xml`` is a synthetic article tagged like PMC open-access XML. ``fixtures/sentences.document.json``
is the document the parser makes from it, committed as the sample output. After an intended parser change, regenerate it
with ``REPROCROWD_UPDATE_SAMPLES=1 uv run --project backend pytest backend/tests/test_sentence_ids.py`` and review the diff.

The tests pin current behaviour. The ``xfail(strict=True)`` tests record known gaps (#4 owns the segmentation and ID
policy); fixing one makes its test pass, which fails the run until the marker is removed.
"""
from __future__ import annotations

import json
import os
import re

import pytest

from reprocrowd import formats
from reprocrowd.formats.builder import build_document
from reprocrowd.package import dump_json
from reprocrowd.schemas.document import Document, DocumentSource

from conftest import FIXTURES

XML = FIXTURES / "sentences.jats.xml"
SAMPLE = FIXTURES / "sentences.document.json"
ID = re.compile(r"^(?:sec\d+\.p\d+|fig\d+|tab\d+)\.s\d+$")


def parse() -> Document:
    fmt, report = formats.check(XML)
    assert fmt.name == "jats" and report.passed, report.problems
    return build_document(fmt.parse(XML), DocumentSource(method="parse", format="jats", fulltexts=["paper"]))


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


def test_parsing_is_deterministic():
    assert dump_json(parse()) == dump_json(parse())


def test_ids_are_unique_well_formed_and_nested():
    rows = sentences(parse())
    assert {r["element"] for r in rows} == {"paragraph", "figure", "table"}
    ids = [r["id"] for r in rows]
    assert len(ids) == len(set(ids))
    assert all(ID.match(i) for i in ids), [i for i in ids if not ID.match(i)]
    for r in rows:  # an ID says where its sentence is
        container = r.get("paragraph") or r["float"]
        assert r["id"].startswith(container + ".s")
        if r["element"] == "paragraph":
            assert r["paragraph"].startswith(r["section"] + ".p")


def test_section_context_and_element_type():
    d = parse()
    by_id = {r["id"]: r for r in sentences(d)}
    assert {k: by_id["sec5.p1.s1"][k] for k in ("element", "section", "title")} == {
        "element": "paragraph", "section": "sec5", "title": "Participants"}
    assert [(s.id, s.title, s.level) for s in d.sections if s.id in {"sec4", "sec5", "sec6"}] == [
        ("sec4", "Methods", 1), ("sec5", "Participants", 2), ("sec6", "Analysis", 2)]
    # floats inside a paragraph belong to that paragraph's section, and the text around them stays one paragraph
    assert by_id["fig1.s2"] == {"id": "fig1.s2", "text": "Error bars are 95% CIs.", "element": "figure",
                                "section": "sec6", "title": "Analysis", "float": "fig1"}
    assert [r["text"] for r in by_id.values() if r.get("paragraph") == "sec6.p1"] == [
        "We fitted the model in Eq 1.", "Effects were tested at α = .05."]
    assert by_id["tab1.s1"]["element"] == "table" and by_id["tab1.s1"]["section"] == "sec7"
    # a float in <floats-group> has no section
    assert by_id["fig2.s1"]["section"] is None and by_id["fig2.s1"]["element"] == "figure"


def test_segmentation_keeps_scholarly_abbreviations_and_statistics_together():
    texts = [r["text"] for r in sentences(parse())]
    for s in ["Smith et al. (2020) reported a small effect [1, 2].",
              "We test it again, i.e. with more participants, as in Fig. 2 of their report.",
              "Accuracy was high (M = 0.91, SD = 0.04).", "The effect was reliable, t(118) = 2.31, p = .023 (see Table 1).",
              "It was larger than in Study 1 vs. Study 2."]:
        assert s in texts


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
