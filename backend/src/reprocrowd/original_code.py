"""original_code.json of a Track A package: checked and completed by the server whenever it is saved.

The server computes what others rely on: the fingerprints of the source bundle and the article, and for every extraction
mapping the hash of what a person's confirmation covers. A confirmation never outlives a change to what it confirmed."""
from __future__ import annotations

import json
import unicodedata
from datetime import datetime, timezone
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from . import extractor, versions
from .cycles import find_cycle
from .curation import Curation, canonical_sha256, freeze_targets, load_frozen, target_set_sha256
from .errors import conflict, invalid, not_found
from .extractions import Passages
from .package import Package, dump_json, sha256_file
from .schemas.common import now
from .schemas.curation import Target, answer_key
from .schemas.exports import ResultsSchema
from .schemas.jobs import DeterminismCheck, DeterminismDiff, EntrypointRunRecord
from .schemas.manifest import Manifest, OtherMeta, Resource
from .schemas.original_code import (Blocker, CategoricalPredicateSelector, Direction, EntrypointSpec, ExtractionMapping, OriginalCodeSpec, SourceBundle,
                                    TableCellsSelector, safe_relative)

FILE = "original_code.json"
RESOURCE = "original-code"


def comparison_entries(extractions: list[list[dict]], latest: list[EntrypointRunRecord]) -> list[dict]:
    """Use run 1 only when the script failed in run 2. Never choose by value or retry a failed lookup."""
    failed = {e.id for e in latest if e.status in {"failed", "blocked", "skipped", "timeout"}}
    if len(extractions) != 2 or not failed:
        return extractions[-1] if extractions else []
    earlier = {x["target_id"]: x for x in extractions[0] if x["ok"] and x["entrypoint"] in failed}
    return [earlier[x["target_id"]] | {"source_run": 1} if x["target_id"] in earlier else x for x in extractions[1]]


def claim_determinism(extractions: list[list[dict]], runs: int, artifacts: Path | None = None) -> DeterminismCheck | None:
    if runs < 2:
        return None
    claims = [{e["target_id"]: e for e in entries if e["ok"]} for entries in extractions]
    if len(claims) < 2 or not (claims[0] or claims[1]):
        return DeterminismCheck(runs=runs, status="failed", summary="No extracted claims could be compared across two runs.")
    a, b = claims[:2]
    differences = []
    ignored_dates = False
    for target in sorted(a.keys() | b.keys()):
        if target not in a or target not in b:
            differences.append(DeterminismDiff(target=target, kind="missing_in_run", detail="Extraction succeeded in only one run."))
            continue
        for key in ("value", "table", "raw_token", "interval", "unit", "figure_sha256", "operand_values", "copied_from_workspace"):
            # JSON distinguishes 1 from 1.0 and preserves signed zero.
            if json.dumps(a[target].get(key)) != json.dumps(b[target].get(key)):
                if key == "figure_sha256" and artifacts:
                    first = extractor.pdf_repeat_digest(artifacts, 1, a[target])
                    if first and first == extractor.pdf_repeat_digest(artifacts, 2, b[target]):
                        ignored_dates = True
                        continue
                kind = {"table": "table_changed", "figure_sha256": "file_changed"}.get(key, "value_changed")
                differences.append(DeterminismDiff(target=target, kind=kind, detail=f"Extracted {key} changed."))
    status = ("different" if any(d.kind != "missing_in_run" for d in differences)
              else "failed" if differences else "identical")
    match = f"{len(a)} extracted claims match exactly."
    if ignored_dates:
        count = "1 extracted claim matches" if len(a) == 1 else f"{len(a)} extracted claims match"
        match = f"{count} apart from PDF creation or modification dates."
    return DeterminismCheck(runs=runs, status=status, differences=differences,
                            summary={"identical": match, "different": "Extracted claims differ.",
                                     "failed": "Some claims were extracted in only one run."}[status])


