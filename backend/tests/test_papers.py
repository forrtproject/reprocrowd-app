"""Reproduction folders (POST/GET /papers, GET …/other-track, rc paper): one paper's Track A and Track B packages side by side.
Offline: the fake LLM and agent of the automation tests, synthetic author code."""
import json
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from reprocrowd import cli, papers, recreation, sandbox, staging
from reprocrowd.errors import ApiError
from reprocrowd.package import Registry
from reprocrowd.schemas.automation import AutomationProblem, AutomationState
from reprocrowd.schemas.common import now
from test_automation import FIXTURES, client, new_package, original, post, sandboxed, settle  # noqa: F401 (fixtures)
from test_original_code_e2e import cell, py, writes
from test_original_code_stage1 import add_inputs, spec, target

DOI = "10.1371/journal.pbio.1002106"


def make_paper(client, tmp_path, name="smith-2020") -> dict:
    r = client.post("/v1/papers", json={"path": str(tmp_path / name), "identifier": DOI})
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture
def unmasked(monkeypatch):
    """Track B runs without the OS mask here; that a registered sibling is hidden from it is tested in test_recreation_access."""
    real = recreation.access
    monkeypatch.setattr(recreation, "access", lambda pkg: real(pkg) if pkg.load().reprocrowd.track == "original_code"
                        else recreation.Access("data_only", [], []))


@pytest.fixture
def rc(client, monkeypatch):
    """rc against the test service."""
    def call(method, path, body=None, params=None, **kw):
        r = client.request(method, "/v1" + path, json=body, params=params)
        if r.status_code >= 400:
            typer.echo(f"error {r.status_code} {r.json()['code']}", err=True)
            raise cli.ProblemExit(r.json())
        return r.json() if r.status_code != 204 else None

    monkeypatch.setattr(cli, "call", call)
    runner = CliRunner()
    return lambda *args: runner.invoke(cli.app, list(args))


def targets_url(client, pid):
    """Where the targets of a check are edited: in its paper's extraction, if it has one."""
    return f"/v1/packages/{client.get(f'/v1/packages/{pid}/extraction/shared').json()['extraction'] or pid}"


def configure_track_a(client, pid, tmp_path):
    """The authors' code, a target and a confirmed mapping, as a person would set them up (rc original-code set)."""
    pkg = Registry().get(pid)
    url, shared = f"/v1/packages/{pid}", targets_url(client, pid) + "/targets"
    if not client.get(shared).json():  # else the paper was read already, and the code reproduces what was found
        assert client.post(shared, json=target("1.23")).status_code == 201
    found = {t["item"]["id"]: t["item"]["expected"] for t in client.get(shared).json()}
    code = "\n".join(writes(**{f"res{'' if tid == 'T001' else tid}.csv".replace(".", "__"): f"n\n{value}\n"}) for tid, value in found.items())
    add_inputs(client, pkg, tmp_path, {"a.py": code}, name="orig")
    mappings = [cell(tid, "res.csv" if tid == "T001" else f"res{tid}.csv", author="llm", confirmed_by="Tester") for tid in found]
    put = client.put(url + "/original-code", json=spec(author_root="inputs/orig", entrypoints=[py()], mappings=mappings))
    assert put.status_code == 201, put.text
    return url, pkg


# ---------- layout and creation ----------


def test_create_makes_two_linked_tracks(client, tmp_path):
    paper = make_paper(client, tmp_path)
    root = tmp_path / "smith-2020"
    assert paper["path"] == str(root.resolve()) and paper["identifier"] == {"scheme": "doi", "value": DOI}
    a, b = paper["packages"]["original_code"], paper["packages"]["recreation"]
    assert (a["id"], a["track"], a["path"]) == ("smith-2020-original-code", "original_code", str((root / "original_code").resolve()))
    assert (b["id"], b["track"], b["path"]) == ("smith-2020-recreation", "recreation", str((root / "recreation").resolve()))
    assert not a["current"] and a["stale_reason"] == "there is no report yet" and a["comparison"] is None
    stored = json.loads((root / "paper.json").read_text())
    assert stored["packages"] == {"original_code": "original_code", "recreation": "recreation"}
    for pid, track in ((a["id"], "original_code"), (b["id"], "recreation")):
        got = client.get(f"/v1/packages/{pid}").json()
        assert got["track"] == track and got["identifier"] == {"scheme": "doi", "value": DOI}
    assert client.get("/v1/papers", params={"path": str(root)}).json() == paper
    # the reproduction folder is not a package, and a second paper there is refused
    assert not (root / "datapackage.json").exists()
    assert client.post("/v1/papers", json={"path": str(root)}).json()["code"] == "paper_exists"
    (tmp_path / "busy").mkdir()
    (tmp_path / "busy" / "x").write_text("")
    assert client.post("/v1/papers", json={"path": str(tmp_path / "busy")}).json()["code"] == "folder_not_empty"
    assert client.get("/v1/papers", params={"path": str(tmp_path / "busy")}).status_code == 404


def test_create_rolls_back_only_its_own_packages(client, tmp_path, monkeypatch):
    root = tmp_path / "race"
    create = Registry.create

    def collide(registry, folder, identifier, **kwargs):
        if folder.name == "recreation":  # another creator won after the existence check
            create(registry, folder, identifier, pid="winner")
            (folder / "keep.txt").write_text("winner")
        return create(registry, folder, identifier, **kwargs)

    monkeypatch.setattr(Registry, "create", collide)
    with pytest.raises(ApiError) as error:
        papers.create(root, None)
    assert error.value.code == "package_exists"
    assert not (root / "original_code").exists()
    winner = Registry().get("winner")
    assert winner.load().reprocrowd.track == "recreation"
    assert winner.path("keep.txt").read_text() == "winner"


# ---------- the other track ----------


def test_other_track_null_when_the_sibling_is_gone_or_mislabelled(client, tmp_path):
    paper = make_paper(client, tmp_path)
    a, b = paper["packages"]["original_code"]["id"], paper["packages"]["recreation"]["id"]
    assert client.get(f"/v1/packages/{a}/other-track").json()["id"] == b
    assert client.get(f"/v1/packages/{b}/other-track").json()["id"] == a
    assert client.delete(f"/v1/packages/{b}").status_code == 204  # unregistered: files stay, no pairing
    assert client.get(f"/v1/packages/{a}/other-track").json() is None
    assert client.get("/v1/papers", params={"path": paper["path"]}).json()["packages"]["recreation"] is None
    # paper.json that lists this package under the other track pairs nothing
    root = Path(paper["path"])
    (root / "paper.json").write_text(json.dumps({"schema_version": "1", "created_at": "2026-01-01T00:00:00Z",
                                                 "packages": {"recreation": "original_code", "original_code": "recreation"}}))
    assert client.get(f"/v1/packages/{a}/other-track").json() is None
    # a paper.json listing one track still gives both in the summary
    (root / "paper.json").write_text(json.dumps({"schema_version": "1", "created_at": "2026-01-01T00:00:00Z", "packages": {"original_code": "original_code"}}))
    listed = client.get("/v1/papers", params={"path": str(root)}).json()["packages"]
    assert set(listed) == {"original_code", "recreation"} and listed["original_code"]["id"] == a and listed["recreation"] is None
    assert client.get(f"/v1/packages/{a}/other-track").json() is None
    (root / "paper.json").write_text("not json")
    assert client.get(f"/v1/packages/{a}/other-track").json() is None
    assert client.get("/v1/papers", params={"path": str(root)}).json()["code"] == "paper_invalid"


