"""The award rules of the three badges (badges.py) and their artwork."""
from types import SimpleNamespace as NS

import pytest

from reprocrowd import badges


def verdict(status, total=4, machine=0, **counts):
    return NS(package_status=status, total_targets=total, judged_by="Judged by AI" if machine else None, confined=True, failed_required_scripts=0, reason="",
              counts={"verified": 0, "verified_within_rounding": 0, "failed_verification": 0, "different_specification": 0,
                      "unverifiable_blocked": 0, **counts})


@pytest.mark.parametrize("status, level", [
    ("reproduced_original", "earned"), ("reproduced_with_technical_adaptations", "earned"), ("reproduced_with_translation", "earned"),
    ("reproduced_with_approved_changes", "earned"), ("reproduced_with_translation_and_approved_changes", "earned"),
    ("partial_reproduction", "partial"), ("failed_reproduction", "not_earned"),
    ("blocked", "not_assessed"), ("inconclusive", "not_assessed"), ("stale_or_invalid", "not_assessed")])
def test_computational_follows_the_package_status(status, level):
    assert badges.computational(verdict(status, verified=3, unverifiable_blocked=1)).level == level


def test_computational_shows_coverage_and_judge():
    b = badges.computational(verdict("partial_reproduction", machine=2, verified=2, failed_verification=1, unverifiable_blocked=1))
    assert b.machine and "Judged by AI" in b.line and "2 of 3 checked results reproduced" in b.line and "1 not checked" in b.line


@pytest.mark.parametrize("summary, level, line", [
    ({"match": 4, "figure": 2}, "earned", "4 of 4 selected results match the paper; 2 figures compared visually."),
    ({"match": 2, "partial": 1, "deviation": 1}, "partial", "2 of 4 selected results match the paper."),  # a partial result is no match
    ({"match": 1, "missing": 2}, "not_earned", "1 of 3 selected results match the paper."),
    ({"figure": 1}, "not_assessed", "No results to compare automatically. 1 figure compared visually."),
    ({}, "not_assessed", "No results to compare automatically.")])
def test_recreation_counts_exact_matches_without_figures(summary, level, line):
    b = badges.recreation(NS(summary=summary))
    assert (b.level, b.line, b.machine) == (level, line, True)


def desc(statuses, *, code_only=(), complete=True, omitted=0):
    return NS(shared_differences=[], reported_analyses=[NS(status=s, dimensions=[s]) for s in statuses], code_only=[NS(kind=k) for k in code_only],
              coverage=NS(complete=complete and not omitted, omitted=[NS()] * omitted))


def test_descriptive_needs_every_analysis_consistent_nothing_unreported_and_full_coverage():
    assert badges.descriptive(desc(["consistent"] * 3)).level == "earned"
    assert badges.descriptive(desc(["consistent"] * 3, code_only=["step"])).level == "earned"  # a processing step isn't an analysis
    b = badges.descriptive(desc(["consistent"] * 3, code_only=["variant"]))
    assert (b.level, b.line) == ("partial", "3 of 3 reported analyses described consistently with the code; the code holds 1 unreported "
                                            "analysis or variant.")
    assert badges.descriptive(desc(["consistent"] * 3, complete=False)).level == "partial"
    assert badges.descriptive(desc(["consistent", "differs", "unclear"])).level == "partial"
    assert badges.descriptive(desc(["differs", "not_found_in_code"])).level == "not_earned"
    assert (badges.descriptive(desc([])).level, badges.descriptive(None).line) == ("not_assessed", "Not run.")
    assert badges.descriptive(desc(["consistent"])).line == "1 of 1 reported analysis described consistently with the code."


def test_descriptive_does_not_hold_analyses_against_the_paper_when_scripts_were_left_out():
    b = badges.descriptive(desc(["not_found_in_code"] * 3, omitted=2))
    assert (b.level, b.line) == ("not_assessed", "None of the 3 reported analyses could be checked: 2 author scripts left out of the check "
                                                 "may hold them.")
    b = badges.descriptive(desc(["not_found_in_code"] * 3, omitted=2, code_only=["analysis"]))
    assert (b.level, b.line) == ("not_assessed", "None of the 3 reported analyses could be checked: 2 author scripts left out of the check "
                                                 "may hold them; the code holds 1 unreported analysis or variant.")
    b = badges.descriptive(desc(["consistent", "not_found_in_code"], omitted=1))
    assert (b.level, b.line) == ("partial", "1 of 2 reported analyses described consistently with the code; 1 not found, but 1 author script "
                                            "left out of the check may hold it.")
    assert badges.descriptive(desc(["differs", "not_found_in_code"], omitted=1)).level == "not_earned"
    assert badges.descriptive(desc(["not_found_in_code"] * 3, complete=False)).level == "not_earned"  # only the paper was excerpted


def test_every_level_has_artwork_without_ids():
    for kind in ("computational", "descriptive", "recreation"):
        for level in badges.LEVEL_LABEL:
            art = badges.svg(badges.not_assessed(kind, "x").model_copy(update={"level": level}))
            assert art.startswith("<svg") and ' id="' not in art  # inlined several times on one page


def test_a_damaged_other_track_file_fails_validation():
    from pydantic import ValidationError

    from reprocrowd.schemas.badges import Badge, OtherTrack

    with pytest.raises(ValidationError):  # a second verdict is never part of a badge
        Badge(kind="computational", level="earned", line="x", machine=True, certified="blocked")
    ok = {"package_id": "p", "track": "original_code", "folder": "original_code", "taken_at": "2026-12-19T00:00:00Z", "current": True,
          "has_report": True, "badges": [{"kind": "computational", "level": "earned", "line": "x", "machine": False}]}
    OtherTrack.model_validate(ok)
    for bad in ({"folder": ".."}, {"folder": "a/b"}, {"track": "recreation"}, {"badges": ok["badges"] * 2}):
        with pytest.raises(ValidationError):
            OtherTrack.model_validate({**ok, **bad})

    # the published schema says the same, except that it can't see a repeated kind
    import json
    from pathlib import Path

    from jsonschema import Draft202012Validator
    v = Draft202012Validator(json.loads((Path(__file__).parents[1] / "schemas" / "other-track.schema.json").read_text()))
    assert v.is_valid(ok)
    certified_elsewhere = [{"kind": "descriptive", "level": "earned", "line": "x", "machine": True, "certified": "blocked"}]
    for bad in ({"folder": ".."}, {"folder": "a/b"}, {"track": "recreation"}, {"badges": certified_elsewhere},
                {"badges": ok["badges"] * 3}):
        assert not v.is_valid({**ok, **bad}), bad


@pytest.mark.parametrize("track_a, expected", [
    (False, "Scope: every selected result was added by hand or imported · 2 of the selected could not be checked · "),
    (True, "Scope: every selected result was added by hand or imported · "),  # Track A's badge line gives that count
])
def test_the_summary_scope_line_of_a_selection_made_by_hand(track_a, expected):
    from reprocrowd import report
    coverage = NS(recorded=True, left_out=0, selection=NS(extraction_runs=[]), unchecked_count=2)
    html = report.template_env().from_string('{% import "_report_checks.html.j2" as chk with context %}{{ chk.scope_brief() }}').render(
        coverage=coverage, verdict=NS() if track_a else None)
    assert " ".join(html.split()) == f'<p class="scope-line">{expected}<a href="#what-was-not-checked">What was not checked</a></p>'
