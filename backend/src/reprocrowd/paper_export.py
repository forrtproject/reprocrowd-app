"""Source anchors, licensed PDFs, and checks for reuse of paper wording."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import shutil
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from pydantic import BaseModel
from pypdf import PdfWriter
from pypdf.annotations import Highlight, Text
from pypdf.generic import ArrayObject, FloatObject, NameObject, TextStringObject

from . import formats, metadata, openalex, versions
from .config import settings
from .errors import ApiError, conflict
from .extractions import Passages, item_text
from .package import Package, sha256_file
from .pdfium import open_pdf
from .schemas.common import now
from .schemas.curation import Action, ActionFlatLlmItem, Target, TargetBundle
from .schemas.document import Table, ref_kind
from .schemas.exports import AnalysisPlan, PlanStep, ResultsSchema
from .schemas.manifest import CheckResult, FulltextMeta, Resource, UrlOrigin
from .schemas.paper import PaperEvidence, PaperPassage, PublishedPdf

FILE = "evidence/paper.json"
PDF = "paper/annotated.pdf"
OPEN_LICENSES = {"cc-by", "cc-by-sa", "cc-by-nc", "cc-by-nc-sa", "cc0", "public-domain"}
MIN_QUOTE_WORDS = 12
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
WordWindow = tuple[str, ...]
log = logging.getLogger(__name__)


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).split())


def digest(text: str) -> str:
    return hashlib.sha256(normalize(text).encode()).hexdigest()


def _payload(item) -> str:
    if isinstance(item, Table):
        return json.dumps([normalize(item.label), [normalize(s.text) for s in item.caption],
                           [[normalize(cell) for cell in row] for row in item.rows]],
                          ensure_ascii=False, separators=(",", ":"))
    return item_text(item)


def passage_evidence(
    lookup: Passages,
    targets,
    plan,
    *,
    fallback: dict[tuple[str, str], PaperPassage] | None = None,
) -> tuple[list[PaperPassage], dict[tuple[str, str], str]]:
    refs: dict[tuple[str, str], list[str]] = defaultdict(list)
    for target in targets:
        for ref in target.refs:
            refs[ref.extraction, ref.id].append(target.id)
    for step in plan.steps:
        for ref in step.refs:
            refs[ref.extraction, ref.id].extend(step.produces)
    rows, texts = [], {}
    for (extraction, item_id), target_ids in sorted(refs.items()):
        item = lookup.item(extraction, item_id)
        if item is None:
            fb = fallback.get((extraction, item_id)) if fallback else None
            if fb is None:
                raise conflict("report_stale", f"source reference {extraction} {item_id} is missing; review the references and regenerate the report")
            rows.append(PaperPassage(extraction=extraction, id=item_id, kind=fb.kind, sha256=fb.sha256, targets=sorted(set(target_ids))))
            texts[extraction, item_id] = ""  # no local text to find in a licensed PDF; _annotate skips empty queries
            continue
        rows.append(PaperPassage(extraction=extraction, id=item_id, kind=ref_kind(item_id),
                                 sha256=digest(_payload(item)), targets=sorted(set(target_ids))))
        texts[extraction, item_id] = normalize(" ".join(s.text for s in item.caption) if hasattr(item, "caption") else item_text(item))
    return rows, texts


def licensed_pdf_locations(work: dict) -> dict[str, str]:
    """Use the licence on the exact PDF location. Conflicting rights for a URL leave it out."""
    by_url: dict[str, set[str]] = {}
    for loc in [work.get("best_oa_location"), work.get("primary_location"), *(work.get("locations") or [])]:
        if not isinstance(loc, dict):
            continue
        url, license_id = loc.get("pdf_url"), loc.get("license")
        if not isinstance(url, str) or not isinstance(license_id, str):
            continue
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme == "https" and parts.hostname and not parts.username and not parts.password:
            by_url.setdefault(url, set()).add(license_id.lower())
    return {url: next(iter(ids)) for url, ids in by_url.items() if len(ids) == 1 and ids <= OPEN_LICENSES}


def _annotate(path: Path, rows: list[PaperPassage], texts: dict[tuple[str, str], str],
              attribution: str, *, candidate_windows: set[WordWindow],
              ) -> tuple[bytes, dict[tuple[str, str], tuple[int, str | None]], set[WordWindow]]:
    """Annotate only a unique PDFium text-layer match. Keep an attribution note even without text coordinates."""
    matches = defaultdict(list)
    licensed_windows = set()
    with open_pdf(path) as pdf:
        for index in range(len(pdf)):
            with closing(pdf[index]) as page, closing(page.get_textpage()) as text:
                if len(licensed_windows) < len(candidate_windows):
                    licensed_windows.update(words for words, _, _ in _windows(text.get_text_bounded())
                                            if words in candidate_windows)
                for query in set(texts.values()) - {""}:
                    if len(matches[query]) > 1:
                        continue
                    with closing(text.search(query, match_case=True)) as search:
                        while len(matches[query]) < 2 and (match := search.get_next()) is not None:
                            boxes = [text.get_rect(i) for i in range(text.count_rects(*match))]
                            found = normalize(text.get_text_range(*match))
                            matches[query].append((index, boxes, found if found == query else None))
    writer = PdfWriter(clone_from=path)
    writer.add_annotation(0, Text(rect=(8, 8, 28, 28), text=attribution))
    locations = {}
    for row in rows:
        key = row.extraction, row.id
        hits = matches[texts[key]]
        if len(hits) != 1 or not hits[0][1]:
            continue
        page, boxes, quote = hits[0]
        contents = f"{row.extraction} {row.id}" + (f" · {', '.join(row.targets)}" if row.targets else "")
        for left, bottom, right, top in boxes:
            quad = ArrayObject([FloatObject(v) for v in (left, top, right, top, left, bottom, right, bottom)])
            annotation = Highlight(rect=(left, bottom, right, top), quad_points=quad, highlight_color="ffe066", printing=True)
            annotation[NameObject("/Contents")] = TextStringObject(contents)
            writer.add_annotation(page, annotation)
        locations[key] = page + 1, quote
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), locations, licensed_windows


def publication_pdf(pkg: Package, rows: list[PaperPassage], texts: dict, *, candidate_windows: set[WordWindow],
                    ) -> tuple[PaperEvidence, bytes | None, FulltextMeta | None, set[WordWindow]]:
    m = pkg.load()
    work = metadata.load(pkg) if m.get(metadata.RESOURCE) else {}
    options = licensed_pdf_locations(work)
    local = {r.reprocrowd.origin.url: r for r in m.by_kind("fulltext")
             if r.reprocrowd.flavor == "pdf" and isinstance(r.reprocrowd.origin, UrlOrigin)}
    with TemporaryDirectory(prefix="reprocrowd-paper-") as tmp:
        for url in sorted(options, key=lambda u: u not in local):
            license_id = options[url]
            local_copy = local.get(url)
            source = Path(tmp) / "paper.pdf"
            try:
                if local_copy is None:
                    candidate = openalex.Candidate("licensed-pdf", "OpenAlex licensed PDF", url, "pdf", "paper.pdf")
                    openalex.download(candidate, source, settings().max_download_mb * 2**20)
                else:
                    shutil.copyfile(pkg.path(local_copy.path), source)
                    if f"sha256:{sha256_file(source)}" != local_copy.hash:
                        raise conflict("package_invalid", f"{local_copy.path} changed while the ZIP was being built")
                with source.open("rb") as f:
                    if b"%PDF-" not in f.read(1024):
                        continue
                title = work.get("title") or work.get("display_name")
                authors = [name for a in work.get("authorships") or []
                           if (name := (a.get("author") or {}).get("display_name")) and name.strip()]
                doi = m.reprocrowd.identifiers.get("doi")
                attribution = f"{title or m.title or 'Article'}\n{', '.join(authors)}\n"
                attribution += f"{'https://doi.org/' + doi if doi else url}\nSource: {url}\nLicence: {license_id}\n"
                attribution += "ReproCrowd added highlights and reference labels. The source licence applies to this copy."
                pdf = PublishedPdf(source_url=url, source_license=license_id, source_sha256=sha256_file(source),
                                   source_title=title, source_authors=authors)
                data, locations, licensed_windows = _annotate(source, rows, texts, attribution,
                                                              candidate_windows=candidate_windows if pdf.has_quote_attribution else set())
            except Exception as exc:  # a PDF download or PDF library failure must not stop a restricted export
                if isinstance(exc, ApiError) and exc.code == "package_invalid":
                    raise
                log.info("Licensed PDF unavailable for %s: %s", pkg.id, type(exc).__name__)
                continue
            can_quote = pdf.has_quote_attribution
            for row in rows:
                if location := locations.get((row.extraction, row.id)):
                    row.pdf_page, quote = location
                    row.quote = quote if can_quote else None
            meta = FulltextMeta(added_at=now(), flavor="pdf", document_role="article",
                                origin=UrlOrigin(url=url, candidate="licensed-pdf", label="OpenAlex PDF, annotated by ReproCrowd"),
                                check=CheckResult(passed=True, checked_at=now()))
            return PaperEvidence(access="open", pdf=pdf, pdf_status="annotated", passages=rows), data, meta, licensed_windows
    status = "pdf_unavailable" if options else "no_licensed_pdf"
    return PaperEvidence(access="closed", pdf_status=status, passages=rows), None, None, set()


def _windows(text: str):
    words = list(_WORD.finditer(normalize(text).casefold()))
    for i in range(len(words) - MIN_QUOTE_WORDS + 1):
        yield tuple(word.group() for word in words[i:i + MIN_QUOTE_WORDS]), words[i].start(), words[i + MIN_QUOTE_WORDS - 1].end()


class VerbatimCheck:
    """Find long runs of the paper's words in retained text, ignoring spacing and markup punctuation."""

    def __init__(self, pkg: Package, *, passages: Passages | None = None):
        self.windows: set[WordWindow] = set()
        self.licensed_windows: set[WordWindow] = set()
        self.quoted_files: set[str] = set()
        texts = []
        m = pkg.load()
        lookup = passages if passages is not None else Passages(pkg)
        for r in m.by_kind("extraction"):
            doc = lookup.doc(r.name)
            if doc:
                texts.extend(self._document_text(doc))
        # Also check the source wording when a reconcile model or an edited extraction changed or left out part of it.
        for r in m.by_kind("fulltext"):
            fmt = formats.BY_NAME[r.reprocrowd.flavor]
            try:
                texts.extend(self._document_text(fmt.parse(pkg.path(r.path))))
            except Exception as exc:
                raise conflict("paper_scan_failed", f"could not check {r.path} for verbatim passages ({type(exc).__name__})") from exc
        for text in texts:
            self.windows.update(words for words, _, _ in _windows(text))

    @staticmethod
    def _document_text(doc):
        yield from (" ".join(s.text for p in section.paragraphs for s in p.sentences) for section in doc.sections)
        for item in [*doc.figures, *doc.tables]:
            yield " ".join(s.text for s in item.caption)
            for row in getattr(item, "rows", []):
                yield " ".join(row)

    def check(self, path: str, text: str, *, archive_member: str | None = None,
              next_action: str = "Paraphrase it before creating the ZIP.") -> None:
        if not self.windows:
            return
        for words, start, end in _windows(text):
            if words in self.windows:
                if archive_member is not None and words in self.licensed_windows:
                    self.quoted_files.add(archive_member)
                    continue
                raise conflict("verbatim_overlap", f"{path} repeats a passage of the paper. {next_action}",
                               {"file": path, "normalized_span": [start, end], "words": MIN_QUOTE_WORDS})


