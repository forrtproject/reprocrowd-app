"""Starting data for both checks. Synthetic observations and scripts only."""
import os

import pytest

from reprocrowd import blinding, curation, data_sources, discovery, original_code_agent, original_code_run, scripts
from reprocrowd.extractions import Scope
from reprocrowd.package import Registry
from test_api import add_fulltexts
from test_automation import post, settle
from test_computational_revisions import automate
from test_original_code_e2e import cell, confined, py, report, verdict_of
from test_original_code_run import configure, run_job
from test_original_code_stage1 import entry, pkg_a, target

RAW = "code,x\n1,6\n2,9\n"
SWAPPED = "label,x\nred,9\nblue,6\n"
PREP = """from pathlib import Path
assert not Path("clean.csv").exists()
rows = Path("raw.csv").read_text().splitlines()[1:]
with open("clean.csv", "w") as out:
    print("label,x", file=out)
    for row in rows:
        k, x = row.split(",")
        print(("red" if k == "1" else "blue") + "," + x, file=out)
"""
ANALYSIS = """from pathlib import Path
with open("clean.csv") as data:
    x = next(line.split(",")[1] for line in data if line.startswith("red,"))
Path("res.csv").write_text("n\\n" + x)
"""


@pytest.mark.parametrize("both", [True, False])
def test_recreation_plan_prompt_and_report(client, pkg, tmp_path, both):
    package = Registry().get(pkg)
    url = f"/v1/packages/{pkg}"
    add_fulltexts(client, pkg)
    assert client.post(url + "/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"}).status_code == 201
    # Neither name identifies its role. The authors' processed copy is registered first.
    for file, text, note in [("a.csv", SWAPPED, "Processed scores"), ("b.csv", RAW, "Raw observations")]:
        if not both and file == "b.csv":
            continue
        path = tmp_path / file
        path.write_text(text)
        assert client.post(url + "/inputs", json={"path": str(path), "note": note}).status_code == 201
    assert client.post(url + "/targets", json=target("6", description="Red score", note="Synthetic score")).status_code == 201
    actions = curation.Curation(package, "actions")
    prompt = actions.render_prompt("ex-paper-tei", Scope(), instructions="", prompt=None)
    assert "least processed" in prompt and "preceding transform" in prompt and "raw observations" in prompt
    assert "red,9" not in prompt
    if both:
        assert prompt.index("Raw observations") < prompt.index("Processed scores")
    assert client.post(url + "/actions/runs", json={"extraction": "ex-paper-tei"}).status_code == 201
    assert client.put(url + "/script", json={"template": "python"}).status_code == 201
    source = "inputs/b.csv" if both else "inputs/a.csv"
    steps = blinding.BlindView(package).blind_plan()["steps"]
    assert steps[0]["inputs"] == [source]
    transform, analysis = steps[-3:-1]
    assert transform["inputs"] == [source] and transform["depends_on"] == ["L01"]
    assert not analysis["inputs"] and analysis["depends_on"] == ["A01"]
    if both:
        assert "least processed" in steps[0]["summary"]
        assert steps[1]["inputs"] == ["inputs/a.csv"] and "Also supplied" in steps[1]["summary"]
    editor = scripts.agent_prompt(package, scripts.current_template(package), allow_exec=False)
    assert "raw observations" in editor and "input suggestions can be misleading" in editor
    assert "# DATA_SOURCE:" in editor and "raw_unavailable" in editor and "# ASSUMPTION:" in editor
    assert "none of the file's values enter the calculation" in editor and "Declare any processed file" in editor
    assert "Do not compare the two datasets" in editor and "Do not run the analysis" in editor
    declaration = "raw | inputs/b.csv\n# DATA_SOURCE: unused | inputs/a.csv" if both else "processed | inputs/a.csv | raw_unavailable"
    package.path("analysis.py").write_text(f"""# DATA_SOURCE: {declaration}
import csv, json
from pathlib import Path
rows = csv.DictReader(open("{source}"))
x = next(int(r["x"]) for r in rows if r.get("code") == "1" or r.get("label") == "red")
Path("outputs").mkdir(exist_ok=True)
Path("outputs/results.json").write_text(json.dumps({{"results": [{{"id": "T001", "value": x}}]}}))
""")
    assert run_job(client, package, url)["status"] == "succeeded"
    assert package.read_json("outputs/results.json")["results"][0]["value"] == (6 if both else 9)
    report(client, url)
    html = package.path("report.html").read_text(encoding="utf-8")
    assert ("Starts from the raw data." if both else "The raw observations were unavailable.") in html
    if both:
        # A missing or contradicted declaration cannot establish a raw-only start.
        script = package.path("analysis.py")
        mixed = script.read_text().replace('Path("outputs").mkdir', 'x += int(next(csv.DictReader(open("inputs/a.csv")))["x"])\nPath("outputs").mkdir')
        for code in (mixed.replace("# DATA_SOURCE: unused | inputs/a.csv", ""), mixed):
            script.write_text(code)
            assert run_job(client, package, url)["status"] == "succeeded"
            assert package.read_json("outputs/results.json")["results"][0]["value"] == 15
            report(client, url)
            html = package.path("report.html").read_text(encoding="utf-8")
            assert "The starting data could not be established" in html and "Starts from the raw data." not in html


