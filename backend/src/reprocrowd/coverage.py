"""What a report did not check: the scope of the check (which extracted targets were selected, which were left out and why,
what the extraction runs were shown) and the selected targets the check could not decide.

Read only from the frozen and recorded files (results_schema.json, comparison.json, verdict.json), so the working report and
the shareable ZIP's report state the scope at the time of the check, whatever the curation says now. Nothing here changes a
status or a count: coverage is reported next to the deterministic outcome, never folded into it."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .compare import prints_number
from .schemas.comparison import Comparison
from .schemas.exports import ResultsSchema, TargetSelection
from .schemas.original_code import PackageVerdict, ProvisionalVerdict
from .verdict import DECLARABLE

#: Track B: comparison statuses that leave a selected target unchecked. A deviation was checked, so it isn't one of them.
RECREATION_UNCHECKED = {
    "missing": "Not in the reproduction's output",
    "unparsable": "The output could not be compared",
    "figure": "Figure awaiting visual comparison",
}

#: Why a result could not be checked (a Track A blocker code), in plain words: shared by the Track A results and the coverage
#: section. Unknown codes are shown with their underscores replaced.
WHY_NOT = {
    "not_computed_by_code": "Not computed by the authors' code",
    "bound_in_output": "The code prints an inequality (such as < .001), not a value",
    "insufficient_precision": "The code's output is too rounded to check",
    "unresolved_outcome": "The code's output doesn't single out one of the claim's answers",
    "no_mapping": "Not located in the code's output",
    "unconfirmed_mapping": "Located in the output, awaiting a person's review",
    "figure_pending_visual": "Figure awaiting a person's visual comparison",
    "missing_input": "A required input file is missing",
    "private_data": "The data are not public",
    "license_restricted": "Restricted by licence",
    "entrypoint_failed": "A script failed",
    "inaccessible_output": "The output could not be read",
    "not_run": "The code was not run",
    "not_configured": "The code was not set up",
    "no_author_code": "No code from the authors",
    "unsupported_language": "The code's language is not supported",
    "unverified_extraction": "Could not be read from the code's output",
    "incomplete_table_extraction": "Some table cells could not be read",
    "artifact_missing": "An expected output file was not produced",
    "unparsable": "The output could not be read as a value",
    "missing": "No value found in the code's output",
    "stale_or_invalid": "The package or run is out of date",
    "no_enabled_entrypoint": "No script was enabled to run",
    "isolation_unavailable": "No sandbox was available",
    "rds_requires_sandbox": "An .rds file can only be read in a sandbox",
    "missing_runtime": "Required software is not installed",
    "missing_dependency": "A required package is not installed",
    "provenance_unknown": "Unknown which script produced it",
    "copied_from_workspace": "Copied from the authors' files, not recomputed",
}

#: Unchecked because a person has yet to act (confirm a mapping, compare a figure, review a suggested blocker), not because the
#: computation could not settle it.
#: A suggested blocker, once a person accepts it, decides only claims nothing else blocks: those without a confirmed mapping.
SUGGESTION_DECIDES = {"no_mapping", "not_run", "not_configured"}

AWAITING_PERSON = {"unconfirmed_mapping", "figure_pending_visual", "figure", "suggested_blocker"}


@dataclass
class Group:
    key: str
    label: str
    items: list[dict[str, Any]] = field(default_factory=list)

    @property
    def awaiting_person(self) -> bool:
        return self.key in AWAITING_PERSON


@dataclass
class Coverage:
    selected: int
    selection: TargetSelection | None
    legacy_left_out: list[str]
    unchecked: list[Group]
    cells: list[dict[str, Any]]
    track_a: bool = False  # Track A lists its unchecked results under the results; the section only summarises them

    @property
    def recorded(self) -> bool:
        return self.selection is not None

    @property
    def left_out(self) -> int:
        return len(self.selection.left_out) if self.selection else len(self.legacy_left_out)

    @property
    def unchecked_count(self) -> int:
        return sum(len(g.items) for g in self.unchecked)

    @property
    def awaiting_person(self) -> list[Group]:
        return [g for g in self.unchecked if g.awaiting_person]

    @property
    def not_computed(self) -> list[Group]:
        return [g for g in self.unchecked if not g.awaiting_person]

    @property
    def narrowed_runs(self) -> list:
        """Extraction runs that were shown only part of their extraction."""
        return [r for r in self.selection.extraction_runs if not r.whole_document] if self.selection else []


def _cells(cmp: Comparison | None) -> list[dict[str, Any]]:
    """Table targets with printed cells the check did not compare: missing from the output, or declared not produced."""
    out = []
    for row in cmp.rows if cmp else []:
        if not row.cells:
            continue
        flat = [c for line in row.cells for c in line]
        missing = sum(c.status == "missing" for c in flat)
        # as the comparison counts them: printed numbers only (a label declared not produced is not a result left out)
        numbers = [c for c in flat if c.status == "not_produced" and prints_number(c.expected)]
        not_produced = row.not_produced if row.not_produced is not None else len(numbers)
        reasons = sorted({c.reason for c in numbers if c.reason}) if not_produced else []
        if row.status != "missing" and (missing or not_produced):
            out.append({"id": row.target, "description": row.description, "missing": missing, "not_produced": not_produced, "reasons": reasons})
    return out


def build(frozen: ResultsSchema, cmp: Comparison | None, verdict: PackageVerdict | ProvisionalVerdict | None) -> Coverage:
    """``verdict``: for Track A, the verdict the report leads with (the provisional one while it does), so the section counts the
    same unchecked results as the headline."""
    groups: dict[str, Group] = {}
    descriptions = {t.id: t.description for t in frozen.results}
    if verdict is not None:
        for c in verdict.claims:
            if c.status == "unverifiable_blocked":
                # a suggested blocker waits on a person only where a person could accept it and it would decide the claim
                code = ("suggested_blocker" if c.suggested_blocker in DECLARABLE and c.blocker_code in SUGGESTION_DECIDES
                        else c.blocker_code or "unknown")
                label = "A suggested blocker awaiting a person's review" if code == "suggested_blocker" else WHY_NOT.get(code, code.replace("_", " ").capitalize())
                groups.setdefault(code, Group(code, label)).items.append({"id": c.target_id, "description": descriptions.get(c.target_id, "")})
    elif cmp is not None:
        for row in cmp.rows:
            if row.status in RECREATION_UNCHECKED:
                g = groups.setdefault(row.status, Group(row.status, RECREATION_UNCHECKED[row.status]))
                g.items.append({"id": row.target, "description": row.description, "detail": row.note or ""})
    return Coverage(selected=len(frozen.results), selection=frozen.selection,
                    legacy_left_out=[] if frozen.selection else list(frozen.disabled_targets),
                    unchecked=sorted(groups.values(), key=lambda g: -len(g.items)), cells=_cells(cmp),
                    track_a=verdict is not None)
