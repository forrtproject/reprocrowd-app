"""The scope of the check (#181, #9): every extracted target is selected unless a person leaves it out, with a reason if they give
one; the report states the scope by its headline and lists what was not checked, in the working and the shareable report, from
the frozen files alone. Coverage changes no status and no count."""
import io
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from reprocrowd import recipes
from reprocrowd.curation import Curation
from reprocrowd.schemas.common import LlmCall
from reprocrowd.schemas.curation import LlmEntry, LlmRun, Target
from test_api import problem
from test_jobs import wait
from test_original_code_e2e import cell, confined, py, report, verdict_of, writes  # noqa: F401
from test_original_code_run import configure, run_job
from test_original_code_stage1 import mapping, pkg_a, target  # noqa: F401
from test_run import FIXTURES

SCOPE = {"sections": ["sec3"]}


def anchors_resolve(html: str) -> None:
    """Every in-page link of a report points at exactly one element: the navigation works offline, in the ZIP too."""
    ids = re.findall(r'\sid="([^"]+)"', html)
    for href in set(re.findall(r'href="#([^"]+)"', html)):
        assert ids.count(href) == 1, (href, ids.count(href))


def section(html: str) -> str:
    return html.split('<section id="what-was-not-checked">')[1].split("</section>")[0]


def scope_line(html: str) -> str:
    """The scope line by the recreation's headline (the summary's short one comes first)."""
    return re.sub(r"\s+", " ", html.split('<section id="recreation">')[1].split('<p class="scope-line">')[1].split("</p>")[0])


def summary_scope(html: str) -> str:
    """The short scope line under this package's own badge in the summary."""
    s = html.split('<section id="summary">')[1].split("</section>")[0]
    assert s.count('<p class="scope-line">') == 1
    return re.sub(r"\s+", " ", s.split('<p class="scope-line">')[1].split("</p>")[0])


# ---------- Track B ----------


def recreation(client, pkg, *, leave_out: str | None, reason: str = "", drop_from_output: str | None = None):
    """A recreation whose targets come from one scoped model run; ``leave_out``: a target left out before the script step;
    ``drop_from_output``: a selected target the analysis doesn't compute."""
    return recreation_from(client, pkg, FIXTURES / "paper.tei.xml", leave_out=leave_out, reason=reason, drop_from_output=drop_from_output)


def recreation_from(client, pkg, source: Path, *, leave_out: str | None, reason: str = "", drop_from_output: str | None = None):
    P = f"/v1/packages/{pkg}"
    ft = client.post(P + "/fulltexts", json={"path": str(source)}).json()["name"]
    assert client.post(P + "/extractions", json={"method": "parse", "fulltext": ft, "name": "ex-paper-tei"}).status_code == 201
    run = client.post(P + "/targets/runs", json={"extraction": "ex-paper-tei", "scope": SCOPE})
    assert run.status_code == 201, run.text
    ids = [e["base"]["id"] for e in run.json()["entries"]]
    assert len(ids) >= 2, run.json()
    if leave_out:
        r = client.patch(f"{P}/targets/{leave_out}", json={"disabled": True, "disabled_reason": reason})
        assert r.status_code == 200 and r.json()["origin"]["disabled"], r.text
    selected = [i for i in ids if i != leave_out]
    client.post(P + "/actions", json={"kind": "analysis", "summary": "everything", "refs": [{"extraction": "ex-paper-tei", "id": "sec3.p1.s1"}],
                                      "produces": selected})
    assert client.put(P + "/script", json={"template": "python"}).status_code == 201
    targets = {t["item"]["id"]: t["item"] for t in client.get(P + "/targets").json()}
    out = []
    for i in selected:
        if i == drop_from_output:
            continue
        t = targets[i]
        out.append({"id": i, "table": [[row[0], *map(float, row[1:])] for row in t["expected"][1:]]} if t["type"] == "table"
                   else {"id": i, "value": float(t["printed"] or t["expected"]) if t["type"] == "number" else t["expected"]})
    root = Path(client.get(P).json()["path"])
    (root / "analysis.py").write_text("import json, os\nos.makedirs('outputs', exist_ok=True)\n"
                                      f"json.dump({{'results': {out!r}}}, open('outputs/results.json', 'w'))\n")
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    r = client.put(P + "/report", json={})
    assert r.status_code == 201, r.text
    return root, ids, r.json()


