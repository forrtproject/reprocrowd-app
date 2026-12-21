import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from reprocrowd.schemas.common import ModelVetting
from reprocrowd.vetted_models import LEGACY, LISTS, historical_check as check, label


@pytest.mark.parametrize("model, entry", [
    ("claude-opus-5-5", "opus"), ("opus", "opus"), ("opus[1m]", "opus"), ("anthropic/claude-opus-5-5", "opus"),
    ("gemini-4-neon-low", "neon"), ("gemini-4-neon-high", "neon"), ("gpt-6.2-sol", "sol"), ("GPT-6.2-SOL", "sol"),
])
def test_entries_match_whole_name_tokens(model, entry):
    v = check(model, None)
    assert (v.vetted, v.entry, v.requested, v.reported, v.mismatch, v.list_version) == (True, entry, model, None, None, LEGACY)


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-haiku-5-5", "gemini-4-flash", "gpt-6.2-mini", "solar-1", "neonate", "x/console"])
def test_other_models_are_flagged_not_refused(model):
    v = check(model, None)
    assert (v.vetted, v.entry) == (False, None)


def test_the_reported_model_wins_and_both_are_recorded():
    v = check("claude-opus-5-5", "claude-sonnet-5-5")  # asked for Opus, the CLI says Sonnet ran
    assert (v.requested, v.reported, v.mismatch, v.vetted) == ("claude-opus-5-5", "claude-sonnet-5-5", True, False)
    v = check("claude-sonnet-5-5", "claude-opus-5-5")
    assert (v.mismatch, v.vetted, v.entry) == (True, True, "opus")
    v = check("gpt-6.2-sol", None)  # Codex reports no model: the one passed to it is checked
    assert (v.reported, v.mismatch, v.vetted) == (None, None, True)
    assert check("gpt-6.2-sol", "  ").reported is None


@pytest.mark.parametrize("requested, reported", [
    ("opus", "claude-opus-5-5"), ("opus[1m]", "claude-opus-5-5"), ("sonnet", "claude-sonnet-5-5"), ("OPUS", "claude-opus-5-5"), ("opus", "claude-opus-4"),
    ("claude-opus-5-5", "claude-opus-5-5"), ("claude-opus-5-5", "claude-opus-5-5-20261101"), ("claude-opus-5-5[1m]", "claude-opus-5-5"),
    ("anthropic/claude-opus-5-5", "claude-opus-5-5"), ("gemini-4-neon-high", "gemini-4-neon-high"),
])
def test_known_spellings_of_the_same_model_are_no_mismatch(requested, reported):
    assert check(requested, reported).mismatch is False


@pytest.mark.parametrize("requested, reported", [
    ("opus", "claude-sonnet-5-5"), ("claude-opus-5-5", "claude-opus-4-1"), ("gemini-4-neon-high", "gemini-4-neon-low"), ("[1m]", "claude-opus-5-5"),
    ("gpt-6.2-sol", "gpt-6.2-sol-mini"), ("claude-opus-5-5", "claude-opus-5-5-fast"), ("gemini-4-neon", "gemini-4-neon-high"), ("opus", "opus-lite"),
    ("claude-opus-5", "claude-opus-5-5"),
])
def test_a_different_model_is_a_mismatch(requested, reported):
    assert check(requested, reported).mismatch is True


def test_records_without_a_model_are_not_checked():
    assert check("", None) is None and check(None, None) is None
    assert label(None) == "not checked against the vetted-model list"
    assert check(None, "claude-opus-5-5").mismatch is None  # nothing to compare the report with


def test_inconsistent_records_do_not_validate():
    ok = check("claude-opus-5-5", None).model_dump()
    for bad in ({"vetted": False}, {"entry": None}, {"mismatch": False}, {"requested": None}, {"requested": ""},
                {"reported": "", "mismatch": False}):
        with pytest.raises(ValidationError):
            ModelVetting.model_validate({**ok, **bad})


def test_labels_name_the_list_version_and_a_mismatch():
    assert label(check("claude-opus-5-5", None)) == f"vetted model (list {LEGACY})"
    assert label(check("opus", "claude-opus-5-5")) == f"vetted model (list {LEGACY})"
    assert label(check("claude-opus-5-5", "claude-sonnet-5-5").model_dump()) == (
        f"not on the vetted-model list ({LEGACY}); the CLI reported claude-sonnet-5-5, not the requested claude-opus-5-5")


def test_the_documented_versions_are_exactly_the_lists():
    contracts = (Path(__file__).parents[2] / "docs" / "contracts.md").read_text(encoding="utf-8")
    table = contracts.split("**Vetted models.**", 1)[1].split("\n\n", 2)[1]
    documented = {m[1]: tuple(re.findall(r"`([^`]+)`", m[2])) for m in re.finditer(r"^\| `([^`]+)` \| (.+) \|$", table, re.M)}
    assert documented == LISTS and LEGACY in LISTS
