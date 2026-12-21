"""Offline regression tests for changes spanning multiple Computational setup calls."""
import sys

import pytest

from reprocrowd import discovery, original_code, original_code_agent, repairs, sandbox
from reprocrowd.config import AgentProfile, settings
from reprocrowd.errors import ApiError
from reprocrowd.package import Package, Registry
from test_automation import client, job_types, post, settle
from test_computational_automation import package
from test_original_code_stage1 import FakeProbe, entry, spec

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


@pytest.mark.parametrize("mode", ["rejected-spec", "rationale", "case", "pending"])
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
        return
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    assert ep.port_approved_by == repairs.AI_ATTESTER
    assert (ep.port_rationale == "clarified rationale") == (mode in ("rejected-spec", "rationale"))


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
