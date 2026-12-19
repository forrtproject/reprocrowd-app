"""Small types shared by several schemas."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


def now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


class Model(BaseModel):
    """Base for all ReproCrowd schemas: unknown fields are errors, so typos don't pass silently."""

    model_config = ConfigDict(extra="forbid")


class Box(Model):
    """A rectangle on a PDF page."""

    page: int = Field(ge=1, description="1-based page number")
    x0: float
    y0: float
    x1: float
    y1: float
    origin: Literal["top", "bottom"] = Field(description='"top": y measured from the page top (GROBID); "bottom": PDF native')


IdentifierScheme = Literal["doi", "openalex", "pmid", "pmcid"]


class Identifier(Model):
    """A work identifier that OpenAlex can resolve."""

    scheme: IdentifierScheme
    value: str = Field(min_length=1, description="normalized: DOI lower-case without resolver prefix, OpenAlex id like W123, PMID digits, PMCID like PMC123")


class ModelVetting(Model):
    """Whether the model behind a record was on the project's vetted-model list, and which list version decided it."""

    list_version: str = Field(description="version of the vetted-model list checked against (docs/contracts.md lists every version)")
    model: str = Field(min_length=1, description="the model name that was checked")
    basis: Literal["reported", "requested"] = Field(description="'reported': the model the CLI said it used; 'requested': the model passed to the CLI, "
                                                              "used when the CLI does not report one (Codex, OpenCode)")
    vetted: bool = Field(description="whether the model matched an entry of that list version")
    entry: str | None = Field(default=None, description="the list entry it matched, when vetted")


class LlmCall(Model):
    """Everything needed to understand (and repeat) one LLM call."""

    id: str = Field(description="also the folder llm-calls/<id>/ holding prompt.txt, stdout.txt, stderr.txt")
    task: Literal["reconcile", "targets", "actions", "interpretation", "descriptive"]
    profile: str = Field(description="name of the LLM profile in the service config")
    argv: list[str] = Field(description="the exact command line that was run (prompt goes to stdin)")
    model: str = Field(description='model passed to the CLI; runs without one are refused, so it is empty only in records made before that')
    model_used: str | None = Field(default=None, description="primary model identified from the CLI's modelUsage, if known")
    effort: str = Field(description="effort level passed to the CLI; runs without one are refused, so it is empty only in records made before that")
    vetting: ModelVetting | None = Field(default=None, description="the model checked against the vetted-model list when the record was made; absent in records made before the list")
    template: Literal["default", "custom"] = Field(description="whether the built-in prompt template or a caller-supplied one was used")
    instructions: str = Field(default="", description="extra instructions appended to the template")
    prompt: str = Field(description="the full prompt sent")
    output: str = Field(description="stdout of the call. In run records kept with the package (targets.json, actions.json) event-stream "
                                    "CLIs keep only answer and turn-status events; the raw stdout is in llm-calls/<id>/stdout.txt")
    output_format: Literal["text", "claude-json", "opencode-json", "codex-json", "agy-stream-json"] = Field(default="text", description="how stdout was read")
    output_schema: str | None = Field(default=None, description="name of the JSON Schema the CLI was asked to constrain its output to (structured output)")
    started_at: datetime
    duration_ms: int
    exit_code: int | None = None
