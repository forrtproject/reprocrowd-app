"""The AI settings of a reproduction: which profile, model and effort each kind of task uses."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

#: extraction: targets, the analysis plan and related searches; coding: the recreation agent and the original-code assistant.
Task = Literal["extraction", "coding", "interpretation", "descriptive"]
#: What a change of these settings puts out of date.
Section = Literal["extraction", "computational", "recreation", "descriptive", "interpretation"]


class AiChoice(BaseModel):
    model_config = {"extra": "forbid"}

    profile: str = Field(min_length=1, description="profile name in the service config: an agent profile for coding, else an LLM profile")
    model: str = Field(min_length=1)
    effort: str = Field(min_length=1, description="the profile's effort level when it was chosen")


class EarlierResult(BaseModel):
    """A result from before the settings were kept, made with others than those its reproduction then took."""

    model_config = {"extra": "forbid"}

    package: str = Field(description="folder of the package that holds it")
    task: Task
    choice: AiChoice


class AiSettingsFile(BaseModel):
    """``paper-ai.json`` beside paper.json, or ``jobs/ai/settings.json`` in a package without a paper. Local state, never archived."""

    model_config = {"extra": "forbid"}

    schema_version: Literal["1"] = "1"
    started_at: datetime | None = Field(default=None, description="when something first ran and the settings were fixed; null: tasks not "
                                                                  "listed follow the service's defaults")
    tasks: dict[Task, AiChoice] = Field(default_factory=dict)
    earlier: list[EarlierResult] = Field(default_factory=list, description="results that count as current although they were made with other "
                                                                           "settings, until the settings of their task change")
