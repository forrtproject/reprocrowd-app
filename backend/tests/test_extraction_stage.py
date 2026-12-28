"""Extraction without a track: it runs, resumes and stops on the paper alone, and automatic mode can go on from it. Offline."""
from __future__ import annotations

import json
from threading import Event, Thread

import pytest
from typer.testing import CliRunner

from reprocrowd import cli, extraction_stage, locks, main_claims, package_provenance, passages, same_results
from reprocrowd.errors import ApiError, conflict
from reprocrowd.library import Workspace
from reprocrowd.package import Registry
from test_automation import client, new_package, post, settle  # noqa: F401


@pytest.fixture
def paper(client, tmp_path):  # noqa: F811
    """A package with the parsed paper, and no track, data or code."""
    url = new_package(client, tmp_path, name="paper", track=None, data=False)
    assert client.get(url).json()["track"] is None
    return url


def package(url):
    return Registry().get(url.rsplit("/", 1)[1])


def calls(url) -> list[str]:
    return [(json.loads(p.read_text())["recipe"] or {}).get("name", "").split("/")[0]
            for p in sorted(package(url).root.glob("llm-calls/*/call.json"), key=lambda p: p.stat().st_mtime_ns)]


def test_everything_is_extracted_without_a_track_and_kept_when_run_again(client, paper, monkeypatch):  # noqa: F811
    monkeypatch.setattr(passages, "MIN_CHARS", 0)
    before = client.get(paper + "/extraction").json()
    assert before["targets"] == [] and before["same_results"]["search"] is None and not before["texts"][0]["cited"]
    r = client.post(paper + "/extraction", json={})
    assert r.status_code == 200, r.text
    got = r.json()["result"]
    assert calls(paper) == ["passages", "targets", "same-results", "main-claims"]
    assert got["targets"] and got["texts"][0]["cited"] and got["calls"][0]["shown"]["selected_by"] == "selection"
    assert {o["source"] for o in got["origins"]} == {"model"} and got["sha256"] != before["sha256"]
    assert got["same_results"]["search"] and got["main_claims"]["search"] and not got["same_results"]["stale"]
    assert client.get(paper + "/extraction").json() == got
    assert client.post(paper + "/extraction").json()["result"] == got and len(calls(paper)) == 4
    root = package(paper).root
    assert not any((root / name).exists() for name in ("jobs/automation.json", "results_schema.json", "analysis_plan.json"))
    assert json.loads((root / "actions.json").read_text())["llm_runs"] == [] and client.get(paper + "/validation").json()["valid"]


def test_the_hash_follows_the_content(client, paper):  # noqa: F811
    first = client.post(paper + "/extraction").json()["result"]
    target = first["targets"][0]["id"]
    assert client.patch(f"{paper}/targets/{target}", json={"disabled": True}).status_code == 200
    left_out = client.get(paper + "/extraction").json()
    assert target not in [t["id"] for t in left_out["targets"]] and left_out["sha256"] != first["sha256"]
    client.patch(f"{paper}/targets/{target}", json={"disabled": False})
    assert client.get(paper + "/extraction").json()["sha256"] == first["sha256"]


def test_a_search_that_is_off_makes_no_call_and_a_later_run_adds_it(client, paper):  # noqa: F811
    client.post(paper + "/extraction", json={"link_same_results": False, "find_main_claims": False})
    assert calls(paper) == ["targets"]
    client.post(paper + "/extraction", json={"link_same_results": False})
    assert calls(paper) == ["targets", "main-claims"]


def test_a_failed_search_is_a_warning_and_a_failed_target_extraction_an_error(client, paper, monkeypatch):  # noqa: F811
    r = client.post(paper + "/extraction", json={"llm_profile": "fail"})
    assert r.status_code == 502 and client.get(paper + "/targets/runs").json() == []

    def fail(*args, **kwargs):
        raise ApiError(502, "llm_call_failed", "no luck")
    for module in (same_results, main_claims):
        monkeypatch.setattr(module, "find", fail)
    warnings = client.post(paper + "/extraction", json={"llm_profile": "scenario"}).json()["warnings"]  # the failed call fixed the other one
    assert len(warnings) == 2 and all("no luck" in w for w in warnings) and client.get(paper + "/targets").json()