class VerbatimFinding(BaseModel):
    item: str
    field: str
    location: str
    normalized_span: tuple[int, int]


def workflow_text_findings(pkg: Package, *, targets: Iterable[Target] = (),
                           actions: Iterable[Action | ActionFlatLlmItem | PlanStep] = (),
                           bundles: Iterable[TargetBundle] = (), inputs: Iterable[Resource] = (),
                           left_out: Iterable[tuple[str, str]] = ()) -> list[VerbatimFinding]:
    """Find unverified paper wording in editable fields, separate from source passages and recorded values."""
    fields = []
    for t in targets:
        fields.extend(((t.id, "description", "Target", t.description), (t.id, "note", "Target", t.note)))
    for n, a in enumerate(actions, 1):
        aid = f"A{n}" if isinstance(a, ActionFlatLlmItem) else a.id  # a model's item has no id yet: A1, A2, … in the answer's order
        fields.extend(((aid, "summary", "Action", a.summary), (aid, "note", "Action", getattr(a, "note", None))))
    for b in bundles:
        fields.extend((b.id, field, "Bundle", getattr(b, field)) for field in ("description", "kind", "measure", "method"))
    fields.extend((r.path, "note", "Input", r.reprocrowd.note) for r in inputs)
    fields.extend((tid, "description", "Left-out target", description) for tid, description in left_out)
    windows = [(item, field, kind, list(_windows(text))) for item, field, kind, text in fields if text]
    candidates = {words for _, _, _, spans in windows for words, _, _ in spans}
    if not candidates:
        return []
    with pkg.locked():
        check = VerbatimCheck(pkg)
        matches = candidates & check.windows
        if not matches:
            return []
        _, _, _, licensed = publication_pdf(pkg, [], {}, candidate_windows=matches)
    unverified = matches - licensed
    findings = []
    for item, field, kind, spans in windows:
        for words, start, end in spans:
            if words in unverified:
                findings.append(VerbatimFinding(item=item, field=field, location=f"{kind} {item} {field}", normalized_span=(start, end)))
                break
    return findings