def test_other_track_is_current_after_the_report_and_stale_after_an_edit(client, tmp_path, sandboxed):
    paper = make_paper(client, tmp_path)
    a, b = paper["packages"]["original_code"]["id"], paper["packages"]["recreation"]["id"]
    url, pkg = configure_track_a(client, a, tmp_path)
    post(client, url, action="start", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    other = client.get(f"/v1/packages/{b}/other-track").json()
    assert (other["id"], other["track"], other["current"], other["stale_reason"]) == (a, "original_code", True, None)
    assert other["verdict"] == str(pkg.path("verdict.json")) and other["comparison"] == str(pkg.path("comparison.json"))
    assert other["report"] == str(pkg.path("report.html")) and other["descriptive"] is None
    assert json.loads(Path(other["verdict"]).read_text())["package_status"] == "reproduced_original"
    # the run's launch basis changes: the recorded verdict is no longer what the package gives
    pkg.path("inputs/orig/a.py").write_text(writes(res__csv="n\n9.99\n"))
    other = client.get(f"/v1/packages/{b}/other-track").json()
    assert other["current"] is False and other["stale_reason"] and other["verdict"] == str(pkg.path("verdict.json"))


# ---------- rc paper ----------


def test_rc_paper_runs_both_tracks_and_the_descriptive_check(client, tmp_path, sandboxed, unmasked, rc):
    root = tmp_path / "smith-2020"
    r = rc("paper", "create", str(root), "--id", DOI)
    assert r.exit_code == 0, r.output
    ids = {t: p["id"] for t, p in json.loads(r.stdout)["packages"].items()}
    r = rc("paper", "fulltext", str(root), str(FIXTURES / "scenario.jats.xml"))
    assert r.exit_code == 0, r.output
    added = json.loads(r.stdout)
    assert {t: e["extraction"] for t, e in added.items()} == {"original_code": "ex-scenario-jats", "recreation": "ex-scenario-jats"}
    assert {client.get(f"/v1/packages/{e['package']}/fulltexts/{e['fulltext']}").json()["reprocrowd"]["document_role"]
            for e in added.values()} == {"article"}
    r = rc("paper", "input", str(root), str(FIXTURES / "data.csv"))
    assert r.exit_code == 0 and set(json.loads(r.stdout)) == {"original_code", "recreation"}
    code = tmp_path / "extra.py"
    code.write_text("print('authors')\n")
    r = rc("paper", "input", str(root), str(code), "--role", "code")
    assert r.exit_code == 0 and set(json.loads(r.stdout)) == {"original_code"}  # author code never goes to Track B
    assert [i["path"] for i in client.get(f"/v1/packages/{ids['recreation']}/inputs").json()] == ["inputs/data.csv"]
    assert rc("paper", "run", str(root), "--check", "extraction").exit_code == 0
    configure_track_a(client, ids["original_code"], tmp_path)

    # without consent both tracks pause before running anything; the descriptive check needs none
    r = rc("paper", "run", str(root), "--descriptive")
    assert r.exit_code == 3, r.output
    [res] = json.loads(r.stdout)
    assert res["paper"] == str(root.resolve())
    assert {t: (res[t]["status"], res[t]["problem"]["code"]) for t in ("computational", "recreation")} == {
        "computational": ("paused", "execution_consent_required"), "recreation": ("paused", "execution_consent_required")}
    assert res["descriptive"]["status"] == "completed"
    assert "computational paused [execution_consent_required]" in r.stderr

    # with consent the paused passes resume to their reports
    r = rc("paper", "run", str(root), "--allow-execution", "--descriptive")
    assert r.exit_code == 0, r.output
    [res] = json.loads(r.stdout)
    assert (res["computational"]["status"], res["computational"]["outcome"]["package_status"]) == ("completed", "reproduced_original")
    assert (res["recreation"]["status"], res["recreation"]["outcome"]["matched"]) == ("completed", 3)
    assert res["descriptive"]["status"] == "current"
    shown = json.loads(rc("paper", "show", str(root)).stdout)["packages"]
    assert shown["original_code"]["current"] and shown["recreation"]["current"] and shown["original_code"]["descriptive"]
    assert client.get(f"/v1/packages/{ids['original_code']}/other-track").json()["comparison"] == shown["recreation"]["comparison"]

    # nothing current is run again; a missing folder is reported per paper and the batch goes on
    r = rc("paper", "run", str(root), str(tmp_path / "nowhere"), "--descriptive")
    assert r.exit_code == 1, r.output
    first, missing = json.loads(r.stdout)
    assert [first[k]["status"] for k in ("computational", "recreation", "descriptive")] == ["current", "current", "current"]
    assert missing["error"]["code"] == "not_found"
    assert [j["type"] for j in client.get(f"/v1/packages/{ids['recreation']}/jobs").json()] == ["codegen", "run"]


def test_track_b_never_sees_the_other_folder_of_its_paper_registered_or_not(client, tmp_path, monkeypatch):
    paper = make_paper(client, tmp_path)
    a, b = paper["packages"]["original_code"], paper["packages"]["recreation"]
    assert client.delete(f"/v1/packages/{a['id']}").status_code == 204  # unregistered: its files stay next to Track B
    pkg_b = Registry().get(b["id"])
    assert recreation._paper_siblings(pkg_b.root.resolve()) == [Path(a["path"]), Path(paper["extraction_folder"])]
    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: sandbox.SandboxCapability("windows", "none", False, False, "test"))
    staged = recreation.access(pkg_b)  # a staged copy holds the recreation folder alone, never its paper's other folder
    assert staged.backend == "staged"
    (Path(a["path"]) / "author.R").write_text("original analysis")
    stage = staging.prepare(pkg_b, staged.hidden, staged.allowed)
    try:
        copied = {p.name for p in stage.root.rglob("*")}
        assert "author.R" not in copied and not any(p.is_relative_to(Path(a["path"]).resolve()) for p in stage.root.rglob("*"))
        assert not stage.root.is_relative_to(Path(paper["path"]).resolve())
    finally:
        staging.cleanup(stage)
    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: sandbox.SandboxCapability("linux", "linux_bwrap", True, True, "test"))
    monkeypatch.setattr(recreation.shutil, "which", lambda name: "/usr/bin/" + name)
    assert Path(a["path"]) in recreation.access(pkg_b).hidden


def test_unpaired_tracks_and_unsafe_folder_names(client, tmp_path):
    paper = make_paper(client, tmp_path)
    a, b = paper["packages"]["original_code"]["id"], paper["packages"]["recreation"]["id"]
    root = Path(paper["path"])
    for name in ("..", "a/b", "C:x", "x\u0000y"):
        (root / "paper.json").write_text(json.dumps({"schema_version": "1", "created_at": "2026-01-01T00:00:00Z",
                                                     "packages": {"original_code": name, "recreation": "recreation"}}))
        assert client.get(f"/v1/packages/{b}/other-track").json() is None, name
    (root / "paper.json").write_text(json.dumps({"schema_version": "1", "created_at": "2026-01-01T00:00:00Z",
                                                 "packages": {"original_code": "original_code", "recreation": "recreation"}}))
    with Registry().get(a).edit() as m:  # a package without a track is never paired
        m.reprocrowd.track = None
    assert client.get(f"/v1/packages/{b}/other-track").json() is None
    assert client.get(f"/v1/packages/{a}/other-track").json() is None
    (Path(paper["packages"]["original_code"]["path"]) / "datapackage.json").write_text("{broken")
    assert client.get(f"/v1/packages/{b}/other-track").json() is None


