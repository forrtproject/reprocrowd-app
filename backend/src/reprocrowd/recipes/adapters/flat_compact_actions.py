"""A flat list of actions, each a methods unit without a key or dependencies, read from a prompt that keeps table captions while
omitting numeric table cell grids."""
from __future__ import annotations

from typing import Any

from . import Converted

#: Tells recipes.extract to omit numeric table cell rows from the prompt (keeping table IDs and captions).
WITH_TABLES = False


def convert(answer: Any) -> Converted:
    items = answer.get("actions") if isinstance(answer, dict) else None
    if not isinstance(items, list):
        raise ValueError("expected an object with an 'actions' list")
    return Converted(items)


convert.WITH_TABLES = WITH_TABLES  # type: ignore[attr-defined]
