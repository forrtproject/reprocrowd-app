"""Small types shared by several schemas."""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator


def now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


class Model(BaseModel):
    """Base for all ReproCrowd schemas: unknown fields are errors, so typos don't pass silently."""

    model_config = ConfigDict(extra="forbid")


class Producer(Model):
    """The tool that wrote a file, apart from the file's own schema_version."""

    name: Literal["ReproCrowd"] = "ReproCrowd"
    version: str


class Program(Model):
    """A program that uses the backend: the desktop app, rc, a script."""

    name: str = Field(min_length=1, max_length=64)
    version: str | None = Field(default=None, min_length=1, max_length=64)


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


def _present(*names: str) -> dict:
    """Optional fields may be absent or null. Require an actual value in both cases."""
    return {"required": list(names), "properties": {name: {"not": {"type": "null"}} for name in names}}


# Keep the exported JSON constraints in step with both snapshot validators.
_IDENTITY_RULES = [
    {"anyOf": [_present("requested"), _present("reported")]},
    {"if": _present("requested", "reported"), "then": _present("mismatch"), "else": {"not": _present("mismatch")}},
]


class ModelVetting(Model):
    """Whether the model behind a record was on the project's vetted-model list, and which list version decided it. The
    reported model is the one checked when the CLI output identifies one; otherwise the requested model is."""

    model_config = ConfigDict(json_schema_extra={"allOf": [
        *_IDENTITY_RULES,
        {"if": {"properties": {"vetted": {"const": True}}}, "then": _present("entry"), "else": {"not": _present("entry")}},
    ]})

    list_version: str = Field(description="version of the vetted-model list checked against (vetted-models.json in the reprocrowd package has every version)")
    requested: str | None = Field(default=None, min_length=1, description="the model passed to the CLI")
    reported: str | None = Field(default=None, min_length=1, description="the model identified from the CLI output: named by Claude's stream-json and "
                                                          "Antigravity's init event, inferred from Claude's modelUsage. None when the output "
                                                          "does not identify it (Codex, OpenCode, ambiguous modelUsage)")
    mismatch: bool | None = Field(default=None, description="whether the reported model differs from the requested one. Case, a bracketed "
                                                           "CLI option, a provider prefix, a dated snapshot suffix and a Claude tier alias "
                                                           "('opus' reported as 'claude-opus-5-5') are no difference; None unless both are known")
    vetted: bool = Field(description="whether the checked model matched an entry of that list version")
    entry: str | None = Field(default=None, description="the list entry it matched, exactly when vetted")

    @model_validator(mode="after")
    def _consistent(self) -> "ModelVetting":
        if not (self.requested or self.reported):
            raise ValueError("a vetting names the requested or the reported model")
        if (self.mismatch is None) != (self.reported is None or self.requested is None):
            raise ValueError("mismatch is set exactly when both the requested and the reported model are")
        if (self.entry is not None) != self.vetted:
            raise ValueError("entry is set exactly when the model is vetted")
        return self


class BenchmarkSource(Model):
    """The single extract behind a published ReproCrowd recommendation."""

    source: Literal["Artificial Analysis Intelligence Index"]
    index_version: str = Field(pattern=r"^[0-9]+(?:\.[0-9]+)*$")
    extract_date: date
    reference: Literal["gpt-6.2-sol"]
    reference_effort: Literal["medium"]


class ModelBenchmark(Model):
    """Snapshot for a release at the effort passed to the CLI. Never recomputed on read."""

    model_config = ConfigDict(json_schema_extra={"allOf": [
        *_IDENTITY_RULES,
        {"if": _present("benchmark"), "then": _present("list_version"), "else": {"not": _present("list_version")}},
        {"if": {"properties": {"status": {"enum": ["meets", "below"]}}}, "then": _present("effort", "benchmark")},
    ]})

    requested: str | None = Field(default=None, min_length=1)
    reported: str | None = Field(default=None, min_length=1)
    mismatch: bool | None = None
    effort: str | None = Field(default=None, min_length=1)
    status: Literal["meets", "below", "unknown"]
    list_version: str | None = Field(default=None, min_length=1)
    benchmark: BenchmarkSource | None = None

    @model_validator(mode="after")
    def _consistent(self, info: ValidationInfo) -> "ModelBenchmark":
        if info.context and info.context.get("before_benchmark"):
            raise ValueError("this file version predates benchmark decisions")
        if not (self.requested or self.reported):
            raise ValueError("a benchmark decision needs a model")
        if (self.mismatch is None) != (self.reported is None or self.requested is None):
            raise ValueError("mismatch is set exactly when both models are known")
        if (self.benchmark is None) != (self.list_version is None):
            raise ValueError("a benchmark list needs its source")
        if self.status != "unknown" and not (self.effort and self.benchmark):
            raise ValueError("a comparison needs effort and benchmark evidence")
        return self