def require_track(pkg: Package) -> None:
    track = pkg.load().reprocrowd.track
    if track != "original_code":
        raise conflict("track_mismatch", f"this package has {f'track {track}' if track else 'no track (an older package)'}, not original_code", {"track": track})


# ---------- fingerprints ----------


def used_inputs(m: Manifest) -> list[Resource]:
    return sorted((r for r in m.by_kind("input") if r.reprocrowd.used), key=lambda r: r.path)


def file_digest(pkg: Package, rel: str) -> str | None:
    p = pkg.path(rel)
    return f"sha256:{sha256_file(p)}" if not p.is_symlink() and not p.is_junction() and p.is_file() else None


def bundle_fingerprint(pkg: Package) -> str:
    """Path and content (as on disk, not as recorded) of every used input."""
    return canonical_sha256([[r.path, file_digest(pkg, r.path)] for r in used_inputs(pkg.load())])


def mapping_fingerprint(x: ExtractionMapping) -> str:
    """Everything a confirmation covers: the frozen targets, where the value is, its unit and the specification."""
    covered = {"target_id", "entrypoint", "artifact_relpath", "kind", "selector", "unit", "specification_status", "specification_note",
               "uses_shipped_intermediate", "target_freeze_sha256"}
    if x.reversed_contrast:
        covered.add("reversed_contrast")
    if x.undirected_difference:
        covered.add("undirected_difference")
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
    _refuse_collisions(out | {p: p for p in ported_paths(spec)})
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


def execution_order(spec: OriginalCodeSpec) -> list[EntrypointSpec]:
    """Enabled steps in dependency order, shared by the runner and report."""
    by_id = {e.id: e for e in spec.entrypoints}
    order = TopologicalSorter({e.id: e.depends_on for e in spec.entrypoints})
    try:
        order.prepare()
    except CycleError as e:
        raise conflict("original_code_blocked", "The entrypoint dependencies contain a cycle.") from e
    result = []
    # Take the least ready id at each step, including steps unlocked by the last one.
    ready = set(order.get_ready())
    while ready:
        eid = min(ready)
        ready.remove(eid)
        order.done(eid)
        ready.update(order.get_ready())
        if eid in by_id and by_id[eid].enabled:
            result.append(by_id[eid])
    return result


def resolve_entrypoint(staged: dict[str, str], path: str) -> str | None:
    """The package path of an entrypoint, given as a package path or as a path in the workspace."""
    found = {path} & set(staged) | {src for src, dest in staged.items() if dest == path}
    return found.pop() if len(found) == 1 else None


def ported_paths(spec: OriginalCodeSpec | None, *, enabled_only: bool = False) -> list[str]:
    """The translated scripts under ports/ the configuration names; each is staged at its own path."""
    return sorted({e.path for e in spec.entrypoints if e.ported_from and (e.enabled or not enabled_only)}) if spec else []


def resolve_script(staged: dict[str, str], e: EntrypointSpec) -> str | None:
    """The package path of the script an entrypoint runs: the translation itself, or the authors' staged input."""
    return e.path if e.ported_from else resolve_entrypoint(staged, e.path)


# ---------- ported scripts ----------


def port_file(pkg: Package, rel: str) -> bool:
    """A regular file of the package, reached without links (a link could be pointed elsewhere after the approval)."""
    p = pkg.path(rel)
    return p.is_file() and not any(q.is_symlink() for q in (p, *p.parents) if q.is_relative_to(pkg.root))


def port_digests(pkg: Package, e: EntrypointSpec) -> tuple[str | None, str | None]:
    """(hash of the translation, hash of the original), as on disk."""
    source = file_digest(pkg, e.ported_from) if e.ported_from else None
    return (file_digest(pkg, e.path) if port_file(pkg, e.path) else None), source


