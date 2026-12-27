"""External reference and deterministic scoring schemas for standalone paper extraction."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StrictFloat, StrictInt, model_validator

from .common import Model
from .curation import TargetType

_HASH = r"^sha256:[0-9a-f]{64}$"
_NonNegInt = Annotated[int, Field(ge=0)]
_FiniteFloat = Annotated[StrictFloat, Field(allow_inf_nan=False)]
_RefExpected = _FiniteFloat | StrictInt | str | list[list[str]] | None

_REF_TARGET_SCHEMA_EXTRA = {
    "allOf": [
        {
            "if": {"properties": {"type": {"const": "number"}}},
            "then": {"properties": {"expected": {"anyOf": [{"type": "number"}, {"type": "string", "pattern": r"\S"}]}}, "required": ["expected"]},
        },
        {
            "if": {"properties": {"type": {"const": "categorical"}}},
            "then": {"properties": {"expected": {"type": "string", "pattern": r"\S"}}, "required": ["expected"]},
        },
        {
            "if": {"properties": {"type": {"const": "table"}, "cell": {"type": "array"}}},
            "then": {"properties": {"expected": {"anyOf": [{"type": "number"}, {"type": "string", "pattern": r"\S"}]}}, "required": ["expected"]},
        },
        {
            "if": {"properties": {"type": {"const": "table"}, "cell": {"type": "null"}}},
            "then": {
                "properties": {"expected": {"type": "array", "minItems": 1, "items": {"type": "array", "items": {"type": "string"}}}},
                "required": ["expected"],
            },
        },
        {
            "if": {"properties": {"type": {"const": "figure"}}},
            "then": {"properties": {"expected": {"type": "null"}}},
        },
    ]
}


class ReferenceTarget(Model):
    """One expected result in an external extraction reference (matched by place and value, never by id)."""

    model_config = {"extra": "forbid", "json_schema_extra": _REF_TARGET_SCHEMA_EXTRA}

    id: str | None = None
    type: TargetType = "number"
    expected: _RefExpected = None
    unit: str | None = None
    extraction: str | None = Field(default=None, description="extraction name to scope refs in multi-document packages")
    refs: list[str] = Field(default_factory=list, description="passage IDs where this result is reported")
    table_label: str | None = Field(default=None, description="table label when referring to a table or table cell")
    cell: tuple[_NonNegInt, _NonNegInt] | None = Field(default=None, description="(row, col) 0-based cell indices within the table")
    bundle: str | None = None
    role: str | None = None

    @model_validator(mode="after")
    def _validate_expected_for_type(self) -> ReferenceTarget:
        exp = self.expected
        if self.type == "number":
            if isinstance(exp, bool) or not isinstance(exp, (int, float, str)) or (isinstance(exp, str) and not exp.strip()):
                raise ValueError("number reference targets require a numeric or non-empty string expected value")
        elif self.type == "categorical":
            if not isinstance(exp, str) or not exp.strip():
                raise ValueError("categorical reference targets require a non-empty string expected value")
        elif self.type == "table":
            if self.cell is not None:
                if isinstance(exp, bool) or not isinstance(exp, (int, float, str)) or (isinstance(exp, str) and not exp.strip()):
                    raise ValueError("table-cell reference targets require a scalar expected value")
            elif not isinstance(exp, list) or not exp or not any(row for row in exp):
                raise ValueError("table reference targets without cell require a non-empty 2D expected matrix")
        elif self.type == "figure":
            if exp is not None:
                raise ValueError("figure reference targets must not specify an expected value")
        return self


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
