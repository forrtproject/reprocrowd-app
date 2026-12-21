"""One editing turn based only on what the blinded analysis failed to compute."""
from __future__ import annotations

import re

from pydantic import ValidationError

from . import evidence
from .compare import figure_problem
from .numbers import reproduced_decimal
from .package import Package
from .schemas.exports import OutputResult, ReproducedOutput
from .schemas.jobs import Job, RunResult

# The prompt requests an explicit marker. Also recognise plain explanations from existing scripts.
_UNAVAILABLE = re.compile(r"^data_unavailable:|\b(?:data|inputs?|dataset) (?:are |is |were )?(?:not (?:available|provided|shared)|"
                          r"unavailable|(?:do|does) not (?:include|contain))\b|\bnot (?:in|provided in) the (?:supplied |available )?(?:data|inputs?)\b", re.I)
_STEP_ERROR = re.compile(r"^(?:STEP_ERROR:|(?:step\s+)?[A-Z]\d+\s*[:\-]?\s*(?:failed|error)\b)", re.I | re.M)
_LIMIT = 32_768


def _problem(pkg: Package, kind: str, row: OutputResult, layout: list[list[str | None]]) -> str | None:
    if row.interval is not None:
        return "omit the interval and compute the unrounded value"
    if kind == "figure":
        return figure_problem(pkg.root, row.file) if row.file else "no figure file"
    if kind == "table":
        if not row.table or not any(row.table):
            return "empty or incomplete table"
        for i, line in enumerate(layout):
            for j, slot in enumerate(line):
                if slot is not None and not slot.strip():
                    continue
                if i >= len(row.table) or j >= len(row.table[i]):
                    return "incomplete table"
                value = row.table[i][j]
                if value is None or not str(value).strip():
                    return "incomplete table"
    elif row.value is None or row.value == "":
        return "no value"
    elif kind == "number":
        try:
            reproduced_decimal(row.value)
        except ValueError:
            return "needs an unrounded number"
    return None


def problems(pkg: Package, kinds: dict[str, str], layouts: dict[str, list[list[str | None]]]) -> str:
    """Inspect one repeat while its files exist. Never use comparison rows or comparison-based validation messages."""
    try:
        output = ReproducedOutput.model_validate(pkg.read_json("outputs/results.json"))
    except ValidationError as e:
        return "\n".join(f"{err['loc']}: {err['msg']}" for err in e.errors(include_input=False)[:20])[:_LIMIT]
    except (OSError, ValueError):
        return "Missing or unreadable outputs/results.json"
    lines = []
    remaining = set(kinds)
    for row in output.results:
        if row.id not in kinds:
            continue
        if row.id not in remaining:
            lines.append(f"{row.id}: duplicate result")
        remaining.discard(row.id)
        note = (row.note or "").strip()
        problem = _problem(pkg, kinds[row.id], row, layouts.get(row.id, []))
        if (problem or _STEP_ERROR.search(note)) and not _UNAVAILABLE.search(note):
            lines.append(f"{row.id} ({row.step or 'no step'}): {problem or 'step error'} {note[:1000]}")
    if remaining:
        lines.append("Omitted targets: " + ", ".join(sorted(remaining)))
    text = "\n".join(lines)
    return text if len(text) <= _LIMIT else text[:_LIMIT] + "\n[truncated]"


def feedback(pkg: Package, job: Job) -> str | None:
    """Process facts and script diagnostics only. The log combines stdout and stderr from both repeats."""
    res = job.result
    if not isinstance(res, RunResult) or job.status not in ("failed", "timeout", "succeeded"):
        return None
    directory = pkg.path(f"jobs/{job.id}")
    log = ""
    if res.log_sha256 and evidence.digest(pkg, f"jobs/{job.id}/stdout.log") == res.log_sha256:
        with (directory / "stdout.log").open("rb") as stream:
            # Keep an early step failure even if later steps or the second repeat fill the log.
            offset = max(0, stream.seek(0, 2) - _LIMIT)
            if offset:
                stream.seek(0)
                while stream.tell() < offset:
                    line = stream.readline(_LIMIT).decode(errors="replace")
                    if not line or _STEP_ERROR.search(line):
                        log = line
                        break
                log += "[truncated]\n"
            stream.seek(offset)
            log += stream.read(_LIMIT).decode(errors="replace")
    diagnostics = directory / "problems.txt"
    notes = diagnostics.read_text(encoding="utf-8") if diagnostics.is_file() else ""
    if job.status == "succeeded" and not notes and not _STEP_ERROR.search(log):
        return None
    hints = "\n".join(f"{h.detail} {h.suggestion}" for h in res.failure_hints)
    return f"Run {job.status} (exit {job.exit_code})\n{notes}\n{hints[:_LIMIT]}\nRun log:\n{log}\n"