def test_a_perfect_subset_says_what_was_left_out_and_why(client, pkg):
    root, ids, result = recreation(client, pkg, leave_out="T002", reason="a robustness check, outside the main claims")
    n = len(ids) - 1
    assert result["summary"] == {"match": n}  # the subset matches perfectly
    html = (root / "report.html").read_text()
    assert f"{n} of {n} selected results compared automatically match the paper" in html
    assert scope_line(html).startswith(f"Scope: {n} selected results · 1 more extracted result was left out")
    assert 'href="#what-was-not-checked">What was not checked</a>' in scope_line(html)
    assert html.count('<p class="scope-line">') == 2  # the headline's, and the summary's short one
    assert summary_scope(html) == 'Scope: 1 extracted result was left out before checking · <a href="#what-was-not-checked">What was not checked</a>'
    s = section(html)
    assert 'id="left-out-T002"' in s and "Reason: a robustness check, outside the main claims" in s and "p value" in s
    assert "Selected but not checked (0)" in s and "None: every selected result was checked." in s
    assert "whether it did is not known" in s  # selecting everything extracted cannot show that extraction was complete
    assert "<b>run1</b>: shown 1 section of <code>ex-paper-tei</code>; not shown (sections: not in full): " in s  # the run's scope, with what it was not shown
    anchors_resolve(html)

    frozen = json.loads((root / "results_schema.json").read_text())
    assert [t["id"] for t in frozen["results"]] == [i for i in ids if i != "T002"]
    sel = frozen["selection"]
    assert sel["selected"] == [t["id"] for t in frozen["results"]] and sel["by_hand"] == []
    left, = sel["left_out"]
    assert (left["id"], left["left_out"], left["run"], left["reason"]) == ("T002", "entry", "run1", "a robustness check, outside the main claims")
    assert "expected" not in left and "printed" not in left  # identifies the result, without the reported value
    assert sel["extraction_runs"][0]["sections"] == ["sec3"] and not sel["extraction_runs"][0]["whole_document"]

    # The shareable ZIP has no curation history, and its report still states the scope and links to it
    archived = client.put(f"/v1/packages/{pkg}/archive")
    assert archived.status_code == 201, archived.text
    z = zipfile.ZipFile(root / archived.json()["path"])
    assert "targets.json" not in z.namelist()
    zipped = z.read("report.html").decode()
    assert section(zipped) == section(html) and scope_line(zipped) == scope_line(html)
    anchors_resolve(zipped)
    assert json.loads(z.read("results_schema.json"))["selection"] == sel

    # The report states the scope at the time of the check: later curation changes it only once the targets are frozen again
    P = f"/v1/packages/{pkg}"
    assert client.patch(f"{P}/targets/T002", json={"disabled_reason": "changed later"}).status_code == 200
    assert client.put(P + "/report", json={}).status_code == 200
    assert "changed later" not in (root / "report.html").read_text()
    assert client.get(f"{P}/targets/T002").json()["origin"]["disabled_reason"] == "changed later"


def test_an_incomplete_run_lists_the_selected_results_it_did_not_check(client, pkg):
    root, ids, result = recreation(client, pkg, leave_out=None, drop_from_output="T001")
    assert result["summary"]["missing"] == 1
    html = (root / "report.html").read_text()
    line = scope_line(html)
    assert f"Scope: {len(ids)} selected results · every extracted result selected · 1 of the selected could not be checked" in line
    # the badge line counts a missing result as no match, so the summary's short line says it could not be checked
    assert summary_scope(html) == 'Scope: every extracted result was selected · 1 of the selected could not be checked · <a href="#what-was-not-checked">What was not checked</a>'
    s = section(html)
    assert "Left out before the check (0)" in s and "None: every extracted result was selected." in s
    assert "Not in the reproduction&#39;s output" in s and 'href="#target-T001"' in s
    anchors_resolve(html)


