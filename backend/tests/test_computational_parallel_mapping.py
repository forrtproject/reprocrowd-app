"""Computational parallel batched mapping, lean original_code.json prompt summary, and compact artifact/log index."""
from __future__ import annotations

import csv
import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from reprocrowd import ApiError, curation, llm, original_code, original_code_agent, sandbox
from reprocrowd.config import LlmProfile, settings
from reprocrowd.package import Registry, sha256_file
from reprocrowd.schemas.common import LlmCall, LlmCallRecord, now
from test_automation import client, job_types, new_package, post, sandboxed, settle  # noqa: F401
from test_original_code_e2e import cell, py, writes
from test_original_code_run import configure, run_job
from test_original_code_stage1 import add_inputs, mapping, pkg_a, spec, target  # noqa: F401


def test_compact_artifact_index_bounds_huge_logs_and_indexes_tables(client, tmp_path, sandboxed):
    # Script prints a large (~400 KB) stdout.log plus CSV, HTML table, and figure PNG.
    script = """
import pathlib
print("=== Analysis Start ===")
for i in range(4000):
    print(f"iteration {i}: filler noise line " + ("x" * 70))
print("Coefficients:")
print("Estimate  Std. Error  t value  Pr(>|t|)")
print("Treatment  2.456  0.312  7.87  1.2e-10")
pathlib.Path("results.csv").write_text("metric,estimate\\nalpha,12.345\\nbeta,67.890\\n")
pathlib.Path("report.html").write_text("<html><body><table><tr><th>Var</th><th>Val</th></tr><tr><td>X</td><td>9.9</td></tr></table></body></html>")
pathlib.Path("fig.png").write_bytes(b"\\x89PNG\\r\\n\\x1a\\n")
"""
    url = new_package(client, tmp_path, name="biglog", track="original_code", paper=False, data=False)
    pkg = Registry().get("biglog")
    add_inputs(client, pkg, tmp_path, {"run.py": script}, name="proj")
    assert client.post(url + "/targets", json=target("12.345", description="Alpha estimate", note="SECRET_TARGET_NOTE")).status_code == 201
    assert client.put(url + "/original-code", json=spec(author_root="inputs/proj", entrypoints=[py("inputs/proj/run.py")], mappings=[])).status_code == 201

    job = run_job(client, pkg, url, runs=1)
    from reprocrowd import jobs as jobs_mod
    job_obj = jobs_mod.load(pkg, job["id"])

    index = original_code_agent.build_artifact_index(pkg, job_obj)
    assert len(index) <= original_code_agent._INDEX_MAX_CHARS + 200
    assert "results.csv" in index and '"metric"' in index and '"estimate"' in index
    assert "report.html" in index and "table_index=0" in index and '"Var"' in index
    assert "fig.png" in index and "figure/image" in index
    assert "Coefficients:" in index and "showing" in index and "offset/limit" in index

    # In agent_prompt, the index is redacted so reported values never leak into the prompt!
    prompt = original_code_agent.agent_prompt(pkg, allow_install=False)
    assert "Compact artifact and stdout.log index" in prompt
    assert "12.345" not in prompt and "SECRET_TARGET_NOTE" not in prompt
    assert "results.csv" in prompt and "Coefficients:" in prompt


