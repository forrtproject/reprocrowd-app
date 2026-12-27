"""Offline editing agent. Inspect the correction job from inside its actual file boundary."""
from pathlib import Path
import json
import re
import sys

from fake_snakemake import snakefile

mode = sys.argv[1]
literal_retry = mode in ("retry_literal", "refuse_again", "retry_broken")
prompt = sys.stdin.read()
script = Path(__file__).with_name("scenario_analysis.py").read_text()
feedback = "jobs/blind/correction.txt"
if mode == "mixed":
    script = """
import csv, json
from pathlib import Path
from statistics import mean
with open("inputs/data.csv") as f:
    rows = list(csv.DictReader(f))
scores = mean(float(row["score"]) for row in rows)
count = sum(int(row["part"]) for row in rows)
word = "".join(row["word"] for row in rows)
rates = [float(row["rate"]) for row in rows]
path = Path("outputs/results.json")
path.parent.mkdir(exist_ok=True)
"""
if "# RC_REVISION:" in prompt and (literal_retry or mode in ("recover", "twice", "never", "no_fix", "editor_failed", "persistent", "invalid")):
    history = json.loads(Path("attempts.json").read_text())["attempts"]
    assert history[0]["frozen"] and not history[-1]["outcome"]["statuses"]
    assert "Bash" not in str(sys.argv) and prompt.startswith("The previous analysis failed.")
    assert "no comparison for this run" in prompt and "Read ALL rows" not in prompt
    assert not Path("report.html").exists() and not Path("comparison.json").exists()
    assert "512.4" in Path("results_schema.json").read_text()  # unblinded even without a comparison
    log = Path("jobs") / history[-1]["outcome"]["run_job"] / "stdout.log"
    if "unavailable or changed" in prompt:
        assert not log.exists()
    else:
        assert log.is_file() and log.as_posix() in prompt
    if literal_retry or mode in ("recover", "twice", "never", "no_fix"):
        if log.exists():
            assert "failed calculation" in log.read_text()
        problems = log.with_name("problems.json")
        assert problems.as_posix() in prompt and "Step error: T001" in prompt
        assert json.loads(problems.read_text())[0]["step"] == ["T001"]
    if literal_retry:
        if mode == "refuse_again" or "literal expected value for T002" not in prompt:
            # T002 is outside the proposed change. Without a comparison it cannot count as already matched.
            script += "\nreference = 14.3\n"
        else:
            assert "reference =" not in Path("Snakefile").read_text()
            script += "\n# version 14.3\n"
            if mode == "retry_broken":
                script += "raise RuntimeError('failed diagnostic')\n"
    if mode == "editor_failed":
        assert "partial edit" in Path("Snakefile").read_text()
    if mode == "never" or (mode == "twice" and len(history) == 1):
        script = Path("Snakefile").read_text() + f"\nprint('attempt {len(history)}')\n"
    else:
        script = snakefile(script)
    if mode != "no_fix":
        change = {"basis": "correction", "targets": ["T001"], "note": "Compute the group mean directly from the rows."}
        script += "\n# RC_REVISION: " + json.dumps({"rationale": change["note"], "changes": [change]}) + "\n"
        Path("Snakefile").write_text(script)
    script = None
elif feedback in prompt:
    assert "Bash" not in str(sys.argv)
    for name in ("outputs/results.json", "comparison.json", "results_schema.json", "attempts.json", "evidence/execution.json"):
        try:
            assert not Path(name).read_bytes(), name
        except OSError:
            pass
    contents = [prompt, Path(feedback).read_text(encoding="utf-8")]
    for path in Path(".").rglob("*"):
        try:
            if path.is_file() and path.name != "planted_leak.txt":  # a leak a test plants on purpose, recorded by blinding
                contents.append(path.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            pass
    for secret in ("512.4", "498.1", "14.3", "MATCH_STATUS_CANARY", '"status": "deviation"', '"status": "match"'):
        assert not any(secret in text for text in contents), secret
    if mode == "mixed":
        assert not any("northpine" in text or "0.03757" in text or re.search(r"\b73\b", text) for text in contents)
        assert "No value: T003" in contents[1] and "KeyError: T003" in contents[1]
        assert "Run log: ValueError" in contents[1]
        script += """
values = [scores, count, word, mean(rates)]
path.write_text(json.dumps({"results": [{"id": f"T{i:03}", "value": v} for i, v in enumerate(values, 1)]}))
"""
    if mode == "null":
        assert "No value: T001" in contents[1]
        assert "Read the plots" not in contents[1] and "plot code unclear" not in contents[1]
    if mode == "fail":
        assert "NameError" in contents[1] and "session_state" in contents[1] and "not_a_plot" not in contents[1]
    if mode == "first":
        assert "First run: Omitted targets: T002" in contents[1]
    if mode == "unknown":
        assert "Remove unknown result IDs" in contents[1] and "unknown_canary" not in contents[1]
    if mode == "bound":
        assert "Replace table bounds or approximations with measured values: T003" in contents[1]
    if mode == "editor_failed":
        Path("Snakefile").write_text(snakefile("raise RuntimeError('partial edit')"))
        raise SystemExit(1)
    if mode == "persistent":
        script = "raise SystemExit(4)"
    if literal_retry or mode in ("unchanged", "invalid", "twice", "never", "recover", "no_fix"):  # the correction leaves the failure
        script = None  # the Snakefile stays as it is
elif mode == "mixed":
    script += """
detail = f"{scores} {count} {word} <{sum(rates):.5f}"
path.write_text(json.dumps({"results": [{"id": "T003", "note": "KeyError: " + detail, "step": detail}]}))
raise ValueError(detail)
"""
elif mode in ("fail", "persistent"):
    script = "print(not_a_plot)"
elif mode == "invalid":
    script += """
import os
if "reprocrowd-run-2-" not in os.environ.get("HOME", ""):
    path = Path("outputs/results.json")
    data = json.loads(path.read_text())
    data["results"].append(data["results"][0])
    path.write_text(json.dumps(data))
"""
elif literal_retry or mode in ("recover", "twice", "never", "no_fix"):
    script = script.replace('"value": means["A"],', '"value": None, "note": "STEP_ERROR: failed calculation",')
    script += '\nprint("STEP_ERROR: failed calculation")\n'
    if mode == "recover":
        script += """print("NameError: name 'group_summary' is not defined")\n"""
elif mode == "unknown":
    script = script.replace('"results": [', '"results": [{"id": "unknown_canary", "value": 0},')
elif mode == "bound":
    script = script.replace("[group, value]", '[group, "<" + str(value)]')
elif mode == "error":
    script += '\nprint("STEP_ERROR: A02 could not save a diagnostic")\nprint("x" * 40000)\n'
elif mode == "first":
    script += """
import os as _os
if "reprocrowd-run-2-" not in _os.environ.get("HOME", ""):
    path = Path("outputs/results.json")
    data = json.loads(path.read_text())
    data["results"].pop(1)
    path.write_text(json.dumps(data))
"""
elif mode == "wrong":
    script = script.replace('means["A"] - means["B"]', 'means["B"] - means["A"]')
else:
    note = "DATA_UNAVAILABLE: plot survey not shared" if mode == "absent" else "plot code unclear"
    script = script.replace('"value": means["A"],', f'"value": None, "note": "{note}",')
    script += '\nprint("Read the plots", means["A"])\n'
if script is not None:
    Path("Snakefile").write_text(snakefile(script))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "Saved script."}))
