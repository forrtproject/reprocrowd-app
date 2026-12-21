"""Offline editing agent. Inspect the correction job from inside its actual file boundary."""
from pathlib import Path
import json
import sys

mode = sys.argv[1]
prompt = sys.stdin.read()
script = Path(__file__).with_name("scenario_analysis.py").read_text()
feedback = "jobs/blind/correction.txt"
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
            if path.is_file():
                contents.append(path.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            pass
    for secret in ("512.4", "498.1", "14.3", "MATCH_STATUS_CANARY", '"status": "deviation"', '"status": "match"'):
        assert not any(secret in text for text in contents), secret
    if mode == "null":
        assert "plot code unclear" in contents[1] and "T001" in contents[1]
        assert "Read the plots" in contents[1] and "[withheld]" in contents[1]
    if mode == "fail":
        assert "not_a_plot" in contents[1] and "Define or import" in contents[1]
    if mode == "first":
        assert "Run 1: Omitted targets: T002" in contents[1]
    if mode == "persistent":
        script = "raise SystemExit(4)"
    if mode == "unchanged":
        script = Path("analysis.py").read_text()
elif mode in ("fail", "persistent"):
    script = "print(not_a_plot)"
elif mode == "error":
    script += '\nprint("STEP_ERROR: A02 could not save a diagnostic")\nprint("x" * 40000)\n'
elif mode == "first":
    script += """
marker = Path("scratch-done")
if not marker.exists():
    marker.touch()
    path = Path("outputs/results.json")
    data = json.loads(path.read_text())
    data["results"].pop(1)
    path.write_text(json.dumps(data))
"""
elif mode == "wrong":
    script = script.replace('means["A"] - means["B"]', 'means["B"] - means["A"]')
else:
    note = {"null": "plot code unclear", "unchanged": "plot code unclear", "absent": "DATA_UNAVAILABLE: plot survey not shared"}[mode]
    script = script.replace('"value": means["A"],', f'"value": None, "note": "{note}",')
    script += '\nprint("Read the plots", means["A"])\n'
Path("analysis.py").write_text(script)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "Saved script."}))
