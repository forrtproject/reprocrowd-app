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


def test_span_grid_rowspans_stop_at_their_group():
    head = [[Cell("H", rows=5), Cell("x")]]
    body = [[Cell("a"), Cell("b")]]
    assert span_grid([head, body]) == [["H", "x"], ["a", "b"]]


def test_span_grid_rowspan_zero_runs_to_group_end():
    g = span_grid([[[Cell("L", rows=0), Cell("1")], [Cell("2")], [Cell("3")]], [[Cell("z"), Cell("4")]]])
    assert g == [["L", "1"], ["", "2"], ["", "3"], ["z", "4"]]


def test_span_grid_empty_row_still_consumes_a_rowspan():
    """An empty <tr/> is a row: dropping it before layout would shift the rows below under the wrong label."""
    g = span_grid([[[Cell("L", rows=2), Cell("1")], [], [Cell("a"), Cell("2")]]])
    assert g == [["L", "1"], ["a", "2"]]


def test_span_grid_drops_blank_rows_and_columns_and_pads_ragged_rows():
    g = span_grid([[[Cell("a"), Cell(""), Cell("b")], [Cell("c")], [Cell(""), Cell("")]]])
    assert g == [["a", "b"], ["c", ""]]


def test_span_grid_huge_spans_are_capped():
    g = span_grid([[[Cell("note", cols=10**9, rows=10**9)], [Cell("a", cols=10**9), Cell("b", cols=10**9), Cell("c")], [Cell("d")]]])
    # The note's row span runs to the end of the group (two more rows), so "a" and "d" start in column 1.
    assert g == [["note", "", "", ""], ["", "a", "b", "c"], ["", "d", "", ""]]


def test_span_grid_nothing_beyond_max_cols():
    g = span_grid([[[Cell("a"), Cell("b"), Cell("c"), Cell("d")]]], max_cols=3)
    assert g == [["a", "b", "c"]]
    wide = span_grid([[[Cell(str(i)) for i in range(MAX_COLS + 50)]]])
    assert len(wide[0]) == MAX_COLS


def test_span_grid_explicit_columns():
    # CALS colname: jump to a column; a column already passed (or covered) falls back to the next free one.
    g = span_grid([[[Cell("a"), Cell("d", col=3)], [Cell("x", col=2), Cell("y", col=0)]]])
    assert g == [["a", "", "d"], ["", "x", "y"]]


def test_span_attribute_parsing():
    assert [span(v) for v in (None, "", "3", " 2 ", "+4", "2.5", "-2", "abc", "0")] == [1, 1, 3, 2, 4, 2, 1, 1, 0]
    assert span("99999999999999") == 999999999  # bounded digits, then capped by the layout


def test_adversarial_table_is_fast_and_small():
    rows = "".join(f'<tr><td colspan="999999" rowspan="999999">{i}</td><td colspan="999999">x</td></tr>' for i in range(300))
    t0 = time.perf_counter()
    g = xhtml_grid(xml(f"<table><tbody>{rows}</tbody></table>"))
    assert time.perf_counter() - t0 < 5
    # Each row's first cell starts after the column spans above it; rows pushed past MAX_COLS are empty and dropped.
    assert g[0][:2] == ["0", "x"] and len(g) == 10 and {len(r) for r in g} == {10}


# ---------- the three markups ----------


def test_xhtml_malformed_spans():
    t = xml('<table><tr><td colspan="-2">a</td><td colspan="0">b</td><td colspan="abc" rowspan="-1">c</td></tr>'
            '<tr><td>d</td><td rowspan="0">e</td></tr><tr><td>f</td></tr></table>')
    assert xhtml_grid(t) == [["a", "b", "c"], ["d", "e", ""], ["f", "", ""]]


def test_xhtml_groups_in_display_order_and_bare_rows():
    t = xml("<table><colgroup><col/></colgroup><tfoot><tr><td>foot</td></tr></tfoot><thead><tr><th>h</th></tr></thead>"
            "<tr><td>bare</td></tr><tbody><tr><td>body</td></tr></tbody></table>")
    assert xhtml_grid(t) == [["h"], ["bare"], ["body"], ["foot"]]


def test_xhtml_nested_table_stays_in_its_cell():
    wrap = xml("<table-wrap><table><tr><td>a<table><tr><td>inner</td></tr></table></td><td>b</td></tr></table></table-wrap>")
    assert jats_grid(wrap) == [["ainner", "b"]]


def test_cals_spans_against_colspecs():
    g = cals_grid(xml(
        '<tgroup cols="3"><colspec colname="a" colnum="1"/><colspec colname="b" colnum="2"/><colspec colname="c" colnum="3"/>'
        '<tbody><row><entry namest="a" nameend="b" morerows="1">AB</entry><entry>C</entry></row>'
        '<row><entry>c2</entry></row>'
        '<row><entry>r</entry><entry namest="c" nameend="b">reversed</entry></row>'
        '<row><entry namest="nope" nameend="b">unknown</entry><entry morerows="x">z</entry></row></tbody></tgroup>'))
    # A reversed range is one column at its start; an unknown column name is ignored (next free column).
    assert g == [["AB", "", "C"], ["", "", "c2"], ["r", "", "reversed"], ["unknown", "z", ""]]


def test_cals_colspecs_numbered_by_position():
    g = cals_grid(xml('<tgroup cols="3"><colspec colname="x"/><colspec colname="y"/><colspec colname="z"/>'
                      '<tbody><row><entry colname="z">3</entry></row><row><entry>1</entry></row></tbody></tgroup>'))
    assert g == [["", "3"], ["1", ""]]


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


def test_tei_grid_without_table():
    assert tei_grid(xml('<figure type="table"><head>Table 1</head></figure>')) == []


# ---------- through the formats ----------


def test_jats_spanned_tables():
    d = parse("tables.jats.xml")
    assert [(t.label, t.rows) for t in d.tables] == [("Table 1", REGRESSION), ("Table 2", CALS), ("Table 3", [["x", "1.5"]])]


def test_tei_spanned_table():
    d = parse("tables.tei.xml")
    assert d.tables[0].rows == TEI


def test_jats_and_tei_agree_on_the_existing_fixtures():
    for name in ("paper.jats.xml", "paper.tei.xml"):
        assert parse(name).tables[0].rows == [["Group", "M"], ["A", "512.4"]]


def test_listing_keeps_columns_aligned():
    d = parse("tables.jats.xml")
    text = listing(d)
    lines = text.splitlines()
    i = lines.index("Predictor\tTerm\tModel 1\t\tModel 2\t")
    assert [line.split("\t") for line in lines[i:i + len(REGRESSION)]] == REGRESSION
    # The document's last line is a table row ending in empty cells: they survive the final strip.
    assert text.endswith("x\t1.5\n")
    last = listing(d.model_copy(update={"tables": d.tables[:2]}))
    assert last.endswith("Note. Times in ms.\t\t\t\n")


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
