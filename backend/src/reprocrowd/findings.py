"""The findings (bundles) that results belong to, as the report shows them. For display only: a comparison or verdict never looks at
a bundle, since every target is checked by itself (docs/contracts.md, "Bundles")."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .schemas.curation import Target, TargetBundle


@dataclass(frozen=True)
class Line:
    """A line of a table of results: the heading of a finding, or a result."""

    depth: int
    bundle: TargetBundle | None = None  # a heading
    row: Any = None  # a result, as it was given
    text: str = ""  # what to call the result here: under its finding's heading, without the finding's own description


def by_finding(rows: Iterable[Any], bundles: Iterable[TargetBundle], targets: Mapping[str, Target]) -> list[Line]:
    """``rows`` (with the target's ID as ``target`` or ``target_id``) under headings for the findings they belong to, nested as the
    bundles are. A finding is where its first result was; of a finding, its own results come before those of the findings in it. One
    with a single result among ``rows`` gets no heading. Rows without a bundle stay as they are."""
    found = {b.id: b for b in bundles}
    own: dict[str, list[Any]] = {}  # bundle → its rows
    inside: dict[str, list[str]] = {}  # bundle → the bundles in it that hold rows
    top: list[Any] = []  # rows without a bundle, and the outermost bundles
    placed: set[str] = set()
    for row in rows:
        key = targets[_id(row)].bundle if _id(row) in targets else None
        if key not in found:
            top.append(row)
            continue
        own.setdefault(key, []).append(row)
        while key not in placed:
            placed.add(key)
            parent = found[key].parent
            if parent not in found:
                top.append(found[key])
                break
            inside.setdefault(parent, []).append(key)
            key = parent

    def count(key: str) -> int:
        return len(own.get(key, ())) + sum(count(k) for k in inside.get(key, ()))

    def lines(key: str, depth: int) -> list[Line]:
        if count(key) == 1:
            while key not in own:
                key, = inside[key]
            return [_line(own[key][0], depth, targets)]
        out = [Line(depth, bundle=found[key])]
        out += [_line(row, depth + 1, targets, found[key]) for row in own.get(key, ())]
        return out + [line for k in inside.get(key, ()) for line in lines(k, depth + 1)]

    return [line for x in top for line in (lines(x.id, 0) if isinstance(x, TargetBundle) else [_line(x, 0, targets)])]


def _id(row: Any) -> str:
    return row.target if hasattr(row, "target") else row.target_id


def _line(row: Any, depth: int, targets: Mapping[str, Target], heading: TargetBundle | None = None) -> Line:
    target = targets.get(_id(row))
    text = target.description if target is not None else getattr(row, "description", "")
    if heading is not None and target is not None:
        role = (target.role or "").replace("_", " ")
        if text == heading.description:
            text = (heading.measure if role == "point" else role) or role or ("finding" if target.type == "categorical" else text)
        elif text.startswith(heading.description + ", "):
            text = text[len(heading.description) + 2:]
        elif text.startswith(heading.description + " ("):  # a point value with a label
            text = f"{heading.measure or role} {text[len(heading.description) + 1:]}".strip()
    return Line(depth, row=row, text=text[:1].upper() + text[1:] if heading is not None else text)
