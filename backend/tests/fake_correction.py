"""Offline editing agent. Inspect the correction job from inside its actual file boundary."""
from pathlib import Path
import json
import re
import sys

from fake_snakemake import snakefile

mode = sys.argv[1]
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
if feedback in prompt:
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
    if mode == "unchanged":
        script = None  # the Snakefile stays as it is
elif mode == "mixed":
    script += """
detail = f"{scores} {count} {word} <{sum(rates):.5f}"
path.write_text(json.dumps({"results": [{"id": "T003", "note": "KeyError: " + detail, "step": detail}]}))
raise ValueError(detail)
"""
elif mode in ("fail", "persistent"):
    script = "print(not_a_plot)"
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
