import hashlib
import os
import shutil
import subprocess
import zipfile

import pytest
from PIL import Image

from reprocrowd import extractor, sandbox
from reprocrowd.extractor import extract


def lookup(root, artifact, kind, **selector):
    return extract({"artifact_relpath": artifact, "kind": kind, "selector": selector}, root)


@pytest.mark.parametrize(("ext", "sep"), [("csv", ","), ("tsv", "\t")])
def test_delimited_cells_and_slice(tmp_path, ext, sep):
    filename = f"result.{ext}"
    data = "\r\n".join(sep.join(row) for row in [["", "score", "n"], ["01", " 1.250 ", "10"], ["02", "2.5", "20"]])
    (tmp_path / filename).write_bytes(data.encode())
    cell = lookup(tmp_path, filename, f"{ext}_cell", row="01", col="score")
    assert cell.ok and cell.value == 1.25 and cell.raw_token == " 1.250 "
    assert cell.artifact_sha256 == hashlib.sha256(data.encode()).hexdigest()
    assert lookup(tmp_path, filename, f"{ext}_cell", row=2, col=2).value == 20
    assert lookup(tmp_path, filename, f"{ext}_table").table == [
        ["", "score", "n"], ["01", 1.25, 10], ["02", 2.5, 20],
    ]
    assert lookup(tmp_path, filename, f"{ext}_table", rows=["02"], cols=["n"]).table == [["", "n"], ["02", 20]]
    assert lookup(tmp_path, filename, f"{ext}_cell", row="missing", col="score").error_code == "missing_match"


def test_duplicate_headers_and_rows_are_ambiguous(tmp_path):
    (tmp_path / "duplicate.csv").write_text(",score,score\na,1,2\na,3,4\n")
    for row, col in [("a", 1), (1, "score")]:
        result = lookup(tmp_path, "duplicate.csv", "csv_cell", row=row, col=col)
        assert not result.ok and result.error_code == "ambiguous_match"
    assert lookup(tmp_path, "duplicate.csv", "csv_cell", row=1, col=2).value == 2


@pytest.mark.parametrize(("kind", "selector"), [
    ("table_cells", {"cells": [[{"row": -1, "col": "score"}]]}),
    ("categorical_predicate", {"conditions": [], "when_true": "yes", "when_false": "no"}),
])
def test_malformed_reviewed_selector_is_not_an_artifact_error(tmp_path, kind, selector):
    (tmp_path / "result.csv").write_text("term,score\nx,1\n")
    result = lookup(tmp_path, "result.csv", kind, **selector)
    assert not result.ok and result.error_code == "invalid_selector"


def test_json_pointer(tmp_path):
    (tmp_path / "result.json").write_text('{"a/b":{"~name":[1,2]},"value":null}')
    assert lookup(tmp_path, "result.json", "json_pointer", pointer="/a~1b/~0name/1").value == 2
    assert lookup(tmp_path, "result.json", "json_pointer", pointer="").value == {"a/b": {"~name": [1, 2]}, "value": None}
    assert lookup(tmp_path, "result.json", "json_pointer", pointer="/value").ok
    assert lookup(tmp_path, "result.json", "json_pointer", pointer="/a~1b/~0name/01").error_code == "missing_match"
    assert lookup(tmp_path, "result.json", "json_pointer", pointer="/a~3").error_code == "invalid_selector"


def test_xlsx_cached_values_cells_and_table(tmp_path):
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(tmp_path / "book.xlsx", "w", zipfile.ZIP_DEFLATED) as book:
        book.writestr("[Content_Types].xml", """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet7.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>""")
        book.writestr("_rels/.rels",
                      f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                      f'<Relationship Id="rId1" Type="{rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        book.writestr("xl/workbook.xml", f'<workbook xmlns="{ns}" xmlns:r="{rel}">'
                      '<sheets><sheet name="Exact sheet" sheetId="7" r:id="rId7"/></sheets></workbook>')
        book.writestr("xl/_rels/workbook.xml.rels",
                      f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                      f'<Relationship Id="rId7" Type="{rel}/worksheet" Target="worksheets/sheet7.xml"/></Relationships>')
        book.writestr("xl/sharedStrings.xml", f'<sst xmlns="{ns}"><si><r><t>Es</t></r><r><t>timate</t></r></si></sst>')
        book.writestr("xl/worksheets/sheet7.xml",
                      f'<worksheet xmlns="{ns}"><sheetData>'
                      '<row r="1"><c r="A1" t="inlineStr"><is><t>Effect</t></is></c><c r="B1" t="s"><v>0</v></c></row>'
                      '<row r="2"><c r="A2" t="inlineStr"><is><t>group A</t></is></c>'
                      '<c r="B2"><f>0.625*2</f><v>1.2500</v></c></row>'
                      '<row r="3"><c r="A3" t="inlineStr"><is><t>group B</t></is></c><c r="B3"><f>3+4</f></c></row>'
                      '</sheetData></worksheet>')
    cell = lookup(tmp_path, "book.xlsx", "xlsx_cell", sheet="Exact sheet", cell="B2")
    assert cell.ok and (cell.value, cell.raw_token) == (1.25, "1.2500")
    assert lookup(tmp_path, "book.xlsx", "xlsx_cell", row="group A", col="Estimate").value == 1.25
    assert lookup(tmp_path, "book.xlsx", "xlsx_cell", cell="B3").error_code == "missing_match"
    assert lookup(tmp_path, "book.xlsx", "xlsx_table", sheet=0).table == [
        ["Effect", "Estimate"], ["group A", 1.25], ["group B", None],
    ]


