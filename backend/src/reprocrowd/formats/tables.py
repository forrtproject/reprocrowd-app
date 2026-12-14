"""XML tables → a rectangular grid of cell texts, with spanned cells expanded.

Three markups: XHTML (JATS ``<th>``/``<td>`` with ``colspan``/``rowspan``), OASIS/CALS (JATS ``<entry>`` with
``namest``/``nameend``/``spanname``/``colname`` against ``<colspec>``, and ``morerows``) and TEI (GROBID ``<cell>``
with ``cols``/``rows``).

Convention: a spanned cell's text sits in the top-left slot it covers; the other slots it covers are "" (as printed,
the text appears once). Every row has the same number of cells, so columns line up in the tab-separated listing, and a
spanned number counts once when tables are compared. Rows and columns that are blank throughout are dropped.

Malformed or adversarial spans can't blow up the grid: a span that isn't a positive integer is 1 (HTML
``rowspan="0"`` runs to the end of its row group, as in HTML), row spans stop at the end of their row group
(thead/tbody/tfoot), a cell spans at most ``MAX_SPAN`` columns (a footnote row's ``colspan="999"`` then collapses with
the blank columns), and nothing is placed beyond ``MAX_COLS`` columns.
"""
from __future__ import annotations

import re
from typing import NamedTuple

from lxml import etree

from .xmlmap import text_of

Element = etree._Element

MAX_SPAN = 100  # columns one cell may span
MAX_COLS = 1000  # no column at or beyond this index is kept


class Cell(NamedTuple):
    text: str
    col: int | None = None  # explicit 0-based column (CALS colname/namest), else the next free one
    cols: int = 1
    rows: int = 1  # 0: to the end of the row group


Row = list[Cell]
Group = list[Row]  # rows that row spans may cross (thead, tbody, tfoot)


def span_grid(groups: list[Group], max_cols: int = MAX_COLS) -> list[list[str]]:
    """Lay out cells as a browser lays out an HTML table, keeping each cell's text in its top-left slot only."""
    placed: list[dict[int, str]] = []
    for group in groups:
        busy: dict[int, int] = {}  # column → rows (from the current one) still covered by a cell from above
        for r, row in enumerate(group):
            left = len(group) - r  # rows remaining in the group, this one included
            line: dict[int, str] = {}
            spans: dict[int, int] = {}
            col = 0
            for cell in row:
                if cell.col is not None and cell.col >= col:
                    col = cell.col
                while col in busy:
                    col += 1
                if col >= max_cols:
                    break
                cols = max(1, min(cell.cols, MAX_SPAN, max_cols - col))
                rows = left if cell.rows <= 0 else min(cell.rows, left)
                if cell.text:
                    line[col] = cell.text
                if rows > 1:
                    for k in range(col, col + cols):
                        spans[k] = max(spans.get(k, 0), rows - 1)
                col += cols
            placed.append(line)
            busy = {k: n - 1 for k, n in busy.items() if n > 1}
            for k, n in spans.items():
                busy[k] = max(busy.get(k, 0), n)
    keep_cols = sorted({k for line in placed for k in line})
    return [[line.get(k, "") for k in keep_cols] for line in placed if line]


_INT = re.compile(r"\s*\+?(\d{1,9})")


def span(value: str | None, default: int = 1) -> int:
    """A span attribute as an integer ≥ 0; missing, negative or non-numeric values give ``default``."""
    m = _INT.match(value or "")
    return int(m.group(1)) if m else default


def _groups(container: Element, row: str, head: str = "thead", body: str = "tbody", foot: str = "tfoot") -> list[list[Element]]:
    """Row groups in display order: header groups, then body groups (bare rows form their own), then footers, which
    JATS and CALS put before the body in the source."""
    heads: list[list[Element]] = []
    bodies: list[list[Element]] = []
    foots: list[list[Element]] = []
    loose: list[Element] = []
    for c in container:
        if not isinstance(c.tag, str):
            continue
        if c.tag == row:
            loose.append(c)
            continue
        if loose:
            bodies.append(loose)
            loose = []
        if c.tag in (head, body, foot):
            rows = [r for r in c if r.tag == row]
            (heads if c.tag == head else foots if c.tag == foot else bodies).append(rows)
    if loose:
        bodies.append(loose)
    return heads + bodies + foots


