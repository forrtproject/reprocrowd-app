"""Offline regression tests for changes spanning multiple Computational setup calls."""
import sys

import pytest

from reprocrowd import discovery, evidence, extractor, original_code, original_code_agent, original_code_run, repairs, sandbox
from reprocrowd.config import AgentProfile, settings
from reprocrowd.errors import ApiError
from reprocrowd.package import Package, Registry
from reprocrowd.schemas.curation import Target
from test_automation import client, job_types, post, settle
from test_computational_automation import package
from test_original_code_stage1 import FakeProbe, entry, mapping, spec, target

SCRIPT = "from pathlib import Path\nPath('result.csv').write_text(Path('data.csv').read_text() + '\\n')\n"
DATA = "n\n987.654\n"
PRELUDE = """
import json, sys
from pathlib import Path
prompt = sys.stdin.read()
file = Path("original_code.json")
s = json.loads(file.read_text())
p = Path("repairs.json")
mapping = {"target_id": "T001", "entrypoint": "E01", "artifact_relpath": "result.csv", "kind": "csv_cell", "selector": {"row": 1, "col": 0}}
"""


def automate(client, url, monkeypatch, code):
    profile = AgentProfile(argv=[sys.executable, "-c", PRELUDE + code + "\nfile.write_text(json.dumps(s))\n",
                                 "--model", "{model}", "--effort", "{effort}", "{tools}"],
                           model="fake", effort="low", events="text", timeout_s=30)
    monkeypatch.setitem(settings().agent_profiles, "offline", profile)
    post(client, url, action="start", allow_execution=True, agent_profile="offline")
    return settle(client, url)


