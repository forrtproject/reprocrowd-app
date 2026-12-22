import json
import re
import zipfile
from pathlib import Path

import respx
from frictionless import validate
from lxml import html as lxml_html

from test_api import problem
from test_jobs import wait
from test_run import REF, SCRIPT, package_with_targets


def test_an_older_package_without_a_track_isnt_said_to_be_machine_confirmed(client, pkg):
    from reprocrowd.package import Registry

    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    (root / "analysis.py").write_text(SCRIPT)
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    with Registry().get(pkg).edit() as m:
        m.reprocrowd.track = None  # made before tracks existed: nobody recorded who wrote the code
    assert client.put(P + "/report", json={}).status_code == 201
    text = client.get(P + "/report").text
    assert "Track unspecified (older package)" in text and "✓ match" in text
    assert "The app compared" not in text and "recreation agent's code" not in text and 'who-machine">' not in text


def test_collapsed_load_steps_list_all_supplied_files(client, pkg, tmp_path):
    root = package_with_targets(client, pkg)
    url = f"/v1/packages/{pkg}"
    for i in range(7):
        path = tmp_path / f"set{i}.csv"
        path.write_text("x\n1\n")
        assert client.post(url + "/inputs", json={"path": str(path)}).status_code == 201
    named = [f"in-set{i}.csv" for i in range(5)]
    assert client.patch(url + "/actions/A01", json={"inputs": named}).status_code == 200
    assert client.put(url + "/script", json={"template": "python"}).status_code == 200
    (root / "analysis.py").write_text(SCRIPT)
    assert wait(client, pkg, client.post(url + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(url + "/report", json={}).is_success
    html = (root / "report.html").read_text(encoding="utf-8")
    group = html.split("Show the 6 load steps</summary>", 1)[1].split("</details>", 1)[0]
    other = group.split('id="step-L06"', 1)[1].split("</li>", 1)[0]
    assert "Also supplied" in other and "inputs/set5.csv" in other and "inputs/set6.csv" in other
    assert group.count("inputs/set0.csv") == 1


def test_report_and_archive(client, pkg, tmp_path):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    client.post(P + "/targets", json={"type": "categorical", "description": "<script>alert(1)</script>", "expected": "x", "refs": REF})
    assert client.put(P + "/script", json={"template": "python"}).status_code == 200  # the target reaches results_schema.json
    problem(client.put(P + "/report", json={}), 409, "results_missing")
    (root / "analysis.py").write_text(SCRIPT.replace('"Yes"', '"  YeS  "'))
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    problem(client.put(P + "/archive"), 409, "report_missing")

    r = client.put(P + "/report", json={"partial_units": 2})
    assert r.status_code == 201 and r.headers["location"] == f"{P}/report", r.text
    assert r.json()["reproduced"] == "3/4" and r.json()["summary"] == {"match": 3, "missing": 2}
    assert client.put(P + "/report", json={}).status_code == 200
    html = client.get(P + "/report")
    assert html.headers["content-type"].startswith("text/html")
    text = html.text
    assert "3 of 4 selected results compared automatically match the paper" in text and "at the precision printed in the paper. Text comparisons ignore case and extra whitespace" in text and "✓ match" in text and "<svg" in text and "local file" in text
    assert "<script>alert" not in text and "&lt;script&gt;alert(1)&lt;/script&gt;" in text  # paper/LLM text is escaped
    # not in a reproduction folder: the other tracks' checks are not assessed, and there is no other_track.json
    assert not (root / "other_track.json").exists() and 'aria-label="Computational — not assessed"' in text and 'aria-label="Recreation — partial"' in text
    assert "This reproduction&#39;s folder has no Computational package." in text and 'class="check-stub"' not in text
    # This script was written manually. The comparison is automatic regardless of authorship.
    assert "the recreation agent wrote" not in text and "recreation agent's code" not in text
    assert "The app compared" in text and text.count('who-machine">Compared automatically</span>') == 3 and "Preliminary" not in text

    r = client.put(P + "/archive")
    assert r.status_code == 201, r.text
    info = r.json()
    z = root / info["path"]
    with zipfile.ZipFile(z) as archive:
        names = set(archive.namelist())
        readme = archive.read("README.md").decode()
        assert "Working package only" in readme and "evidence/paper.json" in readme
        assert "evidence/paper.json" in names and "targets.json" not in names
    manifest = client.get(P + "/manifest").json()
    with zipfile.ZipFile(z) as archive:
        exported = json.loads(archive.read("datapackage.json"))
    assert names == {"datapackage.json"} | {res["path"] for res in exported["resources"]}
    assert "evidence/paper.json" in names and not {"targets.json", "actions.json", "evidence/run.log"} & names
    assert "report.html" in names and "outputs/results.json" in names and not any(n.startswith(("jobs/", "archive/", ".git")) for n in names)
    assert manifest["reprocrowd"]["archive"]["sha256"] == info["sha256"]
    extracted = tmp_path / "unzipped"
    zipfile.ZipFile(z).extractall(extracted)
    assert validate(str(extracted / "datapackage.json")).valid  # a self-contained Frictionless package
    dl = client.get(P + "/archive")
    assert dl.headers["content-type"] == "application/zip" and dl.content[:2] == b"PK"

    (root / "fulltext" / "paper.tei.xml").write_text("<TEI/>")  # tampered source
    e = problem(client.put(P + "/archive"), 409, "package_invalid")
    assert e["errors"]


def test_a_report_written_again_lists_the_files_as_they_are(client, pkg):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    (root / "analysis.py").write_text(SCRIPT)
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    for settings in ({}, {"partial_units": 2}):  # the second changes comparison.json
        assert client.put(P + "/report", json=settings).is_success
        page = lxml_html.fromstring(client.get(P + "/report").text)
        rows = page.xpath("//details[starts-with(summary, 'Every file')]//table/tbody/tr")
        listed = {tr.xpath("string(td[1])"): tr.xpath("string(td[@class='hash']/@title)") for tr in rows}
        current = {r["path"]: r["hash"] for r in client.get(P + "/manifest").json()["resources"]}
        assert "comparison.json" in listed and listed == {p: h for p, h in current.items() if p != "report.html"}


def test_a_table_left_out_of_the_results_counts_in_the_report(client, pkg):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    (root / "analysis.py").write_text(SCRIPT.replace('    {"id": "T003", "table": [["A", 512.38]]},\n', ""))
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    r = client.put(P + "/report", json={})
    assert r.status_code == 201, r.text
    assert r.json()["table_cells"] == {"tables": 1, "matched": 0, "total": 1, "not_produced": 0}
    text = client.get(P + "/report").text
    assert "2 of 3 selected results compared automatically match the paper · 0 of 1 table cells" in text
    assert "Not in the output: 0/1 numeric cells match" in text


def test_report_names_added_files_and_survives_an_unknown_template(client, pkg):
    """Files added after the run are reported apart from changed ones; the provenance legend has every status; a script
    whose template this version doesn't know (none to name its command) still gets a report that says so."""
    from reprocrowd.package import Registry
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    (root / "analysis.py").write_text(SCRIPT)
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(P + "/report", json={}).status_code == 201
    html = (root / "report.html").read_text()
    assert "<li>Inputs and scripts: none</li><li>Files added: none</li>" in html
    legend = html.split('<p class="legend">')[1].split("</p>")[0]
    assert all(f">{s}</span>" in legend for s in ("match", "partial", "deviation", "missing", "figure", "unparsable"))
    assert "Re-run with <code>" in html and "<dt>Pipeline</dt><dd>Monolithic Python script · <code>" in html

    (root / "helper.py").write_text("x = 1\n")
    assert client.post(f"{P}:sync").status_code == 200  # registered as code: not in the run's snapshot
    assert client.put(P + "/report", json={}).status_code == 200
    html = (root / "report.html").read_text()
    assert "<li>Inputs and scripts: none</li><li>Files added: helper.py</li>" in html

    with Registry().get(pkg).edit() as m:
        next(r for r in m.resources if r.reprocrowd.kind == "script").reprocrowd.template = "retired-template"
    from reprocrowd.scripts import current_template
    assert current_template(Registry().get(pkg)) is None
    r = client.put(P + "/report", json={})
    assert r.status_code == 200, r.text
    html = (root / "report.html").read_text()
    assert "<dd>template unavailable (unrecognised template) · <code>command unknown</code>" in html
    assert "Re-run with" not in html and "The command to re-run it is unavailable" in html


def test_linked_results_with_contradicting_values_are_reported(client, pkg):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    for value in ("48.2", "8.2", "48.20"):
        assert client.post(P + "/targets", json={"type": "number", "description": "<b>Share</b>", "expected": value, "refs": REF}).status_code == 201
    assert client.put(P + "/script", json={"template": "python"}).status_code == 200
    (root / "analysis.py").write_text(SCRIPT)
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(P + "/report", json={}).status_code == 201
    compared = (root / "comparison.json").read_bytes()
    assert "Inconsistent reporting" not in client.get(P + "/report").text
    ids = [t["item"]["id"] for t in client.get(P + "/targets").json()][-3:]
    decide = lambda *members: client.post(P + "/same-results/decisions", json={"action": "same", "members": list(members)})  # noqa: E731
    assert decide(ids[0], ids[2]).status_code == 200
    assert client.put(P + "/report", json={}).status_code == 200
    assert "Inconsistent reporting" not in client.get(P + "/report").text  # linked, and they agree
    assert decide(*ids).status_code == 200
    problem(client.put(P + "/archive"), 409, "report_stale")
    assert client.put(P + "/report", json={}).status_code == 200
    section = client.get(P + "/report").text.split('<section id="inconsistent-reporting"')[1].split("</section>")[0]
    assert f"<b>48.2</b> ({ids[0]}), <b>8.2</b> ({ids[1]}), <b>48.20</b> ({ids[2]})" in section and "&lt;b&gt;Share" in section
    archived = client.put(P + "/archive")
    assert archived.status_code == 201, archived.text
    assert json.loads((root / "comparison.json").read_bytes())["rows"] == json.loads(compared)["rows"]


def test_main_claims_show_how_their_numbers_compared(client, pkg):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    assert client.put(P + "/script", json={"template": "python"}).status_code == 200
    (root / "analysis.py").write_text(SCRIPT)
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(P + "/report", json={}).status_code == 201
    assert "Main claims" not in client.get(P + "/report").text
    rows = json.loads((root / "comparison.json").read_bytes())["rows"]
    number = next(r for r in rows if r["type"] == "number")
    table = next((r for r in rows if r["type"] == "table"), None)
    direct = [number["target"]] + ([f"{table['target']}[1,1]"] if table else [])
    assert client.post(P + "/main-claims/items", json={"quotes": REF, "direct": direct}).status_code == 201
    problem(client.put(P + "/archive"), 409, "report_stale")
    assert client.put(P + "/report", json={}).status_code == 200
    section = client.get(P + "/report").text.split('<section id="main-claims"')[1].split("</section>")[0]
    assert "A person chose the claims." in section and "Directly supported by" in section
    assert f'<a href="#target-{number["target"]}">' in section and f'class="st st-{number["status"]}"' in section
    if table:
        assert f'class="st st-{table["cells"][1][1]["status"]}"' in section and "row 1 column 1" in section
    assert json.loads((root / "comparison.json").read_bytes())["rows"] == rows
    assert client.patch(P + f"/targets/{number['target']}", json={"note": "Checked"}).status_code == 200  # changes nothing that was compared
    assert client.put(P + "/report", json={}).status_code == 200
    assert "not compared" not in client.get(P + "/report").text.split('<section id="main-claims"')[1].split("</section>")[0]
    archived = client.put(P + "/archive")
    assert archived.status_code == 201, archived.text
    with zipfile.ZipFile(root / archived.json()["path"]) as z:
        exported = z.read(next(n for n in z.namelist() if n.endswith("report.html"))).decode()
    assert "SHA-256" in exported.split('<section id="main-claims"')[1].split("</section>")[0]


def test_archive_missing(client, pkg):
    problem(client.get(f"/v1/packages/{pkg}/archive"), 409, "archive_missing")
    problem(client.get(f"/v1/packages/{pkg}/report"), 409, "report_missing")


def test_provenance_graph(client, pkg):
    import re

    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    client.post(P + "/inputs", json={"path": str(Path(__file__).parent / "fixtures" / "data.csv")})
    client.post(P + "/fulltexts", json={"path": str(Path(__file__).parent / "fixtures" / "paper.pdf")})  # used by no target
    client.post(P + "/actions", json={"kind": "transform", "summary": "Load and clean", "refs": [{"extraction": "ex-paper-tei", "id": "sec2.p1.s2"}],
                                      "inputs": ["in-data.csv"]})
    client.patch(P + "/actions/A01", json={"depends_on": ["A02"]})
    assert client.put(P + "/script", json={"template": "python", "on_modified": "overwrite"}).status_code == 200
    (root / "analysis.py").write_text(SCRIPT)
    wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])
    client.put(P + "/report", json={})
    html = (root / "report.html").read_text()
    svg = html[html.index('<div class="dagwrap">'):html.index("</svg>", html.index('<div class="dagwrap">'))]
    assert 'width="1040"' in svg  # fixed width: no sideways scrolling
    layers = re.findall(r'class="layer"[^>]*>([^<]+)<', svg)
    # OUT (collect results) is pruned too: each target is attributed to the action that computes it
    assert layers == ["sources", "full texts", "extractions", "passages", "steps 1", "steps 2", "steps 3", "targets"]
    # targets are final nodes: no edge leaves a target
    # pruned: the unused PDF full text leads to no target
    assert "paper.pdf" not in svg and "paper.tei.xml" in svg
    assert 'data-from="t:' not in svg and all(f'data-node="t:T00{i}"' in svg for i in range(1, 5))
    # the trace of T001 reaches its text, the procedure, the data file and the sources
    # each passage is printed once, in the appendix; the trace links to it
    trace = html.split('<tr id="target-T001">')[1].split("</details>")[0]
    assert 'href="#passage-ex-paper-tei-sec2.p1.s2"' in trace and "Load and clean" in trace and "everything" in trace
    passages = html.split('<section id="passages"')[1].split("</section>")[0]
    assert "The effect was significant" in passages and "Used by T001" in passages
    assert "inputs/data.csv" in trace and "fulltext/paper.tei.xml" in trace and "doi:10.1371/journal.pbio.1002106" in trace
    lineage = json.loads(html.split('id="lineage">')[1].split("</script>")[0])
    assert "in:inputs/data.csv" in lineage["t:T001"] and "paper" in lineage["t:T001"]


