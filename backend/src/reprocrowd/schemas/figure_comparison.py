"""The answer to a visual comparison of two figures."""
from typing import Annotated, Literal

from pydantic import Field

from .common import Model


class FigureComparisonLlmOutput(Model):
    judgement: Literal["looks_same", "differs", "cannot_tell"]
    differences: list[Annotated[str, Field(min_length=1, max_length=1000)]] = Field(max_length=30)
    confidence: Literal["low", "medium", "high"]
    summary: str = Field(min_length=1, max_length=2000)
