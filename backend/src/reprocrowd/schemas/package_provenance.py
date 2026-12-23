"""Local attribution of a package and its individual workflow products."""
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field

from .common import Model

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


class PackageProvenance(Model):
    schema_version: Literal["1.0"] = "1.0"
    mode: ProvenanceMode
    started_at: datetime | None = None
    baseline: PureAiBaseline | None = None
    edited_at: datetime | None = None
    reasons: list[EditReason] = Field(default_factory=list)
    components: dict[ProvenanceComponent, ComponentProvenance]
    can_restore_baseline: bool = False
    restore_blockers: list[str] = Field(default_factory=list)