@respx.mock
def test_symlinks_never_reach_the_archive(client, pkg, tmp_path):
    """Issue #91: a symlink in the package (to an SSH key, say) is neither registered nor archived."""
    import os

    from reprocrowd.package import Registry, sha256_file

    from test_api import mock_openalex
    from test_submit import ready

    mock_openalex()
    P = f"/v1/packages/{pkg}"
    root = ready(client, pkg)
    secret = tmp_path / "id_ed25519"
    secret.write_text("PRIVATE KEY")
    os.symlink(secret, root / "outputs" / "log.txt")
    assert client.post(f"{P}:sync").status_code == 200
    assert "outputs/log.txt" not in {r["path"] for r in client.get(P + "/manifest").json()["resources"]}

    # registered by hand (or by an older version): validation fails, so no archive
    with Registry().get(pkg).edit() as m:
        m.resources.append(m.resources[-1].model_copy(update={"name": "out-log", "path": "outputs/log.txt", "bytes": secret.stat().st_size,
                                                              "hash": "sha256:" + sha256_file(secret)}))
    report = client.get(P + "/validation").json()
    assert not report["valid"] and any("symbolic link" in e["message"] for e in report["errors"]), report
    problem(client.put(P + "/archive"), 409, "package_invalid")

    # nor a FIFO, which would hang the integrity check
    (root / "outputs" / "log.txt").unlink()
    if hasattr(os, "mkfifo"):
        os.mkfifo(root / "outputs" / "log.txt")
        report = client.get(P + "/validation").json()
        assert any("not a regular file" in e["message"] for e in report["errors"]), report
        (root / "outputs" / "log.txt").unlink()

    # the same for the JSON Schema a resource names
    with Registry().get(pkg).edit() as m:
        m.resources = [r for r in m.resources if r.name != "out-log"]
        schema_of = next(r for r in m.resources if r.jsonSchema)
        schema_of.jsonSchema = "outputs/schema.json"
    name = schema_of.name
    os.symlink(secret, root / "outputs" / "schema.json")
    report = client.get(P + "/validation").json()
    assert any(e["resource"] == name and "outputs/schema.json is a symbolic link" in e["message"] for e in report["errors"]), report
    (root / "outputs" / "schema.json").unlink()
    if hasattr(os, "mkfifo"):
        os.mkfifo(root / "outputs" / "schema.json")
        report = client.get(P + "/validation").json()
        assert any(e["resource"] == name and "outputs/schema.json is not a regular file" in e["message"] for e in report["errors"]), report