def test_each_report_shows_the_three_checks_of_both_tracks(client, tmp_path, sandboxed, unmasked, rc, monkeypatch):
    """Each report heads with three badges and gives the other track's check a short section; other_track.json records the
    other track as it stood. The ZIP keeps it without links out of the package, and the descriptive badge leaves with its check."""
    import zipfile

    from reprocrowd import report
    from reprocrowd.validation import validate_package

    root = tmp_path / "smith-2020"
    ids = {t: p["id"] for t, p in json.loads(rc("paper", "create", str(root), "--id", DOI).stdout)["packages"].items()}
    assert rc("paper", "fulltext", str(root), str(FIXTURES / "scenario.jats.xml")).exit_code == 0
    assert rc("paper", "input", str(root), str(FIXTURES / "data.csv")).exit_code == 0
    assert rc("paper", "run", str(root), "--check", "extraction").exit_code == 0
    configure_track_a(client, ids["original_code"], tmp_path)
    r = rc("paper", "run", str(root), "--allow-execution", "--descriptive")
    assert r.exit_code == 0, r.output
    a, b = Registry().get(ids["original_code"]), Registry().get(ids["recreation"])
    # A's report was written before B had one, B's before the descriptive check: each later result updated the other's report
    report.recorded(a), report.recorded(b)  # which is no change to the recorded result
    assert validate_package(a).valid and validate_package(b).valid
    assert client.get(f"/v1/packages/{a.id}/other-track").json()["current"] and client.get(f"/v1/packages/{b.id}/other-track").json()["current"]

    other_a, other_b = (json.loads(p.path("other_track.json").read_text()) for p in (a, b))
    assert (other_a["package_id"], other_a["track"], other_a["folder"], other_a["current"]) == (b.id, "recreation", "recreation", True)
    assert [(x["kind"], x["level"], x["machine"]) for x in other_a["badges"]] == [("recreation", "earned", True)]
    assert (other_b["package_id"], other_b["folder"]) == (a.id, "original_code")
    assert [(x["kind"], x["level"]) for x in other_b["badges"]][0] == ("computational", "earned")
    assert other_b["badges"][1]["kind"] == "descriptive" and other_b["badges"][1]["level"] != "not_assessed"

    html_a, html_b = (p.path("report.html").read_text() for p in (a, b))
    for html in (html_a, html_b):  # summary, then the sections in a fixed order
        assert html.count('<li class="check">') == 3
        assert html.index('<section id="summary">') < html.index('<section id="computational"') < html.index('id="descriptive') < html.index('<section id="recreation"')
    assert '<section id="recreation" class="check-stub">' in html_a and 'href="../recreation/report.html"' in html_a and b.id in html_a
    assert '<section id="computational" class="check-stub">' in html_b and '<section id="descriptive" class="check-stub">' in html_b
    assert 'href="../original_code/report.html"' in html_b and "<!--rc:descriptive" not in html_b  # never this package's check
    for html in (html_a, html_b):
        summary = html.split('<section id="summary">')[1].split('</section>')[0]
        assert "Judged by a person" in summary and summary.count("Machine assessed") == 2
    stripped = report.strip_block(html_a, "descriptive", "Removed.")
    assert 'aria-label="Descriptive' not in stripped and stripped.count('<li class="check">') == 2
    assert stripped.count("Machine assessed") < html_a.count("Machine assessed")

    arc = client.put(f"/v1/packages/{a.id}/archive", json={})
    assert arc.status_code == 201, arc.text
    with zipfile.ZipFile(a.root / arc.json()["path"]) as z:
        assert json.loads(z.read("other_track.json")) == other_a and "schemas/other-track.schema.json" in z.namelist()
        shared = z.read("report.html").decode()
    assert 'aria-label="Recreation — earned"' in shared and "../" not in shared and "details in that package's own report" in shared

    # an out-of-date descriptive check is not shown as one that never ran
    from reprocrowd import descriptive, papers
    with monkeypatch.context() as m:
        m.setattr(descriptive, "staleness", lambda pkg: (True, "the code changed"))
        assert papers.snapshot(b).badges[1].line == "Its descriptive check is out of date."

    # removing A's descriptive check takes it out of B's report too: its badge, its section and the caveat
    assert client.delete(f"/v1/packages/{a.id}/descriptive").status_code == 204
    other_b = json.loads(b.path("other_track.json").read_text())
    assert (other_b["badges"][1]["level"], other_b["badges"][1]["line"]) == ("not_assessed", "Not run.")
    html_b = b.path("report.html").read_text()
    summary = html_b.split('<section id="summary">')[1].split('</section>')[0]
    assert 'id="descriptive" class="check-stub"' not in html_b and summary.count("Machine assessed") == 1


def test_recheck_badges_after_writing_the_only_report(client, tmp_path, monkeypatch):
    """A simultaneous methods check can finish after the report took its snapshot."""
    paper = make_paper(client, tmp_path)
    pkg = Registry().get(paper["packages"]["recreation"]["id"])
    pkg.path("report.html").write_text("A report with the old badges.")
    refreshed = []
    monkeypatch.setattr(papers, "_refresh_other_track", lambda target: refreshed.append(target.id))
    papers.update_other(pkg)
    assert refreshed == [pkg.id]


def test_a_new_paper_can_start_without_checks(client, tmp_path, rc):
    """The app creates papers with no checks and adds them on the paper's page; an unreadable choice is told apart (null)."""
    from reprocrowd import Workspace

    root = tmp_path / "study"
    r = client.post("/v1/papers", json={"path": str(root), "identifier": DOI, "checks": []})
    assert r.status_code == 201, r.text
    assert r.json()["selected"] == []
    assert {c["status"] for c in r.json()["checks"].values()} == {"skipped"}
    assert json.loads((root / "paper-checks.json").read_text()) == {"schema_version": "2", "checks": []}
    out = rc("paper", "run", str(root), "--allow-execution")
    assert out.exit_code == 1 and "No checks chosen yet" in out.stdout
    with pytest.raises(ApiError, match="No checks chosen yet"):
        Workspace().run_paper(root)
    assert not list(root.rglob("automation.json"))
    assert client.put("/v1/papers/checks", json={"path": str(root), "checks": []}).status_code == 422  # choosing is adding
    (root / "paper-checks.json").write_text(json.dumps({"schema_version": "1", "checks": ["recreation"]}))
    assert papers.summary(root).selected == ["recreation"]  # version 1 reads as version 2
    (root / "paper-checks.json").write_text(json.dumps({"schema_version": "1", "checks": []}))
    assert papers.summary(root).selected is None  # version 1 named at least one: an empty one is unreadable, not none
    (root / "paper-checks.json").write_text("bad choices")
    assert papers.summary(root).selected is None
    with pytest.raises(ApiError, match="can't be read"):
        Workspace().run_paper(root)


