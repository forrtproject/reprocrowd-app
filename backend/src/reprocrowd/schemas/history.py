"""Local package history, outside the reproduction record."""
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field

from .common import Model

HistoryActor = Literal["person", "model", "agent", "automation", "app", "external"]
HistoryComponent = Literal["package", "inputs", "extraction", "code", "run", "report", "assessment", "publication"]
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


class FileChange(Model):
    path: str
    before_sha256: Digest | None = None
    after_sha256: Digest | None = None
    before_blob: Digest | None = None
    after_blob: Digest | None = None


class HistoryEvent(Model):
    schema_version: Literal["1.0"] = "1.0"
    seq: int = Field(ge=1)
    id: str
    at: datetime
    actor: HistoryActor
    action: str
    component: HistoryComponent
    job_id: str | None = None
    llm_call_id: str | None = None
    automation_id: str | None = None
    files: list[FileChange] = Field(default_factory=list)
    detail: str | None = None


class HistoryList(Model):
    events: list[HistoryEvent] = Field(default_factory=list)
    total: int = 0
