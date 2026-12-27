"""Opt-in Descriptive reproducibility check (descriptive.json).

Checks whether the authors' scripts in inputs/ implement the analyses described in the paper, using the
seven-dimension taxonomy of Cummins, Elson & DeVito (2026), "Descriptive Reproducibility"
(MetaArXiv 5439n_v1). Separate from deterministic comparison (comparison.json), Computational verdicts
(verdict.json), and the interpretive assessment (interpretation.json): never alters any of them.

Comparability with Jamie Cummins's CodeBot (github.com/JamieCummins/codebot):
  ReproCrowd dimension   CodeBot default dimension
  --------------------   -------------------------
  variable               Variable Specification
  test                   Test Specification
  parameter_model        Model Specification
  inference              Inference Criteria Specification
  sample                 Sample Specification
  coding                 (preprint taxonomy; not in CodeBot's 5 medical defaults)
  transformation         (preprint taxonomy; not in CodeBot's 5 medical defaults)

  ReproCrowd status      CodeBot match_status
  -----------------      --------------------
  consistent             match
  differs                mismatch
  unclear                mismatch (CodeBot folds insufficient info into mismatch)
  not_found_in_code      mismatch / empty code_value
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Annotated, Literal, get_args

from pydantic import ConfigDict, Field, ValidationInfo, model_validator

from .common import Model, Vetting

DescriptivePolicy = Literal["reprocrowd-descriptive/6", "reprocrowd-descriptive/5", "reprocrowd-descriptive/4", "reprocrowd-descriptive/3", "reprocrowd-descriptive/2", "reprocrowd-descriptive/1"]
DescriptiveTaxonomy = Literal["cummins-elson-devito-2026"]

MAX_CITED_LINES = 200

ADVISORY_NOTICE = (
    "Opt-in LLM-assisted descriptive reproducibility check comparing the paper's methods narrative against the "
    "authors' scripts in inputs/ along the seven dimensions of Cummins, Elson & DeVito (2026). "
    "Decision support for a human reviewer; does not alter comparison.json, verdict.json, or interpretation.json, "
    "and is not peer review or a certificate of scientific validity."
)

DescriptiveDimension = Literal[
    "variable",
    "coding",
    "test",
    "parameter_model",
    "inference",
    "transformation",
    "sample",
]

DIMENSION_ORDER: tuple[DescriptiveDimension, ...] = get_args(DescriptiveDimension)

#: Canonical (label, short_label, definition) for each dimension (single source of truth for prompt and report).
DIMENSIONS: dict[DescriptiveDimension, tuple[str, str, str]] = {
    "variable": (
        "Variable",
        "Var",
        "Variable identity and role assignment in the analysis (outcome/dependent variable, predictors/exposures, "
        "covariates, moderators, mediators, or swapped/omitted variables).",
    ),
    "coding": (
        "Coding",
        "Code",
        "Levels, recoding, or contrast schemes of variables (e.g., dummy vs effect coding, reference categories, "
        "binary 0/1 coding, or factor level ordering).",
    ),
    "test": (
        "Test",
        "Test",
        "Statistical test or model family used (e.g., multilevel vs fixed-effects regression, ANCOVA vs t-test, "
        "logistic vs linear model, Cox proportional-hazards, non-parametric test).",
    ),
    "parameter_model": (
        "Parameter / model",
        "Model",
        "Structural form and estimation settings of the model (random intercepts/slopes, interaction terms, "
        "ML vs REML, link function, robust/clustered SEs, Bayesian priors, chains, or iterations).",
    ),
    "inference": (
        "Inference",
        "Infer",
        "Decision rules and inferential criteria (alpha threshold, one- vs two-sided tests, confidence interval "
        "width/type, or multiple-comparison corrections such as Bonferroni vs Holm).",
    ),
    "transformation": (
        "Transformation",
        "Trans",
        "Variable derivation, composite scoring, reverse-scoring, centring/standardising, log/rank transforms, "
        "winsorisation, or missing-value imputation before analysis.",
    ),
    "sample": (
        "Sample",
        "Sample",
        "Which observations or participants enter the analysis (inclusion/exclusion rules, filtering bounds, "
        "missingness drop rules, deduplication, or subgrouping).",
    ),
}

DIMENSION_LABEL: dict[str, str] = {k: v[0] for k, v in DIMENSIONS.items()}
DIMENSION_SHORT_LABEL: dict[str, str] = {k: v[1] for k, v in DIMENSIONS.items()}

#: Dimensions under which two readers plausibly file the same discrepancy. A shared difference can cover an analysis's own
#: finding only on the same dimension or on one of these pairs.
NEIGHBOURING_DIMENSIONS: tuple[frozenset[DescriptiveDimension], ...] = (
    frozenset({"test", "parameter_model"}),
    frozenset({"coding", "transformation"}),
)


def comparable_dimensions(a: DescriptiveDimension, b: DescriptiveDimension) -> bool:
    return a == b or frozenset({a, b}) in NEIGHBOURING_DIMENSIONS


RowStatus = Literal["consistent", "differs", "not_found_in_code", "unclear"]
AnalysisId = Annotated[str, Field(pattern=r"^D\d{2,}$")]
DifferenceId = Annotated[int, Field(strict=True, ge=1, le=40)]
DimStatus = Literal["consistent", "differs", "unclear"]
CodeOnlyKind = Literal["analysis", "variant", "step"]
CodeQuotesPolicy = Literal["included", "withheld"]

ROW_STATUS_LABEL: dict[str, str] = {
    "consistent": "Consistent",
    "differs": "Differs",
    "not_found_in_code": "Not found in code",
    "unclear": "Unclear",
    "unverified": "Unverified",
}

CODE_ONLY_KIND_LABEL: dict[str, str] = {
    "analysis": "Unreported analysis",
    "variant": "Unreported variant",
    "step": "Undisclosed step",
}


# ---------- LLM output models (what the model produces) ----------


class PaperQuoteLlm(Model):
    """A grounded citation to a specific paper passage (or plain fulltext fallback)."""

    model_config = ConfigDict(json_schema_extra={"anyOf": [
        {"required": ["extraction", "passage"], "properties": {"extraction": {"type": "string"}, "passage": {"type": "string"}}},
        {"properties": {"extraction": {"type": "null"}, "passage": {"type": "null"}}},
    ]})

    @model_validator(mode="after")
    def _paired_locator(self, info: ValidationInfo):
        if (self.extraction is None) != (self.passage is None) and not (info.context or {}).get("ground_citations"):
            raise ValueError("extraction and passage must be supplied together")
        return self

    extraction: str | None = Field(
        default=None,
        max_length=120,
        description="extraction resource name (e.g. 'ex-paper-jats'); required when structured extractions are provided, null only for plain fulltext",
    )
    passage: str | None = Field(
        default=None,
        max_length=120,
        description="passage ID within that extraction (e.g. 'sec2.p1.s1', 'tab1'); required when extraction is set",
    )
    quote: str = Field(
        min_length=1,
        max_length=500,
        description="concise verbatim quote from the cited passage (ideally <= 300 chars; join pieces with ' … ')",
    )


class CodeCitationLlm(Model):
    """A grounded citation to specific lines of one supplied author script."""

    path: str = Field(
        min_length=1,
        max_length=300,
        description="exact package-relative script path as shown in the prompt (e.g. 'inputs/analysis.R')",
    )
    line_start: int = Field(json_schema_extra={"minimum": 1}, description="first 1-based line number (from the L<n> prefix in the prompt)")
    line_end: int = Field(json_schema_extra={"minimum": 1}, description="last 1-based line number (inclusive)")
    quote: str = Field(
        min_length=1,
        max_length=300,
        description="concise verbatim code snippet from the cited lines (ideally <= 200 chars; join pieces with ' … ')",
    )

    @model_validator(mode="after")
    def _valid_range(self, info: ValidationInfo):
        # During generation only, let the grounding pass try to recover bad line numbers from the quote.
        if (info.context or {}).get("ground_citations"):
            return self
        if self.line_start < 1:
            raise ValueError("line numbers start at 1")
        if self.line_end < self.line_start:
            raise ValueError("line_end must be >= line_start")
        if self.line_end - self.line_start + 1 > MAX_CITED_LINES:
            raise ValueError(f"a single citation may span at most {MAX_CITED_LINES} lines")
        return self


class _DimensionEvidence(Model):
    """Citation rules shared by provider responses and stored assessments."""

    status: DimStatus
    model_config = ConfigDict(json_schema_extra={"allOf": [
        {"if": {"properties": {"status": {"enum": ["differs", "unclear"]}}},
         "then": {"required": ["paper_evidence"], "properties": {"paper_evidence": {"minItems": 1}}}},
        {"if": {"properties": {"status": {"const": "differs"}}},
         "then": {"required": ["code_evidence"], "properties": {"code_evidence": {"minItems": 1}}}},
    ]})

    @model_validator(mode="after")
    def _evidence_requirements(self):
        if self.status == "differs":
            if not self.paper_evidence:
                raise ValueError("a differing dimension must cite at least one paper_evidence quote")
            if not self.code_evidence:
                raise ValueError("a differing dimension must cite at least one code_evidence location")
        elif self.status == "unclear":
            if not self.paper_evidence:
                raise ValueError("an unclear dimension must cite at least one paper_evidence quote")
        return self


# The provider always produces the current policy. On disk, gate the same rules
# on the enclosing policy so that older assessments still validate.
_CURRENT_DIMENSION_RULES = {"allOf": [
    {"if": {"properties": {"status": {"enum": ["differs", "unclear"]}}},
     "then": {"required": ["paper_evidence", "code_evidence"],
              "properties": {"paper_evidence": {"minItems": 1}, "code_evidence": {"minItems": 1}}}},
    {"if": {"properties": {"status": {"const": "unclear"}}},
     "then": {"required": ["note"], "properties": {"note": {"type": "string", "pattern": r"\S"}}}},
]}


class DimensionCheckLlm(_DimensionEvidence):
    """Comparison of one Cummins, Elson & DeVito dimension for a reported analysis."""

    model_config = ConfigDict(json_schema_extra=_CURRENT_DIMENSION_RULES)

    dimension: DescriptiveDimension
    paper_says: str = Field(min_length=1, max_length=400, description="plain-language summary of what the paper describes for this dimension")
    code_does: str = Field(
        min_length=1,
        max_length=400,
        description="plain-language summary of what the code implements (or omits) for this dimension, without copying raw lines of code",
    )
    note: str | None = Field(default=None, max_length=500, description="required for unclear: which missing fact would decide whether the stated claim matches?")
    paper_evidence: list[PaperQuoteLlm] = Field(default_factory=list)
    code_evidence: list[CodeCitationLlm] = Field(default_factory=list)


def _check_matched_dimensions(dimensions: list[DimensionCheckLlm] | list[DimensionCheck]) -> None:
    """Policy 3 requires a specific, evidenced reason for uncertainty on a matched analysis."""
    if not dimensions:
        raise ValueError("a matched analysis must assess at least one dimension")
    for dim in dimensions:
        if dim.status == "unclear":
            if not dim.code_evidence:
                raise ValueError("an unclear dimension must cite at least one code_evidence location")
            if not (dim.note or "").strip():
                raise ValueError("an unclear dimension must explain the unresolved fact in note")


class _SharedRule(Model):
    id: DifferenceId
    dimension: DescriptiveDimension
    paper_says: str = Field(min_length=1, max_length=400)
    code_does: str = Field(min_length=1, max_length=400)


class SharedDifferenceLlm(_SharedRule):
    """One contradiction that several analyses share. Reference its id from every affected analysis."""
    paper_evidence: list[PaperQuoteLlm] = Field(min_length=1)
    code_evidence: list[CodeCitationLlm] = Field(min_length=1)


class ReportedAnalysisLlm(Model):
    """One statistical analysis (or homogeneous group of analyses) reported in the paper."""

    model_config = ConfigDict(json_schema_extra={
        "if": {"properties": {"found_in_code": {"const": True}}},
        "then": {"required": ["dimensions", "code_evidence"],
                 "properties": {"dimensions": {"minItems": 1}, "code_evidence": {"minItems": 1}}},
        "else": {"properties": {"dimensions": {"maxItems": 0}, "code_evidence": {"maxItems": 0}}},
    })

    title: str = Field(min_length=1, max_length=200, description="short descriptive title of the reported analysis")
    paper_description: str = Field(min_length=1, max_length=500, description="concise summary of the analysis as described in the paper")
    found_in_code: bool = Field(description="false if no implementation of this reported analysis was found in the supplied scripts")
    summary: str = Field(
        min_length=1,
        max_length=1000,
        description="plain-language synthesis of correspondence or discrepancies (do not paste raw lines of code)",
    )
    shared_difference_ids: list[DifferenceId] = Field(default_factory=list, max_length=40)
    dimensions: list[DimensionCheckLlm] = Field(
        default_factory=list,
        max_length=7,
        description="dimensions actually assessed for this analysis (each dimension at most once; omit when found_in_code is false)",
    )
    paper_evidence: list[PaperQuoteLlm] = Field(min_length=1, description="at least one paper quote describing this analysis")
    code_evidence: list[CodeCitationLlm] = Field(
        default_factory=list,
        description="primary script location(s) implementing this analysis (required when found_in_code is true)",
    )

    @model_validator(mode="after")
    def _check_analysis(self):
        dims = [d.dimension for d in self.dimensions]
        if len(dims) != len(set(dims)):
            raise ValueError("each dimension may appear at most once per reported analysis")
        if self.found_in_code and not self.code_evidence:
            raise ValueError("reported analysis with found_in_code=true must include at least one code_evidence citation")
        if self.found_in_code:
            _check_matched_dimensions(self.dimensions)
        if not self.found_in_code and (self.dimensions or self.code_evidence):
            raise ValueError("reported analysis with found_in_code=false must leave dimensions and code_evidence empty")
        return self


class CodeOnlyItemLlm(Model):
    """An analysis, variant, or undisclosed processing step present in the code but not described in the paper."""

    title: str = Field(min_length=1, max_length=200)
    kind: CodeOnlyKind = Field(description="analysis: separate unreported analysis; variant: unreported model/subgroup variant; step: undisclosed processing inside a described analysis")
    dimension: DescriptiveDimension | None = Field(default=None, description="relevant dimension (especially for kind='step')")
    description: str = Field(
        min_length=1,
        max_length=1000,
        description="plain-language explanation of what this code does and why it appears undescribed in the paper (do not paste raw lines of code)",
    )
    code_evidence: list[CodeCitationLlm] = Field(min_length=1)


class DataCorrectionLlm(Model):
    """A question about a data correction or known fault absent from the supplied paper text."""

    description: str = Field(min_length=1, max_length=500, description="What the script does or its comment states")
    question: str = Field(min_length=1, max_length=300, description="Neutral question for the authors")
    code_evidence: list[CodeCitationLlm] = Field(min_length=1)


class DescriptiveLlmOutput(Model):
    """Structured JSON returned by the descriptive-reproducibility prompt."""

    summary: str = Field(min_length=1, max_length=2000, description="concise plain-text synthesis of overall paper-to-code alignment and key discrepancies")
    shared_differences: list[SharedDifferenceLlm] = Field(default_factory=list, max_length=40)
    reported_analyses: list[ReportedAnalysisLlm] = Field(default_factory=list, max_length=40)
    data_corrections: list[DataCorrectionLlm] = Field(default_factory=list, max_length=10)
    code_only: list[CodeOnlyItemLlm] = Field(default_factory=list, max_length=20)


class InventoryAnalysisLlm(Model):
    """One statistical analysis reported in the paper, inventoried before seeing author scripts (Phase 1)."""

    title: str = Field(min_length=1, max_length=200, description="short descriptive title using the paper's model, table, or figure labels")
    paper_description: str = Field(min_length=1, max_length=500, description="concise summary of the analysis as described in the paper")
    paper_evidence: list[PaperQuoteLlm] = Field(min_length=1, description="at least one paper quote locating and describing this analysis")


class DescriptiveInventoryLlmOutput(Model):
    """Structured JSON returned by Phase 1 (paper-only inventory) of the descriptive check."""

    reported_analyses: list[InventoryAnalysisLlm] = Field(max_length=40)


class BatchReportedAnalysisLlm(ReportedAnalysisLlm):
    """One assigned Phase-1 analysis evaluated against author scripts in a Phase-2 batch."""

    inventory_index: int = Field(strict=True, ge=0, le=39, description="exact 0-based inventory_index from the Phase-1 paper inventory")


class DescriptiveBatchLlmOutput(Model):
    """Structured JSON returned by a Phase-2 analysis batch of the descriptive check."""

    reported_analyses: list[BatchReportedAnalysisLlm] = Field(min_length=1, max_length=40)


InventoryIndex = Annotated[int, Field(strict=True, ge=0, le=39)]


class SharedDifferenceExtrasLlm(SharedDifferenceLlm):
    """One contradiction that several Phase-1 analyses share, through an upstream step or a choice repeated in each one's code."""

    affected_inventory_indices: list[InventoryIndex] = Field(
        min_length=2,
        max_length=40,
        json_schema_extra={"uniqueItems": True},
        description="distinct 0-based inventory_index values of the Phase-1 analyses that actually use the result of this step or repeat this choice",
    )

    @model_validator(mode="after")
    def _distinct_indices(self):
        if len(set(self.affected_inventory_indices)) != len(self.affected_inventory_indices):
            raise ValueError("affected_inventory_indices must list distinct inventory indices")
        return self


