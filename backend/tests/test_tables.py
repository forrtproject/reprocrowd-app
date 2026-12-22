"""Spanned table cells (XHTML colspan/rowspan, CALS namest/nameend/morerows, TEI cols/rows) → aligned 2D grids."""
import time

from lxml import etree

from reprocrowd import formats
from reprocrowd.compare import _compare_table
from reprocrowd.extractions import listing
from reprocrowd.formats import docling
from reprocrowd.formats.builder import build_document
from reprocrowd.formats.tables import MAX_COLS, Cell, cals_grid, jats_grid, span, span_grid, tei_grid, xhtml_grid
from reprocrowd.schemas.comparison import CompareSettings
from reprocrowd.schemas.document import DocumentSource

from conftest import FIXTURES

REGRESSION = [
    ["Predictor", "Term", "Model 1", "", "Model 2", ""],
    ["", "", "b", "SE", "b", "SE"],
    ["Intercept", "", "0.12", "0.03", "0.10", "0.04"],
    ["Age", "linear", "0.25*", "0.05", "0.22*", "0.06"],
    ["", "quadratic", "-0.01", "0.02", "-0.02", "0.02"],
    ["R²", "", ".21", "", ".25", ""],
    ["Note. * p < .05.", "", "", "", "", ""],
]
CALS = [
    ["Measure", "Study 1", "", "Study 2"],
    ["", "M", "SD", "M"],
    ["RT", "512.4", "40.1", "498.0"],
    ["Accuracy", "", "", "0.91"],
    ["Note. Times in ms.", "", "", ""],
]
TEI = [
    ["Predictor", "Model 1", "", "Model 2", ""],
    ["", "b", "SE", "b", "SE"],
    ["Age", "0.25", "0.05", "0.22", "0.06"],
    ["", "0.30", "0.07", "0.28", "0.08"],
    ["R²", ".21", "", ".25", ""],
    ["N", "", "", "120", ""],
    ["Note.", "ragged", "", "", ""],
]


def parse(name: str):
    fmt, report = formats.check(FIXTURES / name)
    assert report.passed, report.problems
    return build_document(fmt.parse(FIXTURES / name), DocumentSource(method="parse", format=fmt.name, fulltexts=["ft"]))


def xml(text: str):
    return etree.fromstring(text)


# ---------- the layout algorithm ----------


def test_span_grid_colspan_and_rowspan_combined():
    # A 2×2 block in the top-left: the cells after it are pushed right, and the next row starts after it.
    g = span_grid([[[Cell("A", cols=2, rows=2), Cell("B")], [Cell("C")], [Cell("D"), Cell("E"), Cell("F")]]])
    assert g == [["A", "", "B"], ["", "", "C"], ["D", "E", "F"]]


def test_span_grid_rowspan_zero_runs_to_group_end():
    g = span_grid([[[Cell("L", rows=0), Cell("1")], [Cell("2")], [Cell("3")]], [[Cell("z"), Cell("4")]]])
    assert g == [["L", "1"], ["", "2"], ["", "3"], ["z", "4"]]


def test_span_grid_huge_spans_are_capped():
    g = span_grid([[[Cell("note", cols=10**9, rows=10**9)], [Cell("a", cols=10**9), Cell("b", cols=10**9), Cell("c")], [Cell("d")]]])
    # The note's row span runs to the end of the group (two more rows), so "a" and "d" start in column 1.
    assert g == [["note", "", "", ""], ["", "a", "b", "c"], ["", "d", "", ""]]


def test_adversarial_table_is_fast_and_small():
    rows = "".join(f'<tr><td colspan="999999" rowspan="999999">{i}</td><td colspan="999999">x</td></tr>' for i in range(300))
    t0 = time.perf_counter()
    g = xhtml_grid(xml(f"<table><tbody>{rows}</tbody></table>"))
    assert time.perf_counter() - t0 < 5
    # Each row's first cell starts after the column spans above it; rows pushed past MAX_COLS are empty and dropped.
    assert g[0][:2] == ["0", "x"] and len(g) == 10 and {len(r) for r in g} == {10}


# ---------- the three markups ----------


