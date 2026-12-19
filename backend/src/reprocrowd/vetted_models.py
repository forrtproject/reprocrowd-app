"""The vetted-model list: the models the project currently considers good enough for the LLM pipeline (issue 80).

Each record that names a model also stores whether that model was on the list, and which list version it was checked
against. A record written under an older list keeps its flag: the version says what it was measured against. Lists are
never edited in place; a change adds a new version and makes it CURRENT, so every stored version stays resolvable here.

The model checked is the one the CLI output identifies, when it does, else the one passed to the CLI. Both are recorded,
and a reported model that differs from the request is flagged as a mismatch (see ``_differs``).

An entry matches a model whose name, ignoring case, contains it as a whole ASCII token (split on anything but a-z and 0-9): "opus"
matches ``claude-opus-5-5``, ``opus`` and ``opus[1m]``; "neon" matches ``gemini-4-neon-high``; "sol" matches
``gpt-6.2-sol``. Being off the list is a flag in the records and the report, never a refusal.
"""
from __future__ import annotations

import re

from .schemas.common import ModelVetting

LISTS: dict[str, tuple[str, ...]] = {
    "2026-12-19": ("opus", "neon", "sol"),
}
CURRENT = "2026-12-19"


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


def check(requested: str | None, reported: str | None, version: str = CURRENT) -> ModelVetting | None:
    """None when neither model is known (records made before every run had to name its model)."""
    requested, reported = (requested or "").strip() or None, (reported or "").strip() or None
    if not (requested or reported):
        return None
    tokens = set(_tokens(reported or requested or ""))
    entry = next((e for e in LISTS[version] if e in tokens), None)
    return ModelVetting(list_version=version, requested=requested, reported=reported,
                        mismatch=None if reported is None or requested is None else _differs(requested, reported),
                        vetted=entry is not None, entry=entry)


def label(v: ModelVetting | dict | None) -> str:
    """Short text for reports and the CLI."""
    if v is None:
        return "not checked against the vetted-model list"
    if isinstance(v, dict):
        v = ModelVetting.model_validate(v)
    text = f"vetted model (list {v.list_version})" if v.vetted else f"not on the vetted-model list ({v.list_version})"
    return text + (f"; the CLI reported {v.reported}, not the requested {v.requested}" if v.mismatch else "")