def xhtml_groups(table: Element) -> list[Group]:
    return [[[Cell(text_of(c), None, span(c.get("colspan")) or 1, span(c.get("rowspan")))
              for c in tr if c.tag in ("th", "td")] for tr in rows] for rows in _groups(table, "tr")]


def _colnums(el: Element) -> dict[str, int]:
    """0-based column of each named <colspec> directly in ``el`` (numbered by ``colnum``, else by position)."""
    colnum: dict[str, int] = {}
    n = 0
    for cs in (c for c in el if c.tag == "colspec"):
        n = span(cs.get("colnum"), n + 1) or n + 1
        if cs.get("colname"):
            colnum.setdefault(cs.get("colname"), n - 1)
    return colnum


def cals_groups(tgroup: Element) -> list[Group]:
    """Column names are resolved against the <tgroup>'s <colspec>s and <spanspec>s; a <thead> or <tfoot> with its
    own <colspec>s uses those instead, as CALS specifies."""
    default = _colnums(tgroup)
    spanspec = {s.get("spanname"): (s.get("namest"), s.get("nameend")) for s in tgroup if s.tag == "spanspec" and s.get("spanname")}

    def cell(e: Element, colnum: dict[str, int]) -> Cell:
        start, end = spanspec.get(e.get("spanname"), (e.get("namest"), e.get("nameend")))
        if start is None:
            start = e.get("colname")
        first, last = colnum.get(start or ""), colnum.get(end or "")
        cols = last - first + 1 if first is not None and last is not None and last >= first else 1
        return Cell(text_of(e), first, cols, span(e.get("morerows"), 0) + 1)

    def colnums_of(row: Element) -> dict[str, int]:
        section = row.getparent()
        return (_colnums(section) or default) if section is not None and section.tag in ("thead", "tfoot") else default

    return [[[cell(e, colnums_of(row)) for e in row if e.tag in ("entry", "entrytbl")] for row in rows]
            for rows in _groups(tgroup, "row")]


def xhtml_grid(table: Element) -> list[list[str]]:
    return span_grid(xhtml_groups(table))


def cals_grid(tgroup: Element) -> list[list[str]]:
    return span_grid(cals_groups(tgroup))


def jats_grid(wrap: Element) -> list[list[str]]:
    """All tables in a <table-wrap>; of tables offered as <alternatives>, the first. A CALS table (<tgroup>s) or an
    XHTML one, decided per table. Several tables (or <tgroup>s) are laid out as one grid, stacked, so their columns
    stay aligned and a column blank in one of them is kept if another uses it."""
    tables, seen = [], set()
    for t in wrap.iter("table"):
        if any(a.tag == "table" for a in _ancestors(t, wrap)):
            continue  # a table inside a cell: its text is part of that cell
        parent = t.getparent()
        if parent is not None and parent.tag == "alternatives":
            if parent in seen:
                continue
            seen.add(parent)
        tables.append(t)
    groups: list[Group] = []
    for t in tables:
        tgroups = [g for g in t if g.tag == "tgroup"]
        groups.extend([g for tg in tgroups for g in cals_groups(tg)] if tgroups else xhtml_groups(t))
    return span_grid(groups)


def _ancestors(el: Element, stop: Element):
    for a in el.iterancestors():
        if a is stop:
            return
        yield a


def tei_grid(figure: Element) -> list[list[str]]:
    """Each <table> in the figure is one row group; several are laid out as one grid."""
    return span_grid([[[Cell(text_of(c), None, span(c.get("cols")) or 1, span(c.get("rows")) or 1) for c in row if c.tag == "cell"]
                       for row in t if row.tag == "row"] for t in figure if t.tag == "table"])
