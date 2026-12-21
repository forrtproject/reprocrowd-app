"""The provisional award rules of the three badges, and their artwork (templates/badges/<kind>/<level>.svg).

computational (from the verdict the report leads with): any reproduced_* status earns it; partial_reproduction is partial;
failed_reproduction is not earned; blocked, inconclusive and stale_or_invalid are not assessed.
recreation (from comparison.json, figures left out): every result matches earns it; at least half match is partial; fewer is
not earned; nothing to compare is not assessed. Within a tolerance is not a match.
descriptive (from a current descriptive.json): every reported analysis consistent, no unreported analysis or variant in the
code and complete coverage earn it; at least one consistent is partial; none is not earned. An analysis not found while author
scripts were left out may be in one of them, so it counts neither way; if that is every analysis, the check is not assessed.
"""
from __future__ import annotations

from functools import cache
from pathlib import Path

from markupsafe import Markup

from .schemas.badges import Badge, BadgeKind, BadgeLevel
from .schemas.comparison import Comparison
from .schemas.descriptive import Descriptive
from .schemas.original_code import PackageVerdict, ProvisionalVerdict

LEVEL_LABEL: dict[str, str] = {"earned": "Earned", "partial": "Partial", "not_earned": "Not earned", "not_assessed": "Not assessed"}
KIND_LABEL: dict[str, str] = {"computational": "Computational reproducibility", "descriptive": "Descriptive reproducibility",
                              "recreation": "Recreation"}


def _n(k: int, one: str, many: str | None = None) -> str:
    return f"{k} {one if k == 1 else (many or one + 's')}"


def shown_verdict(v: PackageVerdict, prov: ProvisionalVerdict | None) -> PackageVerdict | ProvisionalVerdict:
    """The verdict a report leads with: the machine-generated one while a model's unreviewed work decides some result."""
    return prov if prov is not None and prov.machine_confirmed else v


def computational(v: PackageVerdict, prov: ProvisionalVerdict | None) -> Badge:
    shown = shown_verdict(v, prov)
    s, k = shown.package_status, shown.counts
    level: BadgeLevel = ("earned" if s.startswith("reproduced_") else "partial" if s == "partial_reproduction"
                         else "not_earned" if s == "failed_reproduction" else "not_assessed")
    if not shown.total_targets:
        line = "No results reported in the paper were selected for checking."
    elif s == "blocked":
        line = "Blockers prevented checking any of the paper's results."
    elif s == "stale_or_invalid":
        line = "The run or the package changed since the verdict; run the code and regenerate the report."
    else:
        ok = k.get("verified", 0) + k.get("verified_within_rounding", 0)
        parts = [f"{ok} of {shown.total_targets} selected results reproduced"]
        if k.get("failed_verification"):
            parts.append(f"{k['failed_verification']} did not")
        if k.get("different_specification"):
            parts.append(f"{k['different_specification']} computed differently from the paper")
        if k.get("unverifiable_blocked"):
            parts.append(f"{k['unverifiable_blocked']} could not be checked")
        line = ", ".join(parts) + "."
        if s == "inconclusive" and shown.reason:  # not assessed, though results reproduced: say why
            line = f"Inconclusive: {shown.reason.rstrip('.')}. {line[0].upper()}{line[1:]}"
    machine = shown is prov
    return Badge(kind="computational", level=level, line=line, machine=machine, certified=v.package_status if machine else None)


def recreation(cmp: Comparison | None) -> Badge:
    summary = cmp.summary if cmp is not None else {}
    scored = sum(n for status, n in summary.items() if status != "figure")
    figures = summary.get("figure", 0)
    if not scored:
        return Badge(kind="recreation", level="not_assessed", machine=True,
                     line="No results to compare automatically." + (f" {_n(figures, 'figure')} compared visually." if figures else ""))
    m = summary.get("match", 0)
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
    level: BadgeLevel = ("earned" if consistent == len(rows) and not unreported and d.coverage.complete
                         else "partial" if consistent else "not_earned")
    parts = [f"{consistent} of {_n(len(rows), 'reported analysis', 'reported analyses')} described consistently with the code"]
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