def test_paper_check_selection_and_independent_freshness(client, tmp_path, rc):
    root = tmp_path / "study"
    r = rc("paper", "create", str(root), "--check", "descriptive")
    assert r.exit_code == 0, r.output
    paper = json.loads(r.stdout)
    assert paper["selected"] == ["descriptive"]
    assert paper["checks"]["computational"]["status"] == "skipped"
    assert paper["checks"]["descriptive"]["status"] == "blocked"
    assert "Add readable paper text" in paper["checks"]["descriptive"]["detail"]
    assert rc("paper", "fulltext", str(root), str(FIXTURES / "scenario.jats.xml")).exit_code == 0
    assert "Add or select readable author scripts" in papers.summary(root).checks["descriptive"].detail
    code = tmp_path / "analysis.py"
    code.write_text("print('authors only')\n")
    added = rc("paper", "input", str(root), str(code), "--role", "data")
    assert set(json.loads(added.stdout)) == {"original_code"}
    assert not (root / "recreation/inputs/analysis.py").exists()
    assert rc("paper", "run", str(root)).exit_code == 1  # saving a choice is not model consent
    assert not (root / "original_code/descriptive.json").exists()
    r = rc("paper", "run", str(root), "--check", "descriptive")
    assert r.exit_code == 0, r.output
    [out] = json.loads(r.stdout)
    assert out["descriptive"]["status"] == "completed" and "computational" not in out
    r = rc("paper", "select", str(root), "--check", "computational", "--check", "descriptive", "--check", "recreation")
    assert r.exit_code == 0, r.output
    checks = json.loads(r.stdout)["checks"]
    assert checks["descriptive"]["badge"]["line"] and checks["descriptive"]["status"] == "completed"
    assert checks["computational"]["status"] == checks["recreation"]["status"] == "blocked"
    r = rc("paper", "run", str(root), "--check", "descriptive", "--check", "recreation")
    assert r.exit_code == 3, r.output
    [out] = json.loads(r.stdout)
    assert out["descriptive"]["status"] == "current" and out["recreation"]["problem"]["code"] == "inputs_missing"
    assert not (root / "original_code/jobs/automation.json").exists()
    assert rc("paper", "input", str(root), str(FIXTURES / "data.csv")).exit_code == 0
    checks = papers.summary(root).checks
    assert checks["descriptive"].status == "completed"
    assert checks["recreation"].status == "paused" and "Resume" in checks["recreation"].detail
    (root / "original_code/inputs/analysis.py").write_text("print('changed')\n")
    assert papers.summary(root).checks["descriptive"].status == "stale"
    assert not (root / "recreation/attempts.json").exists()


def test_real_blocked_run_and_independent_descriptive_evidence(client, tmp_path, sandboxed, rc):
    from test_original_code_run import configure, run_job

    paper = make_paper(client, tmp_path)
    root = Path(paper["path"])
    assert rc("paper", "fulltext", str(root), str(FIXTURES / "scenario.jats.xml")).exit_code == 0
    pkg = Registry().get(paper["packages"]["original_code"]["id"])
    url, _ = configure(client, pkg, tmp_path, {"a.py": "raise SystemExit(3)\n"}, mappings=[cell()])
    assert run_job(client, pkg, url, runs=2)["status"] == "failed"
    assert client.put(url + "/report", json={}).status_code == 201
    verdict = pkg.path("verdict.json").read_bytes()
    result = rc("paper", "run", str(root), "--check", "descriptive")
    assert result.exit_code == 0, result.output
    checks = papers.summary(root).checks
    assert checks["computational"].status == "blocked"
    assert checks["computational"].badge.level == "not_assessed"
    assert checks["descriptive"].status == "completed"
    assert pkg.path("verdict.json").read_bytes() == verdict
    assert not pkg.path("comparison.json").exists()
    assert not (root / "recreation/descriptive.json").exists()


@pytest.mark.parametrize("archive", [False, True])
def test_mixed_deposit_never_shared_as_study_data(client, tmp_path, archive):
    import zipfile

    paper = make_paper(client, tmp_path)
    root = Path(paper["path"])
    params = {"path": paper["path"]}
    src = tmp_path / "deposit"
    members = {"analysis.R": "print(42)", "data.csv": "n\n42", "outputs/secret.csv": "answer\n42"}
    if archive:
        src = src.with_suffix(".zip")
        with zipfile.ZipFile(src, "w") as z:
            for name, content in members.items():
                z.writestr(name, content)
    else:
        for name, content in members.items():
            (src / name).parent.mkdir(parents=True, exist_ok=True)
            (src / name).write_text(content)
    for role in ("data", None):
        result = client.post("/v1/papers/inputs", params=params, json={"path": str(src), "role": role})
        assert result.status_code == 422 and "--role code" in result.json()["detail"]
    result = client.post("/v1/papers/inputs", params=params, json={"path": str(src), "role": "code"})
    assert result.status_code == 201 and set(result.json()) == {"original_code"}
    roles = {Path(r["path"]).name: r["reprocrowd"]["role"] for r in result.json()["original_code"]}
    assert roles["analysis.R"] == "code" and roles["data.csv"] == "data"
    assert papers.summary(root).scripts == 1
    if archive:
        assert roles["deposit.zip"] == "other"
    assert not list((root / "recreation/inputs").rglob("*"))


def test_paper_import_uses_visible_members_and_checks_archive_content(client, tmp_path):
    import zipfile
    from reprocrowd import Workspace

    root = Path(make_paper(client, tmp_path)["path"])
    ws = Workspace()
    data = tmp_path / "description"  # matches a code filename, but is a folder
    (data / ".git").mkdir(parents=True)
    (data / ".git/description").write_text("Study data")
    (data / "data.csv").write_text("n\n42")
    (data / "alias.py").symlink_to(data / "data.csv")
    added = ws.add_paper_input(root, data)
    assert [r.path for r in added["recreation"]] == ["inputs/description/data.csv"]
    (tmp_path / "data.zip").write_bytes(b"corrupt")
    with pytest.raises(ApiError) as exc:
        ws.add_paper_input(root, tmp_path / "data.zip")
    assert exc.value.code == "invalid_archive"
    with zipfile.ZipFile(tmp_path / "data.zip", "w") as archive:
        archive.writestr("records.csv", "n\n42")
    result = ws.add_paper_input(root, tmp_path / "data.zip", role="data")
    for resources in result.values():
        assert [r.reprocrowd.role for r in resources] == ["other", "data"]
    for name in ("deposit", "disguised.csv", "data.xlsx"):
        path = tmp_path / name
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("analysis.R", "print(42)")
        with pytest.raises(ApiError, match="ZIP archive|Author scripts"):
            ws.add_paper_input(root, path)
        assert not (root / "recreation/inputs" / name).exists()
    with zipfile.ZipFile(tmp_path / "data.xlsx", "w") as archive:
        archive.writestr("xl/workbook.xml", "<workbook/>")
    assert "recreation" in ws.add_paper_input(root, tmp_path / "data.xlsx")
    r = client.post("/v1/papers/inputs", params={"path": str(root)}, json={"path": str(root / "paper.json")})
    assert r.status_code == 400 and r.json()["code"] == "invalid_path"
    r = client.post("/v1/papers/inputs", params={"path": str(root)}, json={"path": str(tmp_path / "missing.R")})
    assert r.status_code == 400 and r.json()["code"] == "not_a_file"