class DescriptiveExtrasLlmOutput(Model):
    """Structured JSON returned by the Phase-2 extras pass (shared differences, code-only items, data corrections, overview)."""

    summary: str = Field(
        min_length=1,
        max_length=2000,
        description="concise plain-text cross-cutting synthesis of overall paper-to-code alignment, shared discrepancies, and extra code",
    )
    shared_differences: list[SharedDifferenceExtrasLlm] = Field(default_factory=list, max_length=40)
    data_corrections: list[DataCorrectionLlm] = Field(default_factory=list, max_length=10)
    code_only: list[CodeOnlyItemLlm] = Field(default_factory=list, max_length=20)


class SameCauseLlm(Model):
    """Whether one shared difference fully accounts for one finding recorded on a single analysis."""

    finding: int = Field(strict=True, ge=1, description="number of the finding, as listed")
    shared_difference_id: DifferenceId | None = Field(
        description="id of the candidate shared difference that is the same discrepancy, or null when none fully accounts for the finding")


class DescriptiveSameCauseLlmOutput(Model):
    """Structured JSON returned by Phase 3 (same-cause matching) of the descriptive check."""

    matches: list[SameCauseLlm] = Field(min_length=1, max_length=280, description="exactly one entry for each listed finding")


# ---------- Stored artifact models (descriptive.json) ----------


