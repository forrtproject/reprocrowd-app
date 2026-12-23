"""Standalone extraction package metadata and upstream import lineage."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from .. import identifiers
from ..errors import ApiError
from .common import Model, Producer
from .exports import Paper

Sha256Digest = str


class ExtractionPackageMeta(Model):
    """extraction-package.json: summary metadata inside a standalone extraction ZIP."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"allOf": [
        {"if": {"properties": {"paper_access": {"const": "open"}}},
         "then": {"properties": {"pdf_status": {"const": "annotated"}}}},
        {"if": {"properties": {"paper_access": {"const": "closed"}}},
         "then": {"properties": {"pdf_status": {"enum": ["no_licensed_pdf", "pdf_unavailable"]}, "annotated_passages": {"const": 0}}}},
        {"if": {"properties": {"has_analysis_plan": {"const": False}}},
         "then": {"properties": {"plan_step_count": {"const": 0}}}},
    ]})

    schema_version: Literal["1.0"] = "1.0"
    package_kind: Literal["extraction"] = "extraction"
    created_at: datetime
    paper: Paper
    target_count: int = Field(ge=1)
    target_set_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    has_analysis_plan: bool
    plan_step_count: int = Field(default=0, ge=0)
    paper_access: Literal["open", "closed"]
    pdf_status: Literal["annotated", "no_licensed_pdf", "pdf_unavailable"]
    annotated_passages: int = Field(ge=0)
    provenance_mode: Literal["pure_ai", "edited_ai", "custom"] | None = None
    producer: Producer | None = None

    @model_validator(mode="after")
    def _consistent_fields(self):
        if self.paper_access == "open" and self.pdf_status != "annotated":
            raise ValueError("open access extraction packages require pdf_status='annotated'")
        if self.paper_access == "closed" and (self.pdf_status not in ("no_licensed_pdf", "pdf_unavailable") or self.annotated_passages):
            raise ValueError("closed access extraction packages cannot include PDF annotations")
        if not self.has_analysis_plan and self.plan_step_count:
            raise ValueError("plan_step_count must be 0 when has_analysis_plan is false")
        return self


class UpstreamExtraction(Model):
    """evidence/upstream-extraction.json: recorded in a downstream package that imported an extraction archive."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"allOf": [
        {"if": {"properties": {"analysis_plan_sha256": {"type": "null"}}},
         "then": {"properties": {"imported_plan_steps": {"const": 0}}}},
    ]})

    schema_version: Literal["1.0"] = "1.0"
    imported_at: datetime
    source_doi: str | None = None
    source_url: str | None = Field(default=None, pattern=r"^https?://\S+$")
    archive_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    manifest_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    results_schema_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    analysis_plan_sha256: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    target_set_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    paper_doi: str | None = None
    imported_targets: int = Field(ge=1)
    imported_plan_steps: int = Field(default=0, ge=0)
    note: str = ""

    @field_validator("source_doi", "paper_doi")
    @classmethod
    def _normalize_doi(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return identifiers.doi(value)
        except ApiError as exc:  # a validation error, so readers see a ValidationError and not an HTTP problem
            raise ValueError(exc.message) from exc

    @model_validator(mode="after")
    def _consistent_plan(self):
        if self.analysis_plan_sha256 is None and self.imported_plan_steps:
            raise ValueError("imported_plan_steps must be 0 when no analysis plan was imported (analysis_plan_sha256 is null)")
        return self


class ExtractionArchiveInfo(Model):
    """Returned by extraction archive export/status endpoints and CLI."""

    path: str
    bytes: int = Field(ge=0)
    sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    manifest_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    created_at: datetime
    files: int = Field(ge=1)
    target_count: int = Field(ge=1)
    target_set_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    has_analysis_plan: bool
    plan_step_count: int = Field(default=0, ge=0)
    paper_access: Literal["open", "closed"]
    pdf_status: Literal["annotated", "no_licensed_pdf", "pdf_unavailable"]
    annotated_passages: int = Field(ge=0)
