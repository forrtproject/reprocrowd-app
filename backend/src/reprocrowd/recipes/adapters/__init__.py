"""Adapters: from a model's parsed answer to the items in it. A recipe's digest covers the whole file its adapter is in, so adapters
of recipes that should be able to change apart go in separate files."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class Converted:
    """What an adapter found in an answer. A field added here needs a default: the adapters of published recipes can't change."""

    items: list[Any]  # each shaped like the task's item in the flat answer format (TargetLlmItem, ActionLlmItem), not validated yet


#: Raises ValueError when the answer as a whole isn't what the recipe asked for; single bad items are found when they are validated.
Adapter = Callable[[Any], Converted]
