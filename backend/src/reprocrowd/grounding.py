"""Shared grounding, text normalization, verbatim quote matching, paper-outline, and opt-in commit helpers.

Used by both the opt-in interpretive assessment (interpretation.py) and the Track A descriptive
reproducibility check (descriptive.py).
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import re
import tempfile
import unicodedata
import zipfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from .errors import ApiError, conflict, not_found
from .extractions import backmatter_sections, float_number, get as get_extraction, mentions
from .package import MANIFEST, Package, atomic_write
from .schemas.document import ref_kind
from .schemas.manifest import Resource

#: Minimum normalized length for a quote fragment to count as a verbatim match (shorter parts match by chance).
MIN_FRAGMENT = 6


def context_digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def sanitize_paths(pkg: Package, text: str) -> str:
    """Strip local machine paths (package root, temp dir, home dir) while preserving newlines and full length."""
    out = text
    for path in (pkg.root, Path(tempfile.gettempdir()), Path.home()):
        for form in {str(path), str(path.resolve())}:
            if form:
                out = out.replace(form, "…")
    return out


def norm(text: str) -> str:
    """Normalize text for verbatim substring matching: NFKC, lowercase, straight quotes/dashes, collapsed whitespace."""
    text = unicodedata.normalize("NFKC", text).lower()
    for a, b in (("\u2018", "'"), ("\u2019", "'"), ("\u201c", '"'), ("\u201d", '"'), ("\u2013", "-"), ("\u2014", "-")):
        text = text.replace(a, b)
    return " ".join(text.split())


def is_verbatim(quote: str, target_text: str, *, min_fragment: int = MIN_FRAGMENT, whole_tokens: bool = False) -> bool:
    """Match fragments in order without overlap. For result fields, keep literal
    quotes and require token boundaries so a prefix cannot change a status or value.
    """
    cited = norm(target_text)
    if not cited:
        return False
    frags = [f.strip(" " if whole_tokens else " \"'") for f in re.split(r"\s*(?:\u2026|\.\.\.)\s*", norm(quote))]
    frags = [f for f in frags if f]
    cursor = 0
    for frag in frags:
        if len(frag) < min_fragment:
            return False
        if whole_tokens:
            match = re.compile(r"(?<![\w.+−-])" + re.escape(frag) + r"(?![\w%]|[.,]\d)").search(cited, cursor)
            if not match:
                return False
            cursor = match.end()
        else:
            start = cited.find(frag, cursor)
            if start < 0:
                return False
            cursor = start + len(frag)
    return bool(frags)


def truncate_head_tail(text: str, budget: int, label: str = "content") -> str:
    """At most ``budget`` characters: the head and the tail of ``text`` with a note of what was left out."""
    return excerpt(text, budget, label)[0]


def excerpt(text: str, budget: int, label: str) -> tuple[str, list[tuple[int, int, int]]]:
    """Truncate and return surviving spans as (original start, original end, new start)."""
    if len(text) <= budget:
        return text, [(0, len(text), 0)]
    marker = "\n\n[... {} characters of " + label + " omitted ...]\n\n"
    room = budget - len(marker.format(len(text)))
    if room < 40:
        return text[:max(0, budget)], [(0, max(0, budget), 0)]
    head = room * 45 // 100
    tail = room - head
    kept = text[:head] + marker.format(len(text) - head - tail) + text[len(text) - tail:]
    return kept, [(0, head, 0), (len(text) - tail, len(text), len(kept) - tail)]


def extraction_header(ex_name: str, doc: Any) -> str:
    return f"### Extraction: {ex_name}" + (f" ({doc.title})" if doc.title else "")


def format_passage_line(ex_name: str, pid: str, text: str) -> str:
    clean = " ".join(text.split())
    return f"[{ex_name}:{pid}] {clean}"


def table_passage_text(tab: Any, *, max_rows: int | None = None) -> str:
    cap = " ".join(s.text for s in tab.caption)
    rows_preview = " | ".join(" ; ".join(r) for r in tab.rows[:max_rows])
    if max_rows is not None and len(tab.rows) > max_rows:
        rows_preview += f" | ... ({len(tab.rows)} rows total)"
    return f"{tab.label}: {cap} :: {rows_preview}"


def figure_passage_text(fig: Any) -> str:
    cap = " ".join(s.text for s in fig.caption)
    return f"{fig.label}: {cap}"


def format_table_line(ex_name: str, tab: Any, *, max_rows: int = 12) -> str:
    return format_passage_line(ex_name, tab.id, table_passage_text(tab, max_rows=max_rows))


def format_figure_line(ex_name: str, fig: Any) -> str:
    return format_passage_line(ex_name, fig.id, figure_passage_text(fig))


def section_entries(ex_name: str, sec: Any) -> list[tuple[str, tuple[str, str] | None, str]]:
    """Structured lines of one extraction section: ``[(formatted_line, (ex_name, sentence_id) | None, raw_text)]``."""
    entries: list[tuple[str, tuple[str, str] | None, str]] = [
        (f"## {sec.title} (section {sec.id}; cite its sentences, not the section)", None, "")
    ]
    for p in sec.paragraphs:
        for s in p.sentences:
            entries.append((format_passage_line(ex_name, s.id, s.text), (ex_name, s.id), s.text))
    return entries


def format_section_lines(ex_name: str, sec: Any) -> list[str]:
    return [line for line, _, _ in section_entries(ex_name, sec)]


def format_extraction_outline(ex_name: str, doc: Any, *, exclude_backmatter: bool = False,
                              keep_sections: set[str] | None = None, keep_items: set[str] | None = None) -> list[str]:
    """Build the full [extraction:passage_id] outline lines for one extraction document.
    When ``exclude_backmatter`` is True, standalone administrative/reference sections are omitted unless named in
    ``keep_sections`` or every section would be omitted; floats assigned to omitted sections are omitted unless
    referenced in ``keep_items`` or mentioned by the kept sections."""
    skip_secs = backmatter_sections(doc, keep_sections=keep_sections) if exclude_backmatter else set()
    keep_floats = {pid.split(".")[0] for pid in (keep_items or set())}
    if skip_secs:
        kept_text = " ".join(s.text for sec in doc.sections if sec.id not in skip_secs for p in sec.paragraphs for s in p.sentences)
        for fl in [*doc.tables, *doc.figures]:
            if fl.section in skip_secs and (n := float_number(fl.label)) and any(n == m for m in mentions(kept_text, ref_kind(fl.id))):
                keep_floats.add(fl.id)
    lines = [extraction_header(ex_name, doc)]
    for sec in doc.sections:
        if sec.id in skip_secs:
            continue
        lines.extend(format_section_lines(ex_name, sec))
    for tab in doc.tables:
        if tab.section in skip_secs and tab.id not in keep_floats:
            continue
        lines.append(format_table_line(ex_name, tab))
    for fig in doc.figures:
        if fig.section in skip_secs and fig.id not in keep_floats:
            continue
        lines.append(format_figure_line(ex_name, fig))
    return lines


def load_extractions(pkg: Package, *, strict: bool = False) -> tuple[dict[str, Any], list[str]]:
    """Load extraction resources in manifest order: ``(name -> Document, package-relative paths)``.

    When ``strict`` is true, any unreadable extraction raises ``descriptive_inputs_missing`` instead of being skipped.
    """
    m = pkg.load()
    docs: dict[str, Any] = {}
    sources: list[str] = []
    for r in m.by_kind("extraction"):
        try:
            _, doc = get_extraction(pkg, r.name)
            docs[r.name] = doc
            sources.append(r.path)
        except Exception as e:
            if strict:
                raise conflict("descriptive_inputs_missing", f"paper extraction {r.name!r} ({r.path}) could not be read: {e}") from e
            continue
    return docs, sources


def is_text_fulltext(pkg: Package, r: Resource) -> bool:
    """True when ``r`` is a regular plain-text fulltext (md/txt) inside the package root (rejects symlinks)."""
    if not (r.reprocrowd.flavor in ("md", "txt") or r.path.lower().endswith((".md", ".txt"))):
        return False
    p = pkg.path(r.path)
    return not p.is_symlink() and p.exists() and p.is_file() and p.resolve().is_relative_to(pkg.root.resolve())


def load_text_fulltexts(pkg: Package, *, max_chars: int | None = None) -> list[tuple[str, str]]:
    """Readable plain-text fulltexts (md/txt) inside the package in manifest order: ``[(package-relative path, text)]``.

    When ``max_chars`` is set, reads at most ``max_chars`` characters from each file.
    """
    m = pkg.load()
    out: list[tuple[str, str]] = []
    for r in m.by_kind("fulltext"):
        if not is_text_fulltext(pkg, r):
            continue
        p = pkg.path(r.path)
        if max_chars is None:
            text = p.read_text(encoding="utf-8", errors="replace")
        else:
            with p.open("r", encoding="utf-8", errors="replace") as f:
                text = f.read(max_chars)
        out.append((r.path, text))
    return out


# ---------- opt-in assessment commit & removal helpers ----------


@contextmanager
def atomic_package_update(pkg: Package, paths: Iterable[str]) -> Iterator[None]:
    """Snapshot ``paths`` and ``datapackage.json`` before editing; restore exact bytes on any failure."""
    tracked = list(dict.fromkeys([*paths, MANIFEST]))
    saved = {rel: (pkg.path(rel).read_bytes() if pkg.path(rel).is_file() else None) for rel in tracked}
    try:
        yield
    except BaseException:
        for rel, data in saved.items():
            if data is None:
                pkg.path(rel).unlink(missing_ok=True)
            elif rel == MANIFEST:
                pkg.restore_manifest(data)
            else:
                atomic_write(pkg.path(rel), data)
        raise


def _archive_members(pkg: Package, rel: str) -> set[str]:
    try:
        with zipfile.ZipFile(pkg.path(rel)) as z:
            return set(z.namelist())
    except (OSError, zipfile.BadZipFile):
        return set()


def delete_opt_in(
    pkg: Package,
    *,
    resource: str,
    file: str,
    block: str,
    revision_attr: str,
    withdrawn_reason: str,
) -> None:
    """Remove an opt-in assessment file, strip its section from report.html, drop any archive holding it (descriptive.json's ZIP),
    bump its revision counter, and refresh report.html if deterministic outputs are current."""
    from . import jobs, report

    with report.lock_for_update(pkg) if block == "descriptive" else pkg.locked():
        jobs.ensure_idle(pkg)
        m = pkg.load()
        if not m.get(resource) and not pkg.path(file).exists():
            raise not_found(resource, file)
        report.withdraw_block(pkg, block, withdrawn_reason)
        gone: list[str] = [file]
        with pkg.edit() as m:  # the record first; the files only once it is saved
            if m.get(resource):
                pkg.remove(m, resource, delete_file=False)
            # an archive that holds the opt-in file would still hand out what was opted out of
            if m.reprocrowd.archive is not None and file in _archive_members(pkg, m.reprocrowd.archive.path):
                gone.append(m.reprocrowd.archive.path)
                m.reprocrowd.archive = None
            setattr(m.reprocrowd, revision_attr, getattr(m.reprocrowd, revision_attr) + 1)
        for rel in gone:
            pkg.path(rel).unlink(missing_ok=True)
        if pkg.load().get("report"):
            try:
                report.refresh_html(pkg)
            except ApiError:
                pass  # the report itself needs regenerating; it already has no opt-in section
