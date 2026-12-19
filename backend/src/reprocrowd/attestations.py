"""attestations.json: how a person judged the figures of a run against the originals.

Review evidence, not launch evidence: an attestation is bound to one run and the exact two files that were compared, and adding
one never makes the run stale, only the report.
"""
from __future__ import annotations

from . import evidence, jobs, original_code
from .curation import load_frozen
from .errors import ApiError, conflict, invalid, not_found
from .package import Package
from .run import RESULTS
from .schemas.common import now
from .schemas.jobs import RunResult
from .schemas.manifest import OtherMeta
from .schemas.original_code import AttestationsFile, FigureAttestation

FILE = "attestations.json"
RESOURCE = "attestations"


def original_path(target_id: str) -> str:
    return f"targets/figures/{target_id}.png"


def load(pkg: Package) -> AttestationsFile:
    return AttestationsFile.model_validate(pkg.read_json(FILE)) if pkg.path(FILE).exists() else AttestationsFile()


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
            attempt, outputs = verdict.checked_attempt(pkg, run)
            if any(o.id == target_id and o.file for o in outputs):
                row = next(x for x in attempt["runs"][-1]["extractions"] if x["target_id"] == target_id)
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
        with pkg.edit() as m:
            pkg.write_json(m, RESOURCE, FILE, f, schema=RESOURCE, meta=OtherMeta(kind="curation", added_at=now()))
        from . import report  # the opt-in assessment in report.html was based on the earlier attestations

        report.reconcile(pkg)
        return a