class PaperQuote(Model):
    """Stored paper citation verified against the excerpts sent to the model."""

    extraction: str | None = None
    passage: str | None = None
    quote: str | None = Field(default=None, min_length=1, max_length=500,
                              description="the paper's words; null in the shareable ZIP's copy, which doesn't redistribute the paper's text "
                                          "(extraction and passage still locate it)")
    verbatim: bool = Field(description="true if every part of quote matched the cited passage word for word (ignoring case, spacing, quote/dash style)")


class CodeCitation(Model):
    """Stored script citation bound to the file's SHA-256 and exact lines; quote text is stored only when redistribution is allowed."""

    path: str = Field(min_length=1, max_length=300)
    sha256: str = Field(description="SHA-256 of the cited script file as inspected")
    line_start: int = Field(ge=1, description="1-based start line in the file (or within the code cell for notebooks)")
    line_end: int = Field(ge=1, description=f"Inclusive end line in the file or notebook cell. Consumers must validate line_start <= line_end < line_start + {MAX_CITED_LINES} separately.")
    cell: int | None = Field(default=None, ge=1, description="1-based notebook cell index for Jupyter notebooks (.ipynb); null for plain-text scripts")
    verbatim: bool = Field(description="true if the model's quote matched the cited lines of this file word for word before any withholding")
    quote: str | None = Field(
        default=None,
        max_length=300,
        description="verbatim code snippet when source licence allows redistribution (redistribution_allowed == 'yes'); null when withheld",
    )

    @model_validator(mode="after")
    def _valid_range(self):
        if self.line_end < self.line_start:
            raise ValueError("line_end must be >= line_start")
        if self.line_end - self.line_start + 1 > MAX_CITED_LINES:
            raise ValueError(f"a single citation may span at most {MAX_CITED_LINES} lines")
        return self