def test_linked_paper_requires_allowed_target(client, tmp_path, monkeypatch):
    from reprocrowd.config import settings

    root = Path(make_paper(client, tmp_path)["path"])
    target = (root / "paper.json").rename(tmp_path / "linked.json")
    (root / "paper.json").symlink_to(target)
    assert papers.read(root) is None
    assert client.get("/v1/papers", params={"path": str(root)}).json()["code"] == "paper_invalid"
    monkeypatch.setattr(type(settings()), "path_allowed", lambda self, path: path.resolve() != target.resolve())
    assert papers.read(root) is None
    assert client.get("/v1/papers", params={"path": str(root)}).status_code == 403


def test_read_only_paper_displays_recorded_evidence_and_preflights_fulltext(client, tmp_path, sandboxed):
    from reprocrowd import Workspace
    from test_package_versions import _older_manifest, _snapshot

    paper = make_paper(client, tmp_path)
    root = Path(paper["path"])
    url, pkg = configure_track_a(client, paper["packages"]["original_code"]["id"], tmp_path)
    post(client, url, action="start", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    _older_manifest(root / "recreation")
    with pytest.raises(ApiError) as exc:
        Workspace().add_paper_fulltext(root, FIXTURES / "scenario.jats.xml")
    assert exc.value.code == "package_read_only" and not pkg.load().by_kind("fulltext")
    _older_manifest(pkg.root)
    before = _snapshot(pkg.root)
    check = papers.summary(root).checks["computational"]
    assert check.evidence and check.status == "completed" and "Read-only" in check.detail
    assert _snapshot(pkg.root) == before


@pytest.mark.parametrize(("status", "problem", "shown", "detail"), [
    ("failed", AutomationProblem(code="llm_call_failed", detail="the LLM command exited with 1", place="settings",
                                 data={"stderr": "bwrap: execvp claude: No such file or directory\n"}), "failed",
     "The LLM command exited with 1. Open the workflow for the command’s output; change the profile if that is the cause, then resume."),
    ("interrupted", None, "interrupted", "The app closed while it was running. Open the workflow to resume."),
])
def test_a_stopped_workflow_shows_its_own_status_and_what_to_do(status, problem, shown, detail):
    # Not "blocked", which on the overview means something must be added first.
    t = now()
    state = AutomationState(mode="full", status=status, stage="targets", problem=problem, started_at=t, updated_at=t)
    assert (papers._stopped(state).status, papers._stopped(state).detail) == (shown, detail)


def test_copy_sibling_text_refuses_symlinks_traversal_and_stays_under_fulltext(client, tmp_path):
    """P1 #2: copy_sibling_text refuses symlinked sources/destination dirs, path traversal, and non-fulltext destinations."""
    import os
    from reprocrowd import fulltexts
    from reprocrowd.package import Registry, sha256_file

    paper = make_paper(client, tmp_path)
    src = Registry().get(paper["packages"]["original_code"]["id"])
    dst = Registry().get(paper["packages"]["recreation"]["id"])
    ft = fulltexts.add_local(src, str(FIXTURES / "scenario.jats.xml"))
    src_file = src.path(ft.path)
    original_bytes = src_file.read_bytes()

    # 1. Symlinked source file (even with identical bytes/hash) is refused.
    outside = tmp_path / "outside.jats.xml"
    outside.write_bytes(original_bytes)
    src_file.unlink()
    src_file.symlink_to(outside)
    with pytest.raises(ApiError) as exc:
        papers.copy_sibling_text(dst)
    assert exc.value.code == "package_invalid"
    assert not dst.load().by_kind("fulltext")
    src_file.unlink()

    # 1b. Hard-linked source file (st_nlink > 1) is refused.
    os.link(outside, src_file)
    with pytest.raises(ApiError) as exc:
        papers.copy_sibling_text(dst)
    assert exc.value.code == "package_invalid"
    assert not dst.load().by_kind("fulltext")
    src_file.unlink()
    src_file.write_bytes(original_bytes)

    # 2. Symlinked destination fulltext/ directory is refused without writing outside dst.
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (dst.root / "fulltext").symlink_to(outside_dir, target_is_directory=True)
    with pytest.raises(ApiError) as exc:
        papers.copy_sibling_text(dst)
    assert exc.value.code == "package_invalid"
    assert list(outside_dir.iterdir()) == []
    assert not dst.load().by_kind("fulltext")
    (dst.root / "fulltext").unlink()

    # 3. Path traversal in sibling manifest (rejected at manifest load) and symlinked source subdir are both refused.
    dp_src = src.root / "datapackage.json"
    orig_manifest = dp_src.read_bytes()
    tampered = json.loads(orig_manifest)
    for r in tampered["resources"]:
        if r["name"] == ft.name:
            r["path"] = "../outside.jats.xml"
    dp_src.write_text(json.dumps(tampered))
    assert papers._link_free_regular(src, "../outside.jats.xml") is None
    with pytest.raises(ApiError) as exc:
        papers.copy_sibling_text(dst)
    assert exc.value.code in ("package_invalid", "not_found")
    assert not dst.load().by_kind("fulltext")

    (outside_dir / "linked.jats.xml").write_bytes(original_bytes)
    (src.root / "fulltext/sub").symlink_to(outside_dir, target_is_directory=True)
    tampered = json.loads(orig_manifest)
    for r in tampered["resources"]:
        if r["name"] == ft.name:
            r["path"] = "fulltext/sub/linked.jats.xml"
    dp_src.write_text(json.dumps(tampered))
    with pytest.raises(ApiError) as exc:
        papers.copy_sibling_text(dst)
    assert exc.value.code == "package_invalid"
    assert not dst.load().by_kind("fulltext")
    (src.root / "fulltext/sub").unlink()

    # 4. Non-fulltext/ path in sibling manifest never writes outside dst/fulltext/.
    non_ft_dir = src.root / "other_dir"
    non_ft_dir.mkdir()
    non_ft_file = non_ft_dir / "paper.jats.xml"
    non_ft_file.write_bytes(original_bytes)
    tampered = json.loads(orig_manifest)
    for r in tampered["resources"]:
        if r["name"] == ft.name:
            r["path"] = "other_dir/paper.jats.xml"
            r["hash"] = f"sha256:{sha256_file(non_ft_file)}"
            r["bytes"] = non_ft_file.stat().st_size
    dp_src.write_text(json.dumps(tampered))
    copied_fts, _ = papers.copy_sibling_text(dst, copy_extractions=False)
    assert len(copied_fts) == 1
    assert copied_fts[0].path == "fulltext/paper.jats.xml"
    assert not (dst.root / "other_dir").exists()


def test_copy_sibling_text_preserves_local_conversion_provenance_on_name_collision(client, tmp_path):
    """P1 #3: copying a converted fulltext transitively includes its ancestor and never aliases an unrelated dst resource."""
    import sys
    from reprocrowd import fulltexts, paper_sharing
    from reprocrowd.config import settings
    from reprocrowd.package import Registry
    from reprocrowd.schemas.manifest import UrlOrigin

    settings().docling_argv = [sys.executable, str(Path(__file__).parent / "fake_docling.py"), "--to", "json", "--output", "{outdir}", "{input}"]
    paper = make_paper(client, tmp_path)
    src = Registry().get(paper["packages"]["original_code"]["id"])
    dst = Registry().get(paper["packages"]["recreation"]["id"])

    # Source track has a locally added PDF and its Docling conversion.
    src_pdf = fulltexts.add_local(src, str(FIXTURES / "paper.pdf"), name="ft-paper-pdf")
    src_conv = fulltexts.convert(src, src_pdf.name, "docling", name="ft-paper-docling")
    assert set(paper_sharing.local_fulltexts(src)) == {src_pdf.name, src_conv.name}

    # Destination track ALREADY has an unrelated RETRIEVED (UrlOrigin) fulltext with the exact same name `ft-paper-pdf`.
    dst_retrieved = fulltexts.add_local(dst, str(FIXTURES / "scenario.jats.xml"), name="ft-paper-pdf")
    with dst.edit() as m:
        r = m.get(dst_retrieved.name)
        r.reprocrowd.origin = UrlOrigin(url="https://example.org/paper.xml", candidate="c1", label="OA")
    assert paper_sharing.local_fulltexts(dst) == []

    # Copy ONLY the converted fulltext by name: ancestor must be copied under a free name and origin.source remapped.
    copied_fts, _ = papers.copy_sibling_text(dst, fulltext_names=[src_conv.name], copy_extractions=False)
    assert len(copied_fts) == 2
    copied_orig, copied_conv = copied_fts
    assert copied_orig.name != dst_retrieved.name
    assert copied_orig.reprocrowd.origin.type == "local"
    assert copied_conv.reprocrowd.origin.type == "conversion"
    assert copied_conv.reprocrowd.origin.source == copied_orig.name
    # Local provenance is preserved: both the copied ancestor and conversion count as local, while the retrieved file does not.
    local_in_dst = set(paper_sharing.local_fulltexts(dst))
    assert {copied_orig.name, copied_conv.name} <= local_in_dst
    assert dst_retrieved.name not in local_in_dst

    # Missing conversion source in src manifest is refused.
    paper2 = make_paper(client, tmp_path / "orphan")
    src2 = Registry().get(paper2["packages"]["original_code"]["id"])
    dst2 = Registry().get(paper2["packages"]["recreation"]["id"])
    p2 = fulltexts.add_local(src2, str(FIXTURES / "paper.pdf"), name="ft-paper-pdf")
    c2 = fulltexts.convert(src2, p2.name, "docling", name="ft-paper-docling")
    with src2.edit() as m:
        m.resources = [r for r in m.resources if r.name != p2.name]
    with pytest.raises(ApiError) as exc:
        papers.copy_sibling_text(dst2, fulltext_names=[c2.name])
    assert exc.value.code == "package_invalid"


def test_copy_sibling_text_verifies_extraction_integrity_and_destination_duplicates(client, tmp_path):
    """P1 #4: edited/mismatched source extractions and corrupted destination duplicates are refused."""
    from reprocrowd import extractions, fulltexts
    from reprocrowd.package import Registry, sha256_file

    # 1. Edited source extraction (hash mismatch on disk) is refused.
    paper1 = make_paper(client, tmp_path / "case1")
    src1 = Registry().get(paper1["packages"]["original_code"]["id"])
    dst1 = Registry().get(paper1["packages"]["recreation"]["id"])
    ft1 = fulltexts.add_local(src1, str(FIXTURES / "scenario.jats.xml"))
    ex1 = extractions.parse(src1, ft1.name)
    ex1_path = src1.path(ex1.path)
    doc_data = json.loads(ex1_path.read_text(encoding="utf-8"))
    doc_data["title"] = "Tampered title"
    ex1_path.write_text(json.dumps(doc_data), encoding="utf-8")
    with pytest.raises(ApiError) as exc:
        papers.copy_sibling_text(dst1)
    assert exc.value.code == "package_invalid"
    assert not dst1.load().by_kind("extraction") and not dst1.load().by_kind("fulltext")

    # 2. Source extraction whose doc.source.fulltexts mismatches manifest (even with matching hash) is refused.
    paper2 = make_paper(client, tmp_path / "case2")
    src2 = Registry().get(paper2["packages"]["original_code"]["id"])
    dst2 = Registry().get(paper2["packages"]["recreation"]["id"])
    ft2 = fulltexts.add_local(src2, str(FIXTURES / "scenario.jats.xml"))
    ex2 = extractions.parse(src2, ft2.name)
    ex2_path = src2.path(ex2.path)
    doc2 = json.loads(ex2_path.read_text(encoding="utf-8"))
    doc2["source"]["fulltexts"] = ["ft-other-unlisted"]
    ex2_path.write_text(json.dumps(doc2, indent=2) + "\n", encoding="utf-8")
    with src2.edit() as m:
        src2.refresh(m, ex2.name)
    with pytest.raises(ApiError) as exc:
        papers.copy_sibling_text(dst2)
    assert exc.value.code == "package_invalid"
    assert not dst2.load().by_kind("extraction")

    # 3. Corrupted destination duplicate fulltext (manifest hash matches source, bytes on disk tampered) is refused.
    paper3 = make_paper(client, tmp_path / "case3")
    src3 = Registry().get(paper3["packages"]["original_code"]["id"])
    dst3 = Registry().get(paper3["packages"]["recreation"]["id"])
    ft3_src = fulltexts.add_local(src3, str(FIXTURES / "scenario.jats.xml"))
    extractions.parse(src3, ft3_src.name)
    ft3_dst = fulltexts.add_local(dst3, str(FIXTURES / "scenario.jats.xml"))
    dst3.path(ft3_dst.path).write_bytes(b"corrupted on disk")
    with pytest.raises(ApiError) as exc:
        papers.copy_sibling_text(dst3)
    assert exc.value.code == "package_invalid"

    # 4. Corrupted destination extraction (bytes overwritten to match doc while manifest hash differs) is refused.
    paper4 = make_paper(client, tmp_path / "case4")
    src4 = Registry().get(paper4["packages"]["original_code"]["id"])
    dst4 = Registry().get(paper4["packages"]["recreation"]["id"])
    ft4_src = fulltexts.add_local(src4, str(FIXTURES / "scenario.jats.xml"))
    ex4_src = extractions.parse(src4, ft4_src.name)
    ft4_dst = fulltexts.add_local(dst4, str(FIXTURES / "scenario.jats.xml"))
    ex4_dst = extractions.parse(dst4, ft4_dst.name)
    with dst4.edit() as m:
        m.get(ex4_dst.name).hash = "sha256:" + "0" * 64
    with pytest.raises(ApiError) as exc:
        papers.copy_sibling_text(dst4)
    assert exc.value.code == "package_invalid"
    assert sha256_file(src4.path(ex4_src.path)) != "0" * 64


def test_python_paper_routing_and_legacy_links(client, tmp_path):
    from reprocrowd import Workspace

    ws = Workspace()
    root = tmp_path / "study"
    ws.create_paper(root, DOI)
    original = (root / "paper.json").read_bytes()
    (root / "paper-checks.json").unlink()  # a pre-selection folder
    assert ws.paper(root).selected == ["computational", "recreation"]
    ws.select_checks(root, ["descriptive", "recreation"])
    assert (root / "paper.json").read_bytes() == original
    ws.create_package(tmp_path / "another", DOI)
    entries = client.get("/v1/packages").json()
    assert [p["paper_path"] for p in entries].count(str(root.resolve())) == 3
    assert next(p for p in entries if p["id"] == "another")["paper_path"] is None
    ws.add_paper_fulltext(root, FIXTURES / "scenario.jats.xml")
    code = tmp_path / "script.py"
    code.write_text("print('independent checks')\n")
    ws.add_paper_input(root, code)
    assert ws.paper(root).checks["descriptive"].status == "ready"
    outcome = ws.run_paper(root, checks=["recreation", "descriptive"])
    assert outcome["recreation"]["status"] == "paused"
    assert outcome["descriptive"]["status"] == "completed"
    assert ws.run_paper(root)["recreation"]["status"] == "paused"
    with pytest.raises(ApiError, match="outside"):
        ws.add_paper_input(root, root / "original_code/descriptive.json")



def test_copy_sibling_fulltexts_endpoint(client, pkg, tmp_path):
    """HTTP route POST /v1/packages/{pkg}/fulltexts:copy-sibling handles 201, fulltexts filter, and 404 without sibling."""
    # Standalone package without a sibling returns 404.
    r404 = client.post(f"/v1/packages/{pkg}/fulltexts:copy-sibling", json={})
    assert r404.status_code == 404 and r404.json()["code"] == "not_found"

    # Paper with two tracks: add two fulltexts + one parsed extraction on original_code.
    paper = make_paper(client, tmp_path / "ep")
    src_id = paper["packages"]["original_code"]["id"]
    dst_id = paper["packages"]["recreation"]["id"]
    ft1 = client.post(f"/v1/packages/{src_id}/fulltexts", json={"path": str(FIXTURES / "scenario.jats.xml")}).json()
    ft2 = client.post(f"/v1/packages/{src_id}/fulltexts", json={"path": str(FIXTURES / "paper.jats.xml")}).json()
    ex1 = client.post(f"/v1/packages/{src_id}/extractions", json={"method": "parse", "fulltext": ft1["name"]}).json()

    # Filtered copy with extractions=False copies only the requested fulltext.
    r_filt = client.post(f"/v1/packages/{dst_id}/fulltexts:copy-sibling",
                         json={"fulltexts": [ft2["name"]], "extractions": False})
    assert r_filt.status_code == 201, r_filt.text
    body_filt = r_filt.json()
    assert [f["name"] for f in body_filt["fulltexts"]] == [ft2["name"]]
    assert body_filt["extractions"] == []

    # Full copy with extractions=True copies remaining fulltext + extraction (reusing already-copied ft2).
    r_all = client.post(f"/v1/packages/{dst_id}/fulltexts:copy-sibling", json={})
    assert r_all.status_code == 201, r_all.text
    body_all = r_all.json()
    assert {f["name"] for f in body_all["fulltexts"]} == {ft1["name"], ft2["name"]}
    assert [e["name"] for e in body_all["extractions"]] == [ex1["name"]]


def test_a_report_written_before_the_other_track_has_one_links_nothing(client, tmp_path, sandboxed):
    paper = make_paper(client, tmp_path)
    url, pkg = configure_track_a(client, paper["packages"]["original_code"]["id"], tmp_path)
    post(client, url, action="start", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    other = json.loads(pkg.path("other_track.json").read_text())
    assert (other["track"], other["has_report"], other["current"]) == ("recreation", False, False)
    assert [(b["kind"], b["level"], b["line"]) for b in other["badges"]] == [("recreation", "not_assessed", "There is no report yet.")]
    html = pkg.path("report.html").read_text()
    assert "../recreation/report.html" not in html and 'class="check-stub"' not in html
    # other_track.json is generated: damaged, it changes nothing about the verdict
    pkg.path("other_track.json").write_text("{ not json")
    assert client.get(url + "/verdict").json()["package_status"] == "reproduced_original"



def test_rc_paper_reports_missing_tracks_and_independent_descriptive_errors(client, tmp_path, rc):
    paper = make_paper(client, tmp_path)
    root = paper["path"]
    # Supply the shared prerequisite so the two independent checks can start.
    assert rc("paper", "fulltext", root, str(FIXTURES / "scenario.jats.xml")).exit_code == 0
    r = rc("paper", "run", root, "--only", "recreation", "--descriptive")
    assert r.exit_code == 1
    [out] = json.loads(r.stdout)
    assert "computational" not in out
    assert out["descriptive"]["problem"]["code"] == "descriptive_inputs_missing"
    assert out["recreation"]["status"] == "paused"
    assert client.delete(f"/v1/packages/{paper['packages']['original_code']['id']}").status_code == 204
    code = tmp_path / "a.py"
    code.write_text("print(1)\n")
    r = rc("paper", "input", root, str(code), "--role", "code")
    assert r.exit_code == 1 and "not_found" in r.stderr
    r = rc("paper", "input", root, str(FIXTURES / "data.csv"))
    assert r.exit_code == 0 and set(json.loads(r.stdout)) == {"recreation"} and "no registered original_code" in r.stderr
    r = rc("paper", "run", root, "--only", "original_code")
    assert r.exit_code == 1 and json.loads(r.stdout)[0]["computational"]["status"] == "missing"


def test_interpret_all_current_checks_from_either_report(client, tmp_path, sandboxed, unmasked, rc, monkeypatch):
    """Keep a target's original verdict and independent comparison separate even when they share an ID."""
    from concurrent.futures import ThreadPoolExecutor

    from reprocrowd import descriptive, interpretation, interpretation_checks, report
    from test_descriptive import _custom_profile

    root = tmp_path / "combined"
    ids = {t: p["id"] for t, p in json.loads(rc("paper", "create", str(root), "--id", DOI).stdout)["packages"].items()}
    assert rc("paper", "fulltext", str(root), str(FIXTURES / "scenario.jats.xml")).exit_code == 0
    assert rc("paper", "input", str(root), str(FIXTURES / "data.csv")).exit_code == 0
    assert rc("paper", "run", str(root), "--check", "extraction").exit_code == 0
    configure_track_a(client, ids["original_code"], tmp_path)
    run = rc("paper", "run", str(root), "--allow-execution", "--descriptive")
    assert run.exit_code == 0, run.output
    a, b = Registry().get(ids["original_code"]), Registry().get(ids["recreation"])
    fixed = [a.path("verdict.json"), a.path("comparison.json"), a.path("descriptive.json"), b.path("comparison.json")]
    before = [p.read_bytes() for p in fixed]
    for local, remote, check in [(a, b, "recreation"), (b, a, "computational")]:
        p = f"/v1/packages/{local.id}"
        key = f"{check}/T001"
        quote = "verdict=verified" if remote is a else "cmp=match"
        evidence = [{"source": "linked_check", "locator": key, "quote": quote},
                    {"source": "descriptive", "locator": "coverage", "quote": "scripts inspected="}]
        payload = {"overall_assessment": "conclusions_supported_with_caveats", "executive_summary": "The checks cover different results.",
                   "scope_and_limitations": [{"topic": "Longer follow-up", "summary": "Only the earlier result was checked.",
                                              "impact": "undetermined", "target_ids": [], "evidence": evidence[:1]}],
                   "false_assurance_flags": [{"title": "Different contrasts", "target_ids": ["T001", key],
                                               "issue_type": "contrast_or_label", "impact": "qualifying",
                                               "explanation": "The two numbers refer to different outcomes.", "evidence": evidence}]}
        _custom_profile(monkeypatch, "joint", payload)
        for audience in ("readers", "authors", "reviewers"):
            req = {"audience": audience, "profile": "joint"}
            pv = client.post(p + "/interpretation:preview", json=req)
            assert pv.is_success, pv.text
            text = pv.json()["prompt"]
            assert f"## For {audience} " in text and "[D01]" in text
            assert f"[{key}]" in text and "- **T001**" in text
            assert "script and log unavailable here" in text
            assert "explicitly attribute them to that note" in text
            assert "the linked result leaves the calculation unverified" in text
            linked = text.split("### Execution results from the linked package", 1)[1]
            assert "intended_target=" in linked
            assert ("Implementation unverified." in linked) == (remote is b)
            if audience == "reviewers":
                assert "A note about a contrast cannot rule out" in text
            # A prefixed example for the local track previously led the model to copy an invalid ID.
            local_check = "computational" if local is a else "recreation"
            assert f"{local_check}/T001" not in text
            assert "verdict=verified" in text and "cmp=match" in text
            out = client.put(p + "/interpretation", json=req)
            assert out.is_success, out.text
            assert client.get(p + "/interpretation/prompt").json()["prompt"] == text
            it = out.json()["interpretation"]
            assert f"{remote.id}/comparison.json" in it["provenance"]["sources_consulted"]
            note = it["scope_and_limitations"][0]
            assert not note["target_ids"] and note["evidence"][0]["verbatim"]
            flag = it["false_assurance_flags"][0]
            assert flag["deterministic_statuses"][key] == ("match" if remote is b else "verified (comparison: match)")
            assert all(ev["verbatim"] for ev in flag["evidence"])
            assert not client.get(p + "/interpretation").json()["stale"]
            html = client.get(p + "/report").text
            assert f"<code>{key}</code>" in html and f'href="#target-{key}"' not in html
        payload["false_assurance_flags"][0]["target_ids"] = ["T001"]
        _custom_profile(monkeypatch, "unlisted", payload)
        out = client.put(p + "/interpretation?breaking=true", json={"profile": "unlisted"})
        assert out.is_success, out.text
        it = out.json()["interpretation"]
        flag = it["false_assurance_flags"][0]
        assert flag["target_ids"] == ["T001", key] and key in flag["deterministic_statuses"]
        assert not it["scope_and_limitations"][0]["target_ids"]
        assert client.put(p + "/interpretation?breaking=true", json=req).is_success  # the checks below use the joint assessment
        payload["false_assurance_flags"][0]["target_ids"] = ["T001", f"{check}/T999"]
        _custom_profile(monkeypatch, "unknown", payload)
        out = client.put(p + "/interpretation?breaking=true", json={"profile": "unknown"})
        assert out.status_code == 422 and f"unknown target_id '{check}/T999'" in out.text
        payload["false_assurance_flags"][0]["target_ids"] = ["T001"]
        evidence[0]["locator"] = "T001"
        _custom_profile(monkeypatch, "ambiguous", payload)
        assert client.put(p + "/interpretation?breaking=true", json={"profile": "ambiguous"}).status_code == 422
    assert before == [p.read_bytes() for p in fixed]
    assert client.get(p + "/interpretation").json()["stale"]  # the paper's AI settings now name the last profile
    assert client.patch(p + "/ai-settings", json={"tasks": {"interpretation": {"profile": "joint"}}}).json()["outdated"] == []

    # The desktop asks for both tracks in parallel. A busy check is not a change in either basis.
    with ThreadPoolExecutor(max_workers=2) as pool:
        reads = [pool.submit(client.get, f"/v1/packages/{pkg.id}/interpretation") for pkg in (a, b)]
        for read in reads:
            response = read.result(timeout=30)
            assert response.is_success and not response.json()["stale"], response.text
        html = b.path(report.REPORT).read_bytes()
        with monkeypatch.context() as patch, a.locked():
            patch.setattr(interpretation_checks, "_READ_WAIT_SECONDS", 0)
            for response in (client.get(p + "/interpretation"), client.get(p + "/report"), client.put(p + "/archive")):
                assert response.status_code == 409 and response.json()["code"] == "checks_busy", response.text
            pool.submit(report.reconcile, b).result(timeout=30)
        assert b.path(report.REPORT).read_bytes() == html
        assert report.shown_interpretation(client.get(p + "/report").text)

    # A completed call gets a longer wait than a read. Simulate contention at the first
    # save attempt, with the read deadline already expired, without sleeping for that deadline.
    def check_save(url, request, sibling, module, method, generate):
        lock = sibling._lock
        acquire = lock.acquire
        attempts = []

        def once_busy(blocking=True):
            if not blocking:
                attempts.append(1)
                if len(attempts) == 1:
                    return False
            return acquire(blocking)

        with monkeypatch.context() as patch:
            def completed(*args, **kwargs):
                assert not attempts
                result = generate(*args, **kwargs)
                patch.setattr(interpretation_checks, "_READ_WAIT_SECONDS", 0)
                patch.setattr(lock, "acquire", once_busy)
                return result

            patch.setattr(module, method, completed)
            response = client.put(url, json=request)
            assert response.is_success and len(attempts) >= 2, response.text

    check_save(p + "/interpretation", req, a, interpretation.llm, "run", interpretation.llm.run)
    # Return the same methods finding so both interpretations should still be current.
    saved = descriptive.get(a)
    check_save(f"/v1/packages/{a.id}/descriptive", {}, b, descriptive, "_generate_single", lambda *args, **kwargs: saved)
    assert not client.get(p + "/interpretation").json()["stale"]

    # A stale execution result must disappear from the other prompt even while Descriptive stays current.
    original = a.path("comparison.json").read_bytes()
    a.path("comparison.json").write_bytes(original + b" ")
    assert client.get(p + "/interpretation").json()["stale"]
    assert not report.shown_interpretation(client.get(p + "/report").text)
    newer = client.post(p + "/interpretation:preview", json={}).json()["prompt"]
    assert "[computational/T001]" not in newer and "[D01]" in newer
    assert client.put(p + "/archive").status_code == 409
    a.path("comparison.json").write_bytes(original)
    assert not client.get(p + "/interpretation").json()["stale"]

    # Shared targets changed. Neither execution still applies, but the paper and scripts remain comparable.
    target = targets_url(client, a.id) + "/targets/T001"
    assert client.patch(target, params={"breaking": True}, json={"disabled": True}).is_success
    for pkg in (a, b):
        assert client.get(f"/v1/packages/{pkg.id}/interpretation").json()["stale"]
    path = f"/v1/packages/{a.id}/interpretation"
    only = client.post(path + ":preview", json={}).json()["prompt"]
    assert "[D01]" in only and "[recreation/T001]" not in only and "verdict=verified" not in only
    assert client.patch(target, json={"disabled": False}).is_success
    assert not client.get(p + "/interpretation").json()["stale"]

    # Revoking the other check while generation is in flight prevents the commit.
    previous = b.path(interpretation.FILE).read_bytes()
    real = interpretation.llm.run

    def withdraw(*args, **kwargs):
        call = real(*args, **kwargs)
        assert client.delete(f"/v1/packages/{a.id}/descriptive").status_code == 204
        return call

    monkeypatch.setattr(interpretation.llm, "run", withdraw)
    assert client.put(p + "/interpretation", json=req).status_code == 409
    assert b.path(interpretation.FILE).read_bytes() == previous
    for pkg in (a, b):
        assert client.get(f"/v1/packages/{pkg.id}/interpretation").json()["stale"]
        assert not report.shown_interpretation(client.get(f"/v1/packages/{pkg.id}/report").text)
