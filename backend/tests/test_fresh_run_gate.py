"""A fresh run before archiving or publishing changed analysis code or inputs (#116), in both tracks.

Analysis code and the inputs a run uses (a text or Markdown file used as data included) must be what the latest run launched
from: an edit, an addition or a removal refuses every shareable path with 409 run_stale, also after the report was regenerated,
until the analysis runs again. Documentation needs no new run. Local inspection, blocked packages, older runs without a launch
snapshot and the separate checks for stale reports, stale ZIPs and altered outputs stay as they were."""
import json

import httpx
import pytest
import respx
from typer.testing import CliRunner

from fake_snakemake import snakefile
from reprocrowd import cli, evidence
from reprocrowd.errors import ApiError
from reprocrowd.library import Workspace
from reprocrowd.package import Registry, sha256_file
from test_api import mock_openalex, problem
from test_jobs import wait
from test_original_code_e2e import blocked_package, claim, confined, cell, one, report as report_a, verdict_of, writes  # noqa: F401
from test_original_code_run import configure, run_job
from test_original_code_stage1 import add_inputs, pkg_a  # noqa: F401
from test_pilots import body as pilot_body, gh  # noqa: F401
from test_run import SCRIPT, package_with_targets
from test_submit import UPLOAD, ready
from test_track_a_ports import PORT, approve_port, published as ported_package, write_port
from test_zenodo import ME, mock_zenodo, ready_published

EDIT = "# edited after the run\n"


