"""Offline agent for the synthetic group-means fixture."""
import json
import re
import sys
from pathlib import Path

from fake_snakemake import snakefile

mode = sys.argv[1]
prompt = sys.stdin.read()
master = Path("Snakefile")
script = Path(__file__).with_name("scenario_analysis.py").read_text()
reversed_order = script.replace('means["A"] - means["B"]', 'means["B"] - means["A"]')
alternate = script.replace('row["rt"]', 'row["other"]')
if "# RC_REVISION:" not in prompt:
    assert "first, blinded attempt" in prompt
    master.write_text(snakefile(reversed_order if mode in ("local", "declared", "coincidence", "regression") else alternate))
else:
    assert "Bash" not in str(sys.argv) and "Welch" in prompt and "back-solve" in prompt
    assert "Computed group means" in Path(re.search(r"previous run log (jobs/\S+)\.", prompt)[1]).read_text()
    assert "Compute group means" in Path("extractions/ex-scenario-jats.json").read_text()
    if mode == "editor_failure":
        raise SystemExit(1)
    history = json.loads(Path("attempts.json").read_text())["attempts"]
    assert history[0]["frozen"]
    rows = json.loads(Path("comparison.json").read_text())["rows"]
    assert all(r["expected_text"] and r["reproduced_text"] for r in rows[:2]) and rows[2]["cells"]
    pending = [r["target"] for r in rows if r["status"] == "deviation"]
    if mode == "regression" and len(history) > 1:
        assert prompt.startswith("The previous analysis failed.") and "historical context" in prompt
        assert history[-1]["outcome"]["run_status"] == "run_failed"
        assert pending == ["T002"] and "Step error: T002" in prompt
    else:
        assert json.dumps(pending) in prompt and pending
    change = {"basis": "ambiguity", "note": "The input has two measures. Only rt has the reported units.",
              "targets": ["T001", "T002", "T003"], "refs": [{"extraction": "ex-scenario-jats", "id": "sec2.p1.s1"}]}
    if mode == "regression":
        change.update(basis="correction", targets=pending, note="Compute the group difference in the reported order.")
        if len(history) == 1:
            script = script.replace('"value": means["A"] - means["B"]', '"value": None, "note": "STEP_ERROR: failed contrast"')
    elif mode in ("local", "declared", "coincidence") or len(history) > 1:
        assert pending == ["T002"]
        change.update(basis="correction", targets=pending, note="The reported contrast names A first. Reverse the subtraction.")
        if mode in ("declared", "coincidence"):
            script += "\nreference = 512.400\n"
            if mode == "declared":
                change["targets"].append("T003")  # same value as T001, which is not declared
    elif mode in ("two", "retry", "late"):
        script = reversed_order
        change["targets"] = ["T001", "T003"]
    elif mode == "same":
        script = alternate.replace("mean(values)", "sum(values) / len(values)")
        change.update(basis="departure", note="Explicit aggregation instead of the stated estimator.")
    elif mode == "literal":
        change["targets"] = ["T002"]  # T001 deviates but is not declared
        script = script.replace('means["A"],', '512.400,')
    elif mode == "todo":
        script += "\n# TODO(LLM): implement remaining steps\n"
    elif mode == "unknown":
        change["targets"] = ["T999"]
    elif mode == "uncited":
        change["refs"] = []
    script = master.read_text() if mode == "noop" else snakefile(script)  # noop: the Snakefile stays as it is
    missing = (mode == "missing" or (mode == "late" and len(history) > 1)
               or (mode == "retry" and "A revision needs one RC_REVISION" not in prompt))
    if not missing:
        script += "\n# RC_REVISION: " + json.dumps({"rationale": change["note"], "changes": [change]}) + "\n"
    master.write_text(script)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "Done."}))
