"""Converters: PDF → a full-text format the parsers read. Each converter is configured in the service
(``[converters.<name>]``) and registered in CONVERTERS; it writes its output to a given file.

- docling: run the docling command → Docling JSON. The best route for tables and the numbers in them (layout and
  TableFormer models); the Desktop app converts local PDFs with it when the command is installed.
- grobid: POST to a GROBID service (processFulltextDocument) with sentence segmentation and coordinates → TEI. Good
  at headers, sections and references, weaker on tables.

`configured` means the service has settings for it; `available` that it can run now: the docling command is on the
PATH, and the absolute paths in its command line exist (arguments like --flag=/path or relative paths aren't checked) (the Desktop app points it at a Docling it installs on request, so it
becomes available without a restart once that install is complete). A GROBID URL counts as available: whether the
service answers shows when it is used.
"""
from __future__ import annotations

import os
import re
import logging
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx

from . import sandbox
from .config import expand_argv, settings
from .errors import ApiError
from .formats import pdf as pdf_format

log = logging.getLogger(__name__)
_OCR_FLAGS = {"--ocr", "--no-ocr", "--do-ocr", "--no-do-ocr"}

# The oldest Docling whose command line (default docling_argv) the converter runs: --fail-on came in 2.142, and the
# Docling JSON parser was tested with 2.156.
DOCLING_MIN = "2.156"

# Elements GROBID should give coordinates for (used for highlighting and figure crops).
TEI_COORDINATES = ["s", "p", "head", "figure", "formula", "biblStruct", "title", "persName"]


@dataclass(frozen=True)
class Converter:
    name: str
    output: str  # file name suffix of the result, e.g. ".tei.xml"
    configured: Callable[[], bool]
    available: Callable[[], bool]
    detail: Callable[[], str]
    run: Callable[[Path, Path], None]  # (pdf, output file)


def _grobid(pdf: Path, out: Path) -> None:
    cfg = settings()
    url = cfg.grobid_url.rstrip("/") + "/api/processFulltextDocument"
    data = {"segmentSentences": "1", "consolidateHeader": "0", "includeRawCitations": "1", "teiCoordinates": TEI_COORDINATES}
    try:
        with pdf.open("rb") as f:
            r = httpx.post(url, data=data, files={"input": ("input.pdf", f, "application/pdf")}, timeout=cfg.grobid_timeout_s)
    except httpx.HTTPError as e:
        raise ApiError(502, "conversion_failed", f"could not reach GROBID at {url}: {e}")
    if r.status_code != 200:
        raise ApiError(502, "conversion_failed", f"GROBID returned HTTP {r.status_code}", {"body": r.text[:1000]})
    out.write_bytes(r.content)


_running: set[subprocess.Popen] = set()  # docling processes, stopped with the service (stop_all)
_lock = threading.Lock()


def _kill(proc: subprocess.Popen) -> None:
    """The process and what it started (its own process group; on Windows, its Job Object)."""
    try:
        sandbox.kill_process_tree(proc, grace_s=0)
    except (sandbox.ProcessTreeTerminationError, subprocess.TimeoutExpired, OSError) as e:
        log.warning("docling process %s: %s", proc.pid, e)


def stop_all() -> None:
    """Stop running conversions: one in its own process group would outlive the service otherwise."""
    with _lock:
        procs = list(_running)
    for proc in procs:
        _kill(proc)


_MIN_PAGE_CHARS = 40
_MIN_AVG_PAGE_CHARS = 200


def _has_text_layer(pdf: Path) -> bool:
    """True when every page of ``pdf`` has substantive embedded text (so scanned PDFs with only page numbers
    or running headers still run OCR)."""
    try:
        pages = pdf_format.page_texts(pdf)
    except Exception:  # noqa: BLE001 - unreadable/unusual PDF: leave OCR enabled
        return False
    if not pages:
        return False
    counts = [sum(1 for ch in text if not ch.isspace()) for text in pages]
    return min(counts) >= _MIN_PAGE_CHARS and (sum(counts) / len(counts)) >= _MIN_AVG_PAGE_CHARS


def _with_no_ocr(argv: list[str], pdf: Path) -> list[str]:
    """Add ``--no-ocr`` when no OCR flag is configured and every page already has an embedded text layer."""
    if any(arg in _OCR_FLAGS or arg.startswith(("--ocr=", "--do-ocr=")) for arg in argv):
        return argv
    if not _has_text_layer(pdf):
        return argv
    out = list(argv)
    if "--output" in out:
        out.insert(out.index("--output"), "--no-ocr")
    elif str(pdf) in out:
        out.insert(out.index(str(pdf)), "--no-ocr")
    else:
        out.append("--no-ocr")
    return out


def _docling(pdf: Path, out: Path) -> None:
    cfg = settings()
    with tempfile.TemporaryDirectory(prefix="rc-docling-") as tmp:
        argv = expand_argv(cfg.docling_argv, {"input": str(pdf), "outdir": tmp})
        argv = _with_no_ocr(argv, pdf)
        argv = [shutil.which(argv[0]) or argv[0], *argv[1:]]  # docling.exe on Windows
        try:
            proc = sandbox.popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                 env={k: v for k, v in os.environ.items() if not k.upper().startswith("REPROCROWD_")})  # not the backend's token file
        except OSError as e:
            raise ApiError(502, "conversion_failed", f"could not start docling: {e}", {"argv": argv})
        with _lock:
            _running.add(proc)
        try:
            if os.name == "nt":  # waits for Docling itself, not for pipes a helper it left behind holds open
                stdout, stderr = sandbox.communicate(proc, timeout=cfg.docling_timeout_s)
            else:
                stdout, stderr = proc.communicate(timeout=cfg.docling_timeout_s)
        except subprocess.TimeoutExpired:
            _kill(proc)
            if os.name != "nt":
                try:
                    proc.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    log.warning("docling process %s: output not closed after it was ended", proc.pid)
            raise ApiError(504, "conversion_timeout", f"docling exceeded {cfg.docling_timeout_s} s")
        finally:
            with _lock:
                _running.discard(proc)
            if os.name == "nt":
                _kill(proc)  # closes its Job Object (and ends anything Docling left running)
        if proc.returncode != 0:
            if re.search(r"No such option:\s*--fail-on\b", stderr):  # the command line's option, unknown to an old Docling
                raise ApiError(502, "conversion_failed", f"this Docling is too old: ReproCrowd needs Docling {DOCLING_MIN} or later",
                               {"stderr": stderr[-2000:]})
            raise ApiError(502, "conversion_failed", f"docling exited with {proc.returncode}", {"stderr": stderr[-2000:]})
        produced = sorted(Path(tmp).glob("*.json"))
        if not produced:
            raise ApiError(502, "conversion_failed", "docling produced no JSON file", {"stdout": stdout[-1000:]})
        out.write_bytes(produced[0].read_bytes())


def _docling_available() -> bool:
    argv = settings().docling_argv
    if not argv or shutil.which(argv[0]) is None:
        return False
    return all(Path(a).exists() for a in argv[1:] if "{" not in a and Path(a).is_absolute())


CONVERTERS: dict[str, Converter] = {
    "grobid": Converter("grobid", ".tei.xml", lambda: bool(settings().grobid_url), lambda: bool(settings().grobid_url),
                        lambda: settings().grobid_url, _grobid),
    "docling": Converter("docling", ".docling.json", lambda: bool(settings().docling_argv), _docling_available,
                         lambda: " ".join(settings().docling_argv), _docling),
}