def run_b(client, pkg):
    assert wait(client, pkg, client.post(f"/v1/packages/{pkg}/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"


def refused(response, *files):
    """409 run_stale, naming each of ``files``, and telling the person to run the analysis again."""
    p = problem(response, 409, "run_stale")
    assert "run the analysis again" in p["detail"]
    for f in files:
        assert f in p["files"] and f in p["detail"], p
    return p


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response


def archived(root, pkg):
    """The ZIP on disk and its record, to check that a refusal leaves both as they were."""
    info = Registry().get(pkg).load().reprocrowd.archive
    return info.model_dump(mode="json"), sha256_file(root / info.path)


# ---------- Track B ----------


def test_track_b_changed_script_needs_a_run_even_after_the_report(client, pkg):
    P = f"/v1/packages/{pkg}"
    root = ready(client, pkg)
    before = archived(root, pkg)
    (root / "Snakefile").write_text(snakefile(SCRIPT + EDIT))

    ev = client.get(P + "/evidence").json()
    assert ev["stale"] == ["Snakefile"] and ev["added_since_run"] == []
    refused(client.put(P + "/archive"), "Snakefile")
    assert archived(root, pkg) == before  # the earlier ZIP is neither overwritten nor withdrawn
    refused(client.get(P + "/archive"), "Snakefile")
    refused(client.get(P + "/archive/status"), "Snakefile")

    # local inspection still works, and a regenerated report records the change but can't say what ran
    for path in ("/report", "/evidence", "/comparison", "/validation"):
        assert client.get(P + path).status_code == 200, path
    assert client.put(P + "/report", json={}).status_code == 200
    assert json.loads((root / "evidence" / "execution.json").read_text())["stale"] == ["Snakefile"]
    refused(client.put(P + "/archive"), "Snakefile")
    refused(client.get(P + "/archive"), "Snakefile")
    refused(client.get(P + "/archive/status"), "Snakefile")
    assert archived(root, pkg) == before

    # a run of the edited code is current; its report and ZIP come next, each checked on its own
    run_b(client, pkg)
    problem(client.put(P + "/archive"), 409, "report_stale")
    problem(client.get(P + "/archive"), 409, "report_stale")
    assert client.put(P + "/report", json={}).status_code == 200
    problem(client.get(P + "/archive"), 409, "archive_stale")
    assert client.put(P + "/archive").status_code == 200
    assert client.get(P + "/archive").status_code == 200 and client.get(P + "/archive/status").status_code == 200


@pytest.mark.parametrize("name", ["params.txt", "codebook.md"])
def test_track_b_text_and_markdown_inputs_count(client, pkg, tmp_path, name):
    """A text or Markdown file registered as an input the run uses is data: editing it needs a run."""
    P = f"/v1/packages/{pkg}"
    root = package_with_targets(client, pkg)
    (tmp_path / name).write_text("alpha = 0.05\n")
    assert client.post(P + "/inputs", json={"path": str(tmp_path / name)}).status_code == 201
    rel = f"inputs/{name}"
    (root / "Snakefile").write_text(snakefile(SCRIPT))
    run_b(client, pkg)
    assert client.put(P + "/report", json={}).status_code == 201
    assert client.put(P + "/archive").status_code == 201

    (root / rel).write_text("alpha = 0.10\n")
    assert client.get(P + "/evidence").json()["stale"] == [rel]
    refused(client.put(P + "/archive"), rel)
    assert client.put(P + "/report", json={}).status_code == 200
    refused(client.put(P + "/archive"), rel)
    (root / rel).write_text("alpha = 0.05\n")  # the bytes the run read: current again (an input is never refreshed in place)
    assert client.get(P + "/evidence").json()["stale"] == []
    ok(client.put(P + "/report", json={}))
    ok(client.put(P + "/archive"))


def test_track_b_added_and_removed_analysis_files(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    root = ready(client, pkg)

    (root / "helper.py").write_text("X = 1\n")  # on disk only: nobody registered it yet, but the next run would use it
    ev = client.get(P + "/evidence").json()
    assert ev["stale"] == [] and ev["added_since_run"] == ["helper.py"]
    refused(client.put(P + "/archive"), "helper.py")
    assert client.post(P + ":sync").status_code == 200  # registered as code: the same
    refused(client.put(P + "/archive"), "helper.py")
    assert client.put(P + "/report", json={}).status_code == 200
    refused(client.put(P + "/archive"), "helper.py")
    run_b(client, pkg)
    ok(client.put(P + "/report", json={}))
    ok(client.put(P + "/archive"))

    (root / "helper.py").unlink()  # removed after the run that had it
    assert client.get(P + "/evidence").json()["stale"] == ["helper.py"]
    refused(client.put(P + "/archive"), "helper.py")
    assert client.post(P + ":sync").status_code == 200
    refused(client.put(P + "/archive"), "helper.py")

    run_b(client, pkg)
    (tmp_path / "late.csv").write_text("x\n1\n")  # a new used input the run never read
    assert client.post(P + "/inputs", json={"path": str(tmp_path / "late.csv")}).status_code == 201
    assert client.get(P + "/evidence").json()["added_since_run"] == ["inputs/late.csv"]
    refused(client.put(P + "/archive"), "inputs/late.csv")
    ok(client.patch(P + "/inputs/in-late.csv", json={"used": False}))  # marked unused: a run wouldn't read it
    assert client.get(P + "/evidence").json()["added_since_run"] == []


def test_track_b_documentation_needs_no_run(client, pkg):
    P = f"/v1/packages/{pkg}"
    root = ready(client, pkg)
    for name in ("README.md", "AGENT_PROMPT.md"):
        (root / name).write_text((root / name).read_text() + "\nA note for readers.\n")
    (root / "notes.md").write_text("What I tried.\n")
    (root / "docs").mkdir()
    (root / "docs" / "method.rst").write_text("Method\n======\n")
    ev = evidence.collect(Registry().get(pkg))
    assert ev.stale == [] and ev.added_since_run == []
    evidence.require_fresh_run(Registry().get(pkg))  # no refusal

    assert client.post(P + ":sync").status_code == 200  # notes.md and method.rst become code resources: still documentation
    assert client.get(P + "/evidence").json()["stale"] == [] and client.get(P + "/evidence").json()["added_since_run"] == []
    problem(client.get(P + "/archive"), 409, "archive_stale")  # the ZIP's README.md is the earlier one
    problem(client.get(P + "/archive/status"), 409, "archive_stale")
    assert client.put(P + "/report", json={}).status_code == 200
    assert client.put(P + "/archive").status_code == 200
    assert client.get(P + "/archive").status_code == 200


def test_track_b_legacy_run_that_recorded_documentation(client, pkg):
    """Runs recorded before documentation was left out hold README.md, AGENT_PROMPT.md and notes in their launch snapshot."""
    P = f"/v1/packages/{pkg}"
    root = ready(client, pkg)
    jid = client.get(P + "/jobs").json()[-1]["id"]
    job = json.loads((root / "jobs" / f"{jid}.json").read_text())
    job["result"]["snapshot"] |= {"README.md": "sha256:" + "0" * 64, "AGENT_PROMPT.md": "sha256:" + "1" * 64, "notes.md": "sha256:" + "2" * 64}
    (root / "jobs" / f"{jid}.json").write_text(json.dumps(job))
    ev = client.get(P + "/evidence").json()
    assert ev["stale"] == [] and ev["added_since_run"] == []
    assert client.get(P + "/archive").status_code == 200  # the published evidence still matches
    assert evidence.launched_from("recreation", job["result"]["snapshot"]) == {
        k: v for k, v in job["result"]["snapshot"].items() if k not in ("README.md", "AGENT_PROMPT.md", "notes.md")}

    # a used input called README.md is data, also in an older record
    job["result"]["snapshot"]["inputs/README.md"] = "sha256:" + "3" * 64
    (root / "jobs" / f"{jid}.json").write_text(json.dumps(job))
    assert client.get(P + "/evidence").json()["stale"] == ["inputs/README.md"]
    refused(client.get(P + "/archive"), "inputs/README.md")


def test_track_b_separate_checks_stay_separate(client, pkg):
    P = f"/v1/packages/{pkg}"
    root = ready(client, pkg)
    results = root / "outputs" / "results.json"
    original = results.read_bytes()
    results.write_text(results.read_text().replace("2.3149", "2.9"))  # altered outputs: a report question, not a run question
    assert client.get(P + "/evidence").json()["results_match_run"] is False
    problem(client.put(P + "/archive"), 409, "report_stale")
    problem(client.get(P + "/archive"), 409, "report_stale")
    results.write_bytes(original)
    assert client.get(P + "/archive").status_code == 200


def test_track_b_historical_run_without_snapshot(client, pkg):
    P = f"/v1/packages/{pkg}"
    root = ready(client, pkg)
    jid = client.get(P + "/jobs").json()[-1]["id"]
    job = json.loads((root / "jobs" / f"{jid}.json").read_text())
    job["result"]["snapshot"] = None
    (root / "jobs" / f"{jid}.json").write_text(json.dumps(job))
    (root / "Snakefile").write_text(snakefile(SCRIPT + EDIT))
    ok(client.post(P + ":sync"))
    ev = evidence.require_fresh_run(Registry().get(pkg))  # nothing to compare with: not refused as run_stale
    assert ev.stale is None and ev.stale_reason == "no snapshot (older run)"
    assert client.get(P + "/evidence").status_code == 200
    ok(client.put(P + "/report", json={}))
    ok(client.put(P + "/archive"))


# ---------- every publication path ----------


def test_every_shareable_path_refuses_until_a_new_run(client, pkg, gh, monkeypatch):  # noqa: F811
    P = f"/v1/packages/{pkg}"
    ready_published(client, pkg)
    root = Registry().get(pkg).root
    z = mock_zenodo()
    upload = respx.post("http://db.test/api/uploads").mock(return_value=httpx.Response(201, json=UPLOAD))
    draft = client.post(P + "/deposits", json={"zenodo_token": "t", "creators": ME})
    assert draft.status_code == 201, draft.text
    uploads = z["upload"].call_count

    (root / "Snakefile").write_text(snakefile(SCRIPT + EDIT))
    assert client.put(P + "/report", json={}).status_code == 200  # regenerated: refused all the same
    before = archived(root, pkg)
    for method, path, payload in (
        ("PUT", "/archive", None),
        ("GET", "/archive", None),
        ("GET", "/archive/status", None),
        ("POST", "/submissions", {}),
        ("POST", "/deposits:preview", {"creators": ME}),
        ("POST", "/deposits", {"zenodo_token": "t", "creators": ME}),
        ("POST", f"/deposits/{draft.json()['id']}:publish", {"zenodo_token": "t", "submitter": ME[0]}),
        ("POST", "/pilots:preview", {}),
        ("POST", "/pilots", pilot_body()),
    ):
        refused(client.request(method, P + path, json=payload), "Snakefile")
    assert archived(root, pkg) == before
    assert not upload.called and not z["publish"].called and z["upload"].call_count == uploads and z["create"].call_count == 1
    assert gh.writes == []  # none of the refusals reached Zenodo, GitHub or the database

    # rc and the Python library say the same
    with monkeypatch.context() as m:  # cli.httpx is the httpx module that the Zenodo client uses too
        m.setattr(cli.httpx, "request", lambda method, url, **kw: client.request(
            method, url.replace("http://rc.test/v1", "/v1"), json=kw.get("json"), params=kw.get("params"), headers=kw.get("headers")))
        r = CliRunner().invoke(cli.app, ["--url", "http://rc.test/v1", "archive", pkg])
    assert r.exit_code == 1 and "error 409 run_stale" in r.output and "Snakefile" in r.output
    with pytest.raises(ApiError) as e:
        Workspace().open_package(root).write_archive()
    assert e.value.code == "run_stale" and e.value.details["changed"] == ["Snakefile"] and e.value.details["added"] == []

    # after a run, its report and its ZIP, everything goes ahead again
    run_b(client, pkg)
    assert client.put(P + "/report", json={}).status_code == 200
    assert client.put(P + "/archive").status_code == 200
    assert client.get(P + "/archive").status_code == 200 and client.get(P + "/archive/status").status_code == 200
    problem(client.post(f"{P}/deposits/{draft.json()['id']}:publish", json={"zenodo_token": "t", "submitter": ME[0]}), 409, "archive_stale")
    assert client.post(P + "/deposits:preview", json={"creators": ME}).status_code == 200
    fresh = client.post(P + "/deposits", json={"zenodo_token": "t", "creators": ME})
    assert fresh.status_code == 201, fresh.text
    published = client.post(f"{P}/deposits/{fresh.json()['id']}:publish", json={"zenodo_token": "t", "submitter": ME[0]})
    assert published.status_code == 200 and published.json()["status"] == "published", published.text
    assert client.post(P + "/pilots:preview", json={}).status_code == 200
    pilot = client.post(P + "/pilots", json=pilot_body())
    assert pilot.status_code == 200, pilot.text
    sub = client.post(P + "/submissions", json={})
    assert sub.status_code == 201 and upload.called, sub.text


# ---------- Track A ----------


def test_track_a_changed_author_script_needs_a_run(confined, pkg_a, tmp_path):  # noqa: F811
    url = one(confined, pkg_a, tmp_path, 1.23, "1.23")
    report_a(confined, url)
    assert confined.put(url + "/archive").status_code == 201
    before = (pkg_a.load().reprocrowd.archive.model_dump(mode="json"), sha256_file(pkg_a.path(pkg_a.load().reprocrowd.archive.path)))
    script = pkg_a.path("inputs/proj/a.py")
    original = script.read_bytes()
    script.write_bytes(original + EDIT.encode())
    refused(confined.put(url + "/archive"), "inputs/proj/a.py")
    refused(confined.get(url + "/archive/status"), "inputs/proj/a.py")
    assert verdict_of(confined, url)["package_status"] == "stale_or_invalid"  # local inspection still works
    report_a(confined, url)
    refused(confined.put(url + "/archive"), "inputs/proj/a.py")
    refused(confined.get(url + "/archive"), "inputs/proj/a.py")
    assert (pkg_a.load().reprocrowd.archive.model_dump(mode="json"), sha256_file(pkg_a.path(pkg_a.load().reprocrowd.archive.path))) == before
    script.write_bytes(original)  # the authors' bytes the run staged: current again (write_text would change line endings on Windows)
    problem(confined.put(url + "/archive"), 409, "report_stale")  # the report regenerated meanwhile describes the edit
    report_a(confined, url)
    ok(confined.put(url + "/archive"))
    ok(confined.get(url + "/archive"))


@pytest.mark.parametrize("name", ["params.txt", "codebook.md"])
def test_track_a_text_and_markdown_inputs_count(confined, pkg_a, tmp_path, name):  # noqa: F811
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n1.23\n"), name: "alpha = 0.05\n"},
                       targets=[{"type": "number", "description": "mean RT", "expected": "1.23", "unreferenced": True, "note": "Table 1, p. 4: 1.23"}],
                       mappings=[cell()])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    report_a(confined, url)
    assert confined.put(url + "/archive").status_code == 201
    pkg_a.path(f"inputs/proj/{name}").write_text("alpha = 0.10\n")
    refused(confined.put(url + "/archive"), f"inputs/proj/{name}")
    report_a(confined, url)
    refused(confined.put(url + "/archive"), f"inputs/proj/{name}")


def test_track_a_added_and_removed_inputs(confined, pkg_a, tmp_path):  # noqa: F811
    url = one(confined, pkg_a, tmp_path, 1.23, "1.23")
    report_a(confined, url)
    assert confined.put(url + "/archive").status_code == 201
    add_inputs(confined, pkg_a, tmp_path, {"extra.csv": "x\n1\n"}, name="late")  # used by default
    refused(confined.put(url + "/archive"), "inputs/late/extra.csv")
    pkg_a.path("inputs/late/extra.csv").unlink()
    pkg_a.path("inputs/proj/a.py").unlink()  # the script that ran
    p = problem(confined.put(url + "/archive"), 409, "run_stale")
    assert "inputs/proj/a.py" in p["changed"]


def test_track_a_enabled_port_counts(confined, tmp_path):
    pkg, url = ported_package(confined, tmp_path)
    write_port(pkg, "print(1)\n", "draft.py")  # a draft no entrypoint runs changes nothing
    evidence.require_fresh_run(pkg)
    write_port(pkg, PORT + EDIT)
    refused(confined.put(url + "/archive"), "ports/model.py")
    report_a(confined, url)
    refused(confined.put(url + "/archive"), "ports/model.py")
    ok(approve_port(confined, pkg, url))
    assert run_job(confined, pkg, url, runs=2)["status"] == "succeeded"
    problem(confined.put(url + "/archive"), 409, "report_stale")
    report_a(confined, url)
    ok(confined.put(url + "/archive"))
    ok(confined.get(url + "/archive"))


def test_track_a_documentation_outside_inputs_needs_no_run(confined, pkg_a, tmp_path):  # noqa: F811
    url = one(confined, pkg_a, tmp_path, 1.23, "1.23")
    pkg_a.path("notes.md").write_text("What I checked.\n")
    pkg_a.path("README.md").write_text("About this reproduction.\n")
    ev = evidence.require_fresh_run(pkg_a)
    assert ev.stale == [] and ev.added_since_run == []
    report_a(confined, url)
    assert confined.put(url + "/archive").status_code == 201


def test_track_a_blocked_packages_still_archive(confined, pkg_a, tmp_path):  # noqa: F811
    # blocked without a run: nothing to compare with
    url = blocked_package(confined, pkg_a, None, tmp_path, blockers=[])
    assert verdict_of(confined, url)["package_status"] == "blocked"
    report_a(confined, url)
    assert confined.put(url + "/archive").status_code == 201


def test_track_a_run_that_was_blocked_archives_until_edited(confined, pkg_a, tmp_path):  # noqa: F811
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "raise SystemExit(3)\n"}, mappings=[cell()])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "failed"
    assert verdict_of(confined, url)["package_status"] == "blocked"
    report_a(confined, url)
    assert confined.put(url + "/archive").status_code == 201
    pkg_a.path("inputs/proj/a.py").write_text("raise SystemExit(4)\n")
    refused(confined.put(url + "/archive"), "inputs/proj/a.py")