def test_a_reason_is_kept_only_while_the_target_is_left_out_and_never_for_a_manual_one(client, pkg):
    P = f"/v1/packages/{pkg}"
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.tei.xml")})
    client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"})
    assert client.post(P + "/targets/runs", json={"extraction": "ex-paper-tei"}).status_code == 201
    assert client.patch(f"{P}/targets/T001", json={"disabled": True, "disabled_reason": "  not a finding  "}).json()["origin"]["disabled_reason"] == "not a finding"
    assert client.patch(f"{P}/targets/T001", json={"disabled": False}).json()["origin"]["disabled_reason"] is None
    problem(client.patch(f"{P}/targets/T001", json={"disabled_reason": "kept anyway"}), 422, "reason_without_disable")
    assert client.patch(f"{P}/targets/T001", json={"disabled": True}).json()["origin"].get("disabled_reason") is None
    r = client.patch(f"{P}/targets/runs/run1", json={"disabled": True, "disabled_reason": "wrong section"})
    assert r.status_code == 200 and r.json()["disabled_reason"] == "wrong section"
    assert client.get(f"{P}/targets/T002").json()["origin"]["disabled_reason"] == "wrong section"  # the run's reason
    assert client.patch(f"{P}/targets/runs/run1", json={"disabled": False}).json()["disabled_reason"] is None
    problem(client.patch(f"{P}/targets/runs/run1", json={"disabled": False, "disabled_reason": "x"}), 422, "reason_without_disable")
    manual = client.post(P + "/targets", json={"type": "number", "description": "x", "expected": 1, "unreferenced": True, "note": "n"}).json()
    problem(client.patch(f"{P}/targets/{manual['id']}", json={"disabled_reason": "x"}), 409, "manual_item")


# ---------- Track A ----------


def _left_out_llm_target(pkg, tid: str, reason: str | None) -> None:
    """An extracted target a person left out (Track A packages here have no extraction, so the run is written directly)."""
    cur = Curation(pkg, "targets")
    with pkg.locked():
        f = cur.load()
        call = LlmCall(id="targets-x", task="targets", profile="ok", argv=["fake"], model="fake-1", effort="low", recipe=recipes.default("targets").use(),
                       prompt="(not kept)", output="{}", started_at=datetime.now(timezone.utc), duration_ms=1)
        t = Target.model_validate(target("9.9", description="a secondary estimate") | {"id": tid})
        f.llm_runs.append(LlmRun[Target](id="run1", request={"extraction": "ex-gone", "scope": {"sections": [], "items": []}}, call=call,
                                         entries=[LlmEntry[Target](base=t, disabled=True, disabled_reason=reason)]))
        cur._save(f)


def headline(html: str) -> str:
    """Track A: the headline paragraph after the verdict line."""
    return re.sub(r"\s+", " ", html.split('<p class="verdict-line">')[1].split('<p class="prose">')[1].split("</p>")[0])


