import pytest
from pydantic import ValidationError

from reprocrowd.schemas.common import ModelVetting
from reprocrowd.vetted_models import LEGACY, historical_check as check, label


def test_entries_match_whole_name_tokens():
    v = check("claude-opus-5-5", None)
    assert (v.vetted, v.entry, v.requested, v.reported, v.mismatch, v.list_version) == (True, "opus", "claude-opus-5-5", None, None, LEGACY)


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "neonate"])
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


def test_known_spellings_of_the_same_model_are_no_mismatch():
    assert check("opus[1m]", "claude-opus-5-5").mismatch is False


def test_a_different_model_is_a_mismatch():
    assert check("opus", "claude-sonnet-5-5").mismatch is True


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