Vetting = ModelBenchmark | ModelVetting


class RecipeUse(Model):
    """How a model was asked for targets or actions (recipes/)."""

    name: str = Field(min_length=1, description="the recipe, e.g. targets/linen-lantern")
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$", description="hash of the prompt, the answer format and the adapter that were used; "
                                                                     "with a custom prompt not the recipe's published one")
    custom_prompt: bool = Field(default=False, description="a caller-supplied prompt took the place of the recipe's own; its answer format "
                                                           "and adapter were used")


class LlmCall(Model):
    """Everything needed to understand (and repeat) one LLM call."""

    model_config = ConfigDict(json_schema_extra={
        "if": {"properties": {"task": {"enum": ["targets", "actions"]}}},
        "then": {"properties": {"recipe": {"type": "object"}, "template": {"type": "null"}}, "required": ["recipe"]},
        "else": {"properties": {"recipe": {"type": "null"}, "template": {"type": "string"}}, "required": ["template"]},
    })

    id: str = Field(description="also the folder llm-calls/<id>/ holding prompt.txt, stdout.txt, stderr.txt")
    task: Literal["reconcile", "targets", "actions", "interpretation", "descriptive"]
    profile: str = Field(description="name of the LLM profile in the service config")
    argv: list[str] = Field(description="the exact command line that was run (prompt goes to stdin)")
    model: str = Field(description='model passed to the CLI; runs without one are refused, so it is empty only in records made before that')
    model_used: str | None = Field(default=None, description="primary model identified from the CLI's modelUsage, if known")
    effort: str = Field(description="effort level passed to the CLI; runs without one are refused, so it is empty only in records made before that")
    vetting: Vetting | None = Field(default=None, description="advisory decision recorded at the time, absent in older records")
    recipe: RecipeUse | None = Field(default=None, description="targets and actions: the recipe that was used")
    template: Literal["default", "custom"] | None = Field(default=None, description="the other tasks: whether the built-in prompt template or a "
                                                                                   "caller-supplied one was used")
    instructions: str = Field(default="", description="extra instructions appended to the template")
    prompt: str = Field(description="the full prompt sent")
    output: str = Field(description="stdout of the call. In run records kept with the package (targets.json, actions.json) event-stream "
                                    "CLIs keep only answer and turn-status events; the raw stdout is in llm-calls/<id>/stdout.txt")
    output_format: Literal["text", "claude-json", "opencode-json", "codex-json", "agy-stream-json"] = Field(default="text", description="how stdout was read")
    output_schema: str | None = Field(default=None, description="name of the JSON Schema the CLI was asked to constrain its output to (structured output)")
    started_at: datetime
    duration_ms: int
    exit_code: int | None = None
    workspace: Literal["staged"] | None = Field(default=None, description="staged: the CLI started in a temporary copy of the "
                                                "project's permitted files, outside the project, because no OS sandbox could mask "
                                                "it; other files on the computer stayed readable. Absent: no staged workspace was used (the CLI started in the project "
                                                "folder, or in a folder the step chose itself)")

    @model_validator(mode="after")
    def _recipe_or_template(self) -> "LlmCall":
        by_recipe = self.task in ("targets", "actions")
        if (self.recipe is not None) != by_recipe or (self.template is not None) == by_recipe:
            raise ValueError("a targets or actions call names its recipe, any other call its template")
        return self


class LlmCallRecord(LlmCall):
    """llm-calls/<id>/call.json: the call as recorded on its own (copies inside targets.json and actions.json carry no version
    of their own: their file's version covers them)."""

    schema_version: Literal["1.3"] = "1.3"
