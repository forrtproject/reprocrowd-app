"""Finding a cycle among things that name one another: actions, entrypoints, bundles."""
from __future__ import annotations

from collections.abc import Mapping, Sequence


def find_cycle(deps: Mapping[str, Sequence[str]]) -> list[str] | None:
    """The first cycle found, as the ids along it with the first repeated at the end. ``deps``: each id and the ids it names; those
    that aren't keys are left out."""
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(n: str) -> list[str] | None:
        state[n] = 1
        stack.append(n)
        for d in deps[n]:
            if state.get(d) == 1:
                return stack[stack.index(d):] + [d]
            if d in deps and not state.get(d) and (c := visit(d)):
                return c
        stack.pop()
        state[n] = 2
        return None

    for n in deps:
        if not state.get(n) and (c := visit(n)):
            return c
    return None
