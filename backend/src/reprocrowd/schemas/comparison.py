"""Comparison of reproduced results (outputs/results.json) with the targets (results_schema.json)."""
from __future__ import annotations

import math
from typing import Annotated, Literal
from datetime import datetime
from decimal import Decimal
from .curation import Ref

from pydantic import Field

from .common import Model

Status = Literal["match", "rounding_match", "partial", "deviation", "missing", "figure", "unparsable"]
# /12: how close a number is counts in units of its last printed digit, not in %. Earlier policies: tolerance_comparison.py.
Policy = Literal["reprocrowd-compare/12"]
CURRENT_POLICY: Policy = "reprocrowd-compare/12"
STATUS_LABEL: dict[str, str] = {
    "match": "✓ match",
    "rounding_match": "✓ rounding match",
    "partial": "≈ partial",
    "deviation": "✗ deviation",
    "missing": "∅ missing",
    "figure": "🖼 compare visually",
    "unparsable": "? not comparable",
    "not_produced": "— not produced by the code",
    "not_checked": "Not checked",
}


#: The statuses that count as a match in every total, badge and count. Only an original-code verdict asks for more (verdict._STRICT).
MATCHING = ("match", "rounding_match")


def matched_count(summary: dict[str, int]) -> int:
    """The targets of a comparison's summary that match, exactly or as a rounding match."""
    return sum(summary.get(s, 0) for s in MATCHING)


class CompareSettings(Model):
    rounding: Literal["reported"] | Annotated[int, Field(strict=True, ge=0, le=10)] = Field(default="reported", description='"reported": round to the decimals printed in the paper; or a number of decimals (0–10)')
    rounding_match: bool = Field(default=True, strict=True, description="whether a number off by one unit of its last printed decimal is a rounding match, which counts as a match; false: only exact matches, as an original-code verdict needs")
    partial_units: int = Field(default=5, ge=0, le=9, strict=True, description="units of the last digit up to which a number that is no match of either kind counts as partial; one unit at most if the paper prints a single significant digit")


def rounding_rule(st: CompareSettings) -> str:
    """Which numbers are rounding matches, as reports say it."""
    if not st.rounding_match or st.rounding == 0:
        return "no result counts as a rounding match"
    return "off by 1 in the last " + ("printed decimal" if st.rounding == "reported" else "decimal compared")


def partial_rule(st: CompareSettings) -> str:
    """Which numbers are partial, as reports say it."""
    if not st.partial_units:
        return "no result counts as partial"
    where = "the last printed digit" if st.rounding == "reported" else "the last digit compared"
    n = st.partial_units
    return f"off by at most {n} in {where}" + (", or by 1 if only one significant digit is printed" if n > 1 else "")


def units_text(x: CompareRow | Cell, rounding: Literal["reported"] | int) -> str:
    """"off by 1 in the last digit", for a number (or the worst one of a table) that isn't an exact match."""
    if not x.units_off or x.status not in ("rounding_match", "partial", "deviation"):
        return ""
    n = str(x.units_off) if x.units_off < 1000 else "more than 999"
    if rounding != "reported":
        place = f"decimal {rounding}" if rounding else "the units digit"
    else:  # an approximate integer such as ~80 is compared to the nearest 10
        if parts := isinstance(x, Cell) and x.parts:
            worst = max(parts, key=lambda p: p.units_off or 0)
            tens = worst.quantum == 1 and worst.comparator == "~"
        else:
            tens = x.quantum == 1 and (x.expected_text if isinstance(x, CompareRow) else x.expected).startswith(("~", "≈"))
        place = "the tens digit" if tens else "the last digit"
    return f"off by {'up to ' if (x.type == 'table' if isinstance(x, CompareRow) else x.parts) and x.units_off > 1 else ''}{n} in {place}"


def absolute_text(x: float | None) -> str:
    """An absolute error for a table column: three significant digits, or whole numbers from 1,000, as absoluteText() in the app."""
    if x is None or x >= 999.5:
        return "—" if x is None else f"{math.floor(x + 0.5):,}"
    text = f"{x:.3g}"
    return f"{Decimal(text):f}" if not x or x >= 1e-6 else text.replace("e-0", "e-")