def test_report_text_helpers():
    """report.html renders free text as paragraphs and lists (escaped), and collapses target IDs into ranges."""
    from reprocrowd.report import id_ranges, prose, shortdate, shorthash, status_groups

    html = str(prose("Bottom line <b>here</b>.\nSecond line.\n\nWhat reproduced:\n- one\n- two & three\n\nTail."))
    assert html == ('<p>Bottom line &lt;b&gt;here&lt;/b&gt;. Second line.</p>\n<p class="listhead">What reproduced</p>\n'
                    '<ul><li>one</li><li>two &amp; three</li></ul>\n<p>Tail.</p>')
    assert str(prose("")) == "" and str(prose(None)) == ""
    assert id_ranges(["T003", "T001", "T002", "T007", "T009", "T010", "X"]) == ["T001–T003", "T007", "T009–T010", "X"]
    assert status_groups({"T1": "unverifiable_blocked (comparison: missing)", "T2": "unverifiable_blocked", "T3": "match"}) == [
        ("unverifiable_blocked", "∅ not checked", 2), ("match", "✓ match", 1)]
    assert shortdate("2026-12-04T12:25:27.704681+00:00") == "4 Dec 2026, 12:25 UTC" and shorthash("sha256:abcdef0123456789") == "abcdef012345"