def port_problem(pkg: Package, e: EntrypointSpec) -> tuple[str, str] | None:
    """(code, why) if a ported entrypoint may not run: not approved, or not what was approved."""
    if not (e.port_approved_by and e.port_approved_at and e.port_sha256 and e.port_source_sha256):
        return "port_unapproved", f"{e.id}: no one has approved the translation {e.path}; review and approve it first (…/original-code/ports/{e.id}:approve)"
    port, source = port_digests(pkg, e)
    changed = [p for p, live, approved in ((e.path, port, e.port_sha256), (e.ported_from, source, e.port_source_sha256)) if live != approved]
    if changed:
        return "port_stale", f"{e.id}: changed since the translation was approved: {', '.join(changed)}"
    return None


def require_ports(pkg: Package, spec: OriginalCodeSpec) -> None:
    for e in spec.entrypoints:
        if e.enabled and e.ported_from and (problem := port_problem(pkg, e)):
            raise conflict(*problem, {"entrypoint": e.id})


_PORT_APPROVAL = ("port_approved_by", "port_approved_at", "port_sha256", "port_source_sha256")


def _complete_port(pkg: Package, e: EntrypointSpec, old: EntrypointSpec | None) -> EntrypointSpec:
    """The approval fields are the server's: what the caller sends is ignored. The stored approval stands only for the approved
    translation of the approved original, for the approved reason."""
    keep = (e.ported_from is not None and old is not None and (old.path, old.ported_from, old.port_rationale) == (e.path, e.ported_from, e.port_rationale)
            and port_problem(pkg, old) is None)
    return e.model_copy(update={f: getattr(old, f) if keep else None for f in _PORT_APPROVAL})


def approve_port(pkg: Package, entrypoint_id: str, *, expected_port_sha256: str, expected_source_sha256: str, attested_by: str,
                 within_job: bool = False) -> EntrypointSpec:
    """Bind the decision to exactly these two files."""
    from . import files, jobs, repairs

    require_track(pkg)
    if not within_job:
        jobs.ensure_idle(pkg)
    if not attested_by.strip():
        raise invalid("schema_invalid", "attested_by must name who approves the translation")
    with pkg.locked():
        spec = get_spec(pkg)
        e = next((e for e in spec.entrypoints if e.id == entrypoint_id), None)
        if e is None:
            raise not_found("entrypoint", entrypoint_id)
        if not e.ported_from:
            raise invalid("invalid_reference", f"{entrypoint_id} is not a ported script")
        live, expected = port_digests(pkg, e), (expected_port_sha256, expected_source_sha256)
        drift = [p for p, a, b in zip((e.path, e.ported_from), live, expected) if a is None or a != b]
        if drift:
            raise conflict("port_stale", f"{entrypoint_id}: not the file that was reviewed: {', '.join(drift)}", {"changed": drift})
        if e.ported_from not in {r.path for r in used_inputs(pkg.load())}:
            raise conflict("port_stale", f"{entrypoint_id}: {e.ported_from} is no longer a used input", {"changed": [e.ported_from]})
        e = e.model_copy(update=dict(zip(_PORT_APPROVAL, (attested_by.strip(), now(), *live))))
        _write(pkg, spec.model_copy(update={"entrypoints": [e if x.id == e.id else x for x in spec.entrypoints]}))
        repairs.write_reproduction_notes(pkg)
        files.sync(pkg)  # registers the translation (kind "code"), so that it is archived
        return e


# ---------- loading and saving ----------


def load_spec(pkg: Package) -> OriginalCodeSpec | None:
    return versions.read(RESOURCE, pkg.read_json(FILE)) if pkg.path(FILE).exists() else None


def directions(spec: OriginalCodeSpec | None) -> dict[str, Direction]:
    return {m.target_id: m.direction for m in spec.mappings if m.direction} if spec else {}


def table_layouts(spec: OriginalCodeSpec | None) -> dict[str, TableCellsSelector]:
    return {m.target_id: TableCellsSelector.model_validate(m.selector) for m in spec.mappings if m.kind == "table_cells"} if spec else {}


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


