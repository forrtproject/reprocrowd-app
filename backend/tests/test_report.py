import json
import re
import zipfile
from pathlib import Path

import pytest
import respx
from frictionless import validate
from lxml import html as lxml_html

from fake_snakemake import snakefile
from test_api import problem
from test_jobs import wait
from test_run import FIXTURES, REF, SCRIPT, package_with_targets


def test_report_and_archive(client, pkg, tmp_path):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    client.post(P + "/targets", json={"type": "categorical", "description": "<script>alert(1)</script>", "expected": "x", "refs": REF})
    assert client.put(P + "/script", json={"template": "snakemake"}).status_code == 200  # the target reaches results_schema.json
    problem(client.put(P + "/report", json={}), 409, "results_missing")
    (root / "Snakefile").write_text(snakefile(SCRIPT.replace('"Yes"', '"  YeS  "')))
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
    assert "report.html" in names and "outputs/results.json" in names and not any(n.startswith(("jobs/", "archive/", ".git", ".reprocrowd/")) for n in names)
    assert manifest["reprocrowd"]["archive"]["sha256"] == info["sha256"]
    extracted = tmp_path / "unzipped"
    zipfile.ZipFile(z).extractall(extracted)
    assert validate(str(extracted / "datapackage.json")).valid  # a self-contained Frictionless package
    dl = client.get(P + "/archive")
    assert dl.headers["content-type"] == "application/zip" and dl.content[:2] == b"PK"

    (root / "fulltext" / "paper.tei.xml").write_text("<TEI/>")  # tampered source
    e = problem(client.put(P + "/archive"), 409, "package_invalid")
    assert e["errors"]


def test_report_names_added_files_and_survives_an_unknown_template(client, pkg):
    """Files added after the run are reported apart from changed ones; the provenance legend has every status; a script
    whose template this version doesn't know (none to name its command) still gets a report that says so."""
    from reprocrowd.package import Registry
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    (root / "Snakefile").write_text(snakefile(SCRIPT))
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(P + "/report", json={}).status_code == 201
    html = (root / "report.html").read_text()
    assert "<li>Inputs and scripts: none</li><li>Files added: none</li>" in html
    legend = html.split('<p class="legend">')[1].split("</p>")[0]
    assert all(f">{s}</span>" in legend for s in ("match", "partial", "deviation", "missing", "figure", "unparsable"))
    assert "Re-run with <code>" in html and "<dt>Pipeline</dt><dd>Python Snakemake pipeline · <code>" in html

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
    assert client.put(P + "/script", json={"template": "snakemake"}).status_code == 200
    (root / "Snakefile").write_text(snakefile(SCRIPT))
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
    assert client.put(P + "/script", json={"template": "snakemake"}).status_code == 200
    (root / "Snakefile").write_text(snakefile(SCRIPT))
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


def test_provenance_graph(client, pkg):
    import re

    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    client.post(P + "/inputs", json={"path": str(Path(__file__).parent / "fixtures" / "data.csv")})
    client.post(P + "/fulltexts", json={"path": str(Path(__file__).parent / "fixtures" / "paper.pdf")})  # used by no target
    client.post(P + "/actions", json={"kind": "transform", "summary": "Load and clean", "refs": [{"extraction": "ex-paper-tei", "id": "sec2.p1.s2"}],
                                      "inputs": ["in-data.csv"]})
    client.patch(P + "/actions/A02", json={"produces": ["T002"]})  # T002 names no step in the results: the plan's producer
    assert client.put(P + "/script", json={"template": "snakemake", "on_modified": "overwrite"}).status_code == 200
    (root / "Snakefile").write_text(snakefile(SCRIPT))
    wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])
    client.put(P + "/report", json={})
    html = (root / "report.html").read_text()
    svg = html[html.index('<div class="dagwrap">'):html.index("</svg>", html.index('<div class="dagwrap">'))]
    assert 'width="1040"' in svg  # fixed width: no sideways scrolling
    layers = re.findall(r'class="layer"[^>]*>([^<]+)<', svg)
    # OUT (collect results) is pruned too: each target is attributed to the action that computes it. Which step uses which is
    # read from the workflow code alone, and this Snakefile has no rule for any step, so the steps are one layer.
    assert layers == ["sources", "full texts", "extractions", "passages", "steps", "targets"]
    # targets are final nodes: no edge leaves a target
    # pruned: the unused PDF full text leads to no target
    assert "paper.pdf" not in svg and "paper.tei.xml" in svg
    assert 'data-from="t:' not in svg and all(f'data-node="t:T00{i}"' in svg for i in range(1, 5))
    # the trace of T002 reaches its text, the procedure, the data file and the sources
    # each passage is printed once, in the appendix; the trace links to it
    trace = html.split('<tr id="target-T002">')[1].split("</details>")[0]
    assert 'href="#passage-ex-paper-tei-sec2.p1.s2"' in trace and "Load and clean" in trace and "everything" not in trace
    passages = html.split('<section id="passages"')[1].split("</section>")[0]
    assert "The effect was significant" in passages and "Used by T002" in passages
    assert "inputs/data.csv" in trace and "fulltext/paper.tei.xml" in trace and "doi:10.1371/journal.pbio.1002106" in trace
    lineage = json.loads(html.split('id="lineage">')[1].split("</script>")[0])
    assert "in:inputs/data.csv" in lineage["t:T002"] and "paper" in lineage["t:T002"]
    assert "s:A01" in lineage["t:T001"] and "s:A02" not in lineage["t:T001"]  # no edge between the steps


