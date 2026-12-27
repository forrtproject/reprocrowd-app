"""Local, immutable paper extractions and their track-side references."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import Field

from .common import Model
from .curation import LlmRun, Target, TargetBundle
from .document import Document
from .exports import ItemOrigin
from .main_claims import MainClaimsFile
from .same_results import SameResultsFile

_HASH = r"^sha256:[0-9a-f]{64}$"
Sha256Hash = Annotated[str, Field(pattern=_HASH)]


class ExtractionCall(Model):
    """A run that extracted targets."""

    run: str
    call: str
    recipe: str | None
    model: str
    shown: dict[str, Any] | None = Field(description="what its prompt showed of the text; null: not recorded")


class SnapshotDocument(Model):
    name: str
    sha256: str = Field(pattern=_HASH)
    method: Literal["parse", "reconcile"]
    fulltexts: list[str]
    document: Document


class ExtractionSnapshot(Model):
    schema_version: Literal["1.0"] = "1.0"
    number: int = Field(ge=1)
    taken_at: datetime
    sha256: str = Field(pattern=_HASH)
    source_package: str
    has_person_edits: bool
    documents: list[SnapshotDocument]
    targets: list[Target]
    bundles: list[TargetBundle]
    llm_runs: list[LlmRun[Target]]
    manual: list[Target]
    origins: list[ItemOrigin]
    calls: list[ExtractionCall]
    same_results: SameResultsFile | None = None
    main_claims: MainClaimsFile | None = None
    passages_selection: dict[str, Any] | None = None
    last_item: int = Field(default=0, ge=0)
    last_run: int = Field(default=0, ge=0)
    last_bundle: int = Field(default=0, ge=0)


class ExtractionSnapshotSummary(Model):
    number: int = Field(ge=1)
    taken_at: datetime
    sha256: str = Field(pattern=_HASH)
    source_package: str
    has_person_edits: bool
    target_count: int
    bundle_count: int
    document_hashes: dict[str, Sha256Hash]
    has_same_results: bool
    has_main_claims: bool


class ExtractionSnapshotRef(Model):
    schema_version: Literal["1.0"] = "1.0"
    source_package: str
    snapshot_number: int = Field(ge=1)
    snapshot_sha256: str = Field(pattern=_HASH)
    taken_at: datetime
    applied_at: datetime
    document_hashes: dict[str, Sha256Hash]
    has_person_edits: bool = False
