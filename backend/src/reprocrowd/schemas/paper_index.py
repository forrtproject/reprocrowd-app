"""Per-paper publication index aggregating artifacts across tracks and sources."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, get_args

from pydantic import Field, field_validator

from .. import identifiers
from ..errors import ApiError
from .badges import Badge
from .common import Model
from .exports import Paper

PackageKind = Literal["extraction", "original_code", "recreation", "descriptive"]
IndexSource = Literal["local", "zip", "zenodo", "database"]
Sha256Digest = str


_SHA256_RE = r"^sha256:[0-9a-f]{64}$"
_TARGET_REF_PATTERN = r"^(?:sha256:[0-9a-f]{64}|10\.[0-9]+(?:\.[0-9]+)*/\S+)$"
TargetRef = Annotated[str, Field(min_length=1, pattern=_TARGET_REF_PATTERN, description="Normalized DOI or sha256:<64 hex> digest")]


def _by_kind_schema(schema: dict) -> None:
    value = {**schema.pop("additionalProperties"), "minimum": 0}
    names = list(get_args(PackageKind))
    schema.update(required=names, additionalProperties=False, properties={name: value for name in names})


def _validate_target_ref(value: str) -> str:
    import re

    if re.fullmatch(_SHA256_RE, value):
        return value
    try:
        return identifiers.doi(value)
    except ApiError as exc:
        raise ValueError("lineage reference must be a DOI or sha256:<64 hex> digest") from exc


class IndexedPackage(Model):
    """One published or local package entry associated with a paper."""

    id: str = Field(min_length=1)
    package_kind: PackageKind
    source: IndexSource
    title: str | None = None
    doi: str | None = None
    url: str | None = Field(default=None, pattern=r"^https?://\S+$")
    creators: list[str] = Field(default_factory=list)
    published_at: str | None = None
    archive_sha256: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    target_set_sha256: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    target_count: int | None = Field(default=None, ge=0)
    verdict_status: str | None = None
    matched: int | None = Field(default=None, ge=0)
    total: int | None = Field(default=None, ge=0)
    badges: list[Badge] = Field(default_factory=list)
    provenance_mode: Literal["pure_ai", "edited_ai", "custom"] | None = None
    derived_from: list[TargetRef] = Field(default_factory=list, description="upstream DOIs or sha256:... archive hashes")

    @field_validator("doi")
    @classmethod
    def _normalize_doi(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return identifiers.doi(value)
        except ApiError as exc:
            raise ValueError(exc.message) from exc

    @field_validator("derived_from")
    @classmethod
    def _validate_derived_from(cls, values: list[str]) -> list[str]:
        return [_validate_target_ref(v) for v in values]


class LineageEdge(Model):
    """Directed relationship between two indexed packages for the same paper."""

    from_id: str = Field(min_length=1)
    to_id: str = Field(min_length=1)
    relation: Literal["isDerivedFrom", "earlier_reproduction"]
    target_identifier: TargetRef = Field(description="DOI or archive hash connecting the two packages")

    @field_validator("target_identifier")
    @classmethod
    def _validate_target_identifier(cls, value: str) -> str:
        return _validate_target_ref(value)


class PaperIndexSummary(Model):
    """Aggregate counts across all packages indexed for a paper."""

    total_packages: int = Field(ge=0)
    by_kind: dict[PackageKind, int] = Field(json_schema_extra=_by_kind_schema)
    unique_target_sets: int = Field(ge=0)
    verdict_counts: dict[str, int] = Field(default_factory=dict)

    @field_validator("by_kind")
    @classmethod
    def _complete_kinds(cls, counts: dict[PackageKind, int]) -> dict[PackageKind, int]:
        expected = set(get_args(PackageKind))
        if set(counts.keys()) != expected:
            raise ValueError(f"by_kind must contain exactly {sorted(expected)}")
        if any(v < 0 for v in counts.values()):
            raise ValueError("by_kind counts must be non-negative")
        return counts


class PaperIndex(Model):
    """paper-index.json: synthesized per-paper index across tracks and publication sources."""

    schema_version: Literal["1.0"] = "1.0"
    paper: Paper
    generated_at: datetime
    packages: list[IndexedPackage] = Field(default_factory=list)
    lineage: list[LineageEdge] = Field(default_factory=list)
    summary: PaperIndexSummary
