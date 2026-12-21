"""Concurrent targets+actions, actions without table grids, cross-track target reuse, and parallel multi-check runner."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from reprocrowd import Workspace, cli, curation, llm, papers, recipes
from reprocrowd.extractions import Scope
from reprocrowd.package import Registry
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
            tasks_seen.append(task)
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
    assert max_active == 2 and sorted(tasks_seen) == ["actions", "targets"]
    # Single valid analysis action (A02) deterministically received all three targets without an extra LLM call.
    actions = client.get(url + "/actions").json()
    a02 = next(a["item"] for a in actions if a["item"]["id"] == "A02")
    assert a02["produces"] == ["T001", "T002", "T003"]


def test_multi_analysis_action_linking_uses_llm_with_deterministic_fallback(ws, tmp_path, monkeypatch):
    pkg = ready(ws, tmp_path / "pkg")
    extraction, = pkg.extractions()
    pkg.extract_targets(extraction.name)
    targets = pkg.targets()

    # Fake an actions extraction with TWO valid analysis actions and empty produces.
    from reprocrowd.schemas.common import LlmCall, now
    from reprocrowd.schemas.curation import ActionLlmItem

    a1 = ActionLlmItem(key="A1", kind="analysis", summary="Compute Mean A from data", refs=["sec3.p1.s1"], produces=[])
    a2 = ActionLlmItem(key="A2", kind="analysis", summary="Compute group means table and A minus B", refs=["sec3.p1.s2"], produces=[])
    dummy_call = LlmCall(id="actions-1", task="actions", profile="fake", argv=["fake"], model="m", effort="low",
                         recipe=recipes.default("actions").use(), prompt="p", output="{}", started_at=now(), duration_ms=1, exit_code=0)
    raw_res = extract.Extracted(
        recipes.default("actions"), dummy_call, {"actions": [a1.model_dump(), a2.model_dump()]},
        [extract.Candidate(a1.model_dump(), a1), extract.Candidate(a2.model_dump(), a2)],
    )

    # Case 1: tiny link LLM returns clean links JSON (prompt must NOT contain full document text)
    prompts_seen: list[str] = []

    def fake_link_run(p, task, prompt_text, **kwargs):
        prompts_seen.append(prompt_text)
        return dummy_call.model_copy(update={"output": json.dumps({"links": {"A1": ["T001"], "A2": ["T002", "T003"]}})})

    monkeypatch.setattr(llm, "run", fake_link_run)
    linked = curation.link_actions_to_targets(pkg._pkg, extraction.name, raw_res, targets)
    assert len(prompts_seen) == 1 and "Offline contract fixture" not in prompts_seen[0]
    assert [c.item.produces for c in linked.candidates] == [["T001"], ["T002", "T003"]]

    # Case 2: LLM returns unexpected output -> deterministic ref/token fallback still assigns every target!
    monkeypatch.setattr(llm, "run", lambda p, task, prompt_text, **kw: dummy_call.model_copy(update={"output": '{"unexpected": true}'}))
    fallback = curation.link_actions_to_targets(pkg._pkg, extraction.name, raw_res, targets)
    assert fallback.candidates[0].item.produces == ["T001"]
    assert set(fallback.candidates[1].item.produces) == {"T002", "T003"}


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
        tasks_called.append(f"{pkg.id}:{task}")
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


def test_cli_paper_run_parallelizes_tracks_and_preserves_key_order(monkeypatch):
    active = 0
    max_active = 0
    lock = threading.Lock()

    monkeypatch.setattr(cli, "_paper", lambda p: {
        "path": "/paper",
        "selected": ["computational", "recreation"],
        "packages": {"original_code": {"id": "p-a", "current": False}, "recreation": {"id": "p-b", "current": False}},
    })

    def fake_track(pid, current, body):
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