def test_a_run_stopped_after_the_targets_goes_on_from_there(client, paper, monkeypatch):  # noqa: F811
    real = same_results.find

    def stopped(*args, **kwargs):
        raise conflict("llm_call_cancelled", "The LLM call was cancelled.")
    monkeypatch.setattr(same_results, "find", stopped)
    r = client.post(paper + "/extraction")
    assert r.status_code == 409 and r.json()["code"] == "llm_call_cancelled" and calls(paper) == ["targets"]
    monkeypatch.setattr(same_results, "find", real)
    assert client.post(paper + "/extraction").status_code == 200 and calls(paper) == ["targets", "same-results", "main-claims"]


def test_cancel_stops_the_running_call_and_nothing_else_runs_meanwhile(client, paper, monkeypatch):  # noqa: F811
    assert client.post(paper + "/extraction:cancel").json() == {"cancelled": False}
    pkg, started, answer = package(paper), Event(), []
    real = extraction_stage.extract

    def extract(*args, **kwargs):
        started.set()
        return real(*args, **kwargs)
    monkeypatch.setattr(extraction_stage, "extract", extract)
    t = Thread(target=lambda: answer.append(client.post(paper + "/extraction", json={"llm_profile": "sleep"})))
    t.start()
    try:
        assert started.wait(10)
        assert client.post(paper + "/extraction").json()["code"] == "automation_running"
        assert post(client, paper, expect=409, action="start")["code"] == "automation_running"
        assert client.get("/v1/running").json() == [{"package": pkg.id, "kind": "extraction"}]
    finally:
        assert client.post(paper + "/extraction:cancel").json() == {"cancelled": True}
        t.join(20)
    assert client.get("/v1/running").json() == []
    assert not t.is_alive() and answer[0].json()["code"] == "llm_call_cancelled"
    assert client.get(paper + "/targets/runs").json() == []
    slot = locks.hold(locks.automation_slot(pkg.root))
    assert slot is not None
    slot.release()
    assert client.post(paper + "/extraction", json={"llm_profile": "scenario"}).status_code == 200


def test_what_is_missing_or_emptied_is_said_before_any_call(client, tmp_path, paper):  # noqa: F811
    empty = new_package(client, tmp_path, name="empty", paper=False, data=False)
    assert client.post(empty + "/extraction").json()["code"] == "source_missing"
    assert client.post(paper + "/extraction", json={"extraction": "ex-other"}).json()["code"] == "source_missing"
    assert client.post(paper + "/extraction", json={"targets_recipe": "targets/none"}).json()["code"] == "unknown_recipe"
    assert calls(paper) == []
    client.post(paper + "/extraction")
    run = client.get(paper + "/targets/runs").json()[0]["id"]
    client.patch(f"{paper}/targets/runs/{run}", json={"disabled": True})
    n = len(calls(paper))
    assert client.post(paper + "/extraction").json()["code"] == "targets_empty" and len(calls(paper)) == n


@pytest.mark.parametrize("track", ["recreation", "original_code"])
def test_automatic_mode_goes_on_from_an_extraction(client, tmp_path, track):  # noqa: F811
    url = new_package(client, tmp_path, track=track)
    targets = client.post(url + "/extraction").json()["result"]["targets"]
    before = calls(url)
    post(client, url, action="start", mode="review_targets")
    assert settle(client, url)["problem"]["code"] == "targets_review"
    assert calls(url) == before and client.get(url + "/targets").json()
    assert client.get(url + "/extraction").json()["targets"] == targets


def test_track_defaults_and_explicit_null(client, tmp_path, paper):  # noqa: F811
    assert client.post("/v1/packages", json={"path": str(tmp_path / "default")}).json()["track"] == "recreation"
    ws = Workspace()
    assert ws.create(tmp_path / "none", track=None).manifest().reprocrowd.track is None
    assert ws.create_package(tmp_path / "normal").manifest().reprocrowd.track == "recreation"
    path = tmp_path / "original"
    ws.unregister(ws.create(path, track="original_code").id)
    with pytest.raises(ApiError) as mismatch:
        ws.create(path, adopt=True, track="recreation")
    assert mismatch.value.code == "track_mismatch"
    assert ws.create(path, adopt=True).manifest().reprocrowd.track == "original_code"