def test_build_artifact_index_verifies_digests_links_traversal_and_malformed_csv(client, tmp_path, sandboxed):
    script = """
import pathlib
print("Coefficients:\\nTreatment 1.5")
pathlib.Path("good.csv").write_text("k,v\\na,1\\n")
pathlib.Path("bad.csv").write_text("k,v\\na," + ("x" * 200000) + "\\n")
pathlib.Path("tampered.csv").write_text("k,v\\nt,2\\n")
pathlib.Path("linked.csv").write_text("k,v\\nl,3\\n")
pathlib.Path("hardlinked.csv").write_text("k,v\\nh,4\\n")
"""
    url = new_package(client, tmp_path, name="artsec", track="original_code", paper=False, data=False)
    pkg = Registry().get("artsec")
    add_inputs(client, pkg, tmp_path, {"run.py": script}, name="proj")
    assert client.post(url + "/targets", json=target("1.5", description="Coef")).status_code == 201
    assert client.put(url + "/original-code", json=spec(author_root="inputs/proj", entrypoints=[py("inputs/proj/run.py")], mappings=[])).status_code == 201

    job = run_job(client, pkg, url, runs=1)
    from reprocrowd import jobs as jobs_mod
    job_obj = jobs_mod.load(pkg, job["id"])
    art_dir = pkg.path(f"jobs/{job_obj.id}/artifacts/run1/E01")

    # Tamper with tampered.csv (digest mismatch)
    (art_dir / "tampered.csv").write_text("k,v\nINJECTED,999\n", encoding="utf-8")
    # Replace linked.csv with symlink to an outside secret file
    outside = tmp_path / "outside_secret.csv"
    outside.write_text("k,v\nOUTSIDE_SECRET,1\n", encoding="utf-8")
    (art_dir / "linked.csv").unlink()
    (art_dir / "linked.csv").symlink_to(outside)
    # Replace hardlinked.csv with a hardlink carrying identical bytes (same SHA-256, st_nlink == 2)
    same_bytes = tmp_path / "hardlink_source.csv"
    same_bytes.write_bytes((art_dir / "hardlinked.csv").read_bytes())
    (art_dir / "hardlinked.csv").unlink()
    os.link(same_bytes, art_dir / "hardlinked.csv")

    old_limit = csv.field_size_limit(100_000)
    try:
        index = original_code_agent.build_artifact_index(pkg, job_obj)
    finally:
        csv.field_size_limit(old_limit)
    assert "good.csv" in index
    assert "bad.csv: (unreadable or malformed CSV)" in index
    assert "tampered.csv" not in index and "INJECTED" not in index
    assert "linked.csv" not in index and "OUTSIDE_SECRET" not in index
    assert "hardlinked.csv" not in index
    assert "Coefficients:" in index

    # Tampering stdout.log in both artifact copy and logs copy skips the log without reading tampered bytes.
    (art_dir / "stdout.log").write_text("TAMPERED_LOG\n", encoding="utf-8")
    (pkg.path(f"jobs/{job_obj.id}/logs/run1_E01.log")).write_text("TAMPERED_LOG\n", encoding="utf-8")
    index2 = original_code_agent.build_artifact_index(pkg, job_obj)
    assert "TAMPERED_LOG" not in index2 and "Coefficients:" not in index2

    # Traversal paths in attempt.json/job record are refused.
    traversal = "../../../../results_schema.json"
    rs_digest = f"sha256:{sha256_file(pkg.path('results_schema.json'))}"
    attempt_path = pkg.path(f"jobs/{job_obj.id}/attempt.json")
    attempt_data = json.loads(attempt_path.read_bytes())
    attempt_data["runs"][0]["entrypoints"][0]["artifacts"][traversal] = rs_digest
    attempt_path.write_text(json.dumps(attempt_data), encoding="utf-8")
    job_obj.result.entrypoints[0].artifacts[traversal] = rs_digest
    index3 = original_code_agent.build_artifact_index(pkg, job_obj)
    assert "results_schema.json" not in index3


def test_agent_prompt_summarizes_large_original_code_json(client, tmp_path):
    url = new_package(client, tmp_path, name="many", track="original_code", paper=False, data=False)
    pkg = Registry().get("many")
    add_inputs(client, pkg, tmp_path, {"a.py": writes(res__csv="v\n1\n")}, name="proj")
    # 25 targets, 20 mapped -> original_code.json easily exceeds 4 KB.
    for i in range(1, 26):
        assert client.post(url + "/targets", json=target(f"{100 + i}.25", description=f"Quantity {i}")).status_code == 201
    mappings = [cell(f"T{i:03}", file="res.csv") for i in range(1, 21)]
    assert client.put(url + "/original-code", json=spec(author_root="inputs/proj", entrypoints=[py()], mappings=mappings)).status_code == 201
    assert len(pkg.path("original_code.json").read_text()) > original_code_agent._INLINE_SPEC_LIMIT

    prompt = original_code_agent.agent_prompt(pkg, allow_install=False)
    assert "summarized — full file with existing mappings is on disk at original_code.json" in prompt
    assert '"total_existing_mappings": 20' in prompt
    assert '"T021"' in prompt and '"T025"' in prompt
    # Existing mapping selectors are NOT dumped inline 20 times!
    assert prompt.count('"artifact_relpath": "res.csv"') == 0