def test_provenance_layers_follow_known_step_edges(client, pkg):
    """Where the edges between steps are known (original code: its entrypoints' depends_on), each step is one layer below the
    deepest step it uses, and its trace reaches them; without edges, all steps are one layer."""
    from reprocrowd import provenance
    from reprocrowd.extractions import Passages
    from reprocrowd.package import Registry
    from reprocrowd.schemas.exports import AnalysisPlan, PlanStep

    package_with_targets(client, pkg)
    package = Registry().get(pkg)
    plan = AnalysisPlan(steps=[PlanStep(id=i, kind="analysis", summary=i, produces=p) for i, p in
                               (("E01", []), ("E02", []), ("E03", ["T001"]), ("E04", ["T002"]))])
    rows = [provenance.TargetNode(t, t, "match", "match") for t in ("T001", "T002")]
    edges = {"E02": ["E01"], "E03": ["E02", "E01", "E09"], "E04": ["E04"]}  # an unknown step and a self-edge don't count
    g = provenance.build(package.load(), Passages(package), plan, rows, {}, {}, step_edges=edges)
    assert [name for name, _ in g.layers if name.startswith("steps")] == ["steps 1", "steps 2", "steps 3"]
    assert [d["id"] for d in provenance.trace(g, "T001")["step"]] == ["E01", "E02", "E03"]
    assert [d["id"] for d in provenance.trace(g, "T002")["step"]] == ["E04"]
    flat = provenance.build(package.load(), Passages(package), plan, rows, {}, {})
    assert [name for name, _ in flat.layers if name.startswith("steps")] == ["steps"]
    assert [d["id"] for d in provenance.trace(flat, "T001")["step"]] == ["E03"]
    assert provenance.step_depths(plan.steps, {"E01": ["E02"], "E02": ["E01"]}) in ({"E01": 2, "E02": 1, "E03": 1, "E04": 1},
                                                                                    {"E01": 1, "E02": 2, "E03": 1, "E04": 1})