class DimensionCheck(_DimensionEvidence):
    """Only the backend can mark a dimension unverified."""

    model_config = ConfigDict(json_schema_extra={"allOf": [
        *_DimensionEvidence.model_config["json_schema_extra"]["allOf"],
        {"if": {"properties": {"status": {"const": "unverified"}}},
         "then": {"required": ["note"], "properties": {
             "note": {"type": "string", "pattern": r"\S"},
             "code_evidence": {"maxItems": 0}, "paper_evidence": {"maxItems": 0},
         }}},
    ]})
    status: DimStatus | Literal["unverified"]

    dimension: DescriptiveDimension
    paper_says: str
    code_does: str
    note: str | None = None
    paper_evidence: list[PaperQuote] = Field(default_factory=list)
    code_evidence: list[CodeCitation] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_unverified(self):
        if self.status == "unverified" and (not (self.note or "").strip() or self.code_evidence or self.paper_evidence):
            raise ValueError("unverified dimensions need a reason and cannot present evidence")
        return self


class SharedDimensionCheck(DimensionCheck):
    """A difference found on one analysis that a shared difference fully accounts for."""

    status: Literal["differs"]
    shared_difference_id: DifferenceId = Field(description="the shared difference that is the same discrepancy")


def derive_row_status(found_in_code: bool, dims: list[DimensionCheck], *, evidence_unverified: bool = False,
                      shared: Iterable[DescriptiveDimension] = ()) -> tuple[RowStatus, list[DescriptiveDimension]]:
    """An analysis differs through a finding of its own or through a shared difference. ``shared``: the dimensions of the
    shared differences that affect it."""
    if not found_in_code:
        return "not_found_in_code", []
    if len({d.dimension for d in dims}) != len(dims):
        raise ValueError("each dimension may appear at most once per reported analysis")
    differing = list(dict.fromkeys([*(d.dimension for d in dims if d.status == "differs"), *shared]))
    if differing:
        return "differs", differing
    if evidence_unverified or not dims or any(d.status in ("unclear", "unverified") for d in dims):
        return "unclear", []
    return "consistent", []


