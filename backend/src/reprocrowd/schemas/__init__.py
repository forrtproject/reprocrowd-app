"""All custom schemas. The Pydantic models generate JSON Schemas for packages and archives.
``reprocrowd-schemas export`` writes the tracked copies, and ``reprocrowd-schemas docs`` generates local docs.
To add a schema, define the model in one of the modules here and list it in SCHEMAS with its kind.

Kinds, and how each is versioned:

- ``package``: a file in a package. Part of the reproduction record, never rewritten to fit a newer format; its version is the
  model's ``schema_version`` (``datapackage.json``: ``reprocrowd.version``). A file without the field is at the first version.
- ``paper``: ``paper.json`` in a reproduction folder, versioned like a package file.
- ``state``: the program's own state kept in a package (``jobs/automation.json``). Versioned, but not part of the record: a
  record this version can't read counts as absent and is replaced.
- ``prompt``: the answer format a prompt asks a model for. Not a file of its own (the raw answer stays in llm-calls/<id>/stdout.txt,
  the prompt with the schema in prompt.txt); versioned on its own as the prompt's contract, in this registry."""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal

from pydantic import BaseModel

from .extraction_snapshot import ExtractionSnapshot, ExtractionSnapshotRef
from .ai_settings import AiSettingsFile
from .attempts import AttemptsFile
from .automation import AutomationState
from .history import HistoryEvent
from .package_provenance import ExportedEditProvenance, PackageProvenance
from .common import LlmCallRecord
from .curation import ActionFlatLlmOutput, ActionLlmOutput, ActionsFile, PassageSelectionLlmOutput, TargetLlmOutput, TargetNestedCompactLlmOutput, TargetNestedLlmOutput, TargetsFile
from .document import Document, DocumentDraft
from .exports import AnalysisPlan, ExcludedFiles, InputsList, LicenseMap, ReproducedOutput, ResultsSchema
from .extraction_eval import ExtractionEvaluation, ExtractionReference
from .extraction_package import ExtractionPackageMeta, UpstreamExtraction
from .comparison import Comparison
from .evidence import ExecutionEvidence
from .badges import OtherTrack
from .descriptive import (
    Descriptive,
    DescriptiveBatchLlmOutput,
    DescriptiveExtrasLlmOutput,
    DescriptiveInventoryLlmOutput,
    DescriptiveLlmOutput,
    DescriptiveSameCauseLlmOutput,
)
from .figure_comparison import FigureComparisonLlmOutput
from .interpretation import Interpretation, InterpretationLlmOutput
from .jobs import Job
from .manifest import Manifest, PackageMeta
from .paper import PaperEvidence
from .paper_folder import PaperChecks, PaperFile
from .paper_index import PaperIndex
from .main_claims import MainClaimsFile, MainClaimsLlmOutput
from .original_code import AttestationsFile, OriginalCodeMappingLlmOutput, OriginalCodeSpec, PackageVerdict, RepairPatchRecord, RepairsFile
from .same_results import SameResultsFile, SameResultsLlmOutput
from .step_settings import StepSettingsFile, StepSettingsLlmOutput

Kind = Literal["package", "paper", "state", "prompt"]


@dataclass(frozen=True)
class Schema:
    model: type[BaseModel]
    describes: str
    kind: Kind = "package"
    prompt_version: str | None = None  # prompt formats only: the version of the format the prompt asks for

    @property
    def version(self) -> str:
        """The version this backend writes."""
        if self.kind == "prompt":
            assert self.prompt_version
            return self.prompt_version
        if self.model is Manifest:
            return PackageMeta.model_fields["version"].default
        return self.model.model_fields["schema_version"].default

    @property
    def copied(self) -> bool:
        """Every package gets a copy (paper.json lives outside packages; the program's state needs none)."""
        return self.kind in ("package", "prompt")


