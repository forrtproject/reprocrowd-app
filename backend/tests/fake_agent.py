"""Stand-in for a coding agent emitting Claude Code stream-json. Usage: fake_agent.py MODE (ok | slow | fail).

ok: implements every TODO(LLM): marker of the workflow except the last one, and adds a helper and the dependency file: in R's
_targets.R (R/helpers.R, install.R), otherwise in the Snakefile (scripts/helpers.py, requirements.txt).
"""
import json
import re
import sys
import time
from pathlib import Path

from fake_snakemake import implement, snakefile

mode = sys.argv[1]
prompt = sys.stdin.read()


def emit(ev):
    print(json.dumps(ev), flush=True)


emit({"type": "system", "subtype": "init", "model": "fake-agent-1", "tools": ["Read", "Edit"]})
if mode == "python-ok" and "original_code.json" in prompt and "repairs.json" in prompt:
    from fake_computational import assist

    assist(prompt)
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "Set up the computational check."})
    sys.exit(0)
def analysis(code):
    """The fixture analysis as the generated Snakefile's results step, or as the whole Snakefile once that is implemented."""
    master = Path("Snakefile")
    text = master.read_text() if master.is_file() else ""
    master.write_text(implement(text, {"OUT": code}) if "# TODO(LLM): implement OUT" in text else snakefile(code))


if mode == "python-ok":
    analysis(Path(__file__).with_name("scenario_analysis.py").read_text())
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "Installed the deterministic fixture analysis."})
    sys.exit(0)
if mode in ("targets-ok", "targets-fix"):
    # The scenario's analysis in R's targets pipeline. targets-fix: A01 fails until the correction turn.
    text = Path("_targets.R").read_text()
    broken = mode == "targets-fix" and "jobs/blind/correction.txt" not in prompt
    text = text.replace("# TODO(LLM): load the other required packages with library()\n", "")
    text = re.sub(r"# TODO\(LLM\): implement L01\n\n    NULL", "read.csv('inputs/data.csv')", text)
    text = re.sub(r"# TODO\(LLM\): implement A01\n\n    NULL", ("stop('no such column')" if broken else "aggregate(rt ~ group, l01, mean)"), text)
    if not broken:
        text = text.replace("stop('no such column')", "aggregate(rt ~ group, l01, mean)")
    text = re.sub(r"# TODO\(LLM\): implement A02\n\n    NULL", "list(a = a01$rt[1], d = a01$rt[1] - a01$rt[2], groups = a01$group, m = a01$rt)", text)
    # The plan is a flat list: the agent wires the steps in the pipeline (`needs`), as its prompt asks.
    text = text.replace('run_step("A01", needs = list()', 'run_step("A01", needs = list(L01 = l01)')
    text = text.replace('run_step("A02", needs = list()', 'run_step("A02", needs = list(A01 = a01)')
    text = re.sub(r"# TODO\(LLM\): implement OUT.*\n    results <- list\(\)", """results <- list(
      list(id = "T001", value = a02$a, step = "A02"), list(id = "T002", value = sum(a02$d), step = "a02"),
      list(id = "T003", table = if (length(a02$m)) c(list(list("Group", "M")), Map(list, a02$groups, a02$m, USE.NAMES = FALSE)), step = "A02"))""", text)
    Path("_targets.R").write_text(text)
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "Implemented the pipeline."})
    sys.exit(0)
if mode == "probe":
    # A blinded first attempt: record what the agent could open, write an analysis, and write results without a run.
    def readable(name):
        try:
            return bool(Path(name).read_bytes())
        except OSError:
            return False
    Path("probe.json").write_text(json.dumps({n: readable(n) for n in ("results_schema.json", "targets.json", "comparison.json",
                                                                         "jobs/blind/targets.json", "jobs/blind/paper.md")}))
    analysis(Path(__file__).with_name("probe_analysis.py").read_text())
    Path("outputs").mkdir(exist_ok=True)
    Path("outputs/results.json").write_text(json.dumps({"results": [{"id": "T001", "value": 2.3149, "step": "A01"}]}))
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "Wrote the analysis."})
    sys.exit(0)
if mode == "fail":
    print("agent crashed", file=sys.stderr)
    sys.exit(2)
script = Path("_targets.R") if Path("_targets.R").is_file() else Path("Snakefile")  # whichever workflow the package has
r = script.suffix == ".R"
emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "I will implement the steps."},
                                                   {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": script.name}}]}})
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "# Reproduction of: …"}]}})
if mode == "slow":
    time.sleep(60)
text = script.read_text()
markers = re.findall(r"# TODO\(LLM\): implement (\S+)", text)
if r:
    for m in markers[:-1]:
        text = re.sub(rf"# TODO\(LLM\): implement {m}\b.*", "x <- read.csv('inputs/data.csv')  # implemented", text, count=1)
    script.write_text(text)
    Path("R").mkdir(exist_ok=True)
    Path("R/helpers.R").write_text("helper <- function() 1\n")
    Path("install.R").write_text("install.packages('dplyr')\n")
else:
    script.write_text(implement(text, {m: "x = open('inputs/data.csv').read()  # implemented" for m in markers[:-1]}, default=None))
    Path("scripts").mkdir(exist_ok=True)
    Path("scripts/helpers.py").write_text("def helper():\n    return 1\n")
    Path("requirements.txt").write_text("pandas\n")
command, missing = ("Rscript -e 'targets::tar_make()'", "Error: R not installed") if r else ("snakemake --cores 1", "snakemake: command not found")
emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2", "name": "Edit", "input": {"file_path": script.name}}]}})
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t2", "content": [{"type": "text", "text": "ok"}], "is_error": False}]}})
emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": command}}]}})
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t3", "content": missing, "is_error": True}]}})
emit({"type": "result", "subtype": "success", "is_error": False, "result": f"Implemented {len(markers) - 1} of {len(markers)} steps."})