class SharedDifference(_SharedRule):
    """A verified difference that several analyses share, through a common step or a choice repeated in their code."""
    affected_analyses: list[AnalysisId] = Field(min_length=2, max_length=40, json_schema_extra={"uniqueItems": True})
    paper_evidence: list[PaperQuote] = Field(min_length=1)
    code_evidence: list[CodeCitation] = Field(min_length=1)

    @model_validator(mode="after")
    def _distinct_analyses(self):
        if len(set(self.affected_analyses)) != len(self.affected_analyses):
            raise ValueError("a shared difference must link to distinct analyses")
        return self


class ReportedAnalysis(Model):
    """Stored row for one paper-reported analysis; id, status, and differing_dimensions are derived by the backend."""

    model_config = ConfigDict(json_schema_extra={
        "if": {"required": ["evidence_unverified"], "properties": {"evidence_unverified": {"const": True}}},
        "else": {"properties": {"paper_evidence": {"minItems": 1}}},
    })

    id: AnalysisId
    title: str
    paper_description: str
    status: RowStatus = Field(description="backend-derived from found_in_code, the statuses in dimensions and the linked shared differences: "
                                          "an analysis that a shared difference affects differs")
    differing_dimensions: list[DescriptiveDimension] = Field(default_factory=list, description="backend-derived list of the dimensions judged 'differs' and those of the linked shared differences")
    summary: str
    shared_difference_ids: list[DifferenceId] = Field(default_factory=list, max_length=40, json_schema_extra={"uniqueItems": True})
    dimensions: list[DimensionCheck] = Field(default_factory=list, description="assessment of the analysis itself; a 'differs' here is a discrepancy specific to this analysis")
    shared_dimensions: list[SharedDimensionCheck] = Field(
        default_factory=list, max_length=7,
        description="findings on this analysis that restate a shared difference; the discrepancy is reported and counted once, "
                    "under that shared difference")
    evidence_unverified: bool = Field(default=False, description="A primary citation side failed, but a dimension remains supported")
    paper_evidence: list[PaperQuote]
    code_evidence: list[CodeCitation] = Field(default_factory=list)


    @model_validator(mode="after")
    def _check_derived(self):
        assessed = [*self.dimensions, *self.shared_dimensions]
        if self.evidence_unverified:
            if self.paper_evidence and self.code_evidence:
                raise ValueError("unverified analysis evidence requires a missing side")
            if not any(d.status != "unverified" for d in assessed) or any(
                d.status != "unverified" and (not (self.paper_evidence or d.paper_evidence) or not (self.code_evidence or d.code_evidence))
                for d in assessed
            ):
                raise ValueError("an analysis with unverified evidence requires independently supported dimensions")
        elif not self.paper_evidence or (assessed and not self.code_evidence):
            raise ValueError("missing analysis evidence")
        if not self.shared_difference_ids:  # with links, Descriptive checks it: the row doesn't hold the linked dimensions
            self.check_status()
        dims = [d.dimension for d in assessed]
        if len(set(dims)) != len(dims):
            raise ValueError("each dimension may appear at most once per reported analysis")
        return self

    def derived_status(self, shared: Iterable[DescriptiveDimension] = ()) -> tuple[RowStatus, list[DescriptiveDimension]]:
        return derive_row_status(bool(self.code_evidence) or self.evidence_unverified, self.dimensions,
                                 evidence_unverified=self.evidence_unverified, shared=shared)

    def check_status(self, shared: Iterable[DescriptiveDimension] = ()) -> None:
        if (self.status, self.differing_dimensions) != self.derived_status(shared):
            raise ValueError("stored analysis status or differing dimensions disagree with the evidence")


