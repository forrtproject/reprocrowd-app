"""Which data a check starts from. No comparison or reported values are involved."""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence

from . import discovery, original_code, recreation, repairs
from .cycles import find_cycle
from .errors import ApiError
from .package import Package
from .schemas.evidence import ExecutionEvidence
from .schemas.original_code import EntrypointSpec, OriginalCodeSpec, PreparationStep

_PROCESSED = re.compile(r"(?:^|[\W_])(?:processed|preprocessed|clean(?:ed|ing)?|derived|scored|aggregated|analysis[ _-]?ready)(?:$|[\W_])", re.I)
_RAW = re.compile(r"(?:^|[\W_])(?:raw|unprocessed)(?:$|[\W_])", re.I)


def source_kind(description: str) -> str:
    raw, processed = bool(_RAW.search(description)), bool(_PROCESSED.search(description))
    if raw == processed:
        return "unknown"
    return "raw" if raw else "processed"


def _paths(pkg: Package, steps: list[EntrypointSpec], staged: dict[str, str]):
    try:
        patched = repairs.apply_approved(pkg)
    except ApiError:
        # A stale patch is rejected at launch. It must not prevent editing the configuration.
        patched = {}
    reads = {}
    writers = defaultdict(set)
    available = set(staged.values())
    for e in steps:
        src = original_code.resolve_script(staged, e)
        if not e.enabled or not src:
            continue
        reads[e.id], writes = discovery.data_paths(pkg, src, e.working_dir, patched.get(src))
        available.update(writes - reads[e.id])  # an in-place edit still needs its input
        for dest in writes:
            writers[dest].add(e.id)
    missing = {eid for eid, paths in reads.items() if not paths <= available}
    return reads, writers, missing


def _sources(pkg: Package, spec: OriginalCodeSpec, staged: dict[str, str], reads: dict[str, set[str]]):
    """Trace literal input reads upstream. A file merely present in the deposit is not evidence."""
    shipped = {d.path for d in spec.source_bundle.disclosures if d.kind == "shipped_intermediate"}
    for e in spec.entrypoints:
        if not e.enabled and (src := original_code.resolve_script(staged, e)):
            inputs, outputs = discovery.data_paths(pkg, src, e.working_dir)
            shipped.update(outputs - inputs)
    roles = {}
    for r in original_code.used_inputs(pkg.load()):
        if r.path not in staged or r.reprocrowd.role != "data":
            continue
        dest = staged[r.path]
        description = r.reprocrowd.note or dest
        roles[dest] = "processed" if dest in shipped or r.path in shipped else source_kind(description)
    sources = {}
    for e in original_code.execution_order(spec):
        sources[e.id] = {roles[p] for p in reads.get(e.id, ()) if p in roles}
        for dep in e.depends_on:
            step = spec.preparation.get(dep)
            if step and e.id in step.supplied_to:
                sources[e.id].add("processed")
                sources[e.id].add("failed" if step.failed_run else "missing")
            else:
                sources[e.id].update(sources.get(dep, ()))
    return sources


def reset(spec: OriginalCodeSpec, before: OriginalCodeSpec | None) -> OriginalCodeSpec:
    """Rebuild only what the backend added. Never trust a client to identify a user's exclusions."""
    prior = before.preparation if before else {}
    automatic = {p for step in prior.values() for p in step.quarantined}
    entries = []
    for e in spec.entrypoints:
        deps = [d for d in e.depends_on if d not in prior or e.id not in prior[d].added_dependencies]
        entries.append(e.model_copy(update={"depends_on": deps}))
    return spec.model_copy(update={"preparation": {}, "entrypoints": entries,
                                  "quarantine_preexisting": [p for p in spec.quarantine_preexisting if p not in automatic]})