def test_html_table_selection(tmp_path):
    (tmp_path / "result.html").write_text("""
<table><caption>Outcome alpha</caption><tr><th>Label</th><th>Value</th></tr>
<tr><td>a</td><td>12.50</td></tr></table>
<table><caption>Outcome beta</caption><tr><td>note</td></tr></table>
""")
    table = lookup(tmp_path, "result.html", "html_table", table_index=0)
    assert table.table == [["Label", "Value"], ["a", 12.5]]
    cell = lookup(tmp_path, "result.html", "html_table", caption_substring="alpha", row="a", col="Value")
    assert cell.ok and cell.value == 12.5 and cell.raw_token == "12.50"
    assert lookup(tmp_path, "result.html", "html_table", caption_substring="Outcome").error_code == "ambiguous_match"


def test_html_table_spans_and_unicode(tmp_path):
    (tmp_path / "result.html").write_text("""
<table><caption>Präzision</caption>
<tr><th rowspan="2">Group</th><th colspan="2">Estimate</th></tr>
<tr><th>One</th><th>Two</th></tr>
<tr><td>Grüppe</td><td>1,250.50</td><td>3</td></tr></table>
""")
    table = lookup(tmp_path, "result.html", "html_table", caption_substring="Präzision")
    assert table.table == [["Group", "Estimate", None], [None, "One", "Two"], ["Grüppe", 1250.5, 3]]
    cell = lookup(tmp_path, "result.html", "html_table", row="Grüppe", col=1)
    assert cell.ok and cell.value == 1250.5 and cell.raw_token == "1,250.50"


@pytest.mark.parametrize(
    ("lines", "error"),
    [("R2 = 0.2500\n", None), ("noise\n", "missing_match"), ("R2 = 0.2500\nR2 = 0.2500\n", "ambiguous_match")],
)
def test_log_regex_unique_line(tmp_path, lines, error):
    (tmp_path / "result.log").write_text(lines)
    outcome = lookup(tmp_path, "result.log", "log_regex", pattern=r"^R2 = (?P<value>[0-9.]+)$")
    assert outcome.error_code == error
    if not error:
        assert outcome.ok and outcome.value == 0.25 and outcome.raw_token == "0.2500"
    assert lookup(tmp_path, "result.log", "log_regex", pattern=r"R2 = ([0-9.]+)").error_code == "invalid_selector"


