"""Public descriptions of how a run was made follow the recorded track and execution evidence, never a guess (#176)."""
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
import respx

from reprocrowd import evidence, pilot_copy
from reprocrowd.package import Registry
from reprocrowd.schemas.common import now
from reprocrowd.schemas.manifest import OtherMeta
from test_pilots import FORK, REPO, _zip, body, gh  # noqa: F401
from test_zenodo import ME, mock_zenodo, ready_published

AGENT = "AI coding agent"
NO_AUTHOR = "The record doesn't show who wrote the analysis code"


def job(kind, status, created, finished=None):
    return SimpleNamespace(type=kind, status=status, created_at=created, finished_at=finished)


def test_only_a_successful_code_generation_job_before_the_run_counts():
    from datetime import datetime, timezone
    t = datetime(2026, 1, 1, tzinfo=timezone.utc)
    run = job("run", "succeeded", t)
    before = job("codegen", "succeeded", t - timedelta(hours=2), t - timedelta(hours=1))
    failed = job("codegen", "failed", t - timedelta(minutes=50), t - timedelta(minutes=40))
    after = job("codegen", "succeeded", t + timedelta(minutes=1), t + timedelta(minutes=5))
    running = job("codegen", "running", t - timedelta(minutes=5))
    assert evidence.codegen_before([before, failed, running, run, after], run) is before
    assert evidence.codegen_before([failed, run, after], run) is None  # a later or failed job says nothing about the code that ran
    assert evidence.codegen_before([before], None) is None  # no run: nothing ran
    run = job("run", "succeeded", t + timedelta(microseconds=200_000))
    same_second = job("codegen", "succeeded", t + timedelta(microseconds=400_000), t)  # finished_at is kept to the second
    assert evidence.codegen_before([before, run, same_second], run) is before  # started after the run, so it can't count


@pytest.mark.parametrize("track,origin,says,never", [
    ("recreation", "coding_agent_job", ["recreating the analysis", AGENT, "doesn't show who wrote each line", "not verified blinding"], []),
    ("recreation", "not_recorded", ["recreating the analysis", NO_AUTHOR], [AGENT, "blinding"]),
    ("recreation", None, ["recreating the analysis", NO_AUTHOR], [AGENT, "blinding"]),  # older evidence: unknown
    (None, "not_recorded", ["doesn't record whether its analysis recreates the study", NO_AUTHOR], [AGENT, "blinding", "recreating"]),
    (None, "coding_agent_job", ["doesn't record whether", AGENT], ["blinding", "recreating"]),
])
def test_the_statement_follows_the_track_and_the_evidence(track, origin, says, never):
    text = pilot_copy.disclaimer(track, origin)
    assert "The app compared the submitted values" in text and "no person confirmed" in text  # the comparison, apart from authorship
    for s in says:
        assert s in text, s
    for s in never:
        assert s not in text, s
    assert pilot_copy.disclaimer("original_code", origin) == pilot_copy.ORIGINAL_CODE_DISCLAIMER


def _member_zip(track, ev):
    cmp = {"policy": "reprocrowd-compare/7", "settings": {"threshold": 5, "rounding": "reported"}, "summary": {"match": 1}, "rows": [{"type": "number"}]}
    kinds = {"datapackage.json": "manifest", "comparison.json": "report", "licenses.json": "export", "evidence/execution.json": "report"}
    members = {"datapackage.json": {"reprocrowd": {"track": track}}, "comparison.json": cmp}
    if ev is not None:
        members["evidence/execution.json"] = ev
    files = [{"path": p, "kind": kinds[p], "rights": "ours", "license": "CC-BY-4.0" if kinds[p] == "report" else "CC0-1.0"} for p in [*members, "licenses.json"]]
    members["licenses.json"] = {"policy": "reprocrowd-licensing/1", "files": files}
    return _zip(**{k.replace(".", "__"): v for k, v in members.items()})


@pytest.mark.parametrize("track,ev,expected", [
    ("recreation", {"code_origin": "coding_agent_job"}, ("recreation", "coding_agent_job")),
    ("recreation", {"code_origin": "not_recorded"}, ("recreation", "not_recorded")),
    ("recreation", {"codegen": {"profile": "x"}}, ("recreation", "not_recorded")),  # a ZIP from before code_origin: unknown, not an agent's
    ("recreation", None, ("recreation", "not_recorded")),
    ("recreation", {"code_origin": "written by a person"}, ("recreation", "not_recorded")),
    (None, {"code_origin": "coding_agent_job"}, (None, "coding_agent_job")),
    ("something else", {}, (None, "not_recorded")),
    ("recreation", "{not json", ("recreation", "not_recorded")),  # optional evidence: unreadable counts as unknown, the run is still copied
    ("recreation", {"code_origin": "authors_code", "track": "recreation"}, ("recreation", "not_recorded")),  # not what a recreation records
    ("recreation", {"code_origin": "authors_code", "track": "original_code"}, ("recreation", "not_recorded")),  # the ZIP's track decides
])
def test_the_action_reads_the_method_from_the_zip(track, ev, expected):
    s, _ = pilot_copy._from_zip(_member_zip(track, ev))
    assert (s["track"], s["code_origin"]) == expected


