"""TEI (as produced by GROBID): mapping onto the document schema."""
from __future__ import annotations

import hashlib
import math
from pathlib import Path

from pydantic import ValidationError

from .. import identifiers
from ..schemas.common import Box
from .base import Format, Header, Located
from .segment import clean
from .tables import tei_grid
from .xmlmap import FloatRule, Region, XmlMapping, check_with_mapping, load, parse_with_mapping, root_name, text_of


def grobid_coords(el) -> list[Box] | None:
    """GROBID coords attribute: "page,x,y,w,h;page,x,y,w,h", origin top-left."""
    boxes = []
    for part in (el.get("coords") or "").split(";"):
        try:
            p, x, y, w, h = (float(v) for v in part.split(","))
            if not all(math.isfinite(v) for v in (p, x, y, w, h)) or p < 1:
                continue
            boxes.append(Box(page=int(p), x0=x, y0=y, x1=x + w, y1=y + h, origin="top"))
        except (ValueError, OverflowError, ValidationError):
            continue
    return boxes or None


def _is_table(el) -> bool:
    return el.tag == "figure" and el.get("type") == "table"


def locate(path: Path) -> list[Located]:
    """<figure> elements with a <graphic> that has coordinates, and tables. GROBID also emits <figure> elements without
    a graphic, with coordinates on running text (e.g. a paragraph quoting the caption), so `coords` alone proves nothing."""
    out = []
    for el in load(path).iter("figure"):
        boxes = grobid_coords(el)
        caption = " ".join(text_of(c) for c in el if c.tag == "figDesc")
        if _is_table(el):
            if boxes:
                out.append(Located("table", caption, boxes))
            continue
        graphics = [b for g in el.iter("graphic") for b in grobid_coords(g) or []]
        if graphics:  # the figure's own boxes add its caption; keep those on the graphic's page
            out.append(Located("figure", caption, graphics + [b for b in boxes or [] if b.page == graphics[0].page]))
    return out


def made_from(path: Path, pdf: Path) -> bool | None:
    """GROBID records the MD5 of the PDF it processed."""
    idno = load(path).xpath(".//teiHeader//idno[@type='MD5']")
    if not idno or not (idno[0].text or "").strip():
        return None
    return idno[0].text.strip().lower() == hashlib.md5(pdf.read_bytes()).hexdigest()


MAPPING = XmlMapping(
    roots=("TEI", "teiCorpus"),
    title=".//teiHeader/fileDesc/titleStmt/title",
    regions=(
        Region(".//teiHeader/profileDesc/abstract", "Abstract"),
        Region(".//text/body", ""),
        Region(".//text/back", ""),
    ),
    section=frozenset({"div"}),  # <div> with a <head> title; nested divs are subsections
    heading="head",
    paragraph=frozenset({"p", "formula"}),
    sentence="s",  # GROBID with segmentSentences=1 wraps sentences in <s>
    figure=FloatRule(match=lambda el: el.tag == "figure" and not _is_table(el), label=("head", "label"), caption=("figDesc",)),
    table=FloatRule(match=_is_table, label=("head", "label"), caption=("figDesc",), grid=tei_grid, default_label="Table"),
    skip=lambda el: el.tag in {"listBibl", "note"} or el.get("type") == "references",
    boxes=grobid_coords,
    required=(".//text/body", ".//abstract"),
)

_AUTHOR_SKIP = frozenset({"affiliation", "email", "idno", "note"})


def header(path: Path) -> Header:
    """Article DOIs and author names from the document's teiHeader (not cited works or multi-article corpora)."""
    root = load(path)
    if root.tag == "TEI":
        headers = root.xpath("./teiHeader")
    elif root.tag == "teiCorpus":
        children = root.xpath("./TEI")
        if len(children) != 1:
            return Header()
        headers = [*root.xpath("./teiHeader"), *children[0].xpath("./teiHeader")]
    else:
        return Header()
    dois = [d for h in headers for el in h.xpath(".//idno")
            if (el.get("type") or "").lower() == "doi" and (d := identifiers.extract_doi_from_text(text_of(el)))]
    authors: list[str] = []
    for h in headers:
        for el in h.xpath(".//author"):
            names = [t for s in el.xpath(".//surname") if (t := text_of(s))]
            if not names:
                names = [t for s in el.xpath(".//persName | .//orgName") if (t := text_of(s))]
            if not names:
                parts = [el.text or ""]
                for c in el:
                    if isinstance(c.tag, str) and c.tag not in _AUTHOR_SKIP:
                        parts.append(text_of(c))
                    if c.tail:
                        parts.append(c.tail)
                if t := clean(" ".join(parts)):
                    names = [t]
            authors.extend(names)
    return Header(dois=dois, authors=authors)


FORMAT = Format(
    name="tei",
    description="TEI XML (e.g. GROBID full-text output)",
    extension=".tei.xml",
    frictionless_format="xml",
    mediatype="application/tei+xml",
    resource_type="file",
    sniff=lambda head: root_name(head) in MAPPING.roots,
    check=lambda path: check_with_mapping(path, MAPPING),
    parse=lambda path: parse_with_mapping(path, MAPPING),
    locate=locate,
    made_from=made_from,
    header=header,
)