def known_targets(pkg: Package, frozen: ResultsSchema | None) -> set[str]:
    """Targets a configuration may name: the frozen ones (disabled included), or before freezing the curated ones."""
    return ({t.id for t in frozen.results} | set(frozen.disabled_targets) if frozen else
            {t.id for t, _ in Curation(pkg, "targets").effective()})


def mapping_targets(pkg: Package, frozen: ResultsSchema | None) -> dict[str, Target]:
    """Frozen targets when available. Disabled targets keep their mappings, so read theirs from the curation."""
    curated = [t for t, _ in Curation(pkg, "targets").effective(include_disabled=True)]
    targets = [*frozen.results, *(t for t in curated if t.id in set(frozen.disabled_targets))] if frozen else curated
    return {t.id: t for t in targets}


def target_options(pkg: Package, frozen: ResultsSchema | None) -> dict[str, list[str]]:
    return {t.id: t.options for t in mapping_targets(pkg, frozen).values() if t.options}


def declaration_errors(x: ExtractionMapping, target: Target | None, passages: Passages | None = None) -> list[str]:
    """Revalidate declarations when saving a configuration or verifying a recorded extraction."""
    if target and (x.direction or x.kind == "table_cells") and (problem := extractor.mapping_problem(target, x, passages)):
        return [f"mapping {x.target_id}: {problem}"]
    return []


def option_errors(x: ExtractionMapping, options: list[str] | None) -> list[str]:
    """A categorical predicate that can give an answer its output doesn't establish: a label that isn't among its target's
    answers, or a ``when_false`` that stands for several of them (a two-label predicate for a target with three or more)."""
    if not options or x.kind != "categorical_predicate":
        return []
    selector = CategoricalPredicateSelector.model_validate(x.selector)
    keys = {answer_key(o) for o in options}
    listed = " | ".join(sorted(options, key=answer_key))
    bad = [label for label in selector.labels if answer_key(label) not in keys]
    errors = [f"mapping {x.target_id}: {', '.join(repr(b) for b in bad)} isn't one of the target's answers ({listed})"] if bad else []
    if selector.outcomes is None and len(options) != 2:
        errors.append(f"mapping {x.target_id}: when_true and when_false can only decide between two answers, and the target has "
                      f"{len(options)} ({listed}): when_false would give {selector.when_false!r} whenever the conditions fail, which "
                      "doesn't establish it. Give each answer the output can establish its own conditions under outcomes")
    return errors


def _mapping_errors(spec: OriginalCodeSpec, targets: dict[str, Target], before: OriginalCodeSpec | None, passages: Passages) -> list[str]:
    """Check new, changed or confirmed mappings. An unrelated edit can leave a stale mapping for later review."""
    stored = {x.target_id: x for x in before.mappings} if before else {}
    errors: list[str] = []
    for x in spec.mappings:
        old = stored.get(x.target_id)
        if (old and (old.kind, old.selector, old.direction) == (x.kind, x.selector, x.direction)
                and (not x.confirmed_by or _same_confirmation(x, old))):
            continue
        target = targets.get(x.target_id)
        errors += option_errors(x, target.options if target else None)
        errors += declaration_errors(x, target, passages)
    return errors


def package_label_errors(pkg: Package) -> list[tuple[str, bool]]:
    """Package validation: every stored predicate's labels against its target's answers, each with whether the target is
    disabled (not in the verdict's total, so only a warning)."""
    spec = load_spec(pkg)
    if spec is None:
        return []
    frozen = load_frozen(pkg)
    options, disabled = target_options(pkg, frozen), set(frozen.disabled_targets) if frozen else set()
    return [(msg, x.target_id in disabled) for x in spec.mappings for msg in option_errors(x, options.get(x.target_id))]


def unsupported_predicates(spec: OriginalCodeSpec | None, targets: list[Target]) -> set[str]:
    """Of these (frozen) targets, those whose stored predicate fails ``option_errors``: a result it gave is no evidence of the
    answer it names."""
    options = {t.id: t.options for t in targets if t.options}
    return {x.target_id for x in spec.mappings if x.target_id in options and option_errors(x, options[x.target_id])} if spec else set()


