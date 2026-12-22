"""Numbers that report the same result in different places (issue #289): same_results.json and the model's answer format."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import ConfigDict, Field, model_validator

from .common import Model, RecipeUse
from .curation import _LlmItem


class ResultRef(Model):
    """One printed number: a number target, or a number in a cell of a table target. Counted from 0 in the target's rows."""

    model_config = ConfigDict(json_schema_extra={
        "if": {"properties": {"row": {"type": "integer"}}, "required": ["row"]},
        "then": {"properties": {"col": {"type": "integer"}}, "required": ["col"]},
        "else": {"properties": {"col": {"type": "null"}, "part": {"const": 0}}}})

    target: str = Field(pattern=r"^T\d{3,}$")
    row: int | None = Field(default=None, ge=0, description="table targets only")
    col: int | None = Field(default=None, ge=0, description="table targets only")
    part: int = Field(default=0, ge=0, description="which number of a cell that prints several, such as 4.5 (1.2)")

    @model_validator(mode="after")
    def _cell(self):
        if (self.row is None) != (self.col is None):
            raise ValueError("row and col go together")
        if self.row is None and self.part:
            raise ValueError("part is for table cells")
        return self

    @property
    def key(self) -> str:
        if self.row is None:
            return self.target
        return f"{self.target}[{self.row},{self.col}]" + (f"#{self.part}" if self.part else "")

    @property
    def place(self) -> str:
        """The key in words."""
        if self.row is None:
            return self.target
        return f"{self.target} row {self.row} column {self.col}" + (f" number {self.part + 1}" if self.part else "")


Certainty = Literal["same", "unsure"]


class FoundGroup(Model):
    """Numbers that the model says report one result."""

    quantity: str = Field(description="the model's words for the result; it hadn't seen the values")
    members: list[ResultRef] = Field(min_length=2)
    certainty: Certainty


class SameResultsRun(Model):
    """One model call that looked for numbers reporting the same result."""

    call: str = Field(description="id of the model call in llm-calls/")
    recipe: RecipeUse
    model: str
    model_used: str | None = None
    found_at: datetime
    seen: dict[str, str] = Field(description="target id -> SHA-256 of the target as the model was asked about it; a link of a target that changed since is no longer used")
    groups: list[FoundGroup]


class SameResultsFile(Model):
    """same_results.json (local only). What a person decided is kept apart from what the model found, so finding again keeps it."""

    schema_version: Literal["1.0"] = "1.0"
    kind: Literal["same-results"] = "same-results"
    run: SameResultsRun | None = Field(default=None, description="the last search")
    same: list[tuple[ResultRef, ResultRef]] = Field(default_factory=list, description="pairs a person says report the same result")
    different: list[tuple[ResultRef, ResultRef]] = Field(default_factory=list, description="pairs a person says don't")


class SameResultLlmItem(_LlmItem):
    quantity: str = ""
    members: list[int] = Field(min_length=1, description="the numbers in ⟦ ⟧")
    certainty: Certainty


class SameResultsLlmOutput(_LlmItem):
    """Output format of the prompt that finds numbers reporting the same result."""

    groups: list[SameResultLlmItem]
