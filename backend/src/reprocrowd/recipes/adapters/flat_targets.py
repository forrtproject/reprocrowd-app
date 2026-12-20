"""Answers that already are a flat list of targets."""
from __future__ import annotations

from typing import Any

from . import Converted


def convert(answer: Any) -> Converted:
    items = answer.get("targets") if isinstance(answer, dict) else None
    if not isinstance(items, list):
        raise ValueError("expected an object with a 'targets' list")
    return Converted(items)