@pytest.mark.parametrize("track,expected", [("original_code", "authors_code"), ("recreation", "not_recorded"), (None, "not_recorded")])
def test_the_database_reads_the_origin_against_the_zips_track(tmp_path, track, expected):
    """As the pilot Action does: authors_code stands only in a ZIP whose manifest says original code, whatever the evidence claims."""
    from reprocrowd.database import _code_origin
    path = tmp_path / "run.zip"
    path.write_bytes(_member_zip(track, {"code_origin": "authors_code", "track": "original_code"}))
    assert _code_origin(path) == expected


def _no_track(client, pkg):
    with Registry().get(pkg).edit() as m:
        m.reprocrowd.track = None
    P = f"/v1/packages/{pkg}"
    assert client.put(P + "/report", json={}).status_code in (200, 201) and client.put(P + "/archive").status_code == 200


def _codegen_before_the_run(client, pkg):
    """A successful code-generation job recorded before the latest run (as the agent would leave one), then the report again."""
    p = Registry().get(pkg)
    run = evidence.latest_run(p)
    raw = json.loads(p.path(f"jobs/{run.id}.json").read_text())
    start = run.created_at - timedelta(hours=1)
    raw |= {"id": "job-20200101-000000-c0de", "type": "codegen", "status": "succeeded", "profile": "fake", "request": {"model": "m"},
            "created_at": start.isoformat(), "finished_at": (start + timedelta(minutes=5)).isoformat(),
            "result": {"type": "codegen", "changed_files": ["analysis.py"], "todo": {"remaining": 0, "files": []}}}
    p.path("jobs/job-20200101-000000-c0de.json").write_text(json.dumps(raw))
    P = f"/v1/packages/{pkg}"
    assert client.put(P + "/report", json={}).status_code in (200, 201) and client.put(P + "/archive").status_code == 200


def test_a_report_from_before_code_origin_is_described_as_not_recorded(client, pkg):
    """Older published evidence holds no code_origin: what it can't show stays unknown, whatever jobs the package has."""
    from reprocrowd.database import _code_origin
    from reprocrowd.report import archive_path
    ready_published(client, pkg)
    _codegen_before_the_run(client, pkg)
    p = Registry().get(pkg)
    assert _code_origin(archive_path(p)) == "coding_agent_job"
    ev = json.loads(p.path("evidence/execution.json").read_text())
    ev.pop("code_origin")
    with p.edit() as m:  # as an older version of the app wrote it
        p.write_json(m, "execution-evidence", "evidence/execution.json", ev, schema="execution-evidence", meta=OtherMeta(kind="report", added_at=now()))
    assert client.put(f"/v1/packages/{pkg}/archive").status_code == 200
    assert _code_origin(archive_path(p)) == "not_recorded"


@pytest.mark.parametrize("variant", ["manual", "no_track", "agent"])
def test_preview_report_release_and_deposit_say_the_same(client, pkg, gh, variant):  # noqa: F811
    ready_published(client, pkg)  # a script written by hand, then run: no code-generation job
    if variant == "no_track":
        _no_track(client, pkg)
    if variant == "agent":
        _codegen_before_the_run(client, pkg)
    p = Registry().get(pkg)
    P = f"/v1/packages/{pkg}"
    html = p.path("report.html").read_text()
    rec = client.post(P + "/pilots", json=body()).json()
    statement = json.loads(gh.blob(FORK, rec["tag"], "pilot.json"))["statement"]
    assert "is copied" in gh.run_action()[0]
    notes, issue = gh.releases[REPO][0]["body"], gh.issues[0]["body"]
    routes = mock_zenodo()  # inside the GitHub fixture's respx mock
    assert client.post(P + "/deposits", json={"zenodo_token": "t", "creators": ME}).status_code in (200, 201)
    description = json.loads(routes["create"].calls.last.request.content)["metadata"]["description"]
    public = [statement, notes, issue, description]
    import base64
    import httpx
    from test_submit import UPLOAD
    upload = respx.post("http://db.test/api/uploads").mock(return_value=httpx.Response(201, json=UPLOAD))
    assert client.post(P + "/submissions", json={}).status_code == 201
    meta = json.loads(base64.b64decode(upload.calls.last.request.headers["x-package-metadata"]))
    # the package database gets the same facts as the other channels, from the same evidence
    assert meta["summary"]["code_origin"] == ("coding_agent_job" if variant == "agent" else "not_recorded")
    assert meta["summary"].get("track") == (None if variant == "no_track" else "recreation")
    if variant == "agent":
        assert all(AGENT in t for t in public), public
        assert all("not verified blinding" in t for t in (statement, description)), (statement, description)
        assert "A code-generation job (job-20200101-000000-c0de) succeeded before this run" in html
    else:
        assert not any(AGENT in t or "written by an AI" in t for t in public), public
        assert all("doesn't show who wrote" in t for t in public), public
        assert "Not recorded: no code-generation job succeeded before this run" in html
    if variant == "no_track":
        assert all("doesn't record whether" in t for t in public) and not any("recreating the analysis" in t for t in public)
        assert "Track unspecified" in html
