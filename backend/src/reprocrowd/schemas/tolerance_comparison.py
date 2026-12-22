"""comparison.json as recorded under policies reprocrowd-compare/2 to /11, which accepted a relative tolerance: a number up to
``threshold`` % from the printed one was ``within``. Read-only: nothing writes these files, and their rows are never judged again
under the current policy (schemas/comparison.py).
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field

from .common import Model
from .comparison import TableCellCounts
from .curation import Ref

# /11: a bound in the output establishes a reported bound that it implies.
# /10: compare the numbers in a combined cell in order, at their individual printed precisions.
# /5: numeric outputs must be values, not bounds or approximations.
# /4: omitted numbers in tables are missing; undeclared fractions for % targets are not comparable;
# no relative tolerance for bounds and likelihood-based criteria.
# /3: decimal reading of reproduced values; a tie matches either neighbour.
# /2 (recorded by earlier reports): exact binary value, half-even rounding.
TolerancePolicy = Literal["reprocrowd-compare/11", "reprocrowd-compare/10", "reprocrowd-compare/9", "reprocrowd-compare/8", "reprocrowd-compare/7", "reprocrowd-compare/6", "reprocrowd-compare/5", "reprocrowd-compare/4", "reprocrowd-compare/3", "reprocrowd-compare/2"]
ToleranceStatus = Literal["match", "within", "deviation", "missing", "figure", "unparsable"]


class ToleranceSettings(Model):
    rounding: Literal["reported"] | Annotated[int, Field(strict=True, ge=0, le=10)] = "reported"
    threshold: float = Field(default=5, ge=0, allow_inf_nan=False, strict=True)


class TolerancePart(Model):
    printed: str
    comparator: str | None = None
    quantum: int
    reproduced: str
    status: ToleranceStatus


class ToleranceCell(Model):
    parts: list[TolerancePart] | None = Field(default=None, exclude_if=lambda value: value is None)
    printed: str | None = None
    comparator: str | None = None
    quantum: int | None = None
    expected: str
    reproduced: str
    status: Literal[ToleranceStatus, "not_produced", "not_checked"]
    deviation: float | None = None
    reason: str | None = None


class ToleranceRow(Model):
    refs: list[Ref] = Field(default_factory=list)
    precision: Literal["printed", "explicit", "inferred"] | None = None
    quantum: int | None = None
    target: str
    type: Literal["number", "categorical", "table", "figure"]
    description: str
    status: ToleranceStatus
    expected_text: str
    reproduced_text: str
    deviation: float | None = None
    cells: list[list[ToleranceCell]] | None = None
    matched: int | None = None
    total: int | None = None
    not_produced: int | None = None
    note: str | None = None


class ToleranceBasis(Model):
    results_sha256: str
    results_schema_sha256: str
    created_at: datetime
    policy: TolerancePolicy = "reprocrowd-compare/4"  # older files could omit this field


class ToleranceComparison(Model):
    """Fields as in ``Comparison`` 1.3, so that a saved assessment of one keeps its digest."""

    schema_version: Literal["1.0", "1.1", "1.2", "1.3"] = "1.0"
    policy: TolerancePolicy | None = Field(default=None, description="null: a file that recorded no policy")
    rounding_mode: Literal["either_direction_at_ties", "half_even_exact_binary"] | None = None
    basis: ToleranceBasis | None = None
    settings: ToleranceSettings
    summary: dict[str, int]
    table_cells: TableCellCounts | None = None
    rows: list[ToleranceRow]
    output_errors: list[str]
    output_warnings: list[str]
