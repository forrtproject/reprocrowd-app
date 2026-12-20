"""Codenames for recipes. Run once when adding one, and commit the result; the program itself never makes names.

    uv run --project backend python -m reprocrowd.recipes.codenames
"""
from __future__ import annotations

import secrets
from importlib import resources

ADJECTIVES = """amber ashen autumn brisk cloudy coastal copper cobalt dappled distant dusky foggy frosty hazel hidden humming
indigo inland ivory linen lunar misty mossy nimble ochre quiet rustic sandy silent silver velvet windy""".split()
NOUNS = """acorn badger beacon birch canyon cedar comet cove delta ember falcon fern fjord glacier harbor heron
island juniper lagoon lantern maple meadow otter pebble plover quartz raven reef sparrow thicket tundra willow""".split()


def new_codename(taken: set[str]) -> str:
    """A random adjective-noun pair that no recipe, current or retired, has used."""
    free = [n for a in ADJECTIVES for b in NOUNS if (n := f"{a}-{b}") not in taken]
    return secrets.choice(free)


def published() -> set[str]:
    """The codenames of every recipe ever published, for any task."""
    tasks = resources.files("reprocrowd.recipes").joinpath("published").iterdir()
    return {f.name.removesuffix(".json") for task in tasks if task.is_dir() for f in task.iterdir()}


if __name__ == "__main__":
    print(new_codename(published()))