def test_parallel_batched_mapping_runs_concurrently_caches_prefix_and_completes_without_coding_agent(
    client, tmp_path, sandboxed, monkeypatch
):
    # 18 numeric targets computed by a clean Python script into res.csv.
    csv_text = "name,val\n" + "\n".join(f"item_{i},{200 + i}.125" for i in range(1, 19)) + "\n"
    script = f"import pathlib\npathlib.Path('res.csv').write_text({csv_text!r})\n"
    url = new_package(client, tmp_path, name="batch18", track="original_code", paper=False, data=False)
    pkg = Registry().get("batch18")
    add_inputs(client, pkg, tmp_path, {"compute.py": script}, name="proj")
    for i in range(1, 19):
        assert client.post(url + "/targets", json=target(f"{200 + i}.125", description=f"Metric item_{i}", note=f"PRIVATE_{i}")).status_code == 201

    active = 0
    max_active = 0
    lock = threading.Lock()
    prompts_seen: list[str] = []
    cwds_seen: list[Path] = []
    read_files_flags: list[bool] = []
    boundaries_seen: list[object] = []
    no_tools_seen: list[bool] = []

    def fake_llm_run(p, task, prompt_text, *, profile_name, instructions, template=None, recipe=None,
                     read_files=False, schema=None, model=None, cwd=None, cancel=None,
                     boundary=None, no_tools=False):
        nonlocal active, max_active
        assert schema == "original-code-mapping-llm-output"
        assert read_files is False
        assert boundary is not None
        assert no_tools is True
        assert cwd is not None and list(cwd.iterdir()) == []  # isolated empty temp dir!
        with lock:
            active += 1
            max_active = max(max_active, active)
            prompts_seen.append(prompt_text)
            cwds_seen.append(cwd)
            read_files_flags.append(read_files)
            boundaries_seen.append(boundary)
            no_tools_seen.append(no_tools)
        time.sleep(0.1)
        with lock:
            active -= 1

        # Verify blinding: NO private notes AND NO reported target numbers in artifact/script previews!
        assert "PRIVATE_" not in prompt_text
        for secret in ("201.125", "202.125", "205.125", "218.125"):
            assert secret not in prompt_text
        assert "item_1" in prompt_text  # non-value row labels stay visible for selector mapping
        # Extract the target IDs assigned to this batch from the batch suffix.
        batch_section = prompt_text.split("## Targets to map in this batch", 1)[1]
        tids = re.findall(r"^- (T\d+) ", batch_section, re.M)
        mappings = []
        for tid in tids:
            idx = int(tid[1:])
            m = {
                "target_id": tid, "entrypoint": "E01", "artifact_relpath": "res.csv",
                "kind": "csv_cell", "selector": {"row": f"item_{idx}", "col": "val"},
            }
            if tid == "T001":
                # Attempt to forge confirmation — server admission must strip it!
                m["confirmed_by"] = "ForgedBot"
                m["author"] = "human"
            mappings.append(m)
        out = json.dumps({"mappings": mappings, "suggested_blockers": []})
        cid, folder = llm._new_call_folder(p.root, task)
        (folder / "prompt.txt").write_text(prompt_text, encoding="utf-8")
        (folder / "stdout.txt").write_text(out, encoding="utf-8")
        (folder / "stderr.txt").write_text("", encoding="utf-8")
        call = LlmCall(id=cid, task=task, profile=profile_name or "scenario", argv=["fake"], model=model or "fake-1",
                       effort="low", template=template, prompt=prompt_text, output=out, output_format="text",
                       output_schema=schema, started_at=now(), duration_ms=10, exit_code=0)
        (folder / "call.json").write_text(LlmCallRecord(**dict(call)).model_dump_json(), encoding="utf-8")
        return call

    monkeypatch.setattr(llm, "run", fake_llm_run)
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url, timeout=90)
    assert state["status"] == "completed", state
    assert state["outcome"]["matched"] == 18 and state["outcome"]["package_status"] == "reproduced_original"

    # Ran across 2 concurrent batches (9 + 9 = 18), with ZERO interactive original_code_assist jobs!
    assert len(prompts_seen) == 2
    assert max_active == 2
    assert read_files_flags == [False, False]
    assert no_tools_seen == [True, True]
    assert all(b is not None for b in boundaries_seen)
    # Exact byte-for-byte identical static prefix across all batches (prompt cache friendly!)
    prefixes = [p.split("## Targets to map in this batch", 1)[0] for p in prompts_seen]
    assert prefixes[0] == prefixes[1]
    assert "res.csv" in prefixes[0] and "compute.py" in prefixes[0]

    # Jobs: initial run + re-extraction run (reextracted_from initial run), NO original_code_assist!
    jobs = client.get(url + "/jobs").json()
    assert [j["type"] for j in jobs] == ["run", "run"]
    assert jobs[1]["request"]["reextracted_from"] == jobs[0]["id"]

    # Server admission enforced author="llm", outputs_seen=True, confirmed_by=None on EVERY mapping!
    saved = original_code.get_spec(pkg)
    assert len(saved.mappings) == 18
    assert all(m.author == "llm" and m.outputs_seen is True and m.confirmed_by is None for m in saved.mappings)
    assert client.get(url + "/validation").json()["valid"]


