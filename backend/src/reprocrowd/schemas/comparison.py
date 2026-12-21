"""Comparison of reproduced results (outputs/results.json) with the targets (results_schema.json)."""
from __future__ import annotations

from typing import Annotated, Literal
from datetime import datetime
from .curation import Ref

from pydantic import Field

from .common import Model

Status = Literal["match", "within", "deviation", "missing", "figure", "unparsable"]
# /10: compare the numbers in a combined cell in order, at their individual printed precisions.
# /5: numeric outputs must be values, not bounds or approximations.
# /4: omitted numbers in tables are missing; undeclared fractions for % targets are not comparable;
# no relative tolerance for bounds and likelihood-based criteria.
# /3: decimal reading of reproduced values; a tie matches either neighbour.
# /2 (recorded by earlier reports): exact binary value, half-even rounding.
Policy = Literal["reprocrowd-compare/11", "reprocrowd-compare/10", "reprocrowd-compare/9", "reprocrowd-compare/8", "reprocrowd-compare/7", "reprocrowd-compare/6", "reprocrowd-compare/5", "reprocrowd-compare/4", "reprocrowd-compare/3", "reprocrowd-compare/2"]
CURRENT_POLICY: Policy = "reprocrowd-compare/11"
RoundingMode = Literal["either_direction_at_ties", "half_even_exact_binary"]
STATUS_LABEL: dict[str, str] = {
    "match": "✓ match",
    "within": "≈ within tolerance",
    "deviation": "✗ deviation",
    "missing": "∅ missing",
    "figure": "🖼 compare visually",
    "unparsable": "? not comparable",
    "not_produced": "— not produced by the code",
    "not_checked": "Not checked",
}


class CompareSettings(Model):
    rounding: Literal["reported"] | Annotated[int, Field(strict=True, ge=0, le=10)] = Field(default="reported", description='"reported": round to the decimals printed in the paper; or a number of decimals (0–10)')
    threshold: float = Field(default=5, ge=0, allow_inf_nan=False, strict=True, description="deviation in % up to which a numeric result counts as within tolerance")


#: Computational mappings can disclose why individual cells are left out.
CellStatus = Literal["match", "within", "deviation", "missing", "figure", "unparsable", "not_produced", "not_checked"]


class NumericPart(Model):
    """One number in a combined cell, in print order."""
    printed: str
    comparator: str | None = None
    quantum: int
    reproduced: str
    status: Status


class Cell(Model):
    # Omit absent parts so existing table interpretations retain their comparison digest.
    parts: list[NumericPart] | None = Field(default=None, exclude_if=lambda value: value is None)
    printed: str | None = None
    comparator: str | None = None
    quantum: int | None = None
    expected: str
    reproduced: str
    status: CellStatus
    deviation: float | None = Field(default=None, description="% deviation of a numeric cell")
    reason: str | None = Field(default=None, description="Why a cell was left out, or a note about the direction of a contrast")


class CompareRow(Model):
    refs: list[Ref] = Field(default_factory=list)
    precision: Literal["printed", "explicit", "inferred"] | None = Field(default=None, description='where the rounding place came from: "printed" token, an "explicit" legacy decimals field, or "inferred" from an older numeric value')
    quantum: int | None = Field(default=None, description="decimal exponent the reported value is read at: its last printed digit (-2 for 0.17, 2 for 1.2e3), or 1 for an approximate integer ending in zero (~80)")
    target: str
    type: Literal["number", "categorical", "table", "figure"]
    description: str
    status: Status
    expected_text: str
    reproduced_text: str
    deviation: float | None = Field(default=None, description="% deviation (numbers)")
    cells: list[list[Cell]] | None = Field(default=None, description="table targets: cell by cell")
    matched: int | None = Field(default=None, description="tables: numeric cells that match")
    total: int | None = Field(default=None, description="tables: numeric cells compared, all missing if the output has no table (cells the code doesn't produce are not counted)")
    not_produced: int | None = Field(default=None, description="tables: manuscript cells that print a number and that the mapping declares the code doesn't produce; not in total")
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
    policy: Policy = "reprocrowd-compare/4"  # default in older files without an explicit policy


class Comparison(Model):
    """GET …/comparison, and comparison.json written with the report."""

    schema_version: Literal["1.3"] = "1.3"
    policy: Policy | None = Field(default=None, description="null: an older comparison.json that recorded no policy")
    rounding_mode: RoundingMode | None = None
    basis: ComparisonBasis | None = None
    settings: CompareSettings
    summary: dict[str, int] = Field(description="number of targets per status")
    table_cells: TableCellCounts | None = Field(default=None, description="numeric table cells over all table targets; null without table targets")
    rows: list[CompareRow]
    output_errors: list[str] = Field(description="outputs/results.json does not have the required format")
    output_warnings: list[str] = Field(description="targets missing from the output, unknown ids")
