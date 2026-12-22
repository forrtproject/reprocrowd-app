"""Synthetic workbook and statistical files, with no analysis code executed by the reader."""
import gzip
import subprocess
import zipfile
from pathlib import Path

import pytest

from reprocrowd import data_preview
from reprocrowd.package import Package, sha256_file
from test_automation import client, new_package, post, settle
from test_computational_automation import complete, package


def workbook(path):
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                      f'<Relationship Id="r0" Type="{rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        book.writestr("xl/workbook.xml", f'<workbook xmlns="{ns}" xmlns:r="{rel}"><sheets>'
                      '<sheet name="Counts" sheetId="1" r:id="r1"/><sheet name="Codebook" sheetId="2" r:id="r2"/>'
                      '</sheets></workbook>')
        book.writestr("xl/_rels/workbook.xml.rels",
                      '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                      + ''.join(f'<Relationship Id="r{i}" Type="{rel}/worksheet" Target="worksheets/s{i}.xml"/>' for i in [1, 2])
                      + '</Relationships>')
        for n, rows in enumerate(([("zone", "plants"), ("A", 8), ("B", 3), ("B", 1)],
                                  [("zone", "label")] + [(i, f"plot {i}") for i in range(25)] + [(25, "512.40"), (26, "987.654")]), 1):
            xml = ""
            for i, row in enumerate(rows, 1):
                xml += f'<row r="{i}">'
                for col, x in zip("AB", row):
                    xml += (f'<c r="{col}{i}" t="inlineStr"><is><t>{x}</t></is></c>' if isinstance(x, str)
                            else f'<c r="{col}{i}"><v>{x}</v></c>')
                xml += "</row>"
            book.writestr(f"xl/worksheets/s{n}.xml", f'<worksheet xmlns="{ns}"><sheetData>{xml}</sheetData></worksheet>')
    return path


def test_workbook(tmp_path):
    text = data_preview.describe(workbook(tmp_path / "plots.xlsx"))
    assert 'Sheet "Counts"' in text and '3 data rows × 2 columns' in text
    assert '["zone", "plants"]' in text and '"zone": str | distinct: "A", "B"' in text
    assert '["B", 3.0]' in text and 'Sheet "Codebook"' in text and 'plot 24' in text
    clipped = data_preview._bounded([text], 100)
    assert len(clipped) <= 100 and data_preview.CUT in clipped


def test_an_outline_has_no_example_rows(tmp_path):
    text = data_preview.outline(workbook(tmp_path / "plots.xlsx"), 10_000)
    assert '"zone": str | distinct: "A", "B"' in text and '["B", 3.0]' not in text and "plot 24" in text  # the codebook stays
    path = tmp_path / "plots.csv"
    path.write_text("zone;plants\nA;3\nB;\n", encoding="utf-8")
    text = data_preview.outline(path, 10_000)
    assert '1. "zone": str | distinct: "A", "B"' in text and '2. "plants": str | 1 blank | distinct: "", "3"' in text and '["' not in text.split("\n", 2)[2]
    assert "Showing" not in text and len(data_preview.outline(path, 60)) <= 60


def test_a_quoted_separator_and_short_rows(tmp_path):
    path = tmp_path / "plots.csv"
    path.write_text('"zone, plot, side";plants\nA;3\nB\n', encoding="utf-8")
    text = data_preview.outline(path, 10_000)
    assert 'Columns in order: ["zone, plot, side", "plants"]' in text and '2. "plants": str | 1 blank' in text


@pytest.mark.parametrize("ext", ["sav", "dta"])
def test_statistical_labels(ext):
    # Three rows (1, 3), (2, 6), (9, 3) saved by pyreadstat, with 9 user-missing in SPSS.
    text = data_preview.describe(Path(__file__).parent / "fixtures" / f"habitat.{ext}")
    assert "3 data rows" in text and '["habitat", "count"]' in text and "Type of cover" in text
    assert "value labels" in text and "Grass" in text and "Sand" in text and "Unknown" in text
    if ext == "sav":
        assert 'missing ranges: [{"lo": 9.0, "hi": 9.0}]' in text


