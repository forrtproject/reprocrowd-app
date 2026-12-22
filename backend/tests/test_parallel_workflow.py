"""Concurrent targets+actions, actions without table grids, cross-track target reuse, and parallel multi-check runner."""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

import pytest
import typer

from reprocrowd import ApiError, Workspace, automation, cli, curation, jobs, llm, papers, recipes
from reprocrowd.extractions import Scope
from reprocrowd.package import Package, Registry
from reprocrowd.recipes import extract
from test_automation import FIXTURES, client, new_package, post, settle  # noqa: F401
from test_library import _no_user_file, ready, settings, ws  # noqa: F401
from test_papers import configure_track_a, make_paper, rc, sandboxed, unmasked  # noqa: F401


def test_actions_prompt_omits_table_cell_grids_but_keeps_captions(ws, tmp_path):
    pkg = ready(ws, tmp_path / "pkg")
    extraction, = pkg.extractions()
    prompt = curation.Curation(pkg._pkg, "actions").render_prompt(extraction.name, Scope(), instructions="", prompt=None)
    # Table label & caption remain present and citable; numeric cell rows do not bloat the prompt
    assert "[tab1]" in prompt and "Group means." in prompt
    assert "A\t512.40" not in prompt and "B\t498.10" not in prompt

    # Targets prompt still shows the table rows
    t_prompt = curation.Curation(pkg._pkg, "targets").render_prompt(extraction.name, Scope(), instructions="", prompt=None)
    assert "A\t512.40" in t_prompt