@pytest.mark.parametrize("second", ["confirmed", "unmapped", "unconfirmed"])
def test_track_a_states_its_scope_and_what_was_not_checked(confined, pkg_a, tmp_path, second):
    complete = second == "confirmed"
    url = f"/v1/packages/{pkg_a.id}"
    for t in (target("42"), target("7")):
        assert confined.post(url + "/targets", json=t).status_code == 201
    _left_out_llm_target(pkg_a, "T003", "a robustness check")
    m2 = {"confirmed": {"confirmed_by": "Reviewer"}, "unconfirmed": {"outputs_seen": True}}  # a person wrote it with the outputs in view
    mappings = [cell("T001", confirmed_by="Reviewer")] + (
        [mapping("T002", artifact_relpath="res.csv", selector={"row": 1, "col": "m"}, **m2[second])] if second in m2 else [])
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n,m\n42,7\n")}, entrypoints=[py()], mappings=mappings, targets=[])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    before = verdict_of(confined, url)
    report(confined, url)
    v = json.loads(pkg_a.path("verdict.json").read_text())
    assert v["disabled_targets"] == ["T003"] and v["total_targets"] == 2
    assert v["counts"]["verified"] == (2 if complete else 1) and v["counts"]["unverifiable_blocked"] == (0 if complete else 1)
    before["basis"].pop("created_at")
    after = verdict_of(confined, url)
    after["basis"].pop("created_at")
    assert after == before  # coverage changes no verdict

    html = pkg_a.path("report.html").read_text()
    assert html.count('<p class="scope-line">') == 1  # only the summary's short line; the headline links from its sentence
    assert summary_scope(html) == 'Scope: 1 extracted result was left out before checking · <a href="#what-was-not-checked">What was not checked</a>'
    line = headline(html)
    assert line.startswith("Of 2 selected results reported in the paper")
    assert line.endswith('1 more extracted result was left out before checking. <a href="#what-was-not-checked">What was not checked</a>')
    s = section(html)
    assert 'id="left-out-T003"' in s and "Reason: a robustness check" in s and "a secondary estimate" in s
    assert "2 selected targets were added by hand or imported (T001–T002)" in s
    assert "<b>run1</b>: shown the whole of <code>ex-gone</code>" in s
    if complete:
        assert "None: every selected result was checked." in s
    elif second == "unmapped":
        assert "<h4>Could not be computed (1)</h4>" in s and "Awaiting a person" not in s
        assert 'Not located in the code&#39;s output (1): <a href="#target-T002">T002</a>' in s and 'href="#not-checked"' in s
    else:
        assert "<h4>Awaiting a person (1)</h4>" in s and "Could not be computed" not in s
        assert 'awaiting a person&#39;s review (1): <a href="#target-T002">T002</a>' in s
    anchors_resolve(html)

    archived = confined.put(url + "/archive")
    assert archived.status_code == 201, archived.text
    z = zipfile.ZipFile(io.BytesIO(pkg_a.path(archived.json()["path"]).read_bytes()))
    zipped = z.read("report.html").decode()
    assert section(zipped) == s
    anchors_resolve(zipped)


def test_an_older_frozen_file_says_the_scope_was_not_recorded(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")}, entrypoints=[py()], mappings=[cell("T001", confirmed_by="Reviewer")])
    frozen = json.loads(pkg_a.path("results_schema.json").read_text())
    frozen.pop("selection")
    with pkg_a.edit() as m:  # as written before the selection was kept
        from reprocrowd.schemas.exports import ResultsSchema
        from reprocrowd.schemas.manifest import OtherMeta
        from reprocrowd.schemas.common import now
        pkg_a.write_json(m, "results-schema", "results_schema.json", ResultsSchema.model_validate(frozen), schema="results-schema",
                         meta=OtherMeta(kind="export", added_at=now()))
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    report(confined, url)
    html = pkg_a.path("report.html").read_text()
    assert headline(html).endswith('at the precision the paper prints. <a href="#what-was-not-checked">What was not checked</a>')
    assert "Not recorded: the targets were frozen before ReproCrowd kept the scope of the check." in section(html)
    anchors_resolve(html)


# ---------- freezing again, and paper text in the record ----------


def test_refreezing_the_same_targets_keeps_an_older_file_and_its_run_current(confined, pkg_a, tmp_path):
    """A file frozen before the selection was kept, or a reason changed since, is no reason to rewrite results_schema.json:
    the run and the verdict made from it would go stale."""
    url = f"/v1/packages/{pkg_a.id}"
    for t in (target("42"), target("7")):
        assert confined.post(url + "/targets", json=t).status_code == 201
    _left_out_llm_target(pkg_a, "T003", "first reason")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n,m\n42,7\n")}, entrypoints=[py()],
                       mappings=[cell("T001", confirmed_by="Reviewer")], targets=[])
    old = json.loads(pkg_a.path("results_schema.json").read_text())
    old.pop("selection")
    from reprocrowd.schemas.common import now
    from reprocrowd.schemas.exports import ResultsSchema
    from reprocrowd.schemas.manifest import OtherMeta
    with pkg_a.edit() as m:
        pkg_a.write_json(m, "results-schema", "results_schema.json", ResultsSchema.model_validate(old), schema="results-schema",
                         meta=OtherMeta(kind="export", added_at=now()))
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    report(confined, url)
    before = pkg_a.path("results_schema.json").read_bytes()
    with pkg_a.locked():  # the reason changes after the run; the targets don't
        cur = Curation(pkg_a, "targets")
        f = cur.load()
        f.llm_runs[0].entries[0].disabled_reason = "second reason"
        cur._save(f)
    assert confined.post(url + "/targets:freeze").status_code == 200
    assert pkg_a.path("results_schema.json").read_bytes() == before
    assert confined.get(url + "/evidence").json()["stale"] == []
    assert confined.put(url + "/archive").status_code == 201  # the report is still current