def require_workflow_text(pkg: Package, *, targets: Iterable[Target] = (),
                          actions: Iterable[Action | ActionFlatLlmItem | PlanStep] = (),
                          bundles: Iterable[TargetBundle] = (), inputs: Iterable[Resource] = (),
                          left_out: Iterable[tuple[str, str]] = ()) -> None:
    _reject_overlap(workflow_text_findings(pkg, targets=targets, actions=actions, bundles=bundles, inputs=inputs, left_out=left_out))


def require_target_text(pkg: Package, targets: Iterable[Target]) -> None:
    """Check only the targets a paper-only search is about to send to a model."""
    _reject_overlap(workflow_text_findings(pkg, targets=targets))


def _reject_overlap(findings: list[VerbatimFinding]) -> None:
    if findings:
        first = findings[0]
        raise conflict("verbatim_overlap", f"{first.location} repeats a passage of the paper. Edit the wording to continue.",
                       {"file": first.location, "normalized_span": list(first.normalized_span), "words": MIN_QUOTE_WORDS})


def require_frozen_workflow_text(pkg: Package, *, include_report_fields: bool = False) -> None:
    with pkg.locked():
        try:
            schema = ResultsSchema.model_validate(pkg.read_json("results_schema.json"))
        except (OSError, ValueError):
            schema = None  # the consuming step handles a missing or invalid schema
        try:
            plan = versions.read("analysis-plan", pkg.read_json("analysis_plan.json"))
        except (OSError, ValueError):
            plan = None  # the consuming step handles a missing or invalid plan
        require_workflow_text(pkg, targets=schema.results if schema else (), actions=plan.steps if plan else (),
                              bundles=schema.bundles if schema and include_report_fields else (),
                              inputs=(r for r in pkg.load().by_kind("input") if r.reprocrowd.used or include_report_fields),
                              left_out=((t.id, t.description) for t in schema.selection.left_out)
                              if schema and schema.selection and include_report_fields else ())