class CodeOnlyItem(Model):
    """Stored item implemented in author code but not described in the paper."""

    id: str = Field(pattern=r"^C\d{2,}$")
    title: str
    kind: CodeOnlyKind
    dimension: DescriptiveDimension | None = None
    description: str
    code_evidence: list[CodeCitation] = Field(min_length=1)


class DataCorrection(Model):
    description: str
    question: str
    paper_disclosure: Literal["Not described in the supplied paper text."] = "Not described in the supplied paper text."
    code_evidence: list[CodeCitation] = Field(min_length=1)


class InspectedScript(Model):
    path: str
    sha256: str
    language: str
    lines: int = Field(ge=0)


class OmittedScript(Model):
    path: str
    reason: str


class DescriptiveBudgets(Model):
    """Character budgets the prompt was built with (service config [descriptive], or the request's override)."""

    paper: int = Field(ge=1, description="characters of paper text")
    code: int = Field(ge=1, description="characters of numbered author scripts in total")
    script: int = Field(ge=1, description="characters of one numbered author script")


#: Budgets of checks written before they were recorded (fixed in the code then).
LEGACY_BUDGETS = DescriptiveBudgets(paper=120_000, code=200_000, script=80_000)


class DescriptiveCoverage(Model):
    """Which paper sources and author scripts were actually inspected vs omitted due to size or budget limits."""

    # A missing omitted list has the same meaning as an empty one.
    model_config = ConfigDict(json_schema_extra={
        "if": {"properties": {"paper_complete": {"const": True}, "omitted": {"maxItems": 0}, "dropped": {"maxItems": 0}}},
        "then": {"properties": {"complete": {"const": True}}},
        "else": {"properties": {"complete": {"const": False}}},
    })

    paper_sources: list[str] = Field(default_factory=list)
    paper_complete: bool
    scripts: list[InspectedScript] = Field(default_factory=list)
    omitted: list[OmittedScript] = Field(default_factory=list)
    dropped: list[str] = Field(default_factory=list, description="Reasons for discarding analysis or code-only findings")
    dropped_questions: int = Field(default=0, ge=0, description="Malformed or unverified author questions omitted separately from scoring")
    repaired_citations: int = Field(default=0, ge=0)
    omitted_citations: int = Field(default=0, ge=0, description="Individual citations that failed grounding")
    complete: bool = Field(description="Full sources and no discarded analysis or code-only findings")
    budgets: DescriptiveBudgets | None = Field(default=None, description="character budgets used; null: written before they were "
                                                                          "recorded, with paper 120,000, code 200,000, per script 80,000")

    @model_validator(mode="after")
    def _check_complete(self):
        expected = self.paper_complete and not self.omitted and not self.dropped
        if self.complete != expected:
            raise ValueError(f"complete must be {expected} for this source and evidence coverage")
        return self


