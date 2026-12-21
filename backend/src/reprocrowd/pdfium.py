"""The only way to PDFium. It isn't thread-safe: two requests that read PDFs at once, even different ones, can crash the service."""
from __future__ import annotations

import threading
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

if TYPE_CHECKING:
    from pypdfium2 import PdfDocument

_lock = threading.RLock()


@contextmanager
def open_pdf(path: Path) -> Iterator[PdfDocument]:
    """The document, with PDFium to this thread alone until the block ends. Closing the document closes its open pages, so keep
    none of its objects beyond the block, and do nothing slow in it that doesn't need PDFium."""
    import pypdfium2

    with _lock:
        pdf = pypdfium2.PdfDocument(str(path))
        try:
            yield pdf
        finally:
            pdf.close()