def test_parallel_mapping_admits_valid_drops_invalid_and_keeps_blockers_unaccepted(client, tmp_path, sandboxed, monkeypatch):
    csv_text = "name,val\n" + "\n".join(f"item_{i},{300 + i}.5" for i in range(1, 11)) + "\n"
    script = f"import pathlib\npathlib.Path('res.csv').write_text({csv_text!r})\n"
    url = new_package(client, tmp_path, name="mixedmap", track="original_code", paper=False, data=False)
    pkg = Registry().get("mixedmap")
    add_inputs(client, pkg, tmp_path, {"compute.py": script}, name="proj")
    for i in range(1, 11):
        assert client.post(url + "/targets", json=target(f"{300 + i}.5", description=f"Item {i}")).status_code == 201
    assert client.put(url + "/original-code", json=spec(author_root="inputs/proj", entrypoints=[py("inputs/proj/compute.py")], mappings=[])).status_code == 201
    job_dict = run_job(client, pkg, url, runs=2)
    from reprocrowd import jobs as jobs_mod
    job_obj = jobs_mod.load(pkg, job_dict["id"])
    targets = {t.id: t for t in original_code.mapping_targets(pkg, None).values()}

    def fake_llm_run(p, task, prompt_text, **kwargs):
        batch_section = prompt_text.split("## Targets to map in this batch", 1)[1]
        tids = re.findall(r"^- (T\d+) ", batch_section, re.M)
        mappings = []
        blockers = []
        for tid in tids:
            idx = int(tid[1:])
            if tid == "T009":
                # Invalid mapping (unknown entrypoint) must be dropped without breaking siblings
                mappings.append({"target_id": tid, "entrypoint": "E99", "artifact_relpath": "res.csv", "kind": "csv_cell", "selector": {"row": 1, "col": 1}})
            elif tid == "T010":
                blockers.append({"code": "not_computed_by_code", "detail": "Not in script.", "target_ids": ["T010"], "accepted_by": "FakeHuman"})
            else:
                mappings.append({"target_id": tid, "entrypoint": "E01", "artifact_relpath": "res.csv", "kind": "csv_cell", "selector": {"row": f"item_{idx}", "col": "val"}})
        out = json.dumps({"mappings": mappings, "suggested_blockers": blockers})
        return LlmCall(id=f"reconcile-fake-{tids[0]}", task=task, profile="scenario", argv=["fake"], model="fake-1",
                       effort="low", template="default", prompt=prompt_text, output=out, output_format="text",
                       started_at=now(), duration_ms=5, exit_code=0)

    monkeypatch.setattr(llm, "run", fake_llm_run)
    res = original_code_agent.map_targets_parallel(pkg, job_obj, targets, unread=set(targets))
    assert sorted(res.admitted) == [f"T{i:03}" for i in range(1, 9)]
    assert res.blockers_added == 1
    assert any("T009" in r and "no entrypoint" in r for r in res.rejected)
    saved = original_code.get_spec(pkg)
    assert len(saved.mappings) == 8
    assert len(saved.suggested_blockers) == 1 and saved.suggested_blockers[0].accepted_by is None
    assert saved.blockers == []


