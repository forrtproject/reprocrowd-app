"""One editing turn based only on what the blinded analysis failed to compute."""
from __future__ import annotations

import re

from pydantic import ValidationError

from . import evidence
from .compare import figure_problem, unbracket
from .numbers import parse_printed, reproduced_decimal
from .package import Package
from .schemas.exports import OutputResult, ReproducedOutput
from .schemas.jobs import Job, RunResult
from .table_layout import combined_tokens

# The prompt requests an explicit marker. Also recognise plain explanations from existing scripts.
_UNAVAILABLE = re.compile(r"^data_unavailable:|\b(?:data|inputs?|dataset) (?:are |is |were )?(?:not (?:available|provided|shared)|"
                          r"unavailable|(?:do|does) not (?:include|contain))\b|\bnot (?:in|provided in) the (?:supplied |available )?(?:data|inputs?)\b", re.I)
# "A01 failed", "A01: error: …", "A01 failed no such column", but not a number whose name starts with the word, as in "A01: failed attention
# check = 22" or "A05: error variance = 0.3". Anything ambiguous counts as an error: a needless correction costs minutes, a hidden error a result.
_STEP_ERROR = re.compile(r"^(?:STEP_ERROR:|(?:step\s+)?[A-Z]\d+\s*[:\-]?\s*(?:failed|error)\b"
                         r"(?!\s*=\s*[-+]?\.?\d)"
                         r"(?!\s+(?!(?:to(?! (?:pass|respond|answer|consent)\b)|for|from|with|without|because|due|at|on|in|during|while|when"
                         r"|after|since|as|by|and|code|status|line)\b|(?<=error )\w+ing\b)"
                         r"\w[\w \-]*(?:=\s*[-+]?\.?\d|:\s*\d+\s*(?:$|[,;]|(?:excluded|removed|dropped|participants|respondents|people|cases)\b))))",
                         re.I | re.M)
_LIMIT = 32_768

# Neither the ordinary numeric scan nor string substitution can safely blind arbitrary script output.
# Persist codes for each repeat. Only these messages and already blinded target ids go to the editor.
_MESSAGES = {
    "interval": "Omit the interval and compute the unrounded value",
    "figure": "Missing, empty or invalid figure file",
    "empty_table": "Empty table",
    "blank_cells": "Empty cells where values go",
    "table": "Incomplete table",
    "bound": "Replace table bounds or approximations with measured values",
    "missing": "No value",
    "number": "Needs an unrounded number",
    "schema": "Check outputs/results.json against the required format",
    "unreadable": "Missing or unreadable outputs/results.json",
    "unknown": "Remove unknown result IDs",
    "duplicate": "Duplicate result",
    "step": "Step error",
    "omitted": "Omitted targets",
}
EXCEPTIONS = {"KeyError", "IndexError", "NameError", "TypeError", "ValueError", "AttributeError", "FileNotFoundError",
               "ModuleNotFoundError", "ZeroDivisionError", "SyntaxError", "RuntimeError", "PermissionError"}
_ERROR_LINE = re.compile(r"^(?:STEP_ERROR:\s*)?(\w+Error)(?::|$)", re.M)


def _exceptions(text: str) -> set[str]:
    return EXCEPTIONS.intersection(_ERROR_LINE.findall(text))


def _non_measured(value: str) -> bool:
    for token in combined_tokens(value) or [unbracket(value)]:
        try:
            if parse_printed(token).comparator not in (None, "="):
                return True
        except ValueError:  # text cells are allowed
            pass
    return False


def _blank(value) -> bool:
    return value is None or not str(value).strip()


