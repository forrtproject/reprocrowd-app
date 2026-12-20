"""Answers that already are a flat list of items."""
from __future__ import annotations

from typing import Any

from . import Converted


def targets(answer: Any) -> Converted:
    return _items(answer, "targets")


def actions(answer: Any) -> Converted:
    return _items(answer, "actions")


def _items(answer: Any, key: str) -> Converted:
    items = answer.get(key) if isinstance(answer, dict) else None
    if not isinstance(items, list):
        raise ValueError(f"expected an object with a {key!r} list")
    return Converted(items)