def test_a_changed_reason_is_frozen_again_and_the_run_stays_current(confined, pkg_a, tmp_path):
    """The selection is not launched (evidence.NOT_LAUNCHED_SCHEMA): a corrected reason or a paraphrased description is written
    without making the run stale; the report, which shows it, has to be made again."""
    url = f"/v1/packages/{pkg_a.id}"
    for t in (target("42"), target("7")):
        assert confined.post(url + "/targets", json=t).status_code == 201
    _left_out_llm_target(pkg_a, "T003", "first reason")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n,m\n42,7\n")}, entrypoints=[py()],
                       mappings=[cell("T001", confirmed_by="Reviewer")], targets=[])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    report(confined, url)
    with pkg_a.locked():
        cur = Curation(pkg_a, "targets")
        f = cur.load()
        f.llm_runs[0].entries[0].disabled_reason = "second reason"
        cur._save(f)
    assert confined.post(url + "/targets:freeze").status_code == 200
    assert json.loads(pkg_a.path("results_schema.json").read_text())["selection"]["left_out"][0]["reason"] == "second reason"
    assert confined.get(url + "/evidence").json()["stale"] == []
    report(confined, url)
    assert "Reason: second reason" in section(pkg_a.path("report.html").read_text())


def test_a_run_recorded_with_the_bytes_hash_stays_current_only_while_the_bytes_are(confined, pkg_a, tmp_path):
    """A run from before the selection was left out of the launch hash holds the hash of results_schema.json's bytes."""
    from reprocrowd import evidence, jobs
    from reprocrowd.package import sha256_file

    url = f"/v1/packages/{pkg_a.id}"
    for t in (target("42"), target("7")):
        assert confined.post(url + "/targets", json=t).status_code == 201
    _left_out_llm_target(pkg_a, "T003", "first reason")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n,m\n42,7\n")}, entrypoints=[py()],
                       mappings=[cell("T001", confirmed_by="Reviewer")], targets=[])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    assert evidence.snapshot(pkg_a)["results_schema.json"].startswith("launch-sha256:")
    run = next(j for j in reversed(jobs.list_jobs(pkg_a)) if j.type == "run")
    path = pkg_a.path(f"jobs/{run.id}.json")
    record = json.loads(path.read_text())
    record["result"]["snapshot"]["results_schema.json"] = "sha256:" + sha256_file(pkg_a.path("results_schema.json"))
    path.write_text(json.dumps(record))
    assert confined.get(url + "/evidence").json()["stale"] == []
    with pkg_a.locked():
        cur = Curation(pkg_a, "targets")
        f = cur.load()
        f.llm_runs[0].entries[0].disabled_reason = "second reason"
        cur._save(f)
    assert confined.post(url + "/targets:freeze").status_code == 200
    assert confined.get(url + "/evidence").json()["stale"] == ["results_schema.json"]  # an old record can't tell what changed


def test_one_rule_says_why_an_item_is_left_out():
    from types import SimpleNamespace as NS
    from reprocrowd.curation import left_out_reason

    run, entry = NS(disabled=True, disabled_reason=None), NS(disabled=True, disabled_reason="robustness check")
    assert left_out_reason(run, entry) == "robustness check"  # the run gave none
    assert left_out_reason(NS(disabled=True, disabled_reason="wrong section"), entry) == "wrong section"
    assert left_out_reason(NS(disabled=False, disabled_reason="old"), NS(disabled=False, disabled_reason=None)) is None