class DescriptiveBasis(Model):
    """Inputs and quote-redistribution policy this check was generated from; any drift makes descriptive.json stale."""

    policy: DescriptivePolicy = "reprocrowd-descriptive/1"  # older files could omit this field
    track: Literal["original_code"] = "original_code"
    paper_sha256: str = Field(description="canonical digest of the paper sources (extractions or text fulltexts) inspected")
    code_sha256: str = Field(description="canonical digest of the sorted (path, sha256) set of inspected scripts plus omitted (path, reason) pairs")
    code_quotes: CodeQuotesPolicy = Field(description="'included' iff license_info.redistribution_allowed == 'yes', else 'withheld'")
    created_at: datetime


class DescriptiveProvenance(Model):
    """Which LLM profile, model, prompt template, and context digest produced this check."""

    llm_call_id: str = Field(description="id under llm-calls/ for full prompt/output audit trail (local only, never archived)")
    sub_call_ids: list[str] = Field(
        default_factory=list,
        description="additional ids under llm-calls/ for parallel map-reduce phase calls (local only, never archived)",
    )
    profile: str
    model: str = Field(description="requested model, passed to the CLI; runs without one are refused, so it is empty only in records made before that")
    model_used: str | None = Field(default=None, description="primary model identified from the CLI's modelUsage, if known")
    effort: str
    vetting: Vetting | None = Field(default=None, description="advisory decision recorded at the time, absent in older records")
    template: Literal["default", "custom"]
    instructions: str = ""
    generated_at: datetime
    duration_ms: int = Field(ge=0)
    context_sha256: str = Field(description="SHA-256 of the prompt context sent to the model (for audit)")


