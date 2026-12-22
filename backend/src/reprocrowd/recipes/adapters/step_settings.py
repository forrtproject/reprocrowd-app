"""The settings of the analysis steps, each still to be validated and checked against the paper."""
from __future__ import annotations

from typing import Any

from . import Converted


def convert(answer: Any) -> Converted:
    if not isinstance(answer, dict) or not isinstance(answer.get("settings"), list):
        raise ValueError("expected an object with a 'settings' list")
    return Converted(answer["settings"])