def test_parallel_mapping_rejects_extra_fields_on_batch_output(client, tmp_path, sandboxed, monkeypatch):
    csv_text = "name,val\nitem_1,10.5\n"
    script = f"import pathlib\npathlib.Path('res.csv').write_text({csv_text!r})\n"
    url = new_package(client, tmp_path, name="strictout", track="original_code", paper=False, data=False)
    pkg = Registry().get("strictout")
    add_inputs(client, pkg, tmp_path, {"compute.py": script}, name="proj")
    assert client.post(url + "/targets", json=target("10.5", description="Item 1")).status_code == 201
    assert client.put(url + "/original-code", json=spec(author_root="inputs/proj", entrypoints=[py("inputs/proj/compute.py")], mappings=[])).status_code == 201
    job_dict = run_job(client, pkg, url, runs=1)
    from reprocrowd import jobs as jobs_mod
    job_obj = jobs_mod.load(pkg, job_dict["id"])
    targets = {t.id: t for t in original_code.mapping_targets(pkg, None).values()}

    bad_payload = json.dumps({
        "mappings": [{"target_id": "T001", "entrypoint": "E01", "artifact_relpath": "res.csv", "kind": "csv_cell", "selector": {"row": "item_1", "col": "val"}}],
        "suggested_blockers": [],
        "extra_unexpected_key": True,
    })
    monkeypatch.setattr(llm, "run", lambda p, task, prompt_text, **kw: LlmCall(
        id="reconcile-strict", task=task, profile="scenario", argv=["fake"], model="fake-1", effort="low",
        template="default", prompt=prompt_text, output=bad_payload, output_format="text", started_at=now(), duration_ms=5, exit_code=0,
    ))
    res = original_code_agent.map_targets_parallel(pkg, job_obj, targets, unread={"T001"})
    assert res.admitted == []
    assert any("invalid output" in r for r in res.rejected)


def test_parallel_mapping_enforces_boundary_and_no_tools(client, tmp_path, monkeypatch):
    # Verify CLI no-tools rules across all 4 shipped CLIs.
    c_argv, c_env = llm._no_tools(["claude", "-p", "--model", "m", "--effort", "high"])
    assert c_argv[-2:] == ["--tools", ""] and c_env == {}
    x_argv, x_env = llm._no_tools(["codex", "exec", "-m", "m"])
    assert "--disable" in x_argv and "shell_tool" in x_argv and "unified_exec" in x_argv and "multi_agent" in x_argv and x_env == {}
    o_argv, o_env = llm._no_tools(["opencode", "run", "-m", "m"])
    assert json.loads(o_env["OPENCODE_PERMISSION"]) == {"*": "deny"}
    a_argv, a_env = llm._no_tools(["agy", "--model", "m"])
    assert "--settings" in a_argv and "*" in json.loads(a_argv[-1])["permissions"]["deny"]

    # When an OS sandbox is available, verify the child process cannot read results_schema.json via absolute path!
    cap = sandbox.probe_sandbox()
    if not cap.available:
        return
    url = new_package(client, tmp_path, name="bnd", track="original_code", paper=False, data=False)
    pkg = Registry().get("bnd")
    assert client.post(url + "/targets", json=target("99.5", description="Secret target")).status_code == 201
    curation.freeze_targets(pkg)
    secret_file = (pkg.root / "results_schema.json").resolve()
    probe_script = (
        "import json, pathlib, sys; sys.stdin.read()\n"
        f"p = pathlib.Path({str(secret_file)!r})\n"
        "try:\n"
        "    data = p.read_text()\n"
        "    out = {'readable': True, 'len': len(data)}\n"
        "except OSError as e:\n"
        "    out = {'readable': False, 'err': type(e).__name__}\n"
        "print(json.dumps(out))\n"
    )
    monkeypatch.setitem(settings().llm_profiles, "probe", LlmProfile(
        argv=[sys.executable, "-c", probe_script, "--model", "{model}", "--effort", "{effort}"],
        model="fake-1", effort="low", timeout_s=30,
    ))
    boundary = original_code_agent._automated_boundary(pkg)
    with tempfile.TemporaryDirectory(prefix="reprocrowd-map-test-", ignore_cleanup_errors=True) as empty_dir:
        call = llm.run(pkg, "reconcile", "hi", profile_name="probe", instructions="", template="default",
                       read_files=False, cwd=Path(empty_dir), boundary=boundary, no_tools=True)
    result = json.loads(call.output)
    assert result["readable"] is False, f"expected sandbox to block reading {secret_file}, got {result}"


