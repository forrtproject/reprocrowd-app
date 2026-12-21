"""Claims' source anchors and the licensed PDF that can accompany them."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import shutil
import unicodedata
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from pypdf import PdfWriter
from pypdf.annotations import Highlight, Text
from pypdf.generic import ArrayObject, FloatObject, NameObject, TextStringObject

from . import formats, metadata, openalex
from .config import settings
from .errors import ApiError, conflict
from .extractions import Passages, item_text
from .package import Package, sha256_file
from .pdfium import open_pdf
from .schemas.common import now
from .schemas.document import Table, ref_kind
from .schemas.manifest import CheckResult, FulltextMeta, UrlOrigin
from .schemas.paper import PaperEvidence, PaperPassage, PublishedPdf

FILE = "evidence/paper.json"
PDF = "paper/annotated.pdf"
OPEN_LICENSES = {"cc-by", "cc-by-sa", "cc-by-nc", "cc-by-nc-sa", "cc0", "public-domain"}
MIN_QUOTE_WORDS = 12
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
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


def passage_evidence(lookup: Passages, targets, plan) -> tuple[list[PaperPassage], dict[tuple[str, str], str]]:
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
            raise conflict("report_stale", f"source reference {extraction} {item_id} is missing; review the references and regenerate the report")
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
              attribution: str) -> tuple[bytes, dict[tuple[str, str], tuple[int, str | None]]]:
    """Annotate only a unique PDFium text-layer match. Keep an attribution note even without text coordinates."""
    matches = defaultdict(list)
    with open_pdf(path) as pdf:
        for index in range(len(pdf)):
            with closing(pdf[index]) as page, closing(page.get_textpage()) as text:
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
    return out.getvalue(), locations


def publication_pdf(pkg: Package, rows: list[PaperPassage], texts: dict) -> tuple[PaperEvidence, bytes | None, FulltextMeta | None]:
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
                data, locations = _annotate(source, rows, texts, attribution)
            except Exception as exc:  # a PDF download or PDF library failure must not stop a restricted export
                if isinstance(exc, ApiError) and exc.code == "package_invalid":
                    raise
                log.info("Licensed PDF unavailable for %s: %s", pkg.id, type(exc).__name__)
                continue
            pdf = PublishedPdf(source_url=url, source_license=license_id, source_sha256=sha256_file(source),
                               source_title=title, source_authors=authors)
            can_quote = pdf.has_quote_attribution
            for row in rows:
                if location := locations.get((row.extraction, row.id)):
                    row.pdf_page, quote = location
                    row.quote = quote if can_quote else None
            meta = FulltextMeta(added_at=now(), flavor="pdf", document_role="article",
                                origin=UrlOrigin(url=url, candidate="licensed-pdf", label="OpenAlex PDF, annotated by ReproCrowd"),
                                check=CheckResult(passed=True, checked_at=now()))
            return PaperEvidence(access="open", pdf=pdf, pdf_status="annotated", passages=rows), data, meta
    status = "pdf_unavailable" if options else "no_licensed_pdf"
    return PaperEvidence(access="closed", pdf_status=status, passages=rows), None, None


def _windows(text: str):
    words = list(_WORD.finditer(normalize(text).casefold()))
    for i in range(len(words) - MIN_QUOTE_WORDS + 1):
        yield tuple(word.group() for word in words[i:i + MIN_QUOTE_WORDS]), words[i].start(), words[i + MIN_QUOTE_WORDS - 1].end()


class VerbatimCheck:
    """Find long runs of the paper's words in retained text, ignoring spacing and markup punctuation."""

    def __init__(self, pkg: Package, *, passages: Passages | None = None):
        self.windows = set()
        texts = []
        m = pkg.load()
        lookup = passages if passages is not None else Passages(pkg)
        parsed_fulltexts: set[str] = set()
        for r in m.by_kind("extraction"):
            doc = lookup.doc(r.name)
            if doc:
                texts.extend(self._document_text(doc))
                if (r.reprocrowd.method == "parse" and len(r.reprocrowd.fulltexts) == 1
                        and doc.source.method == "parse" and doc.source.fulltexts == r.reprocrowd.fulltexts):
                    parsed_fulltexts.add(r.reprocrowd.fulltexts[0])
        # Also check the source wording when a reconcile model changed or left out part of it.
        for r in m.by_kind("fulltext"):
            p = pkg.path(r.path)
            if r.name in parsed_fulltexts:
                try:
                    if p.is_file() and f"sha256:{sha256_file(p)}" == r.hash:
                        continue
                except OSError:
                    pass
            fmt = formats.BY_NAME[r.reprocrowd.flavor]
            try:
                texts.extend(self._document_text(fmt.parse(p)))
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

    def check(self, path: str, text: str, *, next_action: str = "Paraphrase it before creating the ZIP.") -> None:
        if not self.windows:
            return
        for words, start, end in _windows(text):
            if words in self.windows:
                raise conflict("verbatim_overlap", f"{path} repeats a passage of the paper. {next_action}",
                               {"file": path, "normalized_span": [start, end], "words": MIN_QUOTE_WORDS})
