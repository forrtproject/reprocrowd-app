"""Docling JSON (DoclingDocument): mapping onto the document schema.

DoclingDocument stores items in flat collections (texts, tables, pictures, groups) and the reading order
as a tree of JSON references from ``body``. Each text item has a ``label``; LABELS says what it becomes.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Literal

from ..schemas.common import Box
from ..schemas.document import DocumentDraft, DraftFigure, DraftSection, DraftTable
from .base import CheckReport, Format, Located
from .builder import paragraph_from_text, sentences_from_text
from .segment import clean

Role = Literal["title", "heading", "paragraph", "skip"]

# Docling text label → role in the document.
LABELS: dict[str, Role] = {
    "title": "title",
    "section_header": "heading",
    "text": "paragraph",
    "paragraph": "paragraph",
    "list_item": "paragraph",
    "formula": "paragraph",
    "code": "paragraph",
    "footnote": "paragraph",
    "caption": "skip",  # read through the captions of tables and pictures (_captions); kept as text if no float takes it
    "page_header": "skip",
    "page_footer": "skip",
    "reference": "skip",  # bibliography entries
}
UNKNOWN_LABEL: Role = "paragraph"


def _boxes(item: dict) -> list[Box] | None:
    out = []
    for p in item.get("prov") or []:
        if not isinstance(p, dict):
            continue
        b = p.get("bbox")
        page = p.get("page_no")
        if not isinstance(b, dict) or not isinstance(page, int) or isinstance(page, bool) or page < 1:
            continue
        try:
            l, t, r, bot = b["l"], b["t"], b["r"], b["b"]
            if (b.get("coord_origin") or "BOTTOMLEFT").upper() == "TOPLEFT":
                out.append(Box(page=page, x0=l, y0=t, x1=r, y1=bot, origin="top"))
            else:
                out.append(Box(page=page, x0=l, y0=bot, x1=r, y1=t, origin="bottom"))
        except (KeyError, TypeError, ValueError):
            continue
    return out or None


def _icon(item: dict, max_pt: float = 72) -> bool:
    """A picture under an inch on both sides: an icon or logo, not a figure."""
    boxes = _boxes(item)
    return bool(boxes) and all(abs(b.x1 - b.x0) < max_pt and abs(b.y1 - b.y0) < max_pt for b in boxes)


# A float's label at the start of a caption: "Figure 3", "Fig. 2b", "Table S1", "Table IV" (not "Figure 4)." or
# "Figure 2b)." in text: the lookahead also stops "2b)" matching as "2" followed by "b").
_LABEL_END = r"(?![)\d]|(?-i:[a-z]))"
FIGURE_LABEL = rf"(Fig(?:ure|\.)?\s*[A-Z]?\d+(?-i:[a-z])?){_LABEL_END}"
TABLE_LABEL = rf"(Table\s*(?:[A-Z]?\d+(?-i:[a-z])?|[IVXLC]+\b)){_LABEL_END}"
_FLOAT_CAPTION = re.compile(rf"\s*(?:{FIGURE_LABEL}|{TABLE_LABEL}|Note\b)", re.I)


def _ref(r: dict) -> str:
    return r.get("$ref") or r.get("cref") or ""


def _captions(doc: dict) -> tuple[dict[str, list[str]], set[str]]:
    """Caption text refs of each table and picture (by self_ref), and every text that went to a float. A float's
    caption includes its linked footnotes (a table's "Note. N = 97 …"). Docling doesn't always link a caption to its
    float (a figure's title, or its note below): an unlinked caption that starts like one ("Figure 2 …", "Note. …")
    joins the float nearest to it on its page (by the gap between their boxes, so a caption in one column doesn't go to
    a float in the other). Other unlinked captions (Docling sometimes labels a line of body text a caption) stay text,
    so no numbers are lost. Captions in reading order, then footnotes."""
    floats = [*(doc.get("tables") or []), *(doc.get("pictures") or [])]
    refs = {f.get("self_ref", ""): [_ref(r) for r in [*(f.get("captions") or []), *(f.get("footnotes") or [])]] for f in floats}
    taken = {r for rs in refs.values() for r in rs}
    order = {t.get("self_ref"): i for i, t in enumerate(doc.get("texts") or [])}

    def box(item: dict) -> tuple[int, float, float, float, float] | None:
        prov = (item.get("prov") or [None])[0]
        if not prov or not prov.get("bbox"):
            return None
        b = prov["bbox"]
        return prov["page_no"], min(b["l"], b["r"]), max(b["l"], b["r"]), min(b["t"], b["b"]), max(b["t"], b["b"])

    def gap(a: tuple, b: tuple) -> float:
        dx = max(0.0, b[1] - a[2], a[1] - b[2])
        dy = max(0.0, b[3] - a[4], a[3] - b[4])
        return (dx * dx + dy * dy) ** 0.5

    for t in doc.get("texts") or []:
        if t.get("label") != "caption" or t.get("self_ref") in taken or not (c := box(t)) or not _FLOAT_CAPTION.match(t.get("text", "")):
            continue
        near = [(gap(fb, c), f.get("self_ref", "")) for f in floats if (fb := box(f)) and fb[0] == c[0]]
        if near:
            refs[min(near)[1]].append(t["self_ref"])
            taken.add(t["self_ref"])
    notes = {_ref(r) for f in floats for r in f.get("footnotes") or []}
    for k in refs:
        refs[k].sort(key=lambda r: (r in notes, order.get(r, 0)))  # the caption, then its notes
    return refs, taken


_MAX_TABLE_ROWS = 5000
_MAX_TABLE_COLS = 1000


def _table_rows(item: dict) -> list[list[str]]:
    data = item.get("data") or {}
    if data.get("grid"):  # repeats a spanned cell in every slot it covers: keep its text in the top-left one only
        return [[clean(c.get("text", "")) if (c.get("start_row_offset_idx", i), c.get("start_col_offset_idx", j)) == (i, j) else ""
                 for j, c in enumerate(row)] for i, row in enumerate(data["grid"])]
    n_rows, n_cols = data.get("num_rows") or 0, data.get("num_cols") or 0
    if not isinstance(n_rows, int) or not isinstance(n_cols, int) or n_rows < 0 or n_cols < 0:
        raise ValueError("table dimensions must be non-negative integers")
    if n_rows > _MAX_TABLE_ROWS or n_cols > _MAX_TABLE_COLS:
        raise ValueError(f"table dimensions exceed limit ({n_rows}x{n_cols})")
    grid = [[""] * n_cols for _ in range(n_rows)]
    for c in data.get("table_cells") or []:
        r, k = c.get("start_row_offset_idx", 0), c.get("start_col_offset_idx", 0)
        if isinstance(r, int) and isinstance(k, int) and 0 <= r < n_rows and 0 <= k < n_cols:
            grid[r][k] = clean(c.get("text", ""))
    return grid


def parse(path: Path) -> DocumentDraft:
    doc = json.loads(path.read_text(encoding="utf-8"))

    def resolve(ref: dict) -> dict | None:
        if not isinstance(ref, dict):
            return None
        ptr = ref.get("$ref") or ref.get("cref") or ""
        if not isinstance(ptr, str) or not ptr.startswith("#/"):
            return None
        parts = ptr.lstrip("#/").split("/")
        node: Any = doc
        for p in parts:
            if isinstance(node, list):
                try:
                    idx = int(p)
                except ValueError:
                    return None
                if not 0 <= idx < len(node):
                    return None
                node = node[idx]
            elif isinstance(node, dict):
                node = node.get(p)
            else:
                return None
            if node is None:
                return None
        return node if isinstance(node, dict) else None

    title: str | None = None
    sections: list[DraftSection] = [DraftSection(title="", level=1)]  # text before the first heading
    loose: list[DraftFigure] = []
    captions, taken = _captions(doc)

    def caption(item: dict):
        text = " ".join(c.get("text", "") for r in captions.get(item.get("self_ref", ""), []) if (c := resolve({"$ref": r})))
        return sentences_from_text(text)

    def label(cap_text: str, pattern: str, default: str) -> str:
        m = re.match(pattern, cap_text, re.I)
        return m.group(1) if m else default

    seen: set[str] = set()

    def visit(item: dict | None):
        nonlocal title
        if item is None:
            return
        self_ref = item.get("self_ref")
        if isinstance(self_ref, str) and self_ref:
            if self_ref in seen:
                return
            seen.add(self_ref)
        collection = (self_ref or "#/body").split("/")[1]
        sec = sections[-1]
        if collection == "texts":
            role = LABELS.get(item.get("label", ""), UNKNOWN_LABEL)
            if item.get("self_ref") in taken:
                role = "skip"  # in a table's or picture's caption
            elif item.get("label") == "caption":
                role = "paragraph"  # no float on its page to take it
            text = clean(item.get("text", ""))
            if role == "skip" or not text:
                return
            if role == "title":
                title = title or text
            elif role == "heading":
                sections.append(DraftSection(title=text, level=max(1, int(item.get("level") or 1))))
            elif (p := paragraph_from_text(text, _boxes(item))) is not None:
                sec.paragraphs.append(p)
        elif collection == "tables":
            cap = caption(item)
            first = cap[0].text if cap else ""
            sec.tables.append(DraftTable(label=label(first, TABLE_LABEL, "Table"), caption=cap, rows=_table_rows(item), boxes=_boxes(item)))
            return
        elif collection == "pictures":
            cap = caption(item)
            if not cap and _icon(item):
                return  # e.g. ORCID icons next to author names
            first = cap[0].text if cap else ""
            sec.figures.append(DraftFigure(label=label(first, FIGURE_LABEL, "Figure"), caption=cap, boxes=_boxes(item)))
            return  # text inside pictures (axis labels etc.) is not body text
        for child in item.get("children") or []:
            visit(resolve(child))

    visit(doc.get("body"))
    return DocumentDraft(title=title, sections=sections, figures=loose)


def locate(path: Path) -> list[Located]:
    """Tables, and pictures with a caption: the ones without are logos and icons (or, rarely, a figure whose caption
    Docling didn't link). A table keeps its box when its caption wasn't linked."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    texts = {t.get("self_ref"): t.get("text", "") for t in doc.get("texts") or []}
    captions, _ = _captions(doc)
    out = []
    for key, kind in (("pictures", "figure"), ("tables", "table")):
        for item in doc.get(key) or []:
            caption = clean(" ".join(texts.get(r, "") for r in captions.get(item.get("self_ref", ""), [])))
            boxes = _boxes(item)
            if boxes and (caption or kind == "table"):
                out.append(Located(kind, caption, boxes))
    return out


def made_from(path: Path, pdf: Path) -> bool | None:
    """origin.binary_hash is the last 8 bytes of the PDF's SHA-256, as an unsigned big-endian integer."""
    recorded = (json.loads(path.read_text(encoding="utf-8")).get("origin") or {}).get("binary_hash")
    if recorded is None:
        return None
    return int(recorded) == int.from_bytes(hashlib.sha256(pdf.read_bytes()).digest()[-8:], "big")


def check(path: Path) -> CheckReport:
    r = CheckReport()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        r.problems.append(f"not valid JSON: {e}")
        return r
    if not isinstance(doc, dict) or doc.get("schema_name") != "DoclingDocument":
        r.problems.append('not a DoclingDocument (schema_name must be "DoclingDocument")')
        return r
    if not isinstance(doc.get("body"), dict) or not isinstance(doc.get("texts"), list):
        r.problems.append("DoclingDocument without body or texts")
        return r
    if not doc["texts"]:
        r.problems.append("DoclingDocument has no text items")
    r.notes.append(f"docling schema version {doc.get('version', '?')}: {len(doc['texts'])} texts, {len(doc.get('tables') or [])} tables, {len(doc.get('pictures') or [])} pictures")
    return r


FORMAT = Format(
    name="docling",
    description="Docling JSON (DoclingDocument)",
    extension=".docling.json",
    frictionless_format="json",
    mediatype="application/json",
    resource_type="json",
    sniff=lambda head: head.lstrip().startswith(b"{") and b"DoclingDocument" in head,
    check=check,
    parse=parse,
    locate=locate,
    made_from=made_from,
)
