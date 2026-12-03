"""original_code.json of a Track A package: checked and completed by the server whenever it is saved.

The server computes what others rely on: the fingerprints of the source bundle and the article, and for every extraction
mapping the hash of what a person's confirmation covers. A confirmation never outlives a change to what it confirmed."""
from __future__ import annotations

import unicodedata
from datetime import datetime, timezone

from .curation import Curation, canonical_sha256, find_cycle, freeze_targets, load_frozen, target_set_sha256
from .errors import conflict, invalid, not_found
from .package import Package, dump_json, sha256_file
from .schemas.common import now
from .schemas.exports import ResultsSchema
from .schemas.manifest import Manifest, OtherMeta, Resource
from .schemas.original_code import ExtractionMapping, OriginalCodeSpec, SourceBundle, safe_relative

FILE = "original_code.json"
RESOURCE = "original-code"


def require_track(pkg: Package) -> None:
    track = pkg.load().reprocrowd.track
    if track != "original_code":
        raise conflict("track_mismatch", f"this is a {track or 'package with an unspecified track'} package, not original_code", {"track": track})


# ---------- fingerprints ----------


def used_inputs(m: Manifest) -> list[Resource]:
    return sorted((r for r in m.by_kind("input") if r.reprocrowd.used), key=lambda r: r.path)


def file_digest(pkg: Package, rel: str) -> str | None:
    p = pkg.path(rel)
    return f"sha256:{sha256_file(p)}" if p.is_file() else None


def bundle_fingerprint(pkg: Package) -> str:
    """Path and content (as on disk, not as recorded) of every used input."""
    return canonical_sha256([[r.path, file_digest(pkg, r.path)] for r in used_inputs(pkg.load())])


def article_bundle_sha256(pkg: Package) -> str:
    """Path, role and content of every full text."""
    texts = sorted(pkg.load().by_kind("fulltext"), key=lambda r: r.path)
    return canonical_sha256([[r.path, r.reprocrowd.document_role, file_digest(pkg, r.path)] for r in texts])


def mapping_fingerprint(x: ExtractionMapping) -> str:
    """Everything a confirmation covers: the frozen targets, where the value is, its unit and the specification."""
    covered = {"target_id", "entrypoint", "artifact_relpath", "kind", "selector", "unit", "specification_status", "specification_note",
               "uses_shipped_intermediate", "target_freeze_sha256"}
    return canonical_sha256(x.model_dump(mode="json", include=covered))


# ---------- the staged workspace ----------


def _key(path: str) -> str:
    """Paths that are one file on macOS or Windows compare equal."""
    return unicodedata.normalize("NFC", path).casefold()


def staging_map(pkg: Package, spec: OriginalCodeSpec | None) -> dict[str, str]:
    """Package path of every used input that is staged → its path in the workspace. Unpacked archives and quarantined
    author outputs are left out. In order: staged_paths, the path in the repository it was fetched from, the path below
    author_root, the path below inputs/."""
    root = spec.author_root if spec else "inputs"
    overrides = spec.staged_paths if spec else {}
    quarantined = set(spec.quarantine_preexisting) if spec else set()
    m = pkg.load()
    containers = {r.reprocrowd.archive for r in m.by_kind("input") if r.reprocrowd.archive}
    out: dict[str, str] = {}
    for r in used_inputs(m):
        if r.name in containers or r.path in quarantined:
            continue
        dest = overrides.get(r.path)
        if dest is None and not r.reprocrowd.archive:  # members share their archive's origin, whose path is the archive's
            try:
                dest = safe_relative(getattr(r.reprocrowd.origin, "path", None) or "") if r.reprocrowd.origin.type == "fetched" else None
            except ValueError:
                dest = None
        out[r.path] = dest or r.path.removeprefix(f"{root}/" if r.path.startswith(f"{root}/") else "inputs/")
    _refuse_collisions(out)
    return out


def _refuse_collisions(staged: dict[str, str]) -> None:
    by_dest: dict[str, str] = {}
    for src, dest in staged.items():
        if (other := by_dest.setdefault(_key(dest), src)) != src:
            raise conflict("staging_collision", f"{other} and {src} would both be staged as {dest}; set staged_paths for one of them, or mark one unused",
                           {"inputs": [other, src], "path": dest})
    for src, dest in staged.items():
        parts = _key(dest).split("/")
        for i in range(1, len(parts)):
            if (other := by_dest.get("/".join(parts[:i]))) is not None:
                raise conflict("staging_collision", f"{other} would be staged as a file where {src} needs a folder", {"inputs": [other, src], "path": dest})


def resolve_entrypoint(staged: dict[str, str], path: str) -> str | None:
    """The package path of an entrypoint, given as a package path or as a path in the workspace."""
    found = {path} & set(staged) | {src for src, dest in staged.items() if dest == path}
    return found.pop() if len(found) == 1 else None


# ---------- loading and saving ----------


def load_spec(pkg: Package) -> OriginalCodeSpec | None:
    return OriginalCodeSpec.model_validate(pkg.read_json(FILE)) if pkg.path(FILE).exists() else None


def get_spec(pkg: Package) -> OriginalCodeSpec:
    spec = load_spec(pkg)
    if spec is None:
        raise not_found("file", FILE)
    return spec


