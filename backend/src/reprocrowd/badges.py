"""The provisional award rules of the three badges, and their artwork (templates/badges/<kind>/<level>.svg).

computational (from the verdict the report leads with): any reproduced_* status earns it; partial_reproduction is partial;
failed_reproduction is not earned; blocked, inconclusive and stale_or_invalid are not assessed.
recreation (from comparison.json, figures left out): every result matches earns it; at least half match is partial; fewer is
not earned; nothing to compare is not assessed. A partial match (off in the last digit) is not a match.
A current Descriptive check earns the badge when coverage is complete, every reported analysis is consistent, there is
no shared difference and the code contains no unreported analysis or variant. Otherwise, at least one consistent analysis
earns partial credit. With no consistent analysis the badge is not earned. An empty inventory or one where every analysis
could be in an omitted script is not assessed.
"""
from __future__ import annotations

from functools import cache
from pathlib import Path

from markupsafe import Markup

from .schemas.badges import Badge, BadgeKind, BadgeLevel
from .schemas.comparison import Comparison, matched_count
from .schemas.descriptive import Descriptive
from .schemas.original_code import PackageVerdict
from .verdict import headline

LEVEL_LABEL: dict[str, str] = {"earned": "Earned", "partial": "Partial", "not_earned": "Not earned", "not_assessed": "Not assessed"}
KIND_LABEL: dict[str, str] = {"computational": "Computational reproducibility", "descriptive": "Descriptive reproducibility",
                              "recreation": "Recreation"}


def _n(k: int, one: str, many: str | None = None) -> str:
    return f"{k} {one if k == 1 else (many or one + 's')}"


def computational(v: PackageVerdict) -> Badge:
    s = v.package_status
    level: BadgeLevel = ("earned" if s.startswith("reproduced_") else "partial" if s == "partial_reproduction"
                         else "not_earned" if s == "failed_reproduction" else "not_assessed")
    line = headline(v)
    if level == "not_assessed":
        line += f". {v.reason}"
    return Badge(kind="computational", level=level, line=line, machine=v.judged_by == "Judged by AI")


def recreation(cmp: Comparison | None) -> Badge:
    summary = cmp.summary if cmp is not None else {}
    scored = sum(n for status, n in summary.items() if status != "figure")
    figures = summary.get("figure", 0)
    if not scored:
        return Badge(kind="recreation", level="not_assessed", machine=True,
                     line="No results to compare automatically." + (f" {_n(figures, 'figure')} compared visually." if figures else ""))
    m = matched_count(summary)
    level: BadgeLevel = "earned" if m == scored else "partial" if m * 2 >= scored else "not_earned"
    line = f"{m} of {scored} selected results match the paper" + (f"; {_n(figures, 'figure')} compared visually" if figures else "") + "."
    return Badge(kind="recreation", level=level, line=line, machine=True)


def descriptive(d: Descriptive | None) -> Badge:
    rows = d.reported_analyses if d is not None else []
    if not rows:
        return Badge(kind="descriptive", level="not_assessed", machine=d is not None,
                     line="No reported analyses were checked." if d is not None else "Not run.")
    unseen = sum(r.status == "not_found_in_code" for r in rows) if d.coverage.omitted else 0
    left_out = _n(len(d.coverage.omitted), "author script")
    unreported = sum(c.kind in ("analysis", "variant") for c in d.code_only)
    extra = f"the code holds {_n(unreported, 'unreported analysis or variant', 'unreported analyses or variants')}"
    if unseen == len(rows):
        line = (f"None of the {_n(unseen, 'reported analysis', 'reported analyses')} could be checked: {left_out} left out of the check may "
                "hold them")
        return Badge(kind="descriptive", level="not_assessed", machine=True, line=line + (f"; {extra}." if unreported else "."))
    consistent = sum(r.status == "consistent" for r in rows)
    shared = len(d.shared_differences)
    level: BadgeLevel = ("earned" if consistent == len(rows) and not shared and not unreported and d.coverage.complete
                         else "partial" if consistent else "not_earned")
    parts = [f"{consistent} of {_n(len(rows), 'reported analysis', 'reported analyses')} described consistently with the code"]
    if shared:
        affected = len({a for rule in d.shared_differences for a in rule.affected_analyses})
        if d.policy != "reprocrowd-descriptive/6":  # these judged an analysis apart from the shared differences that affect it
            parts = [f"{consistent} of {len(rows)} analyses consistent on their own steps"]
        parts.append(f"{_n(shared, 'shared difference')} affecting {_n(affected, 'analysis', 'analyses')}")
    if unreported:
        parts.append(extra)
    if unseen:
        parts.append(f"{unseen} not found, but {left_out} left out of the check may hold {'it' if unseen == 1 else 'them'}")
    elif not d.coverage.complete:
        parts.append("not all of the paper or the code was checked")
    return Badge(kind="descriptive", level=level, line="; ".join(parts) + ".", machine=True)


def not_assessed(kind: BadgeKind, line: str) -> Badge:
    return Badge(kind=kind, level="not_assessed", line=line, machine=False)


@cache
def _svg(kind: str, level: str) -> str:
    return (Path(__file__).parent / "templates" / "badges" / kind / f"{level.replace('_', '-')}.svg").read_text(encoding="utf-8")


def svg(b: Badge) -> Markup:
    """The badge's artwork, inline (the files hold no ids, so several on a page can't clash)."""
    return Markup(_svg(b.kind, b.level))
