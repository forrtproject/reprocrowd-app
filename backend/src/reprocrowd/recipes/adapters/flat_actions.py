"""Answers that already are a flat list of actions."""
from __future__ import annotations

from typing import Any

from . import Converted


def convert(answer: Any) -> Converted:
    items = answer.get("actions") if isinstance(answer, dict) else None
    if not isinstance(items, list):
        raise ValueError("expected an object with a 'actions' list")
    return Converted(items)