SCHEMAS: dict[str, Schema] = {
    "execution-evidence": Schema(ExecutionEvidence, "evidence/execution.json"),
    "datapackage": Schema(Manifest, "datapackage.json"),
    "edit-provenance": Schema(ExportedEditProvenance, "evidence/edit-provenance.json (redacted workflow attribution and history)"),
    "paper-evidence": Schema(PaperEvidence, "evidence/paper.json (cited paper passages in the shareable archive)"),
    "document": Schema(Document, "extractions/<id>.json"),
    "document-draft": Schema(DocumentDraft, "parser / reconcile-LLM output, before ids are assigned", "prompt", "1"),
    "targets": Schema(TargetsFile, "targets.json"),
    "actions": Schema(ActionsFile, "actions.json"),
    "target-llm-output": Schema(TargetLlmOutput, "output of the target-extraction prompt", "prompt", "1"),
    "target-nested-llm-output": Schema(TargetNestedLlmOutput, "output of the nested target-extraction prompt", "prompt", "1"),
    "target-nested-compact-llm-output": Schema(TargetNestedCompactLlmOutput, "output of the nested target-extraction prompt that leaves table rows out", "prompt", "1"),
    "passage-selection-llm-output": Schema(PassageSelectionLlmOutput, "output of the prompt that selects what each extraction reads", "prompt", "1"),
    "action-llm-output": Schema(ActionLlmOutput, "output of the action-extraction prompt", "prompt", "1"),
    "action-flat-llm-output": Schema(ActionFlatLlmOutput, "output of the flat action-extraction prompt", "prompt", "1"),
    "results-schema": Schema(ResultsSchema, "results_schema.json"),
    "analysis-plan": Schema(AnalysisPlan, "analysis_plan.json"),
    "extraction-package": Schema(ExtractionPackageMeta, "extraction-package.json (metadata in a standalone extraction archive)"),
    "upstream-extraction": Schema(UpstreamExtraction, "evidence/upstream-extraction.json (lineage to an imported extraction archive)"),
    "inputs": Schema(InputsList, "inputs.json (written with the archive)"),
    "excluded-files": Schema(ExcludedFiles, "excluded-files.json (in the copy of the archive that leaves out the inputs)"),
    "licenses": Schema(LicenseMap, "licenses.json (written with the archive)"),
    "results-output": Schema(ReproducedOutput, "outputs/results.json"),
    "job": Schema(Job, "jobs/<id>.json (including original-code entrypoint records)"),
    "llm-call": Schema(LlmCallRecord, "llm-calls/<id>/call.json (local only, never archived)"),
    "paper-checks": Schema(PaperChecks, "paper-checks.json (local check choices beside paper.json, never archived)", "state"),
    "ai-settings": Schema(AiSettingsFile, "paper-ai.json beside paper.json, or jobs/ai/settings.json without a paper (local AI settings, never archived)", "state"),
    "automation": Schema(AutomationState, "jobs/automation.json (the automated workflow's state; local only, never archived)", "state"),
    "history-event": Schema(HistoryEvent, ".reprocrowd/history/events.jsonl (one local event per line)", "state"),
    "package-provenance": Schema(PackageProvenance, ".reprocrowd/history/provenance.json (local workflow attribution)", "state"),
    "attempts": Schema(AttemptsFile, "attempts.json (Track B: the blinded first attempt and informed revisions)"),
    "comparison": Schema(Comparison, "comparison.json (written with the report; also GET …/comparison)"),
    "figure-comparison-llm-output": Schema(FigureComparisonLlmOutput, "output of the visual figure comparison prompt", "prompt", "1"),
    "original-code": Schema(OriginalCodeSpec, "original_code.json"),
    "original-code-mapping-llm-output": Schema(OriginalCodeMappingLlmOutput, "output of a batched Computational target-mapping prompt", "prompt", "2"),
    "extraction-snapshot": Schema(ExtractionSnapshot, "snapshots/<number>.json (local only)", "state"),
    "extraction-snapshot-ref": Schema(ExtractionSnapshotRef, "extraction_snapshot.json (local only)", "state"),
    "extraction-reference": Schema(ExtractionReference, "external reference JSON passed by path for extraction evaluation", "state"),
    "extraction-evaluation": Schema(ExtractionEvaluation, "deterministic evaluation of an extraction stage against a reference", "state"),
    "same-results": Schema(SameResultsFile, "same_results.json (local only, never archived: which printed numbers report the same result)"),
    "same-results-llm-output": Schema(SameResultsLlmOutput, "output of the prompt that finds numbers reporting the same result", "prompt", "1"),
    "main-claims": Schema(MainClaimsFile, "main_claims.json (local only, never archived: the paper's main claims and the estimates behind them)"),
    "main-claims-llm-output": Schema(MainClaimsLlmOutput, "output of the prompt that finds a paper's main claims", "prompt", "1"),
    "step-settings": Schema(StepSettingsFile, "step_settings.json (local only, never archived: how well the paper specifies each analysis step)"),
    "step-settings-llm-output": Schema(StepSettingsLlmOutput, "output of the prompt that finds the settings of each analysis step", "prompt", "1"),
    "repairs": Schema(RepairsFile, "repairs.json (local only, never archived)"),
    "repair-patch": Schema(RepairPatchRecord, "repairs/patch.json (archived with original-code packages: the approved repairs as a replayable patch)"),
    "attestations": Schema(AttestationsFile, "attestations.json"),
    "verdict": Schema(PackageVerdict, "verdict.json (written with the report; also GET …/verdict)"),
    "interpretation": Schema(Interpretation, "interpretation.json (opt-in LLM-assisted interpretive assessment)"),
    "interpretation-llm-output": Schema(InterpretationLlmOutput, "output of the interpretive-reporting prompt", "prompt", "2"),
    "descriptive": Schema(Descriptive, "descriptive.json (opt-in Descriptive reproducibility check for Computational packages)"),
    "descriptive-llm-output": Schema(DescriptiveLlmOutput, "output of the descriptive-reproducibility prompt", "prompt", "3"),
    "descriptive-inventory-llm-output": Schema(DescriptiveInventoryLlmOutput, "output of Phase 1 (paper-only inventory) of the descriptive-reproducibility check", "prompt", "1"),
    "descriptive-batch-llm-output": Schema(DescriptiveBatchLlmOutput, "output of a Phase 2 analysis batch of the descriptive-reproducibility check", "prompt", "1"),
    "descriptive-extras-llm-output": Schema(DescriptiveExtrasLlmOutput, "output of the Phase 2 extras pass (shared differences, code-only, data corrections) of the descriptive-reproducibility check", "prompt", "1"),
    "descriptive-same-cause-llm-output": Schema(DescriptiveSameCauseLlmOutput, "output of the Phase 3 same-cause matching of the descriptive-reproducibility check", "prompt", "1"),
    "other-track": Schema(OtherTrack, "other_track.json (written with the report of a package in a reproduction folder: the other track's badges)"),
    "paper": Schema(PaperFile, "paper.json (in a reproduction folder: one package per track)", "paper"),
    "paper-index": Schema(PaperIndex, "paper-index.json (synthesized per-paper index across tracks and sources)", "state"),
}


def schema_path(name: str) -> str:
    """Package-relative path of a schema copy (used as a resource's jsonSchema)."""
    return f"schemas/{name}.schema.json"


def json_schema(name: str) -> dict[str, Any]:
    """The schema as a new dict, which the caller may change."""
    return json.loads(json_schema_text(name))


@lru_cache(maxsize=None)
def json_schema_text(name: str) -> str:
    """The schema as written to files. Cached: the models don't change while the program runs, and every package gets copies."""
    entry = SCHEMAS[name]
    s = entry.model.model_json_schema()
    describes = f"{entry.describes}; prompt format {entry.version}" if entry.kind == "prompt" else entry.describes
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"https://reprocrowd.example/schemas/{name}.schema.json",
        "title": f"{s.get('title', name)} ({describes})",
        **{k: v for k, v in s.items() if k != "title"},
    }
    return json.dumps(schema, indent=2, ensure_ascii=False) + "\n"