def test_target_links_skip_removed_targets():
    """A blocker can name a target that was removed when the targets were refrozen: only frozen targets are linked."""
    from reprocrowd.report import template_env

    tpl = template_env().from_string('{% import "_report_macros.j2" as rm with context %}{{ rm.tid_links(ids) }}')
    html = tpl.render(ids=["T001", "T002", "T003"], targets={"T002": 1, "T003": 1})
    assert html == '<a href="#target-T002">T002–T003</a>, T001 <span class="sub">(no longer a target)</span>'


def test_results_that_did_not_match_come_with_the_furthest_off_first(client, pkg):
    """The order needs no script: the preview in the app has none. The keys let the report's own script sort by either error."""
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    # T001 prints 2.31, T002 yes, T003 512.4; T004 is a figure the script doesn't write
    for expected in ("0.00", "5.00", "100"):  # T005 to T007
        assert client.post(P + "/targets", json={"type": "number", "description": "n", "expected": expected, "unreferenced": True, "note": "n"}).status_code == 201
    assert client.put(P + "/script", json={"template": "python"}).status_code in (200, 201)  # freezes these too
    results = [{"id": "T001", "value": 2.33}, {"id": "T002", "value": "no"}, {"id": "T003", "table": [["A", 512.9]]},
               {"id": "T005", "value": 0.03}, {"id": "T006", "value": 5.5}, {"id": "T007", "value": 104}]
    (root / "analysis.py").write_text(f"import json, os\nos.makedirs('outputs', exist_ok=True)\njson.dump({{'results': {results!r}}}, open('outputs/results.json', 'w'))\n")
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(P + "/report", json={}).status_code == 201
    html = (root / "report.html").read_text(encoding="utf-8")
    table = re.search(r'<table class="sortable">.*?</table>', html, re.S)[0]
    assert re.findall(r'<tr data-id="(T\d+)"(?: data-units="(\d+)")?', table) == [
        ("T006", "50"), ("T003", "5"), ("T007", "4"), ("T005", "3"), ("T001", "2"), ("T002", ""), ("T004", "")]
    assert "<button" not in table and re.findall(r'data-sort="(\w+)"', table) == ["id", "abs", "rel", "units"]
    assert re.findall(r'data-sort="(\w+)" aria-sort="descending"', table) == ["units"]
    zero = re.search(r'<tr data-id="T005".*?</tr>', table, re.S)[0]
    assert 'data-abs="0.03"' in zero and "data-rel" not in zero and ">0.03</td>" in zero and ">—</td>" in zero  # no % of a printed 0
    assert table.count("<tr") == 8 and html.count('class="sortable"') == 1
