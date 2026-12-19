from pathlib import Path

import pytest

from reprocrowd import vetted_models
from reprocrowd.vetted_models import CURRENT, LISTS, check, label


@pytest.mark.parametrize("model, entry", [
    ("claude-opus-5-5", "opus"), ("opus", "opus"), ("opus[1m]", "opus"), ("anthropic/claude-opus-5-5", "opus"),
    ("gemini-4-neon-low", "neon"), ("gemini-4-neon-high", "neon"), ("gpt-6.2-sol", "sol"), ("GPT-6.2-SOL", "sol"),
])
def test_entries_match_whole_name_tokens(model, entry):
    v = check(model, None)
    assert (v.vetted, v.entry, v.model, v.basis, v.list_version) == (True, entry, model, "requested", CURRENT)


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-haiku-5-5", "gemini-4-flash", "gpt-6.2-mini", "solar-1", "neonate", "x/console"])
def test_other_models_are_flagged_not_refused(model):
    v = check(model, None)
    assert (v.vetted, v.entry) == (False, None)


def test_the_reported_model_wins_over_the_request():
    v = check("claude-opus-5-5", "claude-sonnet-5-5")  # asked for Opus, the CLI says Sonnet ran
    assert (v.model, v.basis, v.vetted) == ("claude-sonnet-5-5", "reported", False)
    v = check("gpt-6.2-sol", None)  # Codex reports no model: the one passed to it is checked
    assert (v.model, v.basis, v.vetted) == ("gpt-6.2-sol", "requested", True)
    assert check("gpt-6.2-sol", "  ").basis == "requested"


def test_records_without_a_model_are_not_checked():
    assert check("", None) is None and check(None, None) is None
    assert label(None) == "not checked against the vetted-model list"


def test_labels_name_the_list_version():
    assert label(check("claude-opus-5-5", None)) == f"vetted model (list {CURRENT})"
    assert label(check("claude-sonnet-5-5", None).model_dump()) == f"not on the vetted-model list ({CURRENT})"


def test_every_list_version_is_documented():
    contracts = (Path(__file__).parents[2] / "docs" / "contracts.md").read_text(encoding="utf-8")
    assert CURRENT in LISTS
    for version, entries in LISTS.items():
        assert f"| `{version}` | {', '.join(f'`{e}`' for e in entries)} |" in contracts
    assert vetted_models.check("claude-opus-5-5", None, version=CURRENT).list_version == CURRENT
