"""Current Descriptive findings and linked results for a local interpretation.

Read only the sibling listed in paper.json. Never copy its script, output files,
log, paper, interpretation or model calls into the other package.
"""
from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from random import uniform

from . import descriptive, versions
from .errors import ApiError
from .grounding import sanitize_paths
from .locks import package_lock
from .package import Package, sha256_file
from .schemas.descriptive import Descriptive


_READ_WAIT_SECONDS = 5.0
_SAVE_WAIT_SECONDS = 120.0  # a large archive or staging copy can outlast an interactive read


class ChecksBusy(ApiError):
    """The evidence could not be read yet. Its freshness is unknown."""

    def __init__(self) -> None:
        super().__init__(409, "checks_busy", "Another operation is using this paper's checks. Please try again.")


def _try_lock(stack: ExitStack, other: Package | None) -> bool:
    if other is None:
        return True
    lock = package_lock(other.root)
    if not lock.acquire(blocking=False):
        return False
    stack.callback(lock.release)
    return True


@contextmanager
def locked_checks(pkg: Package, *, saving: bool = False) -> Iterator[Package | None]:
    """Read the checks and their shared extraction together. Readers can start at opposite tracks.
    Drop all locks before retrying. A caller already holding its package lock cannot safely wait.
    """
    from . import papers

    nested = package_lock(pkg.root).held_by_current_thread()
    deadline = time.monotonic() + (_SAVE_WAIT_SECONDS if saving else _READ_WAIT_SECONDS)
    while True:
        with ExitStack() as stack:
            if _try_lock(stack, pkg):
                other = papers.sibling_package(pkg)
                if _try_lock(stack, papers.extraction_for(pkg)) and _try_lock(stack, other):
                    yield other
                    return
        if nested or time.monotonic() >= deadline:
            raise ChecksBusy()
        time.sleep(uniform(0.01, 0.03))  # readers on opposite tracks should not retry in lockstep


def current_descriptive(pkg: Package) -> Descriptive | None:
    """A missing, modified or out-of-date check supplies no evidence, even if its badge is still visible."""
    m = pkg.load()
    resource = m.get(descriptive.RESOURCE)
    if m.reprocrowd.track != "original_code" or resource is None:
        return None
    path = pkg.path(descriptive.FILE)
    try:
        if versions.regular_stat(pkg.root, path) is None or resource.hash != f"sha256:{sha256_file(path)}":
            return None
        saved = descriptive.load(pkg)
        if saved and not descriptive.staleness(pkg, saved)[0]:
            return saved
    except (ApiError, OSError, ValueError):
        pass
    return None


def _descriptive_rows(d: Descriptive) -> Iterator[tuple[str, str]]:
    """Only the grounded findings and coverage. Exclude raw code quotes and unverified dimension prose."""
    c = d.coverage
    yield "coverage", (f"coverage={'complete' if c.complete else 'partial'}, paper_complete={c.paper_complete}, "
                       f"scripts inspected={len(c.scripts)}, scripts omitted={len(c.omitted)}, findings dropped={len(c.dropped)}")
    for shared in d.shared_differences:
        yield f"S{shared.id}", (f"{shared.dimension} differs for {', '.join(shared.affected_analyses)}. "
                               f"Paper: {shared.paper_says} | Code: {shared.code_does}")
    for row in sorted(d.reported_analyses, key=lambda r: r.status == "consistent"):
        parts = [f"{row.title} | {row.status}"]
        if row.evidence_unverified:
            parts.append("Primary citation incomplete. Use only the evidenced dimensions.")
        elif not row.dimensions:
            parts.append(f"Paper: {row.paper_description}")
        if row.shared_difference_ids:
            parts.append("Shared differences: " + ", ".join(f"S{i}" for i in row.shared_difference_ids))
        for dim in row.dimensions:
            if dim.status == "unverified":
                parts.append(f"{dim.dimension} unverified")
            else:
                parts.append(f"{dim.dimension} {dim.status}. Paper: {dim.paper_says} | Code: {dim.code_does}")
                if dim.note:
                    parts.append(dim.note)
        yield row.id, " | ".join(parts)
    for item in d.code_only:
        yield item.id, f"Additional code ({item.kind}): {item.title}. {item.description}"
    for i, correction in enumerate(d.data_corrections, 1):
        yield f"Q{i}", f"Possible data correction: {correction.description}"


