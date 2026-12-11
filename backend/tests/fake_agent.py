"""Stand-in for a coding agent emitting Claude Code stream-json. Usage: fake_agent.py MODE (ok | steady | slow | fail | limit).

steady: behaves like ok after working for 2 s (long enough for a window polling every 1.5 s to see it run).

limit: behaves like ok unless the file named by env FAKE_LIMIT_FILE exists; then it reports the usage limit
(result "Claude AI usage limit reached|<epoch of env FAKE_RESET, default now+120>"; FAKE_RESET=none: no reset time) and
exits 1. FAKE_SLOW_CLAIMS (env, comma-separated claim ids): a limited agent naming claims/<id> of one of them sleeps 60 s
first (as slow does), so it is still running when another reports the limit.
FAKE_WAIT (env, seconds): every agent waits that long before it starts (a run still in its agent a moment later).
ok: implements every TODO(LLM): marker of analysis.R except the last one, adds R/helpers.R and install.R. In claims
mode (the prompt lists claims/<id> files to implement), it implements the files the prompt names instead: each claim
file records its evidence values (the expected values from results_schema.json, so the claim reproduces).
FAKE_FAIL_CLAIMS (env, comma-separated claim ids): in claims mode, a prompt naming claims/<id> of one of them fails
(exit 2, nothing changed), as the fail mode does.
FAKE_BREAK_CLAIMS (env, likewise): the agent implements such a claim's file but leaves it raising, so its run fails.
FAKE_TOUCH_PREPARE_CLAIMS (env, likewise): the agent implements such a claim's file and also edits the preparation file
(prepare.py / prepare.R), which it must not do once the preparation is implemented.
FAKE_OUTPUTS_CLAIMS (env, likewise): the agent implements such a claim's file and, as an agent that runs its code does,
changes outputs/: rewrites outputs/results.json (when there is one) and writes outputs/agent-<id>.txt.
FAKE_FIGURE_CLAIMS (env, likewise): such a claim's code, when it runs, writes outputs/fig_<id>.png holding the run's env
FAKE_FIGURE (default "v1"), as a claim that plots does.
FAKE_RPLOTS_CLAIMS (env, likewise): the agent implements such a claim's file and, as an R agent that runs its code and
plots does, leaves Rplots.pdf, .RData and .Rhistory at the package root.
"""
import json
import os
import re
import sys
import time
from pathlib import Path

mode = sys.argv[1]
prompt = sys.stdin.read()
limit_file = os.environ.get("FAKE_LIMIT_FILE")
limited = mode == "limit" and bool(limit_file) and Path(limit_file).exists()
if mode == "limit":
    mode = "ok"


def emit(ev):
    print(json.dumps(ev), flush=True)


emit({"type": "system", "subtype": "init", "model": "fake-agent-1", "tools": ["Read", "Edit"]})
if mode == "fail":
    print("agent crashed", file=sys.stderr)
    sys.exit(2)
emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "I will implement the steps."},
                                                   {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "analysis.R"}}]}})
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "# Reproduction of: …"}]}})
time.sleep(float(os.environ.get("FAKE_WAIT") or 0))
if mode == "steady":
    time.sleep(2)
    mode = "ok"
TODO = re.compile(r"^(\s*)# TODO\(LLM\):.*$", re.M)
named = re.findall(r"^\s+- (\S+?)(?: \(claim \w+\))?: implement", prompt, re.M)
claim_set = lambda var: {c.strip() for c in os.environ.get(var, "").split(",") if c.strip()}
if limited:
    if any(Path(f).stem in claim_set("FAKE_SLOW_CLAIMS") for f in named if f.startswith("claims/")):
        time.sleep(60)
    reset = os.environ.get("FAKE_RESET") or str(int(time.time()) + 120)
    emit({"type": "result", "subtype": "success", "is_error": True,
          "result": "Claude AI usage limit reached" + ("" if reset == "none" else f"|{reset}")})
    sys.exit(1)
if mode == "slow":
    time.sleep(60)
fail_claims, break_claims, touch_claims = claim_set("FAKE_FAIL_CLAIMS"), claim_set("FAKE_BREAK_CLAIMS"), claim_set("FAKE_TOUCH_PREPARE_CLAIMS")
outputs_claims = claim_set("FAKE_OUTPUTS_CLAIMS")
figure_claims, rplots_claims = claim_set("FAKE_FIGURE_CLAIMS"), claim_set("FAKE_RPLOTS_CLAIMS")
if any(Path(f).stem in fail_claims for f in named if f.startswith("claims/")):
    print("agent crashed on a listed claim", file=sys.stderr)
    sys.exit(2)
if any(f.startswith("claims/") for f in named):
    expected = {t["id"]: t.get("expected") for t in json.loads(Path("results_schema.json").read_text())["results"]}
    for f in named:
        path = Path(f)
        text = TODO.sub(r"\1# implemented", path.read_text())
        if f.startswith("claims/"):
            calls = re.findall(r'^#\s+record\("([^"]+)", \.\.\., "([^"]+)"\)', text, re.M)
            none = "None" if f.endswith(".py") else "NULL"
            lit = lambda v: none if v is None else json.dumps(v)
            text += "# ASSUMPTION: the fake agent takes the reported values\n" + "".join(
                f"record({json.dumps(t)}, {lit(expected.get(t))}, {json.dumps(st)})\n" for t, st in calls)
            if path.stem in break_claims:
                text += 'raise RuntimeError("broken claim")\n' if f.endswith(".py") else 'stop("broken claim")\n'
            if path.stem in touch_claims:
                for prep in (Path("prepare.py"), Path("prepare.R")):
                    if prep.exists():
                        prep.write_text(prep.read_text() + "# edited by the claim's agent\n")
            if path.stem in outputs_claims:
                out = Path("outputs")
                out.mkdir(exist_ok=True)
                if (out / "results.json").exists():
                    (out / "results.json").write_text(json.dumps(json.loads((out / "results.json").read_text()), indent=4) + "\n")
                (out / f"agent-{path.stem}.txt").write_text("written while testing the claim\n")
            if path.stem in figure_claims and f.endswith(".py"):
                text += ("import os as _os, pathlib as _pl\n_pl.Path('outputs').mkdir(exist_ok=True)\n"
                         f"_pl.Path('outputs/fig_{path.stem}.png').write_text(_os.environ.get('FAKE_FIGURE', 'v1'))\n")
            if path.stem in rplots_claims:
                for junk in ("Rplots.pdf", ".RData", ".Rhistory"):
                    Path(junk).write_text("R session leftovers\n")
        path.write_text(text)
    emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2", "name": "Edit", "input": {"file_path": named[-1]}}]}})
    emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t2", "content": "ok", "is_error": False}]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "result": f"Implemented {', '.join(named)}."})
    sys.exit(0)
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