def test_parallel_mapping_refuses_stale_write_on_concurrent_spec_or_target_edit(client, tmp_path, sandboxed, monkeypatch):
    csv_text = "name,val\n" + "\n".join(f"item_{i},{400 + i}.5" for i in range(1, 5)) + "\n"
    script = f"import pathlib\npathlib.Path('res.csv').write_text({csv_text!r})\n"
    url = new_package(client, tmp_path, name="race", track="original_code", paper=False, data=False)
    pkg = Registry().get("race")
    add_inputs(client, pkg, tmp_path, {"compute.py": script}, name="proj")
    for i in range(1, 5):
        assert client.post(url + "/targets", json=target(f"{400 + i}.5", description=f"Item {i}")).status_code == 201
    curation.freeze_targets(pkg)
    assert client.put(url + "/original-code", json=spec(author_root="inputs/proj", entrypoints=[py("inputs/proj/compute.py")], mappings=[])).status_code == 201
    job_dict = run_job(client, pkg, url, runs=1)
    from reprocrowd import jobs as jobs_mod
    job_obj = jobs_mod.load(pkg, job_dict["id"])
    targets = {t.id: t for t in original_code.mapping_targets(pkg, None).values()}

    # Case 1: human edits original_code.json while parallel mapping batch is running -> mapping_stale, edit preserved!
    def edit_spec_during_llm(p, task, prompt_text, **kwargs):
        cur_spec = original_code.get_spec(p)
        human_mapping = original_code.ExtractionMapping(
            target_id="T001", entrypoint="E01", artifact_relpath="res.csv",
            kind="csv_cell", selector={"row": "item_1", "col": "val"},
            author="human", confirmed_by="Reviewer",
        )
        original_code.save_spec(p, cur_spec.model_copy(update={"mappings": [human_mapping]}))
        out = json.dumps({"mappings": [
            {"target_id": "T002", "entrypoint": "E01", "artifact_relpath": "res.csv", "kind": "csv_cell", "selector": {"row": "item_2", "col": "val"}},
        ], "suggested_blockers": []})
        return LlmCall(id="reconcile-race1", task=task, profile="scenario", argv=["fake"], model="fake-1", effort="low",
                       template="default", prompt=prompt_text, output=out, output_format="text", started_at=now(), duration_ms=5, exit_code=0)

    monkeypatch.setattr(llm, "run", edit_spec_during_llm)
    with pytest.raises(ApiError) as exc_info:
        original_code_agent.map_targets_parallel(pkg, job_obj, targets, unread=set(targets))
    assert exc_info.value.code == "mapping_stale"
    saved = original_code.get_spec(pkg)
    assert [m.target_id for m in saved.mappings] == ["T001"] and saved.mappings[0].author == "human"

    # Case 2: human adds a target and re-freezes while parallel mapping batch is running -> mapping_stale!
    def refreeze_targets_during_llm(p, task, prompt_text, **kwargs):
        curation.Curation(p, "targets").add(target("999.5", description="Added during mapping"))
        curation.freeze_targets(p)
        out = json.dumps({"mappings": [
            {"target_id": "T002", "entrypoint": "E01", "artifact_relpath": "res.csv", "kind": "csv_cell", "selector": {"row": "item_2", "col": "val"}},
        ], "suggested_blockers": []})
        return LlmCall(id="reconcile-race2", task=task, profile="scenario", argv=["fake"], model="fake-1", effort="low",
                       template="default", prompt=prompt_text, output=out, output_format="text", started_at=now(), duration_ms=5, exit_code=0)

    monkeypatch.setattr(llm, "run", refreeze_targets_during_llm)
    with pytest.raises(ApiError) as exc_info2:
        original_code_agent.map_targets_parallel(pkg, job_obj, targets, unread={"T002", "T003"})
    assert exc_info2.value.code == "mapping_stale"
    assert [m.target_id for m in original_code.get_spec(pkg).mappings] == ["T001"]


