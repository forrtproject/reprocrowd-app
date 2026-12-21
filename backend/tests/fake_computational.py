"""Offline assistant. Read only the same author files and run evidence as a real agent."""
import json
from pathlib import Path


def assist(prompt):
    for name in ("fulltext", "fulltexts", "extractions", "targets.json", "results_schema.json", "comparison.json",
                 "verdict.json", "provisional.json", "outputs", "evidence", "paper.json", "paper.md", "jobs/blind",
                 "figures", "metadata", "report.html", "interpretation.json", "descriptive.json", "other_track.json",
                 "actions.json", "analysis_plan.json", "attempts.json", "attestations.json", "REPRODUCTION-NOTES.txt",
                 "inputs.json", "licenses.json", "README.md", ".git", "archive", "llm-calls", "datapackage.json"):
        assert not Path(name).exists(), f"Protected path in the assistant workspace: {name}"
    assert not any(value in prompt for value in ("512.40", "14.30", "498.10", "987.654", "SECRET_NOTE"))
    path = Path("original_code.json")
    spec = json.loads(path.read_text())
    inputs = Path("inputs/proj")
    if (inputs / "plots.xlsx").exists():
        assert "jobs/data-preview-1.txt" in prompt
        assert "plot 24" in Path("jobs/data-preview-1.txt").read_text(encoding="utf-8")
    log = next(Path("jobs").glob("*/logs/run1_E01.log"), None)
    if (inputs / "code/fit.R").exists():
        ep = spec["entrypoints"][0]
        ep["working_dir"] = "code"
        if log is None:
            return path.write_text(json.dumps(spec))
        if not Path("repairs.json").exists():
            assert "failed" in prompt and "plots" in log.read_text()
            line = (inputs / "code/fit.R").read_text().splitlines()[1]
            Path("repairs.json").write_text(json.dumps({"patches": [{
                "target_file": ep["path"], "category": "output_dir_creation",
                "rationale": "Create the destination before writing the table.",
                "edits": [{"start_line": 2, "end_line": 2, "expected_lines": [line],
                           "replacement_lines": ['dir.create("../plots")', line]}]}]}))
            label = "Wrong"
        else:
            assert "T001" in prompt and "log_regex" in prompt and "Mean:" in log.read_text()
            assert "T001" in prompt.split("Extraction failures")[-1].split("##")[0]
            label = "Mean"
        spec["mappings"] = [
            {"target_id": "T001", "entrypoint": "E01", "artifact_relpath": "stdout.log", "kind": "log_regex",
             "selector": {"pattern": "^" + label + r": ([0-9.]+)$"}},
            {"target_id": "T002", "entrypoint": "E01", "artifact_relpath": "stdout.log", "kind": "log_regex",
             "selector": {"pattern": r"^Difference: ([0-9.]+)$"}},
            {"target_id": "T003", "entrypoint": "E01", "artifact_relpath": "plots/table.csv", "kind": "csv_table", "selector": {}}]
    elif (inputs / "knit.Rmd").exists():
        if not log:
            return
        assert "succeeded" in prompt and "result.csv" in prompt
        assert any(Path("jobs").glob("*/artifacts/run1/E01/result.csv"))
        spec["mappings"] = [cell("E01")]
    elif source := next(Path("inputs").rglob("syntax.*"), None):
        if spec["entrypoints"] and "rcdemo" in source.read_text():
            return  # the previous translation still needs its library
        assert not spec["entrypoints"]
        assert source.as_posix() in prompt.split("Translate these scripts into R or Python", 1)[1].splitlines()[0]
        if source.suffix == ".sps":
            assert all(x in prompt for x in ("Type III", "contrast", "user-missing", "FILTER", "SELECT IF", "SPLIT FILE", "WEIGHT", ".sav"))
        if "untranslatable" in source.read_text():
            spec["entrypoints"] = []
            spec["suggested_blockers"] = [{"code": "unsupported_language", "detail": "Translation failed because the macro is unavailable."}]
        else:
            Path("ports").mkdir(exist_ok=True)
            Path("ports/model.py").write_text(
                "import csv\nwith open('data.csv') as f: values = [float(r['x']) for r in csv.DictReader(f)]\n"
                "with open('result.csv', 'w') as f: f.write('n\\n' + str(sum(values)/len(values)) + '\\n')\n")
            if "rcdemo" in source.read_text():
                port = Path("ports/model.py")
                port.write_text("from rcdemo import mean\n" + port.read_text().replace("sum(values)/len(values)", "mean(values)"))
            spec["entrypoints"] = [{"id": "E02", "path": "ports/model.py", "runner": "python_script",
                                    "ported_from": source.as_posix(), "port_rationale": "Compute the same arithmetic mean in Python."}]
            spec["mappings"] = [cell("E02")]
    elif (inputs / "changing.py").exists():
        # Keep changing the selector, without ever producing a matching artifact.
        filename = spec["mappings"][0]["artifact_relpath"] if spec["mappings"] else "missing.csv"
        spec["mappings"] = [dict(cell("E01"), artifact_relpath="another-" + filename)]
    elif (inputs / "different.py").exists():
        spec["mappings"] = [cell("E01")]
    elif (inputs / "broken.py").exists():
        Path("repairs.json").write_text(json.dumps({"patches": [
            {"target_file": "inputs/proj/broken.py", "category": "bugfix", "output_changing": True,
             "rationale": "Use the column that exists.", "edits": [{"start_line": 2, "end_line": 2,
             "expected_lines": ["value = row['y']"], "replacement_lines": ["value = row['x']"]}]},
            {"target_file": "inputs/proj/broken.py", "category": "output_dir_creation", "rationale": "Bad folder",
             "edits": [{"start_line": 1, "end_line": 1, "expected_lines": ["wrong line"], "replacement_lines": ["bad"]}]}]}))
        spec["mappings"] = [cell("E01")]
    else:
        return
    path.write_text(json.dumps(spec))


def cell(ep):
    return {"target_id": "T001", "entrypoint": ep, "artifact_relpath": "result.csv", "kind": "csv_cell",
            "selector": {"row": 1, "col": 0}}
