"""Parse the identifiers a package can be created for (anything OpenAlex resolves)."""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Literal

from .errors import ApiError
from .schemas.common import Identifier

_DOI_PREFIXES = ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "http://dx.doi.org/", "doi:")
_DOI_BODY = r"""10\.\d{4,9}/[^\s<>"{}|\\^\[\]`]+"""
_DOI_EXPLICIT = re.compile(rf"(?:https?://(?:dx\.)?doi\.org/\s*|doi\s*:\s*)({_DOI_BODY})", re.I)
_DOI_BARE = re.compile(rf"(?<![\w./-])({_DOI_BODY})", re.I)
_TRAILING_PUNCT = ".,;:!?'\"<>"
_BRACKETS = {")": "(", "]": "[", "}": "{"}
DoiSource = Literal["pdf_metadata", "text"]


def parse_identifier(raw: str) -> Identifier:
    """Accepts: DOI (bare, doi:, or resolver URL), OpenAlex (W123, openalex:W123, URL), pmid:123, pmcid:PMC123."""
    s = raw.strip()
    low = s.lower()
    for p in _DOI_PREFIXES:
        if low.startswith(p):
            s, low = s[len(p):].strip(), low[len(p):].strip()
            break
    if re.match(r"^10\.\d{4,9}/\S+$", low):
        return Identifier(scheme="doi", value=low)
    m = re.match(r"^(?:openalex:|https?://openalex\.org/)?(w\d+)$", low)
    if m:
        return Identifier(scheme="openalex", value=m.group(1).upper())
    m = re.match(r"^pmid:\s*(\d+)$", low)
    if m:
        return Identifier(scheme="pmid", value=m.group(1))
    m = re.match(r"^pmcid:\s*(?:pmc)?(\d+)$", low) or re.match(r"^pmc(\d+)$", low)
    if m:
        return Identifier(scheme="pmcid", value=f"PMC{m.group(1)}")
    raise ApiError(400, "invalid_identifier", f"unrecognized identifier {raw!r}; use a DOI, OpenAlex id (W…), pmid:… or pmcid:…")


def doi(raw: str) -> str:
    """A DOI in its canonical form (lower case, no resolver or doi: prefix), from any DOI form parse_identifier accepts.
    Without double quotes, which the searches for records of a paper can't put in their quoted phrase."""
    ident = parse_identifier(raw)
    if ident.scheme != "doi" or '"' in ident.value:
        raise ApiError(400, "invalid_identifier", f"{raw!r} is not a DOI")
    return ident.value


def openalex_key(ident: Identifier) -> str:
    """The id form used in https://api.openalex.org/works/<key>."""
    return ident.value if ident.scheme == "openalex" else f"{ident.scheme}:{ident.value}"


def _clean_doi(raw: str) -> str | None:
    """Trim trailing sentence punctuation and unmatched brackets, then validate as a canonical DOI."""
    s = raw.strip()
    while s:
        if s[-1] in _TRAILING_PUNCT:
            s = s[:-1]
            continue
        opener = _BRACKETS.get(s[-1])
        if opener and s.count(s[-1]) > s.count(opener):
            s = s[:-1]
            continue
        break
    if not s or "/" not in s or not s.split("/", 1)[1]:
        return None
    try:
        return doi(s)
    except ApiError:
        return None


def extract_doi_from_text(text: str, *, explicit_only: bool = False) -> str | None:
    """Find the first plausible DOI in ``text``, preferring explicit ``doi:`` / ``doi.org/`` forms."""
    for m in _DOI_EXPLICIT.finditer(text):
        if found := _clean_doi(m.group(1)):
            return found
    if explicit_only:
        return None
    for m in _DOI_BARE.finditer(text):
        if found := _clean_doi(m.group(1)):
            return found
    return None


def _pdf_metadata_doi(path: Path) -> str | None:
    from pypdf import PdfReader

    logging.getLogger("pypdf").setLevel(logging.ERROR)
    try:
        reader = PdfReader(str(path), strict=False)
        if reader.is_encrypted:
            return None
        meta = reader.metadata or {}
        # Prefer dedicated DOI keys (e.g. /doi, /WPS-ARTICLEDOI) over generic /Subject or /Keywords.
        ordered = sorted(meta.items(), key=lambda kv: ("doi" not in str(kv[0]).lower(), str(kv[0]).lower()))
        for _, val in ordered:
            if val is not None and (found := extract_doi_from_text(str(val))):
                return found
        xmp = reader.xmp_metadata
        if xmp is not None:
            for attr in ("dc_identifier", "custom_properties"):
                v = getattr(xmp, attr, None)
                if v is not None and (found := extract_doi_from_text(str(v))):
                    return found
            root = getattr(xmp, "rdf_root", None)
            if root is not None:
                from xml.etree import ElementTree as ET

                if found := extract_doi_from_text(ET.tostring(root, encoding="unicode")):
                    return found
    except Exception:  # noqa: BLE001 - corrupt/unusual PDF metadata should fall back to text layer
        return None
    return None


def _pdf_opening_pages(path: Path, max_pages: int = 2) -> list[str]:
    import pypdfium2 as pdfium

    try:
        pdf = pdfium.PdfDocument(str(path))
    except Exception:  # noqa: BLE001
        return []
    try:
        out: list[str] = []
        for idx in range(min(len(pdf), max_pages)):
            page = pdf[idx]
            tp = page.get_textpage()
            out.append(tp.get_text_bounded().replace("\r\n", "\n"))
            tp.close()
            page.close()
        return out
    finally:
        pdf.close()


def _docx_opening_text(path: Path) -> str:
    import docx

    try:
        doc = docx.Document(str(path))
    except Exception:  # noqa: BLE001
        return ""
    parts: list[str] = []
    props = doc.core_properties
    for attr in ("identifier", "subject", "keywords", "comments"):
        val = getattr(props, attr, None)
        if val:
            parts.append(str(val))
    if doc.sections:
        for hdr in (doc.sections[0].header, doc.sections[0].first_page_header, doc.sections[0].footer, doc.sections[0].first_page_footer):
            if hdr is not None:
                parts.extend(p.text for p in hdr.paragraphs if p.text.strip())
    for p in doc.paragraphs:
        if p.text.strip():
            parts.append(p.text)
            if len(parts) >= 48:
                break
    return "\n".join(parts)


def detect_doi(path: Path) -> tuple[str | None, DoiSource | None]:
    """Detect a DOI in a local PDF, DOCX, or text/Markdown file without running Docling."""
    try:
        with path.open("rb") as f:
            head = f.read(1024)
    except OSError:
        return None, None
    suffix = path.suffix.lower()
    if b"%PDF-" in head or suffix == ".pdf":
        if found := _pdf_metadata_doi(path):
            return found, "pdf_metadata"
        pages = _pdf_opening_pages(path, max_pages=2)
        for text in pages:
            if found := extract_doi_from_text(text, explicit_only=True):
                return found, "text"
        for text in pages:
            if found := extract_doi_from_text(text):
                return found, "text"
        return None, None
    if suffix == ".docx" or (head[:4] == b"PK\x03\x04" and b"word/" in head):
        text = _docx_opening_text(path)
        found = extract_doi_from_text(text)
        return (found, "text") if found else (None, None)
    try:
        with path.open("rb") as f:
            sample = f.read(16_384).decode("utf-8", errors="ignore")
    except OSError:
        return None, None
    found = extract_doi_from_text(sample)
    return (found, "text") if found else (None, None)
