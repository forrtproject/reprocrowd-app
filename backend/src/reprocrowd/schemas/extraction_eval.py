"""External reference and deterministic scoring schemas for standalone paper extraction."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from .common import Model
from .curation import TargetType

_HASH = r"^sha256:[0-9a-f]{64}$"


class ReferenceTarget(Model):
    """One expected result in an external extraction reference (matched by place and value, never by id)."""

    id: str | None = None
    type: TargetType = "number"
    expected: str | int | float | list[list[str]] | None = None
    unit: str | None = None
    refs: list[str] = Field(default_factory=list, description="passage IDs where this result is reported")
    table_label: str | None = Field(default=None, description="table label when referring to a table or table cell")
    cell: tuple[int, int] | None = Field(default=None, description="(row, col) 0-based cell indices within the table")
    bundle: str | None = None
    role: str | None = None


class ReferenceBundle(Model):
    """A group of reference targets that belong to one reported finding."""

    id: str = Field(min_length=1)
    members: list[str] = Field(default_factory=list, description="reference target IDs")


class ReferenceSameResultGroup(Model):
    """Reference targets (or place keys) that report the same underlying number."""

    members: list[str] = Field(default_factory=list)
    ambiguous: bool = False


class ReferenceClaim(Model):
    """A main claim in an external reference with supporting sentence IDs and direct target IDs."""

    sentences: list[str] = Field(default_factory=list)
    direct_targets: list[str] = Field(default_factory=list)


class ExtractionReference(Model):
    """External reference JSON passed by path when evaluating a paper extraction (never stored in the repo)."""

    schema_version: Literal["1.0"] = "1.0"
    paper_id: str | None = None
    targets: list[ReferenceTarget] = Field(default_factory=list)
    bundles: list[ReferenceBundle] = Field(default_factory=list)
    same_results: list[ReferenceSameResultGroup] = Field(default_factory=list)
    main_claims: list[ReferenceClaim] = Field(default_factory=list)


class PrecisionRecall(Model):
    matched: int = Field(ge=0)
    predicted: int = Field(ge=0)
    reference: int = Field(ge=0)
    precision: float | None = Field(default=None, ge=0.0, le=1.0)
    recall: float | None = Field(default=None, ge=0.0, le=1.0)
    f1: float | None = Field(default=None, ge=0.0, le=1.0)


class PassageEval(Model):
    reference_passages: int = Field(ge=0)
    recalled_passages: int = Field(ge=0)
    recall: float | None = Field(default=None, ge=0.0, le=1.0)
    text_excluded_fraction: float | None = Field(default=None, ge=0.0, le=1.0)


class TargetEval(Model):
    overall: PrecisionRecall
    text: PrecisionRecall
    table: PrecisionRecall
    exact_value_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    unit_match_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    type_match_rate: float | None = Field(default=None, ge=0.0, le=1.0)


class BundleEval(Model):
    pairwise: PrecisionRecall
    role_accuracy: float | None = Field(default=None, ge=0.0, le=1.0)


class SameResultEval(Model):
    pairwise: PrecisionRecall
    ambiguous_pairs_excluded: int = Field(ge=0)


class MainClaimsEval(Model):
    sentences: PrecisionRecall
    direct_estimates: PrecisionRecall


class ExtractionCost(Model):
    calls: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    duration_s: float = Field(ge=0.0)


class ExtractionEvaluation(Model):
    """Deterministic score of an extraction stage (live or immutable snapshot) against an external reference."""

    schema_version: Literal["1.0"] = "1.0"
    package_id: str | None = None
    snapshot_number: int | None = Field(default=None, ge=1)
    extraction_sha256: str = Field(pattern=_HASH)
    reference_paper_id: str | None = None
    passages: PassageEval
    targets: TargetEval
    bundles: BundleEval
    same_results: SameResultEval
    main_claims: MainClaimsEval
    cost: ExtractionCost