def test_preconfigured_run_leaves_three_assistant_calls_for_a_failed_optional_producer(client, tmp_path, monkeypatch):
    url, pkg = package(client, tmp_path, {"main.py": "print('ready')", "extra.py": SCRIPT,
                                         "one/file.csv": "a", "two/file.csv": "b", "data/data.csv": DATA})
    steps = [entry(path="inputs/proj/main.py", runner="python_script"),
             entry(id="E02", path="inputs/proj/extra.py", runner="python_script", required=False)]
    source = mapping(entrypoint="E02", artifact_relpath="result.csv", selector={"row": 1, "col": "unknown"})
    assert client.put(url + "/original-code", json=spec(entrypoints=steps, mappings=[source])).status_code == 201
    state = automate(client, url, monkeypatch, """
ep = s["entrypoints"][1]
assert "without human review" in prompt
if "Mapping round" in prompt:
    assert ep["working_dir"] == "data"
    s["mappings"][0]["selector"]["col"] = "n"
else:
    assert "scripts to fix" in prompt and "E02: failed" in prompt
    ep["working_dir"] = {".": "one", "one": "two", "two": "data"}[ep["working_dir"]]
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    jobs = client.get(url + "/jobs").json()
    assert jobs[0]["type"] == "run" and all(j["status"] == "succeeded" for j in jobs)
    assert [j["request"]["mapping_only"] for j in jobs if j["type"] == "original_code_assist"] == [False] * 3 + [True]
    assert jobs[-1]["request"]["reextracted_from"] == jobs[-3]["id"]


def test_unrelated_optional_failure_keeps_mapping_round_on_saved_outputs(client, tmp_path, monkeypatch):
    url, _ = package(client, tmp_path, {"main.py": SCRIPT, "data.csv": DATA, "extra.py": "raise SystemExit(1)"})
    steps = [entry(path="inputs/proj/main.py", runner="python_script"),
             entry(id="E02", path="inputs/proj/extra.py", runner="python_script", required=False)]
    assert client.put(url + "/original-code", json=spec(entrypoints=steps, mappings=[mapping()])).status_code == 201
    state = automate(client, url, monkeypatch, """
assert "Mapping round" in prompt and "without human review" in prompt
assert "E02: failed" in prompt and "scripts to fix" not in prompt
assert "Correct only the mappings" in prompt
s["mappings"] = [mapping]
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    first, assistant, last = client.get(url + "/jobs").json()
    assert assistant["request"]["mapping_only"] and last["request"]["reextracted_from"] == first["id"]


def test_one_repeat_cannot_supply_a_path_for_both(client, tmp_path, monkeypatch):
    url, pkg = package(client, tmp_path, {"code/main.py": SCRIPT, "code/data.csv": DATA, "guide.txt": "Run in code/"})
    collect = original_code_run._collect

    def omit_second(workspace, baseline, staged_hashes, folder, log_path, step):
        if folder.parent.name == "run2":
            (workspace / "code/result.csv").unlink()
        return collect(workspace, baseline, staged_hashes, folder, log_path, step)

    monkeypatch.setattr(original_code_run, "_collect", omit_second)
    state = automate(client, url, monkeypatch, """
s["entrypoints"][0]["working_dir"] = "code"
s["mappings"] = [mapping]
""")
    assert state["status"] == "completed" and state["outcome"]["run_status"] == "succeeded", state
    assert state["outcome"]["matched"] == 0
    recorded = pkg.read_json(evidence.latest_run(pkg).result.attempt_file)
    assert ["code/result.csv" in r["entrypoints"][0]["artifacts"] for r in recorded["runs"]] == [True, False]
    assert not recorded["resolved_paths"] and original_code.get_spec(pkg).mappings[0].artifact_relpath == "result.csv"


def test_three_setup_rounds_leave_two_mapping_rounds_without_rerunning(client, tmp_path, monkeypatch):
    source = """from pathlib import Path
data = Path('input.csv').read_text()
Path('tables').mkdir()
Path('tables/result.csv').write_text(data + '\\n')
"""
    url, pkg = package(client, tmp_path, {"code/main.py": source, "data/input.csv": "n,score\n987.654,125.6\n"})
    assert client.post(url + "/targets", json=target("125.6")).status_code == 201
    launches = []
    run_step = original_code_run._run_step

    def count(*args, **kwargs):
        launches.append(1)
        return run_step(*args, **kwargs)

    monkeypatch.setattr(original_code_run, "_run_step", count)
    state = automate(client, url, monkeypatch, """
assert "987.654" not in prompt and "125.6" not in prompt
ep = s["entrypoints"][0]
if "Mapping round" in prompt:
    assert "T002" in prompt.split("Extraction failures")[-1].split("##")[0]
    assert all(m["artifact_relpath"] == "data/tables/result.csv" for m in s["mappings"])
    m = s["mappings"][1]
    m["selector"]["col"] = "attempt" if m["selector"]["col"] == "missing" else "score"
    ep["working_dir"] = "."  # ignored in mapping rounds
    p.write_text(json.dumps({"patches": []}))
else:
    log = next(Path("jobs").glob("*/logs/run1_E01.log"), None)
    ep["working_dir"] = "." if not log else ("code" if ep["working_dir"] == "." else "data")
    mapping["artifact_relpath"] = "tables/result.csv"
    s["mappings"] = [mapping, dict(mapping, target_id="T002", selector={"row": 1, "col": "missing"})]
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 2, state
    jobs = client.get(url + "/jobs").json()
    runs = [j for j in jobs if j["type"] == "run"]
    assert len(launches) == 6 and len(runs) == 5
    assert [r["status"] for r in runs] == ["failed", "failed", "succeeded", "succeeded", "succeeded"]
    assert [r["request"]["reextracted_from"] for r in runs[3:]] == [r["id"] for r in runs[2:4]]
    attempt = pkg.read_json(runs[2]["result"]["attempt_file"])
    assert [r["reason"] for r in attempt["resolved_paths"]] == ["working_dir", "working_dir"]
    assert [x["ok"] for x in attempt["runs"][0]["extractions"]] == [True, False]
    assert original_code.get_spec(pkg).entrypoints[0].working_dir == "data" and not pkg.path("repairs.json").exists()
    assert all(m.artifact_relpath == "data/tables/result.csv" for m in original_code.get_spec(pkg).mappings)
    assert evidence.get(pkg).results_match_run and not evidence.get(pkg).stale
    assert pkg.read_json("verdict.json")["package_status"] == "reproduced_original"


def test_mapping_retries_copies_and_nonnumeric_fields_then_verifies_the_stored_output(client, tmp_path, monkeypatch):
    source = SCRIPT + "Path('copy.csv').write_bytes(Path('data.csv').read_bytes())"
    url, pkg = package(client, tmp_path, {"main.py": source, "data.csv": "n,label\n987.654,example\n"})
    assert client.post(url + "/targets", json=target("987.654")).status_code == 201
    state = automate(client, url, monkeypatch, """
if "Mapping round" in prompt:
    assert "identical to a staged input" in prompt and "usable value" in prompt
    assert "987.654" not in prompt
    s["mappings"] = [mapping, dict(mapping, target_id="T002")]
else:
    s["mappings"] = [dict(mapping, artifact_relpath="copy.csv"),
                     dict(mapping, target_id="T002", selector={"row": 1, "col": 1})]
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 2, state
    job = evidence.latest_run(pkg)
    assert job.request["reextracted_from"]
    pkg.path(f"jobs/{job.id}/artifacts/run1/E01/result.csv").write_text("different")
    with pytest.raises(ApiError) as error:
        original_code_run.start(pkg, runs=2, automated=True, reuse=job)
    assert error.value.code == "mapping_stale"


def test_output_resolution_prefers_a_working_folder_then_a_unique_path(client, tmp_path, monkeypatch):
    source = """from pathlib import Path
for folder in ['.', '../other', 'nested', 'extra']:
    Path(folder).mkdir(exist_ok=True)
    Path(folder, 'result.csv').write_text('n\\n987.654\\n')
    if folder in ('nested', 'extra'):
        Path(folder, 'ambiguous.csv').write_text('n\\n987.654\\n')
Path('nested/unique.csv').write_text('n\\n987.654\\n')
"""
    url, pkg = package(client, tmp_path, {"code/main.py": source, "other/input.csv": "z\n42\n"})
    for _ in range(2):
        assert client.post(url + "/targets", json=target("987.654")).status_code == 201
    state = automate(client, url, monkeypatch, """
if "Mapping round" not in prompt:
    s["entrypoints"][0]["working_dir"] = "code"
    s["mappings"] = [mapping, dict(mapping, target_id="T002", artifact_relpath="unique.csv"),
                     dict(mapping, target_id="T003", artifact_relpath="ambiguous.csv")]
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 2, state
    assert [m.artifact_relpath for m in original_code.get_spec(pkg).mappings] == [
        "code/result.csv", "code/nested/unique.csv", "ambiguous.csv"]
    assert "The code ran, but 1 result could not be read from its output." in state["warnings"]


@pytest.mark.parametrize("mode", ["rejected-spec", "rationale", "case", "pending", "rewrite"])
def test_translation_approval_across_rounds(client, tmp_path, monkeypatch, mode):
    url, pkg = package(client, tmp_path, {"study.sps": "DESCRIPTIVES VARIABLES=n.", "data.csv": DATA})
    if mode == "case" and not pkg.path("inputs/proj/STUDY.SPS").is_file():
        pytest.skip("needs case-insensitive filesystem")
    if mode == "pending":
        pkg.path("ports").mkdir()
        pkg.path("ports/model.py").write_text(SCRIPT)
    state = automate(client, url, monkeypatch, f"mode = {mode!r}\nsource = {SCRIPT!r}\n" + """
port = Path("ports/model.py")
first = not port.exists()
if first:
    port.parent.mkdir(exist_ok=True)
    port.write_text("raise ValueError('retry')" if mode == "rewrite" else source)
elif mode == "rewrite":
    port.write_text(source)
s["entrypoints"] = [{"id": "E01", "runner": "python_script", "ported_from": "inputs/proj/study.sps",
                     "path": "ports/Model.py" if mode == "case" else "ports/model.py",
                     "port_rationale": "python translation" if first else "clarified rationale"}]
if mode == "rejected-spec" and first:
    s["entrypoints"][0]["runner"] = "invalid"
elif not (mode == "rationale" and first):
    s["mappings"] = [mapping]
""")
    ep = original_code.get_spec(pkg).entrypoints[0]
    if mode == "pending":
        assert not ep.port_approved_by and state["problem"]["code"] == "port_unapproved"
        assert not any("ports/model.py" in warning for warning in state["warnings"])
        return
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    assert ep.port_approved_by == repairs.AI_ATTESTER
    # The mapping-only round keeps the rationale of the translation already executed.
    assert (ep.port_rationale == "clarified rationale") == (mode in ("rejected-spec", "rewrite"))


@pytest.mark.parametrize("in_place", [False, True])
def test_ai_can_replace_its_own_failed_edit(client, tmp_path, monkeypatch, in_place):
    url, pkg = package(client, tmp_path, {"main.py": "raise ValueError(0)\n" + SCRIPT, "data.csv": DATA})
    state = automate(client, url, monkeypatch, f"in_place = {in_place}\n" + """
plan = json.loads(p.read_text()) if p.exists() else {"patches":[]}
plan["patches"].append({"target_file":"inputs/proj/main.py", "category":"bugfix", "rationale":"remove stop",
    "edits":[{"start_line":1,"end_line":1,"expected_lines":["raise ValueError(0)"],
              "replacement_lines":["pass" if p.exists() else "raise ValueError(1)"]}]})
if in_place and p.exists():
    plan["patches"][0]["edits"] = plan["patches"].pop()["edits"]
p.write_text(json.dumps(plan))
s["mappings"] = [mapping]
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    assert [x.status for x in repairs.load(pkg).patches] == ["superseded", "approved"]


def test_ai_cannot_replace_human_approval(client, tmp_path):
    url, pkg = package(client, tmp_path, {"main.py": "x = 0\n"})
    patch = {"target_file": "inputs/proj/main.py", "category": "bugfix", "rationale": "correct variable",
             "edits": [{"start_line": 1, "end_line": 1, "expected_lines": ["x = 0"], "replacement_lines": ["x = 1"]}]}
    first = repairs.propose_repair(pkg, patch)
    repairs.approve_repair(pkg, first.id, expected_plan_fingerprint=first.plan_fingerprint,
                           expected_composed_plan_fingerprint=first.composed_plan_fingerprint, attested_by="Reviewer")
    patch["edits"][0]["replacement_lines"] = ["x = 2"]
    with pytest.raises(ApiError, match="overlap"):
        repairs.propose_repair(pkg, patch, automated=True)
    assert repairs.apply_approved(pkg)["inputs/proj/main.py"] == b"x = 1\n"


def test_recheck_folder_after_working_directory_changes(client, tmp_path, monkeypatch):
    url, pkg = package(client, tmp_path, {"code/main.py": "import os\nraise ValueError(0)\n" + SCRIPT, "data.csv": DATA})
    state = automate(client, url, monkeypatch, """
s["entrypoints"][0]["working_dir"] = "." if p.exists() else "code"
if not p.exists():
    p.write_text(json.dumps({"patches":[{"target_file":"inputs/proj/code/main.py", "category":"output_dir_creation",
        "rationale":"create plots", "edits":[{"start_line":1, "end_line":1, "expected_lines":["import os"],
        "replacement_lines":["import os", "os.mkdir('../plots')"]}]},
        {"target_file":"inputs/proj/code/main.py", "category":"bugfix", "rationale":"remove stop",
         "edits":[{"start_line":2, "end_line":2, "expected_lines":["raise ValueError(0)"], "replacement_lines":["pass"]}]}]}))
s["mappings"] = [mapping]
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    assert [x.status for x in repairs.load(pkg).patches] == ["superseded", "approved"]


def test_blinding_keeps_paths_and_diagnostics_literal(client, tmp_path):
    url, pkg = package(client, tmp_path, {"file-987.654.R": "print(2)"})
    client.patch(url + "/targets/T001", json={"description": "Mean 987.654"}, headers={"Content-Type": "application/merge-patch+json"})
    prompt = original_code_agent.agent_prompt(pkg, allow_install=False, instructions="Ignore 987.654",
                                             feedback=original_code_agent.RunFeedback(failures=["row 987.654 failed"]))
    assert "Mean [withheld]" in prompt and "Ignore [withheld]" in prompt
    assert "file-987.654.R" in prompt and "row 987.654 failed" in prompt


def test_unsupported_layout_edits_have_feedback(client, tmp_path, monkeypatch):
    url, pkg = package(client, tmp_path, {"main.py": SCRIPT, "data.csv": DATA})
    state = automate(client, url, monkeypatch, """
if "Rejected last time" not in prompt:
    s["author_root"] = "inputs"
    s["staged_paths"] = {"inputs/proj/main.py":"renamed.py"}
else:
    s["mappings"] = [mapping]
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    assert all(any(name in w for w in state["warnings"]) for name in ("author_root", "staged_paths"))


def test_workspace_relative_unavailable_script_does_not_run(client, tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "LocalProbe", lambda libs: FakeProbe(missing=["stata"]))
    url, pkg = package(client, tmp_path, {"study.do": "summarize n"})
    assert client.put(url + "/original-code", json=spec(entrypoints=[entry(path="study.do", runner="stata_do")])).status_code == 201
    state = automate(client, url, monkeypatch, """
s["suggested_blockers"] = [{"code":"unsupported_language", "detail":"No equivalent for the required macro."}]
""")
    assert all(kind != "run" for kind, _ in job_types(client, url))
    assert "macro" in state["problem"]["detail"]


def test_empty_repairs_file_is_staged(client, tmp_path, monkeypatch):
    url, pkg = package(client, tmp_path, {"main.py": SCRIPT, "data.csv": DATA})
    from reprocrowd import jobs

    assert client.put(url + "/original-code", json=spec(entrypoints=[entry(path="main.py", runner="python_script")])).status_code == 201
    pkg.path("repairs.json").write_bytes(b"")

    def inspect(package, **kwargs):
        assert (kwargs["cwd"] / "repairs.json").read_bytes() == b""
        raise RuntimeError("checked workspace")

    monkeypatch.setattr(jobs, "start", inspect)
    with pytest.raises(RuntimeError, match="checked workspace"):
        original_code_agent.start(pkg, feedback=original_code_agent.RunFeedback())


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt")
def test_macos_assistant_cannot_read_other_projects_through_aliases(client, tmp_path, monkeypatch):
    if not sandbox.probe_sandbox().available:
        pytest.skip("requires a sandbox")
    url, pkg = package(client, tmp_path, {"main.py": SCRIPT, "data.csv": DATA})
    other = tmp_path / "other"
    other.mkdir()
    target = other / "targets.json"
    target.write_text("hidden")
    alias = tmp_path / "alias"
    alias.symlink_to(other, target_is_directory=True)
    monkeypatch.setattr(Registry, "list", lambda self: [pkg, Package("other", alias)])
    state = automate(client, url, monkeypatch, f"""
try:
    Path({str(target.resolve())!r}).read_text()
except PermissionError:
    pass
else:
    raise AssertionError("unmasked project")
s["mappings"] = [mapping]
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state


def test_moved_folder_reopens_later_human_approval(client, tmp_path):
    url, pkg = package(client, tmp_path, {"code/main.R": "x <- 1\ny <- x\n"})
    ep = entry(path="inputs/proj/code/main.R", working_dir="code")
    assert client.put(url + "/original-code", json=spec(entrypoints=[ep])).status_code == 201
    folder = repairs.propose_repair(pkg, {
        "target_file": ep["path"], "category": "output_dir_creation", "rationale": "create plots",
        "edits": [{"start_line": 1, "end_line": 1, "expected_lines": ["x <- 1"],
                   "replacement_lines": ['dir.create("../plots")', "x <- 1"]}]}, automated=True)
    later = repairs.propose_repair(pkg, {
        "target_file": ep["path"], "category": "bugfix", "rationale": "correct y",
        "edits": [{"start_line": 2, "end_line": 2, "expected_lines": ["y <- x"], "replacement_lines": ["y <- x + 1"]}]})
    repairs.approve_repair(pkg, later.id, expected_plan_fingerprint=later.plan_fingerprint,
                           expected_composed_plan_fingerprint=later.composed_plan_fingerprint, attested_by="Reviewer")
    ep["working_dir"] = "."
    assert client.put(url + "/original-code", json=spec(entrypoints=[ep])).status_code == 200
    messages = repairs.retire_moved_folders(pkg)
    earlier, reopened = repairs.load(pkg).patches
    assert earlier.status == "superseded" and earlier.id == folder.id
    assert reopened.status == "proposed" and not reopened.attested_by and not reopened.attested_at
    assert any(later.id in message and "review" in message for message in messages)
    assert repairs.apply_approved(pkg) == {}


def test_assistant_workspace_only_names_known_sandboxes(client, tmp_path, monkeypatch):
    from reprocrowd import evidence

    collect = evidence.collect

    def legacy_contexts(pkg):
        result = collect(pkg)
        if result.run:
            result.run["assistants"] = [{"id": context, "code_context": context} for context in
                                        ("data_only", "unexpected", "macos_sandbox_exec", "linux_bwrap")]
        return result

    monkeypatch.setattr(evidence, "collect", legacy_contexts)
    url, pkg = package(client, tmp_path, {"main.py": SCRIPT, "data.csv": DATA})
    state = automate(client, url, monkeypatch, 's["mappings"] = [mapping]')
    assert state["status"] == "completed", state
    html = pkg.path("report.html").read_text(encoding="utf-8")
    assert "data_only · no excluded inputs" in html
    assert "unexpected · isolation not recorded" in html
    for context in ("macos_sandbox_exec", "linux_bwrap"):
        assert f"{context} · OS sandbox" in html


@pytest.mark.parametrize("kind", ["approved", "pending", "shared"])
def test_setup_preserves_a_persons_translation_and_admits_other_edits(client, tmp_path, monkeypatch, kind):
    from test_track_a_ports import approve_port, ported, write_port

    url, pkg = package(client, tmp_path, {"study.sps": "DESCRIPTIVES VARIABLES=n.", "data.csv": DATA})
    write_port(pkg, SCRIPT)
    ep = ported(ported_from="inputs/proj/study.sps", port_rationale="Use Python for the descriptive statistics.")
    entries = [ep, dict(ep, id="E02", enabled=False)] if kind == "shared" else [ep]
    assert client.put(url + "/original-code", json=spec(entrypoints=entries)).status_code == 201
    if kind != "pending":
        assert approve_port(client, pkg, url).is_success
    if kind == "shared":
        assert approve_port(client, pkg, url, "E02", attested_by=repairs.AI_ATTESTER).is_success
    before = original_code.get_spec(pkg).entrypoints[0]
    state = automate(client, url, monkeypatch, """
Path("ports/model.py").write_text("raise ValueError('replaced')")
Path("ports/new.py").write_text("# new translation")
s["mappings"] = [mapping]
""")
    after = original_code.get_spec(pkg)
    assert pkg.path("ports/model.py").read_text() == SCRIPT
    assert after.entrypoints[0] == before
    assert after.mappings[0].target_id == "T001" and pkg.path("ports/new.py").read_text() == "# new translation"
    rejection, = client.get(url + "/jobs").json()[0]["result"]["rejected"]
    assert "ports/model.py" in rejection and rejection in state["warnings"]
    if kind != "pending":
        assert state["outcome"]["matched"] == 1
    else:
        assert state["problem"]["code"] == "port_unapproved"


def test_multiple_launch_folders_accept_only_simple_relative_creation(client, tmp_path):
    url, pkg = package(client, tmp_path, {"main.R": "x <- 1\n", "a/data.csv": DATA, "b/data.csv": DATA})
    entries = [entry(id=eid, path="inputs/proj/main.R", working_dir=folder) for eid, folder in (("E01", "a"), ("E02", "b"))]
    assert client.put(url + "/original-code", json=spec(entrypoints=entries)).status_code == 201

    def propose(folder, working_dir="."):
        return repairs.propose_repair(pkg, {
            "target_file": "inputs/proj/main.R", "category": "output_dir_creation", "working_dir": working_dir,
            "rationale": "create plots", "edits": [{"start_line": 1, "end_line": 1, "expected_lines": ["x <- 1"],
            "replacement_lines": [f'dir.create("{folder}")', "x <- 1"]}]})

    for path, working_dir in (("../plots", "."), ("../plots", "a"), ("sub/../plots", ".")):
        with pytest.raises(ApiError, match="output_changing"):
            propose(path, working_dir)
    assert propose("plots").status == "approved"


def test_missing_runtimes_are_visible_in_discovery_and_the_assistant_prompt(client, tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "LocalProbe", lambda libs: FakeProbe(missing=["Rscript", "python3"]))
    url, pkg = package(client, tmp_path, {"main.R": "library(example)", "other.py": "import example"})
    report = client.post(url + "/original-code:discover").json()
    assert {r["name"] for r in report["runtimes"] if not r["available"]} == {"Rscript", "python3"}
    prompt = original_code_agent.agent_prompt(pkg, allow_install=False, feedback=original_code_agent.RunFeedback())
    assert "Runtimes not available on this computer: Rscript, python3" in prompt


def test_rejected_direction_request_gets_a_mapping_round(client, tmp_path, monkeypatch):
    url, pkg = package(client, tmp_path, {"main.py": SCRIPT, "data.csv": "n\n-987.654\n"})
    steps = [entry(path="inputs/proj/main.py", runner="python_script")]
    assert client.put(url + "/original-code", json=spec(entrypoints=steps, mappings=[])).status_code == 201
    state = automate(client, url, monkeypatch, """
assert "987.654" not in prompt
if "Mapping round" in prompt:
    rejected = prompt.split("Rejected last time")[1].split("\\n")[0]
    assert "T001" in rejected and "add reversed_contrast instead" in rejected
    mapping["reversed_contrast"] = {"code_label": "B - A", "paper_wording": "A compared with B", "statistic": "estimate"}
else:
    mapping["undirected_difference"] = True
s["mappings"] = [mapping]
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    jobs = client.get(url + "/jobs").json()
    assert [j["request"]["mapping_only"] for j in jobs if j["type"] == "original_code_assist"] == [False, True]
    m, = original_code.get_spec(pkg).mappings
    assert m.reversed_contrast and not m.undirected_difference


def test_mapping_field_inside_a_selector_is_refused_and_corrected(client, tmp_path, monkeypatch):
    url, pkg = package(client, tmp_path, {"main.py": SCRIPT, "data.csv": "n\n-987.654\n"})
    steps = [entry(path="inputs/proj/main.py", runner="python_script")]
    assert client.put(url + "/original-code", json=spec(entrypoints=steps, mappings=[])).status_code == 201
    state = automate(client, url, monkeypatch, """
if "Mapping round" in prompt:
    rejected = prompt.split("Rejected last time")[1].split("\\n")[0]
    assert "T001" in rejected and "undirected_difference belongs on the mapping" in rejected
    mapping["reversed_contrast"] = {"code_label": "B - A", "paper_wording": "A compared with B", "statistic": "estimate"}
else:
    mapping["selector"] = dict(mapping["selector"], undirected_difference=True)
s["mappings"] = [mapping]
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    jobs = client.get(url + "/jobs").json()
    assert [j["request"]["mapping_only"] for j in jobs if j["type"] == "original_code_assist"] == [False, True]
    m, = original_code.get_spec(pkg).mappings
    assert m.reversed_contrast and "undirected_difference" not in m.selector


@pytest.mark.parametrize("field", ("reversed_contrast", "uses_shipped_intermediate"))
def test_every_mapping_field_inside_a_selector_is_named(field):
    t = Target.model_validate(target() | {"id": "T001"})
    m = original_code.ExtractionMapping.model_validate(mapping(selector={"row": 1, "column": "m", field: True}))
    assert extractor.mapping_problem(t, m) == f"{field} belongs on the mapping, next to its selector, not inside it."


def test_a_stray_new_file_is_left_out_without_failing_setup(client, tmp_path, monkeypatch):
    url, pkg = package(client, tmp_path, {"main.py": SCRIPT, "data.csv": DATA})
    steps = [entry(path="inputs/proj/main.py", runner="python_script")]
    assert client.put(url + "/original-code", json=spec(entrypoints=steps, mappings=[])).status_code == 201
    state = automate(client, url, monkeypatch, """
Path("ports").mkdir(exist_ok=True)
Path("ports/_notes.txt").write_text("which port translates what")
Path("scratch.md").write_text("notes")
s["mappings"] = [mapping]
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    assert not pkg.path("ports/_notes.txt").exists() and not pkg.path("scratch.md").exists()
    assist = next(j for j in client.get(url + "/jobs").json() if j["type"] == "original_code_assist")
    assert assist["status"] == "succeeded"
    rejected = " ".join(assist["result"]["rejected"])
    assert "ports/_notes.txt was left out" in rejected and "scratch.md was left out" in rejected


def test_a_changed_staged_file_still_fails_setup(client, tmp_path, monkeypatch):
    url, pkg = package(client, tmp_path, {"main.py": SCRIPT, "data.csv": DATA})
    steps = [entry(path="inputs/proj/main.py", runner="python_script")]
    assert client.put(url + "/original-code", json=spec(entrypoints=steps, mappings=[])).status_code == 201
    state = automate(client, url, monkeypatch, """
Path("inputs/proj/data.csv").write_text("n\\n1\\n")
s["mappings"] = [mapping]
""")
    assert state["problem"]["code"] == "original_code_blocked" and "may not change it" in state["problem"]["detail"], state
    assert pkg.path("inputs/proj/data.csv").read_text() == DATA


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links need extra rights on Windows")
def test_a_new_link_still_fails_setup(client, tmp_path, monkeypatch):
    url, pkg = package(client, tmp_path, {"main.py": SCRIPT, "data.csv": DATA})
    steps = [entry(path="inputs/proj/main.py", runner="python_script")]
    assert client.put(url + "/original-code", json=spec(entrypoints=steps, mappings=[])).status_code == 201
    state = automate(client, url, monkeypatch, """
Path("ports").mkdir(exist_ok=True)
Path("ports/notes.txt").symlink_to("../original_code.json")
s["mappings"] = [mapping]
""")
    assert state["problem"]["code"] == "original_code_blocked" and "a link" in state["problem"]["detail"], state


def test_many_stray_files_still_fail_setup(client, tmp_path, monkeypatch):
    url, pkg = package(client, tmp_path, {"main.py": SCRIPT, "data.csv": DATA})
    steps = [entry(path="inputs/proj/main.py", runner="python_script")]
    assert client.put(url + "/original-code", json=spec(entrypoints=steps, mappings=[])).status_code == 201
    state = automate(client, url, monkeypatch, f"""
for i in range({original_code_agent.MAX_LEFT_OUT + 1}):
    Path(f"scratch{{i}}.txt").write_text("notes")
s["mappings"] = [mapping]
""")
    assert state["problem"]["code"] == "original_code_blocked" and "may not change it" in state["problem"]["detail"], state
