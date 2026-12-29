"""One set of AI settings per reproduction: they follow the defaults until something runs, and a later change puts results out of date."""
import json
from pathlib import Path

import pytest

from reprocrowd import ai_settings, automation, config, papers
from reprocrowd.config import settings
from reprocrowd.errors import ApiError
from reprocrowd.package import Registry
from test_api import problem
from test_automation import new_package, post, settle
from test_extraction_stage_tracks import study  # noqa: F401
from test_papers import FIXTURES, client, rc, sandboxed, unmasked  # noqa: F401


@pytest.fixture
def other(client, monkeypatch):  # noqa: F811
    """A second provider: the same fakes under another name and with another model."""
    cfg = settings()
    for profiles, name in ((cfg.llm_profiles, cfg.llm_default_profile), (cfg.agent_profiles, cfg.agent_default_profile)):
        monkeypatch.setitem(profiles, "other", profiles[name].model_copy(update={"model": "other-1"}))

    def default(name="other"):
        monkeypatch.setattr(cfg, "llm_default_profile", name)
        monkeypatch.setattr(cfg, "agent_default_profile", name)
    return default


def shown(client, url):  # noqa: F811
    r = client.get(url + "/ai-settings")
    assert r.status_code == 200, r.text
    return r.json()


def profiles(client, url):  # noqa: F811
    return {task: t["choice"]["profile"] for task, t in shown(client, url)["tasks"].items()}


def test_defaults_are_followed_until_the_first_run(client, tmp_path, other):  # noqa: F811
    url = new_package(client, tmp_path)
    first = profiles(client, url)
    other()
    s = shown(client, url)
    assert not s["started"] and set(profiles(client, url).values()) == {"other"} and {t["source"] for t in s["tasks"].values()} == {"default"}
    assert client.patch(url + "/ai-settings", json={"tasks": {"coding": {"profile": first["coding"]}}}).json()["tasks"]["coding"]["source"] == "chosen"
    # a refused start and a preview run nothing
    problem(client.post(url + "/targets/runs", json={"extraction": "ex-none"}), 404, "not_found")
    assert client.post(url + "/targets/runs:preview", json={"extraction": "ex-scenario-jats"}).json()["profile"] == "other"
    assert not shown(client, url)["started"]
    assert client.post(url + "/targets/runs", json={"extraction": "ex-scenario-jats"}).status_code == 201
    other(first["extraction"])  # the default changes back, and this package stays
    s = shown(client, url)
    assert s["started"] and s["outdated"] == [] and {t["source"] for t in s["tasks"].values()} == {"fixed"}
    assert profiles(client, url) == {**dict.fromkeys(first, "other"), "coding": first["coding"]}
    assert s["tasks"]["extraction"]["used_by"] == ["recreation"]
    assert client.get(url + "/targets/runs").json()[0]["call"]["model"] == "other-1"


def test_a_run_that_calls_no_model_fixes_them_too(client, tmp_path, other):  # noqa: F811
    url = new_package(client, tmp_path)
    before = profiles(client, url)
    problem(client.post(url + "/jobs", json={"type": "codegen"}), 409, "script_missing")
    assert not shown(client, url)["started"]
    assert client.post(url + "/jobs", json={"type": "install_deps", "python": ["pip"]}).status_code == 202
    other()
    assert shown(client, url)["started"] and profiles(client, url) == before


def test_the_default_can_change_during_a_pass(client, tmp_path, other, sandboxed, unmasked, rc):  # noqa: F811
    url = new_package(client, tmp_path)
    before = profiles(client, url)
    post(client, url, action="start", allow_execution=True)
    other()
    s = settle(client, url)
    assert s["status"] == "completed", s
    assert (s["options"]["llm_profile"], s["options"]["agent_profile"]) == (before["extraction"], before["coding"])
    assert {j["profile"] for j in client.get(url + "/jobs").json()} <= {before["coding"], None}
    assert shown(client, url)["outdated"] == []

    # Changing them afterwards has to be meant, and is undone by changing them back.
    pid, report = url.rsplit("/", 1)[1], client.get(url + "/report").content
    refused = rc("ai", "set", pid, "coding", "--profile", "other")
    assert refused.exit_code == 1 and "ai_settings_in_use" in refused.output
    assert profiles(client, url) == before
    changed = json.loads(rc("ai", "set", pid, "coding", "--profile", "other", "--breaking").stdout)
    assert changed["outdated"] == ["recreation"] and changed["tasks"]["coding"]["used_by"] == []
    problem(client.put(url + "/archive"), 409, "ai_settings_changed")
    assert client.get(url + "/report").content == report  # nothing is deleted
    assert json.loads(rc("ai", "set", pid, "coding", "--profile", before["coding"]).stdout)["outdated"] == []
    assert client.put(url + "/archive").status_code == 201
    # a run with another profile makes its own result again, so that needs no yes
    assert client.post(url + "/jobs:preview", json={"type": "codegen", "profile": "other", "allow_exec": False}).json()["profile"] == "other"
    assert profiles(client, url) == before