def relative_text(x: float | None) -> str:
    return "—" if x is None else f"{x:,.2f}%"


#: Computational mappings can disclose why individual cells are left out.
CellStatus = Literal["match", "rounding_match", "partial", "deviation", "missing", "figure", "unparsable", "not_produced", "not_checked"]


class NumericErrors(Model):
    """How far the output is from the printed value. A satisfied bound has no errors. A table, and a cell with several numbers,
    have the largest of each over their numbers that differ."""

    absolute_error: float | None = Field(default=None, ge=0, description="absolute difference, before rounding")
    units_off: int | None = Field(default=None, ge=0, description="difference after rounding, in units of the last digit compared: this decides match (0), rounding match (1, in a decimal), partial and deviation. For an output with an interval that is a rounding match or partial, that of its furthest value. Null if the output agrees only at the coarser precision it prints")
    relative_error: float | None = Field(default=None, ge=0, description="absolute difference in % of the printed value; decides nothing. Null if the paper prints 0 and the output isn't 0")


class NumericPart(NumericErrors):
    """One number in a combined cell, in print order."""
    printed: str
    comparator: str | None = None
    quantum: int
    reproduced: str
    status: Status


class Cell(NumericErrors):
    # Omit absent parts so existing table interpretations retain their comparison digest.
    parts: list[NumericPart] | None = Field(default=None, exclude_if=lambda value: value is None)
    printed: str | None = None
    comparator: str | None = None
    quantum: int | None = None
    expected: str
    reproduced: str
    status: CellStatus
    reason: str | None = Field(default=None, description="Why a cell was left out, or a note about the comparison, such as the direction of a contrast")


class CompareRow(NumericErrors):
    refs: list[Ref] = Field(default_factory=list)
    precision: Literal["printed", "explicit", "inferred"] | None = Field(default=None, description='where the rounding place came from: "printed" token, an "explicit" legacy decimals field, or "inferred" from an older numeric value')
    quantum: int | None = Field(default=None, description="decimal exponent the reported value is read at: its last printed digit (-2 for 0.17, 2 for 1.2e3), or 1 for an approximate integer ending in zero (~80)")
    target: str
    type: Literal["number", "categorical", "table", "figure"]
    description: str
    status: Status
    expected_text: str
    reproduced_text: str
    cells: list[list[Cell]] | None = Field(default=None, description="table targets: cell by cell")
    matched: int | None = Field(default=None, ge=0, description="tables: numeric cells that match")
    total: int | None = Field(default=None, ge=0, description="tables: numeric cells compared, all missing if the output has no table (cells the code doesn't produce are not counted)")
    not_produced: int | None = Field(default=None, ge=0, description="tables: manuscript cells that print a number and that the mapping declares the code doesn't produce; not in total")
    note: str | None = Field(default=None, description="the reproduction's note on this result")


class TableCellCounts(Model):
    """Numeric cells over every table target, next to the per-target counts in ``summary``."""

    tables: int = Field(ge=0, description="table targets with cells to compare, including tables missing from the output")
    matched: int = Field(ge=0, description="numeric cells that match")
    total: int = Field(ge=0, description="numeric cells compared; a table missing from the output counts all its numeric cells as missing")
    not_produced: int = Field(default=0, ge=0, description="manuscript cells that print a number, declared not produced by the code; not in total")


class ComparisonBasis(Model):
    results_sha256: str
    results_schema_sha256: str
    created_at: datetime
    policy: Policy


class Comparison(Model):
    """GET …/comparison, and comparison.json written with the report."""

    schema_version: Literal["1.4"] = "1.4"
    policy: Policy
    rounding_mode: Literal["either_direction_at_ties"]
    basis: ComparisonBasis | None = None
    settings: CompareSettings
    summary: dict[str, Annotated[int, Field(ge=0)]] = Field(description="number of targets per status")
    table_cells: TableCellCounts | None = Field(default=None, description="numeric table cells over all table targets; null without table targets")
    rows: list[CompareRow]
    output_errors: list[str] = Field(description="outputs/results.json does not have the required format")
    output_warnings: list[str] = Field(description="targets missing from the output, unknown ids")
