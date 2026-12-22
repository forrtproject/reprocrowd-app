"""Groups of numbers that report the same result, by the markers the prompt gave them."""
from __future__ import annotations

from typing import Any

from . import Converted


def convert(answer: Any) -> Converted:
    if not isinstance(answer, dict) or not isinstance(answer.get("groups"), list):
        raise ValueError("expected an object with a 'groups' list")
    return Converted(answer["groups"])