@respx.mock
def test_track_a_publication_paths_refuse(confined, tmp_path):
    mock_openalex()
    pkg, url = ported_package(confined, tmp_path)
    z = mock_zenodo()
    draft = confined.post(url + "/deposits", json={"zenodo_token": "t", "creators": ME, "exclude": ["inputs"]})
    assert draft.status_code == 201, draft.text
    pkg.path("inputs/proj/data.dta").write_bytes(b"y")
    for method, path, payload in (
        ("POST", "/deposits:preview", {"creators": ME}),
        ("POST", "/deposits", {"zenodo_token": "t", "creators": ME}),
        ("POST", f"/deposits/{draft.json()['id']}:publish", {"zenodo_token": "t", "submitter": ME[0]}),
        ("POST", "/submissions", {}),
    ):
        refused(confined.request(method, url + path, json=payload), "inputs/proj/data.dta")
    assert not z["publish"].called and z["create"].call_count == 1


def test_tracked_code_under_app_folder_still_counts(client, pkg):
    """Directory exclusions apply only to unregistered files; tracked code under figures/, metadata/, schemas/ or fulltext/ counts."""
    P = f"/v1/packages/{pkg}"
    root = package_with_targets(client, pkg)
    plot = root / "figures" / "plot.py"
    plot.parent.mkdir(parents=True, exist_ok=True)
    plot.write_text("SCALE = 1\n")
    assert client.post(P + ":sync").status_code == 200
    (root / "Snakefile").write_text(snakefile(SCRIPT))
    run_b(client, pkg)
    assert client.put(P + "/report", json={}).status_code == 201
    assert client.put(P + "/archive").status_code == 201
    plot.write_text("SCALE = 2\n")
    assert client.put(P + "/report", json={}).status_code == 200
    refused(client.put(P + "/archive"), "figures/plot.py")
    run_b(client, pkg)
    assert client.put(P + "/report", json={}).status_code == 200
    assert client.put(P + "/archive").status_code == 200
