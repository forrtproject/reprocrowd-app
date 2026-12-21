"""Synthetic workbook and statistical files, with no analysis code executed by the reader."""
import zipfile
from pathlib import Path

import pytest

from reprocrowd import data_preview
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
                                  [("zone", "label")] + [(i, f"plot {i}") for i in range(25)] + [(25, "512.40")]), 1):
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


@pytest.mark.parametrize("ext", ["sav", "dta"])
def test_statistical_labels(ext):
    # Three rows (1, 3), (2, 6), (9, 3) saved by pyreadstat, with 9 user-missing in SPSS.
    text = data_preview.describe(Path(__file__).parent / "fixtures" / f"habitat.{ext}")
    assert "3 data rows" in text and '["habitat", "count"]' in text and "Type of cover" in text
    assert "value labels" in text and "Grass" in text and "Sand" in text and "Unknown" in text
    if ext == "sav":
        assert 'missing ranges: [{"lo": 9.0, "hi": 9.0}]' in text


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
    post(client, url, action="start")
    state = settle(client, url)
    assert state["stage"] == "consent", state
    root = tmp_path / "pkg"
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
    complete(client, url, pkg)