def test_the_library_runs_it_and_a_set_cancel_stops_it(client, paper):  # noqa: F811
    pkg = Workspace().package(package(paper).id)
    stop = Event()
    stop.set()
    with pytest.raises(ApiError) as e:
        pkg.extract(cancel=stop)
    assert e.value.code == "llm_call_cancelled" and calls(paper) == [] and not pkg.cancel_extraction()
    assert pkg.extract().result == pkg.extraction()


def test_rc_commands(monkeypatch):
    monkeypatch.setattr(cli, "call", lambda method, path, body=None, **_: [method, path, body])
    rc = lambda *args: json.loads(CliRunner().invoke(cli.app, args).stdout)  # noqa: E731
    method, path, body = rc("extraction", "run", "p", "--no-find-main-claims", "--profile", "x")
    assert (method, path) == ("POST", "/packages/p/extraction") and extraction_stage.Options(**body) == extraction_stage.Options(find_main_claims=False, llm_profile="x")
    assert rc("extraction", "show", "p")[:2] == ["GET", "/packages/p/extraction"]
    assert rc("extraction", "cancel", "p")[:2] == ["POST", "/packages/p/extraction:cancel"]
    assert rc("package", "create", "p", "--no-track")[2]["track"] is None
    assert "track" not in rc("package", "create", "p")[2]
    assert CliRunner().invoke(cli.app, ["package", "create", "p", "--no-track", "--track", "recreation"]).exit_code == 2


@pytest.mark.parametrize("code", ["verbatim_overlap", "paper_scan_failed"])
def test_workflow_preflight_stops_linking(client, tmp_path, monkeypatch, code):  # noqa: F811
    url = new_package(client, tmp_path)
    seen = []

    def blocked(*args, workflow_preflight, **kwargs):
        seen.append(workflow_preflight)
        raise conflict(code, "Cannot use this text.")

    monkeypatch.setattr(same_results, "find", blocked)
    post(client, url, action="start", mode="review_targets")
    assert settle(client, url)["problem"]["code"] == code
    assert seen == [True]
    assert client.post(url + "/extraction").json()["code"] == code
    assert seen == [True, False]


def test_run_and_cancel_preserve_pure_ai(client, paper):  # noqa: F811
    package_provenance.begin_auto(package(paper), full=True, resumes=False)
    for endpoint in ("/extraction", "/extraction:cancel"):
        response = client.post(paper + endpoint)
        assert response.status_code == 200, response.text
        assert client.get(paper + "/provenance").json()["mode"] == "pure_ai"


def test_busy_slot_and_shutdown_prevent_calls(client, paper):  # noqa: F811
    pkg = package(paper)
    slot = locks.hold(locks.automation_slot(pkg.root))
    assert slot is not None
    try:
        assert client.post(paper + "/extraction").json()["code"] == "automation_running"
        assert not extraction_stage.cancel(pkg)
    finally:
        slot.release()
    extraction_stage.stop_all()
    try:
        assert client.post(paper + "/extraction").json()["code"] == "automation_stopping"
        assert not calls(paper)
    finally:
        extraction_stage.start_accepting()
    assert extraction_stage.run(pkg, extraction_stage.Options()).result == extraction_stage.load(pkg)


def test_registry_create_adopt_preserves_original_code_track(client, tmp_path):  # noqa: F811
    folder = tmp_path / "adopt-orig"
    reg = Registry()
    created = reg.create(folder, None, track="original_code")
    assert created.load().reprocrowd.track == "original_code"
    reg.remove(created.id)
    adopted = reg.create(folder, None, adopt=True)
    assert adopted.load().reprocrowd.track == "original_code"


def test_source_rejects_explicit_empty_extraction_name(client, paper):  # noqa: F811
    with pytest.raises(extraction_stage.Stopped) as exc:
        extraction_stage.source(package(paper), "")
    assert exc.value.code == "source_missing"
