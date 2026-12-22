"""The report shows results under the findings (bundles) they belong to. For display only."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from reprocrowd.curation import Curation
from reprocrowd.findings import by_finding
from reprocrowd.package import Registry
from reprocrowd.schemas.curation import Target, TargetBundle
from test_automation import client, new_package, post, settle  # noqa: F401  (client is a fixture)
from test_original_code_run import configure, run_job
from test_original_code_stage1 import mapping, pkg_a, target  # noqa: F401


def bundle(id, description, parent=None, **more):
    return TargetBundle(id=id, parent=parent, description=description, **more)


DIFFERENCE = bundle("B001", "Difference in gain", measure="mean difference", method="paired t-test")
GROUP = bundle("B002", "Gain in group A", "B001", measure="mean")
OTHER = bundle("B003", "Attrition")
BUNDLES = [DIFFERENCE, GROUP, OTHER]


def number(id, description, bundle=None, role=None):
    return Target(id=id, type="number", description=description, expected="1", unreferenced=True, note="n", bundle=bundle, role=role)


TARGETS = {t.id: t for t in [
    number("T001", "Participants"),
    number("T002", "Gain in group A", "B002", "point"),
    number("T003", "Difference in gain", "B001", "point"),
    number("T004", "Attrition", "B003", "percent"),
    number("T005", "Difference in gain, lower bound of the interval (95% CI)", "B001", "interval_lower"),
    number("T006", "Gain in group A, standard deviation", "B002", "sd"),
    number("T007", "Reworded by a person", "B001", "p_value"),
    Target(id="T008", type="categorical", description="Difference in gain", expected="significant", unreferenced=True, note="n", bundle="B001"),
]}


def shown(ids):
    return [(line.depth, line.bundle.id if line.bundle else line.row.target, line.text)
            for line in by_finding([SimpleNamespace(target=i) for i in ids], BUNDLES, TARGETS)]


def test_results_go_under_their_findings():
    assert shown(TARGETS) == [
        (0, "T001", "Participants"),
        (0, "B001", ""), (1, "T003", "Mean difference"), (1, "T005", "Lower bound of the interval (95% CI)"), (1, "T007", "Reworded by a person"),
        (1, "T008", "Finding"),
        (1, "B002", ""), (2, "T002", "Mean"), (2, "T006", "Standard deviation"),
        (0, "T004", "Attrition"),
    ]


def test_a_finding_with_one_result_shown_has_no_heading():
    # T002 alone in B002: it stands in B001 by its whole description, and by itself when nothing else of B001 is shown.
    assert shown(["T002", "T003"]) == [(0, "B001", ""), (1, "T003", "Mean difference"), (1, "T002", "Gain in group A")]
    assert shown(["T002"]) == [(0, "T002", "Gain in group A")]


def test_rows_without_findings_stay_as_they_are():
    rows = [SimpleNamespace(target=i) for i in ("T004", "T001", "T009")]  # T009: no longer a target
    assert [line.row for line in by_finding(rows, [], TARGETS)] == rows


def headings(html):
    """The headings and target IDs of the results, in the report's order."""
    return re.findall(r'<tr class="(finding[^"]*)"|<tr(?: class="[^"]*")? id="target-(T\d+)"', html)


def group(pkg, roles):
    """Put targets in B001, each with its role; None keeps a target out of it."""
    cur = Curation(pkg, "targets")
    with pkg.locked():
        f = cur.load()
        f.bundles = [DIFFERENCE]
        targets = [*f.manual, *(e.base for run in f.llm_runs for e in run.entries)]
        for t in targets:
            if t.id in roles:
                t.bundle, t.role = "B001", roles[t.id]
        cur._save(f)


@pytest.mark.parametrize("grouped", [False, True])
def test_a_recreation_report_groups_results_without_changing_the_comparison(client, tmp_path, grouped):
    url = new_package(client, tmp_path)
    post(client, url, action="start", mode="review_targets")
    assert settle(client, url)["problem"]["code"] == "targets_review"
    pkg = Registry().get(url.rsplit("/", 1)[1])
    if grouped:
        group(pkg, {"T001": "point", "T003": None})  # T003 is a table
    post(client, url, action="resume", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    comparison = json.loads(pkg.path("comparison.json").read_bytes())
    assert [(r["target"], r["status"]) for r in comparison["rows"]] == [("T001", "match"), ("T002", "match"), ("T003", "match")]
    html = pkg.path("report.html").read_text(encoding="utf-8")
    assert headings(html) == ([("finding", ""), ("", "T001"), ("", "T003"), ("", "T002")] if grouped else [("", "T001"), ("", "T002"), ("", "T003")])


@pytest.mark.parametrize("grouped", [False, True])
def test_a_computational_report_groups_results_without_changing_the_verdict(client, pkg_a, tmp_path, grouped):
    url = f"/v1/packages/{pkg_a.id}"
    for value, text in (("42", "Difference in gain"), ("7", "Difference in gain, standard error"), ("3", "Participants")):
        assert client.post(url + "/targets", json=target(value, description=text)).status_code == 201
    if grouped:
        group(pkg_a, {"T001": "point", "T002": "se"})
    configure(client, pkg_a, tmp_path, {"a.py": "from pathlib import Path\nPath('res.csv').write_text('n,se,k\\n42,7,3\\n')\n"}, targets=[],
              mappings=[mapping(i, artifact_relpath="res.csv", selector={"row": 1, "column": c}) for i, c in (("T001", "n"), ("T002", "se"), ("T003", "k"))])
    assert run_job(client, pkg_a, url)["status"] == "succeeded"
    assert client.put(url + "/report", json={}).status_code == 201
    claims = json.loads(pkg_a.path("verdict.json").read_bytes())["claims"]
    assert [(c["target_id"], c["status"]) for c in claims] == [("T001", "verified"), ("T002", "verified"), ("T003", "verified")]
    html = pkg_a.path("report.html").read_text(encoding="utf-8")
    rows = ([("finding", "")] if grouped else []) + [("", "T001"), ("", "T002"), ("", "T003")]
    assert headings(html)[:len(rows)] == rows  # the exploratory comparison further down has the headings too, but no anchors
    assert ('title="Difference in gain, standard error">Standard error<' in html) == grouped