class Descriptive(Model):
    """descriptive.json: opt-in Descriptive reproducibility check (paper narrative vs authors' scripts)."""

    model_config = ConfigDict(json_schema_extra={
        "allOf": [{
            "if": {"required": ["policy"], "properties": {
                "policy": {"enum": ["reprocrowd-descriptive/5", "reprocrowd-descriptive/6"]},
                "basis": {"required": ["policy"], "properties": {"policy": {"enum": ["reprocrowd-descriptive/5", "reprocrowd-descriptive/6"]}}},
            }},
            "else": {"properties": {
                "shared_differences": {"maxItems": 0},
                "reported_analyses": {"items": {"properties": {"shared_difference_ids": {"maxItems": 0}}}},
                "counts": {"properties": {"shared_differences": {"const": 0}}},
            }},
        }, {
            "if": {"required": ["policy"], "properties": {
                "policy": {"const": "reprocrowd-descriptive/6"},
                "basis": {"required": ["policy"], "properties": {"policy": {"const": "reprocrowd-descriptive/6"}}},
            }},
            "then": {"properties": {"reported_analyses": {"items": {"allOf": [{
                "if": {"required": ["shared_dimensions"], "properties": {"shared_dimensions": {"minItems": 1}}},
                "then": {"required": ["shared_difference_ids"], "properties": {"shared_difference_ids": {"minItems": 1}}},
            }, {
                "if": {"required": ["shared_difference_ids"], "properties": {"shared_difference_ids": {"minItems": 1}}},
                "then": {"required": ["differing_dimensions"], "properties": {"status": {"const": "differs"}, "differing_dimensions": {"minItems": 1}}},
            }]}}}},
            "else": {"properties": {"reported_analyses": {"items": {"properties": {"shared_dimensions": {"maxItems": 0}}}}}},
        }],
        "if": {"required": ["policy"], "properties": {"policy": {"enum": ["reprocrowd-descriptive/3", "reprocrowd-descriptive/4", "reprocrowd-descriptive/5", "reprocrowd-descriptive/6"]}}},
        "then": {"properties": {"reported_analyses": {"items": {
            "if": {"properties": {"status": {"const": "not_found_in_code"}}},
            "then": {"properties": {"dimensions": {"maxItems": 0}, "shared_dimensions": {"maxItems": 0}, "code_evidence": {"maxItems": 0},
                                    "shared_difference_ids": {"maxItems": 0}, "paper_evidence": {"minItems": 1}, "evidence_unverified": {"const": False}}},
            "else": {"required": ["dimensions", "code_evidence"], "properties": {
                "dimensions": {"items": _CURRENT_DIMENSION_RULES},
            }, "anyOf": [{"properties": {"dimensions": {"minItems": 1}}},
                         {"required": ["shared_dimensions"], "properties": {"shared_dimensions": {"minItems": 1}}}],
                "if": {"required": ["evidence_unverified"], "properties": {"evidence_unverified": {"const": True}}},
                "then": {"properties": {"status": {"enum": ["differs", "unclear"]}}},
                "else": {"properties": {"code_evidence": {"minItems": 1}, "paper_evidence": {"minItems": 1}}},
            },
        }}}},
    })

    schema_version: Literal["1.7"] = "1.7"
    policy: DescriptivePolicy = "reprocrowd-descriptive/1"  # older files could omit this field
    taxonomy: DescriptiveTaxonomy = "cummins-elson-devito-2026"
    advisory_notice: str = ADVISORY_NOTICE
    basis: DescriptiveBasis
    provenance: DescriptiveProvenance
    coverage: DescriptiveCoverage
    summary: str
    counts: dict[RowStatus | Literal["shared_differences"], int]
    shared_differences: list[SharedDifference] = Field(default_factory=list, max_length=40)
    reported_analyses: list[ReportedAnalysis] = Field(default_factory=list)
    data_corrections: list[DataCorrection] = Field(default_factory=list, max_length=10)
    code_only: list[CodeOnlyItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_policies(self):
        if self.policy != self.basis.policy:
            raise ValueError("policy must match basis.policy")
        if self.policy not in ("reprocrowd-descriptive/1", "reprocrowd-descriptive/2"):
            for row in self.reported_analyses:
                if (row.code_evidence or row.evidence_unverified) and (row.dimensions or not row.shared_dimensions):
                    _check_matched_dimensions(row.dimensions)
        dimensions = [dim for row in self.reported_analyses for dim in [*row.dimensions, *row.shared_dimensions]]
        shared = {item.id: item for item in self.shared_differences}
        if len(shared) != len(self.shared_differences) or len(shared) != self.counts.get("shared_differences", 0):
            raise ValueError("shared differences must have unique ids and be counted once")
        if shared and self.policy not in ("reprocrowd-descriptive/5", "reprocrowd-descriptive/6"):
            raise ValueError("shared differences require Descriptive policy 5 or later")
        if self.policy != "reprocrowd-descriptive/6" and any(row.shared_dimensions for row in self.reported_analyses):
            raise ValueError("shared_dimensions require Descriptive policy 6")
        if self.policy in ("reprocrowd-descriptive/5", "reprocrowd-descriptive/6"):
            for status in get_args(RowStatus):
                if self.counts.get(status, 0) != sum(r.status == status for r in self.reported_analyses):
                    raise ValueError(f"{status} count must match the analyses")
        for row in self.reported_analyses:
            refs = row.shared_difference_ids
            if len(set(refs)) != len(refs) or set(refs) - shared.keys() or (refs and row.status == "not_found_in_code"):
                raise ValueError("invalid shared difference reference")
            if any(d.shared_difference_id not in refs or not comparable_dimensions(d.dimension, shared[d.shared_difference_id].dimension)
                   for d in row.shared_dimensions):
                raise ValueError("a covered finding must name a shared difference that is linked to its analysis and on a comparable dimension")
            if refs:  # up to policy 5, an analysis was judged apart from the shared differences that affect it
                row.check_status([shared[k].dimension for k in refs] if self.policy == "reprocrowd-descriptive/6" else ())
        for key, finding in shared.items():
            affected = [row.id for row in self.reported_analyses if key in row.shared_difference_ids]
            if sorted(affected) != sorted(finding.affected_analyses):  # the schema requires distinct ids, not an order
                raise ValueError("shared difference must list exactly the analyses that reference it")
        claims = [*self.reported_analyses, *dimensions, *self.shared_differences]
        citations = [ev for item in [*claims, *self.code_only, *self.data_corrections] for ev in item.code_evidence]
        if self.policy in ("reprocrowd-descriptive/4", "reprocrowd-descriptive/5", "reprocrowd-descriptive/6"):
            if not self.coverage.dropped and (any(dim.status == "unverified" for dim in dimensions) or any(r.evidence_unverified for r in self.reported_analyses)):
                raise ValueError("coverage must identify unverified dimensions")
            if any(not ev.verbatim for ev in citations) or any(
                not q.verbatim and not (q.extraction and q.passage) for item in claims for q in item.paper_evidence
            ):
                raise ValueError("only verified citations may be stored as evidence")
        if self.basis.code_quotes == "withheld" and any(ev.quote is not None for ev in citations):
            raise ValueError("stored code citations must have quote=null when basis.code_quotes == 'withheld'")
        return self


def count_phrases(counts: dict[str, int], shared: int, specific: int, *, material: str = "") -> list[str]:
    """The results in words: the discrepancies first, each counted once, then the analyses without one. ``specific``: the
    findings on single analyses that no shared difference accounts for."""
    n = {k: counts.get(k, 0) for k in get_args(RowStatus)}
    found, total = shared + specific, sum(n.values())
    lead = "no discrepancies" if not found else (
        f"{found} discrepanc{'y' if found == 1 else 'ies'} affecting {n['differs']} of {total} {'analysis' if total == 1 else 'analyses'}")
    if shared:
        lead += f" ({shared} shared by several analyses, {specific} specific to one analysis)"
    return [lead, f"{n['consistent']} consistent{material}", f"{n['not_found_in_code']} not found in code", f"{n['unclear']} unclear"]
