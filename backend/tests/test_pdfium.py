"""PDFium isn't thread-safe, and the service answers requests in threads."""
import re
import subprocess
import sys
from pathlib import Path

import reprocrowd

from test_formats import _text_pdf

READ_AT_ONCE = """
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from reprocrowd.formats.pdf import page_texts
from reprocrowd.identifiers import _pdf_opening_pages

files = [Path(p) for p in sys.argv[1:]]
want = [page_texts(p) for p in files]
with ThreadPoolExecutor(8) as pool:
    for _ in range(20):
        assert list(pool.map(page_texts, files * 2)) == want * 2
        assert list(pool.map(_pdf_opening_pages, files * 2)) == [w[:2] for w in want] * 2
"""


def test_papers_can_be_read_at_once(tmp_path: Path):
    files = []
    for i in range(4):
        files.append(tmp_path / f"paper{i}.pdf")
        files[-1].write_bytes(_text_pdf([f"Paper {i}, page {n}, reports t(40) = 2.{n}1." for n in range(30)]))
    # in a process of its own: what goes wrong is a crash of the interpreter
    r = subprocess.run([sys.executable, "-c", READ_AT_ONCE, *map(str, files)], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, f"exit code {r.returncode}: {r.stderr[-2000:]}"


def test_pdfium_is_only_used_through_the_lock():
    src = Path(reprocrowd.__file__).parent
    assert [p.relative_to(src).as_posix() for p in src.rglob("*.py") if re.search(r"import pypdfium2|from pypdfium2", p.read_text("utf-8"))] == ["pdfium.py"]