def test_recreation_full_runs_targets_and_actions_concurrently_and_links_produces(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    real_run = llm.run
    active = 0
    max_active = 0
    tasks_seen: list[str] = []
    lock = threading.Lock()

    def tracked_run(pkg, task, prompt, **kwargs):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            tasks_seen.append(kwargs["recipe"].name.split("/")[0])
        time.sleep(0.1)
        try:
            return real_run(pkg, task, prompt, **kwargs)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(llm, "run", tracked_run)
    post(client, url, action="start", mode="full")
    state = settle(client, url)
    assert state["problem"]["code"] == "execution_consent_required", state
    assert max_active == 2 and sorted(tasks_seen[:2]) == ["actions", "targets"] and tasks_seen[2] == "same-results" and sorted(tasks_seen[3:]) == ["main-claims", "step-settings"]
    # Single valid analysis action (A02) deterministically received all three targets without an extra LLM call.
    actions = client.get(url + "/actions").json()
    a02 = next(a["item"] for a in actions if a["item"]["id"] == "A02")
    assert a02["produces"] == ["T001", "T002", "T003"]


def test_concurrent_targets_and_actions_cancels_promptly_when_actions_fails_first(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    cancel_seen = threading.Event()

    def fake_run(pkg, task, prompt, *, cancel=None, **kwargs):
        if task == "actions":
            time.sleep(0.03)
            raise ApiError(502, "llm_call_failed", "actions boom")
        # Targets blocks until cancelled by the failing actions lane!
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                cancel_seen.set()
                raise ApiError(409, "llm_call_cancelled", "cancelled by sibling")
            time.sleep(0.01)
        raise AssertionError("targets was never cancelled when actions failed first")

    monkeypatch.setattr(llm, "run", fake_run)
    t0 = time.monotonic()
    post(client, url, action="start", mode="full")
    state = settle(client, url)
    elapsed = time.monotonic() - t0
    assert cancel_seen.is_set()
    assert elapsed < 3.0
    assert state["status"] == "failed"
    assert state["problem"]["code"] == "llm_call_failed"
    assert "actions boom" in state["problem"]["detail"]


def test_multi_analysis_action_linking_uses_llm_with_deterministic_fallback(ws, tmp_path, monkeypatch, caplog):
    pkg = ready(ws, tmp_path / "pkg")
    extraction, = pkg.extractions()
    pkg.extract_targets(extraction.name)
    targets = pkg.targets()

    # Fake an actions extraction with TWO valid analysis actions, including a guessed invalid target ID "T999".
    from reprocrowd.schemas.common import LlmCall, now
    from reprocrowd.schemas.curation import ActionLlmItem

    a1 = ActionLlmItem(key="A1", kind="analysis", summary="Compute Mean A from data", refs=["sec3.p1.s1"], produces=["T999"])
    a2 = ActionLlmItem(key="A2", kind="analysis", summary="Compute group means table and A minus B", refs=["sec3.p1.s2"], produces=[])
    dummy_call = LlmCall(id="actions-1", task="actions", profile="fake", argv=["fake"], model="m", effort="low",
                         recipe=recipes.default("actions").use(), prompt="p", output="{}", started_at=now(), duration_ms=1, exit_code=0)
    raw_res = extract.Extracted(
        recipes.default("actions"), dummy_call, {"actions": [a1.model_dump(), a2.model_dump()]},
        [extract.Candidate(a1.model_dump(), a1), extract.Candidate(a2.model_dump(), a2)],
    )

    # Case 1: tiny link LLM returns clean links JSON; guessed invalid "T999" is filtered out!
    prompts_seen: list[str] = []

    def fake_link_run(p, task, prompt_text, **kwargs):
        prompts_seen.append(prompt_text)
        return dummy_call.model_copy(update={"output": json.dumps({"links": {"A1": ["T001"], "A2": ["T002", "T003"]}})})

    monkeypatch.setattr(llm, "run", fake_link_run)
    linked = curation.link_actions_to_targets(pkg._pkg, extraction.name, raw_res, targets)
    assert len(prompts_seen) == 1 and "Offline contract fixture" not in prompts_seen[0]
    assert [c.item.produces for c in linked.candidates] == [["T001"], ["T002", "T003"]]

    # Case 2: LLM fails with ApiError -> logged as warning, deterministic fallback assigns every target, "T999" stripped!
    def fail_link_run(p, task, prompt_text, **kw):
        raise ApiError(502, "llm_call_failed", "linker exploded")

    monkeypatch.setattr(llm, "run", fail_link_run)
    with caplog.at_level(logging.WARNING, logger="reprocrowd.curation"):
        fallback = curation.link_actions_to_targets(pkg._pkg, extraction.name, raw_res, targets)
    assert any("linker exploded" in rec.message for rec in caplog.records)
    assert fallback.candidates[0].item.produces == ["T001"]
    assert set(fallback.candidates[1].item.produces) == {"T002", "T003"}
    # Saving the linked actions succeeds with zero rejected actions!
    saved_run = curation.Curation(pkg._pkg, "actions")._save_run(fallback, extraction.name, Scope(), pkg._pkg.load().get(extraction.name).hash, None)
    assert saved_run.rejected == [] and len(saved_run.entries) == 2


def test_failed_optional_searches_only_warn(client, tmp_path, monkeypatch):
    """The searches for repeated numbers, open settings and main claims all fail: the pass completes without their parts."""
    url = new_package(client, tmp_path)
    real_run, failed = llm.run, []

    def fake_run(pkg, task, prompt, **kwargs):
        name = kwargs["recipe"].name.split("/")[0]
        if name in ("same-results", "step-settings", "main-claims"):
            failed.append(name)
            raise ApiError(502, "llm_call_failed", f"{name} boom")
        return real_run(pkg, task, prompt, **kwargs)

    monkeypatch.setattr(llm, "run", fake_run)
    post(client, url, action="start", mode="full", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed" and sorted(failed) == ["main-claims", "same-results", "step-settings"], state
    assert sorted(w for w in state["warnings"] if "boom" in w) == [
        "The numbers that report the same result were not linked: same-results boom",
        "The search for the paper's main claims failed: main-claims boom",
        "The search for what the paper leaves open in each step failed: step-settings boom"]
    root = tmp_path / "pkg"
    prompt = (root / "AGENT_PROMPT.md").read_text(encoding="utf-8")
    assert "- T001 = T003" not in prompt and "Compute each of these once" not in prompt
    assert "One- or two-sided?" not in (root / "jobs" / state["jobs"]["codegen"] / "stdin.txt").read_text(encoding="utf-8")
    assert client.get(url + "/main-claims").json()["claims"] == []
    assert '<section id="main-claims"' not in (root / "report.html").read_text(encoding="utf-8")


def test_linked_targets_are_produced_by_one_step(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    real_run = llm.run

    def fake_run(pkg, task, prompt, **kwargs):
        if not kwargs["recipe"].name.startswith("same-results/"):
            return real_run(pkg, task, prompt, **kwargs)
        call = real_run(pkg, task, prompt, **kwargs)
        return call.model_copy(update={"output": json.dumps({"groups": [{"quantity": "mean of A", "members": [1, 3], "certainty": "same"}]})})

    monkeypatch.setattr(llm, "run", fake_run)
    post(client, url, action="start", mode="full")
    state = settle(client, url)
    assert state["problem"]["code"] == "execution_consent_required", state
    prompt = (tmp_path / "pkg" / "AGENT_PROMPT.md").read_text(encoding="utf-8")
    assert "- T001 = T003 row 1 column 1\n" in prompt and "Compute each of these once" in prompt


def test_the_agent_is_told_what_is_open(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    real_run, calls = llm.run, []

    def fake_run(pkg, task, prompt, **kwargs):
        if kwargs["recipe"].name.startswith("step-settings/"):
            calls.append(task)
        return real_run(pkg, task, prompt, **kwargs)

    monkeypatch.setattr(llm, "run", fake_run)
    post(client, url, action="start", mode="full", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed" and len(calls) == 1, state
    root = tmp_path / "pkg"
    sent = (root / "jobs" / state["jobs"]["codegen"] / "stdin.txt").read_text(encoding="utf-8")
    assert "): One- or two-sided? Options: two-sided; one-sided" in sent
    first = json.loads((root / "attempts.json").read_text(encoding="utf-8"))["attempts"][0]
    assert not first["agent_jobs"][0]["blinding"]["leaks"]
    assert "One- or two-sided" not in (root / "AGENT_PROMPT.md").read_text(encoding="utf-8")


def test_main_claims_are_found(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    real_run, calls = llm.run, []

    def fake_run(pkg, task, prompt, **kwargs):
        if kwargs["recipe"].name.startswith("main-claims/"):
            calls.append(task)
        return real_run(pkg, task, prompt, **kwargs)

    monkeypatch.setattr(llm, "run", fake_run)
    post(client, url, action="start", mode="full", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed" and len(calls) == 1, state
    claims = client.get(url + "/main-claims").json()["claims"]
    assert [[e["key"] for e in c["direct"]] for c in claims] == [["T001"]]
    root = tmp_path / "pkg"
    assert '<section id="main-claims"' in (root / "report.html").read_text(encoding="utf-8")
    sent = (root / "jobs" / state["jobs"]["codegen"] / "stdin.txt").read_text(encoding="utf-8")
    assert "main claim" not in sent.lower() and all(q["text"] not in sent for c in claims for q in c["quotes"])


def test_main_claims_are_searched_beside_the_next_steps_and_saved_after_the_first_attempt(client, tmp_path, monkeypatch):
    """A blinded agent's file mask covers only the files that exist when it starts, so the claims, which quote results, must not be
    written while it works. The pass must not wait for them either."""
    url, root = new_package(client, tmp_path), tmp_path / "pkg"
    real_search, real_start, real_keep = automation.main_claims.search, automation.codegen.start, automation.main_claims.keep
    real_commit = automation.codegen.gitrepo.commit
    agent_started, searched, seen = threading.Event(), threading.Event(), {}

    def search(*args, **kwargs):
        assert agent_started.wait(30), "the coding agent waited for the main claims"
        try:
            return real_search(*args, **kwargs)
        finally:
            searched.set()

    def commit(pkg, message, **kwargs):
        if message.startswith("Code generated"):
            assert searched.wait(30)
        return real_commit(pkg, message, **kwargs)

    def start(pkg, *args, **kwargs):
        seen["claims before the agent"] = (root / "main_claims.json").exists()
        job = real_start(pkg, *args, **kwargs)
        agent_started.set()
        return job

    def keep(pkg, *args, **kwargs):
        seen["runs before the claims are kept"] = [j.status for j in jobs.list_jobs(pkg) if j.type == "run"]
        return real_keep(pkg, *args, **kwargs)

    monkeypatch.setattr(automation.main_claims, "search", search)
    monkeypatch.setattr(automation.codegen.gitrepo, "commit", commit)
    monkeypatch.setattr(automation.main_claims, "keep", keep)
    monkeypatch.setattr(automation.codegen, "start", start)
    post(client, url, action="start", mode="full", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed", state
    assert seen == {"claims before the agent": False, "runs before the claims are kept": ["succeeded"]}
    changed = next(j.result.changed_files for j in jobs.list_jobs(Package("pkg", root)) if j.type == "codegen")
    assert "analysis.py" in changed and not any(f.startswith("llm-calls/") for f in changed), "the search was taken for the agent's work"
    assert client.get(url + "/main-claims").json()["claims"] and '<section id="main-claims"' in (root / "report.html").read_text(encoding="utf-8")


def test_same_results_are_linked_while_the_actions_are_still_extracted(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    real_run, linked = llm.run, threading.Event()

    def fake_run(pkg, task, prompt, **kwargs):
        name = kwargs["recipe"].name.split("/")[0]
        if name == "actions" and not linked.is_set():
            assert linked.wait(30), "the links waited for the actions"
        call = real_run(pkg, task, prompt, **kwargs)
        if name == "same-results":
            linked.set()
        return call

    monkeypatch.setattr(llm, "run", fake_run)
    post(client, url, action="start", mode="full")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    assert client.get(url + "/same-results").json()["search"] and client.get(url + "/actions").json()


def test_a_cancelled_pass_stops_the_search_for_main_claims(client, tmp_path, monkeypatch):
    url, searching = new_package(client, tmp_path), threading.Event()

    def search(pkg, *, cancel, **kwargs):
        searching.set()
        assert cancel.wait(30)
        raise ApiError(409, "llm_call_cancelled", "The LLM call was cancelled.")

    monkeypatch.setattr(automation.main_claims, "search", search)
    post(client, url, action="start", mode="full")
    assert searching.wait(30) and client.post(url + "/automation:cancel").status_code == 200
    state = settle(client, url)
    assert state["status"] == "cancelled" and not any("main claims" in w for w in state["warnings"]), state


def test_a_shutdown_waits_for_the_search_that_a_pass_is_waiting_for(tmp_path, monkeypatch):
    p = automation._Pass(Package("test", tmp_path), automation.AutomationState.model_construct(warnings=[], stage="report"), False, "k", None)
    p.claims = claims = automation.Future()
    ended = threading.Event()
    monkeypatch.setattr(automation, "_passes", {"k": p})
    monkeypatch.setattr(automation, "_stopping", False)

    def search():
        p.cancelled.wait(30)
        time.sleep(0.3)
        ended.set()
        claims.set_exception(ApiError(409, "llm_call_cancelled", "The LLM call was cancelled."))

    def keep():
        with pytest.raises(ApiError):
            p.keep_main_claims()

    threads = [threading.Thread(target=f, daemon=True) for f in (search, keep)]
    for t in threads:
        t.start()
    time.sleep(0.1)
    automation.stop_all()
    assert ended.is_set()
    for t in threads:
        t.join(5)
    assert p.claims is None


def test_cross_track_target_reuse_copies_matching_extraction_and_skips_llm(client, tmp_path, monkeypatch):
    paper = make_paper(client, tmp_path, name="shared-study")
    a_id = paper["packages"]["original_code"]["id"]
    b_id = paper["packages"]["recreation"]["id"]
    # Add the exact same parsed paper under DIFFERENT extraction names on Track A vs Track B!
    assert client.post(f"/v1/packages/{a_id}/fulltexts", json={"path": str(FIXTURES / "scenario.jats.xml")}).status_code == 201
    assert client.post(f"/v1/packages/{a_id}/extractions", json={"method": "parse", "fulltext": "ft-scenario-jats", "name": "ex-track-a"}).status_code == 201
    assert client.post(f"/v1/packages/{b_id}/fulltexts", json={"path": str(FIXTURES / "scenario.jats.xml")}).status_code == 201
    assert client.post(f"/v1/packages/{b_id}/extractions", json={"method": "parse", "fulltext": "ft-scenario-jats", "name": "ex-track-b"}).status_code == 201
    assert client.post(f"/v1/packages/{b_id}/inputs", json={"path": str(FIXTURES / "data.csv")}).status_code == 201

    # Extract targets on Track A
    r = client.post(f"/v1/packages/{a_id}/targets/runs", json={"extraction": "ex-track-a"})
    assert r.status_code == 201 and len(r.json()["entries"]) == 3

    # Track LLM calls made during Track B automation: targets must NOT trigger an LLM call!
    real_run = llm.run
    tasks_called: list[str] = []

    def spy_run(pkg, task, prompt, **kwargs):
        tasks_called.append(f"{pkg.id}:{kwargs['recipe'].name.split('/')[0]}")
        return real_run(pkg, task, prompt, **kwargs)

    monkeypatch.setattr(llm, "run", spy_run)
    post(client, f"/v1/packages/{b_id}", action="start", mode="full", allow_execution=True)
    state = settle(client, f"/v1/packages/{b_id}")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 3, state
    assert f"{b_id}:targets" not in tasks_called
    assert f"{b_id}:actions" in tasks_called

    # Re-bound refs point to Track B's own extraction name and preserve copied_from provenance!
    b_runs = client.get(f"/v1/packages/{b_id}/targets/runs").json()
    assert len(b_runs) == 1
    assert b_runs[0]["request"]["extraction"] == "ex-track-b"
    assert b_runs[0]["request"]["copied_from"]["package"] == a_id
    assert all(ref["extraction"] == "ex-track-b" for e in b_runs[0]["entries"] for ref in e["base"]["refs"])
    assert client.get(f"/v1/packages/{b_id}/validation").json()["valid"]


NESTED, FLAT = "targets/inland-slate-thistle", recipes.DEFAULTS["targets"]


def both_tracks(client, tmp_path) -> tuple[str, str]:
    """The packages of a paper whose tracks have the same parsed text; the analysis files are in the Recreation package."""
    paper = make_paper(client, tmp_path, name="shared-study")
    ids = [paper["packages"][t]["id"] for t in ("original_code", "recreation")]
    for pid in ids:
        assert client.post(f"/v1/packages/{pid}/fulltexts", json={"path": str(FIXTURES / "scenario.jats.xml")}).status_code == 201
        assert client.post(f"/v1/packages/{pid}/extractions", json={"method": "parse", "fulltext": "ft-scenario-jats"}).status_code == 201
    assert client.post(f"/v1/packages/{ids[1]}/inputs", json={"path": str(FIXTURES / "data.csv")}).status_code == 201
    return ids[0], ids[1]


def target_runs(client, pid):
    """(recipe, whether it was copied from the other track) of each run that extracted targets."""
    return [(r["call"]["recipe"]["name"], "copied_from" in r["request"]) for r in client.get(f"/v1/packages/{pid}/targets/runs").json()]


@pytest.mark.parametrize("made_with, chosen, expected", [
    (FLAT, NESTED, (NESTED, False)),  # another recipe's targets don't stand in for the chosen one's
    (NESTED, FLAT, (FLAT, False)),  # naming the default is a choice too
    (NESTED, None, (NESTED, True)),  # no choice: whatever the other track has
])
def test_a_chosen_recipe_decides_whether_the_other_tracks_targets_are_reused(client, tmp_path, made_with, chosen, expected):
    a_id, b_id = both_tracks(client, tmp_path)
    assert client.post(f"/v1/packages/{a_id}/targets/runs", json={"extraction": "ex-scenario-jats", "recipe": made_with}).status_code == 201
    post(client, f"/v1/packages/{b_id}", action="start", mode="review_targets", targets_recipe=chosen)
    state = settle(client, f"/v1/packages/{b_id}")
    assert state["problem"]["code"] == "targets_review" and state["options"]["targets_recipe"] == chosen and state["warnings"] == []
    assert target_runs(client, b_id) == [expected]


def test_targets_a_person_added_alone_do_not_stand_in_for_a_chosen_recipe(client, tmp_path):
    a_id, b_id = both_tracks(client, tmp_path)
    assert client.post(f"/v1/packages/{a_id}/targets", json={"type": "number", "description": "Added", "expected": "42",
                       "refs": [{"extraction": "ex-scenario-jats", "id": "sec3.p1.s1"}]}).status_code == 201
    pkg_b = Registry().get(b_id)
    assert papers.copy_matching_targets(pkg_b, "ex-scenario-jats", recipe=NESTED) is False
    # With a run of that recipe next to it, it is copied along; so is another recipe's run that was left out, still left out.
    other = client.post(f"/v1/packages/{a_id}/targets/runs", json={"extraction": "ex-scenario-jats", "recipe": FLAT}).json()["id"]
    assert client.post(f"/v1/packages/{a_id}/targets/runs", json={"extraction": "ex-scenario-jats", "recipe": NESTED}).status_code == 201
    assert papers.copy_matching_targets(pkg_b, "ex-scenario-jats", recipe=NESTED) is False
    assert client.patch(f"/v1/packages/{a_id}/targets/runs/{other}", json={"disabled": True}).status_code == 200
    assert papers.copy_matching_targets(pkg_b, "ex-scenario-jats", recipe=NESTED) is True
    copied = curation.Curation(pkg_b, "targets").load()
    assert len(copied.manual) == 1 and [r.disabled for r in copied.llm_runs] == [True, False]


def test_a_full_pass_uses_the_chosen_recipe_and_says_when_it_kept_other_targets(client, tmp_path):
    _, pid = both_tracks(client, tmp_path)
    url = f"/v1/packages/{pid}"
    post(client, url, expect=400, action="start", targets_recipe="targets/no-such-recipe")
    assert client.get(url + "/automation").json() is None
    post(client, url, action="start", mode="full", targets_recipe=NESTED)  # targets and actions at the same time
    state = settle(client, url)
    assert state["problem"]["code"] == "execution_consent_required" and target_runs(client, pid) == [(NESTED, False)]
    assert client.get(url + "/actions/runs").json()[0]["call"]["recipe"]["name"] == recipes.DEFAULTS["actions"]
    post(client, url, action="resume")  # the choice is kept, and its own targets need no warning
    state = settle(client, url)
    assert state["problem"]["code"] == "execution_consent_required" and state["options"]["targets_recipe"] == NESTED
    assert not any("kept the existing targets" in w for w in state["warnings"])

    assert client.delete(url + "/automation").status_code == 204
    post(client, url, action="start", mode="review_targets", targets_recipe=FLAT)
    state = settle(client, url)
    assert f"kept the existing targets; recipe {FLAT} applies only to a package without targets" in state["warnings"]
    assert target_runs(client, pid) == [(NESTED, False)]


def test_cross_track_target_reuse_skips_mismatched_extraction_sha(client, tmp_path):
    paper = make_paper(client, tmp_path, name="diff-study")
    a_id = paper["packages"]["original_code"]["id"]
    b_id = paper["packages"]["recreation"]["id"]
    assert client.post(f"/v1/packages/{a_id}/fulltexts", json={"path": str(FIXTURES / "scenario.jats.xml")}).status_code == 201
    assert client.post(f"/v1/packages/{a_id}/extractions", json={"method": "parse", "fulltext": "ft-scenario-jats"}).status_code == 201
    assert client.post(f"/v1/packages/{a_id}/targets/runs", json={"extraction": "ex-scenario-jats"}).status_code == 201

    assert client.post(f"/v1/packages/{b_id}/fulltexts", json={"path": str(FIXTURES / "paper.tei.xml")}).status_code == 201
    assert client.post(f"/v1/packages/{b_id}/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"}).status_code == 201
    pkg_b = Registry().get(b_id)
    assert papers.copy_matching_targets(pkg_b, "ex-paper-tei") is False


def test_cross_track_target_reuse_returns_false_when_copy_would_be_incomplete(client, tmp_path):
    paper = make_paper(client, tmp_path, name="partial-study")
    a_id = paper["packages"]["original_code"]["id"]
    b_id = paper["packages"]["recreation"]["id"]
    assert client.post(f"/v1/packages/{a_id}/fulltexts", json={"path": str(FIXTURES / "scenario.jats.xml")}).status_code == 201
    assert client.post(f"/v1/packages/{a_id}/extractions", json={"method": "parse", "fulltext": "ft-scenario-jats", "name": "ex-main"}).status_code == 201
    assert client.post(f"/v1/packages/{a_id}/fulltexts", json={"path": str(FIXTURES / "paper.tei.xml")}).status_code == 201
    assert client.post(f"/v1/packages/{a_id}/extractions", json={"method": "parse", "fulltext": "ft-paper-tei", "name": "ex-other"}).status_code == 201
    assert client.post(f"/v1/packages/{b_id}/fulltexts", json={"path": str(FIXTURES / "scenario.jats.xml")}).status_code == 201
    assert client.post(f"/v1/packages/{b_id}/extractions", json={"method": "parse", "fulltext": "ft-scenario-jats", "name": "ex-b"}).status_code == 201

    # Track A has run1 (T001..T003 citing ex-main) PLUS a manual target T004 citing ex-main.
    assert client.post(f"/v1/packages/{a_id}/targets/runs", json={"extraction": "ex-main"}).status_code == 201
    assert client.post(f"/v1/packages/{a_id}/targets", json={
        "type": "number", "description": "Manual target", "expected": "42",
        "refs": [{"extraction": "ex-main", "id": "sec3.p1.s1"}],
    }).status_code == 201
    # Edit disabled T002 in run1 so its edit cites ex-other -> run1 is skipped, which would drop T001 & T003!
    assert client.patch(f"/v1/packages/{a_id}/targets/T002", json={
        "disabled": True, "refs": [{"extraction": "ex-other", "id": "sec3.p1.s1"}],
    }).status_code == 200

    pkg_b = Registry().get(b_id)
    assert papers.copy_matching_targets(pkg_b, "ex-b") is False
    assert curation.Curation(pkg_b, "targets").effective() == []


def test_parallel_paper_runner_overlaps_track_a_and_track_b(ws, tmp_path, monkeypatch):
    root = tmp_path / "study"
    ws.create_paper(root, "10.1234/parallel")
    ws.add_paper_fulltext(root, FIXTURES / "scenario.jats.xml")
    ws.add_paper_input(root, FIXTURES / "data.csv")
    code = tmp_path / "script.py"
    code.write_text("print(1)\n")
    ws.add_paper_input(root, code)

    active = 0
    max_active = 0
    lock = threading.Lock()
    real_describe = ws.package("study-original-code").__class__.describe
    real_automate = ws.package("study-recreation").__class__.automate

    def slow_describe(self, **kw):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.15)
        try:
            return real_describe(self, **kw)
        finally:
            with lock:
                active -= 1

    def slow_automate(self, *a, **kw):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.15)
        try:
            return real_automate(self, *a, **kw)
        finally:
            with lock:
                active -= 1

    from reprocrowd.library import PackageHandle

    monkeypatch.setattr(PackageHandle, "describe", slow_describe)
    monkeypatch.setattr(PackageHandle, "automate", slow_automate)
    outcome = ws.run_paper(root, checks=["descriptive", "recreation"])
    assert list(outcome) == ["descriptive", "recreation"]
    assert outcome["descriptive"]["status"] == "completed"
    assert outcome["recreation"]["status"] == "paused"
    assert max_active == 2


def test_library_run_paper_propagates_unexpected_exception_without_hanging(ws, tmp_path, monkeypatch):
    root = tmp_path / "boom-study"
    ws.create_paper(root, "10.1234/boom")
    ws.add_paper_fulltext(root, FIXTURES / "scenario.jats.xml")
    ws.add_paper_input(root, FIXTURES / "data.csv")
    code = tmp_path / "script.py"
    code.write_text("print(1)\n")
    ws.add_paper_input(root, code)

    from reprocrowd.library import PackageHandle

    def boom_describe(self, **kw):
        time.sleep(0.03)
        raise RuntimeError("unexpected track A crash")

    def slow_automate(self, *a, **kw):
        time.sleep(5.0)

    monkeypatch.setattr(PackageHandle, "describe", boom_describe)
    monkeypatch.setattr(PackageHandle, "automate", slow_automate)
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="unexpected track A crash"):
        ws.run_paper(root, checks=["descriptive", "recreation"])
    assert time.monotonic() - t0 < 2.0


def test_cli_paper_run_parallelizes_tracks_and_preserves_key_order(monkeypatch):
    active = 0
    max_active = 0
    lock = threading.Lock()

    monkeypatch.setattr(cli, "_paper", lambda p: {
        "path": "/paper",
        "selected": ["computational", "recreation"],
        "packages": {"original_code": {"id": "p-a", "current": False}, "recreation": {"id": "p-b", "current": False}},
    })

    def fake_track(pid, current, body, *, stop=None):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.12)
        with lock:
            active -= 1
        return {"package": pid, "status": "completed"}

    monkeypatch.setattr(cli, "_paper_track", fake_track)
    monkeypatch.setattr(cli, "_paper_descriptive", lambda pid, cur, prof, mod: {"package": pid, "status": "completed"})

    res = cli._paper_run("/paper", {"action": "start"}, ("original_code", "recreation"), True, None, None)
    assert max_active == 2
    assert list(res) == ["paper", "computational", "recreation", "descriptive"]
    assert all(res[k]["status"] == "completed" for k in ("computational", "recreation", "descriptive"))


def test_cli_paper_run_handles_keyboard_interrupt_promptly(monkeypatch, capsys):
    stop_events: list[threading.Event] = []

    monkeypatch.setattr(cli, "_paper", lambda p: {
        "path": "/paper",
        "selected": ["computational", "recreation"],
        "packages": {"original_code": {"id": "p-a", "current": False}, "recreation": {"id": "p-b", "current": False}},
    })

    def blocking_track(pid, current, body, *, stop=None):
        assert stop is not None
        stop_events.append(stop)
        stop.wait(10.0)
        raise KeyboardInterrupt

    def interrupting_wait(fs, timeout=None, return_when=None):
        time.sleep(0.05)
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_paper_track", blocking_track)
    monkeypatch.setattr(cli, "wait", interrupting_wait)

    t0 = time.monotonic()
    with pytest.raises(typer.Exit) as exc_info:
        cli._paper_run("/paper", {"action": "start"}, ("original_code", "recreation"), False, None, None)
    assert exc_info.value.exit_code == 130
    assert time.monotonic() - t0 < 2.0
    assert stop_events and all(ev.is_set() for ev in stop_events)
    err = capsys.readouterr().err
    assert "detached; workflows keep running in the service" in err and "p-a" in err and "p-b" in err
