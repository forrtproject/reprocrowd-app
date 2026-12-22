"""A paper's main claims and the estimates behind them: main_claims.json and the model's answer format."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import ConfigDict, Field, model_validator

from .common import Model, RecipeUse
from .curation import Ref, _LlmItem


class EstimateRef(Model):
    """What a claim rests on: a target, or one cell of a table target. Counted from 0 in the target's rows."""

    model_config = ConfigDict(json_schema_extra={
        "if": {"properties": {"row": {"type": "integer"}}, "required": ["row"]},
        "then": {"properties": {"col": {"type": "integer"}}, "required": ["col"]},
        "else": {"properties": {"col": {"type": "null"}}}})

    target: str = Field(pattern=r"^T\d{3,}$")
    row: int | None = Field(default=None, ge=0, description="table targets only")
    col: int | None = Field(default=None, ge=0, description="table targets only")

    @model_validator(mode="after")
    def _cell(self):
        if (self.row is None) != (self.col is None):
            raise ValueError("row and col go together")
        return self

    @property
    def key(self) -> str:
        return self.target if self.row is None else f"{self.target}[{self.row},{self.col}]"


class ClaimQuote(Ref):
    """A sentence that states the claim. Only its place is kept; the words are read from the paper."""

    sha256: str = Field(description="of the sentence when it was chosen; if the text at that place differs now, the quote is no longer used")


class ClaimContent(Model):
    """One claim: where the paper states it and what supports it."""

    quotes: list[ClaimQuote] = Field(min_length=1)
    direct: list[EstimateRef] = Field(default_factory=list, description="the estimates that the claim asserts; empty: none supports it directly")
    context: list[EstimateRef] = Field(default_factory=list, description="related results that the claim doesn't assert")
    not_extracted: list[Ref] = Field(default_factory=list, description="sentences, tables or figures that report a direct estimate which isn't a target")


class MainClaimsRun(Model):
    """One model call that looked for the paper's main claims."""

    call: str = Field(description="id of the model call in llm-calls/")
    recipe: RecipeUse
    model: str
    model_used: str | None = None
    found_at: datetime
    seen: dict[str, str] = Field(description="target id -> SHA-256 of the target as the model saw it; a link to a target that changed since is no longer used")
    claims: list[ClaimContent] = Field(description="most important first")


class PersonClaim(ClaimContent):
    """A claim that a person added or corrected. It holds until they change it, whatever a later search finds."""

    id: str = Field(pattern=r"^P\d+$")
    replaces: ClaimContent | None = Field(default=None, description="the model's claim that was corrected; null: added by hand")
    beside: str | None = Field(default=None, description="for a claim added by hand: the search whose claims were there already, so that none of them is taken for the same claim")


class RemovedClaim(ClaimContent):
    """A claim of the model's that a person said isn't a main claim."""

    id: str = Field(pattern=r"^R\d+$")


class MainClaimsFile(Model):
    """main_claims.json (local only). What a person decided is kept apart from what the model found, so finding again keeps it."""

    schema_version: Literal["1.0"] = "1.0"
    kind: Literal["main-claims"] = "main-claims"
    run: MainClaimsRun | None = Field(default=None, description="the last search")
    person: list[PersonClaim] = Field(default_factory=list)
    removed: list[RemovedClaim] = Field(default_factory=list)


class MainClaimLlmItem(_LlmItem):
    quotes: list[str] = Field(min_length=1, description="labels of sentences: S12")
    direct: list[str] = Field(default_factory=list, description="targets (T001) and table cells (T006[3,1])")
    context: list[str] = Field(default_factory=list)
    not_extracted: list[str] = Field(default_factory=list, description="labels of sentences, tables or figures")


class MainClaimsLlmOutput(_LlmItem):
    """Output format of the prompt that finds a paper's main claims."""

    claims: list[MainClaimLlmItem]