@pytest.mark.skipif(os.name == "nt", reason="Windows disallows pipes in filenames")
def test_source_declarations_preserve_pipes_in_paths(client, pkg, tmp_path):
    package = Registry().get(pkg)
    for name in ("rows|1.csv", "groups | 2.csv"):
        path = tmp_path / name
        path.write_text(RAW)
        assert client.post(f"/v1/packages/{pkg}/inputs", json={"path": str(path)}).status_code == 201
    script = package.path("analysis.py")
    script.write_text("# DATA_SOURCE: raw | inputs/rows|1.csv\n"
                      "# DATA_SOURCE: processed | inputs/groups | 2.csv | manual_coding\n")
    kinds, reasons = data_sources._declarations(package, "analysis.py")
    assert kinds == {"raw", "processed"}
    assert reasons == {"The analysis needed the authors’ manual coding."}


def test_independent_inputs_keep_separate_load_steps(client, pkg, tmp_path):
    package = Registry().get(pkg)
    url = f"/v1/packages/{pkg}"
    for name in ("left.csv", "right.csv"):
        path = tmp_path / name
        path.write_text(RAW)
        assert client.post(url + "/inputs", json={"path": str(path)}).status_code == 201
        action = {"kind": "transform", "summary": "Score rows", "unreferenced": True,
                  "note": "Scoring", "inputs": [f"in-{name}"]}
        assert client.post(url + "/actions", json=action).status_code == 201
    steps = scripts.resolve_plan(package).steps
    assert [s.depends_on for s in steps if s.kind == "transform"] == [["L01"], ["L02"]]
    assert client.patch(url + "/actions/A01", json={"inputs": []}).status_code == 200
    first, other, unnamed = scripts.resolve_plan(package).steps[:3]
    assert first.inputs == ["inputs/right.csv"] and other.inputs == ["inputs/left.csv"]
    assert unnamed.depends_on == [first.id]
    assert "least processed" in other.summary
    assert client.patch(url + "/actions/A02", json={"inputs": []}).status_code == 200
    steps = scripts.resolve_plan(package).steps
    loads = [s for s in steps if s.kind == "load"]
    assert len(loads) == 1 and "least processed" in loads[0].summary
    assert loads[0].inputs == ["inputs/left.csv", "inputs/right.csv"]
    assert steps[1].depends_on == [loads[0].id]


def test_preparation_supersedes_shipped_file_in_both_repeats(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {
        "a.py": ANALYSIS, "z.py": PREP, "raw.csv": RAW, "clean.csv": SWAPPED,
    }, targets=[target("6")], entrypoints=[py(), py("z.py", id="E02")], mappings=[cell()])
    spec = pkg_a.read_json("original_code.json")
    assert spec["entrypoints"][0]["depends_on"] == ["E02"]
    assert spec["quarantine_preexisting"] == ["inputs/proj/clean.csv"]
    assert not spec["mappings"][0]["uses_shipped_intermediate"]
    job = run_job(confined, pkg_a, url, runs=2)
    assert job["status"] == "succeeded", job
    assert [e["id"] for e in job["result"]["entrypoints"]] == ["E02", "E01"]
    assert job["result"]["claim_determinism"]["status"] == "identical"
    assert pkg_a.path("inputs/proj/clean.csv").read_text() == SWAPPED
    assert verdict_of(confined, url)["package_status"] == "reproduced_original"
    report(confined, url)
    assert "Starts from the raw data." in pkg_a.path("report.html").read_text(encoding="utf-8")