def configure(pkg: Package, spec: OriginalCodeSpec, staged: dict[str, str],
              available: Sequence[EntrypointSpec], failed: dict[str, str]) -> OriginalCodeSpec:
    """Connect unambiguous producer → consumer paths before the runner freezes its launch snapshot."""
    entries = {e.id: e for e in spec.entrypoints}
    active = {e.id for e in entries.values() if e.enabled}
    # A setup assistant can omit a preparation script. Only reinstate a discovered, runnable producer
    # needed by an enabled consumer. Leave sourced helpers and scripts replaced by translations alone.
    present = {e.ported_from or original_code.resolve_script(staged, e) for e in entries.values() if e.enabled}
    for e in available:
        if not e.enabled or e.path in present or e.path not in staged:
            continue
        if e.id in entries and original_code.resolve_script(staged, entries[e.id]) != e.path:
            number = max(int(i[1:]) for i in entries) + 1
            e = e.model_copy(update={"id": f"E{number:02}"})
        entries[e.id] = e
    reads, writers, missing = _paths(pkg, list(entries.values()), staged)
    files = {staged[r.path]: r.path for r in original_code.used_inputs(pkg.load())
             if r.path in staged and r.reprocrowd.role == "data"}
    quarantine = list(spec.quarantine_preexisting)
    graph = {e.id: list(e.depends_on) for e in entries.values()}
    preparation = {}
    consumers = set()
    steps = {e.id: e for e in spec.entrypoints}
    pending = sorted(active)
    while pending:
        e = entries[pending.pop()]
        deps = graph[e.id]
        inputs = defaultdict(list)
        for path in sorted(reads.get(e.id, ())):
            if len(writers.get(path, ())) == 1:
                producer, = writers[path]
                if producer != e.id:
                    inputs[producer].append(path)
                elif path in files:
                    consumers.add(e.id)  # The script prepares its own data in place.
        for producer, paths in inputs.items():
            added = producer not in deps
            if added:
                deps.append(producer)
                if find_cycle(graph):
                    deps.pop()
                    continue
            step = preparation.setdefault(producer, PreparationStep())
            consumers.add(e.id)
            if added:
                step.added_dependencies.append(e.id)
            if producer not in active:
                active.add(producer)
                pending.append(producer)
            if producer in missing or producer in failed:
                # Only release a consumer if every file it needs from this producer was supplied.
                if all(p in files for p in paths):
                    step.supplied_to.append(e.id)
                    step.failed_run = failed.get(producer)
                continue
            for path in paths:
                if path not in reads[producer] and path in files and files[path] not in quarantine:
                    quarantine.append(files[path])
                    step.quarantined.append(files[path])
        steps[e.id] = e.model_copy(update={"depends_on": deps})
    updated = spec.model_copy(update={"entrypoints": list(steps.values()), "quarantine_preexisting": quarantine,
                                      "preparation": preparation})
    sources = _sources(pkg, updated, {p: d for p, d in staged.items() if p not in quarantine}, reads)
    mappings = []
    for m in spec.mappings:
        kinds = sources.get(m.entrypoint, set())
        if "processed" in kinds:
            m = m.model_copy(update={"uses_shipped_intermediate": True})
        elif kinds == {"raw"} and m.entrypoint in consumers:
            m = m.model_copy(update={"uses_shipped_intermediate": False})
        mappings.append(m)
    return updated.model_copy(update={"mappings": mappings})


_REASONS = {
    "raw_unavailable": "The raw observations were unavailable.",
    "raw_incomplete": "The raw files lacked some of the data needed.",
    "manual_coding": "The analysis needed the authors’ manual coding.",
    "removed_identifiers": "The identifiers needed to link the raw records were removed.",
}
_UNKNOWN = "The starting data could not be established."


def _declarations(pkg: Package, master: str) -> tuple[set[str], set[str]]:
    """Only recognise declarations for selected inputs. Never publish arbitrary script comments."""
    allowed = {r.path: r.reprocrowd.role for r in pkg.load().by_kind("input") if recreation.selected(pkg, r)}
    missing = {p for p, role in allowed.items() if role == "data"}
    kinds, reasons, unused = set(), set(), set()
    for line in pkg.path(master).read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip().startswith("# DATA_SOURCE:"):
            continue
        kind, _, rest = line.partition(":")[2].strip().partition("|")
        kind, path, reason = kind.strip(), rest.strip(), ""
        # A path may itself contain pipes. Only processed inputs have a trailing reason.
        if kind == "processed" and path not in allowed:
            path, _, reason = path.rpartition("|")
            path = path.strip()
        if path in allowed and kind in ("raw", "processed", "unknown", "unused"):
            missing.discard(path)
            if kind == "unused":
                unused.add(path)
            else:
                kinds.add(kind)
            if kind == "processed" and reason.strip() in _REASONS:
                reasons.add(_REASONS[reason.strip()])
    # A literal read alone cannot establish what the file contributed to a result.
    if missing or (unused and unused.intersection(discovery.data_paths(pkg, master, ".")[0])):
        kinds.add("unknown")
    return kinds, reasons


def statement(pkg: Package, execution: ExecutionEvidence, spec: OriginalCodeSpec | None,
              master: str | None, targets: set[str]) -> str:
    if not execution.run or execution.stale or execution.stale_reason or execution.added_since_run:
        return _UNKNOWN
    if spec:
        done = {e.id for e in execution.entrypoints if e.status == "succeeded"}
        mappings = [m for m in spec.mappings if m.target_id in targets and m.entrypoint in done]
        if not mappings:
            return _UNKNOWN
        staged = original_code.staging_map(pkg, spec)
        reads, _, _ = _paths(pkg, spec.entrypoints, staged)
        sources = _sources(pkg, spec, staged, reads)
        if any(m.uses_shipped_intermediate for m in mappings):
            start = "Some results start" if not all(m.uses_shipped_intermediate for m in mappings) else "Starts"
            upstream = {k for m in mappings for k in sources.get(m.entrypoint, ())}
            why = []
            if "failed" in upstream:
                why.append("The preparation script failed.")
            if "missing" in upstream:
                why.append("A required input for the preparation script was missing.")
            if not why:
                why.append("No shared script rebuilt the file from raw data, so that step was not checked.")
            return " ".join([f"{start} from the authors’ processed data.", *why])
        if all(sources.get(m.entrypoint) == {"raw"} for m in mappings):
            return "Starts from the raw data."
    elif master and pkg.path(master).is_file() and execution.run["status"] == "succeeded":
        kinds, reasons = _declarations(pkg, master)
        if "processed" in kinds:
            start = ("Starts from raw data supplemented by the authors’ processed data." if "raw" in kinds else
                     "Starts from the authors’ processed data.")
            return " ".join([start, *sorted(reasons), "Preparation of the supplied file was not checked."])
        if kinds == {"raw"}:
            return "Starts from the raw data."
    return _UNKNOWN