def test_provenance_edges_come_from_the_workflow_code(client, pkg, monkeypatch):
    """A recreation's step-to-step edges are read from its Snakefile, where the plan names none: A02 uses A01's output, so
    T002's trace reaches A01, and the steps are layered. The plan still gives the steps' passages and open settings."""
    from fake_snakemake import implement
    from reprocrowd import step_settings
    from reprocrowd.package import Registry

    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    client.post(P + "/actions", json={"kind": "transform", "summary": "Clean the trials", "refs": [{"extraction": "ex-paper-tei", "id": "sec2.p1.s2"}]})
    client.patch(P + "/actions/A01", json={"produces": ["T001", "T003", "T004"]})
    client.patch(P + "/actions/A02", json={"produces": ["T002"]})
    assert client.put(P + "/script", json={"template": "snakemake", "on_modified": "overwrite"}).status_code == 200
    plan = json.loads((root / "analysis_plan.json").read_text())
    assert [s["id"] for s in plan["steps"]] == ["A01", "A02", "OUT"] and "A01" not in json.dumps(plan["steps"][1])
    step_settings.add(Registry().get(pkg), {"actions": ["A02"], "aspect": "other", "question": "Which trials are too slow?"})
    text = (root / "Snakefile").read_text()
    wired = 'rule a02:\n    input: "outputs/.steps/A01.done"\n'
    text = re.sub(r"rule a02:\n    input: \[\]\n", wired, text)
    assert wired in text
    (root / "Snakefile").write_text(implement(text, {"OUT": SCRIPT.replace('"value": "Yes"}', '"value": "Yes", "step": "A02"}')}))
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(P + "/report", json={}).is_success
    html = (root / "report.html").read_text()
    svg = html[html.index('<div class="dagwrap">'):html.index("</svg>", html.index('<div class="dagwrap">'))]
    assert 'data-from="s:A01" data-to="s:A02"' in svg
    assert [x for x in re.findall(r'class="layer"[^>]*>([^<]+)<', svg) if x.startswith("steps")] == ["steps 1", "steps 2"]
    lineage = json.loads(html.split('id="lineage">')[1].split("</script>")[0])
    assert "s:A01" in lineage["t:T002"] and "s:A02" not in lineage["t:T001"]
    trace = html.split('<tr id="target-T002">')[1].split("</details>")[0]
    assert 'href="#passage-ex-paper-tei-sec2.p1.s2"' in trace and "Clean the trials" in trace and "everything" in trace
    provenance_text = html.split('<section id="provenance"')[1].split("</section>")[0]
    assert "read from the workflow code (<code>Snakefile</code>)" in provenance_text
    assert "changed since the run" not in provenance_text
    plan_section = html.split('<section id="plan"')[1].split("</section>")[0]
    assert "<code>analysis_plan.json</code>" in plan_section and "<code>Snakefile</code>" in plan_section
    a02 = plan_section.split('id="step-A02"')[1].split('<div class="ep"')[0]
    assert 'href="#passage-ex-paper-tei-sec2.p1.s2"' in a02 and "Which trials are too slow?" in a02

    # The workflow file edited after the run: refresh_html refuses until the report is made again, and that report says that
    # the graph shows the file on disk, not the run's
    from reprocrowd import code_dag, report
    from reprocrowd.errors import ApiError

    snakefile = (root / "Snakefile").read_text()
    (root / "Snakefile").write_text(snakefile + "\n# edited after the run\n")
    with pytest.raises(ApiError) as refused:
        report.refresh_html(Registry().get(pkg))
    assert refused.value.code == "report_stale"
    assert client.put(P + "/report", json={}).is_success
    html = (root / "report.html").read_text()
    provenance_text = html.split('<section id="provenance"')[1].split("</section>")[0]
    assert 'data-from="s:A01" data-to="s:A02"' in html
    assert "<code>Snakefile</code> changed since the run (edited, added or removed)" in provenance_text
    assert "may not be the code the run used" in provenance_text
    (root / "Snakefile").write_text(snakefile)
    assert client.put(P + "/report", json={}).is_success
    assert "changed since the run" not in (root / "report.html").read_text()

    # Code that names none of the plan's steps (or can't be read or settled): no edges, and the report says the wiring is unknown
    monkeypatch.setattr(code_dag, "extract_snakemake_dag", lambda source, step_ids: {})
    html = report.render_html(Registry().get(pkg))
    assert 'data-from="s:A01" data-to="s:A02"' not in html
    assert "The app couldn't establish which step uses which from the workflow code" in html.split('<section id="provenance"')[1]
    assert "but the app couldn't establish it from there" in html.split('<section id="plan"')[1].split("</section>")[0]

    # Code that settles the wiring of only some of the plan's steps (no rule for one, or files it names in a way the scan
    # can't read): the report names the others, rather than claiming that all the wiring was read from the code
    monkeypatch.setattr(code_dag, "extract_snakemake_dag", lambda source, step_ids: {"A02": [], "OUT": ["A02"]})
    html = report.render_html(Registry().get(pkg))
    provenance_text = html.split('<section id="provenance"')[1].split("</section>")[0]
    assert "read from the workflow code (<code>Snakefile</code>)" in provenance_text
    assert "The app can't tell from <code>Snakefile</code> which steps A01 uses</span>" in provenance_text
    assert "it has no rule for it, or names files it uses in a way the app can't read" in provenance_text
    assert "That doesn't mean it is independent of them." in provenance_text
    assert "except for A01, whose wiring the app can't tell from it." in html.split('<section id="plan"')[1].split("</section>")[0]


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


def test_results_that_did_not_match_come_with_the_furthest_off_first(client, pkg):
    """The order needs no script: the preview in the app has none. The keys let the report's own script sort by either error."""
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    # T001 prints 2.31, T002 yes, T003 512.4; T004 is a figure the script doesn't write
    for expected in ("0.00", "5.00", "100"):  # T005 to T007
        assert client.post(P + "/targets", json={"type": "number", "description": "n", "expected": expected, "unreferenced": True, "note": "n"}).status_code == 201
    assert client.put(P + "/script", json={"template": "snakemake"}).status_code in (200, 201)  # freezes these too
    results = [{"id": "T001", "value": 2.33}, {"id": "T002", "value": "no"}, {"id": "T003", "table": [["A", 512.9]]},
               {"id": "T005", "value": 0.03}, {"id": "T006", "value": 5.5}, {"id": "T007", "value": 104}]
    (root / "Snakefile").write_text(snakefile(f"import json, os\nos.makedirs('outputs', exist_ok=True)\njson.dump({{'results': {results!r}}}, open('outputs/results.json', 'w'))\n"))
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