def mapping_reference_errors(x: ExtractionMapping, entrypoints: set[str], targets: set[str]) -> list[str]:
    return ([f"mapping {x.target_id}: no entrypoint {x.entrypoint!r}"] if x.entrypoint not in entrypoints else []) + (
        [f"mapping: no target {x.target_id!r}"] if x.target_id not in targets else [])


def blocker_reference_errors(b: Blocker, entrypoints: set[str], targets: set[str]) -> list[str]:
    return ([f"blocker {b.code}: no entrypoint {b.entrypoint!r}"] if b.entrypoint is not None and b.entrypoint not in entrypoints else []) + [
        f"blocker {b.code}: no target {t!r}" for t in b.target_ids if t not in targets]


def _reference_errors(pkg: Package, spec: OriginalCodeSpec, staged: dict[str, str], targets: set[str]) -> list[str]:
    m = pkg.load()
    used = {r.path for r in used_inputs(m)}
    ids = {e.id for e in spec.entrypoints}
    errors = [f"staged_paths: {p!r} is not a used input" for p in spec.staged_paths if p not in used]
    errors += [f"quarantine_preexisting: {p!r} is not a used input" for p in spec.quarantine_preexisting if p not in used]
    for e in spec.entrypoints:
        if e.ported_from:
            if e.ported_from not in used:
                errors.append(f"{e.id}: ported_from: {e.ported_from!r} is not a used input")
            if not port_file(pkg, e.path):
                errors.append(f"{e.id}: {e.path!r} doesn't exist; write the translation first")
        elif resolve_entrypoint(staged, e.path) is None:
            errors.append(f"{e.id}: {e.path!r} is not a used input")
        errors += [f"{e.id}: depends_on: no entrypoint {d!r}" for d in e.depends_on if d not in ids]
        errors += [f"{e.id}: produces_targets: no target {t!r}" for t in e.produces_targets if t not in targets]
    for x in spec.mappings:
        errors += mapping_reference_errors(x, ids, targets)
    for b in [*spec.blockers, *spec.suggested_blockers]:
        errors += blocker_reference_errors(b, ids, targets)
    if not errors and (cycle := find_cycle({e.id: e.depends_on for e in spec.entrypoints})):
        errors.append(f"depends_on: cycle {' → '.join(cycle)}")
    return errors