def test_cals_spans_against_colspecs():
    g = cals_grid(xml(
        '<tgroup cols="3"><colspec colname="a" colnum="1"/><colspec colname="b" colnum="2"/><colspec colname="c" colnum="3"/>'
        '<tbody><row><entry namest="a" nameend="b" morerows="1">AB</entry><entry>C</entry></row>'
        '<row><entry>c2</entry></row>'
        '<row><entry>r</entry><entry namest="c" nameend="b">reversed</entry></row>'
        '<row><entry namest="nope" nameend="b">unknown</entry><entry morerows="x">z</entry></row></tbody></tgroup>'))
    # A reversed range is one column at its start; an unknown column name is ignored (next free column).
    assert g == [["AB", "", "C"], ["", "", "c2"], ["r", "", "reversed"], ["unknown", "z", ""]]


def test_cals_section_colspecs_override_the_tgroup():
    """A <thead> with its own <colspec>s names its columns itself; the body keeps the <tgroup>'s."""
    g = cals_grid(xml(
        '<tgroup cols="3"><colspec colname="c1"/><colspec colname="c2"/><colspec colname="c3"/>'
        '<thead><colspec colname="h1"/><colspec colname="h2"/><colspec colname="h3"/>'
        '<row><entry>Predictor</entry><entry namest="h2" nameend="h3">Model 1</entry></row>'
        '<row><entry colname="h2">b</entry><entry>SE</entry></row></thead>'
        '<tfoot><row><entry namest="c2" nameend="c3">foot</entry></row></tfoot>'
        '<tbody><row><entry>Age</entry><entry colname="c3">0.05</entry></row></tbody></tgroup>'))
    assert g == [["Predictor", "Model 1", ""], ["", "b", "SE"], ["Age", "", "0.05"], ["", "foot", ""]]


def test_stacked_tgroups_and_tables_keep_shared_columns():
    """A column blank in one tgroup/table but used in another must not be dropped from the first alone."""
    cals = ('<tgroup cols="3"><colspec colname="c1"/><colspec colname="c2"/><colspec colname="c3"/><tbody><row>{}</row></tbody></tgroup>')
    wrap = xml('<table-wrap><table>' + cals.format("<entry>a</entry><entry>b</entry><entry>c</entry>")
               + cals.format('<entry>d</entry><entry/><entry>f</entry>') + '</table></table-wrap>')
    assert jats_grid(wrap) == [["a", "b", "c"], ["d", "", "f"]]
    xhtml = xml('<table-wrap><table><tr><td>a</td><td>b</td><td>c</td></tr></table>'
                '<table><tr><td>d</td><td></td><td>f</td></tr></table></table-wrap>')
    assert jats_grid(xhtml) == [["a", "b", "c"], ["d", "", "f"]]
    tei = xml('<figure type="table"><table><row><cell>a</cell><cell>b</cell><cell>c</cell></row></table>'
              '<table><row><cell>d</cell><cell/><cell>f</cell></row></table></figure>')
    assert tei_grid(tei) == [["a", "b", "c"], ["d", "", "f"]]


# ---------- through the formats ----------


def test_jats_spanned_tables():
    d = parse("tables.jats.xml")
    assert [(t.label, t.rows) for t in d.tables] == [("Table 1", REGRESSION), ("Table 2", CALS), ("Table 3", [["x", "1.5"]])]


def test_tei_spanned_table():
    d = parse("tables.tei.xml")
    assert d.tables[0].rows == TEI


def test_compare_counts_spanned_numbers_once():
    """A reproduction of a spanned table (blank covered slots) matches cell for cell; a spanned R² is one number."""
    rep = [[c for c in row] for row in REGRESSION]
    cells, matched, total = _compare_table(REGRESSION, rep, CompareSettings())
    assert matched == total == 14  # 3 rows × 4 coefficients + two R²
    # Without the first header row and the label column, the grid still lines up.
    trimmed = [row[1:] for row in REGRESSION[1:]]
    cells, matched, total = _compare_table(REGRESSION, trimmed, CompareSettings())
    assert matched == total == 14


def test_docling_grid_keeps_spanned_text_once():
    head = {"text": "Model 1", "start_row_offset_idx": 0, "start_col_offset_idx": 1}
    grid = [[{"text": "", "start_row_offset_idx": 0, "start_col_offset_idx": 0}, head, head],
            [{"text": "x", "start_row_offset_idx": 1, "start_col_offset_idx": 0},
             {"text": "1", "start_row_offset_idx": 1, "start_col_offset_idx": 1},
             {"text": "2", "start_row_offset_idx": 1, "start_col_offset_idx": 2}]]
    assert docling._table_rows({"data": {"grid": grid}}) == [["", "Model 1", ""], ["x", "1", "2"]]