def test_workflow_provenance_renders_in_working_and_archived_reports(client, pkg, monkeypatch):
    """Both tracks show Pure AI / Edited AI / Custom provenance and per-component status without leaking private names in ZIPs."""
    import zipfile
    from reprocrowd import package_provenance
    from reprocrowd.package import Registry

    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    (root / "Snakefile").write_text(snakefile(SCRIPT))
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(P + "/report", json={}).status_code == 201
    custom_html = (root / "report.html").read_text(encoding="utf-8")
    assert 'class="workflow-mode">Custom</span>' in custom_html
    for name, expected in (("Inputs", "Not run"), ("Extraction", "Custom"), ("Code", "Custom"), ("Run", "Custom"), ("Report", "Custom")):
        assert f'<th scope="row">{name}</th><td>{expected}</td>' in custom_html

    # Simulate a pure-AI baseline, then an edit to targets (extraction only) and verify both states + redacted ZIP HTML.
    package = Registry().get(pkg)
    package_provenance.begin_auto(package, full=False, resumes=False)
    package.path(".reprocrowd/history/provenance.json").unlink(missing_ok=True)
    monkeypatch.setattr(package_provenance, "has_results", lambda _p: False)
    package_provenance.begin_auto(package, full=True, resumes=False, automation_id="2026-12-23T00:00:00+00:00")
    monkeypatch.undo()
    package_provenance.capture_baseline(package, automation_id="2026-12-23T00:00:00+00:00")
    assert client.put(P + "/report", json={}).status_code == 200
    pure_html = (root / "report.html").read_text(encoding="utf-8")
    assert 'class="workflow-mode">Pure AI</span>' in pure_html
    for name in ("Extraction", "Code", "Run", "Report"):
        assert f'<th scope="row">{name}</th><td>Pure AI</td>' in pure_html

    assert client.patch(P + "/targets/T001", json={"description": "edited t"},
                        headers={"Content-Type": "application/merge-patch+json"}).is_success
    assert client.put(P + "/report", json={}).status_code == 200
    edited_html = (root / "report.html").read_text(encoding="utf-8")
    assert 'class="workflow-mode">Edited AI</span>' in edited_html
    assert "Edited or rerun since the AI run: Extraction." in edited_html
    assert '<th scope="row">Extraction</th><td>Edited AI</td>' in edited_html
    for name in ("Code", "Run", "Report"):
        assert f'<th scope="row">{name}</th><td>Pure AI</td>' in edited_html

    info = client.put(P + "/archive").json()
    with zipfile.ZipFile(root / info["path"]) as z:
        archived_html = z.read("report.html").decode("utf-8")
        assert 'class="workflow-mode">Edited AI</span>' in archived_html
        assert "Edited or rerun since the AI run: Extraction." in archived_html
        prov_section = re.search(r'<div class="workflow-provenance">.*?</div>', archived_html, re.S)[0]
        for secret in ("targets.json", "actions.json", "paper.tei.xml"):
            assert secret not in prov_section


def test_original_code_report_shows_workflow_provenance(client, tmp_path):
    r = client.post("/v1/packages", json={"path": str(tmp_path / "orig"), "identifier": "10.5555/orig", "track": "original_code"})
    assert r.status_code == 201, r.text
    oid = r.json()["id"]
    OP = f"/v1/packages/{oid}"
    assert client.post(OP + "/fulltexts", json={"path": str(FIXTURES / "paper.tei.xml")}).status_code == 201
    assert client.post(OP + "/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"}).status_code == 201
    assert client.post(OP + "/targets", json={"type": "number", "description": "t", "expected": 2.31, "decimals": 2, "refs": REF}).status_code == 201
    assert client.post(OP + "/targets:freeze").is_success
    r_oc = client.put(OP + "/original-code", json={"source_bundle": {"source_url": "https://example.org/r"}, "author_root": "inputs", "entrypoints": []})
    assert r_oc.is_success, r_oc.text
    r_rep = client.put(OP + "/report", json={})
    assert r_rep.is_success, r_rep.text
    orig_html = (Path(client.get(OP).json()["path"]) / "report.html").read_text(encoding="utf-8")
    assert 'class="workflow-mode">Custom</span>' in orig_html
    for name, expected in (("Inputs", "Not run"), ("Extraction", "Custom"), ("Code", "Custom"), ("Run", "Custom"), ("Report", "Custom")):
        assert f'<th scope="row">{name}</th><td>{expected}</td>' in orig_html
    # the original code's step edges are its scripts' depends_on, never read from a workflow file nor reported unknown
    orig_provenance = orig_html.split('<section id="provenance"')[1].split("</section>")[0]
    assert "comes from each script's <code>depends_on</code> in <code>original_code.json</code>" in orig_provenance
    assert "couldn't establish" not in orig_provenance and "workflow code" not in orig_provenance
    assert "changed since the run" not in orig_provenance
