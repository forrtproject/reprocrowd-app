"""Opt-in LLM-assisted interpretive reporting pass (interpretation.json).

Separate from deterministic comparison (comparison.json) and Track A verdicts (verdict.json): never alters
their counts or statuses. Every claim assessment, false-assurance flag and paper-error candidate cites at least one
evidence excerpt; scope notes may cite none. Target IDs, paper passage refs and evidence locators are checked against
what the model was sent.
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field, model_validator

from .common import Model, Vetting
from .curation import Ref

InterpretationAudience = Literal["readers", "authors", "reviewers"]
InterpretationPolicy = Literal["reprocrowd-interpretation/3", "reprocrowd-interpretation/2", "reprocrowd-interpretation/1"]

ADVISORY_NOTICE = (
    "Opt-in LLM-assisted interpretive assessment grounded in cited evidence from the available checks of this paper. "
    "Separate from and does not alter the deterministic comparison (comparison.json) or original-code verdict (verdict.json). "
    "Not peer review and not a certificate of scientific validity."
)

OverallAssessment = Literal[
    "methods_only",
    "conclusions_supported",
    "conclusions_supported_with_caveats",
    "conclusions_partially_supported",
    "conclusions_not_supported",
    "unassessable_blocked",
]

OVERALL_LABEL: dict[str, str] = {
    "methods_only": "Methods only",
    "conclusions_supported": "Conclusions supported",
    "conclusions_supported_with_caveats": "Conclusions supported with caveats",
    "conclusions_partially_supported": "Conclusions partially supported",
    "conclusions_not_supported": "Conclusions not supported",
    "unassessable_blocked": "Unassessable / blocked",
}

ReproducibilityClass = Literal[
    "not_reproduced",
    "blocked_or_unverifiable",
    "reproduced_with_caveat",
    "reproduced_minor_difference",
]

REPRODUCIBILITY_LABEL: dict[str, str] = {
    "not_reproduced": "Not reproduced",
    "blocked_or_unverifiable": "Blocked / unverifiable",
    "reproduced_with_caveat": "Reproduced with caveat",
    "reproduced_minor_difference": "Minor difference",
}

DiscrepancyCategory = Literal[
    "genuine_numerical_discrepancy",
    "blocked_missing_materials",
    "blocked_environment_or_runtime",
    "specification_or_implementation_difference",
    "unit_or_label_mismatch",
    "paper_reporting_error",
    "minor_rounding_or_precision",
    "unverified_or_incomplete_extraction",
]

CATEGORY_LABEL: dict[str, str] = {
    "genuine_numerical_discrepancy": "Genuine numerical discrepancy",
    "blocked_missing_materials": "Blocked: missing code, data, or materials",
    "blocked_environment_or_runtime": "Blocked: runtime or environment failure",
    "specification_or_implementation_difference": "Specification or implementation difference",
    "unit_or_label_mismatch": "Unit, scale, or label mismatch",
    "paper_reporting_error": "Apparent error in the paper",
    "minor_rounding_or_precision": "Minor rounding or precision difference",
    "unverified_or_incomplete_extraction": "Unverified or incomplete extraction",
}

ConclusionImpact = Literal["material", "qualifying", "negligible", "undetermined"]

IMPACT_LABEL: dict[str, str] = {
    "material": "Material",
    "qualifying": "Qualifying caveat",
    "negligible": "Negligible",
    "undetermined": "Undetermined",
}

FalseAssuranceType = Literal[
    "unit_or_scale",
    "estimator_or_method",
    "contrast_or_label",
    "variable_swap",
    "scope_boundary",
    "other",
]

FALSE_ASSURANCE_LABEL: dict[str, str] = {
    "unit_or_scale": "Unit / scale ambiguity",
    "estimator_or_method": "Method / estimator difference",
    "contrast_or_label": "Contrast / label mismatch",
    "variable_swap": "Variable / column swap",
    "scope_boundary": "Scope boundary",
    "other": "Other caveat",
}

EvidenceSource = Literal[
    "descriptive",
    "linked_check",
    "paper",
    "run_log",
    "comparison",
    "verdict",
    "script",
    "reproduction_notes",
    "original_code",
    "evidence",
]


class EvidenceExcerpt(Model):
    """A grounded citation to a specific artifact, log line, target row, or passage in the package."""

    source: EvidenceSource = Field(description="which artifact this evidence comes from, including verdict.json for Computational")
    locator: str = Field(min_length=1, max_length=200, description="concrete locator, e.g. 'T046', 'ex-paper:sec3.p2.s1', 'run.log:L12-L16', 'E01', 'REPRODUCTION-NOTES.txt'")
    quote: str = Field(min_length=1, max_length=600, description="concise verbatim excerpt or concrete observed value/diagnostic from the cited source")


class CitedEvidence(EvidenceExcerpt):
    """Stored citation, checked by the backend against the context the model was sent."""

    verbatim: bool = Field(description="the quote appears word for word (ignoring case, spacing and quote marks; parts joined by '…') in the "
                                       "context sent to the model; false: a paraphrase or a combination, not checked against the source")


# ---------- LLM output models (what the model produces) ----------


class ClaimAssessmentLlm(Model):
    """LLM assessment of a non-reproducible, deviating, blocked, or caveated claim (or homogeneous group of claims)."""

    title: str = Field(min_length=1, max_length=240, description="short headline for this claim or group of related claims")
    target_ids: list[str] = Field(min_length=1, description="target IDs as displayed, including any linked check prefix")
    reproducibility: ReproducibilityClass
    category: DiscrepancyCategory = Field(description="primary root cause of the discrepancy, block, or caveat")
    impact: ConclusionImpact = Field(description="whether this matters for the paper's reported scientific conclusions")
    affects_headline_conclusion: bool = Field(description="true if this changes, undermines, or leaves unsupported a core headline claim of the paper")
    explanation: str = Field(min_length=1, max_length=2000, description="grounded explanation of why the claim did not reproduce or diverged, and why its impact is rated as above")
    paper_refs: list[Ref] = Field(default_factory=list, description="paper passages cited (extraction name + passage id)")
    evidence: list[EvidenceExcerpt] = Field(min_length=1, description="at least one concrete grounded evidence citation")


class FalseAssuranceFlagLlm(Model):
    """A numeric match or partial result that still carries a substantive unit, estimator, labeling, or scope caveat."""

    title: str = Field(min_length=1, max_length=240)
    target_ids: list[str] = Field(min_length=1, description="target IDs as displayed, including any linked check prefix")
    issue_type: FalseAssuranceType
    impact: ConclusionImpact
    explanation: str = Field(min_length=1, max_length=2000, description="why the apparent numeric match/tolerance hides a meaningful caveat")
    paper_refs: list[Ref] = Field(default_factory=list)
    evidence: list[EvidenceExcerpt] = Field(min_length=1)


class PaperErrorCandidateLlm(Model):
    """A suspected reporting error, typo, or internal inconsistency in the published paper itself."""

    title: str = Field(min_length=1, max_length=240)
    target_ids: list[str] = Field(default_factory=list, description="related frozen target IDs, if any")
    reported_in_paper: str = Field(min_length=1, max_length=500, description="exact value or statement printed in the paper")
    evidence_of_error: str = Field(min_length=1, max_length=2000, description="concrete internal contradiction or computational evidence (e.g. estimate outside paper's own CI, prose vs table mismatch, arithmetic impossibility)")
    impact: ConclusionImpact
    paper_refs: list[Ref] = Field(default_factory=list)
    evidence: list[EvidenceExcerpt] = Field(min_length=1)


class ScopeNoteLlm(Model):
    """A study-level or workflow-level scope boundary or limitation affecting interpretation."""

    topic: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=1500)
    impact: ConclusionImpact
    target_ids: list[str] = Field(default_factory=list)
    paper_refs: list[Ref] = Field(default_factory=list)
    evidence: list[EvidenceExcerpt] = Field(default_factory=list)


class InterpretationLlmOutput(Model):
    """Structured JSON returned by the interpretive-reporting LLM prompt."""

    overall_assessment: OverallAssessment
    executive_summary: str = Field(min_length=1, max_length=3000, description="one paragraph of 2–4 short sentences giving the audience the main takeaway and the decisive evidence")
    claim_assessments: list[ClaimAssessmentLlm] = Field(default_factory=list, description="assessments of non-reproducible, deviating, partial, blocked, failed, or caveated claims")
    false_assurance_flags: list[FalseAssuranceFlagLlm] = Field(default_factory=list, description="numeric matches or partial rows that hide unit, estimator, variable-swap, contrast-label, or scope caveats")
    paper_error_candidates: list[PaperErrorCandidateLlm] = Field(default_factory=list, description="suspected reporting errors or internal inconsistencies in the paper itself (include only with strong concrete evidence)")
    scope_and_limitations: list[ScopeNoteLlm] = Field(default_factory=list, description="uncovered central claims and consequential limits not already explained elsewhere. Leave empty if none apply")


# ---------- Stored artifact models (interpretation.json) ----------


class ClaimAssessment(ClaimAssessmentLlm):
    """Stored claim assessment enriched with backend-recorded deterministic statuses."""

    evidence: list[CitedEvidence] = Field(min_length=1)
    deterministic_statuses: dict[str, str] = Field(
        default_factory=dict,
        description="backend-populated map of target_id → recorded deterministic status (from comparison.json and/or verdict.json)",
    )


class FalseAssuranceFlag(FalseAssuranceFlagLlm):
    """Stored false-assurance caveat enriched with backend-recorded deterministic statuses."""

    evidence: list[CitedEvidence] = Field(min_length=1)
    deterministic_statuses: dict[str, str] = Field(
        default_factory=dict,
        description="backend-populated map of target_id → recorded deterministic status",
    )


class PaperErrorCandidate(PaperErrorCandidateLlm):
    """Stored paper-error candidate enriched with backend-recorded deterministic statuses."""

    evidence: list[CitedEvidence] = Field(min_length=1)
    deterministic_statuses: dict[str, str] = Field(
        default_factory=dict,
        description="backend-populated map of target_id → recorded deterministic status",
    )


class ScopeNote(ScopeNoteLlm):
    """Stored scope/limitation note."""

    evidence: list[CitedEvidence] = Field(default_factory=list)


class InterpretationBasis(Model):
    """Deterministic artifacts this interpretation was generated from; any drift makes the interpretation stale."""

    policy: InterpretationPolicy = "reprocrowd-interpretation/1"  # older files could omit this field
    track: Literal["recreation", "original_code"] | None = None
    results_schema_sha256: str | None = None
    results_sha256: str | None = None
    comparison_content_sha256: str | None = Field(default=None, description="canonical hash of comparison.json excluding basis timestamps")
    verdict_content_sha256: str | None = Field(default=None, description="canonical hash of verdict.json excluding basis timestamps")
    original_code_sha256: str | None = None
    attestations_sha256: str | None = None
    run_job_id: str | None = None
    compare_rounding: Literal["reported"] | int | None = None
    compare_threshold: float | None = Field(default=None, description="the relative tolerance of a comparison recorded up to reprocrowd-compare/11; null since. comparison_content_sha256 covers all settings")
    context_sha256: str | None = Field(default=None, description="hash of the evidence sent to the model (paper excerpts, targets, comparison, "
                                       "verdict, execution evidence, scripts, plan, log, descriptive and linked findings): any change to it makes the interpretation stale")
    created_at: datetime


class InterpretationProvenance(Model):
    """Which LLM profile, model, prompt template, and package files produced this interpretation."""

    llm_call_id: str = Field(description="id under llm-calls/ for full prompt/output audit trail")
    profile: str
    model: str = Field(description="requested model, passed to the CLI; runs without one are refused, so it is empty only in records made before that")
    model_used: str | None = Field(default=None, description="primary model identified from the CLI's modelUsage, if known")
    effort: str
    vetting: Vetting | None = Field(default=None, description="advisory decision recorded at the time, absent in older records")
    template: Literal["default", "custom"]
    instructions: str = ""
    prompt_sha256: str | None = Field(default=None, description="sha256 of the prompt as sent (llm-calls/<id>/prompt.txt, local only, never "
                                      "archived), including custom instructions; the report links that saved prompt only while it still matches")
    generated_at: datetime
    duration_ms: int = Field(ge=0)
    sources_consulted: list[str] = Field(default_factory=list, description="files included in the prompt context, with linked sources prefixed by package ID")


class Interpretation(Model):
    """interpretation.json: opt-in LLM-assisted interpretive assessment layered on top of deterministic results."""

    schema_version: Literal["1.3"] = "1.3"
    policy: InterpretationPolicy = "reprocrowd-interpretation/1"  # older files could omit this field
    advisory_notice: str = ADVISORY_NOTICE
    basis: InterpretationBasis
    provenance: InterpretationProvenance
    overall_assessment: OverallAssessment
    executive_summary: str
    claim_assessments: list[ClaimAssessment] = Field(default_factory=list)
    false_assurance_flags: list[FalseAssuranceFlag] = Field(default_factory=list)
    paper_error_candidates: list[PaperErrorCandidate] = Field(default_factory=list)
    scope_and_limitations: list[ScopeNote] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_policy(self):
        if self.policy != self.basis.policy:
            raise ValueError("policy must match basis.policy")
        return self