def test_log_regex_deadline_allows_a_slow_start_but_stops_a_runaway(tmp_path):
    (tmp_path / "result.log").write_text("R2 = 0.2500\n")
    mapping = {"artifact_relpath": "result.log", "kind": "log_regex", "selector": {"pattern": r"^R2 = (?P<value>[0-9.]+)$"}}
    deadlines = []

    def slow_start(argv, **kwargs):  # a busy computer: only the deadline the child gets matters here
        deadlines.append(kwargs["timeout"])
        return subprocess.run(argv, capture_output=True, **kwargs)

    assert extract(mapping, tmp_path, run_process=slow_start).value == 0.25
    assert deadlines == [extractor.REGEX_DEADLINE_S] and deadlines[0] >= 30

    def runaway(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    assert extract(mapping, tmp_path, run_process=runaway).error_code == "extraction_timeout"


@pytest.fixture
def rds_artifact(tmp_path):
    if not sandbox.probe_sandbox().available:
        pytest.skip("verified sandbox is required")
    if not (rscript := shutil.which("Rscript")):
        pytest.skip("Rscript is required")
    artifact = tmp_path / "result.rds"
    source = """
stopifnot(requireNamespace("jsonlite", quietly=TRUE))
frame <- data.frame(estimate=c(1.2345678901234567, 2), n=c(3L, 4L), row.names=c("a", "b"))
mat <- matrix(c(1,2,3,4), nrow=2, dimnames=list(c("r1","r2"), c("A","B")))
object <- list(estimate=1.2345678901234567, frame=frame, matrix=mat,
               vector=c(5,NA_real_,6), formula=a~b, closure=function() NULL,
               hostile=structure(list(safe=42), class="test_extractor_dispatch"),
               labels=factor(c("b", "a")))
attr(object$labels, "levels") <- structure(c("a", "b"), class="test_extractor_dispatch")
saveRDS(object, commandArgs(TRUE)[[1]])
"""
    result = subprocess.run([rscript, "--vanilla", "-e", source, str(artifact)],
                            capture_output=True, text=True, timeout=15)
    if "there is no package" in result.stderr or "requireNamespace" in result.stderr:
        pytest.skip("jsonlite is required")
    assert result.returncode == 0, result.stderr
    return artifact


def test_rds_exact_scalar_vector_data_frame_and_matrix(rds_artifact):
    def get(*path):
        return lookup(rds_artifact.parent, rds_artifact.name, "rds_path", path=list(path))

    result = get({"key": "estimate"})
    assert result.ok and result.value == 1.2345678901234567, result.error_detail
    assert get({"key": "estim"}).error_code == "missing_match"
    assert get({"key": "formula"}).error_code == "invalid_artifact"
    assert get({"key": "closure"}).error_code == "invalid_artifact"
    assert get({"index": 4}).value == [5, None, 6]
    assert get({"key": "frame"}, {"row": "b", "col": "n"}).value == 4
    assert get({"key": "frame"}).table == [["", "estimate", "n"], ["a", 1.2345678901234567, 3], ["b", 2, 4]]
    assert get({"key": "matrix"}, {"row": 2, "col": "A"}).value == 2
    assert get({"key": "matrix"}).table == [["", "A", "B"], ["r1", 1, 3], ["r2", 2, 4]]


@pytest.mark.parametrize(("selector", "expected"), [('[{"key":"hostile"},{"key":"safe"}]', '{"value":42}'),
                                                     ('[{"key":"labels"}]', '{"value":["b","a"]}')])
def test_rds_does_not_dispatch_class_methods(rds_artifact, tmp_path, selector, expected):
    # Load deliberate methods into the same R interpreter as the extractor.
    # Their invocation would produce a different value and a visible side effect.
    # A factor's labels carry a class too (#129): indexing them must not dispatch either.
    script = tmp_path / "check-dispatch.R"
    output = tmp_path / "out.json"
    (tmp_path / "spec.json").write_text(selector)
    selector = tmp_path / "spec.json"
    from reprocrowd.drivers import driver_path

    script.write_text("""
`[[.test_extractor_dispatch` <- function(...) stop("S3 dispatch must never run")
`[.test_extractor_dispatch` <- function(...) stop("S3 dispatch must never run")
source(Sys.getenv("TEST_RDS_DRIVER"))
""")
    result = subprocess.run(
        [shutil.which("Rscript"), "--vanilla", str(script), str(rds_artifact), str(selector), str(output)],
        env=dict(os.environ, TEST_RDS_DRIVER=str(driver_path("extract_rds.R"))),
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert output.read_text().strip() == expected


def test_rds_labels_of_a_factor_lose_their_class(rds_artifact):
    actual = lookup(rds_artifact.parent, rds_artifact.name, "rds_path", path=[{"key": "labels"}])
    assert actual.ok and actual.value == ["b", "a"], actual.error_detail


def test_rds_that_expands_beyond_the_limit_is_refused(rds_artifact):
    import gzip

    # 300 MiB of zeros compress to a few hundred KiB: the size check runs before anything is unserialized.
    with gzip.open(rds_artifact.parent / "bomb.rds", "wb", compresslevel=1) as f:
        block = bytes(16 * 1024 * 1024)
        for _ in range(300 // 16 + 1):
            f.write(block)
    assert lookup(rds_artifact.parent, "bomb.rds", "rds_path", path=[]).error_code == "artifact_too_large"


def test_rds_refuses_unconfined(tmp_path, monkeypatch):
    (tmp_path / "data.rds").touch()
    monkeypatch.setattr(sandbox, "probe_sandbox",
                        lambda: sandbox.SandboxCapability("windows", "none", False, False, "inactive"))
    assert lookup(tmp_path, "data.rds", "rds_path", path=[]).error_code == "rds_requires_sandbox"


def test_figure_header_and_digest(tmp_path):
    png = tmp_path / "real.png"
    Image.new("RGB", (4, 3), color="blue").save(png)
    valid = lookup(tmp_path, "real.png", "figure_file")
    assert valid.ok and valid.figure_path == png.resolve()
    assert valid.artifact_sha256 == hashlib.sha256(png.read_bytes()).hexdigest()
    (tmp_path / "imposter.png").write_text("Plain text")
    assert lookup(tmp_path, "imposter.png", "figure_file").error_code == "invalid_figure"
    (tmp_path / "imposter.pdf").write_bytes(b"%PDF-1.6\n%%EOF\n")
    assert lookup(tmp_path, "imposter.pdf", "figure_file").error_code == "invalid_figure"


def test_path_escape_size_and_inventory_sha256(tmp_path):
    root = tmp_path / "artifacts"
    root.mkdir()
    outside = tmp_path / "outside.csv"
    outside.write_text("row,n\na,3\n")
    (root / "link.csv").symlink_to(outside)
    (root / "nested").symlink_to(tmp_path, target_is_directory=True)
    for artifact in ("../outside.csv", "link.csv", "nested/outside.csv"):
        assert lookup(root, artifact, "csv_table").error_code == "invalid_artifact_path"
    (root / "result.csv").write_bytes(outside.read_bytes())
    mapping = {"artifact_relpath": "result.csv", "kind": "csv_table", "selector": {}}
    assert extract(mapping, root, max_file_size=4).error_code == "artifact_too_large"
    assert extract(mapping, root, expected_sha256="wrong").error_code == "artifact_hash_mismatch"
