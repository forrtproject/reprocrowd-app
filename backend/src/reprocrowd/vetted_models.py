"""The vetted-model list: the models the project currently considers good enough for the LLM pipeline (issue 80).

Each record that names a model also stores whether that model was on the list, and which list version it was checked
against. A record written under an older list keeps its flag: the version says what it was measured against. Lists are
never edited in place; a change adds a new version and makes it CURRENT, so every stored version stays resolvable here.

The model checked is the one the CLI output identifies, when it does, else the one passed to the CLI. Both are recorded,
and a reported model that differs from the request is flagged as a mismatch.

An entry matches a model whose name contains it as a whole ASCII token (split on anything but a-z and 0-9): "opus"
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


def _differs(requested: str, reported: str) -> bool:
    """A request names its model by alias or in full: ``opus``, ``sonnet[1m]`` and ``gemini-4-neon`` match a report that
    contains all of the request's tokens (``claude-opus-5-5``, ``claude-sonnet-5-5``, ``gemini-4-neon-high``). A context
    suffix in brackets is a CLI option, not part of the name."""
    asked = set(_tokens(requested.split("[", 1)[0]))
    return not asked or not asked <= set(_tokens(reported))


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
