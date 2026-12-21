"""attestations.json: a person's review of a Computational verdict or comparison of individual figures.

Reviews bind to the assessment or the individual figure files a person saw. A new review makes the report stale.
The original run remains current.
"""
from __future__ import annotations

from . import evidence, jobs, original_code, pilot_copy, versions
from .curation import load_frozen
from .errors import ApiError, conflict, invalid, not_found
from .package import Package
from .run import RESULTS
from .schemas.common import now
from .schemas.jobs import RunResult
from .schemas.manifest import OtherMeta
from .schemas.original_code import AttestationsFile, FigureAttestation, PackageVerdict, VerdictReview

FILE = "attestations.json"
RESOURCE = "attestations"


def original_path(target_id: str) -> str:
    return f"targets/figures/{target_id}.png"


def load(pkg: Package) -> AttestationsFile:
    return versions.read(RESOURCE, pkg.read_json(FILE)) if pkg.path(FILE).exists() else AttestationsFile()


def get(pkg: Package) -> AttestationsFile:
    original_code.require_track(pkg)
    return load(pkg)


def _reproduced(pkg: Package, target_id: str) -> tuple[str, str]:
    """(job, hash) of the latest run's figure, if the published file is still the one the run extracted."""
    from . import verdict

    try:
        run = evidence.latest_run(pkg)
        result = run.result if run and isinstance(run.result, RunResult) else None
        if run and result and result.results_sha256 and evidence.digest(pkg, RESULTS) == result.results_sha256:
            _, entries, outputs = verdict.checked_attempt(pkg, run)
            if any(o.id == target_id and o.file for o in outputs):
                row = next(x for x in entries if x["target_id"] == target_id)
                return run.id, row["figure_sha256"]
    except (ApiError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        pass  # A missing or malformed record cannot support a review.
    raise conflict("figure_not_reproduced", f"the latest run has no verifiable figure for {target_id}; run the code again")


def attest(pkg: Package, target_id: str, *, verdict: str, attested_by: str, note: str = "", expected_attempt_job_id: str,
           expected_reproduced_figure_sha256: str, expected_original_figure_sha256: str | None) -> FigureAttestation:
    """Record a person's judgement of the run and the two files they reviewed.

    The expectations say what the person saw: the run, the reproduced figure and the original (None: there was no crop, so they
    compared with the paper). Anything else at the time of saving, even identical bytes from a newer run, is refused."""
    original_code.require_track(pkg)
    jobs.ensure_idle(pkg)
    if not attested_by.strip():
        raise invalid("schema_invalid", "attested_by must name the person who compared the figures")
    with pkg.locked():
        frozen = load_frozen(pkg)
        target = next((t for t in frozen.results if t.id == target_id), None) if frozen else None
        if target is None:
            raise not_found("target", target_id)
        if target.type != "figure":
            raise invalid("not_a_figure_target", f"{target_id} is a {target.type} target")
        job, reproduced = _reproduced(pkg, target_id)
        original = evidence.digest(pkg, original_path(target_id))  # None: no crop
        for what, seen, current in (("run", expected_attempt_job_id, job), ("reproduced figure", expected_reproduced_figure_sha256, reproduced),
                                    ("original figure", expected_original_figure_sha256, original)):
            if seen != current:
                raise conflict("attestation_stale", f"the {what} changed since the figures were reviewed; review them again",
                               {"field": what, "expected": seen, "current": current})
        a = FigureAttestation(target_id=target_id, attempt_job_id=job, original_figure_sha256=original, reproduced_figure_sha256=reproduced,
                              verdict=verdict, attested_by=attested_by.strip(), attested_at=now(), note=note)
        f = load(pkg)
        f.figures = sorted([x for x in f.figures if x.target_id != target_id] + [a], key=lambda x: x.target_id)
        f.review = None
        _save(pkg, f)
        return a


def _save(pkg: Package, record: AttestationsFile) -> None:
    from . import report

    with pkg.edit() as m:
        pkg.write_json(m, RESOURCE, FILE, record, schema=RESOURCE, meta=OtherMeta(kind="curation", added_at=now()))
    report.reconcile(pkg)


def current_review(record: AttestationsFile, v: PackageVerdict) -> VerdictReview | None:
    if (record.review and v.run_complete and v.package_status not in {"blocked", "inconclusive", "stale_or_invalid"}
            and record.review.verdict_sha256 == pilot_copy.review_sha256(v.model_dump(mode="json", exclude_none=True))):
        return record.review
    return None


def endorse(pkg: Package, *, expected: PackageVerdict, reviewed_by: str) -> VerdictReview:
    """Bind the review to the displayed assessment. Never turn a package review into per-result confirmations."""
    from . import verdict

    original_code.require_track(pkg)
    if not reviewed_by.strip() or len(reviewed_by) > 200:
        raise invalid("schema_invalid", "Name the reviewer in 1 to 200 characters.")
    jobs.ensure_idle(pkg)
    with pkg.locked():
        live = verdict.evaluate(pkg)
        if (live.judged_by != "Judged by AI" or not live.run_complete or live.package_status in {"blocked", "inconclusive", "stale_or_invalid"}
                or not verdict.same_basis(expected.basis, live.basis)
                or expected.model_dump(exclude={"basis"}) != live.model_dump(exclude={"basis"})):
            raise conflict("review_stale", "Review the current Computational verdict before endorsing it.")
        record = load(pkg)
        review = VerdictReview(reviewed_by=reviewed_by.strip(), reviewed_at=now(),
                               verdict_sha256=pilot_copy.review_sha256(live.model_dump(mode="json", exclude_none=True)))
        record.review = review
        _save(pkg, record)
        return review