def _utc(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _same_confirmation(x: ExtractionMapping, old: ExtractionMapping) -> bool:
    """Whether ``x`` carries the stored confirmation of unchanged content (as ``_complete`` keeps it), so no new one is given."""
    return (old.confirmed_by == x.confirmed_by and old.confirmed_at is not None and x.confirmed_at is not None
            and _utc(old.confirmed_at) == _utc(x.confirmed_at) and x.mapping_fingerprint in (None, old.mapping_fingerprint)
            and x.target_freeze_sha256 in (None, old.target_freeze_sha256)
            and old.mapping_fingerprint == mapping_fingerprint(x.model_copy(update={"target_freeze_sha256": old.target_freeze_sha256})))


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


def _without_deleted_targets(spec: OriginalCodeSpec, frozen: ResultsSchema) -> OriginalCodeSpec:
    """Retain disabled targets for re-enabling. Never widen a targeted blocker to the whole package."""
    known = {t.id for t in frozen.results} | set(frozen.disabled_targets)

    def kept(blockers: list[Blocker]) -> list[Blocker]:
        out = []
        for b in blockers:
            remaining = [t for t in b.target_ids if t in known]
            if remaining or not b.target_ids:
                out.append(b.model_copy(update={"target_ids": remaining}))
        return out

    return spec.model_copy(update={
        "blockers": kept(spec.blockers),
        "suggested_blockers": kept(spec.suggested_blockers),
        "entrypoints": [e.model_copy(update={"produces_targets": [t for t in e.produces_targets if t in known]}) for e in spec.entrypoints],
        "mappings": [x for x in spec.mappings if x.target_id in known],
    })


def save_mapping(pkg: Package, target: str, mapping: ExtractionMapping | str | None, spec_sha: str, targets_sha: str) -> OriginalCodeSpec:
    """Update just the reviewed mapping. Check both snapshots under the same lock as the write."""
    require_track(pkg)
    with pkg.locked():
        frozen = load_frozen(pkg)
        if file_digest(pkg, FILE) != spec_sha or not frozen or target_set_sha256(frozen.results) != targets_sha:
            raise conflict("mapping_stale", "The configuration or frozen targets changed. Reload the mappings and review again.")
        spec = _without_deleted_targets(get_spec(pkg), frozen)  # also handle packages frozen before cleanup was added
        if isinstance(mapping, str):
            current = next((x for x in spec.mappings if x.target_id == target), None)
            if not current or not mapping.strip():
                raise invalid("invalid_reference", "Select an existing mapping and name the reviewer.")
            mapping = current.model_copy(update={"confirmed_by": mapping.strip(), "confirmed_at": None,
                                                 "mapping_fingerprint": None, "target_freeze_sha256": None})
        result = next((t for t in frozen.results if t.id == target), None)
        if result is None or (mapping and mapping.target_id != target):
            raise invalid("invalid_reference", "The mapping must refer to this frozen target.")
        if mapping and (problem := extractor.mapping_problem(result, mapping, Passages(pkg))):
            raise invalid("invalid_reference", problem)
        if mapping and not any(e.id == mapping.entrypoint and e.enabled for e in spec.entrypoints):
            raise invalid("invalid_reference", "Select an enabled entrypoint.")
        mappings = list(spec.mappings)
        index = next((i for i, x in enumerate(mappings) if x.target_id == target), len(mappings))
        mappings[index:index + 1] = [mapping] if mapping else []
        return save_spec(pkg, spec.model_copy(update={"mappings": mappings}))


def blocker_key(b: Blocker) -> tuple:
    """What a blocker says, without who said it."""
    return b.code, b.detail, b.entrypoint, tuple(b.target_ids)


def _declared(b: Blocker, stored: list[Blocker]) -> Blocker:
    """A person's blocker. It keeps a recorded acceptance only while it is the blocker that was accepted."""
    accepted = next((o for o in stored if blocker_key(o) == blocker_key(b) and o.accepted_by and
                     (o.accepted_by, o.accepted_at) == (b.accepted_by, b.accepted_at)), None)
    return b.model_copy(update={"origin": "declared", "accepted_by": accepted.accepted_by if accepted else None,
                                "accepted_at": accepted.accepted_at if accepted else None})


def _suggestions(blockers: list[Blocker]) -> list[Blocker]:
    """Unaccepted suggestions, once each."""
    out: dict[tuple, Blocker] = {}
    for b in blockers:
        out.setdefault(blocker_key(b), b.model_copy(update={"origin": "assistant", "accepted_by": None, "accepted_at": None}))
    return list(out.values())


def decide_suggested_blocker(pkg: Package, index: int, *, expected_spec_sha256: str, accepted_by: str | None) -> OriginalCodeSpec:
    """A person accepts the suggestion (it becomes a declared blocker, which stops the claims it covers) or, without
    ``accepted_by``, dismisses it. ``index`` counts suggested_blockers from 0; the hash makes sure it is the one reviewed."""
    from . import jobs

    require_track(pkg)
    jobs.ensure_idle(pkg)
    if accepted_by is not None and not accepted_by.strip():
        raise invalid("schema_invalid", "accepted_by must name who accepts the blocker")
    with pkg.locked():
        if file_digest(pkg, FILE) != expected_spec_sha256:
            raise conflict("mapping_stale", "The configuration changed. Reload it and review the suggestion again.")
        spec = get_spec(pkg)
        if not 0 <= index < len(spec.suggested_blockers):
            raise not_found("suggested_blocker", str(index))
        chosen = spec.suggested_blockers[index]
        if accepted_by is not None:
            from .verdict import DECLARABLE  # the codes a person may declare; others come only from the server's own checks
            if chosen.code not in DECLARABLE:
                raise invalid("blocker_not_declarable", f"A person can't declare {chosen.code}; dismiss the suggestion instead.")
        rest = spec.suggested_blockers[:index] + spec.suggested_blockers[index + 1:]
        blockers = list(spec.blockers)
        if accepted_by is not None and all(blocker_key(b) != blocker_key(chosen) for b in blockers):
            blockers.append(chosen.model_copy(update={"origin": "declared", "accepted_by": accepted_by.strip(), "accepted_at": now()}))
        spec = spec.model_copy(update={"blockers": blockers, "suggested_blockers": rest})
        _write(pkg, spec)
        return spec


def save_spec(pkg: Package, spec: OriginalCodeSpec, *, within_job: bool = False,
              available: list[EntrypointSpec] | None = None, failed: dict[str, str] | None = None) -> OriginalCodeSpec:
    """``within_job``: called by the package's own running job (the assistant), which may not freeze the targets."""
    from . import data_sources, jobs, repairs

    require_track(pkg)
    if not within_job:
        jobs.ensure_idle(pkg)
    with pkg.locked():
        before = load_spec(pkg)
        if before and failed is None and available is None and before.entrypoints == spec.entrypoints:
            # A mapping-only correction must keep the actual launch configuration.
            failed = {k: v.failed_run for k, v in before.preparation.items() if v.failed_run}
        spec = data_sources.reset(spec, before)
        staged = staging_map(pkg, spec)
        frozen = load_frozen(pkg)
        known = known_targets(pkg, frozen)
        # before anything is written: a refused save doesn't freeze the targets either
        by_id = mapping_targets(pkg, frozen)
        errors = _reference_errors(pkg, spec, staged, known) + _mapping_errors(spec, by_id, before, Passages(pkg))
        if errors:
            raise invalid("invalid_reference", f"{FILE}: references don't resolve", {"errors": errors})
        spec = data_sources.configure(pkg, spec, staged, available or (), failed or {})
        if frozen is None and known and not within_job:
            frozen = freeze_targets(pkg)
        frozen_sha = target_set_sha256(frozen.results) if frozen else None
        old = {x.target_id: x for x in before.mappings} if before else {}
        old_entrypoints = {e.id: e for e in before.entrypoints} if before else {}
        bundle: SourceBundle = spec.source_bundle.model_copy(update={"bundle_fingerprint": bundle_fingerprint(pkg)})
        spec = spec.model_copy(update={
            "source_bundle": bundle,
            "entrypoints": [_complete_port(pkg, e, old_entrypoints.get(e.id)) for e in spec.entrypoints],
            "mappings": [_complete(x, old.get(x.target_id), frozen_sha) for x in spec.mappings],
            # only the backend's own checks count as its own; only the server records an acceptance
            "blockers": [_declared(b, before.blockers if before else []) for b in spec.blockers],
            "suggested_blockers": _suggestions(spec.suggested_blockers),
        })
        _write(pkg, spec)
        if ported_paths(spec) or ported_paths(before):
            repairs.write_reproduction_notes(pkg)
    return spec


def on_freeze(pkg: Package, frozen: ResultsSchema) -> None:
    """Targets were frozen: confirmations given for a different set are cleared."""
    spec = load_spec(pkg)
    if spec is None:
        return
    sha = target_set_sha256(frozen.results)
    spec = _without_deleted_targets(spec, frozen)
    _write(pkg, spec.model_copy(update={"mappings": [
        x if x.target_freeze_sha256 == sha else _complete(x.model_copy(update={"confirmed_by": None, "confirmed_at": None}), None, sha)
        for x in spec.mappings]}))
