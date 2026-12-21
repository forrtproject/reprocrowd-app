"""Codenames for recipes. Run once when adding one, and commit the result; the program itself never makes names.

    uv run --project backend python -m reprocrowd.recipes.codenames
"""
from __future__ import annotations

import secrets
from importlib import resources

QUALITIES = """alpine autumn breezy brisk cloudy coastal dappled dewy distant drifting drowsy dusky dusty earthen evening foggy
frosty gentle hidden humming hushed inland leafy lunar midnight misty morning mossy nimble northern polar quiet rainy roaming
rolling rustic salty sandy silent snowy southern starry stormy sunlit tidal wandering windy winter wooded""".split()
COLOURS = """amber ashen cerulean cinnamon clay cobalt copper coral crimson denim emerald flannel ginger granite hazel indigo ivory
jade lavender lilac linen marble ochre olive porcelain russet saffron scarlet silver slate teal velvet""".split()  # and materials
NOUNS = """acorn alder aspen badger beacon birch bison brook cabin canyon cavern cedar clover comet compass cove cricket curlew
delta dune ember falcon fern finch fjord geyser glacier grove harbor hare heath heron island juniper kestrel kettle lagoon
lantern lichen lynx maple marmot marten meadow moth orchard osprey otter pebble pine plover poppy prairie puffin quartz raven
reef sparrow spruce thicket thistle tundra walrus willow""".split()


def new_codename(taken: set[str]) -> str:
    """A random quality-colour-noun name, e.g. ``misty-copper-heron``, that no recipe, current or retired, has used."""
    free = [n for q in QUALITIES for c in COLOURS for b in NOUNS if (n := f"{q}-{c}-{b}") not in taken]
    return secrets.choice(free)


def published() -> set[str]:
    """The codenames of every recipe ever published, for any task."""
    tasks = resources.files("reprocrowd.recipes").joinpath("published").iterdir()
    return {f.name.removesuffix(".json") for task in tasks if task.is_dir() for f in task.iterdir()}


if __name__ == "__main__":
    print(new_codename(published()))