@pytest.mark.parametrize("changed", [("extraction", "coding"), ("extraction",)])
def test_starting_again_makes_what_is_out_of_date_again(client, tmp_path, other, sandboxed, unmasked, changed):  # noqa: F811
    url = new_package(client, tmp_path)
    post(client, url, action="start", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    items = {kind: len(client.get(f"{url}/{kind}").json()) for kind in ("targets", "actions")}
    codegen = [j["id"] for j in client.get(url + "/jobs").json() if j["type"] == "codegen"]
    # Nothing changed, so it makes nothing again.
    post(client, url, action="start", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    assert [j["id"] for j in client.get(url + "/jobs").json() if j["type"] == "codegen"] == codegen and len(client.get(url + "/targets/runs").json()) == 1

    first = profiles(client, url)
    assert client.patch(url + "/ai-settings", params={"breaking": True}, json={"tasks": {t: {"profile": "other"} for t in changed}}).json()["outdated"] == ["recreation"]
    post(client, url, action="start", allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed", s
    assert shown(client, url)["outdated"] == []
    for kind, n in items.items():
        old, new = client.get(f"{url}/{kind}/runs").json()
        assert (old["disabled"], old["disabled_reason"], new["disabled"]) == (True, ai_settings.REPLACED, False)  # kept, but left out
        assert new["call"]["profile"] == "other" and len(client.get(f"{url}/{kind}").json()) == n
    added = [j for j in client.get(url + "/jobs").json() if j["type"] == "codegen" and j["id"] not in codegen]
    assert added and {j["profile"] for j in added} == {{**first, **dict.fromkeys(changed, "other")}["coding"]}  # the script was for other steps


def test_a_check_and_its_extraction_are_made_again_one_after_the_other(client, study, other, sandboxed, unmasked, monkeypatch):  # noqa: F811
    ws, root, source = study
    ws.add_paper_input(root, FIXTURES / "data.csv")

    def again(**options):
        return ws.run_paper(root, checks=["recreation"], allow_execution=True, **options)["recreation"]
    assert again()["status"] == "completed"
    check = ws.package(ws.paper(root).packages["recreation"].id)
    source.set_ai_settings("extraction", "other", breaking=True)
    assert source.ai_settings().outdated == ["extraction", "recreation"]
    # New steps alone don't make the results current: they are of the script for the earlier ones.
    with monkeypatch.context() as patch:
        def refused(*_, **__):
            raise ApiError(409, "paper_scan_failed", "stopped before the script")
        patch.setattr(automation.scripts, "write", refused)
        assert again()["status"] != "completed"
    assert len(json.loads((Path(check.path) / "actions.json").read_text())["llm_runs"]) == 2 and ws.paper(root).checks["recreation"].status != "completed" and "recreation" in source.ai_settings().outdated
    # The check comes first, with the extraction as it is, and then once more with the new one.
    state = again()
    assert state["status"] == "completed" and any("other AI settings" in w for w in state["warnings"]), state
    assert source.ai_settings().outdated == ["extraction"]
    source.extract(breaking=True)
    assert ws.paper(root).checks["recreation"].status == "stale"
    state = again()
    assert state["status"] == "completed", state
    assert ws.paper(root).checks["recreation"].status == "completed" and source.ai_settings().outdated == []


def test_all_checks_of_a_paper_share_them(client, study, other, sandboxed, unmasked):  # noqa: F811
    ws, root, source = study
    ws.run_paper(root, checks=["extraction"])
    other()
    state = json.loads((root / ai_settings.FILE).read_text())
    assert state["started_at"] and set(state["tasks"]) == set(ai_settings.TASKS)
    tracks = [ws.package(ws.paper(root).packages[t].id) for t in papers.TRACKS]
    assert all(p.ai_settings() == source.ai_settings() and p.ai_settings().tasks["coding"].choice.profile != "other" for p in tracks)
    with pytest.raises(ApiError) as e:
        tracks[0].set_ai_settings("extraction", "other")
    assert e.value.code == "ai_settings_in_use" and e.value.details["used_by"] == ["extraction"]
    # Nobody interpreted anything, so that one is free to change.
    assert tracks[0].set_ai_settings("interpretation", "other").outdated == []
    assert tracks[0].set_ai_settings("extraction", "other", breaking=True).outdated == ["extraction"]
    status = ws.paper(root).extraction
    assert status.status == "stale" and "extraction changed" in status.detail
    n = status.target_count
    ws.run_paper(root, checks=["extraction"])
    status = ws.paper(root).extraction
    assert status.status == "completed" and status.target_count == n and source.ai_settings().outdated == []


def test_results_from_before_the_settings_were_kept_stay_current(client, tmp_path, other):  # noqa: F811
    url = new_package(client, tmp_path)
    assert client.post(url + "/targets/runs", json={"extraction": "ex-scenario-jats", "profile": "other"}).status_code == 201
    pkg = Registry().get(url.rsplit("/", 1)[1])
    stored = pkg.path(ai_settings.OWN_FILE)
    stored.unlink()
    s = shown(client, url)
    assert s["started"] and s["tasks"]["extraction"]["choice"]["profile"] == "other" and s["outdated"] == [] and not stored.exists()
    ai_settings.fix(pkg)
    assert shown(client, url)["outdated"] == [] and profiles(client, url)["coding"] != "other"
    # two checks that were made with different ones: neither is out of date until the settings change
    home = ai_settings._home(pkg)
    state = ai_settings._load(home)
    was = state.tasks["extraction"]
    state.tasks["extraction"] = was.model_copy(update={"model": "third"})
    ai_settings._save(home, state)
    assert shown(client, url)["outdated"] == ["recreation"]
    state.earlier = [ai_settings.EarlierResult(package=pkg.root.name, task="extraction", choice=was)]
    ai_settings._save(home, state)
    assert shown(client, url)["outdated"] == []
    assert client.patch(url + "/ai-settings?breaking=true", json={"tasks": {"extraction": {"model": "fourth"}}}).json()["outdated"] == ["recreation"]


def test_a_profile_edited_later_is_not_used_silently(client, tmp_path, other, monkeypatch):  # noqa: F811
    url = new_package(client, tmp_path)
    client.patch(url + "/ai-settings", json={"tasks": {"extraction": {"profile": "other"}}})
    monkeypatch.setitem(settings().llm_profiles, "other", settings().llm_profiles["other"].model_copy(update={"effort": "high"}))
    problem(client.post(url + "/targets/runs", json={"extraction": "ex-scenario-jats"}), 409, "ai_profile_changed")
    assert "effort" in shown(client, url)["tasks"]["extraction"]["problem"]
    assert client.patch(url + "/ai-settings", json={"tasks": {"extraction": {"profile": "other"}}}).json()["tasks"]["extraction"]["choice"]["effort"] == "high"
    problem(client.patch(url + "/ai-settings", json={"tasks": {"extraction": {"profile": "none"}}}), 400, "unknown_profile")


def test_profiles_are_read_again_without_a_restart(client, monkeypatch):  # noqa: F811
    path = config.config_path()
    text = path.read_text()
    cfg = settings()
    old = {k: getattr(cfg, k) for k in ("llm_profiles", "agent_profiles", "llm_default_profile", "agent_default_profile", "token")}
    try:
        new = text.replace("[llm]\n", "[llm]\n", 1) + '\n[llm.profiles.added]\nargv = ["x", "{model}", "{effort}"]\nmodel = "m"\neffort = "low"\n'
        path.write_text(new)
        assert client.post("/v1/profiles:reload").status_code == 204
        assert "added" in {p["name"] for p in client.get("/v1/llm-profiles").json()} and settings() is cfg and cfg.token == old["token"]
        path.write_text(text)
        problem(client.post("/v1/profiles:reload"), 409, "profiles_removed")
        path.write_text("not toml")
        problem(client.post("/v1/profiles:reload"), 409, "config_invalid")
        assert "added" in settings().llm_profiles
    finally:
        path.write_text(text)
        for k, v in old.items():
            setattr(cfg, k, v)


def test_refused_run_keeps_change_just_after_fix(client, tmp_path, monkeypatch):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor

    pkg = Registry().get(new_package(client, tmp_path).rsplit("/", 1)[1])
    ai_settings.change(pkg, {"coding": (None, "A")})
    fix = ai_settings.fix

    def change_after_fix(*args, **kwargs):
        result = fix(*args, **kwargs)
        with ThreadPoolExecutor(1) as pool:
            pool.submit(ai_settings.change, pkg, {"coding": (None, "C")}).result(timeout=5)
        return result

    monkeypatch.setattr(ai_settings, "fix", change_after_fix)
    with pytest.raises(RuntimeError, match="refused"):
        with ai_settings.use(pkg, "coding", model="B") as (_, model):
            assert model == "B"
            raise RuntimeError("refused")
    assert ai_settings.view(pkg).tasks["coding"].choice.model == "C"