def test_in_place_preparation_runs_first_and_keeps_its_input(confined, pkg_a, tmp_path):
    prepare = """from pathlib import Path
data = Path("raw.csv")
rows = data.read_text()
assert "red,9" in rows
data.write_text(rows.replace("red,9", "red,6"))
"""
    url, _ = configure(confined, pkg_a, tmp_path, {
        "a.py": ANALYSIS.replace("clean.csv", "raw.csv"), "z.py": prepare, "raw.csv": SWAPPED,
    }, targets=[target("6")], entrypoints=[py(), py("z.py", id="E02")], mappings=[cell()])
    spec = pkg_a.read_json("original_code.json")
    assert [e["depends_on"] for e in spec["entrypoints"]] == [["E02"], []]
    assert not spec["quarantine_preexisting"]
    job = run_job(confined, pkg_a, url, runs=2)
    assert job["status"] == "succeeded", job
    assert [e["id"] for e in job["result"]["entrypoints"]] == ["E02", "E01"]
    assert job["result"]["claim_determinism"]["status"] == "identical"
    assert verdict_of(confined, url)["claims"][0]["status"] == "verified"
    assert pkg_a.path("inputs/proj/raw.csv").read_text() == SWAPPED


@pytest.mark.parametrize("name,processed", [("raw.csv", False), ("processed.csv", True)])
def test_in_place_analysis_reports_its_starting_data(confined, pkg_a, tmp_path, name, processed):
    script = f"""from pathlib import Path
data = Path("{name}")
data.write_text(data.read_text().split("\\n", 1)[1])
first = data.read_text().splitlines()[0].split(",")[1]
Path("res.csv").write_text("n\\n" + first)
"""
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": script, name: RAW},
                       targets=[target("6")], mappings=[cell(uses_shipped_intermediate=True)])
    spec = pkg_a.read_json("original_code.json")
    assert spec["mappings"][0]["uses_shipped_intermediate"] is processed
    assert not spec["entrypoints"][0]["depends_on"] and not spec["quarantine_preexisting"]
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    report(confined, url)
    html = pkg_a.path("report.html").read_text(encoding="utf-8")
    assert ("Starts from the authors’ processed data." if processed else "Starts from the raw data.") in html


@pytest.mark.parametrize("both", [True, False])
def test_shipped_file_disclosed_with_or_without_raw_data(confined, pkg_a, tmp_path, both):
    tree = {"a.py": ANALYSIS, "clean.csv": SWAPPED}
    if both:
        tree["raw.csv"] = RAW
    url, _ = configure(confined, pkg_a, tmp_path, tree, targets=[target("9")], mappings=[cell()])
    assert pkg_a.read_json("original_code.json")["mappings"][0]["uses_shipped_intermediate"]
    prompt = original_code_agent.agent_prompt(pkg_a, allow_install=False)
    assert '"uses_shipped_intermediate": true' in prompt and "freshly generated files" in prompt
    job = run_job(confined, pkg_a, url, runs=2)
    assert job["status"] == "succeeded", job
    assert verdict_of(confined, url)["package_status"] == "reproduced_original"
    report(confined, url)
    assert "No shared script rebuilt the file" in pkg_a.path("report.html").read_text(encoding="utf-8")


def test_only_consumers_of_processed_data_are_marked(client, pkg_a, tmp_path):
    configure(client, pkg_a, tmp_path, {"a.R": 'readxl::read_excel("scored.xlsx")', "b.R": 'read.csv("raw.csv")',
        "raw.csv": RAW, "scored.xlsx": b"synthetic"}, targets=[target("6"), target("9")],
        entrypoints=[entry(), entry(id="E02", path="b.R")], mappings=[cell(), cell("T002", entrypoint="E02")])
    assert [m["uses_shipped_intermediate"] for m in pkg_a.read_json("original_code.json")["mappings"]] == [True, False]


