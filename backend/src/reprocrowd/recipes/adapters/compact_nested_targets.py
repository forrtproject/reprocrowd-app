"""Answers of targets/coastal-island's shape, without the rows of tables: these come from the document. Large papers are read in
chunks. The reading itself is that recipe's (nested_targets), whose published digest keeps it as it is."""
from __future__ import annotations

from typing import Any

from . import Converted, nested_targets


def convert(answer: Any) -> Converted:
    return nested_targets.convert(answer)


#: Tells recipes.extract to fill table items' expected rows directly from doc.tables when available.
convert.RESOLVE_TABLE_ROWS = True  # type: ignore[attr-defined]
#: Tells recipes.extract to partition large whole-document target extractions into concurrent section/float chunks.
convert.CHUNKED = True  # type: ignore[attr-defined]