def test_parallel_mapping_direction_rejected_triggers_mapping_retry_round(client, tmp_path, sandboxed, monkeypatch):
    csv_text = "name,val\n" + "\n".join(f"item_{i},{500 + i}.25" for i in range(1, 9)) + "\n"
    script = f"import pathlib\npathlib.Path('res.csv').write_text({csv_text!r})\n"
    url = new_package(client, tmp_path, name="dirretry", track="original_code", paper=False, data=False)
    pkg = Registry().get("dirretry")
    add_inputs(client, pkg, tmp_path, {"compute.py": script}, name="proj")
    # T001 has clearly directed wording ("Group A higher than Group B"), so undirected_difference is rejected!
    assert client.post(url + "/targets", json=target("501.25", description="Group A had a higher mean than Group B")).status_code == 201
    for i in range(2, 9):
        assert client.post(url + "/targets", json=target(f"{500 + i}.25", description=f"Item {i}")).status_code == 201

    def fake_llm_run(p, task, prompt_text, **kwargs):
        batch_section = prompt_text.split("## Targets to map in this batch", 1)[1]
        tids = re.findall(r"^- (T\d+) ", batch_section, re.M)
        mappings = []
        for tid in tids:
            idx = int(tid[1:])
            m = {
                "target_id": tid, "entrypoint": "E01", "artifact_relpath": "res.csv",
                "kind": "csv_cell", "selector": {"row": f"item_{idx}", "col": "val"},
            }
            if tid == "T001":
                m["undirected_difference"] = True  # will be rejected by server!
            mappings.append(m)
        out = json.dumps({"mappings": mappings, "suggested_blockers": []})
        return LlmCall(id=f"reconcile-dir-{tids[0]}", task=task, profile="scenario", argv=["fake"], model="fake-1", effort="low",
                       template="default", prompt=prompt_text, output=out, output_format="text", started_at=now(), duration_ms=5, exit_code=0)

    assist_calls: list[tuple[bool, set[str], list[str]]] = []
    real_start = original_code_agent.start

    def spy_assist_start(p, *, profile=None, model=None, allow_install=False, instructions="", feedback=None, preview_warnings=None):
        assist_calls.append((feedback.mapping_only, set(feedback.unread), list(feedback.rejected)))
        return real_start(p, profile=profile, model=model, allow_install=allow_install, instructions=instructions,
                          feedback=feedback, preview_warnings=preview_warnings)

    monkeypatch.setattr(llm, "run", fake_llm_run)
    monkeypatch.setattr(original_code_agent, "start", spy_assist_start)
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url, timeout=90)
    assert state["status"] == "completed", state
    # Even though all 8 targets extracted (unread empty), direction_rejected triggered a mapping retry round!
    assert len(assist_calls) >= 1
    mapping_only, unread, rejected = assist_calls[0]
    assert mapping_only is True
    assert unread == set()
    assert original_code_agent.direction_rejected(rejected)