def test_unattended_setup_recovers_the_missing_producer(confined, pkg_a, tmp_path):
    # The saved setup names only the analysis. It must not be allowed to use the shipped copy.
    url, _ = configure(confined, pkg_a, tmp_path, {
        "a.py": ANALYSIS, "z.py": PREP, "raw.csv": RAW, "clean.csv": SWAPPED,
    }, targets=[target("6")], entrypoints=[py()], mappings=[cell()])
    post(confined, url, action="start", allow_execution=True)
    state = settle(confined, url)
    assert state["status"] == "completed" and state["outcome"]["package_status"] == "reproduced_original", state
    spec = pkg_a.read_json("original_code.json")
    assert spec["entrypoints"][0]["depends_on"] == ["E02"]
    assert not spec["mappings"][0]["uses_shipped_intermediate"]
    assert "Starts from the raw data." in pkg_a.path("report.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("reason", ["missing", "failed", "unchanged", "timeout"])
def test_unavailable_preparation_uses_supplied_data_and_counts_failure(confined, pkg_a, tmp_path, monkeypatch, reason):
    # A broken producer leaves a plausible, but unusable, partial file in its workspace.
    tree = {"a.py": ANALYSIS, "z.py": PREP + "raise RuntimeError('incomplete')\n", "clean.csv": SWAPPED}
    if reason != "missing":
        tree["raw.csv"] = RAW
    url, _ = configure(confined, pkg_a, tmp_path, tree, targets=[target("9")],
                       entrypoints=[py(), py("z.py", id="E02")], mappings=[cell()])
    before = pkg_a.read_json("original_code.json")
    assert bool(before["quarantine_preexisting"]) == (reason != "missing")
    if reason == "timeout":
        run = original_code_run._run_step

        def timeout(ctx, cmd, argv, env, log_path, scratch):
            if log_path.name.endswith("_E02.log"):
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text("Starting preparation")
                return 1, "timeout"
            return run(ctx, cmd, argv, env, log_path, scratch)

        monkeypatch.setattr(original_code_run, "_run_step", timeout)
    # Exercise both the full setup budget and an assistant with no further changes.
    change = 's["entrypoints"][1]["args"].append("retry")' if reason == "failed" else ""
    state = automate(confined, url, monkeypatch, change)
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    spec = pkg_a.read_json("original_code.json")
    assert not spec["quarantine_preexisting"] and spec["mappings"][0]["uses_shipped_intermediate"]
    jobs = [j for j in confined.get(url + "/jobs").json() if j["type"] == "run"]
    assert len(jobs) == {"missing": 1, "failed": 5, "unchanged": 2, "timeout": 2}[reason]
    if reason != "missing":
        assert jobs[0]["status"] == "failed"
        assert spec["preparation"]["E02"]["failed_run"] == jobs[-2]["id"]
    assert "clean.csv" in jobs[-1]["result"]["staged_sha256"]
    runs = pkg_a.read_json(jobs[-1]["result"]["attempt_file"])["runs"]
    assert len(runs) == 2
    assert all([e["status"] for e in r["entrypoints"]] == ["blocked", "succeeded"] for r in runs)
    verdict = verdict_of(confined, url)
    assert verdict["failed_required_scripts"] == 1 and verdict["required_scripts"] == 2
    assert verdict["claims"][0]["status"] == "verified" and verdict["package_status"] == "partial_reproduction"
    html = pkg_a.path("report.html").read_text(encoding="utf-8")
    assert "Starts from the authors’ processed data." in html
    assert ("preparation script was missing" if reason == "missing" else "The preparation script failed.") in html


def test_retry_with_partial_supplied_files_skips_consumer(confined, pkg_a, tmp_path, monkeypatch):
    prepare = PREP + 'Path("extra.csv").write_text("x")\nraise RuntimeError("incomplete")\n'
    analysis = ANALYSIS + 'Path("extra.csv").read_text()\n'
    url, _ = configure(confined, pkg_a, tmp_path, {
        "a.py": analysis, "z.py": prepare, "raw.csv": RAW, "clean.csv": SWAPPED,
    }, entrypoints=[py(), py("z.py", id="E02")], mappings=[cell()])
    state = automate(confined, url, monkeypatch, "")
    assert any("only if they include every file it needs" in w for w in state["warnings"]), state
    assert not pkg_a.read_json("original_code.json")["preparation"]["E02"]["supplied_to"]
    jobs = [j for j in confined.get(url + "/jobs").json() if j["type"] == "run"]
    assert len(jobs) == 2
    consumer = jobs[-1]["result"]["entrypoints"][-1]
    assert (consumer["id"], consumer["status"], consumer["blocker_code"]) == ("E01", "skipped", "entrypoint_failed")


def test_disabling_preparation_restores_only_inferred_exclusions(client, pkg_a, tmp_path):
    manual = "inputs/proj/other.csv"
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": ANALYSIS.replace("clean.csv", "x.csv"),
        "z.py": PREP.replace("clean.csv", "x.csv"), "raw.csv": RAW, "x.csv": SWAPPED, "other.csv": RAW},
        entrypoints=[py(), py("z.py", id="E02")], quarantine_preexisting=[manual])
    spec = pkg_a.read_json("original_code.json")
    assert spec["quarantine_preexisting"] == [manual, "inputs/proj/x.csv"]
    spec["entrypoints"][1]["enabled"] = False
    spec["preparation"]["E02"]["quarantined"].append(manual)  # client cannot authorize its removal
    result = client.put(url + "/original-code", json=spec)
    assert result.status_code == 200, result.text
    saved = result.json()
    assert saved["quarantine_preexisting"] == [manual] and not saved["entrypoints"][0]["depends_on"]
    assert saved["mappings"][0]["uses_shipped_intermediate"]