def _write(pkg: Package, spec: OriginalCodeSpec) -> None:
    p = pkg.path(FILE)
    if p.exists() and p.read_bytes() == dump_json(spec):
        return
    with pkg.edit() as m:
        pkg.write_json(m, RESOURCE, FILE, spec, schema=RESOURCE, meta=OtherMeta(kind="curation", added_at=now()))


def _reference_errors(pkg: Package, spec: OriginalCodeSpec, staged: dict[str, str], targets: set[str]) -> list[str]:
    m = pkg.load()
    used = {r.path for r in used_inputs(m)}
    ids = {e.id for e in spec.entrypoints}
    errors = [f"staged_paths: {p!r} is not a used input" for p in spec.staged_paths if p not in used]
    errors += [f"quarantine_preexisting: {p!r} is not a used input" for p in spec.quarantine_preexisting if p not in used]
    for e in spec.entrypoints:
        if resolve_entrypoint(staged, e.path) is None:
            errors.append(f"{e.id}: {e.path!r} is not a used input")
        errors += [f"{e.id}: depends_on: no entrypoint {d!r}" for d in e.depends_on if d not in ids]
        errors += [f"{e.id}: produces_targets: no target {t!r}" for t in e.produces_targets if t not in targets]
    for x in spec.mappings:
        if x.entrypoint not in ids:
            errors.append(f"mapping {x.target_id}: no entrypoint {x.entrypoint!r}")
        if x.target_id not in targets:
            errors.append(f"mapping: no target {x.target_id!r}")
    for b in spec.blockers:
        if b.entrypoint is not None and b.entrypoint not in ids:
            errors.append(f"blocker {b.code}: no entrypoint {b.entrypoint!r}")
        errors += [f"blocker {b.code}: no target {t!r}" for t in b.target_ids if t not in targets]
    if not errors and (cycle := find_cycle(spec.entrypoints)):
        errors.append(f"depends_on: cycle {' → '.join(cycle)}")
    return errors


def _utc(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _complete(x: ExtractionMapping, old: ExtractionMapping | None, frozen_sha: str | None) -> ExtractionMapping:
    """Bind the mapping to the frozen targets and decide whether its confirmation stands. A copy of an old confirmation must
    never count for other content, and times can't tell a copy from a new one. So a confirmation counts if it is the stored one
    and the content is unchanged; if it names the fingerprint of this content; or if it names neither a time nor a fingerprint,
    which no stored confirmation does. New confirmations get the server's time."""
    new = x.model_copy(update={"target_freeze_sha256": frozen_sha})
    fingerprint = mapping_fingerprint(new)
    outdated = x.target_freeze_sha256 not in (None, frozen_sha) or x.mapping_fingerprint not in (None, fingerprint)
    stored = (old is not None and old.confirmed_by == x.confirmed_by and old.confirmed_at is not None and x.confirmed_at is not None
              and old.mapping_fingerprint == fingerprint and _utc(old.confirmed_at) == _utc(x.confirmed_at))
    given = bool((x.confirmed_by or "").strip()) and not outdated
    keep = given and (stored or x.mapping_fingerprint == fingerprint or x.confirmed_at is None)
    at = None if not keep else old.confirmed_at if stored and old else now()
    return new.model_copy(update={"mapping_fingerprint": fingerprint, "confirmed_by": x.confirmed_by if keep else None, "confirmed_at": at})


def save_spec(pkg: Package, spec: OriginalCodeSpec) -> OriginalCodeSpec:
    from . import jobs

    require_track(pkg)
    jobs.ensure_idle(pkg)
    with pkg.locked():
        staged = staging_map(pkg, spec)
        frozen = load_frozen(pkg)
        known = frozen.results if frozen else [t for t, _ in Curation(pkg, "targets").effective()]
        # before anything is written: a refused save doesn't freeze the targets either
        errors = _reference_errors(pkg, spec, staged, {t.id for t in known})
        if errors:
            raise invalid("invalid_reference", f"{FILE}: references don't resolve", {"errors": errors})
        if frozen is None and known:
            frozen = freeze_targets(pkg)
        frozen_sha = target_set_sha256(frozen.results) if frozen else None
        before = load_spec(pkg)
        old = {x.target_id: x for x in before.mappings} if before else {}
        bundle: SourceBundle = spec.source_bundle.model_copy(update={"bundle_fingerprint": bundle_fingerprint(pkg),
                                                                     "article_bundle_sha256": article_bundle_sha256(pkg)})
        spec = spec.model_copy(update={
            "source_bundle": bundle,
            "mappings": [_complete(x, old.get(x.target_id), frozen_sha) for x in spec.mappings],
            "blockers": [b.model_copy(update={"origin": "declared"}) for b in spec.blockers],  # only the backend's own checks count as its own
        })
        _write(pkg, spec)
    return spec


def on_freeze(pkg: Package, frozen: ResultsSchema) -> None:
    """Targets were frozen: confirmations given for a different set are cleared."""
    spec = load_spec(pkg)
    if spec is None:
        return
    sha = target_set_sha256(frozen.results)
    if all(x.target_freeze_sha256 == sha for x in spec.mappings):
        return
    _write(pkg, spec.model_copy(update={"mappings": [
        x if x.target_freeze_sha256 == sha else _complete(x.model_copy(update={"confirmed_by": None, "confirmed_at": None}), None, sha)
        for x in spec.mappings]}))
