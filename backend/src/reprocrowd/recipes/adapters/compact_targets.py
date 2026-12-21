"""Flat list of targets whose table rows are populated deterministically from the document."""
from __future__ import annotations

from typing import Any

from . import Converted

#: Tells recipes.extract to fill table items' expected rows directly from doc.tables when available.
RESOLVE_TABLE_ROWS = True


def convert(answer: Any) -> Converted:
    items = answer.get("targets") if isinstance(answer, dict) else None
    if not isinstance(items, list):
        raise ValueError("expected an object with a 'targets' list")
    return Converted(items)


convert.RESOLVE_TABLE_ROWS = RESOLVE_TABLE_ROWS  # type: ignore[attr-defined]
