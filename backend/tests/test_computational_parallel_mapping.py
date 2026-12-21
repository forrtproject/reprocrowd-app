"""Computational parallel batched mapping, lean original_code.json prompt summary, and compact artifact/log index."""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

from reprocrowd import llm, original_code, original_code_agent
from reprocrowd.package import Registry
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

    def fake_llm_run(p, task, prompt_text, *, profile_name, instructions, template=None, recipe=None,
                     read_files=False, schema=None, model=None, cwd=None, cancel=None):
        nonlocal active, max_active
        assert schema == "original-code-mapping-llm-output"
        assert read_files is False
        assert cwd is not None and list(cwd.iterdir()) == []  # isolated empty temp dir!
        with lock:
            active += 1
            max_active = max(max_active, active)
            prompts_seen.append(prompt_text)
            cwds_seen.append(cwd)
            read_files_flags.append(read_files)
        time.sleep(0.1)
        with lock:
            active -= 1

        # Verify blinding: NO private notes and NO target descriptions with expected numbers!
        assert "PRIVATE_" not in prompt_text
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