@pytest.mark.parametrize("ext", ["rds", "RData"])
def test_r_data_frames(ext):
    # saveRDS(x) and save(x, y), with a factor and an integer column, y = x[1, ].
    text = data_preview.describe(Path(__file__).parent / "fixtures" / f"habitat.{ext}")
    assert '2 data rows × 2 columns' in text and '["site", "n"]' in text
    assert 'levels: ["Meadow", "Woodland"]' in text and '["Woodland", 2]' in text
    if ext == "RData":
        assert 'Object "x"' in text and 'Object "y"' in text and '1 data rows' in text


def test_r_workspace_with_custom_objects_and_missing_values():
    # An S3 list with a custom class, vectors, a matrix and a data frame with an unused level.
    text = data_preview.describe(Path(__file__).parent / "fixtures" / "survey.rda")
    assert 'Object "info" | class: ["survey_note"]' in text
    assert 'Object "totals" | class: ["numeric"]' in text
    assert 'Object "blocks" | class: ["matrix"]' in text
    assert 'Object "visits" | class: ["integer"]' in text
    assert 'Object "site_count" | class: ["data.frame"]' in text
    assert 'category | levels: ["Meadow", "Woodland", "River"]' in text
    assert '"n": Int32' in text and '["Meadow", 1]' in text and '[null, null]' in text


def test_short_serialized_sequences_cannot_bypass_size_limit(monkeypatch):
    # The uncompressed file is under 1 KiB, but visits = 1:500 expands to 500 elements.
    monkeypatch.setattr(data_preview, "MAX_BYTES", 2048)
    with pytest.raises(ValueError, match="expanded R sequence"):
        list(data_preview._tables(Path(__file__).parent / "fixtures" / "survey.rda"))


def test_r_reader_checks_size_before_loading(tmp_path, monkeypatch):
    path = tmp_path / "large.rds"
    monkeypatch.setattr(data_preview, "MAX_BYTES", 100)
    path.write_bytes(b"a" * 101)
    monkeypatch.setattr(data_preview.subprocess, "run", lambda *a, **kw: pytest.fail("reader started"))
    assert data_preview.describe(path) == data_preview.UNREADABLE
    path.write_bytes(gzip.compress(path.read_bytes()))
    assert path.stat().st_size < 100
    with pytest.raises(ValueError, match="expanded R data"):
        list(data_preview._tables(path))


def test_oversized_r_input_leaves_time_for_the_next_preview(tmp_path):
    pkg = Package("test", tmp_path)
    with pkg.path("large.rds").open("wb") as stream:
        stream.truncate(data_preview.MAX_BYTES + 1)
    # A nested stream would otherwise be decompressed again by the parser, bypassing the size check.
    pkg.path("nested.rda").write_bytes(gzip.compress(gzip.compress(b"not data")))
    workbook(pkg.path("plots.xlsx"))
    previews = data_preview.paths(["large.rds", "nested.rda", "plots.xlsx"])
    large, nested, plots = data_preview.prepare(pkg, previews).values()
    assert large == nested == data_preview.UNREADABLE
    assert 'Sheet "Counts"' in plots


@pytest.mark.parametrize("with_r", [False, True])
def test_previews_share_deadline(tmp_path, monkeypatch, with_r):
    pkg = Package("test", tmp_path)
    names = ["a.sav", "b.dta", "c.xlsx"]
    if with_r:
        names = ["first.RData", *names, "next.rds", "last.rda"]
    for name in names:
        pkg.path(name).touch()
    ticks = iter([0, 0, 10, 15, 20, 80, 120] if with_r else [0, 0, 20, 40])
    monkeypatch.setattr(data_preview, "monotonic", lambda: next(ticks))
    calls = []

    def timeout(argv, **kwargs):
        calls.append((Path(argv[-1]).name, kwargs["timeout"]))
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(data_preview.subprocess, "run", timeout)
    warnings = []
    texts = data_preview.prepare(pkg, data_preview.paths(names), warnings=warnings, max_workers=1)
    expected = [("a.sav", 20), ("b.dta", 20)]
    if with_r:
        expected += [("c.xlsx", 20), ("first.RData", 60), ("next.rds", 40)]
    assert calls == expected
    assert list(texts.values()) == [data_preview.TIMED_OUT] * len(expected) + [data_preview.SKIPPED]
    assert len(warnings) == len(names) and names[-1] in warnings[-1]