def test_explicit_quarantine_of_an_intermediate_is_preserved(client, pkg_a, tmp_path):
    manual = ["inputs/proj/clean.csv"]
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": ANALYSIS, "z.py": PREP, "clean.csv": SWAPPED},
                       entrypoints=[py(), py("z.py", id="E02")], quarantine_preexisting=manual)
    spec = pkg_a.read_json("original_code.json")
    assert not spec["preparation"]["E02"]["quarantined"] and not spec["preparation"]["E02"]["supplied_to"]
    spec["entrypoints"][1]["enabled"] = False
    result = client.put(url + "/original-code", json=spec)
    assert result.status_code == 200 and result.json()["quarantine_preexisting"] == manual


def test_explicit_order_wins_over_a_cyclic_inference(client, pkg_a, tmp_path):
    configure(client, pkg_a, tmp_path, {"a.py": ANALYSIS, "z.py": PREP, "raw.csv": RAW, "clean.csv": SWAPPED},
              entrypoints=[py(), py("z.py", id="E02", depends_on=["E01"])])
    spec = pkg_a.read_json("original_code.json")
    assert [e["depends_on"] for e in spec["entrypoints"]] == [[], ["E01"]]
    assert not spec["quarantine_preexisting"]


def test_literal_directory_changes_and_path_variables(client, pkg_a, tmp_path):
    configure(client, pkg_a, tmp_path, {
        "a.R": 'read.csv("first.csv")\nsetwd("data")\nread.csv("clean.csv")',
        "prepare.py": 'from pathlib import Path\nimport os\nos.chdir("data")\nraw = Path("raw.csv")\n'
                      'clean = Path("clean.csv")\nclean.write_text(raw.read_text())',
        "study/data/raw.csv": RAW, "study/data/clean.csv": SWAPPED, "study/first.csv": RAW,
    }, entrypoints=[entry(working_dir="study"), py("prepare.py", id="E02", working_dir="study")])
    assert discovery.data_paths(pkg_a, "inputs/proj/a.R", "study")[0] == {"study/first.csv", "study/data/clean.csv"}
    spec = pkg_a.read_json("original_code.json")
    assert spec["quarantine_preexisting"] == ["inputs/proj/study/data/clean.csv"]
    assert spec["entrypoints"][0]["depends_on"] == ["E02"]


@pytest.mark.parametrize("body", [
    "def write(dst):\n    dst.write_text('x')",
    "def write():\n    dst: Path = Path('elsewhere.csv')\n    dst.write_text('x')",
    "for dst in files:\n    dst.write_text('x')",
    "dst.write_text('x')\ndst = other",
])
def test_ambiguous_path_bindings_leave_supplied_data_available(client, pkg_a, tmp_path, body):
    prepare = "from pathlib import Path\ndst = Path('clean.csv')\n" + body
    configure(client, pkg_a, tmp_path, {"a.py": ANALYSIS, "z.py": prepare, "clean.csv": SWAPPED},
              entrypoints=[py(), py("z.py", id="E02")])
    spec = pkg_a.read_json("original_code.json")
    assert not spec["entrypoints"][0]["depends_on"]
    assert not spec["quarantine_preexisting"]


def test_ambiguous_notes_do_not_determine_origin():
    assert data_sources.source_kind("Raw, not processed") == "unknown"
    assert data_sources.source_kind("Raw observations before cleaning") == "unknown"
    assert data_sources.source_kind("Cleaned from raw inputs") == "unknown"