def test_a_suggestion_counts_as_awaiting_a_person_only_where_it_would_decide():
    from types import SimpleNamespace as NS
    from reprocrowd import coverage
    from reprocrowd.schemas.exports import ResultsSchema

    frozen = ResultsSchema.model_construct(results=[], selection=None, disabled_targets=[])
    claim = lambda tid, code: NS(target_id=tid, status="unverifiable_blocked", blocker_code=code, suggested_blocker="private_data")
    c = coverage.build(frozen, None, NS(claims=[claim("T001", "no_mapping"), claim("T002", "entrypoint_failed")]))
    assert [g.key for g in c.awaiting_person] == ["suggested_blocker"] and [g.key for g in c.not_computed] == ["entrypoint_failed"]
    undeclarable = NS(target_id="T003", status="unverifiable_blocked", blocker_code="no_mapping", suggested_blocker="missing_dependency")
    c = coverage.build(frozen, None, NS(claims=[undeclarable]))  # a person can't accept it: the claim stays unmapped
    assert c.awaiting_person == [] and [g.key for g in c.not_computed] == ["no_mapping"]


def test_table_cells_count_as_the_comparison_counts_them():
    from types import SimpleNamespace as NS
    from reprocrowd import coverage

    label = NS(status="not_produced", reason="a label", expected="Model"), NS(status="match", reason=None, expected="1.2")
    row = NS(target="T001", description="t", status="match", cells=[list(label)], not_produced=0)
    assert coverage._cells(NS(rows=[row])) == []  # only a label is not produced: no printed number left out
    number = NS(status="not_produced", reason="not printed by the script", expected="0.45")
    row = NS(target="T002", description="t", status="match", cells=[[label[0], number]], not_produced=1)
    assert coverage._cells(NS(rows=[row]))[0]["reasons"] == ["not printed by the script"]  # the label's reason is not a number's


def test_long_titles_are_shortened_so_the_record_never_quotes_the_paper(client, pkg, tmp_path):
    long = "Results of the preregistered confirmatory analysis of response times across all three experimental conditions"
    src = tmp_path / "paper.tei.xml"
    src.write_text((FIXTURES / "paper.tei.xml").read_text().replace(">Results</head>", f">{long}</head>").replace(">Methods</head>", f">Methods: {long}</head>"))
    assert long in src.read_text()
    root, ids, _ = recreation_from(client, pkg, src, leave_out="T002", reason="")
    frozen = json.loads((root / "results_schema.json").read_text())
    titles = [w for t in frozen["selection"]["left_out"] for w in t["where"]] + [x["title"] for r in frozen["selection"]["extraction_runs"] for x in r["not_shown"] or []]
    assert titles and all(len(t.split()) <= 9 for t in titles), titles
    assert client.put(f"/v1/packages/{pkg}/archive").status_code == 201


def test_the_cli_sends_a_reason_only_with_a_disable(monkeypatch):
    from typer.testing import CliRunner
    from reprocrowd import cli

    sent = []
    monkeypatch.setattr(cli, "call", lambda method, path, body=None, **kw: sent.append((method, path, body)) or {})
    runner = CliRunner()
    assert runner.invoke(cli.app, ["target", "edit", "p", "T005", "--disable", "--reason", "a robustness check"]).exit_code == 0
    assert runner.invoke(cli.app, ["target", "runs", "p", "run1", "--disable", "--reason", "wrong section"]).exit_code == 0
    assert sent == [("PATCH", "/packages/p/targets/T005", {"disabled": True, "disabled_reason": "a robustness check"}),
                    ("PATCH", "/packages/p/targets/runs/run1", {"disabled": True, "disabled_reason": "wrong section"})]
    assert runner.invoke(cli.app, ["target", "runs", "p", "--reason", "x"]).exit_code != 0  # not silently dropped
    assert runner.invoke(cli.app, ["target", "edit", "p", "T005", "--enable", "--reason", "x"]).exit_code != 0
    assert len(sent) == 2
