"""Adapters: from a model's parsed answer to the items in it. A recipe's digest covers the whole file its adapter is in, so adapters
of recipes that should be able to change apart go in separate files."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class Converted:
    """What an adapter found in an answer. A field added here needs a default: the adapters of published recipes can't change."""

    items: list[Any]  # each shaped like the task's item in the flat answer format (TargetLlmItem, ActionFlatLlmItem), not validated yet
    #: The findings the items are grouped in, each shaped like a BundleLlmItem; items then name theirs in ``bundle`` (a key) and a
    #: number its ``role`` (BundledTargetLlmItem). None: the recipe doesn't group items.
    bundles: list[Any] | None = None


#: Raises ValueError when the answer as a whole isn't what the recipe asked for; single bad items are found when they are validated.
Adapter = Callable[[Any], Converted]
