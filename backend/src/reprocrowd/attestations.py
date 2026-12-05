"""attestations.json: how a person judged the figures of a run against the originals.

Review evidence, not launch evidence: an attestation is bound to one run and the exact two files that were compared, and adding
one never makes the run stale, only the report.
"""
from __future__ import annotations

from . import evidence, jobs, original_code
from .curation import load_frozen
from .errors import conflict, invalid, not_found
from .package import Package
from .run import RESULTS
from .schemas.common import now
from .schemas.exports import ReproducedOutput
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
    run = evidence.latest_run(pkg)
    result = run.result if run and isinstance(run.result, RunResult) else None
    entries = pkg.read_json(result.extraction_file)["entries"] if result and result.extraction_file and pkg.path(result.extraction_file).is_file() else []
    x = next((x for x in entries if x["target_id"] == target_id and x["ok"] and x["figure_sha256"]), None)
    if x is None or not pkg.path(RESULTS).is_file():
        raise conflict("figure_not_reproduced", f"the latest run has no figure for {target_id}")
    out = next((o for o in ReproducedOutput.model_validate(pkg.read_json(RESULTS)).results if o.id == target_id), None)
    if out is None or out.file is None or evidence.digest(pkg, out.file) != x["figure_sha256"]:
        raise conflict("figure_not_reproduced", f"the figure file of {target_id} is not the one the latest run wrote; run the code again")
    return run.id, x["figure_sha256"]


def attest(pkg: Package, target_id: str, *, verdict: str, attested_by: str, note: str = "", expected_reproduced_figure_sha256: str | None = None,
           expected_original_figure_sha256: str | None = None) -> FigureAttestation:
    """Record a person's judgement. The optional hashes say which files the person saw."""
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
        original = evidence.digest(pkg, original_path(target_id))
        for seen, current in ((expected_reproduced_figure_sha256, reproduced), (expected_original_figure_sha256, original)):
            if seen is not None and seen != current:
                raise conflict("attestation_stale", "the figure changed since it was looked at", {"expected": seen, "current": current})
        a = FigureAttestation(target_id=target_id, attempt_job_id=job, original_figure_sha256=original, reproduced_figure_sha256=reproduced,
                              verdict=verdict, attested_by=attested_by.strip(), attested_at=now(), note=note)
        f = load(pkg)
        f.figures = sorted([x for x in f.figures if x.target_id != target_id] + [a], key=lambda x: x.target_id)
        with pkg.edit() as m:
            pkg.write_json(m, RESOURCE, FILE, f, schema=RESOURCE, meta=OtherMeta(kind="curation", added_at=now()))
        from . import report  # the opt-in assessment in report.html was based on the earlier attestations

        report.reconcile_interpretation(pkg)
        return a