def _entries(pkg: Package, rows: Iterator[tuple[str, str]], budget: int) -> str:
    """Keep whole, uniquely anchored entries. An embedded newline must never create a citable locator."""
    lines = []
    omitted = 0
    for key, text in rows:
        line = f"[{key}] {' '.join(sanitize_paths(pkg, text).split())}"
        if len(line) + 1 > budget:
            omitted += 1
            continue
        lines.append(line)
        budget -= len(line) + 1
    if omitted:
        lines.append(f"[truncated] {omitted} entries omitted for length. Coverage of the supplied findings is partial.")
    return "\n".join(lines)


@dataclass
class AdditionalChecks:
    parts: dict[str, str] = field(default_factory=dict)
    sources: list[str] = field(default_factory=list)
    statuses: dict[str, str] = field(default_factory=dict)

    def text(self) -> str:
        headings = {
            "descriptive": "Descriptive check of the authors' scripts against the paper (advisory, no execution)",
            "linked_check": "Execution results from the linked package for this paper (script and log unavailable here)",
        }
        return "".join(f"\n\n### {headings[k]} (source={k})\n{v}" for k, v in self.parts.items())

    def add_descriptive(self, pkg: Package, *, linked: bool) -> None:
        if d := current_descriptive(pkg):
            self.sources.append((f"{pkg.id}/" if linked else "") + descriptive.FILE)
            self.parts["descriptive"] = _entries(pkg, _descriptive_rows(d), 24_000)

    def add_linked(self, other: Package) -> None:
        from . import papers, verdict
        from .interpretation import _deterministic_status_map, _format_target_rows
        from .run import frozen_targets

        cmp, v, _ = papers.current_execution(other)
        if cmp is None and v is None:
            return
        kind = "computational" if v else "recreation"
        files = ["results_schema.json"]
        if v:
            files.append(verdict.FILE)
        if cmp:
            files.append("comparison.json")
        self.sources.extend(f"{other.id}/{path}" for path in files)
        statuses = _deterministic_status_map(cmp, v)
        # Passage IDs and paper citations belong to the local package only.
        targets = [t.model_copy(update={"refs": []}) for t in frozen_targets(other) if t.id in statuses]
        rows, fields = _format_target_rows(targets, cmp, v, linked=True)
        starts = [(tid, start) for tid, owner, start, _ in fields if owner == "target" and rows.startswith("- **", start)]

        def entries() -> Iterator[tuple[str, str]]:
            outcome = verdict.headline(v) if v else f"{cmp.summary}. The linked results identify the intended analysis. Implementation unverified."
            yield "overview", f"{kind} ({other.id}): {outcome}"
            for index, (tid, start) in enumerate(starts):
                end = starts[index + 1][1] if index + 1 < len(starts) else len(rows)
                yield f"{kind}/{tid}", rows[start:end].removeprefix(f"- **{tid}** ")

        sent = _entries(other, entries(), 32_000)
        self.parts["linked_check"] = sent
        locators = {line.split("]", 1)[0][1:] for line in sent.splitlines() if line.startswith("[")}
        self.statuses = {f"{kind}/{tid}": status for tid, status in statuses.items() if f"{kind}/{tid}" in locators}


def collect(pkg: Package) -> AdditionalChecks:
    checks = AdditionalChecks()
    with locked_checks(pkg) as other:
        checks.add_descriptive(pkg, linked=False)
        if other is not None:
            checks.add_descriptive(other, linked=True)
            checks.add_linked(other)
    return checks