def test_parallel_mapping_prompt_schema_and_per_item_fault_isolation(client, tmp_path, sandboxed, monkeypatch):
    """Typed prompt schema v2 names exact ExtractionMapping keys, and one malformed item never drops valid siblings."""
    from reprocrowd.schemas import json_schema

    schema = json_schema("original-code-mapping-llm-output")
    proposal_def = schema["$defs"]["ParallelMappingProposal"]
    assert set(proposal_def["required"]) == {"target_id", "entrypoint", "artifact_relpath", "kind", "selector"}
    assert proposal_def["additionalProperties"] is False

    csv_text = "name,val\nitem_1,10.5\nitem_2,20.5\nitem_3,30.5\n"
    script = f"import pathlib\npathlib.Path('res.csv').write_text({csv_text!r})\n"
    url = new_package(client, tmp_path, name="faultiso", track="original_code", paper=False, data=False)
    pkg = Registry().get("faultiso")
    add_inputs(client, pkg, tmp_path, {"compute.py": script}, name="proj")
    for i in range(1, 4):
        assert client.post(url + "/targets", json=target(f"{i * 10}.5", description=f"Item {i}")).status_code == 201
    assert client.put(url + "/original-code", json=spec(author_root="inputs/proj", entrypoints=[py("inputs/proj/compute.py")], mappings=[])).status_code == 201
    job_dict = run_job(client, pkg, url, runs=1)
    from reprocrowd import jobs as jobs_mod
    job_obj = jobs_mod.load(pkg, job_dict["id"])
    targets = {t.id: t for t in original_code.mapping_targets(pkg, None).values()}

    captured_prompts: list[str] = []
    mixed_payload = json.dumps({
        "mappings": [
            # Valid item with explicit nulls on optional default fields (as structured-output CLIs can emit).
            {
                "target_id": "T001", "entrypoint": "E01", "artifact_relpath": "res.csv",
                "kind": "csv_cell", "selector": {"row": "item_1", "col": "val"},
                "specification_status": None, "uses_shipped_intermediate": None,
            },
            # Malformed items (wrong keys, unhashable list/dict target_id, missing target_id) must drop individually without breaking T001 or T003.
            {
                "target_id": "T002", "entrypoint_id": "E01", "artifact_relpath": "res.csv",
                "selector_type": "csv_cell", "selector": {"row": "item_2", "col": "val"},
            },
            {
                "target_id": ["T002"], "entrypoint": "E01", "artifact_relpath": "res.csv",
                "kind": "csv_cell", "selector": {"row": "item_2", "col": "val"},
            },
            {
                "target_id": {"id": "T002"}, "entrypoint": "E01", "artifact_relpath": "res.csv",
                "kind": "csv_cell", "selector": {"row": "item_2", "col": "val"},
            },
            {
                "entrypoint": "E01", "artifact_relpath": "res.csv",
                "kind": "csv_cell", "selector": {"row": "item_2", "col": "val"},
            },
            {
                "target_id": "T003", "entrypoint": "E01", "artifact_relpath": "res.csv",
                "kind": "csv_cell", "selector": {"row": "item_3", "col": "val"},
            },
        ],
        "suggested_blockers": [],
    })

    def fake_run(p, task, prompt_text, **kw):
        captured_prompts.append(prompt_text)
        return LlmCall(
            id="reconcile-faultiso", task=task, profile="scenario", argv=["fake"], model="fake-1", effort="low",
            template="default", prompt=prompt_text, output=mixed_payload, output_format="text", started_at=now(), duration_ms=5, exit_code=0,
        )

    monkeypatch.setattr(llm, "run", fake_run)
    res = original_code_agent.map_targets_parallel(pkg, job_obj, targets, unread={"T001", "T002", "T003"})
    assert captured_prompts
    assert "## Mapping object format" in captured_prompts[0]
    assert '"entrypoint": "E01"' in captured_prompts[0] and '"kind": "csv_cell"' in captured_prompts[0]
    assert 'never "==" or "!="' in captured_prompts[0]
    assert res.calls == ["reconcile-faultiso"]
    assert sorted(res.admitted) == ["T001", "T003"]
    assert any("T002" in r for r in res.rejected)
    assert sum("missing or non-string target_id" in r for r in res.rejected) == 3
    assert sorted(m.target_id for m in original_code.get_spec(pkg).mappings) == ["T001", "T003"]
