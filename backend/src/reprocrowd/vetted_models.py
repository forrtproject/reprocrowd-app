"""Advisory, offline model recommendations. Historical flags are never reinterpreted."""
from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, model_validator

from .schemas.common import BenchmarkSource, Model, ModelBenchmark, ModelVetting, Vetting

LISTS: dict[str, tuple[str, ...]] = {
    "2026-12-19": ("opus", "neon", "sol"),
}
LEGACY = "2026-12-19"
ListVersion = Annotated[str, Field(pattern=r"^\S+$")]


def _tokens(model: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", model.lower()) if t]


CLAUDE_TIERS = frozenset({"opus", "sonnet", "haiku", "fable"})


def _name(model: str) -> str:
    """A model's identity for comparison: case, a bracketed CLI option (``[1m]``), a provider prefix (OpenCode's
    ``anthropic/``) and a dated snapshot suffix (``-20261101``) don't change which model it is."""
    name = model.strip().lower().split("[", 1)[0].rsplit("/", 1)[-1]
    return re.sub(r"-\d{8}$", "", name)


def _differs(requested: str, reported: str) -> bool:
    """Whether the CLI ran another model than the one requested. Only known spellings of the same model agree: a Claude tier
    alias (``opus``) and any ``claude-opus-<version>`` it resolves to, or names equal after ``_name``. Any other
    difference, such as an extra variant token (``gpt-6.2-sol`` reported as ``gpt-6.2-sol-mini``), is a mismatch."""
    asked, ran = _name(requested), _name(reported)
    if asked in CLAUDE_TIERS:
        return re.fullmatch(rf"claude-{asked}(-\d+)*", ran) is None
    return not asked or asked != ran


def historical_check(requested: str | None, reported: str | None, version: str = LEGACY) -> ModelVetting | None:
    """None when neither model is known (records made before every run had to name its model)."""
    requested, reported = (requested or "").strip() or None, (reported or "").strip() or None
    if not (requested or reported):
        return None
    tokens = set(_tokens(reported or requested or ""))
    entry = next((e for e in LISTS[version] if e in tokens), None)
    return ModelVetting(list_version=version, requested=requested, reported=reported,
                        mismatch=None if reported is None or requested is None else _differs(requested, reported),
                        vetted=entry is not None, entry=entry)


class Decision(Model):
    model: str = Field(pattern=r"^[a-z0-9][a-z0-9./_-]*$")
    effort: str = Field(pattern=r"^[a-z0-9_-]+$")
    aliases: list[str] = Field(default_factory=list)
    status: Literal["meets", "below"]


def _spelling(model: str) -> str:
    name = model.lower()
    if name.startswith(("claude-", "anthropic/claude-")):
        return name.removesuffix("[1m]")
    return name


# Antigravity names this release without a version number. Only its reviewed
# model/effort pairs are eligible, never an unqualified family or alias.
_NAMED_RELEASES = {("gemini-helium-high", "high"), ("gemini-helium-xhigh", "xhigh")}


class RecommendationList(Model):
    list_version: ListVersion
    benchmark: BenchmarkSource
    decisions: list[Decision]

    @model_validator(mode="after")
    def _unique(self) -> "RecommendationList":
        identities = set()
        releases = {}
        for row in self.decisions:
            for name in [row.model, *row.aliases]:
                key = (name, row.effort)
                named_release = name == row.model and key in _NAMED_RELEASES
                if (key in identities or not re.fullmatch(r"[a-z0-9][a-z0-9./_-]*", name)
                        or not (named_release or any(c.isdigit() for c in name.rsplit("/", 1)[-1]))):
                    raise ValueError("ambiguous or unversioned configuration")
                identities.add(key)
                if releases.setdefault(name, row.model) != row.model:
                    raise ValueError("a model alias must identify the same release at every effort")
        if not any((d.model, d.effort, d.status) == (self.benchmark.reference, self.benchmark.reference_effort, "meets")
                   for d in self.decisions):
            raise ValueError("the reference must qualify")
        return self

    def lookup(self, model: str, effort: str | None) -> Decision | None:
        # Never apply the looser mismatch rules to evidence. Even snapshots and
        # provider paths need reviewed mappings. [1m] is a Claude context option.
        name = _spelling(model)
        return next((d for d in self.decisions if d.effort == effort and (name == d.model or name in d.aliases)), None)


# Append reviewed lists in release order. Never fall back to family membership.
PUBLISHED: tuple[RecommendationList, ...] = (
    RecommendationList(
        list_version="2026-12-20",
        benchmark=BenchmarkSource(
            source="Artificial Analysis Intelligence Index",
            index_version="5.1",
            extract_date=date(2026, 12, 20),
            reference="gpt-6.2-sol",
            reference_effort="medium",
        ),
        decisions=[
            Decision(model="claude-fable-5-2", effort="low", status="meets"),
            Decision(model="claude-fable-5-2", effort="medium", status="meets"),
            Decision(model="claude-fable-5-2", effort="high", status="meets"),
            Decision(model="claude-fable-5-2", effort="xhigh", status="meets"),
            Decision(model="claude-fable-5-2", effort="max", status="meets"),
            Decision(model="claude-haiku-5-5", effort="low", status="below"),
            Decision(model="claude-haiku-5-5", effort="medium", status="below"),
            Decision(model="claude-haiku-5-5", effort="high", status="below"),
            Decision(model="claude-haiku-5-5", effort="xhigh", status="below"),
            Decision(model="claude-haiku-5-5", effort="max", status="below"),
            Decision(model="claude-opus-5-5", effort="low", status="below"),
            Decision(model="claude-opus-5-5", effort="medium", status="below"),
            Decision(model="claude-opus-5-5", effort="high", status="meets"),
            Decision(model="claude-opus-5-5", effort="xhigh", status="meets"),
            Decision(model="claude-opus-5-5", effort="max", status="meets"),
            Decision(model="claude-sonnet-5-5", effort="low", status="below"),
            Decision(model="claude-sonnet-5-5", effort="medium", status="below"),
            Decision(model="claude-sonnet-5-5", effort="high", status="below"),
            Decision(model="claude-sonnet-5-5", effort="xhigh", status="below"),
            Decision(model="claude-sonnet-5-5", effort="max", status="meets"),
            Decision(model="gemini-4-carbon-high", effort="high", status="meets"),
            Decision(model="gemini-4-carbon-low", effort="low", status="meets"),
            Decision(model="gemini-4-carbon-medium", effort="medium", status="meets"),
            Decision(model="gemini-4-hydrogen-high", effort="high", status="below"),
            Decision(model="gemini-4-hydrogen-low", effort="low", status="below"),
            Decision(model="gemini-4-hydrogen-medium", effort="medium", status="below"),
            Decision(model="gemini-4-hydrogen-xhigh", effort="xhigh", status="meets"),
            Decision(model="gemini-4-neon-high", effort="high", status="meets"),
            Decision(model="gemini-4-neon-low", effort="low", status="below"),
            Decision(model="gemini-4-neon-medium", effort="medium", status="meets"),
            Decision(model="gemini-4-neon-xhigh", effort="xhigh", status="meets"),
            Decision(model="gemini-helium-high", effort="high", status="meets"),
            Decision(model="gemini-helium-xhigh", effort="xhigh", status="meets"),
            Decision(model="gpt-6-luna", effort="low", status="below"),
            Decision(model="gpt-6-luna", effort="medium", status="below"),
            Decision(model="gpt-6-luna", effort="high", status="below"),
            Decision(model="gpt-6-luna", effort="xhigh", status="below"),
            Decision(model="gpt-6-luna", effort="max", status="below"),
            Decision(model="gpt-6.1-terra", effort="low", status="below"),
            Decision(model="gpt-6.1-terra", effort="medium", status="below"),
            Decision(model="gpt-6.1-terra", effort="high", status="below"),
            Decision(model="gpt-6.1-terra", effort="xhigh", status="below"),
            Decision(model="gpt-6.1-terra", effort="max", status="below"),
            Decision(model="gpt-6.2-sol", effort="low", status="below"),
            Decision(model="gpt-6.2-sol", effort="medium", status="meets"),
            Decision(model="gpt-6.2-sol", effort="high", status="meets"),
            Decision(model="gpt-6.2-sol", effort="xhigh", status="meets"),
            Decision(model="gpt-6.2-sol", effort="max", status="meets"),
            Decision(model="gpt-6.3-astra", effort="low", status="below"),
            Decision(model="gpt-6.3-astra", effort="medium", status="meets"),
            Decision(model="gpt-6.3-astra", effort="high", status="meets"),
            Decision(model="gpt-6.3-astra", effort="xhigh", status="meets"),
            Decision(model="gpt-6.3-astra", effort="max", status="meets"),
        ],
    ),
)


def _identity(name: str, current: RecommendationList | None) -> str:
    """Model identity is independent of whether the chosen effort was benchmarked."""
    name = _spelling(name)
    if current:
        name = next((d.model for d in current.decisions if name in d.aliases), name)
    claude = name.removeprefix("anthropic/").removesuffix("[1m]")
    return claude if claude.startswith("claude-") or claude in CLAUDE_TIERS else name


def _mismatch(requested: str, reported: str, current: RecommendationList | None) -> bool:
    asked, ran = _identity(requested, current), _identity(reported, current)
    if asked == ran:
        return False
    if asked in CLAUDE_TIERS:
        return re.fullmatch(rf"claude-{asked}(-[0-9]+)+", ran) is None
    # An undated Claude request may resolve to a dated snapshot. This does
    # not let that snapshot inherit the undated release's benchmark score.
    return not (asked.startswith("claude-") and re.sub(r"-[0-9]{8}$", "", ran) == asked)


def check(requested: str | None, reported: str | None, effort: str | None) -> ModelBenchmark | None:
    requested, reported = (requested or "").strip() or None, (reported or "").strip() or None
    if not (requested or reported):
        return None
    effort = (effort or "").strip() or None
    current = PUBLISHED[-1] if PUBLISHED else None
    row = current.lookup(reported or requested or "", effort) if current else None
    mismatch = _mismatch(requested, reported, current) if requested and reported else None
    return ModelBenchmark(requested=requested, reported=reported, mismatch=mismatch, effort=effort,
                          status=row.status if row else "unknown", list_version=current.list_version if current else None,
                          benchmark=current.benchmark if current else None)


STATUS = {"meets": "meets provisional benchmark", "below": "below benchmark", "unknown": "no comparable benchmark available"}
_snapshot = TypeAdapter(Vetting)


def label(v: Vetting | dict | None) -> str:
    """Short text for reports and the CLI."""
    if v is None:
        return "not checked against the vetted-model list"
    if isinstance(v, dict):
        v = _snapshot.validate_python(v)
    if isinstance(v, ModelBenchmark):
        text = STATUS[v.status]
        if v.benchmark:
            text += f" (list {v.list_version}, Artificial Analysis Intelligence Index v{v.benchmark.index_version}, {v.benchmark.extract_date})"
        if v.mismatch:
            text += " · model mismatch"
        return f"effort {v.effort or 'unknown'} · {text}"
    text = f"vetted model (list {v.list_version})" if v.vetted else f"not on the vetted-model list ({v.list_version})"
    return text + (f"; the CLI reported {v.reported}, not the requested {v.requested}" if v.mismatch else "")