def _problem(pkg: Package, kind: str, row: OutputResult, layout: list[list[str | None]]) -> str | None:
    if row.interval is not None:
        return "interval"
    if kind == "figure":
        return "figure" if not row.file or figure_problem(pkg.root, row.file) else None
    if kind == "table":
        table = row.table or []
        # value slots are null in the layout, labels are text, structural blanks ""
        slots = [(i, j, slot) for i, line in enumerate(layout) for j, slot in enumerate(line) if slot is None or slot.strip()]
        inside = [(i, j) for i, j, slot in slots if slot is None and i < len(table) and j < len(table[i])]
        if all(_blank(c) for r in table for c in r) or (inside and all(_blank(table[i][j]) for i, j in inside)):
            return "empty_table"
        if any(i >= len(table) or j >= len(table[i]) or slot is not None and _blank(table[i][j]) for i, j, slot in slots):
            return "table"  # another layout: rows, columns or labels where the paper has none
        if any(_blank(table[i][j]) for i, j in inside):
            return "blank_cells"
        if any(isinstance(table[i][j], str) and _non_measured(table[i][j]) for i, j, _ in slots):
            return "bound"
    elif row.value is None or row.value == "":
        return "missing"
    elif kind == "number":
        try:
            reproduced_decimal(row.value)
        except ValueError:
            return "number"
    return None


def problems(pkg: Package, kinds: dict[str, str], layouts: dict[str, list[list[str | None]]]) -> dict[str, list[str]]:
    """Inspect one repeat while its files exist. Never use comparison rows or comparison-based validation messages."""
    try:
        output = ReproducedOutput.model_validate(pkg.read_json("outputs/results.json"))
    except ValidationError:
        return {"schema": []}
    except (OSError, ValueError):
        return {"unreadable": []}
    issues: dict[str, list[str]] = {}
    remaining = set(kinds)
    for row in output.results:
        if row.id not in kinds:
            issues["unknown"] = []
            continue
        if row.id not in remaining:
            issues.setdefault("duplicate", []).append(row.id)
            continue
        remaining.remove(row.id)
        note = (row.note or "").strip()
        problem = _problem(pkg, kinds[row.id], row, layouts.get(row.id, []))
        reported = bool(_STEP_ERROR.search(note) or _exceptions(note))  # an error is never excused, whatever else the note says
        if problem and (reported or not _UNAVAILABLE.search(note)):
            issues.setdefault(problem, []).append(row.id)
        if reported:  # also next to another problem, e.g. a table in another layout, which alone is only coverage
            issues.setdefault("step", []).append(row.id)
            for error in sorted(_exceptions(note)):
                issues.setdefault(error, []).append(row.id)
    if remaining:
        issues["omitted"] = sorted(remaining)
    return issues


def feedback(pkg: Package, job: Job, target_ids: set[str]) -> str | None:
    """Return only structured facts, including on resume. The verified log combines both streams and repeats."""
    res = job.result
    if not isinstance(res, RunResult) or job.status not in ("failed", "timeout", "succeeded"):
        return None
    lines = []
    diagnostics = f"jobs/{job.id}/problems.json"
    if pkg.path(diagnostics).is_file():
        for label, issues in zip(("First", "Second"), pkg.read_json(diagnostics)):
            for code, ids in issues.items():
                message = _MESSAGES.get(code) or (code if code in EXCEPTIONS else None)
                if message:
                    known = ", ".join(t for t in ids if t in target_ids)
                    lines.append(f"{label} run: {message}" + (f": {known}" if known else ""))
    errors = set()
    if res.log_sha256 and evidence.digest(pkg, job.stdout) == res.log_sha256:
        with pkg.path(job.stdout).open("rb") as stream:
            # Even an early error followed by a verbose second run matters.
            for raw in iter(lambda: stream.readline(_LIMIT), b""):
                line = raw.decode(errors="replace")
                if _STEP_ERROR.search(line):
                    errors.add("Step error")
                errors.update(_exceptions(line))
        errors.update(h.kind for h in res.failure_hints)
    if job.status == "succeeded" and not lines and "Step error" not in errors:
        return None
    if errors:
        lines.append("Run log: " + ", ".join(sorted(errors)))
    text = "\n".join([f"Run {job.status}", *lines])
    return text if len(text) <= _LIMIT else text[:_LIMIT] + "\n[truncated]"