@pytest.mark.parametrize("computational", [False, True])
def test_preview_timeout_warns_and_workflow_continues(client, tmp_path, monkeypatch, computational):
    source = Path(__file__).parent / "fixtures" / "habitat.rds"
    monkeypatch.setattr(data_preview, "describe", lambda path, timeout: data_preview.TIMED_OUT)
    if computational:
        url, pkg = package(client, tmp_path, {"syntax.sps": "DESCRIPTIVES VARIABLES=x.", "data.csv": "x\n987.653\n987.655\n",
                                             source.name: source.read_bytes()})
        complete(client, url, pkg)
    else:
        url = new_package(client, tmp_path)
        assert client.post(url + "/inputs", json={"path": str(source)}).status_code == 201
        post(client, url, action="start")
        paused = settle(client, url)
        assert paused["stage"] == "consent" and any(source.name in w for w in paused["warnings"])
        post(client, url, action="resume", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed", state
    warning, = [w for w in state["warnings"] if source.name in w]
    assert "took too long to read" in warning
    assert "took too long to read" in (tmp_path / "pkg/jobs/data-preview-1.txt").read_text()


def test_selected_previews_are_local_and_blinded(client, tmp_path):
    url = new_package(client, tmp_path)
    broken = tmp_path / "broken.sav"
    broken.write_bytes(b"bad")
    for p in (workbook(tmp_path / "plots.xlsx"), broken):
        assert client.post(url + "/inputs", json={"path": str(p)}).status_code == 201
    unused = tmp_path / "unused.dta"
    unused.write_bytes(b"unused")
    entry, = client.post(url + "/inputs", json={"path": str(unused)}).json()
    assert client.patch(url + "/inputs/" + entry["name"], json={"used": False}).status_code == 200
    root = tmp_path / "pkg"
    (root / "jobs").mkdir(exist_ok=True)
    old = root / "jobs/data-preview-3.txt"
    old.write_text("obsolete")
    post(client, url, action="start")
    state = settle(client, url)
    assert state["stage"] == "consent", state
    assert not old.exists()
    sent = (root / "jobs" / state["jobs"]["codegen"] / "stdin.txt").read_text()
    record = client.get(url + "/attempts").json()["record"]["attempts"][0]["agent_jobs"][0]
    previews = [p["path"] for p in record["blinding"]["provided"] if "data-preview-" in p["path"]]
    assert "unused.dta" not in sent
    assert len(previews) == 2 and all(path in sent for path in previews)
    text = "".join((root / p).read_text() for p in previews)
    assert "plot 24" in text and "Could not parse" in text and "[withheld]" in text and "512.40" not in text
    assert "data-preview" not in (root / "datapackage.json").read_text()


def test_setup_assistant_also_reads_the_preview(client, tmp_path):
    url, pkg = package(client, tmp_path, {"syntax.sps": "DESCRIPTIVES VARIABLES=x.", "data.csv": "x\n987.653\n987.655\n",
                                        "plots.xlsx": workbook(tmp_path / "plots.xlsx").read_bytes()})
    jobs = complete(client, url, pkg)
    dest = "jobs/data-preview-1.txt"
    assert jobs[0]["request"]["data_previews"] == {dest: sha256_file(pkg.path(dest))}
    text = pkg.path(dest).read_text(encoding="utf-8")
    assert "[withheld]" in text and "987.654" not in text


def test_prepare_runs_concurrently_and_preserves_order(tmp_path, monkeypatch):
    import threading
    import time

    pkg = Package("test", tmp_path)
    names = ["first.xlsx", "second.xlsx", "third.xlsx"]
    for name in names:
        pkg.path(name).write_bytes(b"placeholder")
    barrier = threading.Barrier(3, timeout=5)
    windows: dict[str, tuple[float, float]] = {}

    def slow_describe(path, *, timeout=60):
        t0 = time.monotonic()
        barrier.wait()
        time.sleep(0.05)
        t1 = time.monotonic()
        windows[path.name] = (t0, t1)
        return f"preview of {path.name}\n"

    monkeypatch.setattr(data_preview, "describe", slow_describe)
    previews = data_preview.paths(names)
    texts = data_preview.prepare(pkg, previews)
    assert list(texts.keys()) == list(previews.keys())
    assert list(texts.values()) == [f"preview of {n}\n" for n in names]
    assert max(w[0] for w in windows.values()) < min(w[1] for w in windows.values())
