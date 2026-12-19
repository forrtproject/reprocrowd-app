"""The vetted-model list: the models the project currently considers good enough for the LLM pipeline (issue 80).

Each record that names a model also stores whether that model was on the list, and which list version it was checked
against. A record written under an older list keeps its flag: the version says what it was measured against. Lists are
never edited in place; a change adds a new version and makes it CURRENT, so every stored version stays resolvable here.

An entry matches a model whose name contains it as a whole token: "opus" matches ``claude-opus-5-5``, ``opus`` and
``opus[1m]``; "neon" matches ``gemini-4-neon-high``; "sol" matches ``gpt-6.2-sol``. Being off the list is a flag in
the records and the report, never a refusal.
"""
from __future__ import annotations

import re

from .schemas.common import ModelVetting

LISTS: dict[str, tuple[str, ...]] = {
    "2026-12-19": ("opus", "neon", "sol"),
}
CURRENT = "2026-12-19"


def _tokens(model: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", model.lower()) if t}


def check(requested: str | None, used: str | None, version: str = CURRENT) -> ModelVetting | None:
    """Check the reported model when the CLI named one, else the model passed to it. None when neither is known (records
    made before every run had to name its model)."""
    model, basis = ((used or "").strip(), "reported") if (used or "").strip() else ((requested or "").strip(), "requested")
    if not model:
        return None
    tokens = _tokens(model)
    match = next((entry for entry in LISTS[version] if entry in tokens), None)
    return ModelVetting(list_version=version, model=model, basis=basis, vetted=match is not None, entry=match)


def label(v: ModelVetting | dict | None) -> str:
    """Short text for reports and the CLI."""
    if v is None:
        return "not checked against the vetted-model list"
    if isinstance(v, dict):
        v = ModelVetting.model_validate(v)
    return f"vetted model (list {v.list_version})" if v.vetted else f"not on the vetted-model list ({v.list_version})"
