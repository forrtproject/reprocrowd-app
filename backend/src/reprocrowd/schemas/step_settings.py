"""How well the paper specifies each analysis step: step_settings.json and the model's answer format."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field, model_validator

from .common import Model, RecipeUse
from .curation import Ref, _LlmItem

Aspect = Literal["sample", "missing_data", "coding", "groups", "measure", "test", "interval", "model", "multiple_testing", "other"]
Label = Literal["unambiguous", "unspecified", "assumed"]
ChosenBy = Literal["person", "data", "agent"]


class StatedIn(Model):
    """The paper's words that settle a setting. The code found them in the passage."""

    ref: Ref
    quote: str = Field(min_length=1)


class SettingFields(Model):
    """One decision that whoever codes an analysis step has to settle and that can change a reported number."""

    actions: list[str] = Field(min_length=1, description="ids of the analysis steps it belongs to")
    aspect: Aspect
    question: str = Field(min_length=1, max_length=500, description="what has to be decided")
    stated: StatedIn | None = Field(default=None, description="where the paper settles it; null: it doesn't")
    detail: str | None = Field(default=None, max_length=1000, description="what the paper leaves open, in free words; missing, ambiguous and contradictory "
                                                                         "aren't told apart reliably, so there is no field for that")
    options: list[str] = Field(default_factory=list, max_length=12, description="plausible choices")
    targets: list[str] = Field(default_factory=list, description="ids of the targets it can change")
    value: str | None = Field(default=None, min_length=1, max_length=500, description="what the paper states or, where it doesn't, what was chosen")
    chosen_by: ChosenBy | None = Field(default=None, description="who chose the value where the paper doesn't state one")

    @model_validator(mode="after")
    def _choice(self):
        if self.stated is not None and self.chosen_by is not None:
            raise ValueError("a setting that the paper states isn't chosen by anyone")
        if self.stated is None and (self.value is None) != (self.chosen_by is None):
            raise ValueError("a chosen value and who chose it go together")
        return self

    @property
    def certainty(self) -> Label:
        if self.stated is not None:
            return "unambiguous"
        return "unspecified" if self.value is None else "assumed"


class StepSetting(SettingFields):
    id: str = Field(pattern=r"^S\d{3,}$")


class ReviewedSetting(StepSetting):
    """A setting that a person changed, added or removed. It takes the place of the model's one with the same id."""

    removed: bool = Field(default=False, description="a person says it isn't a setting of this analysis")
    reviewed_at: datetime


class StepSettingsRun(Model):
    """One model call that looked for the settings of the analysis steps."""

    call: str = Field(description="id of the model call in llm-calls/")
    recipe: RecipeUse
    model: str
    model_used: str | None = None
    found_at: datetime
    seen: dict[str, str] = Field(description="action id -> SHA-256 of the step as the model was asked about it; the settings of a step that changed since are stale")
    paper: str = Field(description="SHA-256 over the extractions of the paper; another one makes the search stale")
    settings: list[StepSetting]


class StepSettingsFile(Model):
    """step_settings.json (local only). What a person decided is kept apart from what the model found, so asking again keeps it."""

    schema_version: Literal["1.0"] = "1.0"
    kind: Literal["step-settings"] = "step-settings"
    run: StepSettingsRun | None = Field(default=None, description="the last search")
    reviewed: list[ReviewedSetting] = Field(default_factory=list)
    last_item: int = Field(default=0, ge=0, description="highest setting number ever issued; numbers aren't reused, because comments in the code name them")


class StepSettingLlmItem(_LlmItem):
    steps: list[str] = Field(min_length=1, description="ids of the steps that this decision belongs to")
    aspect: Aspect
    question: str = Field(min_length=1, description="the decision, as a question")
    status: Literal["stated", "data", "open"]
    value: str | None = Field(default=None, description="stated, data: what is settled; open: null")
    ref: str | None = Field(default=None, description="stated: the id of the passage")
    quote: str | None = Field(default=None, description="stated: the shortest exact words that settle it, copied character for character")
    detail: str | None = Field(default=None, description="open: what the paper leaves open and why it matters; data: which file and column settle it")
    options: list[str] = Field(default_factory=list, description="open: 2 to 4 plausible choices, the most plausible first")
    targets: list[str] = Field(default_factory=list, description="ids of the targets that depend on it")


class StepSettingsLlmOutput(_LlmItem):
    """Output format of the prompt that finds the settings of each analysis step."""

    settings: list[StepSettingLlmItem]
