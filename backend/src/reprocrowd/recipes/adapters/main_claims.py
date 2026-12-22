"""The main claims of a paper, by the labels that the prompt gave its sentences and estimates."""
from __future__ import annotations

from typing import Any

from . import Converted


def convert(answer: Any) -> Converted:
    if not isinstance(answer, dict) or not isinstance(answer.get("claims"), list):
        raise ValueError("expected an object with a 'claims' list")
    return Converted(answer["claims"])
