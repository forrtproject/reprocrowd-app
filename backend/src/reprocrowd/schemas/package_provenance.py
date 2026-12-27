"""Local attribution of a package and its individual workflow products."""
from datetime import datetime
from typing import Annotated, Literal, get_args

from pydantic import ConfigDict, Field, field_validator, model_validator

from .common import Model
from .history import HistoryActor, HistoryComponent, HistoryEvent

ProvenanceMode = Literal["pure_ai", "edited_ai", "custom"]
ProvenanceComponent = Literal["inputs", "extraction", "code", "run", "report"]
ComponentStatus = Literal["pure_ai", "edited_ai", "custom", "not_run"]
EditReason = Literal["changed_by_person", "rerun_by_person", "inputs_changed", "changed_outside_app",
                     "copied_edits", "review_requested"]
Sha256Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


class BaselineFile(Model):
    path: str
    sha256: Sha256Digest
    blob: Sha256Digest
    component: ProvenanceComponent


class PureAiBaseline(Model):
    id: str
    captured_at: datetime
    automation_id: str | None = None
    event_seq: int = Field(ge=0)
    files: list[BaselineFile] = Field(default_factory=list)
    input_hashes: dict[str, Sha256Digest] = Field(default_factory=dict)


class ComponentProvenance(Model):
    component: ProvenanceComponent
    status: ComponentStatus
    edited_at: datetime | None = None
    reasons: list[EditReason] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    event_ids: list[str] = Field(default_factory=list)


def _component_schema(schema: dict) -> None:
    value = schema.pop("additionalProperties")
    names = list(get_args(ProvenanceComponent))
    schema.update(required=names, additionalProperties=False, properties={
        name: {"allOf": [value, {"properties": {"component": {"const": name}}}]} for name in names
    })


class _CompleteComponents(Model):
    @field_validator("components", check_fields=False)
    @classmethod
    def _complete_components(cls, parts):
        if parts.keys() != set(get_args(ProvenanceComponent)):
            raise ValueError("every provenance component is required")
        if any(part.component != name for name, part in parts.items()):
            raise ValueError("component must match its key")
        return parts


class PackageProvenance(_CompleteComponents):
    schema_version: Literal["1.0"] = "1.0"
    mode: ProvenanceMode
    started_at: datetime | None = None
    baseline: PureAiBaseline | None = None
    edited_at: datetime | None = None
    reasons: list[EditReason] = Field(default_factory=list)
    components: dict[ProvenanceComponent, ComponentProvenance] = Field(json_schema_extra=_component_schema)
    can_restore_baseline: bool = False
    restore_blockers: list[str] = Field(default_factory=list)


class BaselineDiff(Model):
    baseline_id: str
    captured_at: datetime
    added: list[str] = Field(default_factory=list)
    modified: list[str] = Field(default_factory=list)
    deleted: list[str] = Field(default_factory=list)
    input_mismatches: list[str] = Field(default_factory=list)
    by_component: dict[ProvenanceComponent, list[str]] = Field(default_factory=dict)
    events_since_baseline: list[HistoryEvent] = Field(default_factory=list)
    can_restore_baseline: bool = False
    restore_blockers: list[str] = Field(default_factory=list)


class RedactedFileChange(Model):
    model_config = ConfigDict(extra="forbid", json_schema_extra={
        "allOf": [
            {"if": {"properties": {"private": {"const": True}}, "required": ["private"]},
             "then": {"properties": {"path": {"type": "null"}}, "required": ["path"]}},
            {"if": {"properties": {"private": {"const": False}}},
             "then": {"properties": {"path": {"type": "string", "minLength": 1}}, "required": ["path"]}},
        ],
    })

    path: str | None = None
    private: bool = False
    before_sha256: Sha256Digest | None = None
    after_sha256: Sha256Digest | None = None

    @model_validator(mode="after")
    def _redaction_matches_path(self):
        if self.private and self.path is not None:
            raise ValueError("private file changes must set path to null")
        if not self.private and not self.path:
            raise ValueError("non-private file changes must include path")
        return self


class RedactedHistoryEvent(Model):
    seq: int = Field(ge=1)
    at: datetime
    actor: HistoryActor
    action: str
    component: HistoryComponent
    job_id: str | None = None
    llm_call_id: str | None = None
    automation_id: str | None = None
    files: list[RedactedFileChange] = Field(default_factory=list)


class ExportedComponentProvenance(Model):
    component: ProvenanceComponent
    status: ComponentStatus
    edited_at: datetime | None = None
    reasons: list[EditReason] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    private_changed_count: int = Field(default=0, ge=0)


class ExportedEditProvenance(_CompleteComponents):
    schema_version: Literal["1.0"] = "1.0"
    mode: ProvenanceMode
    baseline_captured_at: datetime | None = None
    edited_at: datetime | None = None
    reasons: list[EditReason] = Field(default_factory=list)
    components: dict[ProvenanceComponent, ExportedComponentProvenance] = Field(json_schema_extra=_component_schema)
    events: list[RedactedHistoryEvent] = Field(default_factory=list)
