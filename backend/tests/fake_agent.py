"""Stand-in for a coding agent emitting Claude Code stream-json. Usage: fake_agent.py MODE (ok | slow | fail).

ok: implements every TODO(LLM): marker of analysis.R except the last one, adds R/helpers.R and install.R.
"""
import json
import re
import sys
import time
from pathlib import Path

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
if mode == "python-ok":
    Path("analysis.py").write_text(Path(__file__).with_name("scenario_analysis.py").read_text())
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "Installed the deterministic fixture analysis."})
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
    Path("analysis.py").write_text(Path(__file__).with_name("probe_analysis.py").read_text())
    Path("outputs").mkdir(exist_ok=True)
    Path("outputs/results.json").write_text(json.dumps({"results": [{"id": "T001", "value": 2.3149, "step": "A01"}]}))
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "Wrote the analysis."})
    sys.exit(0)
if mode == "fail":
    print("agent crashed", file=sys.stderr)
    sys.exit(2)
emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "I will implement the steps."},
                                                   {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "analysis.R"}}]}})
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "# Reproduction of: …"}]}})
if mode == "slow":
    time.sleep(60)
script = Path("analysis.R")
text = script.read_text()
markers = re.findall(r"^# TODO\(LLM\): implement \S+.*$", text, re.M)
for m in markers[:-1]:
    text = text.replace(m, "x <- read.csv('inputs/data.csv')  # implemented", 1)
script.write_text(text)
Path("R").mkdir(exist_ok=True)
Path("R/helpers.R").write_text("helper <- function() 1\n")
Path("install.R").write_text("install.packages('dplyr')\n")
emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2", "name": "Edit", "input": {"file_path": "analysis.R"}}]}})
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t2", "content": [{"type": "text", "text": "ok"}], "is_error": False}]}})
emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": "Rscript analysis.R"}}]}})
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t3", "content": "Error: R not installed", "is_error": True}]}})
emit({"type": "result", "subtype": "success", "is_error": False, "result": f"Implemented {len(markers) - 1} of {len(markers)} steps."})
