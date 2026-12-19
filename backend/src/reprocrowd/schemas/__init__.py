"""All custom schemas. The Pydantic models generate JSON Schemas for packages and archives.
``reprocrowd-schemas export`` writes the tracked copies, and ``reprocrowd-schemas docs`` generates local docs.
To add a schema, define the model in one of the modules here and list it in SCHEMAS."""
from __future__ import annotations

import json
from functools import lru_cache
from typing import Any

from pydantic import BaseModel

from .attempts import AttemptsFile
from .curation import ActionLlmOutput, ActionsFile, TargetLlmOutput, TargetsFile
from .document import Document, DocumentDraft
from .exports import AnalysisPlan, ExcludedFiles, InputsList, LicenseMap, ReproducedOutput, ResultsSchema
from .comparison import Comparison
from .evidence import ExecutionEvidence
from .badges import OtherTrack
from .descriptive import Descriptive, DescriptiveLlmOutput
from .interpretation import Interpretation, InterpretationLlmOutput
from .jobs import Job
from .manifest import Manifest
from .paper import PaperEvidence
from .original_code import AttestationsFile, OriginalCodeSpec, PackageVerdict, ProvisionalVerdict, RepairPatchRecord, RepairsFile

# name → (model, file it describes)
SCHEMAS: dict[str, tuple[type[BaseModel], str]] = {
    "execution-evidence": (ExecutionEvidence, "evidence/execution.json"),
    "datapackage": (Manifest, "datapackage.json"),
    "paper-evidence": (PaperEvidence, "evidence/paper.json (cited paper passages in the shareable archive)"),
    "document": (Document, "extractions/<id>.json"),
    "document-draft": (DocumentDraft, "parser / reconcile-LLM output, before ids are assigned"),
    "targets": (TargetsFile, "targets.json"),
    "actions": (ActionsFile, "actions.json"),
    "target-llm-output": (TargetLlmOutput, "output of the target-extraction prompt"),
    "action-llm-output": (ActionLlmOutput, "output of the action-extraction prompt"),
    "results-schema": (ResultsSchema, "results_schema.json"),
    "analysis-plan": (AnalysisPlan, "analysis_plan.json"),
    "inputs": (InputsList, "inputs.json (written with the archive)"),
    "excluded-files": (ExcludedFiles, "excluded-files.json (in the copy of the archive that leaves out the inputs)"),
    "licenses": (LicenseMap, "licenses.json (written with the archive)"),
    "results-output": (ReproducedOutput, "outputs/results.json"),
    "job": (Job, "jobs/<id>.json (including original-code entrypoint records)"),
    "attempts": (AttemptsFile, "attempts.json (Track B: the blinded first attempt and informed revisions)"),
    "comparison": (Comparison, "comparison.json (written with the report; also GET …/comparison)"),
    "original-code": (OriginalCodeSpec, "original_code.json"),
    "repairs": (RepairsFile, "repairs.json (local only, never archived)"),
    "repair-patch": (RepairPatchRecord, "repairs/patch.json (archived with original-code packages: the approved repairs as a replayable patch)"),
    "attestations": (AttestationsFile, "attestations.json"),
    "verdict": (PackageVerdict, "verdict.json (written with the report; also GET …/verdict)"),
    "provisional": (ProvisionalVerdict, "provisional.json (written with the report of an original-code package; archived and submitted, labelled as machine-confirmed; also GET …/verdict/provisional)"),
    "interpretation": (Interpretation, "interpretation.json (opt-in LLM-assisted interpretive assessment)"),
    "interpretation-llm-output": (InterpretationLlmOutput, "output of the interpretive-reporting prompt"),
    "descriptive": (Descriptive, "descriptive.json (opt-in Track A descriptive reproducibility check)"),
    "descriptive-llm-output": (DescriptiveLlmOutput, "output of the descriptive-reproducibility prompt"),
    "other-track": (OtherTrack, "other_track.json (written with the report of a package in a paper folder: the other track's badges)"),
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
    model, describes = SCHEMAS[name]
    s = model.model_json_schema()
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"https://reprocrowd.example/schemas/{name}.schema.json",
        "title": f"{s.get('title', name)} ({describes})",
        **{k: v for k, v in s.items() if k != "title"},
    }
    return json.dumps(schema, indent=2, ensure_ascii=False) + "\n"
