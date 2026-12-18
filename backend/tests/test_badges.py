"""The provisional award rules of the three badges (badges.py) and their artwork."""
from types import SimpleNamespace as NS

import pytest

from reprocrowd import badges


def verdict(status, total=4, machine=0, **counts):
    return NS(package_status=status, total_targets=total, machine_confirmed=machine,
              counts={"verified": 0, "verified_within_rounding": 0, "failed_verification": 0, "different_specification": 0,
                      "unverifiable_blocked": 0, **counts})


@pytest.mark.parametrize("status, level", [
    ("reproduced_original", "earned"), ("reproduced_with_technical_adaptations", "earned"), ("reproduced_with_code_corrections", "earned"),
    ("partial_reproduction", "partial"), ("failed_reproduction", "not_earned"),
    ("blocked", "not_assessed"), ("inconclusive", "not_assessed"), ("stale_or_invalid", "not_assessed")])
def test_computational_follows_the_package_status(status, level):
    assert badges.computational(verdict(status, verified=3, unverifiable_blocked=1), None).level == level


def test_computational_reads_the_verdict_the_report_leads_with():
    certified = verdict("blocked", unverifiable_blocked=4)
    machine = verdict("partial_reproduction", machine=2, verified=2, unverifiable_blocked=2)
    b = badges.computational(certified, machine)
    assert (b.level, b.machine, b.line) == ("partial", True, "2 of 4 results reproduced, 2 could not be checked.")
    # a machine verdict no model's work decides is the certified one: not labelled machine-generated
    b = badges.computational(certified, verdict("blocked", unverifiable_blocked=4))
    assert (b.level, b.machine, b.line) == ("not_assessed", False, "Blockers prevented checking any of the paper's results.")
    b = badges.computational(verdict("failed_reproduction", verified=1, failed_verification=1, different_specification=1, unverifiable_blocked=1), None)
    assert b.line == "1 of 4 results reproduced, 1 did not, 1 computed differently from the paper, 1 could not be checked."


@pytest.mark.parametrize("summary, level, line", [
    ({"match": 4, "figure": 2}, "earned", "4 of 4 results match the paper; 2 figures compared visually."),
    ({"match": 2, "within": 1, "deviation": 1}, "partial", "2 of 4 results match the paper."),  # within a tolerance is no match
    ({"match": 1, "missing": 2}, "not_earned", "1 of 3 results match the paper."),
    ({"figure": 1}, "not_assessed", "No results to compare automatically. 1 figure compared visually."),
    ({}, "not_assessed", "No results to compare automatically.")])
def test_recreation_counts_exact_matches_without_figures(summary, level, line):
    b = badges.recreation(NS(summary=summary))
    assert (b.level, b.line, b.machine) == (level, line, True)


def desc(statuses, *, code_only=(), complete=True):
    return NS(reported_analyses=[NS(status=s) for s in statuses], code_only=[NS(kind=k) for k in code_only],
              coverage=NS(complete=complete))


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


def test_every_level_has_artwork_without_ids():
    for kind in ("computational", "descriptive", "recreation"):
        for level in badges.LEVEL_LABEL:
            art = badges.svg(badges.not_assessed(kind, "x").model_copy(update={"level": level}))
            assert art.startswith("<svg") and ' id="' not in art  # inlined several times on one page
